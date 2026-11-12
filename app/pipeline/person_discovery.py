"""Merge person observations into people, then rank decision-makers per category."""
from __future__ import annotations

import re
from typing import Any

from app.models import Evidence, Person, PersonHit
from app.pipeline.email_patterns import split_name
from app.pipeline.extractors import clean_person_name
from app.pipeline.normalizer import ascii_fold, name_tokens
from app.pipeline.roles import RoleConfig
from app.pipeline.scoring import person_confidence

WEBSITE_SOURCES = {"website", "pdf", "jsonld"}


def person_key(name: str) -> str:
    first, last = split_name(name)
    if first and last:
        return f"{first} {last}"
    return re.sub(r"[^a-z ]", "", ascii_fold(name).lower()).strip()


def merge_hits(hits: list[PersonHit], roles: RoleConfig, category_key: str | None,
               business_name: str = "") -> list[Person]:
    btokens = set(name_tokens(business_name))
    groups: dict[str, list[PersonHit]] = {}
    for hit in hits:
        cleaned = clean_person_name(hit.name, btokens)
        if not cleaned:
            continue
        hit = hit.model_copy(update={"name": cleaned[0]})
        key = person_key(hit.name)
        if key:
            groups.setdefault(key, []).append(hit)

    people: list[Person] = []
    for key, group in groups.items():
        # Pick the most senior role observed for this person.
        def role_of(h: PersonHit) -> str | None:
            role = h.role or (roles.canonical_title(h.title) if h.title else None)
            if role == "Doctor" and category_key == "dental":
                role = "Dentist"
            return role

        best = max(group, key=lambda h: (roles.role_rank(role_of(h), category_key), len(h.name)))
        role = role_of(best)
        name = max((h.name for h in group), key=len)
        first, last = split_name(name)
        signals: set[str] = set()
        evidence: list[Evidence] = []
        seen_sources: set[tuple[str, str]] = set()
        for h in group:
            signals.update(s for s in h.signals if not s.startswith("method:"))
            if h.source_type in WEBSITE_SOURCES:
                signals.add("website_mention")
            if (h.source, h.title or "") in seen_sources:
                continue
            seen_sources.add((h.source, h.title or ""))
            evidence.append(Evidence(value=h.name if not h.title else f"{h.name} — {h.title}",
                                     source=h.source, source_type=h.source_type, snippet=h.snippet))
        people.append(Person(
            name=name,
            first_name=first,
            last_name=last,
            title=best.title,
            role=role,
            email=next((h.email for h in group if h.email), None),
            linkedin_url=next((h.linkedin_url for h in group if h.linkedin_url), None),
            signals=sorted(signals),
            evidence=evidence[:10],
        ))
    return people


def rank_people(people: list[Person], roles: RoleConfig, category_key: str | None,
                scoring_cfg: dict[str, Any]) -> list[Person]:
    for p in people:
        p.confidence = person_confidence(p, scoring_cfg)
        p.role_rank = roles.role_rank(p.role, category_key)
        p.rank_score = round(0.6 * p.role_rank + 0.4 * p.confidence, 4)
    return sorted(people, key=lambda p: p.rank_score, reverse=True)


def people_to_hits(people: list[Person]) -> list[PersonHit]:
    """Expand saved people back into per-source observations so they can be re-cleaned and re-merged."""
    hits: list[PersonHit] = []
    for p in people:
        for ev in p.evidence or [Evidence(value=p.name, source="", source_type="unknown")]:
            hits.append(PersonHit(name=p.name, title=p.title, role=p.role, source=ev.source,
                                  source_type=ev.source_type, snippet=ev.snippet, email=p.email,
                                  linkedin_url=p.linkedin_url, signals=list(p.signals)))
    return hits


def pick_decision_maker(people: list[Person], min_role_rank: float = 0.1) -> Person | None:
    for p in people:
        if p.role_rank >= min_role_rank and p.first_name and p.last_name:
            return p
    return None


def has_strong_decision_maker(people: list[Person], threshold: float = 0.5) -> bool:
    return any(p.role_rank >= threshold and "website_role" in p.signals for p in people)
