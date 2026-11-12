"""Turn published emails and known people into scored EmailRecords."""
from __future__ import annotations

from collections import Counter

from app.models import EmailHit, EmailRecord, Person
from app.pipeline.email_patterns import (
    PATTERNS, classify_local, detect_pattern, generate_candidates, infer_domain_pattern,
)
from app.pipeline.normalizer import is_freemail, registrable_domain

PUBLISHED_SIGNAL = {"website": "published_on_website", "pdf": "published_on_website",
                    "jsonld": "published_on_website", "search": "published_in_search"}


def business_email_domain(website_domain: str | None, hits: list[EmailHit]) -> str | None:
    """The domain we generate addresses on: the website's, unless the site only publishes another domain."""
    site = registrable_domain(website_domain) if website_domain else None
    domains = Counter(h.email.split("@")[1] for h in hits if not is_freemail(h.email.split("@")[1]))
    if site and (site in domains or not domains):
        return site
    if site and any(registrable_domain(d) == site for d in domains):
        return site
    if domains:
        return domains.most_common(1)[0][0]
    return site


def published_records(hits: list[EmailHit], people: list[Person], business_domain: str | None) -> list[EmailRecord]:
    records: dict[str, EmailRecord] = {}
    for hit in hits:
        local, domain = hit.email.split("@")
        rec = records.get(hit.email)
        if rec is None:
            rec = EmailRecord(email=hit.email, domain=domain, kind=classify_local(local), source=hit.source,
                              source_type=hit.source_type if hit.source_type != "jsonld" else "website")
            records[hit.email] = rec
        signal = PUBLISHED_SIGNAL.get(hit.source_type)
        if signal and signal not in rec.signals:
            rec.signals.append(signal)
        if rec.kind == "generic" and "generic_mailbox" not in rec.signals:
            rec.signals.append("generic_mailbox")
        if is_freemail(domain) and "freemail" not in rec.signals:
            rec.signals.append("freemail")
        if rec.person_name:
            continue
        for person in people:
            if not person.first_name:
                continue
            pattern = detect_pattern(local, person.first_name, person.last_name)
            if pattern:
                rec.person_name, rec.kind, rec.pattern = person.name, "personal", pattern
                if business_domain and registrable_domain(domain) == registrable_domain(business_domain):
                    rec.signals.append("person_domain_match")
                if not person.email:
                    person.email = rec.email
                break
    return list(records.values())


def generated_records(person: Person, domain: str, published: list[EmailRecord],
                      known_people: list[Person], max_candidates: int = 6) -> tuple[list[EmailRecord], str | None]:
    """Candidates for `person`. Returns (records, observed_pattern)."""
    if not (person.first_name and person.last_name and domain):
        return [], None
    on_domain = [r.email for r in published if registrable_domain(r.domain) == registrable_domain(domain)]
    pattern, support, examples = infer_domain_pattern(on_domain, [p.name for p in known_people])
    observed = pattern if support >= 1 else None
    order = [pattern] if pattern else []
    candidates = generate_candidates(person.first_name, person.last_name, domain,
                                     order + [p for p in PATTERNS if p != pattern])
    existing = {r.email for r in published}
    out: list[EmailRecord] = []
    for email, pat in candidates[:max_candidates]:
        if email in existing:
            continue
        is_observed = observed is not None and pat == observed
        signals = ["generated_base"] + (["observed_pattern"] if is_observed else [])
        out.append(EmailRecord(
            email=email, domain=domain, kind="personal", person_name=person.name,
            source="generated_from_pattern" if is_observed else "generated_guess",
            source_type="generated", pattern=pat, pattern_observed=is_observed, signals=signals,
            status_detail=(f"pattern seen in {', '.join(examples[:2])}" if is_observed else
                           ("weak pattern guess from " + ", ".join(examples[:2]) if pattern == pat and examples else None)),
        ))
    return out, observed


def choose_best(records: list[EmailRecord], decision_maker: Person | None) -> EmailRecord | None:
    """Prefer the decision-maker's own address, then a business mailbox, then anything else by confidence."""
    usable = [r for r in records if r.status not in ("invalid", "invalid_domain")]
    if not usable:
        return None
    dm_name = decision_maker.name if decision_maker else None

    def tier(r: EmailRecord) -> int:
        is_dm = dm_name is not None and r.person_name == dm_name
        published = r.source_type != "generated"
        if is_dm and (published or r.status == "valid"):
            return 3
        if published and r.person_name is None:
            return 2
        if published or (is_dm and r.pattern_observed):
            return 1
        return 0

    return max(usable, key=lambda r: (tier(r), r.confidence))
