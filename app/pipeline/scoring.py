"""Confidence scores (person, email) and lead/website quality scores.

All scores are internal ranking signals built from configurable weights (config/scoring.yaml).
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

from app.models import Business, EmailRecord, HomepageSignals, Person


def _clamp01(total: float) -> float:
    return round(max(0.0, min(total, 100.0)) / 100.0, 2)


def person_confidence(person: Person, cfg: dict[str, Any]) -> float:
    weights = cfg.get("person_confidence", {})
    return _clamp01(sum(weights.get(sig, 0) for sig in set(person.signals)))


def email_confidence(record: EmailRecord, cfg: dict[str, Any]) -> float:
    if record.status in ("invalid", "invalid_domain"):
        return 0.0
    weights = cfg.get("email_confidence", {})
    return _clamp01(sum(weights.get(sig, 0) for sig in set(record.signals)))


def website_quality_score(signals: HomepageSignals | None, cfg: dict[str, Any],
                          year: int | None = None) -> tuple[int | None, list[str]]:
    """0..100, higher = better website. None when there is no reachable website."""
    if signals is None:
        return None, []
    w = cfg.get("website_quality", {})
    year = year or dt.date.today().year
    score = 100
    issues: list[str] = []

    def penalize(key: str, label: str) -> None:
        nonlocal score
        score -= w.get(key, 0)
        issues.append(label)

    if not signals.https:
        penalize("no_https", "no HTTPS")
    if not signals.has_viewport:
        penalize("no_viewport", "not mobile-friendly (no viewport)")
    if signals.elapsed_ms > 6000:
        penalize("slow_over_6s", f"slow ({signals.elapsed_ms / 1000:.1f}s)")
    elif signals.elapsed_ms > 3000:
        penalize("slow_over_3s", f"slow ({signals.elapsed_ms / 1000:.1f}s)")
    if signals.html_bytes > 3_000_000:
        penalize("heavy_page_over_3mb", "heavy page")
    if signals.copyright_year:
        age = year - signals.copyright_year
        if age >= 4:
            penalize("copyright_4_plus_years_old", f"outdated (© {signals.copyright_year})")
        elif age >= 2:
            penalize("copyright_2_plus_years_old", f"possibly outdated (© {signals.copyright_year})")
    if not (signals.has_tel_link or signals.has_form or signals.has_cta_text):
        penalize("no_cta", "no clear call to action")
    if not signals.title:
        penalize("no_title", "missing title")
    if not signals.meta_description:
        penalize("no_meta_description", "missing meta description")
    if signals.has_flash:
        penalize("flash", "uses Flash")
    if signals.table_layout:
        penalize("table_layout", "table-based layout")
    if signals.jquery_version and re.match(r"^1\.", signals.jquery_version):
        penalize("old_jquery", f"old jQuery {signals.jquery_version}")
    if not signals.has_favicon:
        penalize("no_favicon", "no favicon")
    return max(0, min(100, score)), issues


def lead_quality_score(
    business: Business,
    *,
    website_missing: bool,
    website_score: int | None,
    category_key: str | None,
    decision_maker: Person | None,
    email: EmailRecord | None,
    cfg: dict[str, Any],
) -> tuple[int, list[str]]:
    """0..100, higher = better prospect for website outreach. Independent of email/person confidence."""
    w = cfg.get("lead_quality", {})
    total = 0.0
    reasons: list[str] = []

    opp = w.get("website_opportunity", 40)
    if website_missing:
        total += opp
        reasons.append("no website")
    elif website_score is not None:
        part = opp * (100 - website_score) / 100
        total += part
        if website_score < 60:
            reasons.append(f"weak website ({website_score})")

    if business.review_count:
        frac = min(business.review_count / max(w.get("reviews_full_at", 200), 1), 1.0)
        total += w.get("reviews", 15) * frac
        if frac >= 0.5:
            reasons.append(f"{business.review_count} reviews")

    if business.rating is not None:
        if business.rating >= w.get("rating_high", 4.5):
            total += w.get("rating", 8)
            reasons.append(f"rating {business.rating}")
        elif business.rating >= w.get("rating_mid", 4.0):
            total += w.get("rating", 8) / 2

    weights = w.get("category_weights", {})
    total += w.get("category", 7) * weights.get(category_key or "", w.get("default_category_weight", 0.5))

    if decision_maker is not None:
        total += w.get("decision_maker", 15) * max(decision_maker.confidence, 0.3)
        reasons.append("decision-maker identified")

    if email is not None and email.status not in ("invalid", "invalid_domain"):
        email_points = w.get("email", 15)
        if email.source_type != "generated" or email.status == "valid":
            total += email_points
            reasons.append("public or verified email")
        elif email.pattern_observed:
            total += email_points * 0.5
        else:
            total += email_points * 0.2
    return int(round(max(0.0, min(total, 100.0)))), reasons
