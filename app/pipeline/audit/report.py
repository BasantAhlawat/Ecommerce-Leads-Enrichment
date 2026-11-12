"""Run every audit category and compose the "Reasons of Outreach" text."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.models import AuditCategoryResult, AuditReport, BrowserMetrics, ImageAnalysis, SiteSnapshot
from app.pipeline.audit import (
    business, conversion, engagement, performance, product_quality, retention, seo, transparency, trust, ui,
)
from app.pipeline.audit.base import AuditContext, score_from_findings

if TYPE_CHECKING:
    from app.pipeline.business_profiles import BusinessProfile

MODULES = {
    "conversion": conversion, "trust": trust, "performance": performance, "transparency": transparency,
    "product_quality": product_quality, "engagement": engagement, "ui": ui, "seo": seo, "retention": retention,
    "business": business,
}


def build_report(snap: SiteSnapshot, cfg: dict[str, Any], *, browser: list[BrowserMetrics] | None = None,
                 images: list[ImageAnalysis] | None = None, broken_links: tuple[int, int] = (0, 0),
                 profile: "BusinessProfile | None" = None) -> AuditReport:
    """With `profile`, Reasons of Outreach lists only the Business Type's missing important points;
    without it, the legacy category-ordered composition is used."""
    report = AuditReport(domain=snap.domain, platform=snap.platform.name, browser=browser or [], images=images or [])
    if profile is not None:
        report.business_domain, report.business_type = profile.domain, ", ".join(profile.business_types)
    if snap.access_blocked or not snap.page("home"):
        why = "site blocks automated access" if snap.access_blocked else (snap.errors[0] if snap.errors else "homepage unreachable")
        report.reasons_text = f"Not assessed: {why}"
        report.skipped.append(why)
        return report
    ctx = AuditContext(snap, cfg, browser=browser, images=images, broken_links=broken_links)
    categories_cfg: dict[str, dict] = cfg.get("categories", {})
    for key, meta in categories_cfg.items():
        module = MODULES.get(key)
        if module is None:
            continue
        try:
            findings = module.run(ctx)
        except Exception as exc:  # noqa: BLE001 - one broken check must not kill the audit
            ctx.skip(f"{key}.*", f"{type(exc).__name__}: {exc}")
            findings = []
        report.categories.append(AuditCategoryResult(
            key=key, label=meta.get("label", key), priority=meta.get("priority", "Medium"),
            score=score_from_findings(findings), findings=findings,
        ))
    report.skipped = ctx.skipped
    weights = {k: float(v.get("weight", 1.0)) for k, v in categories_cfg.items()}
    scored = [(c.score, weights.get(c.key, 1.0)) for c in report.categories if c.score is not None]
    if scored and sum(w for _, w in scored) > 0:
        report.overall_score = int(round(sum(s * w for s, w in scored) / sum(w for _, w in scored)))
    if profile is not None:
        from app.pipeline.business_profiles import compose_point_reasons, evaluate_points, overall_from_points

        report.points = evaluate_points(profile, report, cfg)
        report.reasons_text = compose_point_reasons(report.points, cfg)
        score = overall_from_points(report.points)
        if score is not None:
            report.overall_score = score
    else:
        report.reasons_text = compose_reasons(report, cfg)
    return report


def compose_reasons(report: AuditReport, cfg: dict[str, Any]) -> str:
    out_cfg = cfg.get("output", {})
    rank = cfg.get("priority_rank", {})
    max_total = int(out_cfg.get("max_findings", 14))
    max_cat = int(out_cfg.get("max_per_category", 4))
    sep = out_cfg.get("separator", " | ")
    ordered = sorted((c for c in report.categories if c.key != "business"),
                     key=lambda c: (rank.get(c.priority, 9), list(cfg.get("categories", {})).index(c.key)
                                    if c.key in cfg.get("categories", {}) else 99))
    parts: list[str] = []
    budget = max_total
    for cat in ordered:
        negatives = sorted((f for f in cat.findings if not f.positive), key=lambda f: -f.severity)[:max_cat]
        if not negatives or budget <= 0:
            continue
        take = negatives[:budget]
        budget -= len(take)
        text = "; ".join(f.message for f in take)
        if out_cfg.get("include_scores") and cat.score is not None:
            text += f" ({cat.score}/100)"
        parts.append(f"[{cat.priority}] {cat.label}: {text}")
    if not parts:
        positives = [f.message for c in report.categories for f in c.findings if f.positive][:4]
        return "No significant issues found" + (f" ({'; '.join(positives)})" if positives else "")
    return sep.join(parts)
