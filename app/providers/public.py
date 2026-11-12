"""Free, public-information providers."""
from __future__ import annotations

import re

from app.config import Settings
from app.models import EmailRecord, Person, PersonHit, SearchResult, SocialProfile
from app.pipeline.email_discovery import generated_records, published_records
from app.pipeline.extractors import PeopleExtractor, clean_person_name, clean_social_url, emails_from_text
from app.pipeline.normalizer import is_email_guess_site, is_freemail, name_tokens, registrable_domain
from app.pipeline.roles import RoleConfig
from app.providers.base import BusinessContext, EnrichmentProvider
from app.search import SearchService
from app.verification import DnsVerifier, SmtpVerifier


def mentions_business(business_name: str, text: str, threshold: float = 0.6) -> bool:
    tokens = name_tokens(business_name)
    if not tokens:
        return False
    low = text.lower()
    return sum(1 for t in tokens if t in low) / len(tokens) >= threshold


class WebsiteProvider(EnrichmentProvider):
    """People and emails published on the official website (crawled earlier)."""

    name = "website"

    async def find_person(self, business: BusinessContext) -> list[PersonHit]:
        return list(business.crawl.people) if business.crawl else []

    async def find_email(self, person: Person | None, business: BusinessContext) -> list[EmailRecord]:
        if not business.crawl:
            return []
        return published_records(business.crawl.emails, business.people, business.email_domain)


class SearchProvider(EnrichmentProvider):
    """Public web search for owners/managers and published emails (search snippets only)."""

    name = "search"

    def __init__(self, search: SearchService, people_extractor: PeopleExtractor, roles: RoleConfig):
        self.search = search
        self.extractor = people_extractor
        self.roles = roles

    def _role_words(self, category_key: str | None) -> list[str]:
        wanted = [r for r in self.roles.priority_list(category_key) if r not in ("Practice Owner",)]
        words: list[str] = []
        for role in ["Owner", "Founder", *wanted]:
            word = role.lower()
            if word not in words:
                words.append(word)
        return words[:3]

    async def find_person(self, business: BusinessContext) -> list[PersonHit]:
        b = business.business
        place = b.city or ""
        hits: list[PersonHit] = []
        for role in self._role_words(business.category_key):
            query = f'"{b.name}" {place} {role}'.replace("  ", " ")
            results = await self.search.search(query, max_results=10)
            for r in results:
                if "linkedin.com" in r.url:
                    continue  # handled by LinkedInDiscoveryProvider
                text = f"{r.title}\n{r.snippet}"
                if not mentions_business(b.name, text):
                    continue
                for hit in self.extractor.extract(r.snippet, r.url, "search", b.name):
                    if hit.role:
                        hit.signals = ["search_confirms"]
                        hit.snippet = r.snippet[:300]
                        hits.append(hit)
            if any(self.roles.role_rank(h.role, business.category_key) >= 0.5 for h in hits):
                break
        if hits:
            business.log(f"Search found {len(hits)} person mention(s)")
        return hits

    async def find_email(self, person: Person | None, business: BusinessContext) -> list[EmailRecord]:
        b = business.business
        domain = business.email_domain
        queries = [f'"{b.name}" {b.city} email'.replace("  ", " ")]
        if domain:
            queries.insert(0, f'"@{domain}"')
        records: dict[str, EmailRecord] = {}
        for query in queries:
            for r in await self.search.search(query, max_results=10):
                if is_email_guess_site(r.url):
                    continue
                text = f"{r.title}\n{r.snippet}"
                for hit in emails_from_text(text, r.url, "search"):
                    edomain = hit.email.split("@")[1]
                    on_domain = domain and registrable_domain(edomain) == registrable_domain(domain)
                    if not on_domain and not (is_freemail(edomain) and mentions_business(b.name, text)):
                        continue
                    records.setdefault(hit.email, EmailRecord(
                        email=hit.email, domain=edomain, source=r.url, source_type="search",
                        signals=["published_in_search"] + (["freemail"] if is_freemail(edomain) else []),
                        status_detail=r.snippet[:200],
                    ))
            if records:
                break
        return list(records.values())


LINKEDIN_TITLE_RE = re.compile(r"\s+[-–—|]\s+")


def parse_linkedin_result(result: SearchResult) -> tuple[str, str | None, str | None]:
    """'John Smith - Owner - ABC Dental | LinkedIn' -> (name, title, company)."""
    title = re.sub(r"\s*[|\-–—]\s*LinkedIn.*$", "", result.title, flags=re.I).strip()
    parts = [p.strip() for p in LINKEDIN_TITLE_RE.split(title) if p.strip()]
    name = parts[0] if parts else ""
    job, company = None, None
    if len(parts) >= 3:
        job, company = parts[1], parts[2]
    elif len(parts) == 2:
        company = parts[1]
    m = re.search(r"([A-Z][\w &/,'-]{1,60}?)\s+at\s+([^·\n.]{2,80})", result.snippet)
    if m:
        job = job or m.group(1).strip()
        company = company or m.group(2).strip()
    return name, job, company


class LinkedInDiscoveryProvider(EnrichmentProvider):
    """Reads only public search-result titles/snippets for LinkedIn URLs. Never fetches LinkedIn pages."""

    name = "linkedin"

    def __init__(self, search: SearchService, roles: RoleConfig):
        self.search = search
        self.roles = roles

    async def find_person(self, business: BusinessContext) -> list[PersonHit]:
        b = business.business
        btokens = set(name_tokens(b.name))
        hits: list[PersonHit] = []
        queries = [f'site:linkedin.com/in "{b.name}" {b.city}'.strip()]
        dm = business.decision_maker if business.decision_maker and not business.decision_maker.linkedin_url else None
        if dm:
            queries.insert(0, f'site:linkedin.com/in "{dm.name}" "{b.name}"')
        for query in queries:
            for r in await self.search.search(query, max_results=10):
                if "linkedin.com/in/" not in r.url:
                    continue
                name, job, company = parse_linkedin_result(r)
                cleaned = clean_person_name(name, btokens)
                if not cleaned:
                    continue
                if not mentions_business(b.name, f"{company or ''} {r.title} {r.snippet}"):
                    continue
                role = self.roles.canonical_title(job) if job else None
                hits.append(PersonHit(
                    name=cleaned[0], title=job, role=role, source=r.url, source_type="linkedin",
                    snippet=f"{r.title} | {r.snippet}"[:300], linkedin_url=clean_social_url(r.url),
                    signals=["linkedin_confirms"],
                ))
            if hits:
                break
        company_results = await self.search.search(f'site:linkedin.com/company "{b.name}"', max_results=5)
        for r in company_results:
            if "linkedin.com/company/" in r.url and mentions_business(b.name, r.title):
                url = clean_social_url(r.url)
                if all(s.url != url for s in business.socials):
                    business.socials.append(SocialProfile(platform="linkedin_company", url=url, name=r.title[:120],
                                                          source=r.url, source_type="search"))
                break
        if hits:
            business.log(f"LinkedIn search results matched {len(hits)} person(s)")
        return hits


class EmailPatternProvider(EnrichmentProvider):
    """Generates candidate addresses for a person (never marked as verified)."""

    name = "email_pattern"

    def __init__(self, max_candidates: int = 6):
        self.max_candidates = max_candidates
        self.last_pattern: str | None = None

    async def find_email(self, person: Person | None, business: BusinessContext) -> list[EmailRecord]:
        if person is None or not business.email_domain or is_freemail(business.email_domain):
            return []
        published = published_records(business.crawl.emails, business.people, business.email_domain) \
            if business.crawl else []
        records, observed = generated_records(person, business.email_domain, published, business.people,
                                              self.max_candidates)
        if records:
            business.log(f"Generated {len(records)} email candidates"
                         + (f" (observed pattern: {observed})" if observed else " (no observed pattern)"))
        return records


class DNSProvider(EnrichmentProvider):
    name = "dns"

    def __init__(self, dns: DnsVerifier):
        self.dns = dns

    async def verify_emails(self, emails: list[EmailRecord], business: BusinessContext) -> None:
        for domain in {e.domain for e in emails}:
            mx = await self.dns.mx(domain)
            business.log(f"MX {domain}: {mx.status}" + (f" ({mx.hosts[0]})" if mx.hosts else ""))
            for rec in emails:
                if rec.domain != domain:
                    continue
                rec.status = mx.email_status
                if mx.status == "mx_found" and "mx_exists" not in rec.signals:
                    rec.signals.append("mx_exists")


class SMTPProvider(EnrichmentProvider):
    name = "smtp"

    def __init__(self, smtp: SmtpVerifier, dns: DnsVerifier, settings: Settings):
        self.smtp = smtp
        self.dns = dns
        self.settings = settings

    def select(self, emails: list[EmailRecord], dm: Person | None) -> list[EmailRecord]:
        """Probe only the few most useful addresses."""
        chosen: list[EmailRecord] = []
        generated = [e for e in emails if e.source_type == "generated" and dm and e.person_name == dm.name]
        generated.sort(key=lambda e: (not e.pattern_observed,))
        chosen.extend(generated[: self.settings.smtp_max_candidates_per_person])
        published = [e for e in emails if e.source_type != "generated" and not is_freemail(e.domain)]
        published.sort(key=lambda e: (e.person_name is None, e.kind == "generic"))
        chosen.extend(published[:2])
        return [e for e in chosen if e.status == "domain_can_receive_email"]

    async def verify_emails(self, emails: list[EmailRecord], business: BusinessContext) -> None:
        if not self.settings.smtp_verify_enabled or self.smtp.port25_blocked or self.smtp.stop_reason:
            return
        targets = self.select(emails, business.decision_maker)
        for domain in {e.domain for e in targets}:
            mx = await self.dns.mx(domain)
            batch = [e for e in targets if e.domain == domain]
            outcomes = await self.smtp.verify(domain, [e.email for e in batch], mx.hosts)
            for rec in batch:
                outcome = outcomes.get(rec.email)
                if not outcome:
                    continue
                rec.status, rec.status_detail = outcome.status, outcome.detail
                if outcome.status == "valid" and "smtp_valid" not in rec.signals:
                    rec.signals.append("smtp_valid")
                business.log(f"SMTP {rec.email}: {outcome.status}")
