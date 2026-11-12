"""01 Conversion & purchasing friction."""
from __future__ import annotations

import re

from app.models import AuditFinding
from app.pipeline.audit.base import AuditContext

CAT = "conversion"
ADD_TO_CART_RE = re.compile(
    r"add[\s_-]*to[\s_-]*(cart|bag|basket)|buy[\s_-]*now|add[\s_-]*to[\s_-]*order|/cart/add|wc-add-to-cart|"
    r"single_add_to_cart_button|product-form__submit|name=\"add\"|data-add-to-cart|AddToCart", re.I)
PRICE_RE = re.compile(r"(?:[$€£₹¥]|usd|eur|gbp|cad|aud|inr)\s?\d[\d,.]*|\d[\d,.]*\s?(?:[$€£₹¥]|usd|eur|gbp|cad|aud|inr)\b", re.I)
QUOTE_RE = re.compile(r"request (?:a )?quote|get (?:a )?quote|contact (?:us )?for (?:price|pricing)|call for price|"
                      r"price on request|enquire now|inquire now", re.I)
FILTER_RE = re.compile(r"filter|facet|sort[\s_-]*by|refine|price[\s_-]*range", re.I)
VARIANT_RE = re.compile(r"<select[^>]*(variant|option|size|color|colour)|data-variant|product-form__input|swatch", re.I)


def run(ctx: AuditContext) -> list[AuditFinding]:
    out: list[AuditFinding] = []
    products = ctx.pages("product")
    home = ctx.page("home")
    collection = ctx.page("collection")
    cat = ctx.snap.catalog

    if products:
        no_button = [p for p in products if not ADD_TO_CART_RE.search(p.html)]
        if ctx.enabled("conversion.no_add_to_cart") and len(no_button) == len(products):
            out.append(ctx.finding(CAT, "no_add_to_cart", "no visible Add-to-cart / Buy button on product pages", 3,
                                   no_button[0].url))
        quote_only = [p for p in products if QUOTE_RE.search(ctx.text(p))]
        if ctx.enabled("conversion.quote_only") and quote_only and len(quote_only) >= max(1, len(products) // 2):
            out.append(ctx.finding(CAT, "quote_only", "pricing hidden behind 'request a quote' / contact us", 3,
                                   quote_only[0].url))
        elif ctx.enabled("conversion.price_hidden"):
            hidden = [p for p in products if not PRICE_RE.search(ctx.text(p))]
            structured_prices = bool(cat.prices)
            if hidden and len(hidden) == len(products) and not structured_prices:
                out.append(ctx.finding(CAT, "price_hidden", "no clear price shown on product pages", 3, hidden[0].url))
    elif ctx.enabled("conversion.no_add_to_cart") and cat.source == "none":
        ctx.skip("conversion.no_add_to_cart", "no product page found")

    if ctx.enabled("conversion.cart_unreachable"):
        cart = ctx.page("cart")
        cart_link = any(re.search(r"/(cart|basket|bag)(/|$|\?)", u) for u in ctx.snap.internal_links)
        if home and not cart and not cart_link and not re.search(r"cart|basket|bag", home.html, re.I):
            out.append(ctx.finding(CAT, "cart_unreachable", "no cart link/page reachable from the home page", 2,
                                   home.url))

    if ctx.enabled("conversion.no_express_pay"):
        hay = "\n".join(p.html for p in products).lower() + (ctx.low(ctx.page("cart")))
        if (products or ctx.page("cart")) and not ctx.any_pattern("express_pay", hay):
            out.append(ctx.finding(CAT, "no_express_pay",
                                   "no express checkout (Shop Pay / PayPal / Apple Pay / Google Pay) on product or cart",
                                   1, products[0].url if products else ""))

    if ctx.enabled("conversion.no_collection_filters") and collection:
        if not FILTER_RE.search(collection.html) and cat.product_count > 24:
            out.append(ctx.finding(CAT, "no_collection_filters",
                                   f"collection pages have no filters/sorting ({cat.product_count} products)", 2,
                                   collection.url))

    if ctx.enabled("conversion.no_search") and home:
        if not ctx.any_pattern("search", home.html.lower()):
            out.append(ctx.finding(CAT, "no_search", "no site search on the home page", 1, home.url))

    if ctx.enabled("conversion.add_to_cart_failed"):
        m = ctx.metrics("desktop") or ctx.metrics("mobile")
        atc = next((c for c in (m.clicks if m else []) if c.label == "add to cart"), None)
        if m and m.add_to_cart_ok is False and atc is not None and atc.error == "button not found":
            out.append(ctx.finding(CAT, "add_to_cart_failed",
                                   "no standard Add-to-cart button found on the product page (custom widget or variant "
                                   "selection required before buying)", 2, atc.from_url or m.url))
        elif m and m.add_to_cart_ok is False:
            out.append(ctx.finding(CAT, "add_to_cart_failed",
                                   "Add-to-cart click did nothing (no cart update, drawer or confirmation)", 3,
                                   atc.from_url if atc else m.url))
        elif m and m.add_to_cart_ok and m.cart_has_item is False:
            out.append(ctx.finding(CAT, "add_to_cart_failed", "item added but the cart page showed it empty", 3, m.url))

    if not out and products:
        out.append(ctx.finding(CAT, "ok", "clear prices and buy buttons on product pages", 1, "", positive=True))
    return out
