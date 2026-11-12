"""04 Product page quality: descriptions, images, FAQs, specs/comparison, size guides."""
from __future__ import annotations

import re

from app.models import AuditFinding
from app.pipeline.audit.base import AuditContext

CAT = "product_quality"
FAQ_RE = re.compile(r"faq|frequently asked|\"@type\"\s*:\s*\"faqpage\"|accordion", re.I)
SIZE_GUIDE_RE = re.compile(r"size[\s_-]*(guide|chart)|fit guide|sizing", re.I)
SPECS_RE = re.compile(r"specification|tech(nical)? (specs|details)|dimensions|materials?\b|ingredients|"
                      r"what'?s in the box|compare", re.I)
APPAREL_RE = re.compile(r"\b(size|sizes|xs|small|medium|large|xl|shirt|dress|shoe|pants|jeans|hoodie|jacket|bra|"
                        r"apparel|clothing|wear)\b", re.I)


def run(ctx: AuditContext) -> list[AuditFinding]:
    out: list[AuditFinding] = []
    cat = ctx.snap.catalog
    products = ctx.pages("product")
    sampled = cat.products
    prod_html = "\n".join(p.html for p in products)
    if not sampled and not products:
        ctx.skip("product_quality.*", "no products found")
        return out

    # ---- descriptions
    if ctx.enabled("product_quality.short_descriptions") and sampled:
        wc = [p.description_words for p in sampled if p.description_words is not None]
        if wc:
            avg = sum(wc) / len(wc)
            short = [p for p in sampled if p.description_words < ctx.th("description_min_words", 60)]
            if avg < ctx.th("description_poor_words", 25):
                out.append(ctx.finding(CAT, "short_descriptions",
                                       f"product descriptions are very thin (avg {avg:.0f} words)", 3,
                                       short[0].url if short else ""))
            elif len(short) / len(sampled) > 0.5:
                out.append(ctx.finding(CAT, "short_descriptions",
                                       f"{len(short)}/{len(sampled)} products have short descriptions (avg {avg:.0f} words)", 2,
                                       short[0].url if short else ""))

    # ---- images per product
    if ctx.enabled("product_quality.few_images") and sampled:
        counts = [p.image_count for p in sampled]
        few = [p for p in sampled if p.image_count < ctx.th("min_images_per_product", 3)]
        if counts and len(few) / len(sampled) > 0.5:
            avg = sum(counts) / len(counts)
            out.append(ctx.finding(CAT, "few_images", f"only {avg:.1f} images per product on average", 2,
                                   few[0].url if few else ""))
    if ctx.enabled("product_quality.low_res_images") and ctx.images:
        ok = [i for i in ctx.images if not i.error and i.width]
        low = [i for i in ok if max(i.width, i.height) < ctx.th("min_image_px", 800)]
        if ok and len(low) / len(ok) > 0.5:
            out.append(ctx.finding(CAT, "low_res_images",
                                   f"{len(low)}/{len(ok)} product images are below {int(ctx.th('min_image_px', 800))}px "
                                   f"(no zoom-quality imagery)", 2, low[0].url))

    # ---- FAQ / Q&A on product page
    if ctx.enabled("product_quality.no_faq"):
        on_product = bool(FAQ_RE.search(prod_html))
        site_faq = ctx.page("faq") is not None
        if not on_product and not site_faq:
            out.append(ctx.finding(CAT, "no_faq", "no FAQs on product pages or a FAQ page", 2,
                                   products[0].url if products else ""))
        elif not on_product and products:
            out.append(ctx.finding(CAT, "no_faq", "product pages have no FAQ section (buying questions unanswered)", 1,
                                   products[0].url))

    # ---- specs / comparison
    if ctx.enabled("product_quality.no_specs") and products:
        has_specs = bool(SPECS_RE.search(prod_html)) or bool(re.search(r"<table", prod_html, re.I))
        if not has_specs:
            out.append(ctx.finding(CAT, "no_specs", "no specifications / comparison details on product pages", 1,
                                   products[0].url))

    # ---- size guide for apparel
    if ctx.enabled("product_quality.no_size_guide") and products:
        apparel = bool(APPAREL_RE.search(" ".join(p.title + " " + p.product_type + " " + " ".join(p.tags)
                                                 for p in sampled)))
        if apparel and not SIZE_GUIDE_RE.search(prod_html):
            out.append(ctx.finding(CAT, "no_size_guide", "apparel products without a size guide", 2, products[0].url))

    if not [f for f in out if not f.positive] and sampled:
        avg_img = sum(p.image_count for p in sampled) / len(sampled)
        avg_w = sum(p.description_words for p in sampled) / len(sampled)
        out.append(ctx.finding(CAT, "ok", f"product pages well built ({avg_img:.0f} images, {avg_w:.0f}-word descriptions)",
                               1, "", positive=True))
    return out
