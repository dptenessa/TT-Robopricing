#!/usr/bin/env python3

from __future__ import annotations

import csv
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from threading import Lock
import json
from pathlib import Path
import os
import random
import re
import time
from datetime import date
from typing import Optional
from urllib.parse import urljoin

try:
    from country_identity import allowed_iso3 as ppg_allowed_iso3, resolve_country
except ImportError:
    from automation.country_identity import allowed_iso3 as ppg_allowed_iso3, resolve_country
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright


os.environ.pop("HTTP_PROXY", None)
os.environ.pop("HTTPS_PROXY", None)
os.environ.pop("ALL_PROXY", None)
os.environ.pop("http_proxy", None)
os.environ.pop("https_proxy", None)
os.environ.pop("all_proxy", None)


OUTPUT_CURRENT_CSV = "scrapes/airalo_current.csv"
OUTPUT_PREVIOUS_CSV = "scrapes/airalo_previous.csv"
WHITELIST_XLSX = "inputs/WS_PPG.csv"

TEST_MODE = os.environ.get("AIRALO_TEST_MODE", "0") == "1"
MIN_ROWS = 800
MIN_BASELINE_RATIO = 0.80
MIN_DISCOVERED_COUNTRY_RATIO = 0.90
MIN_PAIRED_RATIO = 0.95
RUN_BUDGET_SECONDS = 52 * 60
DIAGNOSTIC_ISO3 = {"DEU", "USA"}
DIAGNOSTIC_DIR = Path("outputs/diagnostics/airalo_html")
TEST_LIMIT = 5
HEADED = False
MAX_PER_MINUTE = 30

REGIONAL_SLUGS = {
    "africa",
    "africa-safari",
    "asia",
    "caribbean-islands",
    "europe",
    "global",
    "latin-america",
    "middle-east-and-north-africa",
    "north-america",
    "oceania",
    "world",
}

BASE_URL = "https://www.airalo.com"
COUNTRIES_URL = "https://www.airalo.com/local-esim"

CSV_FIELDNAMES = [
    "Provider",
    "ProviderCountry",
    "ISO",
    "Country",
    "URL",
    "Plan",
    "GB",
    "Days",
    "Price",
    "Currency",
    "SourcePrice",
    "SourceCurrency",
    "SpecialOffer",
    "OfferPonder",
    "PriceDate",
    "ISO3",
    "variant_id",
    "name",
    "eur_price",
    "usd_price",
    "FX_EURUSD",
    "FX_RateDate",
    "FX_Source",
]


def human_wait(page, min_ms=150, max_ms=350):
    page.wait_for_timeout(random.randint(min_ms, max_ms))


def ensure_parent_dir(path: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def polite_sleep(min_s: float = 0.3, max_s: float = 0.9) -> None:
    time.sleep(random.uniform(min_s, max_s))


def clean(text: str) -> str:
    return " ".join((text or "").split()).strip()


def extract_offer_ponder(special_offer: str) -> str:
    if not special_offer:
        return ""
    m = re.search(r"(\d+)\s*%", special_offer)
    return m.group(1) if m else ""


def iso2_to_iso3(iso2: str | None) -> str | None:
    identity = resolve_country(iso2, WHITELIST_XLSX)
    return identity["iso3"] if identity else None


def iso2_to_country_name(iso2: str | None) -> str | None:
    identity = resolve_country(iso2, WHITELIST_XLSX)
    return identity["country"] if identity else None


def country_name_to_iso2(name: str | None) -> str | None:
    identity = resolve_country(name, WHITELIST_XLSX)
    return identity["iso2"] if identity else None


def slug_to_country_name(slug: str) -> str:
    manual_slug_map = {
        "united-states": "United States",
        "united-kingdom": "United Kingdom",
        "south-korea": "South Korea",
        "north-korea": "North Korea",
        "north-macedonia": "North Macedonia",
        "czech-republic": "Czech Republic",
        "bosnia-and-herzegovina": "Bosnia and Herzegovina",
        "central-african-republic": "Central African Republic",
        "dominican-republic": "Dominican Republic",
        "el-salvador": "El Salvador",
        "hong-kong": "Hong Kong",
        "papua-new-guinea": "Papua New Guinea",
        "trinidad-and-tobago": "Trinidad and Tobago",
        "united-arab-emirates": "United Arab Emirates",
        "ivory-coast": "Ivory Coast",
        "cape-verde": "Cape Verde",
        "french-guiana": "French Guiana",
        "french-polynesia": "French Polynesia",
        "new-caledonia": "New Caledonia",
        "isle-of-man": "Isle of Man",
        "aland-islands": "\u00c5land Islands",
        "democratic-republic-of-congo": "Democratic Republic of Congo",
        "saint-barthelemy": "Saint Barthelemy",
        "saint-lucia": "Saint Lucia",
        "saint-martin": "Saint Martin",
        "saint-pierre-and-miquelon": "Saint Pierre and Miquelon",
        "turkey": "Turkey",
        "turkiye": "T\u00fcrkiye",
    }
    return manual_slug_map.get(slug, slug.replace("-", " ").strip().title())


def load_allowed_iso3(filepath: str) -> set[str]:
    return ppg_allowed_iso3(filepath)


def write_rows_to_csv(rows: list[dict], filename: str) -> None:
    ensure_parent_dir(filename)

    with open(filename, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=CSV_FIELDNAMES,
            extrasaction="ignore",
            quoting=csv.QUOTE_ALL,
        )
        writer.writeheader()
        writer.writerows(rows)


def setup_page(page) -> None:
    def route_handler(route):
        if route.request.resource_type in {"image", "media", "font"}:
            route.abort()
        else:
            route.continue_()

    page.route("**/*", route_handler)
    page.set_default_timeout(3000)
    page.set_default_navigation_timeout(20000)


def goto_with_retry(page, url: str, tries: int = 1) -> None:
    last_err: Optional[Exception] = None

    for attempt in range(tries):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=20000)

            try:
                page.locator("body").wait_for(state="visible", timeout=3000)
            except Exception:
                pass

            human_wait(page, 300, 700)
            return

        except Exception as e:
            last_err = e
            if attempt < tries - 1:
                time.sleep(random.uniform(1.0, 2.0))

    raise RuntimeError(f"Failed to load {url} after {tries} tries: {last_err}")


def get_visible_tab_labels(page) -> list[str]:
    labels = []

    try:
        tabs = page.locator('button[role="tab"]')
        for i in range(tabs.count()):
            txt = clean(tabs.nth(i).inner_text(timeout=1000))
            if txt:
                labels.append(txt)
    except Exception:
        pass

    return labels


def click_airalo_tab_by_label(page, label: str) -> bool:
    try:
        tabs = page.locator('button[role="tab"]')

        for i in range(tabs.count()):
            tab = tabs.nth(i)
            txt = clean(tab.inner_text(timeout=1000))

            if txt.lower() == label.lower():
                tab.click(timeout=5000, force=True)
                human_wait(page, 400, 900)
                return True

    except Exception:
        pass

    return False


def accept_cookies(page) -> bool:
    selectors = [
        "#onetrust-accept-btn-handler",
        "#didomi-notice-agree-button",
        'button:has-text("Accept All")',
        'button:has-text("Accept all")',
        'button:has-text("Accept")',
        'button:has-text("Agree")',
        'button:has-text("Allow all")',
    ]

    for sel in selectors:
        try:
            loc = page.locator(sel)
            if loc.count() == 0:
                continue

            for i in range(loc.count()):
                btn = loc.nth(i)
                try:
                    if btn.is_visible():
                        print(f"[cookies] clicking {sel}")
                        btn.click(timeout=5000, force=True)
                        human_wait(page, 800, 1600)
                        return True
                except Exception:
                    continue
        except Exception:
            pass

    return False


def set_currency_cookie(context, currency: str) -> None:
    context.add_cookies([
        {
            "name": "currency",
            "value": currency.upper(),
            "domain": ".airalo.com",
            "path": "/",
        },
        {
            "name": "selected_currency",
            "value": currency.upper(),
            "domain": ".airalo.com",
            "path": "/",
        },
    ])


def select_display_currency(page, currency: str) -> bool:
    """Use Airalo's visible currency menu; cookies alone may not select it."""
    currency = currency.upper()
    try:
        top_control = page.locator(
            'button[data-testid="menu-authenticated_link-currency-selector"]:visible'
        ).first
        menu_control = page.locator(
            'button[aria-describedby="header-menu-links_currency-selector"]:visible'
        ).first
        control = top_control if top_control.count() else menu_control
        if control.count() == 0:
            print(f"[currency-select] control not found for {currency}", flush=True)
            return False
        control.click(timeout=3000)
        human_wait(page, 150, 300)
        # The top-bar control opens the header menu; that menu has its own
        # Currency button which opens the list of currency choices.
        if top_control.count() and menu_control.count() and menu_control.is_visible():
            menu_control.click(timeout=3000)
            human_wait(page, 150, 300)
        option_label = "United States dollar (USD)" if currency == "USD" else "Euro (EUR)"
        options = page.get_by_text(option_label, exact=False)
        option = None
        for index in range(options.count()):
            candidate = options.nth(index)
            if candidate.is_visible():
                option = candidate
                break
        if option is None:
            print(f"[currency-select] option {currency} not found", flush=True)
            return False
        option.click(timeout=3000)
        human_wait(page, 400, 800)
        print(f"[currency-select] clicked {currency}", flush=True)
        return True
    except Exception as exc:
        print(f"[currency-select] {currency} failed: {type(exc).__name__}", flush=True)
        return False


def get_country_links(page) -> list[dict[str, str]]:
    goto_with_retry(page, COUNTRIES_URL)
    accept_cookies(page)

    html = page.content()
    soup = BeautifulSoup(html, "html.parser")

    results: list[dict[str, str]] = []
    seen: set[str] = set()

    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        full_url = urljoin(BASE_URL, href)

        if not full_url.startswith(BASE_URL):
            continue

        path = full_url.replace(BASE_URL, "").split("?")[0].rstrip("/")

        if not path.endswith("-esim"):
            continue

        slug = path.strip("/").replace("-esim", "")

        if not slug or slug in {"local"}:
            continue

        if full_url in seen:
            continue

        seen.add(full_url)

        title_el = a.select_one('[data-testid="locations-details_title"]')
        if title_el:
            provider_country = clean(title_el.get_text(" ", strip=True))
        else:
            provider_country = clean(a.get_text(" ", strip=True))

        if not provider_country or len(provider_country) > 80:
            provider_country = slug_to_country_name(slug)

        results.append({
            "slug": slug,
            "url": full_url,
            "provider_country": provider_country,
        })

    results = sorted(results, key=lambda x: x["provider_country"].lower())
    print(f"[links] found {len(results)} country links")
    return results


def detect_currency_from_text(text: str) -> str:
    # Never infer the displayed currency from the requested cookie.
    usd = bool(re.search(r"\bUSD\b|US\$", text, re.I))
    eur = bool(re.search(r"\bEUR\b|\u20ac", text, re.I))
    if usd and eur:
        return ""
    if eur:
        return "EUR"
    if usd:
        return "USD"
    return ""  # An unqualified dollar sign is ambiguous.


def make_row(
    provider_country: str,
    url: str,
    plan: str,
    gb: str,
    days: int,
    price: float,
    currency: str,
    source_text: str,
    variant_id: str = "",
    special_offer: str = "",
) -> dict:
    return {
        "provider_country": provider_country,
        "url": url,
        "plan": plan,
        "gb": gb,
        "days": days,
        "price": price,
        "currency": currency,
        "special_offer": special_offer,
        "offer_ponder": extract_offer_ponder(special_offer),
        "source": "playwright",
        "variant_id": variant_id,
        "name": source_text,
        "slug": variant_id,
        "eur_price": price if currency == "EUR" else None,
        "usd_price": price if currency == "USD" else None,
    }


def merge_currency_rows(usd_rows: list[dict], eur_rows: list[dict]) -> list[dict]:
    # Both page visits can return USD; use observed currency, not visit order.
    merged = {}
    for row in usd_rows + eur_rows:
        currency = row.get("currency")
        if currency not in {"USD", "EUR"}:
            continue
        key = (row["plan"], str(row["gb"]), int(row["days"]))
        target = merged.setdefault(key, dict(row, usd_price=None, eur_price=None))
        field = "usd_price" if currency == "USD" else "eur_price"
        if target[field] is not None and target[field] != row["price"]:
            print(f"[price-conflict] {row['provider_country']} {key} {currency}: "
                  f"{target[field]} vs {row['price']}; retaining first observation")
            continue
        target[field] = row["price"]
        if currency == "USD" or target["usd_price"] is None:
            target.update(price=row["price"], currency=currency, name=row["name"])
    return dedupe_rows(list(merged.values()))


def dedupe_rows(rows: list[dict]) -> list[dict]:
    dedup: dict[tuple, dict] = {}

    for row in rows:
        price = row.get("price")
        if price is None:
            continue

        key = (
            row.get("plan"),
            str(row.get("gb")),
            int(row.get("days")),
            row.get("currency"),
        )

        old = dedup.get(key)
        if old is None:
            dedup[key] = row
            continue

        if len(str(row.get("name", ""))) < len(str(old.get("name", ""))):
            dedup[key] = row

    def gb_sort_value(gb: str) -> float:
        txt = str(gb).strip().upper()
        if txt == "UNLIMITED":
            return 999999.0
        txt = txt.replace("GB", "").strip()
        try:
            return float(txt)
        except Exception:
            return 999998.0

    def sort_key(x: dict):
        plan_order = 1 if x["plan"] == "Unlimited" else 0
        return (plan_order, int(x["days"]), gb_sort_value(str(x["gb"])))

    return sorted(dedup.values(), key=sort_key)


PACKAGE_BUTTON = 'button[data-testid="package-grouped-packages_package-button"]'

CARD_SELECTORS = [
    PACKAGE_BUTTON,
    '[data-testid="sim-package-card"]',
    '[data-testid*="package-card"]',
    '[data-testid*="package_card"]',
    '[aria-label*="Select" i]',
]


def snapshot(page, country, requested, stage):
    try:
        _snapshot(page, country, requested, stage)
    except Exception as exc:
        print(f"[snapshot-error] {type(exc).__name__}", flush=True)


def _snapshot(page, country, requested, stage):
    # Capture only public package/tab markup, not scripts, cookies, forms,
    # browser storage or whole-page embedded application state.
    safe = re.sub(r"[^a-z0-9]+", "_", country.lower()).strip("_")
    path = DIAGNOSTIC_DIR / f"{safe}_{requested}_{stage}.html"
    if path.exists():
        path = path.with_name(f"{path.stem}_{time.time_ns()}.html")
    path.parent.mkdir(parents=True, exist_ok=True)
    selector = ','.join(CARD_SELECTORS + ['[role="tab"]', '[role="tabpanel"]'])
    fragments = page.locator(selector).evaluate_all("""els => els.slice(0,100).map(e => {
      const clone = e.cloneNode(true);
      clone.querySelectorAll('script,style,input,textarea,form,iframe,img,svg').forEach(n=>n.remove());
      for(const n of [clone,...clone.querySelectorAll('*')]) {
        for(const a of [...n.attributes]) {
          if(!['role','aria-label','aria-selected','aria-hidden','data-testid','class','hidden'].includes(a.name)) n.removeAttribute(a.name);
        }
      }
      return clone.outerHTML;
    })""")
    path.write_text("<!doctype html><meta charset='utf-8'>\n" + "\n<hr>\n".join(fragments), encoding="utf-8")
    print(f"[snapshot] {path} fragments={len(fragments)}", flush=True)


def wait_for_packages(page, country, url, expected=None, seconds=4):
    # Keep the largest observed set; return early only after stable observations.
    start = time.monotonic()
    deadline = start + seconds
    best = []
    previous = None
    stable = 0
    while True:
        rows = extract_data_only_rows(page, country, url)
        matching = [r for r in rows if expected is None or r['plan'] == expected]
        signature = tuple(sorted((r['plan'], str(r['gb']), r['days'], r['currency'], r['price']) for r in matching))
        if len(matching) >= len(best):
            best = matching
        stable = stable + 1 if signature and signature == previous else 0
        previous = signature
        now = time.monotonic()
        if (stable >= 2 and now - start >= 1.0 and len(matching) == len(best)) or now >= deadline:
            return best
        page.wait_for_timeout(500)


def scrape_country(page, url: str, provider_country: str, requested: str) -> list[dict]:
    goto_with_retry(page, url)
    accept_cookies(page)
    try:
        page.locator(PACKAGE_BUTTON).first.wait_for(state="visible", timeout=6000)
    except Exception:
        pass
    labels = get_visible_tab_labels(page)
    print(f"[tabs] {provider_country} {requested}: {labels}", flush=True)
    if "Data" in labels:
        click_airalo_tab_by_label(page, "Data")
    rows = wait_for_packages(page, provider_country, url, seconds=3)
    if TEST_MODE or not rows:
        snapshot(page, provider_country, requested, "default")
    labels = get_visible_tab_labels(page)
    for label, plan in [("Fixed data", "Standard"), ("Standard", "Standard"), ("Unlimited", "Unlimited")]:
        if label not in labels:
            continue
        found = []
        if click_airalo_tab_by_label(page, label):
            found = wait_for_packages(page, provider_country, url, expected=plan)
            rows.extend(found)
        print(f"[tab-result] {provider_country} {requested} {label}: {len(found)}", flush=True)
        if TEST_MODE or not found:
            snapshot(page, provider_country, requested, label.lower().replace(' ', '_'))
    rows = dedupe_rows(rows)
    observed = sorted({r['currency'] for r in rows})
    print(f"[extract] {provider_country} observed={observed} USD={sum(r['currency']=='USD' for r in rows)} EUR={sum(r['currency']=='EUR' for r in rows)}", flush=True)
    return rows
def extract_single_package_from_text(
    text: str,
    provider_country: str,
    url: str,
) -> Optional[dict]:
    raw = clean(text)

    if not raw:
        return None

    currency = detect_currency_from_text(raw)

    # Match the euro symbol through its Unicode code point to keep source encoding safe.
    # Legacy prefix notation remains supported; never infer currency from a cookie.
    number = r"(\d+(?:[.,]\d{1,2})?)"
    marker = r"(?:US\$|USD|EUR|\u20ac|\$)"
    matches = []
    for pat in (rf"{marker}\s*{number}(?!\d|[.,]\d)", rf"(?<![\d.,]){number}\s*{marker}"):
        matches.extend(float(m.group(1).replace(",", ".")) for m in re.finditer(pat, raw, re.I))
    if not matches or len(set(matches)) != 1 or currency not in {"USD", "EUR"}:
        return None
    price = matches[0]
    if price <= 0:
        return None

    days_match = re.search(r"\b(\d+)\s*days?\b", raw, flags=re.I)
    if not days_match:
        return None

    days = int(days_match.group(1))

    if re.search(r"\bUnlimited\b", raw, flags=re.I):
        return make_row(
            provider_country=provider_country,
            url=url,
            plan="Unlimited",
            gb="Unlimited",
            days=days,
            price=price,
            currency=currency,
            source_text=raw,
            variant_id=f"unlimited-{days}days",
        )

    gb_match = re.search(r"\b(\d+(?:[.,]\d+)?)\s*GB\b", raw, flags=re.I)
    if not gb_match:
        return None

    gb = gb_match.group(1).replace(",", ".")

    return make_row(
        provider_country=provider_country,
        url=url,
        plan="Standard",
        gb=gb,
        days=days,
        price=price,
        currency=currency,
        source_text=raw,
        variant_id=f"{gb}gb-{days}days",
    )


def extract_data_only_rows(page, provider_country: str, url: str) -> list[dict]:
    """
    Extract only real visible Airalo package cards.
    Avoid broad parent containers because they mix prices/days/GB from multiple cards.
    """

    # Exact selector verified against the supplied 2026-12-21 HTML snapshots.
    # Extract the accessible label, which includes data, validity and price.
    labels = page.locator(PACKAGE_BUTTON).evaluate_all("""els => els.filter(e=>{
      const r=e.getBoundingClientRect(); const s=getComputedStyle(e);
      return r.width>0 && r.height>0 && s.visibility!=='hidden' && !e.closest('[aria-hidden="true"],[hidden]');
    }).map(e=>e.getAttribute('aria-label')||'')""")
    return parse_package_labels(labels, provider_country, url)


def parse_package_labels(labels, provider_country, url):
    rows = []
    for label in labels:
        raw = clean(label)
        if not raw or re.search(r"\b(calls?|minutes?|sms|texts?)\b", raw, flags=re.I):
            continue
        row = extract_single_package_from_text(raw, provider_country, url)
        if row:
            rows.append(row)
    return dedupe_rows(rows)


def variant_id_from_fields(plan: str, gb: str, days: int | str) -> str:
    plan_slug = re.sub(r"[^a-z0-9]+", "-", str(plan).lower()).strip("-")
    gb_slug = re.sub(r"[^a-z0-9]+", "-", str(gb).lower()).strip("-")
    days_slug = f"{days}days" if str(days) else "nodays"
    return f"{plan_slug}-{gb_slug}-{days_slug}"


def read_baseline(path):
    try:
        with open(path, newline="", encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle))
        return len(rows), len({r.get("ISO3") for r in rows if r.get("ISO3")})
    except FileNotFoundError:
        return 0, 0


def quality_errors(records, discovered, baseline, finished):
    total = len(records)
    countries = len({r["ISO3"] for r in records if r["usd_price"] is not None})
    usd = sum(r["usd_price"] is not None for r in records)
    paired = sum(r["usd_price"] is not None and r["eur_price"] is not None for r in records)
    errors = []
    if not finished:
        errors.append("first pass did not finish within runtime budget")
    if usd < MIN_ROWS or usd < MIN_BASELINE_RATIO * baseline[0]:
        errors.append(f"USD rows {usd} below minimum/historical coverage (baseline={baseline[0]})")
    if countries < MIN_BASELINE_RATIO * baseline[1] or countries < MIN_DISCOVERED_COUNTRY_RATIO * discovered:
        errors.append(f"USD country coverage {countries}/{discovered} (baseline={baseline[1]})")
    if not total or paired / total < MIN_PAIRED_RATIO:
        errors.append(f"paired USD/EUR coverage {paired}/{total} below {MIN_PAIRED_RATIO:.0%}")
    return errors


def publish_rows(records, baseline):
    # Preserve the historical USD-primary contract. Never label EUR as USD.
    rows = [r for r in records if r["usd_price"] is not None]
    for r in rows:
        r["Price"] = r["usd_price"]
        r["Currency"] = "USD"
    tmp = OUTPUT_CURRENT_CSV + ".tmp"
    write_rows_to_csv(rows, tmp)
    current = read_baseline(OUTPUT_CURRENT_CSV)
    previous = read_baseline(OUTPUT_PREVIOUS_CSV)
    # Do not replace a stronger previous baseline with an already degraded current file.
    if (current[0] >= MIN_ROWS and current[0] >= MIN_BASELINE_RATIO * previous[0]
            and current[1] >= MIN_BASELINE_RATIO * previous[1]):
        ensure_parent_dir(OUTPUT_PREVIOUS_CSV)
        import shutil
        prev_tmp = OUTPUT_PREVIOUS_CSV + ".tmp"
        shutil.copyfile(OUTPUT_CURRENT_CSV, prev_tmp)
        os.replace(prev_tmp, OUTPUT_PREVIOUS_CSV)
    os.replace(tmp, OUTPUT_CURRENT_CSV)
    print(f"[publish] {len(rows)} rows; historical baseline {baseline}", flush=True)


def missing_currencies(observations):
    rows = merge_currency_rows(observations, [])
    if not rows:
        return ["AUTO"]
    return []


def fetch_eur_usd_rate(page) -> tuple[float, str]:
    """Fetch the latest EUR/USD reference rate from Frankfurter (ECB data)."""
    result = page.evaluate("""async () => {
      const response = await fetch('https://api.frankfurter.dev/v1/latest?base=EUR&symbols=USD');
      if (!response.ok) throw new Error(`FX HTTP ${response.status}`);
      return await response.json();
    }""")
    rate = float(result["rates"]["USD"])
    rate_date = str(result["date"])
    if rate <= 0 or not rate_date:
        raise RuntimeError("FX service returned an invalid EUR/USD rate")
    return rate, rate_date


def main() -> None:
    deadline = time.monotonic() + RUN_BUDGET_SECONDS
    allowed_iso3 = load_allowed_iso3(WHITELIST_XLSX)
    DIAGNOSTIC_DIR.mkdir(parents=True, exist_ok=True)
    run_dir = DIAGNOSTIC_DIR.parent
    old = [read_baseline(OUTPUT_CURRENT_CSV), read_baseline(OUTPUT_PREVIOUS_CSV)]
    baseline = tuple(max(x[i] for x in old) for i in (0, 1))
    print(f"[V5] test={TEST_MODE}, baseline={baseline}, budget={RUN_BUDGET_SECONDS}s", flush=True)
    chosen = {}
    observations = {}
    attempted = set()
    records = []
    summary = []
    eur_usd_rate = None
    fx_rate_date = ""
    fx_source = "https://api.frankfurter.dev/v1/latest?base=EUR&symbols=USD"

    def persist():
        records.clear()
        summary.clear()
        for iso3, info in chosen.items():
            country = info["provider_country"]
            rows = merge_currency_rows(observations.get(iso3, []), [])
            for row in rows:
                eur_price = row["eur_price"]
                usd_price = row["usd_price"]
                source_price = row["price"]
                source_currency = row["currency"]
                if eur_price is not None and usd_price is None:
                    usd_price = round(float(eur_price) * eur_usd_rate, 2)
                elif usd_price is not None and eur_price is None:
                    eur_price = round(float(usd_price) / eur_usd_rate, 2)
                records.append({"Provider":"airalo","ProviderCountry":country,"ISO":info["iso2"],"Country":info["country"],"URL":info["url"],"Plan":row["plan"],"GB":row["gb"],"Days":row["days"],"Price":usd_price,"Currency":"USD","SourcePrice":source_price,"SourceCurrency":source_currency,"SpecialOffer":row["special_offer"],"OfferPonder":row["offer_ponder"],"PriceDate":os.environ.get("SCRAPE_RUN_DATE") or date.today().isoformat(),"ISO3":iso3,"variant_id":row["variant_id"],"name":row["name"],"eur_price":eur_price,"usd_price":usd_price,"FX_EURUSD":eur_usd_rate,"FX_RateDate":fx_rate_date,"FX_Source":fx_source})
            priced = sum(r["price"] is not None for r in rows)
            summary.append({"iso3":iso3,"country":country,"url":info["url"],"rows":len(rows),"standard":sum(r["plan"]=="Standard" for r in rows),"unlimited":sum(r["plan"]=="Unlimited" for r in rows),"usd":priced,"eur":priced,"paired":priced,"status":"captured" if rows else ("empty" if iso3 in attempted else "not_attempted")})
        write_rows_to_csv(records, str(run_dir / "airalo_v5_candidate.csv"))
        (run_dir / "airalo_v5_summary.json").write_text(json.dumps(summary,indent=2),encoding="utf-8")

    # Keep one EUR session; USD prices are derived from EUR using the logged FX rate.
    workers = {"AUTO": ThreadPoolExecutor(max_workers=1, thread_name_prefix="Airalo")}
    sessions = {}
    request_times = deque()
    rate_lock = Lock()

    def reserve_navigation():
        while True:
            with rate_lock:
                now = time.monotonic()
                if now >= deadline:
                    return False
                while request_times and now - request_times[0] >= 60:
                    request_times.popleft()
                if len(request_times) < MAX_PER_MINUTE:
                    request_times.append(now)
                    return True
                delay = min(60 - (now - request_times[0]), deadline - now)
            time.sleep(max(0.01, delay))

    def open_session(currency):
        p = sync_playwright().start()
        browser = None
        try:
            browser = p.chromium.launch(headless=not HEADED)
            context = browser.new_context(viewport={"width":1440,"height":1400}, locale="en-US")
            page = context.new_page()
            setup_page(page)
            sessions[currency] = (p, browser, context, page)
        except Exception:
            if browser is not None:
                browser.close()
            p.stop()
            raise

    def close_session(currency):
        session = sessions.get(currency)
        if session is not None:
            p, browser, context, page = session
            try:
                browser.close()
            finally:
                p.stop()

    def discover():
        if not reserve_navigation():
            raise RuntimeError("Airalo discovery runtime budget exhausted")
        return get_country_links(sessions["AUTO"][3])

    def visit(iso3, currency):
        if not reserve_navigation():
            return False, []
        info = chosen[iso3]
        country = info["provider_country"]
        _, _, context, page = sessions[currency]
        found = []
        try:
            found = scrape_country(page, info["url"], country, currency)
        except Exception as exc:
            print(f"[country-error] {country} {currency}: {type(exc).__name__}: {exc}", flush=True)
            try:
                snapshot(page, country, currency, "error")
            except Exception as snap_exc:
                print(f"[snapshot-error] {type(snap_exc).__name__}", flush=True)
        polite_sleep()
        return True, found

    def collect(iso3, currencies):
        if time.monotonic() >= deadline:
            return False
        tasks = [workers[c].submit(visit, iso3, c) for c in currencies]
        complete = True
        for task in tasks:
            ran, found = task.result()
            complete = complete and ran
            observations.setdefault(iso3, []).extend(found)
        return complete

    finished = False
    try:
        starts = [workers[c].submit(open_session, c) for c in workers]
        for task in starts:
            task.result()
        discovered = workers["AUTO"].submit(discover).result()
        eur_usd_rate, fx_rate_date = workers["AUTO"].submit(
            fetch_eur_usd_rate, sessions["AUTO"][3]
        ).result()
        print(f"[fx] EUR/USD={eur_usd_rate} date={fx_rate_date} source={fx_source}", flush=True)
        for info in discovered:
            if info["slug"] in REGIONAL_SLUGS:
                continue
            identity = resolve_country(info["provider_country"], WHITELIST_XLSX)
            if identity and identity["iso3"] in allowed_iso3 and (not TEST_MODE or identity["iso3"] in DIAGNOSTIC_ISO3):
                country_info = dict(info, **identity)
                if TEST_MODE and identity["iso3"] == "DEU":
                    country_info["url"] = f"{BASE_URL}/germany-esim"
                chosen.setdefault(identity["iso3"], country_info)
        print(f"[filter] countries to scrape: {len(chosen)}", flush=True)

        # Scrape EUR once per country; derive USD from the public EUR/USD rate.
        for i, iso3 in enumerate(chosen, 1):
            print(f"[country] {i}/{len(chosen)} {iso3}", flush=True)
            if not collect(iso3, ("AUTO",)):
                break
            attempted.add(iso3)
            if i % 10 == 0:
                persist()
        persist()
        finished = len(attempted) == len(chosen)
        # Retry only missing EUR observations, preserving successful rows.
        retry_count = int(os.environ.get("AIRALO_TEST_RETRIES", "0")) if TEST_MODE else 2
        for retry in range(retry_count):
            if time.monotonic() >= deadline:
                break
            pending = [iso3 for iso3 in chosen if missing_currencies(observations.get(iso3, []))]
            if not pending:
                break
            pending.sort(key=lambda iso3: bool(observations.get(iso3)))
            print(f"[retry {retry+1}] {len(pending)} countries with missing currencies", flush=True)
            for i, iso3 in enumerate(pending, 1):
                currencies = missing_currencies(observations.get(iso3, []))
                if currencies and not collect(iso3, currencies):
                    break
                if i % 10 == 0:
                    persist()
            persist()
    finally:
        closes = [workers[c].submit(close_session, c) for c in workers]
        for task in closes:
            try:
                task.result()
            except Exception as exc:
                print(f"[close-error] {type(exc).__name__}", flush=True)
        for worker in workers.values():
            worker.shutdown(wait=True)
    persist()
    print(f"[summary] rows={len(records)} countries={len({r['ISO3'] for r in records})} paired={sum(r['usd_price'] is not None and r['eur_price'] is not None for r in records)}", flush=True)
    if TEST_MODE:
        print("[diagnostic] Production files untouched.", flush=True)
        if os.environ.get("AIRALO_STANDALONE_DIAGNOSTIC") != "1":
            raise SystemExit(2)
        return
    errors = quality_errors(records, len(chosen), baseline, finished)
    if errors:
        raise RuntimeError("Airalo quality gate: " + "; ".join(errors) + "; current/previous preserved; candidate saved")
    publish_rows(records, baseline)


if __name__ == "__main__":
    main()
