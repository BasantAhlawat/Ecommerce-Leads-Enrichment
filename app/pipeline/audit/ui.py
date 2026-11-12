"""UI & experience: objective browser measurements (fonts, text size, overflow, tap targets, contrast,
broken images, button consistency) + optional vision-model rating of screenshots."""
from __future__ import annotations

import re

from app.models import AuditFinding
from app.pipeline.audit.base import AuditContext

CAT = "ui"


def run(ctx: AuditContext) -> list[AuditFinding]:
    out: list[AuditFinding] = []
    home = ctx.page("home")
    mobile = ctx.metrics("mobile")
    desktop = ctx.metrics("desktop")
    primary = mobile or desktop

    if ctx.enabled("ui.no_viewport") and home:
        if not re.search(r'<meta[^>]+name=["\']viewport["\']', home.html, re.I):
            out.append(ctx.finding(CAT, "no_viewport", "no viewport meta tag - page is not mobile-responsive", 3, home.url))

    if primary is None:
        for check in ("many_fonts", "tiny_text", "horizontal_overflow", "small_tap_targets", "low_contrast",
                      "broken_images", "inconsistent_buttons"):
            if ctx.enabled(f"ui.{check}"):
                ctx.skip(f"ui.{check}", "browser audit not available")
        return out

    if ctx.enabled("ui.many_fonts"):
        fams = (desktop or primary).font_families
        if fams and len(fams) > ctx.th("max_font_families", 3):
            out.append(ctx.finding(CAT, "many_fonts", f"{len(fams)} different font families ({', '.join(fams[:4])}...) - "
                                   f"inconsistent typography", 1, primary.url))
    if ctx.enabled("ui.tiny_text") and mobile and mobile.min_font_px is not None:
        if mobile.min_font_px < ctx.th("min_font_px", 12):
            out.append(ctx.finding(CAT, "tiny_text", f"body text as small as {mobile.min_font_px:.0f}px on mobile", 2, mobile.url))
    if ctx.enabled("ui.horizontal_overflow") and mobile and mobile.horizontal_overflow:
        out.append(ctx.finding(CAT, "horizontal_overflow", "mobile page scrolls sideways (content wider than the screen)", 3,
                               mobile.url))
    if ctx.enabled("ui.small_tap_targets") and mobile and (mobile.small_tap_targets or 0) >= 5:
        out.append(ctx.finding(CAT, "small_tap_targets", f"{mobile.small_tap_targets} tap targets smaller than "
                               f"{int(ctx.th('tap_target_min_px', 40))}px on mobile", 2, mobile.url))
    if ctx.enabled("ui.low_contrast") and primary.contrast_issues is not None and primary.contrast_issues >= 5:
        out.append(ctx.finding(CAT, "low_contrast", f"{primary.contrast_issues} elements with poor text contrast", 2, primary.url))
    if ctx.enabled("ui.broken_images"):
        broken = max((m.broken_images or 0) for m in ctx.browser if m.ok)
        if broken >= 1:
            out.append(ctx.finding(CAT, "broken_images", f"{broken} broken image(s) on the home page", 2, primary.url))
    if ctx.enabled("ui.inconsistent_buttons") and (desktop or primary).button_styles is not None:
        n = (desktop or primary).button_styles or 0
        if n > 6:
            out.append(ctx.finding(CAT, "inconsistent_buttons", f"{n} different button styles on one page - inconsistent UI", 1,
                                   primary.url))

    rating = next((m.visual_rating for m in ctx.browser if m.visual_rating), None)
    if ctx.enabled("ui.visual_rating") and rating:
        score = rating.get("score")
        if isinstance(score, (int, float)) and score <= 5:
            out.append(ctx.finding(CAT, "visual_rating", f"visual impression rated {score}/10: {rating.get('summary', '')}", 2,
                                   primary.url))
        elif isinstance(score, (int, float)):
            out.append(ctx.finding(CAT, "visual_ok", f"visual impression {score}/10", 1, "", positive=True))
    return out
