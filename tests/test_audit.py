"""Audit checks, catalog parsing, platform detection and the reasons composer (offline fixtures)."""
from __future__ import annotations

import json

from app.config import load_audit
from app.models import BrowserMetrics, ClickTiming, ImageAnalysis, PageSnapshot, SiteSnapshot
from app.pipeline.audit.report import build_report, compose_reasons
from app.pipeline.catalog import parse_shopify_products, parse_woo_products, product_from_html
from app.pipeline.platform_detect import detect_platform, parse_shopify_meta

CFG = load_audit()

GOOD_HOME = """<html><head><title>Good Store</title><meta name="description" content="x"><meta name="viewport" content="width=device-width">
<link rel="canonical" href="https://good.com/"><meta property="og:title" content="Good Store">
<script type="application/ld+json">{"@type":"Organization","name":"Good"}</script>
<script src="https://cdn.shopify.com/s/files/x.js"></script><script src="https://cdn.judge.me/w.js"></script>
<script src="https://static.klaviyo.com/onsite/js/klaviyo.js"></script><script src="https://cdn.gorgias.chat/x.js"></script>
<script src="https://static.rechargecdn.com/x.js"></script><script src="https://cdn.smile.io/x.js"></script></head>
<body><h1>Good Store</h1><form role="search"><input type="search" name="q"></form>
<nav><a href="/collections/all">Shop</a><a href="/cart">Cart</a><a href="/pages/faq">FAQ</a><a href="/pages/contact">Contact</a>
<a href="/pages/about">About</a><a href="/policies/refund-policy">Returns</a><a href="/policies/shipping-policy">Shipping</a></nav>
<footer>Visa Mastercard PayPal Shop Pay Klarna <a href="mailto:support@good.com">support@good.com</a> <a href="tel:+14165551234">call</a>
Smile.io rewards program. Bundle and save. <a href="https://instagram.com/good">ig</a></footer></body></html>"""

GOOD_PRODUCT = """<html><head><title>Widget - Good Store</title><meta name="description" content="y"><link rel="canonical" href="https://good.com/products/widget">
<meta property="og:title" content="Widget"><script type="application/ld+json">{"@type":"Product","name":"Widget","description":"%s",
"image":["https://cdn/img1.jpg","https://cdn/img2.jpg","https://cdn/img3.jpg","https://cdn/img4.jpg"],
"offers":{"@type":"Offer","price":"49.00","priceCurrency":"USD","availability":"https://schema.org/InStock"},
"aggregateRating":{"@type":"AggregateRating","ratingValue":"4.6","reviewCount":"231"}}</script>
<script type="application/ld+json">{"@type":"BreadcrumbList"}</script></head>
<body><h1>Widget</h1><span class="price">$49.00</span><form action="/cart/add"><button type="submit" name="add">Add to cart</button></form>
<div class="shopify-payment-button">Buy with Shop Pay</div><p>Free shipping, 3-5 business days. Verified buyer reviews.</p>
<video src="demo.mp4"></video><h2>FAQ</h2><table><tr><td>Specifications</td></tr></table>
<section>You may also like</section><div>Subscribe &amp; save 10%%</div><img alt="a" src="a.jpg"></body></html>""" % ("great product " * 40)

GOOD_RETURNS = """<html><head><title>Refund policy</title></head><body><h1>Returns</h1><p>%s</p></body></html>""" % (
    "You may return items within 30 days for a full refund. We provide a prepaid return label, return shipping is free. "
    "Money back guarantee. " * 6)
GOOD_SHIPPING = "<html><head><title>Shipping</title></head><body><p>Orders ship within 1-2 business days via UPS and FedEx. Tracking by AfterShip.</p></body></html>"
GOOD_CONTACT = "<html><head><title>Contact</title></head><body><form><input></form><p>Mon-Fri 9am-5pm. support@good.com +1 416 555 1234</p></body></html>"
GOOD_FAQ = "<html><head><title>FAQ</title></head><body><h1>FAQ</h1><p>Frequently asked questions</p></body></html>"

BAD_HOME = """<html><head><title>Shop</title></head><body><div>Welcome to our shop</div>
<a href="/items/thing">Thing</a><img src="a.jpg"><img src="b.jpg"><img src="c.jpg"><img src="d.jpg"><img src="e.jpg"><img src="f.jpg">
<p>Testimonials: "Great!" - A customer</p></body></html>"""
BAD_PRODUCT = """<html><head><title>Shop</title></head><body><h2>Thing</h2><p>Nice thing.</p><img src="t.jpg">
<a href="/contact">Request a quote</a></body></html>"""


def _snap(pages: dict[str, str], **kw) -> SiteSnapshot:
    snap = SiteSnapshot(start_url="https://good.com", final_url="https://good.com/", domain="good.com", **kw)
    for key, html in pages.items():
        snap.pages.append(PageSnapshot(key=key, url=f"https://good.com/{key}", status=200, elapsed_ms=300, html=html,
                                       title=key, text_chars=len(html)))
    return snap


def test_platform_detection_and_meta():
    info = detect_platform(GOOD_HOME, {"x-shopify-stage": "production"}, CFG["signatures"]["platforms"])
    assert info.name == "shopify"
    parse_shopify_meta(json.dumps({"country": "US", "province": "California", "currency": "USD", "name": "Good",
                                   "myshopify_domain": "good.myshopify.com"}), info)
    assert info.country == "US" and info.province == "California" and info.currency == "USD"
    assert detect_platform("<html><body>plain</body></html>", {}, CFG["signatures"]["platforms"]).name == "custom"


def test_shopify_catalog_parsing():
    raw = json.dumps({"products": [
        {"handle": "a", "title": "A", "body_html": "<p>" + "word " * 80 + "</p>", "product_type": "Supplements",
         "tags": "vegan, protein", "variants": [{"price": "29.99", "available": True}, {"price": "49.99", "available": True}],
         "images": [{"src": "https://cdn/a1.jpg"}, {"src": "https://cdn/a2.jpg"}, {"src": "https://cdn/a3.jpg"}]},
        {"handle": "b", "title": "B", "body_html": "short", "product_type": "Supplements", "tags": [],
         "variants": [{"price": "10.00", "available": False}], "images": []},
    ]})
    cat = parse_shopify_products(raw, "https://good.com")
    assert cat.source == "shopify_json" and cat.product_count == 2
    assert cat.prices == [29.99, 10.0] and cat.median_price == 19.99
    assert cat.products[0].image_count == 3 and cat.products[0].description_words == 80
    assert cat.products[0].tags == ["vegan", "protein"] and cat.product_types == ["Supplements"]


def test_woo_catalog_parsing():
    raw = json.dumps([{"name": "Mug", "permalink": "https://x.com/product/mug", "description": "<p>A fine mug</p>",
                       "short_description": "", "prices": {"price": "1299", "currency_code": "GBP", "currency_minor_unit": 2},
                       "images": [{"src": "https://x.com/m.jpg"}], "categories": [{"name": "Kitchen"}], "tags": [],
                       "is_in_stock": True}])
    cat = parse_woo_products(raw)
    assert cat.source == "woo_api" and cat.prices == [12.99] and cat.currency == "GBP"
    assert cat.products[0].product_type == "Kitchen"


def test_product_from_html_jsonld():
    prod = product_from_html(GOOD_PRODUCT, "https://good.com/products/widget")
    assert prod.price == 49.0 and prod.currency == "USD" and prod.image_count == 4
    assert prod.description_words >= 60 and prod.has_video and prod.available is True


def test_good_store_has_few_findings():
    snap = _snap({"home": GOOD_HOME, "product": GOOD_PRODUCT, "returns": GOOD_RETURNS, "shipping": GOOD_SHIPPING,
                  "contact": GOOD_CONTACT, "faq": GOOD_FAQ, "cart": "<html><title>Cart</title><body>cart</body></html>"},
                 emails=["support@good.com"], phones=["+14165551234"], has_robots=True, has_sitemap=True,
                 internal_links=["https://good.com/collections/all", "https://good.com/cart"])
    snap.platform.name = "shopify"
    snap.catalog = parse_shopify_products(json.dumps({"products": [
        {"handle": "widget", "title": "Widget", "body_html": "word " * 100, "product_type": "Gadgets", "tags": "",
         "variants": [{"price": "49.00", "available": True}],
         "images": [{"src": "https://cdn/1.jpg"}, {"src": "https://cdn/2.jpg"}, {"src": "https://cdn/3.jpg"}]}] * 30}),
        "https://good.com")
    report = build_report(snap, CFG)
    negatives = {f.check for f in report.findings() if not f.positive}
    assert "no_reviews" not in negatives and "no_return_policy" not in negatives and "no_chat" not in negatives
    assert "no_add_to_cart" not in negatives and "price_hidden" not in negatives and "no_payment_methods" not in negatives
    assert "no_subscriptions" not in negatives and "no_loyalty" not in negatives and "no_email_capture" not in negatives
    assert report.overall_score is not None and report.overall_score >= 75
    positives = {f.check for f in report.findings() if f.positive}
    assert "reviews_ok" in positives and "payments_ok" in positives and "chat_vendor" in positives


def test_bad_store_reports_priority_ordered_reasons():
    snap = _snap({"home": BAD_HOME, "product": BAD_PRODUCT}, has_robots=False, has_sitemap=False)
    snap.platform.name = "custom"
    report = build_report(snap, CFG)
    negatives = {f.check for f in report.findings() if not f.positive}
    assert {"quote_only", "no_add_to_cart", "no_reviews", "no_contact_info", "no_return_policy", "no_shipping_info",
            "no_chat", "no_structured_data", "missing_meta", "no_viewport", "no_email_capture"} <= negatives
    text = report.reasons_text
    assert text.startswith("[Very high]")
    # Very high categories come before High/Medium ones (use a large budget so every category is present)
    full = compose_reasons(report, {**CFG, "output": {"max_findings": 100, "max_per_category": 10}})
    assert full.index("Conversion") < full.index("Retention") and full.index("Trust") < full.index("SEO")
    assert "request a quote" in text and "no return / refund policy" in text
    assert report.overall_score is not None and report.overall_score < 65


def test_browser_metrics_drive_performance_and_ui_findings():
    snap = _snap({"home": GOOD_HOME, "product": GOOD_PRODUCT})
    mobile = BrowserMetrics(profile="mobile", url="https://good.com/", ok=True, ttfb_ms=2900, lcp_ms=5200, cls=0.31,
                            tbt_ms=900, image_bytes=4_000_000, min_font_px=10, small_tap_targets=12,
                            horizontal_overflow=True, console_errors=7, failed_requests=0,
                            clicks=[ClickTiming(label="nav: Shop", from_url="https://good.com/", to_url="x", elapsed_ms=7000, ok=True)])
    desktop = BrowserMetrics(profile="desktop", url="https://good.com/", ok=True, font_families=["A", "B", "C", "D", "E"],
                             button_styles=9, broken_images=2, add_to_cart_ok=False,
                             clicks=[ClickTiming(label="add to cart", from_url="https://good.com/products/widget",
                                                 error="no reaction")])
    report = build_report(snap, CFG, browser=[mobile, desktop])
    by_check = {f.check: f for f in report.findings() if not f.positive}
    assert by_check["slow_server"].severity == 3 and by_check["slow_lcp"].severity == 3 and by_check["layout_shift"].severity == 3
    assert "7.0s" in by_check["slow_click_navigation"].message and by_check["heavy_images"].message.startswith("4.0 MB")
    assert {"long_tasks", "console_errors", "tiny_text", "small_tap_targets", "horizontal_overflow", "many_fonts",
            "inconsistent_buttons", "broken_images"} <= set(by_check)
    assert by_check["add_to_cart_failed"].severity == 3


def test_image_analysis_findings():
    snap = _snap({"home": GOOD_HOME, "product": GOOD_PRODUCT})
    images = [ImageAnalysis(url=f"https://shutterstock.com/{i}.jpg", bytes=900_000, width=500, height=400, sharpness=20.0,
                            stock_hint=True) for i in range(4)] + [ImageAnalysis(url="https://cdn/x.jpg", width=2000, height=2000, sharpness=300.0)]
    report = build_report(snap, CFG, images=images)
    checks = {f.check for f in report.findings() if not f.positive}
    assert {"stock_images", "low_image_quality", "low_res_images", "heavy_images"} <= checks


def test_blocked_site_is_not_assessed():
    snap = SiteSnapshot(start_url="https://x.com", domain="x.com", access_blocked=True, errors=["homepage HTTP 403"])
    report = build_report(snap, CFG)
    assert report.reasons_text.startswith("Not assessed") and report.overall_score is None


def test_compose_reasons_respects_budget():
    snap = _snap({"home": BAD_HOME, "product": BAD_PRODUCT})
    report = build_report(snap, CFG)
    cfg = {**CFG, "output": {"max_findings": 3, "max_per_category": 1, "separator": " || "}}
    text = compose_reasons(report, cfg)
    assert text.count(" || ") == 2 and all(";" not in part.split(": ", 1)[1] for part in text.split(" || "))
