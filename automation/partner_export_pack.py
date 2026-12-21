from __future__ import annotations

import ast
import io
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable
from zipfile import ZIP_DEFLATED, ZipFile

import pandas as pd
import yaml

from currency_support import CURRENCIES, normalize_currency
from plan_labels import PARTNER_PLAN_PACKS, partner_display_plan_label
try:
    from pricing_book import read_pricing_workbook, normalize_pricing_dataframe
except ImportError:
    from automation.pricing_book import read_pricing_workbook, normalize_pricing_dataframe

try:
    from destination_catalog import destination_specs, partner_offer_ids, region_destination_specs
except ImportError:
    from automation.destination_catalog import destination_specs, partner_offer_ids, region_destination_specs


PARTNER_DROP_COLUMNS: tuple[str, ...] = (
    "EUR_TO_USD",
    "COST_EUR_TO_USD",
    "Price_USD",
    "Price_EUR",
    "FinalPriceAfterPromo_USD",
    "FinalPriceAfterPromo_EUR",
    "usd_price",
    "eur_price",
    "CalculatedCostFloor",
    "CostFloor_USD",
    "CostFloor_EUR",
    "IsBelowCostFloor",
    "IsBelowCalculatedCostFloor",
    "Is_Below_Cost_Floor",
    "USD_IsBelowCostFloor",
    "EUR_IsBelowCostFloor",
    "AllowBelowCost",
    "IsPartnerExportBlocked",
    "PartnerExportBlockReason",
    "ISO3",
    "Reference",
    "ReferenceProvider",
)

PARTNER_DIFF_KEY_COLUMNS: tuple[str, ...] = ("ISO", "Plan", "Days", "GB")
PARTNER_DIFF_VALUE_COLUMNS: tuple[str, ...] = (
    "FinalPriceAfterPromo",
)
PARTNER_DIFF_OUTPUT_COLUMNS: tuple[str, ...] = (
    "ChangeType",
    "Currency",
    "PreviousDate",
    "CurrentDate",
    "ChangedFields",
    "ISO",
    "Country",
    "Plan",
    "Days",
    "GB",
    "PreviousPrice",
    "CurrentPrice",
    "PriceChange",
    "PreviousFinalPriceAfterPromo",
    "CurrentFinalPriceAfterPromo",
    "FinalPriceAfterPromoChange",
    "PreviousPromoCode",
    "CurrentPromoCode",
    "PreviousPricingUnitCountriesUsed",
    "CurrentPricingUnitCountriesUsed",
)

PARTNER_PRICE_OUTPUT_COLUMNS: tuple[str, ...] = (
    "Destination",
    "ocsOfferValidityPeriod",
    "price",
    "ocsOfferId",
    "ocsCountries",
    "ocsOfferLevelQuota",
    "ocsOfferLevelQuotaUom",
    "ocsOfferValidityUnits",
    "ListPrice",
)

OCS_OFFER_ID_COUNTRY_LIMITED = "190447115"
OCS_OFFER_ID_COUNTRY_UNLIMITED = "190447245"
OCS_OFFER_ID_GLOBAL_LIMITED = "190447135"
OCS_OFFER_ID_GLOBAL_UNLIMITED = "190447265"
OCS_OFFER_ID_LARGE_REGION_LIMITED = "190447125"
OCS_OFFER_ID_LARGE_REGION_UNLIMITED = "190447255"
OCS_OFFER_ID_MEDIUM_REGION_LIMITED = "190640635"
OCS_OFFER_ID_MEDIUM_REGION_UNLIMITED = "190640665"

OCS_OFFER_IDS: dict[str, dict[bool, str]] = {
    "COUNTRY": {
        False: OCS_OFFER_ID_COUNTRY_LIMITED,
        True: OCS_OFFER_ID_COUNTRY_UNLIMITED,
    },
    "GLOBAL": {
        False: OCS_OFFER_ID_GLOBAL_LIMITED,
        True: OCS_OFFER_ID_GLOBAL_UNLIMITED,
    },
    "LARGE_REGION": {
        False: OCS_OFFER_ID_LARGE_REGION_LIMITED,
        True: OCS_OFFER_ID_LARGE_REGION_UNLIMITED,
    },
    "MEDIUM_REGION": {
        False: OCS_OFFER_ID_MEDIUM_REGION_LIMITED,
        True: OCS_OFFER_ID_MEDIUM_REGION_UNLIMITED,
    },
}

REGION_MEMBERSHIP_HISTORY_PREFIX = "region_membership_"
REGION_CHANGES_MEMBER_NAME = "TT_region_changes.csv"
DESTINATION_TABLE_MEMBER_NAME = "export-destination-table.json"

REQUIRED_TRANSLATION_LANGUAGES: tuple[str, ...] = (
    "en",
    "hr",
    "de",
    "fr",
    "ja",
    "it",
    "es",
    "pt",
    "pl",
    "cs",
    "hu",
    "gr",
    "sk",
)


@dataclass(frozen=True)
class PartnerPackFile:
    currency: str
    pack: str
    member_name: str
    rows_written: int
    rows_removed_below_cost: int


@dataclass(frozen=True)
class PartnerPackDiffFile:
    currency: str
    member_name: str
    rows_written: int


@dataclass(frozen=True)
class PartnerPackResult:
    zip_path: Path
    files: list[PartnerPackFile]
    diff_files: list[PartnerPackDiffFile]


def _read_required_csv(path: Path) -> pd.DataFrame:
    if not path.exists():
        raise FileNotFoundError(f"Required export file not found: {path}")
    df = pd.read_csv(path)
    return df.dropna(how="all").reset_index(drop=True)


def _read_required_pricing(path: Path) -> pd.DataFrame:
    """Read the canonical pricing workbook/CSV and recompute derived fields."""
    if not path.exists():
        raise FileNotFoundError(f"Required export file not found: {path}")
    if path.suffix.lower() == ".xlsx":
        df = read_pricing_workbook(path)
    else:
        df = normalize_pricing_dataframe(pd.read_csv(path).dropna(how="all").reset_index(drop=True))
    return df.dropna(how="all").reset_index(drop=True)


def _plan_key(series: pd.Series) -> pd.Series:
    return series.fillna("").astype(str).str.strip().str.lower()


def _bool_series(series: pd.Series) -> pd.Series:
    return series.astype("string").fillna("").str.strip().str.lower().isin({"true", "t", "yes", "y", "1"})


def _below_cost_mask(df: pd.DataFrame) -> pd.Series:
    """Return rows that must be blocked from partner export.

    In the Excel price book the below-floor flags are factual diagnostics while
    AllowBelowCost is the explicit commercial override.  Recompute blocking
    from those fields instead of trusting cached Excel formula values.
    """
    # An explicit editor block is independent of the cost-floor decision.
    # In particular, AllowBelowCost must never make a red-dot row exportable.
    explicitly_blocked = (
        _bool_series(df["IsPartnerExportBlocked"])
        if "IsPartnerExportBlocked" in df.columns
        else pd.Series(False, index=df.index)
    )

    if "AllowBelowCost" in df.columns:
        factual_masks = []
        for col in ("USD_IsBelowCostFloor", "EUR_IsBelowCostFloor", "IsBelowCostFloor", "IsBelowCalculatedCostFloor", "Is_Below_Cost_Floor"):
            if col in df.columns:
                factual_masks.append(_bool_series(df[col]))
        if factual_masks:
            factual = factual_masks[0].copy()
            for mask in factual_masks[1:]:
                factual = factual | mask
            return explicitly_blocked | (factual & ~_bool_series(df["AllowBelowCost"]))

    if "IsPartnerExportBlocked" in df.columns:
        return explicitly_blocked

    masks = []
    for col in ("USD_IsBelowCostFloor", "EUR_IsBelowCostFloor", "IsBelowCostFloor", "IsBelowCalculatedCostFloor", "Is_Below_Cost_Floor"):
        if col in df.columns:
            masks.append(_bool_series(df[col]))
    if masks:
        out = masks[0].copy()
        for mask in masks[1:]:
            out = out | mask
        return explicitly_blocked | out
    raise ValueError("Partner export requires cost-floor status columns so below-cost prices can be removed.")


def _country_code(value: object) -> str:
    text = str(value if value is not None else "").strip()
    return "" if text.lower() == "nan" else text.upper()


def _read_ppg_country_names(path: Path) -> dict[str, str]:
    if not path.exists():
        raise FileNotFoundError(f"Authoritative PPG file not found: {path}")

    ppg = pd.read_csv(path)
    ppg.columns = ppg.columns.astype(str).str.strip()

    iso_col = next(
        (
            col for col in ["ISO_Code_A2", "ISO", "ISO_A2", "Country_Code_A2"]
            if col in ppg.columns
        ),
        None,
    )
    country_col = next(
        (
            col for col in ppg.columns
            if str(col).strip().lower() in {
                "country",
                "country name",
                "country_name",
                "destination",
            }
        ),
        None,
    )

    if iso_col is None or country_col is None:
        raise ValueError(
            "PPG must contain an ISO A2 column and a canonical country-name column."
        )

    ppg["_iso"] = (
        ppg[iso_col]
        .astype("string")
        .fillna("")
        .astype(str)
        .str.strip()
        .str.upper()
    )
    ppg["_country"] = (
        ppg[country_col]
        .astype("string")
        .fillna("")
        .astype(str)
        .str.strip()
    )
    ppg = ppg[
        ppg["_iso"].str.len().eq(2)
        & ppg["_country"].ne("")
    ].copy()

    conflicts = (
        ppg.groupby("_iso")["_country"]
        .nunique(dropna=True)
        .loc[lambda values: values > 1]
    )
    if not conflicts.empty:
        raise ValueError(
            "PPG contains conflicting country names for ISO codes: "
            + ", ".join(conflicts.index.tolist())
        )

    return (
        ppg.drop_duplicates(subset=["_iso"], keep="last")
        .set_index("_iso")["_country"]
        .to_dict()
    )



def _validate_ppg_country_coverage(
    df: pd.DataFrame,
    ppg_country_names: dict[str, str],
    *,
    currency: str,
) -> None:
    """Every exported ISO2 country must exist in the authoritative WS_PPG.csv.

    WS_PPG.csv already contains the pinned i18n-iso-countries country names.
    Partner export therefore uses WS_PPG directly instead of trusting the
    upstream Country text carried by the pricing tables.
    """
    missing: set[str] = set()

    for value in df.get("ISO", pd.Series(dtype="object")):
        iso = _country_code(value)
        if len(iso) == 2 and iso not in ppg_country_names:
            missing.add(iso)

    if missing:
        raise ValueError(
            f"{currency} partner export contains country ISO2 codes missing "
            "from WS_PPG.csv: " + ", ".join(sorted(missing))
        )



def _clean_translation_value(value: object) -> str:
    if value is None or pd.isna(value):
        return ""
    text = str(value).strip()
    return "" if text.lower() == "nan" else text


def _read_translation_catalog(
    path: Path,
) -> tuple[dict[str, dict[str, object]], dict[str, dict[str, object]]]:
    """Read customer-facing translations from destinations.yaml or legacy XLSX."""
    if not path.exists():
        raise FileNotFoundError(f"Translation catalogue not found: {path}")

    if path.suffix.lower() in {".yaml", ".yml"}:
        specs = destination_specs(path)
        countries: dict[str, dict[str, object]] = {}
        regions: dict[str, dict[str, object]] = {}
        for code, spec in specs.items():
            translations = {
                language: _clean_translation_value((spec.get("translations") or {}).get(language, ""))
                for language in REQUIRED_TRANSLATION_LANGUAGES
            }
            if spec.get("type") == "country":
                countries[code] = translations
            elif spec.get("type") in {"region", "global"}:
                regions[code] = translations
        return countries, regions

    countries = pd.read_excel(path, sheet_name="Countries", dtype=object)
    regions = pd.read_excel(path, sheet_name="Codes", dtype=object)
    countries.columns = countries.columns.astype(str).str.strip()
    regions.columns = regions.columns.astype(str).str.strip()

    required_country_columns = {"ISO2", *REQUIRED_TRANSLATION_LANGUAGES}
    required_region_columns = {"Region_tech_name", *REQUIRED_TRANSLATION_LANGUAGES}

    missing_country_columns = sorted(required_country_columns - set(countries.columns))
    missing_region_columns = sorted(required_region_columns - set(regions.columns))
    if missing_country_columns:
        raise ValueError(
            "Countries sheet is missing required columns: "
            + ", ".join(missing_country_columns)
        )
    if missing_region_columns:
        raise ValueError(
            "Codes sheet is missing required columns: "
            + ", ".join(missing_region_columns)
        )

    country_catalog: dict[str, dict[str, object]] = {}
    for _, row in countries.iterrows():
        iso = _country_code(row.get("ISO2", ""))
        if not iso:
            continue
        if iso in country_catalog:
            raise ValueError(f"Duplicate ISO2 {iso!r} in Countries sheet.")
        country_catalog[iso] = {
            language: _clean_translation_value(row.get(language, ""))
            for language in REQUIRED_TRANSLATION_LANGUAGES
        }

    region_catalog: dict[str, dict[str, object]] = {}
    for _, row in regions.iterrows():
        code = _country_code(row.get("Region_tech_name", ""))
        if not code:
            continue
        if code in region_catalog:
            raise ValueError(
                f"Duplicate Region_tech_name {code!r} in Codes sheet."
            )
        region_catalog[code] = {
            language: _clean_translation_value(row.get(language, ""))
            for language in REQUIRED_TRANSLATION_LANGUAGES
        }

    return country_catalog, region_catalog


def _required_translations(
    code: str,
    catalog: dict[str, dict[str, object]],
    *,
    kind: str,
) -> dict[str, str]:
    translations = catalog.get(code)
    if translations is None:
        raise ValueError(
            f"Active {kind} {code!r} is missing from the destination translation catalogue."
        )

    missing = [
        language
        for language in REQUIRED_TRANSLATION_LANGUAGES
        if not str(translations.get(language, "")).strip()
    ]
    if missing:
        raise ValueError(
            f"Active {kind} {code!r} is missing translations: "
            + ", ".join(missing)
        )

    return {
        language: str(translations[language]).strip()
        for language in REQUIRED_TRANSLATION_LANGUAGES
    }

def _norm_key_value(value: object) -> str:
    text = str(value if value is not None else "").strip()
    if not text or text.lower() == "nan":
        return ""
    try:
        number = float(text)
        if number.is_integer():
            return str(int(number))
        return f"{number:.4f}".rstrip("0").rstrip(".")
    except ValueError:
        return text.upper()


def _price_scope_keys(df: pd.DataFrame) -> pd.Series:
    index = df.index
    iso = df["ISO"] if "ISO" in df.columns else df.get("Country", pd.Series("", index=index))
    return (
        iso.map(_country_code)
        + "|"
        + df.get("Plan", pd.Series("", index=index)).map(_norm_key_value)
        + "|"
        + df.get("Days", pd.Series("", index=index)).map(_norm_key_value)
        + "|"
        + df.get("GB", pd.Series("", index=index)).map(_norm_key_value)
    )


def _country_list(value: object) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        text = str(value if value is not None else "").strip()
        if not text or text.lower() == "nan":
            raw_items = []
        elif text.startswith("[") and text.endswith("]"):
            try:
                parsed = ast.literal_eval(text)
                raw_items = list(parsed) if isinstance(parsed, (list, tuple, set)) else [text]
            except (ValueError, SyntaxError):
                raw_items = [text]
        elif "-" in text:
            raw_items = text.split("-")
        elif "," in text:
            raw_items = text.split(",")
        else:
            raw_items = [text]

    countries: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        code = _country_code(item).strip("'\" ")
        if code and code not in seen:
            countries.append(code)
            seen.add(code)
    return countries


def _below_cost_country_codes(country_prices: pd.DataFrame) -> set[str]:
    if "ISO" not in country_prices.columns:
        return set()
    below_cost = _below_cost_mask(country_prices)
    return {
        code
        for code in country_prices.loc[below_cost, "ISO"].map(_country_code)
        if code
    }


def _format_partner_country_lists(df: pd.DataFrame, excluded_countries: set[str]) -> pd.DataFrame:
    if "PricingUnitCountriesUsed" not in df.columns:
        return df
    df = df.copy()
    df["PricingUnitCountriesUsed"] = df["PricingUnitCountriesUsed"].map(
        lambda value: "-".join(
            country for country in _country_list(value)
            if country not in excluded_countries
        )
    )
    return df


def _history_root_for(local_export_dir: Path) -> Path:
    return local_export_dir.parent / "history"


def _membership_history_path(local_export_dir: Path, timestamp: str) -> Path:
    # Legacy path retained only for reading exports created before regions were
    # embedded in manual_prices_YYYYMMDD.csv. New exports do not write it.
    return _history_root_for(local_export_dir) / f"{REGION_MEMBERSHIP_HISTORY_PREFIX}{timestamp}.json"


def _read_membership_snapshot(path: Path) -> dict[str, object]:
    if not path.exists():
        raise FileNotFoundError(f"Required region membership snapshot not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid region membership snapshot: {path}")
    return data


def _membership_snapshot_from_price_df(
    df: pd.DataFrame,
    region_catalog: dict[str, dict[str, object]],
    *,
    generated_from: str,
) -> dict[str, object]:
    """Derive locked region membership directly from canonical price rows."""
    region_members: dict[str, set[str]] = {}
    expected_regions = set(region_catalog)
    _country_rows, region_rows = _split_canonical_price_book(df, region_catalog)

    for _, row in region_rows.iterrows():
        region = _region_code_for_row(row, region_catalog)
        if not region:
            continue
        countries = _country_list(row.get("PricingUnitCountriesUsed", ""))
        if countries:
            region_members.setdefault(region, set()).update(countries)

    missing = sorted(expected_regions - set(region_members))
    if missing:
        raise ValueError(
            "Canonical pricing file is missing rows/membership for regions defined "
            "in regions.yaml: " + ", ".join(missing)
        )

    regions = {
        region: sorted(region_members.get(region, set()))
        for region in region_catalog
    }
    country_members: dict[str, list[str]] = {}
    for region, countries in regions.items():
        for country in countries:
            country_members.setdefault(country, []).append(region)

    return {
        "generated_from": generated_from,
        "regions": regions,
        "countries": {
            country: sorted(region_list)
            for country, region_list in sorted(country_members.items())
        },
    }


def _membership_snapshot_from_manual_prices(
    path: Path,
    region_catalog: dict[str, dict[str, object]],
) -> dict[str, object]:
    if not path.exists():
        raise FileNotFoundError(path)
    df = _read_required_pricing(path)
    return _membership_snapshot_from_price_df(
        df,
        region_catalog,
        generated_from=path.name,
    )


def _membership_snapshot_from_region_prices(
    local_export_dir: Path,
    timestamp: str,
    currencies: list[str],
) -> dict[str, object]:
    """Legacy fallback for history created before consolidated region rows."""
    history_root = _history_root_for(local_export_dir)
    region_members: dict[str, set[str]] = {}

    candidate_paths = [history_root / f"region_prices_{timestamp}.csv"]
    candidate_paths.extend(
        history_root / currency / f"region_prices_{timestamp}.csv"
        for currency in currencies
    )

    for path in candidate_paths:
        if not path.exists():
            continue
        df = pd.read_csv(path)
        if df.empty:
            continue
        for _, row in df.iterrows():
            region = _country_code(
                row.get("ISO", "")
                or row.get("Country", "")
                or row.get("PricingRegionUsed", "")
            )
            if not region:
                continue
            countries = _country_list(row.get("PricingUnitCountriesUsed", ""))
            if countries:
                region_members.setdefault(region, set()).update(countries)
        if region_members:
            break

    if not region_members:
        raise FileNotFoundError(
            "No historical region membership snapshot or usable regional "
            f"price CSV was found for {timestamp}."
        )

    regions = {
        region: sorted(countries)
        for region, countries in sorted(region_members.items())
    }
    country_members: dict[str, list[str]] = {}
    for region, countries in regions.items():
        for country in countries:
            country_members.setdefault(country, []).append(region)
    return {
        "generated_from": f"historical region_prices_{timestamp}.csv",
        "regions": regions,
        "countries": {
            country: sorted(region_list)
            for country, region_list in sorted(country_members.items())
        },
    }


def _read_or_rebuild_membership_snapshot(
    local_export_dir: Path,
    timestamp: str,
    currencies: list[str],
    region_catalog: dict[str, dict[str, object]],
) -> dict[str, object]:
    # New format: membership lives inside the consolidated history CSV.
    history_root = _history_root_for(local_export_dir)
    manual_history = history_root / f"manual_prices_{timestamp}.xlsx"
    if not manual_history.exists():
        legacy_manual = history_root / f"manual_prices_{timestamp}.csv"
        if legacy_manual.exists():
            manual_history = legacy_manual
    if manual_history.exists():
        try:
            return _membership_snapshot_from_manual_prices(manual_history, region_catalog)
        except ValueError:
            # Early consolidated history could still keep regions in sidecar files.
            # Fall through to those legacy snapshots instead of forcing migration.
            pass

    # Legacy formats remain readable; no new sidecar membership JSON is written.
    legacy_snapshot = _membership_history_path(local_export_dir, timestamp)
    if legacy_snapshot.exists():
        return _read_membership_snapshot(legacy_snapshot)
    return _membership_snapshot_from_region_prices(
        local_export_dir,
        timestamp,
        currencies,
    )


def _region_catalog(regions_yaml: Path) -> dict[str, dict[str, object]]:
    """Load commercial metadata and locked membership for managed regions."""
    if not regions_yaml.exists():
        raise FileNotFoundError(f"Destination/region catalogue not found: {regions_yaml}")

    if regions_yaml.suffix.lower() in {".yaml", ".yml"}:
        raw_regions = region_destination_specs(regions_yaml)
        catalog: dict[str, dict[str, object]] = {}
        allowed_types = {"GLOBAL", "LARGE_REGION", "MEDIUM_REGION"}
        for code, spec in raw_regions.items():
            region_type = str(spec.get("partner_class", "")).strip().upper()
            product_name = str((spec.get("translations") or {}).get("en", "")).strip() or code
            countries = [_country_code(item) for item in (spec.get("members") or [])]
            countries = [item for item in countries if item]
            if region_type not in allowed_types:
                raise ValueError(
                    f"Region {code!r} has unsupported partner_class {region_type!r}. "
                    f"Expected one of: {', '.join(sorted(allowed_types))}."
                )
            if not countries:
                raise ValueError(f"Region {code!r} has no locked members in destinations.yaml.")
            catalog[code] = {
                "region_type": region_type,
                "region_product_name": product_name,
                "countries": countries,
                "parent_regions": list(spec.get("parent_regions") or []),
            }
        return catalog

    data = yaml.safe_load(regions_yaml.read_text(encoding="utf-8")) or {}
    regions = data.get("regions") or {}
    if not isinstance(regions, dict):
        raise ValueError("regions.yaml must contain a 'regions' mapping.")

    allowed_types = {"GLOBAL", "LARGE_REGION", "MEDIUM_REGION"}
    catalog: dict[str, dict[str, object]] = {}
    for raw_code, raw_spec in regions.items():
        code = _country_code(raw_code)
        if not code:
            continue
        if not isinstance(raw_spec, dict):
            raise ValueError(
                f"Region {code!r} must be a mapping with region_type, "
                "region_product_name and countries."
            )
        region_type = str(raw_spec.get("region_type", "")).strip().upper()
        product_name = str(raw_spec.get("region_product_name", "")).strip()
        countries = [_country_code(item) for item in (raw_spec.get("countries") or [])]
        countries = [item for item in countries if item]
        if region_type not in allowed_types:
            raise ValueError(
                f"Region {code!r} has unsupported region_type {region_type!r}. "
                f"Expected one of: {', '.join(sorted(allowed_types))}."
            )
        if not product_name:
            raise ValueError(f"Region {code!r} is missing region_product_name in regions.yaml.")
        if not countries:
            raise ValueError(f"Region {code!r} has no locked countries in regions.yaml.")
        catalog[code] = {
            "region_type": region_type,
            "region_product_name": product_name,
            "countries": countries,
        }
    return catalog


def _managed_region_codes(region_catalog: dict[str, dict[str, object]]) -> list[str]:
    return list(region_catalog.keys())


def _region_code_for_row(
    row: pd.Series,
    region_catalog: dict[str, dict[str, object]],
) -> str:
    for field in ("ISO", "PricingUnitIdUsed", "PricingRegionUsed", "Country"):
        candidate = _country_code(row.get(field, ""))
        if candidate in region_catalog:
            return candidate
    return ""



def _partner_destination_value(
    row: pd.Series,
    region_catalog: dict[str, dict[str, object]],
    ppg_country_names: dict[str, str],
) -> str:
    """Return the exact technical Destination key used by Amdocs.

    Countries use the canonical i18n name already stored in WS_PPG.csv.
    Regions use the stable technical region key from regions.yaml. The same
    function is used for every price CSV and the destination JSON is generated
    from the same active catalogue.
    """
    iso = _country_code(row.get("ISO", ""))

    if len(iso) == 2:
        destination = str(ppg_country_names.get(iso, "")).strip()
        if not destination:
            raise ValueError(
                f"Country {iso!r} is missing a canonical name in WS_PPG.csv."
            )
        return destination

    region_code = _region_code_for_row(row, region_catalog)
    if not region_code:
        raise ValueError(
            "Regional partner row could not be matched to regions.yaml. "
            f"ISO={row.get('ISO', '')!r}, Country={row.get('Country', '')!r}, "
            f"PricingUnitIdUsed={row.get('PricingUnitIdUsed', '')!r}, "
            f"PricingRegionUsed={row.get('PricingRegionUsed', '')!r}."
        )
    return region_code


def _membership_pairs(snapshot: dict[str, object]) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    regions = snapshot.get("regions", {})
    if not isinstance(regions, dict):
        return pairs
    for region, countries in regions.items():
        if not isinstance(countries, list):
            continue
        for country in countries:
            region_code = _country_code(region)
            country_code = _country_code(country)
            if region_code and country_code:
                pairs.add((region_code, country_code))
    return pairs


def _region_change_table(
    previous: dict[str, object],
    current: dict[str, object],
    *,
    previous_date: str,
    current_date: str,
) -> pd.DataFrame:
    previous_pairs = _membership_pairs(previous)
    current_pairs = _membership_pairs(current)
    rows: list[dict[str, str]] = []

    for region, country in sorted(current_pairs - previous_pairs):
        rows.append({
            "ChangeType": "Added",
            "Region": region,
            "CountryCode": country,
            "PreviousDate": previous_date,
            "CurrentDate": current_date,
        })
    for region, country in sorted(previous_pairs - current_pairs):
        rows.append({
            "ChangeType": "Removed",
            "Region": region,
            "CountryCode": country,
            "PreviousDate": previous_date,
            "CurrentDate": current_date,
        })

    return pd.DataFrame(
        rows,
        columns=[
            "ChangeType",
            "Region",
            "CountryCode",
            "PreviousDate",
            "CurrentDate",
        ],
    )



def _active_destination_codes(
    clean_tables: dict[str, tuple[pd.DataFrame, dict[str, int]]],
    region_catalog: dict[str, dict[str, object]],
) -> tuple[set[str], set[str]]:
    """Return country and region codes that survive final price filtering."""
    country_codes: set[str] = set()
    region_codes: set[str] = set()

    for merged, _removed_by_plan in clean_tables.values():
        for _, row in merged.iterrows():
            iso = _country_code(row.get("ISO", ""))
            if len(iso) == 2:
                country_codes.add(iso)
                continue

            region_code = _region_code_for_row(row, region_catalog)
            if not region_code:
                raise ValueError(
                    "Active regional price row cannot be matched to regions.yaml. "
                    f"ISO={row.get('ISO', '')!r}, Country={row.get('Country', '')!r}."
                )
            region_codes.add(region_code)

    return country_codes, region_codes


def _updated_destination_table(
    source_path: Path,
    membership_snapshot: dict[str, object],
    managed_regions: list[str],
    *,
    active_country_codes: set[str],
    active_region_codes: set[str],
    ppg_country_names: dict[str, str],
    country_translations: dict[str, dict[str, object]],
    region_translations: dict[str, dict[str, object]],
) -> list[object]:
    """Build the active destination catalogue from the final priced scope.

    The reviewed JSON is used only as a schema/template source. Active scope,
    technical Destination values and translations are overwritten from the
    authoritative current inputs.
    """
    if not source_path.exists():
        raise FileNotFoundError(f"Destination catalogue not found: {source_path}")

    if source_path.suffix.lower() in {".yaml", ".yml"}:
        source_data: list[dict[str, object]] = []
        for code, spec in destination_specs(source_path).items():
            translations = spec.get("translations") or {}
            source_data.append({
                "code": code,
                "dictionary": {"destination": dict(translations)},
                "regions": list(spec.get("parent_regions") or []),
            })
    else:
        source_data = json.loads(source_path.read_text(encoding="utf-8"))
        if not isinstance(source_data, list):
            raise ValueError("Destination table JSON must contain a list.")

    countries_map = membership_snapshot.get("countries", {})
    if not isinstance(countries_map, dict):
        countries_map = {}

    managed_set = set(managed_regions)
    source_by_code: dict[str, dict[str, object]] = {}
    source_order: list[str] = []
    for raw_item in source_data:
        if not isinstance(raw_item, dict):
            continue
        code = _country_code(raw_item.get("code", ""))
        if not code:
            continue
        if code in source_by_code:
            raise ValueError(f"Duplicate code {code!r} in destination source JSON.")
        source_by_code[code] = dict(raw_item)
        source_order.append(code)

    active_codes = set(active_country_codes) | set(active_region_codes)
    ordered_codes = [code for code in source_order if code in active_codes]
    ordered_codes.extend(sorted(active_codes - set(ordered_codes)))

    destination_table: list[object] = []
    for code in ordered_codes:
        item: dict[str, object] = dict(source_by_code.get(code, {}))
        item["code"] = code
        item.pop("regionType", None)
        item.pop("region_type", None)

        if code in active_country_codes:
            destination = str(ppg_country_names.get(code, "")).strip()
            if not destination:
                raise ValueError(
                    f"Active country {code!r} is missing from WS_PPG.csv."
                )
            translations = _required_translations(
                code,
                country_translations,
                kind="country",
            )
            item["destination"] = destination
            item["dictionary"] = {"destination": translations}

            existing = item.get("regions", [])
            existing_regions = (
                [str(region).strip() for region in existing if str(region).strip()]
                if isinstance(existing, list)
                else []
            )
            unmanaged = [
                region for region in existing_regions if region not in managed_set
            ]
            actual = countries_map.get(code, [])
            actual_set = set(actual if isinstance(actual, list) else [])
            actual_regions = [
                region for region in managed_regions if region in actual_set
            ]
            item["regions"] = unmanaged + actual_regions
        else:
            translations = _required_translations(
                code,
                region_translations,
                kind="region",
            )
            item["destination"] = code
            item["dictionary"] = {"destination": translations}
            if not isinstance(item.get("regions"), list) or not item.get("regions"):
                item["regions"] = ["GLOBAL"]

        destination_table.append(item)

    return destination_table


def _validate_destination_alignment(
    price_destinations: set[str],
    destination_table: list[object],
) -> None:
    json_destinations: list[str] = []
    for item in destination_table:
        if not isinstance(item, dict):
            raise ValueError("Destination JSON contains a non-object item.")
        if "regionType" in item or "region_type" in item:
            raise ValueError(
                "Destination JSON must not contain regionType/region_type."
            )
        destination = str(item.get("destination", "")).strip()
        if not destination:
            raise ValueError("Destination JSON contains an empty destination.")
        json_destinations.append(destination)

        dictionary = item.get("dictionary", {})
        translations = (
            dictionary.get("destination", {})
            if isinstance(dictionary, dict)
            else {}
        )
        missing = [
            language
            for language in REQUIRED_TRANSLATION_LANGUAGES
            if not isinstance(translations, dict)
            or not str(translations.get(language, "")).strip()
        ]
        if missing:
            raise ValueError(
                f"Destination {destination!r} is missing translations: "
                + ", ".join(missing)
            )

    duplicate_destinations = sorted(
        destination
        for destination in set(json_destinations)
        if json_destinations.count(destination) > 1
    )
    if duplicate_destinations:
        raise ValueError(
            "Duplicate destination keys in JSON: "
            + ", ".join(duplicate_destinations)
        )

    json_set = set(json_destinations)
    if price_destinations != json_set:
        missing_in_json = sorted(price_destinations - json_set)
        missing_in_prices = sorted(json_set - price_destinations)
        raise ValueError(
            "Price CSV destinations and destination JSON are not synchronized. "
            f"Missing in JSON: {missing_in_json}; "
            f"Missing in prices: {missing_in_prices}."
        )


def _currency_view(df: pd.DataFrame, currency: str) -> pd.DataFrame:
    """Create the legacy one-currency shape in memory from consolidated storage."""
    currency = normalize_currency(currency)
    out = df.copy()
    price_col = f"Price_{currency}"
    final_col = f"FinalPriceAfterPromo_{currency}"

    if price_col not in out.columns:
        raise ValueError(f"Consolidated pricing file is missing {price_col}.")
    out["Price"] = pd.to_numeric(out[price_col], errors="coerce")
    if final_col in out.columns:
        out["FinalPriceAfterPromo"] = pd.to_numeric(out[final_col], errors="coerce")
    else:
        out["FinalPriceAfterPromo"] = out["Price"]
    out["Currency"] = currency
    return out


def _split_canonical_price_book(
    df: pd.DataFrame,
    region_catalog: dict[str, dict[str, object]],
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Split one canonical price book into country and locked-region views."""
    region_codes = set(region_catalog)
    source = df.get("PricingSourceUsed", pd.Series("", index=df.index)).astype(str).str.strip().str.lower()
    iso = df.get("ISO", pd.Series("", index=df.index)).astype(str).str.strip().str.upper()
    unit = df.get("PricingUnitIdUsed", pd.Series("", index=df.index)).astype(str).str.strip().str.upper()
    region_mask = source.eq("region_max") | iso.isin(region_codes) | unit.isin(region_codes)
    return df.loc[~region_mask].copy(), df.loc[region_mask].copy()


def _load_export_tables(
    local_export_dir: Path,
    currencies: list[str],
    *,
    region_catalog: dict[str, dict[str, object]],
    timestamp: str | None = None,
) -> dict[str, tuple[pd.DataFrame, pd.DataFrame]]:
    """Load one canonical current/history price book and expose currency views.

    Legacy country + region sidecar files remain readable for old history.
    """
    tables: dict[str, tuple[pd.DataFrame, pd.DataFrame]] = {}
    if timestamp:
        root = _history_root_for(local_export_dir)
        consolidated = root / f"manual_prices_{timestamp}.xlsx"
        legacy_consolidated = root / f"manual_prices_{timestamp}.csv"
        legacy_region = root / f"region_prices_{timestamp}.csv"
    else:
        root = local_export_dir
        consolidated = root / "manual_prices_current.xlsx"
        legacy_consolidated = root / "manual_prices_current.csv"
        legacy_region = root / "region_prices_current.csv"

    if not consolidated.exists() and legacy_consolidated.exists():
        consolidated = legacy_consolidated

    if consolidated.exists():
        full_df = _read_required_pricing(consolidated)
        country_df, region_df = _split_canonical_price_book(full_df, region_catalog)
        # If this is an older consolidated country file with region rows still in
        # a sidecar, read the sidecar as a compatibility fallback.
        if region_df.empty and legacy_region.exists():
            region_df = _read_required_csv(legacy_region)
        for currency in currencies:
            tables[currency] = (
                _currency_view(country_df, currency),
                _currency_view(region_df, currency),
            )
        return tables

    # Pre-consolidation legacy EUR/USD history.
    for currency in currencies:
        if timestamp:
            currency_dir = _history_root_for(local_export_dir) / currency
            country_path = currency_dir / f"manual_prices_{timestamp}.csv"
            region_path = currency_dir / f"region_prices_{timestamp}.csv"
        else:
            currency_dir = local_export_dir / currency
            country_path = currency_dir / "manual_prices_current.csv"
            region_path = currency_dir / "region_prices_current.csv"
        tables[currency] = (_read_required_csv(country_path), _read_required_csv(region_path))
    return tables


def _shared_filter_rules(
    export_tables: dict[str, tuple[pd.DataFrame, pd.DataFrame]],
    allow_below_cost_keys: set[str] | None = None,
) -> set[str]:
    """
    Return price-scope keys that must be blocked consistently across currencies.

    Important:
    Regional country membership is already validated by
    define_region_prices.py and stored in PricingUnitCountriesUsed.
    Do not derive a global country exclusion list from individual country
    prices here, because that would incorrectly remove countries from valid
    regional packs.
    """
    shared_blocked_price_keys: set[str] = set()
    allowed = {str(key).strip().upper() for key in (allow_below_cost_keys or set()) if str(key).strip()}

    for country_prices, region_prices in export_tables.values():
        for df in (country_prices, region_prices):
            keys = _price_scope_keys(df)
            below_cost = _below_cost_mask(df) & ~keys.isin(allowed)
            shared_blocked_price_keys.update(
                key
                for key in keys.loc[below_cost]
                if key and not key.startswith("|")
            )

    return shared_blocked_price_keys


def _clean_partner_table(
    country_prices: pd.DataFrame,
    region_prices: pd.DataFrame,
    *,
    currency: str,
    shared_blocked_price_keys: set[str],
    allow_below_cost_keys: set[str] | None = None,
) -> tuple[pd.DataFrame, dict[str, int]]:
    frames = [df for df in (country_prices, region_prices) if not df.empty]
    merged = pd.concat(frames, ignore_index=True, sort=False) if frames else country_prices.copy()

    if "Plan" not in merged.columns:
        raise ValueError(f"Missing Plan column in {currency} export.")

    keys = _price_scope_keys(merged)
    allowed = {str(key).strip().upper() for key in (allow_below_cost_keys or set()) if str(key).strip()}
    below_cost = (
        (_below_cost_mask(merged) & ~keys.isin(allowed))
        | keys.isin(shared_blocked_price_keys)
    )
    removed_by_plan = (
        merged.loc[below_cost]
        .assign(_plan_key=_plan_key(merged.loc[below_cost, "Plan"]))
        .groupby("_plan_key")
        .size()
        .to_dict()
    )
    merged = merged.loc[~below_cost].copy()

    # Preserve PricingUnitCountriesUsed exactly as generated by the regional
    # eligibility logic. The regional generator has already checked every
    # included country against the regional max prices in both currencies.
    merged["Plan"] = merged["Plan"].map(partner_display_plan_label)
    return merged, removed_by_plan


def _partner_output_columns(df: pd.DataFrame) -> pd.DataFrame:
    return df.drop(columns=[col for col in PARTNER_DROP_COLUMNS if col in df.columns])


def _partner_ocs_countries(row: pd.Series) -> str:
    countries = _country_list(row.get("PricingUnitCountriesUsed", ""))
    if not countries:
        fallback = _country_code(row.get("ISO", ""))
        countries = [fallback] if fallback else []
    return "-".join(countries)


def _partner_ocs_offer_id(
    row: pd.Series,
    region_catalog: dict[str, dict[str, object]],
    destination_catalog: dict[str, dict[str, object]],
    configured_offer_ids: dict[str, dict[bool, str]],
) -> str:
    is_unlimited = str(row.get("Plan", "")).strip().lower() == "unlimited"
    iso = _country_code(row.get("ISO", ""))
    pricing_unit = _country_code(row.get("PricingUnitIdUsed", ""))

    # Country/mini-region rows are keyed by their commercial destination ID.
    # That destination explicitly declares its partner class in destinations.yaml.
    commercial_code = pricing_unit if pricing_unit in destination_catalog else iso
    if commercial_code in destination_catalog:
        offer_type = str(destination_catalog[commercial_code].get("partner_class", "")).strip().upper()
    else:
        region_code = _region_code_for_row(row, region_catalog)
        if region_code:
            offer_type = str(region_catalog[region_code].get("region_type", "")).strip().upper()
        elif len(iso) == 2:
            offer_type = "COUNTRY"
        else:
            raise ValueError(
                "Cannot determine OCS offer type for row. "
                f"ISO={row.get('ISO', '')!r}, PricingUnitIdUsed={row.get('PricingUnitIdUsed', '')!r}."
            )

    offer_map = configured_offer_ids.get(offer_type) or OCS_OFFER_IDS.get(offer_type)
    if not offer_map or is_unlimited not in offer_map:
        raise ValueError(
            f"No OCS offer ID configured for type {offer_type!r}, unlimited={is_unlimited}."
        )
    return offer_map[is_unlimited]

def _partner_number_text(value: object) -> str:
    if pd.isna(value):
        return ""
    number = pd.to_numeric(value, errors="coerce")
    if pd.notna(number):
        number = float(number)
        if number.is_integer():
            return str(int(number))
        return f"{number:.4f}".rstrip("0").rstrip(".")
    text = str(value if value is not None else "").strip()
    return "" if text.lower() == "nan" else text


def _partner_price_value(row: pd.Series) -> str:
    final_price = pd.to_numeric(row.get("FinalPriceAfterPromo", pd.NA), errors="coerce")
    if pd.notna(final_price):
        return _partner_number_text(final_price)
    return _partner_number_text(row.get("Price", ""))


def _partner_list_price_value(row: pd.Series) -> str:
    """Return the original price only when a promo changed the net price."""
    list_price = pd.to_numeric(row.get("Price", pd.NA), errors="coerce")
    net_price = pd.to_numeric(row.get("FinalPriceAfterPromo", pd.NA), errors="coerce")

    if pd.isna(list_price) or pd.isna(net_price):
        return ""

    # Price and FinalPriceAfterPromo are already expressed in the currency of
    # the current export file, so no cross-currency conversion is required.
    if abs(float(list_price) - float(net_price)) <= 1e-9:
        return ""

    return _partner_number_text(list_price)


def _round_partner_currency_price(value: object) -> str:
    """Round converted GBP prices upward to the next amount ending in .00 or .05."""
    number = pd.to_numeric(value, errors="coerce")
    if pd.isna(number):
        return ""
    import math
    cents = int(math.ceil(float(number) * 100 - 1e-9))
    rounded_cents = ((cents + 4) // 5) * 5
    return f"{rounded_cents / 100:.2f}"


def _gbp_partner_output(usd_output: pd.DataFrame, gbp_per_usd: float) -> pd.DataFrame:
    out = usd_output.copy()
    for column in ("price", "ListPrice"):
        raw = pd.to_numeric(out[column], errors="coerce")
        out[column] = raw.map(lambda value: _round_partner_currency_price(value * gbp_per_usd))
    return out


def build_currency_refresh_pack(
    source_zip: str | Path,
    zip_path: str | Path,
    exchange_rates: dict[str, float],
) -> Path:
    """Copy the last published pack and refresh only exchange-rate currencies.

    Existing USD/EUR files, destination data, and any other pack artifacts are
    copied byte-for-byte. Managed-currency files are recalculated from USD
    prices. This path deliberately bypasses pricing and eligibility validation.
    """
    source_zip, zip_path = Path(source_zip), Path(zip_path)
    if not source_zip.is_file():
        raise FileNotFoundError(f"Published partner pack not found: {source_zip}")
    rates = {str(code).strip().upper(): float(rate) for code, rate in exchange_rates.items()}
    if not rates or any(rate <= 0 for rate in rates.values()):
        raise ValueError("Enter a positive Use rate for each managed currency before creating a refresh pack.")

    with ZipFile(source_zip, "r") as source:
        members = {info.filename: source.read(info.filename) for info in source.infolist() if not info.is_dir()}
    usd_members = {
        name: payload for name, payload in members.items()
        if Path(name).name.startswith("TT_prices_USD_") and Path(name).suffix.lower() == ".csv"
    }
    if not usd_members:
        raise ValueError("The latest published pack has no USD package price tables.")

    for currency, gbp_per_usd in rates.items():
        if currency in {"USD", "EUR"}:
            raise ValueError(f"{currency} is a base price currency and cannot be refreshed as an exchange-rate currency.")
        for usd_name, payload in usd_members.items():
            package_suffix = Path(usd_name).name[len("TT_prices_USD_"):]
            currency_name = f"TT_prices_{currency}_{package_suffix}"
            usd_frame = pd.read_csv(io.BytesIO(payload))
            converted = _gbp_partner_output(usd_frame, gbp_per_usd)
            members[currency_name] = converted.to_csv(index=False).encode("utf-8")

    # Currency refresh leaves USD/EUR untouched, so the standard price-change
    # report is reset to an empty USD/EUR diff. FX-derived currencies are
    # intentionally excluded because their prices change with the applied rate.
    members["TT_price_changes.csv"] = pd.DataFrame(
        columns=list(PARTNER_DIFF_OUTPUT_COLUMNS)
    ).to_csv(index=False).encode("utf-8")

    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(zip_path, "w", compression=ZIP_DEFLATED) as output:
        for name, payload in members.items():
            output.writestr(name, payload)
    return zip_path



def _partner_price_output_columns(
    df: pd.DataFrame,
    region_catalog: dict[str, dict[str, object]],
    ppg_country_names: dict[str, str],
    destination_catalog: dict[str, dict[str, object]],
    configured_offer_ids: dict[str, dict[bool, str]],
) -> pd.DataFrame:
    out = pd.DataFrame(index=df.index)
    out["Destination"] = df.apply(
        lambda row: _partner_destination_value(
            row,
            region_catalog,
            ppg_country_names,
        ),
        axis=1,
    )
    out["ocsOfferValidityPeriod"] = df.get("Days", pd.Series("", index=df.index)).map(_partner_number_text)
    out["price"] = df.apply(_partner_price_value, axis=1)
    out["ListPrice"] = df.apply(_partner_list_price_value, axis=1)
    out["ocsCountries"] = df.apply(_partner_ocs_countries, axis=1)
    joined = out.join(df, how="left")
    out["ocsOfferId"] = joined.apply(
        lambda row: _partner_ocs_offer_id(row, region_catalog, destination_catalog, configured_offer_ids),
        axis=1,
    )
    out["ocsOfferLevelQuota"] = df.get("GB", pd.Series("", index=df.index)).map(_partner_number_text)
    unlimited_mask = df.get("Plan", pd.Series("", index=df.index)).astype(str).str.strip().str.lower().eq("unlimited")
    out.loc[unlimited_mask, "ocsOfferLevelQuota"] = "Unlimited"
    out["ocsOfferLevelQuotaUom"] = "G"
    out["ocsOfferValidityUnits"] = "D"
    return out.loc[:, list(PARTNER_PRICE_OUTPUT_COLUMNS)]


def _diff_compare_value(value: object) -> str:
    text = str(value if value is not None else "").strip()
    if text.lower() == "nan":
        return ""
    try:
        number = float(text)
        return f"{number:.4f}".rstrip("0").rstrip(".")
    except ValueError:
        return text


def _diff_key_for_row(row: pd.Series) -> str:
    return "|".join(_norm_key_value(row.get(col, "")) for col in PARTNER_DIFF_KEY_COLUMNS)


def _index_for_diff(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col in PARTNER_DIFF_KEY_COLUMNS:
        if col not in out.columns:
            out[col] = ""
    # Empty eligible snapshots must still support Added/Removed comparisons.
    out["_diff_key_base"] = out.apply(_diff_key_for_row, axis=1).astype(str)
    out["_diff_duplicate"] = out.groupby("_diff_key_base", dropna=False).cumcount().astype(str)
    out["_diff_key"] = out["_diff_key_base"] + "|" + out["_diff_duplicate"]
    return out.set_index("_diff_key", drop=False)


def _partner_diff_table(
    previous: pd.DataFrame,
    current: pd.DataFrame,
    *,
    currency: str,
    previous_date: str,
    current_date: str,
) -> pd.DataFrame:
    previous_indexed = _index_for_diff(previous)
    current_indexed = _index_for_diff(current)
    all_keys = sorted(set(previous_indexed.index) | set(current_indexed.index))
    rows: list[dict[str, object]] = []

    for key in all_keys:
        prev_row = previous_indexed.loc[key] if key in previous_indexed.index else None
        curr_row = current_indexed.loc[key] if key in current_indexed.index else None

        if prev_row is None:
            change_type = "Added"
        elif curr_row is None:
            change_type = "Removed"
        else:
            final_price_changed = (
                _diff_compare_value(prev_row.get("FinalPriceAfterPromo", ""))
                != _diff_compare_value(curr_row.get("FinalPriceAfterPromo", ""))
            )
            if not final_price_changed:
                continue
            change_type = "Changed"
            changed_fields = ["FinalPriceAfterPromo"]

        source = curr_row if curr_row is not None else prev_row
        changed_fields_text = "" if change_type != "Changed" else ", ".join(changed_fields)

        row: dict[str, object] = {
            "ChangeType": change_type,
            "Currency": currency,
            "PreviousDate": previous_date,
            "CurrentDate": current_date,
            "ChangedFields": changed_fields_text,
        }
        for col in PARTNER_DIFF_KEY_COLUMNS:
            row[col] = source.get(col, "") if source is not None else ""
        row["Country"] = source.get("Country", "") if source is not None else ""
        row.update({
            "PreviousPrice": prev_row.get("Price", "") if prev_row is not None else "",
            "CurrentPrice": curr_row.get("Price", "") if curr_row is not None else "",
            "PriceChange": _numeric_delta(prev_row, curr_row, "Price"),
            "PreviousFinalPriceAfterPromo": prev_row.get("FinalPriceAfterPromo", "") if prev_row is not None else "",
            "CurrentFinalPriceAfterPromo": curr_row.get("FinalPriceAfterPromo", "") if curr_row is not None else "",
            "FinalPriceAfterPromoChange": _numeric_delta(prev_row, curr_row, "FinalPriceAfterPromo"),
            "PreviousPromoCode": prev_row.get("PromoCode", "") if prev_row is not None else "",
            "CurrentPromoCode": curr_row.get("PromoCode", "") if curr_row is not None else "",
            "PreviousPricingUnitCountriesUsed": prev_row.get("PricingUnitCountriesUsed", "") if prev_row is not None else "",
            "CurrentPricingUnitCountriesUsed": curr_row.get("PricingUnitCountriesUsed", "") if curr_row is not None else "",
        })
        rows.append(row)

    return pd.DataFrame(rows, columns=list(PARTNER_DIFF_OUTPUT_COLUMNS))


def _numeric_delta(prev_row: pd.Series | None, curr_row: pd.Series | None, col: str) -> float | str:
    if prev_row is None or curr_row is None:
        return ""
    previous = pd.to_numeric(prev_row.get(col, ""), errors="coerce")
    current = pd.to_numeric(curr_row.get(col, ""), errors="coerce")
    if pd.isna(previous) or pd.isna(current):
        return ""
    return round(float(current) - float(previous), 4)



def build_partner_price_pack(
    local_export_dir: str | Path,
    zip_path: str | Path,
    *,
    currencies: Iterable[str] = CURRENCIES,
    run_date: datetime | None = None,
    compare_timestamp: str | None = None,
    current_timestamp: str | None = None,
    destination_table_json: str | Path | None = None,
    regions_yaml: str | Path | None = None,
    ppg_csv: str | Path | None = None,
    translations_xlsx: str | Path | None = None,
    allow_below_cost_keys: Iterable[str] | None = None,
    partner_exchange_rates: dict[str, float] | None = None,
) -> PartnerPackResult:
    local_export_dir = Path(local_export_dir)
    zip_path = Path(zip_path)
    run_date = run_date or datetime.now()
    current_timestamp = current_timestamp or run_date.strftime("%Y%m%d")
    # Resolve project root from this script location rather than from the
    # output directory depth. This makes the function safe when the local
    # export folder structure changes.
    script_dir = Path(__file__).resolve().parent
    project_root = script_dir.parent if script_dir.name.lower() == "automation" else script_dir

    destination_table_json = Path(
        destination_table_json
        or project_root / "inputs" / "destinations.yaml"
    )
    regions_yaml = Path(
        regions_yaml
        or project_root / "inputs" / "destinations.yaml"
    )
    ppg_csv = Path(
        ppg_csv
        or project_root / "inputs" / "WS_PPG.csv"
    )
    translations_xlsx = Path(
        translations_xlsx
        or project_root / "inputs" / "destinations.yaml"
    )

    # Authoritative current sources.
    ppg_country_names = _read_ppg_country_names(ppg_csv)
    country_translations, region_translations = _read_translation_catalog(
        translations_xlsx
    )
    region_catalog = _region_catalog(regions_yaml)
    all_destination_specs = destination_specs(regions_yaml)
    configured_offer_ids = partner_offer_ids(regions_yaml)
    managed_regions = _managed_region_codes(region_catalog)
    # Prefer the staged CSV when both formats exist. Pricing Editor writes
    # formula-backed XLSX workbooks whose cached formula results may be blank
    # until Excel recalculates; the CSV contains the editor's computed values.
    current_price_book = local_export_dir / "manual_prices_current.csv"
    if not current_price_book.exists():
        current_price_book = local_export_dir / "manual_prices_current.xlsx"
    current_frame = read_pricing_workbook(current_price_book) if current_price_book.suffix.lower() == ".xlsx" else pd.read_csv(current_price_book)
    pa_pending = current_frame.get("_PromoPlannerPAUnresolved", pd.Series(False, index=current_frame.index))
    if pa_pending.astype(str).str.lower().isin({"true", "1", "1.0"}).any():
        raise ValueError("PA adjustments below cost need approval in Preview & resolve, or disable PA for those destinations before creating a partner pack.")
    current_membership = _membership_snapshot_from_manual_prices(
        current_price_book,
        region_catalog,
    )

    if zip_path.suffix.lower() != ".zip":
        zip_path = zip_path / f"TT_prices_{run_date.strftime('%y%m%d')}.zip"
    zip_path.parent.mkdir(parents=True, exist_ok=True)

    results: list[PartnerPackFile] = []
    diff_results: list[PartnerPackDiffFile] = []
    normalized_currencies = [normalize_currency(currency) for currency in currencies]
    partner_exchange_rates = {normalize_currency(k): float(v) for k, v in (partner_exchange_rates or {}).items()}
    for currency, rate in partner_exchange_rates.items():
        if currency not in {"USD", "EUR", "GBP"} or rate <= 0:
            raise ValueError(f"Invalid partner exchange rate for {currency}: {rate}")

    allowed_below_cost_keys = {
        str(key).strip().upper()
        for key in (allow_below_cost_keys or [])
        if str(key).strip()
    }

    # Finalize/filter pricing first. The active destination catalogue is derived
    # only after these filters, so JSON cannot contain unpriced destinations.
    export_tables = _load_export_tables(
        local_export_dir,
        normalized_currencies,
        region_catalog=region_catalog,
    )
    shared_blocked_price_keys = _shared_filter_rules(
        export_tables,
        allow_below_cost_keys=allowed_below_cost_keys,
    )
    clean_tables: dict[str, tuple[pd.DataFrame, dict[str, int]]] = {}
    for currency, (country_prices, region_prices) in export_tables.items():
        clean_tables[currency] = _clean_partner_table(
            country_prices,
            region_prices,
            currency=currency,
            shared_blocked_price_keys=shared_blocked_price_keys,
            allow_below_cost_keys=allowed_below_cost_keys,
        )
        _validate_ppg_country_coverage(
            clean_tables[currency][0],
            ppg_country_names,
            currency=currency,
        )

    active_country_codes, active_region_codes = _active_destination_codes(
        clean_tables,
        region_catalog,
    )

    # Prepare every partner price CSV in memory first. Country Destination
    # always comes from WS_PPG.csv; region Destination is the YAML technical key.
    prepared_price_outputs: dict[tuple[str, str], pd.DataFrame] = {}
    prepared_removed_counts: dict[tuple[str, str], int] = {}
    price_destinations: set[str] = set()

    for currency in normalized_currencies:
        merged, removed_by_plan = clean_tables[currency]
        plan_values = _plan_key(merged["Plan"])
        for pack_name, source_plans in PARTNER_PLAN_PACKS:
            wanted = {
                partner_display_plan_label(plan).lower()
                for plan in source_plans
            }
            out = merged.loc[plan_values.isin(wanted)].copy()

            out["_sort_destination"] = out.apply(
                lambda row: _partner_destination_value(
                    row,
                    region_catalog,
                    ppg_country_names,
                ),
                axis=1,
            )
            out["_sort_plan"] = out.get(
                "Plan",
                pd.Series("", index=out.index),
            ).astype(str)
            out["_sort_days"] = pd.to_numeric(
                out.get("Days", pd.Series("", index=out.index)),
                errors="coerce",
            )
            out["_sort_gb"] = pd.to_numeric(
                out.get("GB", pd.Series("", index=out.index)),
                errors="coerce",
            )

            out = out.sort_values(
                [
                    "_sort_destination",
                    "_sort_plan",
                    "_sort_days",
                    "_sort_gb",
                ],
                kind="stable",
                na_position="last",
            ).drop(
                columns=[
                    "_sort_destination",
                    "_sort_plan",
                    "_sort_days",
                    "_sort_gb",
                ]
            )

            partner_out = _partner_price_output_columns(
                out,
                region_catalog,
                ppg_country_names,
                all_destination_specs,
                configured_offer_ids,
            )
            prepared_price_outputs[(currency, pack_name)] = partner_out
            prepared_removed_counts[(currency, pack_name)] = sum(
                int(removed_by_plan.get(plan.lower(), 0))
                for plan in source_plans
            )
            price_destinations.update(
                destination
                for destination in partner_out["Destination"].astype(str).str.strip()
                if destination
            )

    # GBP is an additional partner view derived from the authoritative USD
    # pack. The rate is expressed as GBP per USD, so USD prices multiply by it.
    if "GBP" in partner_exchange_rates and "USD" in normalized_currencies:
        gbp_rate = partner_exchange_rates["GBP"]
        for pack_name, _source_plans in PARTNER_PLAN_PACKS:
            prepared_price_outputs[("GBP", pack_name)] = _gbp_partner_output(
                prepared_price_outputs[("USD", pack_name)], gbp_rate
            )
            prepared_removed_counts[("GBP", pack_name)] = prepared_removed_counts[("USD", pack_name)]

    # Build JSON from exactly the same priced scope, then validate equality.
    destination_table = _updated_destination_table(
        destination_table_json,
        current_membership,
        managed_regions,
        active_country_codes=active_country_codes,
        active_region_codes=active_region_codes,
        ppg_country_names=ppg_country_names,
        country_translations=country_translations,
        region_translations=region_translations,
    )
    _validate_destination_alignment(price_destinations, destination_table)

    comparison_tables: dict[str, tuple[pd.DataFrame, dict[str, int]]] = {}
    if compare_timestamp:
        previous_tables = _load_export_tables(
            local_export_dir,
            normalized_currencies,
            region_catalog=region_catalog,
            timestamp=compare_timestamp,
        )
        previous_blocked_keys = _shared_filter_rules(previous_tables)
        for currency, (country_prices, region_prices) in previous_tables.items():
            comparison_tables[currency] = _clean_partner_table(
                country_prices,
                region_prices,
                currency=currency,
                shared_blocked_price_keys=previous_blocked_keys,
            )

    # Only after all validation passes do we create the ZIP.
    with ZipFile(zip_path, "w", compression=ZIP_DEFLATED) as zip_file:
        zip_file.writestr(
            DESTINATION_TABLE_MEMBER_NAME,
            json.dumps(destination_table, indent=2, ensure_ascii=False) + "\n",
        )

        if compare_timestamp:
            previous_membership = _read_or_rebuild_membership_snapshot(
                local_export_dir,
                compare_timestamp,
                normalized_currencies,
                region_catalog,
            )
            region_diff = _region_change_table(
                previous_membership,
                current_membership,
                previous_date=compare_timestamp,
                current_date=current_timestamp,
            )
            zip_file.writestr(
                REGION_CHANGES_MEMBER_NAME,
                region_diff.to_csv(index=False),
            )
            diff_results.append(
                PartnerPackDiffFile(
                    currency="ALL",
                    member_name=REGION_CHANGES_MEMBER_NAME,
                    rows_written=len(region_diff),
                )
            )

        for currency in normalized_currencies:
            for pack_name, source_plans in PARTNER_PLAN_PACKS:
                out = prepared_price_outputs[(currency, pack_name)]
                member_name = f"TT_prices_{currency}_{pack_name}.csv"
                zip_file.writestr(member_name, out.to_csv(index=False))
                results.append(
                    PartnerPackFile(
                        currency=currency,
                        pack=pack_name,
                        member_name=member_name,
                        rows_written=len(out),
                        rows_removed_below_cost=prepared_removed_counts[
                            (currency, pack_name)
                        ],
                    )
                )

        if "GBP" in partner_exchange_rates and "USD" in normalized_currencies:
            for pack_name, _source_plans in PARTNER_PLAN_PACKS:
                out = prepared_price_outputs[("GBP", pack_name)]
                member_name = f"TT_prices_GBP_{pack_name}.csv"
                zip_file.writestr(member_name, out.to_csv(index=False))
                results.append(PartnerPackFile(
                    currency="GBP", pack=pack_name, member_name=member_name,
                    rows_written=len(out), rows_removed_below_cost=prepared_removed_counts[("GBP", pack_name)],
                ))

        if compare_timestamp:
            # One currency-neutral partner change file contains the EUR and USD
            # price changes.  The Currency column identifies each row.
            currency_diffs: list[pd.DataFrame] = []
            for currency in normalized_currencies:
                if currency not in comparison_tables or currency not in clean_tables:
                    continue
                previous, _previous_removed = comparison_tables[currency]
                current, _current_removed = clean_tables[currency]
                currency_diffs.append(
                    _partner_diff_table(
                        _partner_output_columns(previous),
                        _partner_output_columns(current),
                        currency=currency,
                        previous_date=compare_timestamp,
                        current_date=current_timestamp,
                    )
                )

            if currency_diffs:
                diff = pd.concat(currency_diffs, ignore_index=True)
            else:
                diff = pd.DataFrame(columns=list(PARTNER_DIFF_OUTPUT_COLUMNS))

            member_name = "TT_price_changes.csv"
            zip_file.writestr(member_name, diff.to_csv(index=False))
            diff_results.append(
                PartnerPackDiffFile(
                    currency="ALL",
                    member_name=member_name,
                    rows_written=len(diff),
                )
            )

    return PartnerPackResult(
        zip_path=zip_path,
        files=results,
        diff_files=diff_results,
    )


def _find_current_local_export_dir(project_root: Path) -> Path:
    """Find the canonical current price-book directory."""
    preferred = project_root / "outputs" / "manual_prices" / "current"
    if (preferred / "manual_prices_current.xlsx").exists() or (preferred / "manual_prices_current.csv").exists():
        return preferred

    outputs_root = project_root / "outputs"
    if not outputs_root.exists():
        raise FileNotFoundError(f"Outputs directory not found: {outputs_root}")
    candidates = [
        path.parent
        for pattern in ("manual_prices_current.xlsx", "manual_prices_current.csv")
        for path in outputs_root.rglob(pattern)
        if path.is_file()
    ]
    unique = []
    seen = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved not in seen:
            unique.append(candidate)
            seen.add(resolved)
    if not unique:
        raise FileNotFoundError(
            "Could not find manual_prices_current.xlsx (or legacy CSV) under " + str(outputs_root)
        )
    if len(unique) > 1:
        options = "\n".join(f"  - {path}" for path in unique)
        raise RuntimeError(
            "More than one current pricing source directory was found. "
            "Pass local_export_dir explicitly. Candidates:\n" + options
        )
    return unique[0]


def main() -> None:
    script_dir = Path(__file__).resolve().parent
    project_root = script_dir.parent if script_dir.name.lower() == "automation" else script_dir

    local_export_dir = _find_current_local_export_dir(project_root)
    partner_pack_dir = project_root / "outputs" / "partner_packs"

    print(f"T-Travel project root: {project_root}")
    print(f"Current pricing source: {local_export_dir}")
    print(f"Partner pack output: {partner_pack_dir}")

    result = build_partner_price_pack(
        local_export_dir=local_export_dir,
        zip_path=partner_pack_dir,
    )

    print("\nPartner pack created successfully:")
    print(f"  {result.zip_path}")
    print("\nFiles in pack:")
    print(f"  {DESTINATION_TABLE_MEMBER_NAME}")
    for item in result.files:
        print(f"  {item.member_name} ({item.rows_written} rows)")
    for item in result.diff_files:
        print(f"  {item.member_name} ({item.rows_written} rows)")


if __name__ == "__main__":
    main()
