"""Business normalization and de-duplication."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import phonenumbers

from app.models import Business

LEGAL_SUFFIXES = {
    "inc", "incorporated", "ltd", "limited", "llc", "llp", "corp", "corporation", "co",
    "company", "pllc", "pc", "plc", "gmbh", "pty", "professional",
}

# Second-level labels that are never a business's own website.
NON_OFFICIAL_LABELS = {
    "facebook", "fb", "instagram", "linkedin", "twitter", "x", "youtube", "tiktok", "pinterest",
    "yelp", "google", "goo", "yellowpages", "yp", "tripadvisor", "foursquare", "mapquest", "bbb",
    "angi", "angieslist", "homestars", "houzz", "opentable", "ubereats", "doordash", "skipthedishes",
    "grubhub", "booking", "expedia", "hotels", "trivago", "kayak", "zocdoc", "ratemds", "healthgrades",
    "wikipedia", "canada411", "411", "manta", "chamberofcommerce", "nextdoor", "groupon", "linktr",
    "realtor", "zillow", "indeed", "glassdoor", "crunchbase", "bing", "duckduckgo", "waze", "cylex",
    "hotfrog", "n49", "yably", "birdeye", "bizapedia", "dnb", "opencorporates", "fresha", "vagaro",
    "booksy", "styleseat", "treatwell", "squareup", "wa", "whatsapp", "apple", "amazon", "ebay",
    "etsy", "reddit", "quora", "medium", "blogspot", "wordpress", "wixsite", "business", "sites",
    "threads", "snapchat", "uber", "lyft", "airbnb", "agoda", "hostelworld", "ourbis", "findopen",
    "brownbook", "superpages", "citysearch", "merchantcircle", "showmelocal", "infobel",
    "opencare", "trustpilot", "sitejabber", "cybo", "allbiz", "ontariocityguide", "cdncompanies",
    "proscore", "showinglocal", "homeadvisor", "thumbtack", "buildzoom",
    "canpages", "goldbook", "profilecanada", "opendi", "tuugo", "yelu", "cylex-canada", "zipleaf",
    "411ca", "bestprosintown", "threebestrated", "realself", "vitals", "webmd", "cpso", "rcdso",
    "wheree", "firmania", "nexdu", "cybo", "hotfrog", "iglobal", "companylist", "canadacompanyregistry",
}
# Domain labels containing these fragments are directories/listing sites.
DIRECTORY_FRAGMENTS = ("directory", "cityguide", "companies", "listings", "yellowpage", "businessfinder",
                       "localbusiness", "bizlist", "findabusiness", "bestof")
NON_OFFICIAL_DOMAINS = {
    "g.page", "maps.app.goo.gl", "business.site", "x.com", "t.co", "bit.ly", "goo.gl",
    "sites.google.com", "linktr.ee", "beacons.ai", "carrd.co", "wa.me",
}
# Sites that publish *guessed* email formats; their snippets are not evidence of a real address.
EMAIL_GUESS_SITES = {
    "rocketreach.co", "zoominfo.com", "signalhire.com", "contactout.com", "apollo.io", "lusha.com", "hunter.io",
    "snov.io", "leadiq.com", "email-format.com", "emailformat.com", "voilanorbert.com", "uplead.com",
    "datanyze.com", "kaspr.io", "getprospect.com", "anymailfinder.com", "findthatlead.com", "skrapp.io",
    "adapt.io", "clearbit.com", "seamless.ai", "salesintel.io", "lead411.com", "rocketreach.com",
}
NON_OFFICIAL_DOMAINS |= EMAIL_GUESS_SITES
FREEMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.ca", "yahoo.co.uk", "hotmail.com", "hotmail.ca",
    "outlook.com", "live.com", "live.ca", "msn.com", "icloud.com", "me.com", "mac.com", "aol.com",
    "protonmail.com", "proton.me", "gmx.com", "gmx.net", "mail.com", "zoho.com", "yandex.com",
    "rogers.com", "sympatico.ca", "bell.net", "shaw.ca", "telus.net", "videotron.ca", "cogeco.ca",
    "comcast.net", "verizon.net", "att.net", "sbcglobal.net", "btinternet.com",
}

# Two-label public suffixes we commonly see (good enough without a full PSL download).
MULTI_PART_SUFFIXES = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "ltd.uk", "plc.uk", "me.uk", "com.au", "net.au", "org.au",
    "co.nz", "org.nz", "co.in", "net.in", "org.in", "co.za", "com.br", "com.mx", "com.sg", "com.my",
    "co.jp", "com.hk", "com.tr", "com.cn", "qc.ca", "on.ca", "bc.ca", "ab.ca",
}

COUNTRY_HINTS = {
    "canada": "CA", "united states": "US", "usa": "US", "united kingdom": "GB", "uk": "GB",
    "australia": "AU", "new zealand": "NZ", "ireland": "IE", "india": "IN",
}
CA_POSTAL = re.compile(r"\b[ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z][ -]?\d[ABCEGHJ-NPRSTV-Z]\d\b", re.I)
US_ZIP = re.compile(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b")

ADDRESS_ABBREVIATIONS = {
    "street": "st", "avenue": "ave", "road": "rd", "boulevard": "blvd", "drive": "dr", "suite": "ste",
    "unit": "ste", "#": "ste", "east": "e", "west": "w", "north": "n", "south": "s", "court": "ct",
    "place": "pl", "lane": "ln", "crescent": "cres", "highway": "hwy", "parkway": "pkwy",
}


def ascii_fold(value: str) -> str:
    return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")


def clean_text(value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in {"nan", "none", "null", "n/a", "-"}:
        return ""
    return re.sub(r"\s+", " ", text)


def name_key(name: str) -> str:
    """Comparable key: lowercase, ascii, no punctuation, no legal suffixes or leading 'the'."""
    text = ascii_fold(clean_text(name)).lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    tokens = [t for t in text.split() if t]
    while tokens and tokens[-1] in LEGAL_SUFFIXES:
        tokens.pop()
    if tokens and tokens[0] == "the":
        tokens = tokens[1:]
    return " ".join(tokens)


def name_tokens(name: str) -> list[str]:
    stop = {"and", "of", "the", "a", "an", "at", "by", "for", "in", "on", "to"}
    return [t for t in name_key(name).split() if t not in stop and len(t) >= 2]


def normalize_phone(raw: str, default_country: str = "CA") -> tuple[str, str]:
    """Return (display_phone, digits). display is E.164 when parseable."""
    raw = clean_text(raw)
    if not raw:
        return "", ""
    try:
        parsed = phonenumbers.parse(raw, default_country or None)
        if phonenumbers.is_possible_number(parsed):
            e164 = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
            return e164, re.sub(r"\D", "", e164)
    except phonenumbers.NumberParseException:
        pass
    digits = re.sub(r"\D", "", raw)
    return raw, digits


def phone_tail(digits: str, n: int = 7) -> str:
    return digits[-n:] if len(digits) >= n else ""


def normalize_url(raw: str) -> str:
    raw = clean_text(raw)
    if not raw or " " in raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    if not re.match(r"^https?://", raw, re.I):
        if "." not in raw:
            return ""
        raw = "http://" + raw
    parts = urlsplit(raw)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if not k.lower().startswith(("utm_", "fbclid", "gclid", "y_source"))]
    )
    netloc = parts.netloc.lower()
    path = parts.path or "/"
    return urlunsplit((parts.scheme.lower(), netloc, path, query, ""))


def host_of(url: str) -> str:
    try:
        host = urlsplit(url if "://" in url else "http://" + url).hostname or ""
    except ValueError:
        return ""
    return host.lower().rstrip(".")


def extract_domain(url: str) -> str:
    """Registrable-ish domain (host without leading www.)."""
    host = host_of(url)
    if host.startswith("www."):
        host = host[4:]
    return host


def registrable_domain(domain: str) -> str:
    parts = domain.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in MULTI_PART_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else domain


def domain_label(domain: str) -> str:
    """The brand label of a domain: abc-dental.co.uk -> abc-dental."""
    reg = registrable_domain(domain)
    return reg.split(".")[0] if reg else ""


def same_site(domain_a: str, domain_b: str) -> bool:
    a, b = registrable_domain(extract_domain(domain_a)), registrable_domain(extract_domain(domain_b))
    return bool(a) and a == b


def is_non_official_domain(domain: str) -> bool:
    domain = domain.lower()
    if not domain:
        return True
    if domain in NON_OFFICIAL_DOMAINS or any(domain.endswith("." + d) for d in NON_OFFICIAL_DOMAINS):
        return True
    label = domain_label(domain)
    return label in NON_OFFICIAL_LABELS or any(f in label for f in DIRECTORY_FRAGMENTS)


def is_freemail(domain: str) -> bool:
    return domain.lower() in FREEMAIL_DOMAINS


def is_email_guess_site(url: str) -> bool:
    domain = extract_domain(url)
    return any(domain == d or domain.endswith("." + d) for d in EMAIL_GUESS_SITES)


def normalize_address_key(address: str) -> str:
    text = ascii_fold(clean_text(address)).lower()
    text = re.sub(r"[^a-z0-9# ]+", " ", text)
    tokens = [ADDRESS_ABBREVIATIONS.get(t, t) for t in text.split()]
    return " ".join(tokens)


def infer_country(address: str, explicit: str, default_country: str) -> str:
    explicit = clean_text(explicit)
    if explicit:
        if len(explicit) == 2:
            return explicit.upper()
        return COUNTRY_HINTS.get(explicit.lower(), explicit)
    addr = clean_text(address)
    tail = addr.lower().split(",")[-1].strip() if addr else ""
    if tail in COUNTRY_HINTS:
        return COUNTRY_HINTS[tail]
    if CA_POSTAL.search(addr):
        return "CA"
    if US_ZIP.search(addr):
        return "US"
    return default_country


def infer_city(address: str) -> str:
    """Best effort: '123 King St W, Toronto, ON M5H 1A1, Canada' -> 'Toronto'."""
    parts = [p.strip() for p in clean_text(address).split(",") if p.strip()]
    if len(parts) >= 3:
        candidate = parts[-3] if parts[-1].lower() in COUNTRY_HINTS else parts[-2]
        candidate = re.sub(r"\b[A-Z]{2}\b.*$", "", candidate).strip()
        if candidate and not re.search(r"\d", candidate):
            return candidate
    if len(parts) == 2 and not re.search(r"\d", parts[1]):
        return parts[1]
    return ""


def parse_float(value) -> float | None:
    text = clean_text(value).replace(",", ".")
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    return float(match.group()) if match else None


def parse_int(value) -> int | None:
    text = clean_text(value)
    if not text:
        return None
    text = re.sub(r"[(),\s]", "", text)
    match = re.search(r"\d+(?:\.\d+)?[kK]?", text)
    if not match:
        return None
    token = match.group()
    if token.lower().endswith("k"):
        return int(float(token[:-1]) * 1000)
    return int(float(token))


def normalize_business(fields: dict, row_index: int, default_country: str = "CA") -> Business:
    name = clean_text(fields.get("name"))
    address = clean_text(fields.get("address"))
    country = infer_country(address, fields.get("country", ""), default_country)
    phone, digits = normalize_phone(fields.get("phone", ""), country if len(country) == 2 else default_country)
    website = normalize_url(fields.get("website", ""))
    city = clean_text(fields.get("city")) or infer_city(address)
    return Business(
        row_index=row_index,
        name=name,
        name_key=name_key(name),
        category=clean_text(fields.get("category")),
        address=address,
        city=city,
        country=country,
        phone=phone,
        phone_digits=digits,
        website=website,
        domain=extract_domain(website) if website else "",
        rating=parse_float(fields.get("rating")),
        review_count=parse_int(fields.get("review_count")),
        maps_url=clean_text(fields.get("maps_url")),
    )


def dedupe_keys(business: Business) -> list[str]:
    if not business.name_key:
        return []
    keys = []
    if business.phone_digits:
        keys.append(f"{business.name_key}|p:{business.phone_digits[-10:]}")
    if business.domain and not is_non_official_domain(business.domain):
        keys.append(f"{business.name_key}|d:{business.domain}")
    addr = normalize_address_key(business.address)
    if addr:
        keys.append(f"{business.name_key}|a:{addr}")
    if not keys:
        keys.append(f"{business.name_key}|only")
    return keys


def find_duplicates(businesses: list[Business]) -> dict[int, int]:
    """Map duplicate row_index -> row_index of the first occurrence."""
    seen: dict[str, int] = {}
    duplicates: dict[int, int] = {}
    for business in businesses:
        keys = dedupe_keys(business)
        original = next((seen[k] for k in keys if k in seen), None)
        if original is not None:
            duplicates[business.row_index] = original
            continue
        for key in keys:
            seen[key] = business.row_index
    return duplicates
