"""Find a business's official website from public search results."""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Callable
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from app.models import Business, Evidence, SearchResult, SocialProfile, WebsiteCandidate, WebsiteResult
from app.net import HttpClient
from app.pipeline.extractors import classify_social, clean_social_url
from app.pipeline.normalizer import (
    domain_label, extract_domain, is_non_official_domain, name_key, name_tokens, normalize_address_key,
    normalize_url, phone_tail, registrable_domain,
)
from app.search import SearchService

LogFn = Callable[[str], None]
GENERIC_NAME_WORDS = {"dental", "dentistry", "clinic", "centre", "center", "salon", "spa", "restaurant", "cafe",
                      "hotel", "inn", "realty", "real", "estate", "law", "group", "studio", "shop", "store", "care",
                      "health", "family", "office", "services", "co", "the", "and"}


def build_queries(business: Business) -> list[str]:
    name = business.name
    queries = []
    if business.city:
        queries.append(f'"{name}" {business.city}')
    if business.phone_digits and len(business.phone_digits) >= 10:
        local = business.phone_digits[-10:]
        queries.append(f'"{name}" "{local[:3]}-{local[3:6]}-{local[6:]}"')
    if business.address:
        street = business.address.split(",")[0]
        queries.append(f'"{name}" {street}')
    if not queries:
        queries.append(f'"{name}"')
    return queries


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _street_key(address: str) -> str:
    """'123 King St W, Toronto' -> '123 king'."""
    first = normalize_address_key(address.split(",")[0]) if address else ""
    m = re.match(r"(\d+[a-z]?)\s+([a-z]+)", first)
    return f"{m.group(1)} {m.group(2)}" if m else ""


def name_domain_similarity(business_name: str, domain: str) -> float:
    label = _compact(domain_label(domain))
    full = _compact(name_key(business_name))
    if not label or not full:
        return 0.0
    ratio = SequenceMatcher(None, full, label).ratio()
    tokens = [t for t in name_tokens(business_name) if len(t) >= 3]
    distinctive = [t for t in tokens if t not in GENERIC_NAME_WORDS] or tokens
    contained = sum(1 for t in distinctive if t in label) / len(distinctive) if distinctive else 0.0
    initials = "".join(t[0] for t in tokens)
    acronym = 0.7 if len(initials) >= 3 and label.startswith(initials) else 0.0
    return max(ratio, contained, acronym)


def score_search_result(business: Business, result: SearchResult) -> tuple[float, list[str]]:
    domain = extract_domain(result.url)
    if not domain or is_non_official_domain(domain):
        return 0.0, ["directory/social domain"]
    reasons: list[str] = []
    sim = name_domain_similarity(business.name, domain)
    score = 0.45 * sim
    if sim >= 0.6:
        reasons.append(f"domain matches name ({sim:.2f})")
    title_low = result.title.lower()
    tokens = name_tokens(business.name)
    if tokens:
        frac = sum(1 for t in tokens if t in title_low) / len(tokens)
        score += 0.2 * frac
        if frac >= 0.6:
            reasons.append("title matches name")
    blob = f"{result.title} {result.snippet}"
    digits = re.sub(r"\D", "", blob)
    tail = phone_tail(business.phone_digits)
    if tail and tail in digits:
        score += 0.2
        reasons.append("phone in snippet")
    if business.city and business.city.lower() in blob.lower():
        score += 0.05
        reasons.append("city in snippet")
    street = _street_key(business.address)
    if street and street in normalize_address_key(blob):
        score += 0.1
        reasons.append("address in snippet")
    path_depth = len([p for p in urlsplit(result.url).path.split("/") if p])
    if path_depth > 2:
        score -= 0.05
    return max(0.0, min(score, 1.0)), reasons


def verify_homepage(business: Business, html: str) -> tuple[float, list[str]]:
    """Extra points when the candidate homepage itself mentions the phone/name/address."""
    soup = BeautifulSoup(html, "lxml")
    title = (soup.title.get_text(" ", strip=True) if soup.title else "").lower()
    text = soup.get_text(" ", strip=True)
    bonus, reasons = 0.0, []
    tail = phone_tail(business.phone_digits)
    if tail and tail in re.sub(r"\D", "", text):
        bonus += 0.25
        reasons.append("phone on homepage")
    tokens = name_tokens(business.name)
    if tokens and sum(1 for t in tokens if t in title) / len(tokens) >= 0.6:
        bonus += 0.1
        reasons.append("name in homepage title")
    street = _street_key(business.address)
    if street and street in normalize_address_key(text):
        bonus += 0.1
        reasons.append("address on homepage")
    elif business.city and business.city.lower() in text.lower():
        bonus += 0.05
        reasons.append("city on homepage")
    return bonus, reasons


def _social_from_result(business: Business, result: SearchResult) -> SocialProfile | None:
    platform = classify_social(result.url)
    if not platform or platform == "linkedin_person":
        return None
    tokens = name_tokens(business.name)
    title_low = result.title.lower()
    if tokens and sum(1 for t in tokens if t in title_low) / len(tokens) < 0.6:
        return None
    return SocialProfile(platform=platform, url=clean_social_url(result.url), name=result.title[:120],
                         source=result.url, source_type="search")


class WebsiteDiscovery:
    def __init__(self, http: HttpClient, search: SearchService | None, accept_threshold: float = 0.5):
        self.http = http
        self.search = search
        self.accept_threshold = accept_threshold

    async def discover(self, business: Business, log: LogFn | None = None) -> WebsiteResult:
        log = log or (lambda _m: None)
        result = WebsiteResult()
        if business.website:
            domain = extract_domain(business.website)
            platform = classify_social(business.website)
            if not is_non_official_domain(domain):
                result.url, result.domain, result.method, result.confidence = business.website, domain, "input", 0.95
                result.evidence.append(Evidence(value=business.website, source="input_file", source_type="input"))
                log(f"Website from input: {domain}")
                return result
            if platform:
                result.socials.append(SocialProfile(platform=platform, url=clean_social_url(business.website),
                                                    source="input_file", source_type="input"))
            log(f"Input website {domain} is a directory/social page, searching for official site")

        if not self.search or not self.search.available:
            log("No website and search disabled")
            return result

        candidates: dict[str, WebsiteCandidate] = {}
        tried_engines: set[str] = set()
        for query in build_queries(business):
            async for engine, results in self.search.search_engines(query, max_results=10, limit=1):
                tried_engines.add(engine)
                self._absorb(business, results, candidates, result)
            best = max(candidates.values(), key=lambda c: c.score, default=None)
            if best and best.score >= 0.75:
                break
        best = max(candidates.values(), key=lambda c: c.score, default=None)
        if (not best or best.score < self.accept_threshold) and len(self.search.engines) > 1:
            # Second opinion from a different engine before giving up.
            query = build_queries(business)[0]
            results = await self.search.search(query, skip=tried_engines)
            self._absorb(business, results, candidates, result)

        top = sorted(candidates.values(), key=lambda c: c.score, reverse=True)[:3]
        for cand in top:
            if cand.score < 0.2:
                continue
            try:
                resp = await self.http.get(cand.url, respect_robots=True)
            except (PermissionError, httpx.HTTPError, OSError):
                cand.reasons.append("homepage not reachable")
                cand.score = max(0.0, cand.score - 0.1)
                continue
            if resp.status < 400 and resp.is_html:
                bonus, reasons = verify_homepage(business, resp.text)
                cand.score = min(1.0, cand.score + bonus)
                cand.reasons.extend(reasons)
                cand.phone_on_homepage = "phone on homepage" in reasons
            else:
                cand.score = max(0.0, cand.score - 0.1)
                cand.reasons.append(f"homepage HTTP {resp.status}")

        result.candidates = sorted(candidates.values(), key=lambda c: c.score, reverse=True)[:5]
        # A listing page can show the business's name/phone in a snippet, so the domain itself must
        # resemble the business name, or be a root domain whose homepage shows the business's phone.
        accepted = [c for c in result.candidates if c.score >= self.accept_threshold
                    and (c.name_match >= 0.5
                         or (c.phone_on_homepage and registrable_domain(c.domain) == c.domain))]
        best = accepted[0] if accepted else (result.candidates[0] if result.candidates else None)
        if best and accepted:
            result.url, result.domain, result.method = best.url, best.domain, "search"
            result.confidence = round(best.score, 2)
            result.evidence.append(Evidence(value=best.url, source=best.source, source_type="search",
                                            snippet="; ".join(best.reasons)))
            log(f"Website found: {best.domain} (score {best.score:.2f})")
        else:
            log("No official website found" + (f" (best {best.domain} {best.score:.2f})" if best else ""))
        return result

    @staticmethod
    def _absorb(business: Business, results: list[SearchResult], candidates: dict[str, WebsiteCandidate],
                result: WebsiteResult) -> None:
        for r in results:
            social = _social_from_result(business, r)
            if social and all(s.url != social.url for s in result.socials):
                result.socials.append(social)
            score, reasons = score_search_result(business, r)
            if score <= 0:
                continue
            domain = extract_domain(r.url)
            home = normalize_url(f"{urlsplit(r.url).scheme}://{urlsplit(r.url).netloc}/")
            existing = candidates.get(domain)
            if existing is None:
                candidates[domain] = WebsiteCandidate(url=home, domain=domain, score=score, reasons=reasons,
                                                      source=f"search:{r.engine}:{r.query}",
                                                      name_match=name_domain_similarity(business.name, domain))
            else:
                if score > existing.score:
                    existing.score, existing.reasons = score, reasons
                existing.score = min(1.0, existing.score + 0.05)  # seen in multiple results
