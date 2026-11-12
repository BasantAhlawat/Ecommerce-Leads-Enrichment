"""Turn pipeline outputs into the configured output columns (config/fields.yaml)."""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import urlsplit

from app.email_templates import render, selected_template, template_values
from app.models import AuditReport, Business, EmailRecord, Firmographics, Person, SiteSnapshot, SocialProfile
from app.pipeline.business_profiles import format_points
from app.pipeline.extractors import classify_social, clean_social_url
from app.pipeline.firmographics import country_name

GENERIC_LOCALS = ("support", "info", "hello", "help", "sales", "contact", "service", "customerservice", "care",
                  "orders", "team", "admin", "office", "enquiries", "inquiries", "returns", "shop", "store", "hey",
                  "hi", "howdy", "cs", "customercare", "customer-care", "customer.service", "wholesale", "press",
                  "media", "marketing", "partnerships", "collabs", "collab", "pr", "feedback", "mail", "email")
PLATFORM_LABELS = {"linkedin_company": "Linkedin", "linkedin_person": "Linkedin", "facebook": "Facebook",
                   "instagram": "Instagram", "x": "X/Twitter", "youtube": "Youtube", "tiktok": "Tiktok",
                   "pinterest": "Pinterest"}
PLATFORM_ORDER = ["linkedin_company", "linkedin_person", "facebook", "instagram", "tiktok", "youtube", "x", "pinterest"]
SOCIAL_SITES = {"linkedin_company": "linkedin.com/company", "instagram": "instagram.com", "facebook": "facebook.com",
                "x": "x.com", "youtube": "youtube.com", "tiktok": "tiktok.com", "pinterest": "pinterest.com"}
SITE_NAME_RE = re.compile(r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']{2,60})["\']', re.I)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text).lower())


def input_columns(original: list[str], fields_cfg: dict[str, Any]) -> dict[str, str]:
    """Enabled field key -> input column with the same (fuzzy) header, e.g. 'Resons of Outreach'."""
    by_slug = {_slug(h): h for h in original}
    taken: set[str] = set()

    def match(label: str) -> str | None:
        s = _slug(label)
        if s in by_slug and by_slug[s] not in taken:
            return by_slug[s]
        best = max(((SequenceMatcher(None, s, hs).ratio(), h) for hs, h in by_slug.items() if h not in taken),
                   default=(0.0, None))
        return best[1] if best[0] >= 0.85 else None

    mapping: dict[str, str] = {}
    for key, cfg in fields_cfg.items():
        if not (cfg or {}).get("enabled"):
            continue
        existing = match(cfg.get("label", key)) or match(key)
        if existing is not None:
            taken.add(existing)
            mapping[key] = existing
    return mapping


def prefilled_fields(original_row: dict[str, Any], columns: dict[str, str]) -> set[str]:
    """Fields already filled in the input row; the website is the row key, so it is always looked at."""
    return {key for key, header in columns.items()
            if key != "website" and str(original_row.get(header) or "").strip()}


def _business_name(business: Business, snap: SiteSnapshot | None) -> str:
    if snap and snap.platform.store_name:
        return snap.platform.store_name.strip()
    home = snap.page("home") if snap else None
    found = SITE_NAME_RE.search(home.html) if home and home.html else None
    return found.group(1).strip() if found else business.name


async def search_missing_socials(search, brand: str, domain: str, existing: list[SocialProfile], cfg: dict[str, Any], log) -> list[SocialProfile]:
    found: list[SocialProfile] = []
    present = {profile.platform for profile in existing}
    if search is None or not cfg.get("search_missing") or not domain:
        return found
    for platform in cfg.get("search_platforms", SOCIAL_SITES):
        if platform in present or platform not in SOCIAL_SITES:
            continue
        query = f'site:{SOCIAL_SITES[platform]} "{brand}" "{domain}"'
        try:
            results = await search.search(query, max_results=5)
        except Exception as exc:
            log(f"social search failed ({platform}): {type(exc).__name__}")
            continue
        for result in results:
            blob = f"{result.title} {result.snippet}"
            brand_matches = bool(brand.strip()) and bool(re.search(rf"\b{re.escape(brand.strip())}\b", blob, re.I))
            domain_matches = bool(re.search(rf"(?<![\w.-]){re.escape(domain)}(?![\w.-])", blob, re.I))
            if classify_social(result.url) != platform or not brand_matches or not domain_matches:
                continue
            url = clean_social_url(result.url)
            if not urlsplit(url).path:
                continue
            found.append(SocialProfile(platform=platform, url=url, name=result.title, source=result.url, source_type="search"))
            break
    return found


def _support_mails(emails: list[str], domain: str) -> list[str]:
    label = domain.split(".")[0] if domain else ""

    def generic(local: str) -> bool:
        local = local.split("+")[0]
        return local in GENERIC_LOCALS or (bool(label) and local == label)

    out = []
    for e in emails:
        local, _, dom = e.lower().partition("@")
        if (dom == domain or dom.endswith("." + domain) or not domain) and generic(local):
            out.append(e.lower())
    if not out:
        out = [e.lower() for e in emails if generic(e.lower().split("@")[0])]
    return sorted(dict.fromkeys(out))


def _social_handles(socials: list[SocialProfile], fmt: str) -> str:
    by_platform: dict[str, str] = {}
    for s in socials:
        by_platform.setdefault(s.platform, s.url)
    ordered = [p for p in PLATFORM_ORDER if p in by_platform]
    if fmt == "urls":
        return ", ".join(by_platform[p] for p in ordered)
    names = []
    for p in ordered:
        label = PLATFORM_LABELS.get(p, p.title())
        if label not in names:
            names.append(label)
    return ", ".join(names)


def _decision_makers(people: list[Person], records: list[EmailRecord], cfg: dict[str, Any]) -> str:
    roles = [r.lower() for r in cfg.get("roles", [])]
    fmt = cfg.get("format", "{role}:{email}")
    max_n = int(cfg.get("max", 5))
    by_person: dict[str, EmailRecord] = {}
    for r in sorted(records, key=lambda r: (r.source_type == "generated", -r.confidence)):
        if r.person_name and r.person_name not in by_person:
            by_person[r.person_name] = r
    items: list[str] = []
    for p in people:
        role = (p.role or p.title or "").strip()
        if roles and not any(role.lower().startswith(r) or r in role.lower() for r in roles):
            continue
        rec = by_person.get(p.name)
        email = rec.email if rec else (p.email or "")
        if rec and rec.source_type == "generated" and rec.status != "valid":
            email += " (guessed)"
        if not email and "{email}" in fmt and "{name}" not in fmt:
            fmt_use = "{role}:{name}"
        else:
            fmt_use = fmt
        items.append(fmt_use.format(role=role or "Contact", name=p.name, email=email or "n/a", linkedin=p.linkedin_url or ""))
        if len(items) >= max_n:
            break
    return ", ".join(items)


def resolve_fields(fields_cfg: dict[str, Any], *, business: Business, snap: SiteSnapshot | None,
                   audit: AuditReport | None, firmo: Firmographics | None, people: list[Person],
                   records: list[EmailRecord], crawl_emails: list[str], socials: list[SocialProfile],
                   crawl_phones: list[str] | None = None, decision_maker: Person | None = None) -> dict[str, Any]:
    """Return {field_key: value} for every enabled field."""
    out: dict[str, Any] = {}
    domain = (snap.domain if snap and snap.domain else business.domain) or ""
    for key, cfg in fields_cfg.items():
        if not (cfg or {}).get("enabled"):
            continue
        if key == "website":
            url = business.website or (snap.final_url if snap else "")
            if snap and snap.final_url and snap.final_url.startswith("https://") and url.startswith("http://"):
                url = "https://" + url[len("http://"):]
            out[key] = url
        elif key == "business_name":
            out[key] = _business_name(business, snap)
        elif key == "country":
            out[key] = country_name(firmo.country) if firmo and firmo.country else ""
        elif key == "state":
            out[key] = firmo.state if firmo else ""
        elif key == "category":
            out[key] = snap.classification.category if snap and snap.classification else (firmo.category if firmo else "")
        elif key == "sub_category":
            out[key] = snap.classification.niche if snap and snap.classification else (firmo.sub_category if firmo else "")
        elif key == "business_type":
            out[key] = ", ".join(snap.classification.business_types) if snap and snap.classification else (firmo.business_type if firmo else "")
        elif key == "ecommerce":
            check = snap.ecommerce if snap else None
            out[key] = f"{'Yes' if check.is_ecommerce else 'No'} - {check.reason or 'no store signals'}" if check else ""
        elif key == "visitors":
            out[key] = firmo.visitors if firmo and firmo.visitors else ""
        elif key == "avg_ticket_cost":
            if snap and snap.catalog.prices:
                stat = cfg.get("statistic", "median")
                val = snap.catalog.mean_price if stat == "mean" else snap.catalog.median_price
                cur = snap.catalog.currency or snap.platform.currency
                out[key] = f"{val:.2f} {cur}".strip() if val is not None else ""
            else:
                out[key] = ""
        elif key == "revenue":
            out[key] = firmo.revenue if firmo else ""
        elif key == "est_revenue":
            out[key] = firmo.est_revenue if firmo else ""
        elif key == "decision_makers":
            out[key] = _decision_makers(people, records, cfg)
        elif key == "support_mails":
            emails = list(dict.fromkeys([*(snap.emails if snap else []), *crawl_emails,
                                         *(r.email for r in records if r.source_type != "generated")]))
            out[key] = ", ".join(_support_mails(emails, domain))
        elif key == "phone":
            phones: dict[str, str] = {}
            for phone in [*(snap.phones if snap else []), *(crawl_phones or []), business.phone]:
                digits = re.sub(r"\D", "", phone)
                if digits:
                    phones.setdefault(digits, phone.strip())
            out[key] = ", ".join(phones.values())
        elif key == "social_handles":
            all_socials = [*(snap.socials if snap else []), *socials, *(firmo.socials if firmo else [])]
            out[key] = _social_handles(all_socials, cfg.get("format", "urls"))
        elif key == "reasons_of_outreach":
            out[key] = audit.reasons_text if audit else ""
        elif key == "personalized_line":
            out[key] = snap.personalized_opener.text if snap and snap.personalized_opener else ""
        elif key == "email_message":
            template = selected_template()
            if template is None:
                out[key] = ""
                continue
            values = template_values(
                decision_maker=decision_maker,
                company=(snap.platform.store_name if snap and snap.platform.store_name else business.name) or "",
                website=business.website or (snap.final_url if snap else ""), domain=domain,
                personalized_line=snap.personalized_opener.text if snap and snap.personalized_opener else "")
            out[key] = render(template["message"], values)
        elif key == "important_points":
            out[key] = format_points(audit.points, cfg.get("format", "status")) if audit else ""
        else:
            out[key] = ""
    return out
