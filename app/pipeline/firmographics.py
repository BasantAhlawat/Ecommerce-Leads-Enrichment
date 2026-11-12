"""Firmographic fields: Country/State, Category, Visitors, Revenue, Est Revenue.

Location comes from the site itself (Shopify meta.json, JSON-LD address, footer address, phone, TLD).
Visitors/revenue come from public search snippets (free engines) and fall back to a formula."""
from __future__ import annotations

import re
from typing import Any, Callable
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from app.config import load_fields
from app.models import Evidence, Firmographics, SiteSnapshot
from app.pipeline.extractors import _as_list, _types, parse_jsonld

LogFn = Callable[[str], None]

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine",
    "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri",
    "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee",
    "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}
CA_PROVINCES = {"AB": "Alberta", "BC": "British Columbia", "MB": "Manitoba", "NB": "New Brunswick",
                "NL": "Newfoundland and Labrador", "NS": "Nova Scotia", "ON": "Ontario", "PE": "Prince Edward Island",
                "QC": "Quebec", "SK": "Saskatchewan", "NT": "Northwest Territories", "NU": "Nunavut", "YT": "Yukon"}
AU_STATES = {"NSW": "New South Wales", "VIC": "Victoria", "QLD": "Queensland", "WA": "Western Australia",
             "SA": "South Australia", "TAS": "Tasmania", "ACT": "Australian Capital Territory", "NT": "Northern Territory"}
COUNTRY_NAMES = {
    "US": "United States", "CA": "Canada", "GB": "United Kingdom", "UK": "United Kingdom", "AU": "Australia",
    "NZ": "New Zealand", "IE": "Ireland", "DE": "Germany", "FR": "France", "NL": "Netherlands", "ES": "Spain",
    "IT": "Italy", "SE": "Sweden", "NO": "Norway", "DK": "Denmark", "FI": "Finland", "IN": "India", "SG": "Singapore",
    "HK": "Hong Kong", "JP": "Japan", "KR": "South Korea", "CN": "China", "AE": "United Arab Emirates", "ZA": "South Africa",
    "BR": "Brazil", "MX": "Mexico", "CH": "Switzerland", "AT": "Austria", "BE": "Belgium", "PT": "Portugal", "PL": "Poland",
    "IL": "Israel", "PH": "Philippines", "ID": "Indonesia", "MY": "Malaysia", "TH": "Thailand", "VN": "Vietnam",
    "PK": "Pakistan", "NG": "Nigeria", "KE": "Kenya", "AR": "Argentina", "CL": "Chile", "CO": "Colombia", "TR": "Turkey",
}
NAME_TO_CODE = {v.lower(): k for k, v in COUNTRY_NAMES.items() if k != "UK"}
NAME_TO_CODE.update({"usa": "US", "u.s.": "US", "u.s.a.": "US", "england": "GB", "scotland": "GB", "wales": "GB",
                     "the netherlands": "NL", "holland": "NL", "uae": "AE", "dubai": "AE"})
TLD_COUNTRY = {"ca": "CA", "uk": "GB", "au": "AU", "nz": "NZ", "ie": "IE", "de": "DE", "fr": "FR", "nl": "NL", "es": "ES",
               "it": "IT", "se": "SE", "no": "NO", "dk": "DK", "fi": "FI", "in": "IN", "sg": "SG", "hk": "HK", "jp": "JP",
               "ch": "CH", "at": "AT", "be": "BE", "pt": "PT", "pl": "PL", "za": "ZA", "br": "BR", "mx": "MX", "ae": "AE"}
CURRENCY_COUNTRY = {"USD": "US", "CAD": "CA", "GBP": "GB", "AUD": "AU", "NZD": "NZ", "EUR": "", "INR": "IN", "SGD": "SG",
                    "HKD": "HK", "JPY": "JP", "CHF": "CH", "SEK": "SE", "NOK": "NO", "DKK": "DK", "ZAR": "ZA", "BRL": "BR",
                    "MXN": "MX", "AED": "AE", "PLN": "PL"}
US_STATE_RE = re.compile(r",\s*([A-Z]{2})\s+\d{5}(?:-\d{4})?\b")
CA_PROV_RE = re.compile(r",?\s*([A-Z]{2})\s+[A-Z]\d[A-Z]\s?\d[A-Z]\d\b")
AU_STATE_RE = re.compile(r"\b(NSW|VIC|QLD|WA|SA|TAS|ACT|NT)\s+\d{4}\b")
UK_POSTCODE_RE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b")

VISITS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([kKmM])?\s*(?:monthly\s+)?(?:visits|visitors|monthly visits|traffic)", re.I)
REVENUE_RE = re.compile(r"(?:revenue|sales)[^$€£\d]{0,40}([$€£])\s?(\d[\d,]*(?:\.\d+)?)\s*([kKmMbB](?:illion)?)?|"
                        r"([$€£])\s?(\d[\d,]*(?:\.\d+)?)\s*([kKmMbB](?:illion)?)?\s*(?:in\s+)?(?:annual\s+|estimated\s+)?(?:revenue|sales)", re.I)
EMPLOYEE_RE = re.compile(r"(\d{1,3}(?:,\d{3})*|\d+)\s*(?:-|to)?\s*(\d{1,3}(?:,\d{3})*)?\s*employees", re.I)
# Company-data sites whose snippets state revenue; anything else is too noisy ("$472K in sales" from a blog post).
REVENUE_SOURCES = ("growjo.com", "zoominfo.com", "rocketreach.co", "crunchbase.com", "owler.com", "craft.co",
                   "dnb.com", "cbinsights.com", "wikipedia.org", "statista.com", "forbes.com", "bloomberg.com",
                   "linkedin.com", "pitchbook.com", "ecommercedb.com", "storeleads.app", "similarweb.com",
                   "incfact.com", "kona.ai", "6sense.com", "apollo.io", "datanyze.com", "zippia.com")
TRAFFIC_SOURCES = ("similarweb.com", "hypestat.com", "semrush.com", "ahrefs.com", "storeleads.app", "ecommercedb.com",
                   "siteprice.org", "websiteiq", "statshow", "websiteoutlook")


def _mult(suffix: str | None) -> float:
    s = (suffix or "").lower()[:1]
    return {"k": 1e3, "m": 1e6, "b": 1e9}.get(s, 1.0)


def _fmt_money(value: float, symbol: str = "$") -> str:
    if value >= 1e9:
        return f"{symbol}{value / 1e9:.1f}B"
    if value >= 1e6:
        return f"{symbol}{value / 1e6:.1f}M"
    if value >= 1e3:
        return f"{symbol}{value / 1e3:.0f}K"
    return f"{symbol}{value:.0f}"


# ----------------------------------------------------------------------------- location

def location_from_site(snap: SiteSnapshot, default_country: str = "") -> tuple[str, str, str, list[Evidence]]:
    """Return (country_code, state, city, evidence)."""
    ev: list[Evidence] = []
    p = snap.platform
    if p.country:
        ev.append(Evidence(value=f"{p.country}/{p.province}", source=f"{snap.final_url.rstrip('/')}/meta.json", source_type="website"))
        return p.country.upper(), p.province, p.city, ev
    # JSON-LD PostalAddress
    for page_key in ("home", "contact", "about"):
        page = snap.page(page_key)
        if not page:
            continue
        for obj in parse_jsonld(BeautifulSoup(page.html, "lxml")):
            addr = obj.get("address") if not {"postaladdress"} & _types(obj) else obj
            for a in _as_list(addr):
                if isinstance(a, dict) and (a.get("addressCountry") or a.get("addressRegion")):
                    country = a.get("addressCountry")
                    if isinstance(country, dict):
                        country = country.get("name")
                    code = str(country or "").strip()
                    code = code.upper() if len(code) == 2 else NAME_TO_CODE.get(code.lower(), code)
                    region = str(a.get("addressRegion") or "")
                    ev.append(Evidence(value=f"{code}/{region}", source=page.url, source_type="jsonld"))
                    return code, _expand_region(region, code), str(a.get("addressLocality") or ""), ev
    # footer / contact address text
    texts = [a for a in snap.addresses]
    for page_key in ("contact", "home"):
        page = snap.page(page_key)
        if page:
            texts.append(BeautifulSoup(page.html, "lxml").get_text(" ", strip=True)[-4000:])
    for text in texts:
        m = US_STATE_RE.search(text)
        if m and m.group(1) in US_STATES:
            ev.append(Evidence(value=m.group(0), source=snap.final_url, source_type="website"))
            return "US", US_STATES[m.group(1)], "", ev
        m = CA_PROV_RE.search(text)
        if m and m.group(1) in CA_PROVINCES:
            ev.append(Evidence(value=m.group(0), source=snap.final_url, source_type="website"))
            return "CA", CA_PROVINCES[m.group(1)], "", ev
        m = AU_STATE_RE.search(text)
        if m:
            ev.append(Evidence(value=m.group(0), source=snap.final_url, source_type="website"))
            return "AU", AU_STATES[m.group(1)], "", ev
        if UK_POSTCODE_RE.search(text) and re.search(r"\b(united kingdom|uk|england|london|wales|scotland)\b", text, re.I):
            ev.append(Evidence(value="UK postcode", source=snap.final_url, source_type="website"))
            return "GB", "", "", ev
    # country-code TLD is a strong signal
    tld = snap.domain.rsplit(".", 1)[-1].lower() if snap.domain else ""
    if tld in TLD_COUNTRY:
        return TLD_COUNTRY[tld], "", "", [Evidence(value=f".{tld}", source=snap.domain, source_type="website")]
    # phone country code
    for phone in snap.phones:
        for prefix, code in (("+44", "GB"), ("+61", "AU"), ("+91", "IN"), ("+353", "IE"), ("+64", "NZ"), ("+49", "DE"),
                             ("+33", "FR"), ("+31", "NL"), ("+1", "US")):
            if phone.startswith(prefix):
                return code, "", "", [Evidence(value=phone, source=snap.final_url, source_type="website")]
    # most-mentioned country name in contact/footer text (shipping pages mention many countries, so count)
    counts: dict[str, int] = {}
    for text in texts:
        for name, code in NAME_TO_CODE.items():
            if len(name) > 3:
                counts[code] = counts.get(code, 0) + len(re.findall(rf"\b{re.escape(name)}\b", text, re.I))
    if counts and max(counts.values()) > 0:
        code = max(counts.items(), key=lambda kv: kv[1])[0]
        ev.append(Evidence(value=f"{code} mentioned {counts[code]}x", source=snap.final_url, source_type="website"))
        return code, "", "", ev
    cur = snap.catalog.currency or p.currency
    if cur and CURRENCY_COUNTRY.get(cur.upper()):
        return CURRENCY_COUNTRY[cur.upper()], "", "", [Evidence(value=cur, source=snap.domain, source_type="website")]
    return default_country, "", "", ev


def _expand_region(region: str, country: str) -> str:
    r = region.strip()
    if country == "US" and r.upper() in US_STATES:
        return US_STATES[r.upper()]
    if country == "CA" and r.upper() in CA_PROVINCES:
        return CA_PROVINCES[r.upper()]
    if country == "AU" and r.upper() in AU_STATES:
        return AU_STATES[r.upper()]
    return r


def country_name(code: str) -> str:
    return COUNTRY_NAMES.get(code.upper(), code) if code else ""


# ----------------------------------------------------------------------------- category

def categorize(snap: SiteSnapshot, taxonomy: dict[str, dict[str, list[str]]]) -> tuple[str, str]:
    """Return industry category and evidence-based business type, not product subcategory."""
    return category_niche(snap, taxonomy)[0], classify_business_type(snap)


def category_niche(snap: SiteSnapshot, taxonomy: dict[str, dict[str, list[str]]]) -> tuple[str, str]:
    """Best keyword-scored (domain, product sub-niche)."""
    cat = snap.catalog
    text = " ".join([*cat.product_types, *(p.title for p in cat.products), *(t for p in cat.products for t in p.tags)])
    home = snap.page("home")
    if home:
        soup = BeautifulSoup(home.html, "lxml")
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        desc = soup.find("meta", attrs={"name": re.compile("^description$", re.I)})
        nav = " ".join(a.get_text(" ", strip=True) for a in soup.select("nav a, header a")[:80])
        headings = " ".join(tag.get_text(" ", strip=True) for tag in soup.select("h1, h2"))
        text += " " + title + " " + (desc.get("content", "") if desc else "") + " " + nav + " " + headings
    low = text.lower()
    best: tuple[int, str, str] = (0, "", "")
    for category, subs in taxonomy.items():
        for sub, keywords in subs.items():
            score = sum(len(re.findall(rf"\b{re.escape(k.lower())}\b", low)) for k in keywords)
            if score > best[0]:
                best = (score, category, sub)
    return best[1], best[2]


def classify_business_type(snap: SiteSnapshot) -> str:
    from app.pipeline.business_types import BUSINESS_TYPES, canonical

    rules = load_fields().get("business_type", {}).get("types", {})
    texts: list[str] = []
    structured: set[str] = set()
    shopping = False
    for page in snap.pages:
        if page.status != 200 or page.key not in ("home", "about", "contact"):
            continue
        soup = BeautifulSoup(page.html, "lxml")
        for obj in parse_jsonld(soup):
            structured.update(_types(obj))
        for tag in soup.select("script, style, footer"):
            tag.decompose()
        texts.append(soup.get_text(" ", strip=True).lower())
        shopping = shopping or bool(soup.select('a[href*="/cart"], form[action*="/cart/add"]'))
    text = " ".join(texts)
    found = [label for label, phrases in rules.items()
             if canonical(label) and any(re.search(rf"\b{re.escape(phrase.lower())}\b", text) for phrase in phrases)]
    found = [canonical(label) for label in found]
    if structured & {"hospital", "medicalclinic", "dentist", "physician", "professionalservice"}:
        found.append("Service Provider")
    if snap.catalog.products and (shopping or any(
        re.search(r"\b(add to cart|add to bag|buy now|checkout)\b",
                  BeautifulSoup(page.html, "lxml").get_text(" ", strip=True), re.I)
        for page in snap.pages if page.status == 200 and page.key.startswith("product")
    )):
        found.append("Retailer / Reseller")
    return ", ".join(name for name in BUSINESS_TYPES if name in found)


# ----------------------------------------------------------------------------- traffic & revenue via search

async def traffic_and_revenue(search, brand: str, domain: str, log: LogFn) -> Firmographics:  # noqa: ANN001
    f = Firmographics()
    if search is None:
        return f
    fields = load_fields()
    queries = [(f"{domain} monthly visits similarweb", "visitors")]
    for key, kind in (("revenue", "reported_revenue"), ("est_revenue", "estimated_revenue")):
        for template in fields.get(key, {}).get("search_queries", []):
            queries.append((template.format(brand=brand, domain=domain), kind))
    for query, kind in queries:
        try:
            results = await search.search(query, max_results=8)
        except Exception as exc:  # noqa: BLE001
            log(f"search failed ({kind}): {type(exc).__name__}")
            continue
        for r in results:
            blob = f"{r.title} {r.snippet}"
            host = (urlsplit(r.url).hostname or "").lower()
            if kind == "visitors" and f.visitors is None:
                m = VISITS_RE.search(blob)
                trusted = any(s in host for s in TRAFFIC_SOURCES)
                if m and (domain.split(".")[0].lower() in blob.lower() or trusted):
                    f.visitors = int(float(m.group(1)) * _mult(m.group(2)))
                    f.visitors_source = r.url
                    f.evidence.append(Evidence(value=m.group(0), source=r.url, source_type="search", snippet=r.snippet[:200]))
            if kind != "visitors":
                m = REVENUE_RE.search(blob)
                official = bool(domain) and (host == domain.lower() or host.endswith("." + domain.lower()))
                trusted = official or any(host == s or host.endswith("." + s) for s in REVENUE_SOURCES)
                identity = bool(brand.strip()) and bool(re.search(rf"\b{re.escape(brand.strip())}\b", blob, re.I))
                if m and trusted and identity:
                    sym = m.group(1) or m.group(4) or "$"
                    num = float((m.group(2) or m.group(5)).replace(",", ""))
                    suffix = m.group(3) or m.group(6)
                    value = num * _mult(suffix)
                    if value < 10_000:  # "$12 revenue" style noise
                        continue
                    estimated = bool(re.search(r"\b(estimat\w*|projected|forecast\w*)\b", blob, re.I))
                    reported = bool(re.search(r"\b(reported|reports|financial results|annual report|fiscal|full.year)\b", blob, re.I))
                    is_reported = not estimated and (reported or (official and kind == "reported_revenue"))
                    period = ""
                    if re.search(r"\b(monthly|per month)\b|/mo\b", blob, re.I):
                        period = "/mo"
                    elif re.search(r"\b(quarterly|quarter|Q[1-4])\b", blob, re.I):
                        period = "/quarter"
                    elif re.search(r"\b(annual|annually|yearly|fiscal|full.year|per year)\b|/yr\b", blob, re.I):
                        period = "/yr"
                    year = re.search(r"\b20\d{2}\b", blob)
                    date = f", {year.group(0)}" if year else ""
                    source = host.removeprefix("www.")
                    if not period:
                        date += ", period unspecified"
                    label = "reported" if is_reported else "est."
                    formatted = f"{_fmt_money(value, sym)}{period} ({label}, {source}{date})"
                    if is_reported and not f.revenue:
                        f.revenue, f.revenue_source = formatted, r.url
                    elif not is_reported and not f.est_revenue:
                        f.est_revenue, f.est_revenue_source = formatted, r.url
                    else:
                        continue
                    f.evidence.append(Evidence(value=m.group(0), source=r.url, source_type="search", snippet=r.snippet[:200]))
    return f


def estimate_revenue(f: Firmographics, avg_ticket: float | None, conversion_rate: float, currency: str = "") -> None:
    symbol = {"EUR": "€", "GBP": "£", "INR": "₹"}.get((currency or "").upper(), "$")
    if f.revenue:
        f.est_revenue, f.est_revenue_source = f.revenue, f.revenue_source
        return
    if f.est_revenue:
        return
    if f.visitors and avg_ticket:
        monthly = f.visitors * conversion_rate * avg_ticket
        f.est_revenue = f"{_fmt_money(monthly, symbol)}/mo (est.)"
        f.est_revenue_source = "formula"
