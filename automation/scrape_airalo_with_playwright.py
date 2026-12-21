#!/usr/bin/env python3

from __future__ import annotations

import csv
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

TEST_MODE = True  # V4 diagnostic build: do not disable until reviewed.
DIAGNOSTIC_ISO3 = {"AFG", "ALB", "DEU", "USA", "JPN"}
DIAGNOSTIC_DIR = Path("outputs/diagnostics/airalo_html")
TEST_LIMIT = 5
HEADED = False
CURRENCY = "USD"
MAX_PER_MINUTE = 60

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
    "SpecialOffer",
    "OfferPonder",
    "PriceDate",
    "ISO3",
    "variant_id",
    "name",
    "eur_price",
    "usd_price",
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
        "aland-islands": "Åland Islands",
        "democratic-republic-of-congo": "Democratic Republic of Congo",
        "saint-barthelemy": "Saint Barthelemy",
        "saint-lucia": "Saint Lucia",
        "saint-martin": "Saint Martin",
        "saint-pierre-and-miquelon": "Saint Pierre and Miquelon",
        "turkey": "Turkey",
        "turkiye": "Türkiye",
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

    human_wait(page, 800, 1600)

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
    eur = bool(re.search(r"\bEUR\b|€", text, re.I))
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
    deadline = time.monotonic() + seconds
    best = []
    while True:
        rows = extract_data_only_rows(page, country, url)
        matching = [r for r in rows if expected is None or r['plan'] == expected]
        if len(matching) > len(best):
            best = matching
        if time.monotonic() >= deadline:
            return best
        page.wait_for_timeout(500)


def scrape_country(page, url: str, provider_country: str, requested: str) -> list[dict]:
    goto_with_retry(page, url)
    accept_cookies(page)
    rows = []
    try:
        page.locator(PACKAGE_BUTTON).first.wait_for(state="visible", timeout=6000)
    except Exception:
        pass
    labels = get_visible_tab_labels(page)
    print(f"[tabs] {provider_country} {requested}: {labels}", flush=True)
    if "Data" in labels:
        click_airalo_tab_by_label(page, "Data")
    rows.extend(wait_for_packages(page, provider_country, url, seconds=3))
    snapshot(page, provider_country, requested, "default")
    labels = get_visible_tab_labels(page)
    for label, plan in [("Fixed data", "Standard"), ("Standard", "Standard"), ("Unlimited", "Unlimited")]:
        if label not in labels:
            continue
        if click_airalo_tab_by_label(page, label):
            found = wait_for_packages(page, provider_country, url, expected=plan)
            rows.extend(found)
            print(f"[tab-result] {provider_country} {requested} {label}: {len(found)}", flush=True)
        else:
            print(f"[tab-failed] {provider_country} {requested} {label}", flush=True)
        snapshot(page, provider_country, requested, label.lower().replace(' ', '_'))
    rows = dedupe_rows(rows)
    print(f"[extract] {provider_country} requested={requested} USD={sum(r['currency']=='USD' for r in rows)} EUR={sum(r['currency']=='EUR' for r in rows)}", flush=True)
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

    # The current site uses suffix currency, e.g. "5.50 EUR" or "5.50 €".
    # Legacy prefix notation remains supported; never infer currency from a cookie.
    number = r"(\d+(?:[.,]\d{1,2})?)"
    marker = r"(?:US\$|USD|EUR|€|\$)"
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


def main() -> None:
    # This is deliberately a diagnostic-only release. Do not write to the
    # production current/previous files or let the orchestrator combine stale data.
    if not TEST_MODE:
        raise SystemExit("V4 is diagnostic-only; production mode requires review.")
    allowed_iso3 = load_allowed_iso3(WHITELIST_XLSX)
    DIAGNOSTIC_DIR.mkdir(parents=True, exist_ok=True)
    run_dir = DIAGNOSTIC_DIR.parent
    records = []
    summary = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not HEADED)
        # Separate contexts avoid carrying site state from USD into EUR.
        contexts = {c: browser.new_context(viewport={"width":1440,"height":1400}, locale="en-US") for c in ("USD", "EUR")}
        pages = {c: ctx.new_page() for c,ctx in contexts.items()}
        for c,page in pages.items():
            setup_page(page)
            set_currency_cookie(contexts[c], c)
        countries = get_country_links(pages["USD"])
        chosen = {}
        for info in countries:
            identity = resolve_country(info["provider_country"], WHITELIST_XLSX)
            if identity and identity["iso3"] in DIAGNOSTIC_ISO3 and identity["iso3"] in allowed_iso3:
                chosen.setdefault(identity["iso3"], dict(info, **identity))
        for iso3 in sorted(DIAGNOSTIC_ISO3):
            if iso3 not in chosen:
                summary.append({"iso3":iso3,"status":"not_discovered_or_not_allowed"})
                continue
            info = chosen[iso3]
            country = info["provider_country"]
            observations = {}
            for currency in ("USD", "EUR"):
                try:
                    set_currency_cookie(contexts[currency], currency)
                    observations[currency] = scrape_country(pages[currency], info["url"], country, currency)
                    if not observations[currency]:
                        print(f"[retry-empty] {country} {currency}", flush=True)
                        observations[currency] = scrape_country(pages[currency], info["url"], country, currency)
                except Exception as exc:
                    print(f"[country-error] {country} {currency}: {type(exc).__name__}: {exc}", flush=True)
                    observations[currency] = []
                    try:
                        snapshot(pages[currency], country, currency, "error")
                    except Exception as snap_exc:
                        print(f"[snapshot-error] {type(snap_exc).__name__}", flush=True)
                polite_sleep()
            rows = merge_currency_rows(observations["USD"], observations["EUR"])
            for row in rows:
                records.append({"Provider":"airalo","ProviderCountry":country,"ISO":info["iso2"],"Country":info["country"],"URL":info["url"],"Plan":row["plan"],"GB":row["gb"],"Days":row["days"],"Price":row["price"],"Currency":row["currency"],"SpecialOffer":row["special_offer"],"OfferPonder":row["offer_ponder"],"PriceDate":date.today().isoformat(),"ISO3":iso3,"variant_id":row["variant_id"],"name":row["name"],"eur_price":row["eur_price"],"usd_price":row["usd_price"]})
            summary.append({"iso3":iso3,"country":country,"rows":len(rows),"standard":sum(r["plan"]=="Standard" for r in rows),"unlimited":sum(r["plan"]=="Unlimited" for r in rows),"usd":sum(r["usd_price"] is not None for r in rows),"eur":sum(r["eur_price"] is not None for r in rows),"status":"captured" if rows else "empty"})
            # Persist incrementally even if a later page fails.
            write_rows_to_csv(records, str(run_dir / "airalo_v4_diagnostic.csv"))
            (run_dir / "airalo_v4_summary.json").write_text(json.dumps(summary,indent=2),encoding="utf-8")
        browser.close()
    write_rows_to_csv(records, str(run_dir / "airalo_v4_diagnostic.csv"))
    (run_dir / "airalo_v4_summary.json").write_text(json.dumps(summary,indent=2),encoding="utf-8")
    print(json.dumps(summary,indent=2),flush=True)
    print("[diagnostic] Production files untouched. Do not run combine or pricing proposals.",flush=True)
    # Standalone diagnostic execution is successful if artifacts were generated.
    # A parent workflow must NOT treat this as a production scraper success.
    if os.environ.get("AIRALO_STANDALONE_DIAGNOSTIC") != "1":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
