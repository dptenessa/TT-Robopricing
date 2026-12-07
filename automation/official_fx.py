from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import urllib.parse
from pathlib import Path
from typing import Any
from io import StringIO
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

try:
    from config import DEFAULT_EUR_TO_USD
except Exception:
    DEFAULT_EUR_TO_USD = 1.10


ECB_DAILY_XML_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
FRANKFURTER_ECB_API = "https://api.frankfurter.dev/v2/providers/ecb/rate"


@dataclass(frozen=True)
class OfficialFxRate:
    rate: float
    date: str
    source: str = "ECB"
    status: str = "online"
    fetched_at: str = ""
    error: str = ""

    @property
    def label(self) -> str:
        suffix = f" ({self.source} {self.date}, {self.status})"
        return f"{self.rate:.4f}{suffix}"


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fetch_frankfurter_ecb_rate(base: str, quote: str, timeout_seconds: float = 8.0) -> OfficialFxRate:
    base, quote = base.strip().lower(), quote.strip().lower()
    url = f"{FRANKFURTER_ECB_API}/{urllib.parse.quote(base)}/{urllib.parse.quote(quote)}"
    request = Request(url, headers={"User-Agent": "TT-Robopricing/1.0", "Accept": "application/json"})
    with urlopen(request, timeout=timeout_seconds) as response:
        data = json.loads(response.read().decode("utf-8"))
    rate = float(data["rate"])
    if rate <= 0:
        raise ValueError(f"Frankfurter returned an invalid {base.upper()}/{quote.upper()} rate.")
    return OfficialFxRate(rate=rate, date=str(data.get("date", "")), source="ECB via Frankfurter",
                          status="online", fetched_at=_now_utc())


def get_frankfurter_ecb_rate(
    base: str,
    quote: str,
    cache_path: str | Path | None = None,
    *,
    timeout_seconds: float = 8.0,
) -> OfficialFxRate:
    """Get a Frankfurter ECB-provider quote, falling back to a pair-specific cache."""
    pair = f"{base.strip().upper()}_{quote.strip().upper()}"
    try:
        rate = fetch_frankfurter_ecb_rate(base, quote, timeout_seconds)
        if cache_path is not None:
            path = Path(cache_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"pair": pair, **asdict(rate)}, indent=2), encoding="utf-8")
        return rate
    except Exception as exc:
        if cache_path is not None:
            try:
                data = json.loads(Path(cache_path).read_text(encoding="utf-8"))
                if data.get("pair") == pair:
                    return OfficialFxRate(rate=float(data["rate"]), date=str(data.get("date", "")),
                                          source=str(data.get("source", "ECB via Frankfurter")), status="cached",
                                          fetched_at=str(data.get("fetched_at", "")), error=str(exc))
            except Exception:
                pass
        raise RuntimeError(f"Frankfurter ECB lookup {pair} failed: {exc}") from exc


def _cube_attr(element: ET.Element, name: str) -> str | None:
    return element.attrib.get(name)


def parse_ecb_eur_usd_xml(xml_text: str) -> OfficialFxRate:
    root = ET.fromstring(xml_text)
    rate_date = ""
    usd_rate: float | None = None

    for element in root.iter():
        time_value = _cube_attr(element, "time")
        if time_value:
            rate_date = time_value

        if _cube_attr(element, "currency") == "USD":
            rate_value = _cube_attr(element, "rate")
            if rate_value is None:
                continue
            usd_rate = float(rate_value)
            break

    if usd_rate is None:
        raise ValueError("ECB feed did not contain a USD rate.")
    if not rate_date:
        raise ValueError("ECB feed did not contain a rate date.")

    return OfficialFxRate(
        rate=usd_rate,
        date=rate_date,
        source="ECB",
        status="online",
        fetched_at=_now_utc(),
    )


def parse_ecb_eur_currency_xml(xml_text: str, currency: str) -> OfficialFxRate:
    currency = str(currency or "").strip().upper()
    root = ET.fromstring(xml_text)
    rate_date = ""
    eur_per_usd: float | None = None
    eur_per_currency: float | None = None
    for element in root.iter():
        time_value = _cube_attr(element, "time")
        if time_value:
            rate_date = time_value
        code = _cube_attr(element, "currency")
        rate_value = _cube_attr(element, "rate")
        if code == "USD" and rate_value:
            eur_per_usd = float(rate_value)
        elif code == currency and rate_value:
            eur_per_currency = float(rate_value)
    if currency == "EUR":
        eur_per_currency = 1.0
    if eur_per_usd is None or eur_per_currency is None or not rate_date:
        raise ValueError(f"ECB feed did not contain rates for USD and {currency}.")
    return OfficialFxRate(rate=eur_per_currency / eur_per_usd, date=rate_date,
                          source="ECB", status="online", fetched_at=_now_utc())


def fetch_ecb_eur_currency(currency: str, timeout_seconds: float = 4.0) -> OfficialFxRate:
    request = Request(ECB_DAILY_XML_URL, headers={"User-Agent": "TT-Robopricing/1.0"})
    with urlopen(request, timeout=timeout_seconds) as response:
        xml_text = response.read().decode("utf-8")
    return parse_ecb_eur_currency_xml(xml_text, currency)


def parse_fed_h10_currency_html(html_text: str, currency: str) -> OfficialFxRate:
    """Parse the latest H.10 weekly rate, converting currency-per-USD to USD-per-unit."""
    import pandas as pd

    currency = str(currency or "").strip().upper()
    currency_names = {"GBP": "POUND", "EUR": "EURO", "JPY": "YEN", "CAD": "DOLLAR"}
    target = currency_names.get(currency, "")
    if not target:
        raise ValueError(f"Federal Reserve H.10 does not have a configured currency label for {currency}.")
    tables = pd.read_html(StringIO(html_text))
    for table in tables:
        if table.shape[1] < 3:
            continue
        columns = [str(value) for value in table.columns]
        if not any("COUNTRY" in value.upper() for value in columns):
            continue
        for _, row in table.iterrows():
            cells = [str(value).strip().upper() for value in row.tolist()]
            if target not in cells:
                continue
            date_columns = [value for value in table.columns if pd.to_datetime(str(value), errors="coerce") is not pd.NaT]
            if date_columns:
                rate_col = date_columns[-1]
                rate_date = str(pd.to_datetime(str(rate_col)).date())
            else:
                rate_col = table.columns[-1]
                rate_date = "current release"
            raw = pd.to_numeric(row[rate_col], errors="coerce")
            if pd.isna(raw) or float(raw) <= 0:
                raise ValueError(f"H.10 has no current rate for {currency}.")
            # H.10 quotes currency units per USD (non-starred), so invert to USD per currency.
            return OfficialFxRate(rate=1.0 / float(raw), date=rate_date,
                                  source="Federal Reserve H.10", status="online", fetched_at=_now_utc())
    raise ValueError(f"Federal Reserve H.10 did not contain a {currency} row.")


def fetch_fed_h10_currency(currency: str, timeout_seconds: float = 8.0) -> OfficialFxRate:
    request = Request(FED_H10_CURRENT_URL, headers={"User-Agent": "TT-Robopricing/1.0"})
    with urlopen(request, timeout=timeout_seconds) as response:
        html_text = response.read().decode("utf-8")
    return parse_fed_h10_currency_html(html_text, currency)


def get_fed_h10_currency(currency: str, cache_path: str | Path, *, timeout_seconds: float = 8.0) -> OfficialFxRate:
    """Fetch the current Fed rate, retaining and returning the last good rate on network failure."""
    cache_file = Path(cache_path)
    try:
        rate = fetch_fed_h10_currency(currency, timeout_seconds=timeout_seconds)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps({"currency": str(currency).upper(), **asdict(rate)}, indent=2), encoding="utf-8")
        return rate
    except Exception as exc:
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if str(data.get("currency", "")).upper() == str(currency).upper():
                return OfficialFxRate(rate=float(data["rate"]), date=str(data.get("date", "")),
                                      source=str(data.get("source", "Federal Reserve H.10")), status="cached",
                                      fetched_at=str(data.get("fetched_at", "")), error=str(exc))
        except Exception:
            pass
        raise RuntimeError(f"Federal Reserve H.10 fetch failed and no cached rate is available: {exc}") from exc


def fetch_ecb_eur_usd(timeout_seconds: float = 4.0) -> OfficialFxRate:
    return fetch_frankfurter_ecb_rate("EUR", "USD", timeout_seconds)


def load_cached_rate(cache_path: str | Path) -> OfficialFxRate | None:
    path = Path(cache_path)
    if not path.exists():
        return None
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return OfficialFxRate(
        rate=float(data["rate"]),
        date=str(data.get("date", "")),
        source=str(data.get("source", "ECB")),
        status="cached",
        fetched_at=str(data.get("fetched_at", "")),
        error=str(data.get("error", "")),
    )


def save_cached_rate(cache_path: str | Path, rate: OfficialFxRate) -> None:
    path = Path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(rate), indent=2), encoding="utf-8")


def get_official_eur_usd(
    cache_path: str | Path,
    *,
    fallback_rate: float = DEFAULT_EUR_TO_USD,
    timeout_seconds: float = 4.0,
) -> OfficialFxRate:
    try:
        rate = fetch_ecb_eur_usd(timeout_seconds=timeout_seconds)
        save_cached_rate(cache_path, rate)
        return rate
    except Exception as exc:
        cached = load_cached_rate(cache_path)
        if cached is not None:
            return OfficialFxRate(
                rate=cached.rate,
                date=cached.date,
                source=cached.source,
                status="cached",
                fetched_at=cached.fetched_at,
                error=str(exc),
            )
        return OfficialFxRate(
            rate=float(fallback_rate or DEFAULT_EUR_TO_USD),
            date="unavailable",
            source="ECB",
            status="fallback",
            fetched_at=_now_utc(),
            error=str(exc),
        )
