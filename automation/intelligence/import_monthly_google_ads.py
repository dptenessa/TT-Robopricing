"""Validate and import the latest consolidated monthly Google Ads delivery."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import sqlite3
import unicodedata
from collections import defaultdict
from datetime import date
from pathlib import Path

from route_policy import configure_input_dir, origin_allowed, route_allowed

SOURCE = "Google Ads Monthly File"
FILE_RE = re.compile(r"google_adwords_(\d{8})\.csv", re.I)
REQUIRED = {
    "origin_country", "original_keyword", "google_normalized_keyword",
    "extraction_date", "avg_volume_last_12_months", "year_month", "search_volume",
}


def normalize(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).casefold()
    characters = []
    for character in text:
        if character.isalnum():
            characters.append(character)
        elif unicodedata.category(character).startswith("M"):
            continue
        else:
            characters.append(" ")
    return " ".join("".join(characters).split())


def country(value: object) -> str:
    code = str(value or "").strip().upper()
    return "GB" if code == "UK" else code


def parse_number(value: object, *, field: str, allow_missing: bool = False):
    raw = str(value or "").strip()
    if not raw:
        if allow_missing:
            return None
        raise ValueError(f"Missing {field}")
    # This delivery is numeric UTF-8 CSV; reject locale-ambiguous values.
    try:
        number = float(raw.replace(",", ""))
    except ValueError as exc:
        raise ValueError(f"Invalid {field}: {raw!r}") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"Invalid {field}: {raw!r}")
    return number


def latest_file(folder: Path) -> Path | None:
    candidates = []
    for path in Path(folder).glob("google_adwords_*.csv"):
        match = FILE_RE.fullmatch(path.name)
        if not match:
            continue
        from datetime import datetime
        try:
            stamp = datetime.strptime(match.group(1), "%Y%m%d").date()
        except ValueError:
            continue
        candidates.append((stamp, path.name.casefold(), path))
    return max(candidates, default=(None, "", None))[2]


def destination_aliases(folder: Path) -> dict[str, list[str]]:
    path = Path(folder) / "destination_aliases.csv"
    result: dict[str, list[str]] = defaultdict(list)
    if not path.is_file():
        raise ValueError(f"Destination alias mapping is missing: {path}")
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            code = str(row.get("destination_iso2") or "").strip().upper()
            if len(code) != 2 or not code.isalpha():
                continue
            for text in [row.get("country_name", ""), *str(row.get("aliases") or "").split("|")]:
                key = normalize(text)
                if key and key not in result[code]:
                    result[code].append(key)
    return dict(result)


def keyword_map(path: Path | None):
    mapping: dict[tuple[str, str], str | None] = {}
    if not path or not path.exists():
        return mapping
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"origin_iso2", "keyword", "destination_iso2"}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError(f"Keyword map needs columns: {', '.join(sorted(required))}")
        for row in reader:
            origin = country(row["origin_iso2"])
            key = normalize(row["keyword"])
            dest = str(row["destination_iso2"] or "").strip().upper()
            if key and len(dest) == 2 and dest.isalpha():
                pair = origin, key
                if pair in mapping and mapping[pair] != dest:
                    mapping[pair] = None
                else:
                    mapping[pair] = dest
    return mapping


def resolve_destination(keyword, origin, aliases, explicit, original=None):
    candidates = list(dict.fromkeys(
        candidate for candidate in (normalize(keyword), normalize(original)) if candidate
    ))
    for candidate in candidates:
        pair = origin, candidate
        if pair in explicit:
            mapped = explicit[pair]
            return (mapped, "") if mapped else (None, "ambiguous explicit mapping")
    matches = [(dest, alias) for dest, values in aliases.items() for alias in values
               if alias and any(f" {alias} " in f" {candidate} " for candidate in candidates)]
    if not matches:
        return None, "unmatched"
    longest = max(len(alias) for _, alias in matches)
    winners = sorted({dest for dest, alias in matches if len(alias) == longest})
    if len(winners) != 1:
        return None, "ambiguous:" + ",".join(winners)
    return winners[0], ""


def ensure_schema(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS demand_observations (
      observed_date TEXT NOT NULL, origin_iso2 TEXT NOT NULL, destination_iso2 TEXT NOT NULL,
      signal_type TEXT NOT NULL, signal_value REAL, baseline_value REAL, normalized_score REAL,
      source TEXT NOT NULL, confidence REAL, metadata_json TEXT,
      PRIMARY KEY (observed_date, origin_iso2, destination_iso2, signal_type, source));
    CREATE TABLE IF NOT EXISTS google_ads_keywords (
      observed_date TEXT NOT NULL, origin_iso2 TEXT NOT NULL, destination_iso2 TEXT NOT NULL,
      keyword TEXT NOT NULL, year INTEGER NOT NULL, month INTEGER NOT NULL,
      monthly_searches REAL, avg_monthly_searches REAL, source TEXT NOT NULL,
      PRIMARY KEY (observed_date, origin_iso2, destination_iso2, keyword, year, month, source));
    CREATE INDEX IF NOT EXISTS idx_ads_corridor_date
      ON google_ads_keywords(origin_iso2, destination_iso2, observed_date);
    CREATE TABLE IF NOT EXISTS google_ads_imports (
      source_file TEXT PRIMARY KEY, extraction_date TEXT NOT NULL, sha256 TEXT NOT NULL,
      imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, origins_json TEXT NOT NULL,
      months_json TEXT NOT NULL, warning_count INTEGER NOT NULL DEFAULT 0);
    """)


def validate_file(path: Path, input_dir: Path, mapping_path: Path | None = None):
    match = FILE_RE.fullmatch(path.name)
    if not match:
        raise ValueError(f"Invalid Google Ads filename: {path.name}")
    from datetime import datetime
    filename_date = datetime.strptime(match.group(1), "%Y%m%d").date().isoformat()
    if filename_date > date.today().isoformat():
        raise ValueError(f"{path.name} has a future extraction date")
    raw_bytes = path.read_bytes()
    text = raw_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=";")
    if not REQUIRED.issubset(reader.fieldnames or []):
        raise ValueError(f"{path.name} must contain: {', '.join(sorted(REQUIRED))}")
    raw_rows = list(reader)
    if not raw_rows:
        raise ValueError(f"{path.name} contains no observations")
    aliases = destination_aliases(input_dir)
    explicit = keyword_map(mapping_path)
    warnings = []
    parsed = []
    extraction_dates = set()
    annual_by_keyword = {}
    destination_cache = {}
    for line, row in enumerate(raw_rows, 2):
        origin = country(row.get("origin_country"))
        if len(origin) != 2 or not origin.isalpha():
            raise ValueError(f"Invalid origin_country on CSV line {line}")
        try:
            extracted = date.fromisoformat(str(row.get("extraction_date", "")).strip()).isoformat()
        except ValueError as exc:
            raise ValueError(f"Invalid extraction_date on CSV line {line}") from exc
        extraction_dates.add(extracted)
        if extracted != filename_date:
            raise ValueError(f"{path.name} date {filename_date} disagrees with line {line} extraction_date {extracted}")
        keyword = str(row.get("original_keyword") or "").strip()
        normalized = str(row.get("google_normalized_keyword") or "").strip() or keyword
        if not keyword or not normalized:
            raise ValueError(f"Missing keyword on CSV line {line}")
        avg = parse_number(row.get("avg_volume_last_12_months"), field="avg_volume_last_12_months", allow_missing=True)
        annual_key = (origin, normalize(keyword))
        if annual_key in annual_by_keyword and annual_by_keyword[annual_key] != avg:
            raise ValueError(f"Conflicting repeated annual average for {origin} {keyword!r}")
        annual_by_keyword[annual_key] = avg
        ym = str(row.get("year_month") or "").strip()
        try:
            year, month = map(int, ym.split("-"))
            if not 1 <= month <= 12 or len(ym) != 7:
                raise ValueError
        except ValueError as exc:
            raise ValueError(f"Invalid year_month on CSV line {line}: {ym!r}") from exc
        volume = parse_number(row.get("search_volume"), field="search_volume", allow_missing=True)
        cache_key=(origin,normalize(normalized),normalize(keyword))
        if cache_key not in destination_cache:
            destination_cache[cache_key]=resolve_destination(normalized, origin, aliases, explicit, keyword)
        dest, warning = destination_cache[cache_key]
        if warning:
            warnings.append(f"{origin} {keyword!r}: {warning} destination mapping")
        elif dest and not route_allowed(origin, dest, input_dir):
            warnings.append(f"{origin} {keyword!r}: route {origin}->{dest} excluded by current route policy")
        parsed.append({"origin": origin, "keyword": keyword, "normalized": normalized,
                       "norm_key": normalize(normalized), "avg": avg, "year": year,
                       "month": month, "volume": volume, "destination": dest, "line": line})
    if len(extraction_dates) != 1:
        raise ValueError(f"{path.name} contains multiple extraction dates")
    for origin in sorted({row["origin"] for row in parsed}):
        if not origin_allowed(origin, input_dir):
            warnings.append(f"{origin}: origin excluded by current route eligibility policy")
    # Detect duplicate observations and normalize-key collisions before writes.
    seen_month = {}
    groups = defaultdict(list)
    for row in parsed:
        if row["destination"] and route_allowed(row["origin"], row["destination"], input_dir):
            groups[(row["origin"], row["destination"], row["norm_key"])].append(row)
        key = (row["origin"], normalize(row["keyword"]), row["year"], row["month"])
        if key in seen_month:
            previous = seen_month[key]
            if (previous["avg"], previous["volume"], previous["destination"]) != (row["avg"], row["volume"], row["destination"]):
                raise ValueError(f"Conflicting duplicate monthly observation for {row['origin']} {row['normalized']!r} {row['year']}-{row['month']:02d}")
            row["duplicate"] = True
        else:
            seen_month[key] = row
    accepted = []
    for key, group in groups.items():
        series = defaultdict(dict)
        for row in group:
            series[normalize(row["keyword"])][(row["year"], row["month"])] = (row["avg"], row["volume"])
        signatures = {tuple(sorted(months.items())) for months in series.values()}
        if len(signatures) > 1:
            warnings.append(f"{key[0]} {key[2]!r}: conflicting metrics for normalized keyword; excluded")
            continue
        # Keep the complete series for one stable representative, never every
        # original keyword that Google collapsed to the same normalized term.
        representative = min(series)
        accepted.extend(r for r in group if normalize(r["keyword"]) == representative)
    return filename_date, accepted, sorted(set(warnings)), hashlib.sha256(raw_bytes).hexdigest(), sorted({r["origin"] for r in parsed})


def import_latest(database: Path, input_dir: Path, ads_dir: Path, mapping_path: Path | None = None):
    configure_input_dir(input_dir)
    path = latest_file(ads_dir)
    if path is None:
        print(f"GOOGLE ADS: no monthly source in {ads_dir}; retaining imported history")
        return None
    extraction, rows, warnings, digest, source_origins = validate_file(path, input_dir, mapping_path)
    months = sorted({f"{r['year']:04d}-{r['month']:02d}" for r in rows})
    if not rows:
        print(f"GOOGLE ADS SOURCE: {path.name}; extraction date {extraction}; origins in source: {', '.join(source_origins) or 'none'}; no route-eligible mapped keywords; prior imported data retained")
        for warning in warnings:
            print(f"GOOGLE ADS WARNING: {warning}")
        return {"path": path, "extraction_date": extraction, "origins": [], "months": months, "warnings": warnings}
    covered_origins = sorted({r["origin"] for r in rows if r["destination"] and route_allowed(r["origin"], r["destination"], input_dir)})
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"{path.name} changed while it was being validated; import cancelled")
    # Validate completely before opening the write transaction.
    db = sqlite3.connect(database)
    try:
        ensure_schema(db)
        prior = db.execute("SELECT sha256 FROM google_ads_imports WHERE source_file=?", (path.name,)).fetchone()
        if prior and prior[0] != digest:
            raise ValueError(f"{path.name} changed after import. Use a new extraction date for a revised delivery so the prior snapshot remains identifiable.")
        with db:
            for (origin, dest), group in _by_route(rows, input_dir).items():
                # Average is repeated on each month. Sum exactly once per unique normalized keyword.
                unique_averages = {normalize(r["keyword"]): r["avg"] for r in group}
                if any(value is None for value in unique_averages.values()):
                    warnings.append(f"{origin}->{dest}: annual average missing for at least one keyword; existing baseline retained")
                    continue
                average = sum(unique_averages.values())
                score = 0.0 if average <= 0 else round(max(0.0, min(100.0, 20.0 * math.log10(average / 10.0))), 1)
                metadata = {"source_file": path.name, "extraction_date": extraction,
                            "annual_average_is_per_keyword": True,
                            "keyword_count": len(unique_averages), "months": months}
                db.execute("""INSERT INTO demand_observations VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(observed_date,origin_iso2,destination_iso2,signal_type,source)
                    DO UPDATE SET signal_value=excluded.signal_value,baseline_value=excluded.baseline_value,
                    normalized_score=excluded.normalized_score,confidence=excluded.confidence,metadata_json=excluded.metadata_json""",
                    (extraction, origin, dest, "baseline_search", score, average, score, SOURCE, .8,
                     json.dumps(metadata, ensure_ascii=False)))
            records = []
            for row in rows:
                if row.get("duplicate") or not row["destination"] or not route_allowed(row["origin"], row["destination"], input_dir):
                    continue
                records.append((extraction, row["origin"], row["destination"], row["keyword"],
                                row["year"], row["month"], row["volume"], row["avg"], SOURCE))
            db.executemany("""INSERT INTO google_ads_keywords VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(observed_date,origin_iso2,destination_iso2,keyword,year,month,source)
                DO UPDATE SET monthly_searches=excluded.monthly_searches,avg_monthly_searches=excluded.avg_monthly_searches""", records)
            db.execute("""INSERT INTO google_ads_imports(source_file,extraction_date,sha256,origins_json,months_json,warning_count)
                VALUES(?,?,?,?,?,?) ON CONFLICT(source_file) DO UPDATE SET extraction_date=excluded.extraction_date,
                sha256=excluded.sha256,imported_at=CURRENT_TIMESTAMP,origins_json=excluded.origins_json,
                months_json=excluded.months_json,warning_count=excluded.warning_count""",
                (path.name, extraction, digest, json.dumps(covered_origins), json.dumps(months), len(warnings)))
    finally:
        db.close()
    keyword_count = len({(r["origin"], r["destination"], r["norm_key"]) for r in rows})
    print(f"GOOGLE ADS SOURCE: {path.name}; extraction date {extraction}; months {', '.join(months) or 'none'}")
    print(f"GOOGLE ADS ORIGINS in source: {', '.join(source_origins) or 'none'}")
    print(f"GOOGLE ADS ORIGINS with eligible imported routes: {', '.join(covered_origins) or 'none'}; recommendation eligibility is still controlled by current route policy")
    print(f"GOOGLE ADS IMPORT: {keyword_count} unique normalized keywords; {len(records)} monthly observations; {len(warnings)} mapping/metric warnings")
    for warning in warnings:
        print(f"GOOGLE ADS WARNING: {warning}")
    return {"path": path, "extraction_date": extraction, "origins": covered_origins, "months": months, "warnings": warnings}


def _by_route(rows, input_dir):
    groups = defaultdict(list)
    for row in rows:
        if not row.get("duplicate") and row["destination"] and route_allowed(row["origin"], row["destination"], input_dir):
            groups[(row["origin"], row["destination"])].append(row)
    return groups
