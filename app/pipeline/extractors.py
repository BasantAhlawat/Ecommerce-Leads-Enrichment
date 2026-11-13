"""Pure extraction helpers: emails, phones, socials, structured data, people, homepage signals."""
from __future__ import annotations

import datetime as dt
import io
import json
import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import phonenumbers
from bs4 import BeautifulSoup

from app.models import EmailHit, HomepageSignals, PersonHit, SocialProfile
from app.pipeline.email_patterns import GENERIC_LOCALS
from app.pipeline.normalizer import extract_domain, name_tokens
from app.pipeline.roles import RoleConfig

# ----------------------------------------------------------------------------- emails

# TLD must be single-case so "info@abc.caLicensed" yields abc.ca, not abc.calicensed.
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+\-])([A-Za-z0-9][A-Za-z0-9._%+\-]{0,63}@[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)*\.(?:[a-z]{2,24}(?![a-z0-9\-])|[A-Z]{2,24}(?![A-Za-z0-9\-])))")
# Real long TLDs that begin like a common short TLD; anything else (e.g. ".calicensed") is glued page text.
_LONG_TLDS_WITH_COMMON_PREFIX = {
    "company", "community", "computer", "construction", "contractors", "consulting", "condos", "cafe", "care",
    "careers", "capital", "camera", "camp", "cards", "cash", "casa", "catering", "casino", "network", "news",
    "organic", "comsec", "cab", "cam", "car", "cars", "cat", "com", "ca", "net", "org",
}
_AT_RE = re.compile(r"\s*[\[\(\{<]\s*(?:at|@)\s*[\]\)\}>]\s*", re.I)
_DOT_RE = re.compile(r"\s*[\[\(\{<]\s*(?:dot|\.)\s*[\]\)\}>]\s*", re.I)
_FILE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".ico", ".bmp", ".tif", ".mp4", ".woff", ".woff2")
_BLOCKED_EMAIL_DOMAINS = {
    "example.com", "example.org", "domain.com", "yourdomain.com", "email.com", "sentry.io", "wixpress.com",
    "sentry-next.wixpress.com", "sentry.wixpress.com", "test.com", "yoursite.com", "website.com",
    "company.com", "mysite.com", "localhost", "u.nu", "2x.png", "squarespace.com", "godaddy.com",
}
_BLOCKED_LOCALS = {"you", "your", "name", "user", "username", "email", "firstname.lastname", "john.doe", "jane.doe",
                   "jdoe", "johndoe", "janedoe", "firstname", "first.last", "flast", "first_last"}


def deobfuscate(text: str) -> str:
    return _DOT_RE.sub(".", _AT_RE.sub("@", text))


def decode_cfemail(hex_string: str) -> str | None:
    try:
        key = int(hex_string[:2], 16)
        return "".join(chr(int(hex_string[i:i + 2], 16) ^ key) for i in range(2, len(hex_string), 2))
    except ValueError:
        return None


def _strip_glued_prefix(local: str) -> str:
    """'phone416-489-7663emailinfo' -> 'info' (page text glued in front of the address)."""
    local = re.sub(r"^(?:u00[0-9a-f]{2})+", "", local)  # JSON-escaped '>' etc. left in front, e.g. 'u003ecompany'
    phone = list(re.finditer(r"\d{3}[-. )]*\d{3}[-. ]?\d{4}", local))
    if phone and phone[-1].end() < len(local):
        local = local[phone[-1].end():]
    for label in ("e-mail", "email", "mailto", "mail", "phone", "tel", "contact"):
        rest = local[len(label):].lstrip(":-_.")
        if local.startswith(label) and rest and (rest in GENERIC_LOCALS or "." in rest):
            return rest
    return local


def valid_email(email: str) -> str | None:
    email = email.strip().strip(".").lower()
    if email.count("@") != 1:
        return None
    local, domain = email.split("@")
    local = _strip_glued_prefix(local)
    email = f"{local}@{domain}"
    if not local or not domain or len(local) > 64 or ".." in email:
        return None
    if email.endswith(_FILE_EXT) or domain in _BLOCKED_EMAIL_DOMAINS or local in _BLOCKED_LOCALS:
        return None
    if re.fullmatch(r"[0-9a-f]{16,}", local):  # tracking hashes
        return None
    if not re.search(r"\.[a-z]{2,24}$", domain):
        return None
    tld = domain.rsplit(".", 1)[1]
    if tld not in _LONG_TLDS_WITH_COMMON_PREFIX:
        prefix = next((p for p in ("com", "net", "org", "ca") if tld.startswith(p)), None)
        if prefix:
            domain = domain[: -len(tld)] + prefix
            email = f"{local}@{domain}"
    return email


def _context(text: str, start: int, end: int, radius: int = 120) -> str:
    return re.sub(r"\s+", " ", text[max(0, start - radius):end + radius]).strip()


def emails_from_text(text: str, source: str, source_type: str) -> list[EmailHit]:
    hits: dict[str, EmailHit] = {}
    for variant in (text, deobfuscate(text)):
        for m in EMAIL_RE.finditer(variant):
            email = valid_email(m.group(1))
            if email and email not in hits:
                hits[email] = EmailHit(email=email, source=source, source_type=source_type,
                                       context=_context(variant, m.start(), m.end()))
    return list(hits.values())


# ----------------------------------------------------------------------------- phones

def phones_from_text(text: str, default_country: str) -> list[str]:
    out: list[str] = []
    try:
        for match in phonenumbers.PhoneNumberMatcher(text[:100_000], default_country or "CA"):
            e164 = phonenumbers.format_number(match.number, phonenumbers.PhoneNumberFormat.E164)
            if e164 not in out:
                out.append(e164)
            if len(out) >= 20:
                break
    except Exception:  # phonenumbers can raise on odd input; phones are non-critical
        pass
    return out


# ----------------------------------------------------------------------------- socials

def classify_social(url: str) -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    domain = extract_domain(url)
    path = parts.path.rstrip("/")
    lower = path.lower()
    if not path:
        return None
    if domain.endswith("linkedin.com"):
        if lower.startswith("/in/"):
            return "linkedin_person"
        if lower.startswith(("/company/", "/school/")):
            return "linkedin_company"
        return None
    if domain.endswith(("facebook.com", "fb.com")):
        if re.match(r"^/(sharer|share|dialog|plugins|tr|login|l\.php|events|groups|watch|photo|hashtag|story\.php|permalink\.php)", lower):
            return None
        return "facebook"
    if domain.endswith("instagram.com"):
        if re.match(r"^/(p|reel|reels|explore|accounts|stories|tv)(/|$)", lower):
            return None
        return "instagram"
    if domain in ("twitter.com", "x.com") or domain.endswith((".twitter.com", ".x.com")):
        if re.match(r"^/(intent|share|home|search|hashtag|i)(/|$)", lower):
            return None
        return "x"
    if domain.endswith("youtube.com"):
        if re.match(r"^/(channel|user|c)/|^/@", lower):
            return "youtube"
        return None
    if domain.endswith("tiktok.com") and lower.startswith("/@"):
        return "tiktok"
    if (domain == "pinterest.com" or domain.endswith(".pinterest.com")) and not re.match(
        r"^/(pin|search|ideas|login|join|business)(/|$)", lower
    ):
        return "pinterest"
    return None


def clean_social_url(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host.startswith(("m.", "mobile.", "ca.", "uk.", "en-gb.")) and "facebook" in host:
        host = "www.facebook.com"
    return urlunsplit(("https", host, parts.path.rstrip("/"), "", ""))


def socials_from_links(links: list[tuple[str, str]], source: str, source_type: str) -> list[SocialProfile]:
    out: dict[str, SocialProfile] = {}
    for href, text in links:
        platform = classify_social(href)
        if platform:
            url = clean_social_url(href)
            out.setdefault(url, SocialProfile(platform=platform, url=url, name=text[:80] or None,
                                              source=source, source_type=source_type))
    return list(out.values())


# ----------------------------------------------------------------------------- people

_UP = "A-ZÀ-ÖØ-Ý"
_LO = "a-zß-öø-ÿ"
TOKEN = rf"(?:[{_UP}]['’][{_UP}][{_LO}]+|[{_UP}][{_LO}]+(?:[{_UP}][{_LO}]{{2,}})?(?:-[{_UP}][{_LO}]+)?)"
HONORIFIC = r"(?:Dr|Mr|Mrs|Ms|Miss|Professor|Prof)\.?"
NAME = rf"(?:{HONORIFIC}\s+)?{TOKEN}(?:\s+[{_UP}]\.)?(?:\s+{TOKEN}){{1,2}}"
CREDENTIALS = {
    "dds": "Dentist", "d.d.s.": "Dentist", "dmd": "Dentist", "d.m.d.": "Dentist", "bds": "Dentist",
    "md": "Doctor", "m.d.": "Doctor", "dc": "Doctor", "d.c.": "Doctor", "od": "Doctor", "nd": "Doctor",
    "dvm": "Doctor", "jd": "Lawyer", "llb": "Lawyer", "cpa": None, "mba": None, "phd": None,
}
CRED_ALT = r"(?:D\.?D\.?S\.?|D\.?M\.?D\.?|BDS|M\.?D\.?|D\.?C\.?|OD|ND|DVM|JD|LLB|CPA|MBA|Ph\.?D\.?)"

NAME_STOPWORDS = set("""
our the team about contact us meet welcome home services service dental dentistry clinic centre center care
family health group office hours book booking appointment appointments call today now read more learn view all new
patients patient policy privacy terms street st avenue ave road rd suite canada ontario monday tuesday wednesday
thursday friday saturday sunday january february march april may june july august september october november
december english french google facebook instagram linkedin twitter youtube reviews review testimonials gallery blog
news faq company inc ltd corp real estate realty hotel restaurant salon spa bar grill cafe coffee shop store market
beauty hair nail nails studio law legal firm insurance financial management solutions consulting marketing design web
online free quote get started sign log in out cart menu order delivery pickup location locations directions map email
phone fax address copyright rights reserved powered by website site cookies accept best top award winning professional
general cosmetic emergency implant implants orthodontics invisalign whitening cleaning children kids pediatric senior
staff doctors dentists providers leadership board directors owner owners founder founders manager managers director
president broker chief officer executive vice partner partners associate associates assistant hygienist receptionist
coordinator specialist certified licensed registered member members association society college university school
institute academy north south east west downtown city village park square plaza mall tower building floor unit king
queen smile smiles bright happy dr mr mrs ms click here privacy follow like share and or with for your you we my
its this that what how why who when where open closed welcome toronto vancouver montreal calgary ottawa edmonton
mississauga brampton hamilton winnipeg quebec halifax victoria london new york chicago los angeles houston boston
dallas miami seattle denver atlanta phoenix street lane drive boulevard court place crescent highway parkway way
mon tue wed thu fri sat sun am pm hr limited corporation professional services dentist practice specials offer offers
visit explore discover serving located proudly opening hours reserve schedule request
leading renowned expert experienced trusted dedicated friendly caring skilled talented premier quality board
referral referrals program programs payment payments options option methods frequently asked question questions
bot bots agent agents status server support help shipping returns refund refunds warranty account wishlist
subscribe newsletter rewards gift card cards sale deals collection collections product products shop shopping
programme affiliate affiliates ambassador careers jobs press media partner partnership partnerships""".split())
# Words that page layouts glue onto names ("Roofing Sam Botelho", "Martin Smith Before").
EDGE_JUNK = NAME_STOPWORDS | set("""
name names business before after results result plastic surgery surgeon surgeons surgical treatments treatment
evaluating root canal roofing roofer roofers roof contractor contractors construction renovation renovations repair
repairs photo photos case cases meet professor
""".split())


@dataclass
class _Hit:
    name: str
    title: str | None
    role: str | None
    snippet: str
    method: str


def clean_person_name(raw: str, business_tokens: set[str]) -> tuple[str, bool] | None:
    """Return (clean_name, had_doctor_prefix) or None when it doesn't look like a person."""
    text = re.sub(r"\s+", " ", raw).strip(" ,.-|")
    is_doctor = bool(re.match(r"^Dr\.?\s", text))
    text = re.sub(rf"^{HONORIFIC}\s+", "", text)
    text = re.sub(rf",?\s+{CRED_ALT}$", "", text)
    tokens = text.split()

    def low(token: str) -> str:
        return token.lower().strip("'’.,")

    def real(toks: list[str]) -> list[str]:
        return [t for t in toks if not re.fullmatch(rf"[{_UP}]\.", t)]

    while tokens and (low(tokens[0]) in EDGE_JUNK or re.fullmatch(HONORIFIC, tokens[0])):
        tokens.pop(0)
    while tokens and low(tokens[-1]) in EDGE_JUNK:
        tokens.pop()
    # Business words at the edges only go when a full name remains ("Smith Dental" owner John Smith stays).
    while len(real(tokens)) > 2 and low(tokens[0]) in business_tokens:
        tokens.pop(0)
    while len(real(tokens)) > 2 and low(tokens[-1]) in business_tokens:
        tokens.pop()
    real_tokens = real(tokens)
    if not 2 <= len(real_tokens) <= 3:
        return None
    lowered = [low(t) for t in real_tokens]
    if any(t in NAME_STOPWORDS or len(t) < 2 for t in lowered):
        return None
    if any(re.search(r"[a-z][A-Z][a-z]?$", t) for t in real_tokens):  # glued text like "SmithDr"
        return None
    if business_tokens and all(t in business_tokens for t in lowered):
        return None
    return " ".join(tokens), is_doctor


class PeopleExtractor:
    def __init__(self, roles: RoleConfig):
        self.roles = roles
        title_alt = rf"(?i:{roles.title_alternation})"
        name = rf"(?P<name>{NAME})"
        sep = r"\s*(?:,|–|—|-|\||:|/)\s*"
        self.patterns: list[tuple[str, re.Pattern]] = [
            ("name_sep_title", re.compile(rf"^\s*{name}(?:,?\s+{CRED_ALT})?{sep}(?P<title>.{{2,80}})$")),
            ("title_sep_name", re.compile(rf"(?<![A-Za-z])(?P<title>{title_alt})\s*(?::|–|—|-|,)?\s+{name}")),
            ("founded_by", re.compile(rf"(?P<verb>(?i:founded|owned|operated|established|started|run|led))\s+(?i:by)\s+{name}")),
            ("name_is_title", re.compile(rf"{name}\s*,?\s+(?i:is|was|has\s+been|serves\s+as|became)\s+(?i:the\s+|our\s+|a\s+|an\s+)?(?i:proud\s+|current\s+|new\s+)?(?P<title>{title_alt})(?![A-Za-z])")),
            ("credential", re.compile(rf"{name}\s*,?\s+(?P<cred>{CRED_ALT})(?![A-Za-z])")),
            ("doctor", re.compile(rf"(?<![A-Za-z])Dr\.?\s+(?P<name>{TOKEN}(?:\s+[{_UP}]\.)?(?:\s+{TOKEN}){{1,2}})")),
        ]
        self.name_only = re.compile(rf"^\s*(?P<name>{NAME})(?:,?\s+{CRED_ALT})?\s*$")

    def _title_info(self, title_text: str) -> tuple[str | None, str | None]:
        found = self.roles.find_titles(title_text)
        if not found:
            return None, None
        role = self.roles.canonical_title(title_text)
        clean = re.split(r"[.;\n]|\s{2,}", title_text.strip())[0].strip(" ,-|")[:80]
        return clean or found[0][1], role

    def from_lines(self, lines: list[str], business_tokens: set[str]) -> list[_Hit]:
        hits: list[_Hit] = []
        for i, line in enumerate(lines):
            if len(line) > 600:
                line = line[:600]
            for method, pattern in self.patterns:
                for m in pattern.finditer(line):
                    cleaned = clean_person_name(m.group("name"), business_tokens)
                    if not cleaned:
                        continue
                    name, is_doctor = cleaned
                    title, role = None, None
                    if method in ("name_sep_title", "title_sep_name", "name_is_title"):
                        title, role = self._title_info(m.group("title"))
                        if not role:
                            continue
                        if method == "title_sep_name":
                            title = m.group("title").strip()
                    elif method == "founded_by":
                        verb = m.group("verb").lower()
                        role = "Founder" if verb in ("founded", "established", "started") else "Owner"
                        title = role
                    elif method == "credential":
                        cred = m.group("cred").lower().replace(" ", "")
                        role = CREDENTIALS.get(cred) or CREDENTIALS.get(cred.replace(".", ""))
                        title = m.group("cred")
                        if not role:
                            continue
                    elif method == "doctor":
                        role, title = "Doctor", "Dr."
                    if is_doctor and not role:
                        role, title = "Doctor", "Dr."
                    hits.append(_Hit(name, title, role, line.strip()[:300], method))
            # card layout: "John Smith" line followed by "Owner" line (or the reverse)
            m = self.name_only.match(line)
            if m and len(line) <= 60:
                cleaned = clean_person_name(m.group("name"), business_tokens)
                if cleaned:
                    for neighbour in lines[i + 1:i + 3]:
                        if len(neighbour) <= 80:
                            found = self.roles.find_titles(neighbour)
                            if found and found[0][2] <= 25:
                                title, role = self._title_info(neighbour)
                                hits.append(_Hit(cleaned[0], title, role, f"{line} | {neighbour}"[:300], "card"))
                                break
                    else:
                        prev = lines[i - 1] if i > 0 else ""
                        if prev and len(prev) <= 40:
                            found = self.roles.find_titles(prev)
                            if found and found[0][2] <= 5:
                                title, role = self._title_info(prev)
                                hits.append(_Hit(cleaned[0], title, role, f"{prev} | {line}"[:300], "card"))
                        elif cleaned[1]:
                            hits.append(_Hit(cleaned[0], "Dr.", "Doctor", line[:300], "doctor"))
        return hits

    def extract(self, text: str, source: str, source_type: str, business_name: str = "") -> list[PersonHit]:
        lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
        btokens = set(name_tokens(business_name))
        merged: dict[tuple[str, str | None], PersonHit] = {}
        for hit in self.from_lines(lines, btokens):
            key = (hit.name.lower(), hit.role)
            if key in merged:
                continue
            signal = "website_role" if hit.role and source_type in ("website", "pdf") else None
            merged[key] = PersonHit(
                name=hit.name, title=hit.title, role=hit.role, source=source, source_type=source_type,
                snippet=hit.snippet, signals=[s for s in [signal, f"method:{hit.method}"] if s],
            )
        return list(merged.values())


# ----------------------------------------------------------------------------- html page

BLOCK_TAGS = {
    "p", "div", "br", "li", "ul", "ol", "tr", "td", "th", "table", "section", "article", "header", "footer",
    "h1", "h2", "h3", "h4", "h5", "h6", "address", "blockquote", "dd", "dt", "dl", "figcaption", "figure",
    "nav", "aside", "main", "form", "label", "button", "option", "hr", "pre",
}
CTA_RE = re.compile(r"\b(book(\s+now|\s+online|\s+an?\s+appointment)?|appointment|schedule|contact\s+us|get\s+a\s+quote|"
                    r"request|reserve|reservation|call\s+(us|now|today)|order\s+online|free\s+consult)", re.I)
COPYRIGHT_RE = re.compile(r"(?:©|&copy;|\(c\)|copyright)\s*(?:[A-Za-z .,]{0,40})?(?:(?:19|20)\d{2}\s*[-–]\s*)?((?:19|20)\d{2})", re.I)


@dataclass
class PageData:
    url: str
    title: str = ""
    text: str = ""
    links: list[tuple[str, str]] = field(default_factory=list)
    emails: list[EmailHit] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    socials: list[SocialProfile] = field(default_factory=list)
    people: list[PersonHit] = field(default_factory=list)
    org_names: list[str] = field(default_factory=list)
    homepage: HomepageSignals | None = None


def html_to_text(soup: BeautifulSoup) -> str:
    for tag in soup(["script", "style", "noscript", "svg", "template", "iframe", "head"]):
        tag.decompose()
    for tag in soup.find_all(list(BLOCK_TAGS)):
        tag.insert_before("\n")
        tag.insert_after("\n")
    text = soup.get_text("")
    lines = (re.sub(r"[ \t\r\f\v\u00a0]+", " ", ln).strip() for ln in text.split("\n"))
    return "\n".join(ln for ln in lines if ln)


def _walk_jsonld(obj, out: list[dict]) -> None:
    if isinstance(obj, list):
        for item in obj:
            _walk_jsonld(item, out)
    elif isinstance(obj, dict):
        out.append(obj)
        for key in ("@graph", "founder", "founders", "employee", "employees", "member", "members", "author",
                    "contactPoint", "department", "subOrganization", "worksFor"):
            if key in obj:
                _walk_jsonld(obj[key], out)


def _types(obj: dict) -> set[str]:
    t = obj.get("@type", [])
    return {str(x).lower() for x in (t if isinstance(t, list) else [t])}


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def parse_jsonld(soup: BeautifulSoup) -> list[dict]:
    objs: list[dict] = []
    for script in soup.find_all("script", attrs={"type": re.compile("ld\\+json", re.I)}):
        raw = script.string or script.get_text() or ""
        try:
            data = json.loads(raw.strip())
        except (json.JSONDecodeError, ValueError):
            continue
        _walk_jsonld(data, objs)
    return objs


def jsonld_entities(objs: list[dict], source: str) -> tuple[list[PersonHit], list[EmailHit], list[str], list[str], list[str]]:
    """Return (people, emails, phones, org_names, same_as_urls)."""
    people: list[PersonHit] = []
    emails: list[EmailHit] = []
    phones: list[str] = []
    orgs: list[str] = []
    same_as: list[str] = []
    for obj in objs:
        types = _types(obj)
        for url in _as_list(obj.get("sameAs")):
            if isinstance(url, str):
                same_as.append(url)
        email = obj.get("email")
        if isinstance(email, str):
            valid = valid_email(email.replace("mailto:", ""))
            if valid:
                emails.append(EmailHit(email=valid, source=source, source_type="jsonld", context=str(obj.get("name", ""))[:200]))
        tel = obj.get("telephone")
        if isinstance(tel, str):
            phones.append(tel)
        if "person" in types and isinstance(obj.get("name"), str):
            title = obj.get("jobTitle") if isinstance(obj.get("jobTitle"), str) else None
            people.append(PersonHit(name=obj["name"].strip(), title=title, source=source, source_type="jsonld",
                                    email=valid_email(email) if isinstance(email, str) else None,
                                    signals=["structured_data"]))
        elif types and isinstance(obj.get("name"), str) and "person" not in types:
            if types & {"organization", "localbusiness", "corporation", "dentist", "medicalbusiness", "store",
                        "restaurant", "hotel", "realestateagent", "professionalservice", "legalservice",
                        "healthandbeautybusiness", "foodestablishment", "lodgingbusiness", "medicalclinic"} \
                    or any(t.endswith(("business", "organization")) for t in types):
                orgs.append(obj["name"].strip())
            for founder in _as_list(obj.get("founder")):
                if isinstance(founder, str):
                    people.append(PersonHit(name=founder.strip(), title="Founder", role="Founder", source=source,
                                            source_type="jsonld", signals=["structured_data", "website_role"]))
                elif isinstance(founder, dict) and isinstance(founder.get("name"), str):
                    title = founder.get("jobTitle") if isinstance(founder.get("jobTitle"), str) else "Founder"
                    people.append(PersonHit(name=founder["name"].strip(), title=title, source=source,
                                            source_type="jsonld", signals=["structured_data"]))
    return people, emails, phones, orgs, same_as


def homepage_signals(url: str, status: int, elapsed_ms: int, html: str, soup: BeautifulSoup) -> HomepageSignals:
    meta = lambda **kw: soup.find("meta", attrs=kw)  # noqa: E731
    viewport = meta(name=re.compile("^viewport$", re.I))
    desc = meta(name=re.compile("^description$", re.I))
    generator = meta(name=re.compile("^generator$", re.I))
    title = soup.title.get_text(strip=True) if soup.title else ""
    years = [int(y) for y in COPYRIGHT_RE.findall(html)]
    this_year = dt.date.today().year
    years = [y for y in years if 1995 <= y <= this_year + 1]
    jquery = None
    for script in soup.find_all("script", src=True):
        m = re.search(r"jquery[.-]?(\d+\.\d+(?:\.\d+)?)(?:\.min)?\.js", script["src"], re.I)
        if m:
            jquery = m.group(1)
            break
    link_texts = " ".join(a.get_text(" ", strip=True) for a in soup.find_all(["a", "button"])[:400])
    return HomepageSignals(
        url=url,
        status=status,
        https=url.lower().startswith("https://"),
        elapsed_ms=elapsed_ms,
        html_bytes=len(html.encode("utf-8", errors="ignore")),
        has_viewport=viewport is not None,
        title=title[:200],
        meta_description=(desc.get("content", "") if desc else "")[:300],
        generator=(generator.get("content", "") if generator else "")[:100],
        copyright_year=max(years) if years else None,
        has_tel_link=soup.find("a", href=re.compile(r"^\s*tel:", re.I)) is not None,
        has_form=soup.find("form") is not None,
        has_cta_text=bool(CTA_RE.search(link_texts)),
        table_layout=any(t.find("table") is not None for t in soup.find_all("table")[:20]),
        has_flash=bool(soup.find(["object", "embed"], attrs={"type": re.compile("flash", re.I)})
                       or re.search(r"\.swf[\"'?]", html, re.I)),
        jquery_version=jquery,
        has_favicon=soup.find("link", rel=lambda v: v and any("icon" in r.lower() for r in (v if isinstance(v, list) else [v]))) is not None,
        has_jsonld=soup.find("script", attrs={"type": re.compile("ld\\+json", re.I)}) is not None,
    )


def extract_page(
    html: str,
    url: str,
    *,
    people_extractor: PeopleExtractor,
    business_name: str = "",
    default_country: str = "CA",
    is_homepage: bool = False,
    status: int = 200,
    elapsed_ms: int = 0,
) -> PageData:
    soup = BeautifulSoup(html, "lxml")
    page = PageData(url=url, title=soup.title.get_text(strip=True)[:200] if soup.title else "")
    if is_homepage:
        page.homepage = homepage_signals(url, status, elapsed_ms, html, soup)

    jsonld = parse_jsonld(soup)
    j_people, j_emails, j_phones, j_orgs, same_as = jsonld_entities(jsonld, url)
    og_site = soup.find("meta", attrs={"property": "og:site_name"})
    if og_site and og_site.get("content"):
        j_orgs.append(og_site["content"].strip())
    page.org_names = j_orgs

    links: list[tuple[str, str]] = []
    mailtos: list[EmailHit] = []
    tel_numbers: list[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        text = a.get_text(" ", strip=True)[:120]
        low = href.lower()
        if low.startswith("mailto:"):
            address = unquote(href[7:].split("?")[0]).strip()
            for part in address.split(","):
                email = valid_email(part)
                if email:
                    parent_text = a.find_parent(["p", "div", "li", "td", "section"])
                    ctx = parent_text.get_text(" ", strip=True)[:300] if parent_text else text
                    mailtos.append(EmailHit(email=email, source=url, source_type="website", context=ctx))
            continue
        if low.startswith("tel:"):
            tel_numbers.append(href[4:])
            continue
        if "/cdn-cgi/l/email-protection#" in low:
            decoded = decode_cfemail(href.split("#", 1)[1])
            email = valid_email(decoded or "")
            if email:
                mailtos.append(EmailHit(email=email, source=url, source_type="website", context=text))
            continue
        if low.startswith(("javascript:", "#", "data:", "sms:", "whatsapp:")):
            continue
        links.append((urljoin(url, href), text))
    for el in soup.find_all(attrs={"data-cfemail": True}):
        email = valid_email(decode_cfemail(el["data-cfemail"]) or "")
        if email:
            mailtos.append(EmailHit(email=email, source=url, source_type="website", context=el.parent.get_text(" ", strip=True)[:200] if el.parent else None))
    page.links = links

    raw_html_emails = emails_from_text(html, url, "website")  # catches emails inside attributes/scripts
    text = html_to_text(soup)
    page.text = text
    text_emails = emails_from_text(text, url, "website")

    seen: dict[str, EmailHit] = {}
    for hit in [*mailtos, *text_emails, *j_emails, *raw_html_emails]:
        seen.setdefault(hit.email, hit)
    page.emails = list(seen.values())

    phones = phones_from_text("\n".join([text, *tel_numbers, *j_phones]), default_country)
    page.phones = phones
    page.socials = socials_from_links(links + [(u, "") for u in same_as], url, "website")

    people = people_extractor.extract(text, url, "website", business_name)
    for p in j_people:
        cleaned = clean_person_name(p.name, set(name_tokens(business_name)))
        if cleaned:
            p.name = cleaned[0]
            if p.title and not p.role:
                p.role = people_extractor.roles.canonical_title(p.title)
            if p.role and "website_role" not in p.signals:
                p.signals.append("website_role")
            people.append(p)
    page.people = people
    return page


def pdf_to_text(data: bytes, max_pages: int = 20) -> str:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((page.extract_text() or "") for page in reader.pages[:max_pages])
    except Exception:  # malformed PDFs are common; treat as empty
        return ""
