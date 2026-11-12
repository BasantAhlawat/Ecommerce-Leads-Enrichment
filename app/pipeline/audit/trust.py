"""02 Trust & credibility: reviews, review trustworthiness, contact info, imagery, video."""
from __future__ import annotations

import re

from app.models import AuditFinding
from app.pipeline.audit.base import AuditContext
from app.pipeline.extractors import _as_list, _types, parse_jsonld

CAT = "trust"
REVIEW_COUNT_RE = re.compile(r"(\d[\d,]*)\s*(?:reviews|ratings|verified reviews)", re.I)
RATING_RE = re.compile(r"(\d(?:\.\d)?)\s*(?:/|out of)\s*5", re.I)
STARS_RE = re.compile(r"★|star[\s_-]*rating|rating[\s_-]*star|\bstars?\b", re.I)
TESTIMONIAL_RE = re.compile(r"testimonial", re.I)
VERIFIED_RE = re.compile(r"verified (?:buyer|purchase|customer|review)", re.I)
NEGATIVE_RE = re.compile(r"\b[1-3]\s*(?:/|out of)\s*5\b|\b1[\s-]*star|\b2[\s-]*star|\b3[\s-]*star", re.I)
VIDEO_RE = re.compile(r"<video\b|youtube\.com/embed|youtu\.be/|player\.vimeo\.com|wistia\.com|\.mp4\b", re.I)


def _aggregate_rating(ctx: AuditContext) -> tuple[float | None, int | None]:
    for key in ("product", "home"):
        for page in ctx.pages(key):
            for obj in parse_jsonld(ctx.soup(page)):
                agg = obj.get("aggregateRating") if "product" in _types(obj) or "organization" in _types(obj) else None
                if agg is None and "aggregaterating" in _types(obj):
                    agg = obj
                if isinstance(agg, dict):
                    try:
                        rating = float(agg.get("ratingValue")) if agg.get("ratingValue") is not None else None
                    except (TypeError, ValueError):
                        rating = None
                    count = agg.get("reviewCount") or agg.get("ratingCount")
                    try:
                        count = int(str(count).replace(",", "")) if count is not None else None
                    except ValueError:
                        count = None
                    return rating, count
    return None, None


def run(ctx: AuditContext) -> list[AuditFinding]:
    out: list[AuditFinding] = []
    home = ctx.page("home")
    products = ctx.pages("product")
    prod_html = "\n".join(p.html for p in products)
    low_prod = prod_html.lower()
    hay = ctx.low_all

    # ---- reviews
    vendors = ctx.vendors("reviews")
    rating, count = _aggregate_rating(ctx)
    text_products = " ".join(ctx.text(p) for p in products)
    if count is None:
        m = REVIEW_COUNT_RE.search(text_products) or REVIEW_COUNT_RE.search(ctx.text(home))
        if m:
            try:
                count = int(m.group(1).replace(",", ""))
            except ValueError:
                count = None
    has_reviews = bool(vendors) or (count or 0) > 0 or bool(STARS_RE.search(low_prod) and RATING_RE.search(text_products))
    if ctx.enabled("trust.no_reviews"):
        if not has_reviews and (products or home):
            testimonials_only = bool(TESTIMONIAL_RE.search(hay))
            msg = "only hand-picked testimonials, no customer review system" if testimonials_only \
                else "no customer reviews or ratings on product pages"
            out.append(ctx.finding(CAT, "no_reviews", msg, 3, products[0].url if products else (home.url if home else "")))
        elif count is not None and count < ctx.th("review_count_low", 10):
            out.append(ctx.finding(CAT, "no_reviews", f"very few reviews ({count})", 2,
                                   products[0].url if products else ""))
    if ctx.enabled("trust.review_trust_signals") and has_reviews:
        signals: list[str] = []
        if not vendors:
            signals.append("reviews are hard-coded in the page (no third-party review platform)")
            if not VERIFIED_RE.search(prod_html):
                signals.append("no 'verified buyer' marking")
        if rating is not None and rating >= 4.95 and (count or 0) >= 20:
            signals.append(f"suspiciously perfect rating ({rating}/5 over {count} reviews)")
        if not NEGATIVE_RE.search(text_products) and (count or 0) >= 50 and not vendors:
            signals.append("no critical reviews visible")
        if signals:
            out.append(ctx.finding(CAT, "review_trust_signals", "reviews may look untrustworthy: " + "; ".join(signals),
                                   2, products[0].url if products else ""))
    if vendors and not any(f.check == "no_reviews" for f in out):
        label = ", ".join(v.replace("_", ".") for v in vendors[:3])
        detail = f"{rating}/5 from {count} reviews" if rating and count else ""
        out.append(ctx.finding(CAT, "reviews_ok", f"reviews via {label} {detail}".strip(), 1, "", positive=True))

    # ---- contact / about
    if ctx.enabled("trust.no_contact_info"):
        contact = ctx.page("contact")
        has_email = bool(ctx.snap.emails)
        has_phone = bool(ctx.snap.phones) or bool(re.search(r"href=[\"']tel:", hay))
        has_address = bool(ctx.snap.addresses)
        if contact is None and not (has_email or has_phone):
            out.append(ctx.finding(CAT, "no_contact_info", "no contact page, email or phone number found", 3,
                                   home.url if home else ""))
        elif not has_email and not has_phone:
            out.append(ctx.finding(CAT, "no_contact_info", "contact page exists but no email or phone is published", 2,
                                   contact.url if contact else ""))
        elif not has_address and not has_phone:
            out.append(ctx.finding(CAT, "no_contact_info", "no physical address or phone number (email only)", 1,
                                   contact.url if contact else ""))
    if ctx.enabled("trust.no_about_page") and home and ctx.page("about") is None:
        if not re.search(r"about|our story|who we are", home.html, re.I):
            out.append(ctx.finding(CAT, "no_about_page", "no About / Our Story page", 1, home.url))
    if ctx.enabled("trust.no_https") and ctx.snap.final_url and not ctx.snap.final_url.lower().startswith("https://"):
        out.append(ctx.finding(CAT, "no_https", "site is served over plain HTTP", 3, ctx.snap.final_url))

    # ---- imagery
    imgs = ctx.images
    if imgs:
        ok_imgs = [i for i in imgs if not i.error]
        stock = [i for i in ok_imgs if i.stock_hint]
        if ctx.enabled("trust.stock_images") and ok_imgs and len(stock) / len(ok_imgs) >= ctx.th("stock_image_ratio_poor", 0.3):
            out.append(ctx.finding(CAT, "stock_images",
                                   f"{len(stock)}/{len(ok_imgs)} sampled images look like stock photos", 2, stock[0].url))
        ai = [i for i in ok_imgs if i.ai_hint]
        if ctx.enabled("trust.ai_image_metadata") and ai:
            out.append(ctx.finding(CAT, "ai_image_metadata",
                                   f"{len(ai)} product image(s) carry AI-generation metadata", 2, ai[0].url))
        if ctx.enabled("trust.low_image_quality") and ok_imgs:
            min_px = ctx.th("min_image_px", 800)
            blur = ctx.th("blur_variance_min", 60)
            poor = [i for i in ok_imgs if (i.width and max(i.width, i.height) < min_px)
                    or (i.sharpness is not None and i.sharpness < blur)]
            if len(poor) / len(ok_imgs) > 1 - ctx.th("image_ok_ratio", 0.7):
                why = []
                if any(i.width and max(i.width, i.height) < min_px for i in poor):
                    why.append(f"below {int(min_px)}px")
                if any(i.sharpness is not None and i.sharpness < blur for i in poor):
                    why.append("soft/blurry")
                out.append(ctx.finding(CAT, "low_image_quality",
                                       f"{len(poor)}/{len(ok_imgs)} product images are low quality ({', '.join(why)})",
                                       2, poor[0].url))
    elif ctx.enabled("trust.low_image_quality"):
        ctx.skip("trust.low_image_quality", "no product images sampled")

    # ---- video
    if ctx.enabled("trust.no_product_video") and (products or ctx.snap.catalog.products):
        has_video = bool(VIDEO_RE.search(prod_html)) or any(p.has_video for p in ctx.snap.catalog.products) \
            or bool(ctx.vendors("video_reviews"))
        if not has_video:
            out.append(ctx.finding(CAT, "no_product_video", "no product videos or video reviews", 1,
                                   products[0].url if products else ""))
        elif ctx.vendors("video_reviews"):
            out.append(ctx.finding(CAT, "video_reviews", "video reviews present", 1, "", positive=True))
    return out
