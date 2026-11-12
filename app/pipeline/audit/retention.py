"""07 Retention & upselling: bundles, recommendations, subscriptions, loyalty, email capture."""
from __future__ import annotations

import re

from app.models import AuditFinding
from app.pipeline.audit.base import AuditContext

CAT = "retention"
CONSUMABLE_RE = re.compile(r"supplement|vitamin|coffee|tea\b|protein|snack|pet food|dog food|cat food|skincare|serum|"
                           r"shampoo|razor|blade|diaper|formula|powder|capsule|gummies|cream|lotion|detergent|candle", re.I)


def run(ctx: AuditContext) -> list[AuditFinding]:
    out: list[AuditFinding] = []
    home = ctx.page("home")
    products = ctx.pages("product")
    hay = ctx.low_all
    prod_low = "\n".join(p.html for p in products).lower()
    cat = ctx.snap.catalog
    catalog_text = " ".join(p.title + " " + p.product_type + " " + " ".join(p.tags) for p in cat.products).lower()

    if ctx.enabled("retention.no_bundles"):
        if not ctx.any_pattern("bundles", hay + " " + catalog_text):
            out.append(ctx.finding(CAT, "no_bundles", "no product bundles / kits offered", 1, home.url if home else ""))
    if ctx.enabled("retention.no_recommendations") and products:
        if not ctx.any_pattern("recommendations", prod_low):
            out.append(ctx.finding(CAT, "no_recommendations", "product pages show no 'you may also like' / complementary products",
                                   2, products[0].url))
    if ctx.enabled("retention.no_subscriptions"):
        consumable = bool(CONSUMABLE_RE.search(catalog_text + " " + " ".join(p.title for p in ctx.snap.pages)))
        if not ctx.any_pattern("subscriptions", hay + " " + catalog_text):
            out.append(ctx.finding(CAT, "no_subscriptions",
                                   "no subscription / subscribe-and-save option" + (" although products are consumables" if consumable else ""),
                                   2 if consumable else 1, products[0].url if products else (home.url if home else "")))
    if ctx.enabled("retention.no_loyalty"):
        if not ctx.any_pattern("loyalty", hay):
            out.append(ctx.finding(CAT, "no_loyalty", "no loyalty / rewards program", 1, home.url if home else ""))
    if ctx.enabled("retention.no_email_capture"):
        if not ctx.any_pattern("email_capture", hay) and not re.search(r"<form[^>]*>(?:(?!</form>).)*type=[\"']email", hay, re.S):
            out.append(ctx.finding(CAT, "no_email_capture", "no newsletter / email capture for repeat-purchase marketing", 2,
                                   home.url if home else ""))
    return out
