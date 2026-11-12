"""Catalog summary: Shopify /products.json, WooCommerce Store API, or Product JSON-LD on sampled pages."""
from __future__ import annotations

import json
import re
import statistics
from typing import Any

from bs4 import BeautifulSoup

from app.models import CatalogSummary, ProductSummary
from app.pipeline.extractors import _as_list, _types, parse_jsonld

WORD_RE = re.compile(r"[A-Za-z0-9']+")
PRICE_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:[,\s]\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)")
VIDEO_RE = re.compile(r"<video\b|youtube\.com/embed|youtu\.be/|player\.vimeo\.com|wistia|\"media_type\":\s*\"video\"", re.I)


def _words(html_or_text: str) -> int:
    text = BeautifulSoup(html_or_text or "", "lxml").get_text(" ", strip=True) if "<" in (html_or_text or "") \
        else (html_or_text or "")
    return len(WORD_RE.findall(text))


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = PRICE_RE.search(str(value).replace("\u00a0", " "))
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "").replace(" ", ""))
    except ValueError:
        return None


def _finish(summary: CatalogSummary) -> CatalogSummary:
    prices = [p for p in summary.prices if p and p > 0]
    summary.prices = prices
    if prices:
        summary.median_price = round(statistics.median(prices), 2)
        summary.mean_price = round(statistics.fmean(prices), 2)
    types = {}
    for p in summary.products:
        if p.product_type:
            types[p.product_type] = types.get(p.product_type, 0) + 1
    summary.product_types = [t for t, _ in sorted(types.items(), key=lambda kv: -kv[1])][:10]
    if not summary.currency:
        summary.currency = next((p.currency for p in summary.products if p.currency), "")
    return summary


# ----------------------------------------------------------------------------- Shopify

def parse_shopify_products(raw: str | bytes, base_url: str, sample: int = 12) -> CatalogSummary | None:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    products = data.get("products") if isinstance(data, dict) else None
    if not isinstance(products, list):
        return None
    summary = CatalogSummary(source="shopify_json", product_count=len(products))
    base = base_url.rstrip("/")
    for idx, prod in enumerate(products):
        variants = prod.get("variants") or []
        prices = [_to_float(v.get("price")) for v in variants if isinstance(v, dict)]
        prices = [p for p in prices if p]
        if prices:
            summary.prices.append(min(prices))
        if idx >= sample:
            continue
        images = prod.get("images") or []
        body = prod.get("body_html") or ""
        summary.products.append(ProductSummary(
            url=f"{base}/products/{prod.get('handle', '')}",
            title=str(prod.get("title") or "")[:200],
            price=min(prices) if prices else None,
            description_words=_words(body),
            image_count=len(images),
            image_urls=[str(i.get("src")) for i in images[:6] if isinstance(i, dict) and i.get("src")],
            has_video=bool(VIDEO_RE.search(body)),
            variant_count=len(variants),
            product_type=str(prod.get("product_type") or "")[:80],
            tags=[str(t) for t in _as_list(prod.get("tags"))][:10] if not isinstance(prod.get("tags"), str)
            else [t.strip() for t in prod["tags"].split(",") if t.strip()][:10],
            available=any(v.get("available") for v in variants if isinstance(v, dict)) if variants else None,
        ))
    return _finish(summary)


# ----------------------------------------------------------------------------- WooCommerce Store API

def parse_woo_products(raw: str | bytes, sample: int = 12) -> CatalogSummary | None:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, list):
        return None
    summary = CatalogSummary(source="woo_api", product_count=len(data))
    for idx, prod in enumerate(data):
        if not isinstance(prod, dict):
            continue
        prices = prod.get("prices") or {}
        minor = int(prices.get("currency_minor_unit", 2) or 2)
        price = _to_float(prices.get("price"))
        if price is not None:
            price = price / (10 ** minor)
            summary.prices.append(price)
        summary.currency = summary.currency or str(prices.get("currency_code") or "")
        if idx >= sample:
            continue
        images = prod.get("images") or []
        desc = (prod.get("description") or "") + " " + (prod.get("short_description") or "")
        cats = [c.get("name") for c in prod.get("categories") or [] if isinstance(c, dict)]
        summary.products.append(ProductSummary(
            url=str(prod.get("permalink") or ""),
            title=str(prod.get("name") or "")[:200],
            price=price,
            currency=summary.currency,
            description_words=_words(desc),
            image_count=len(images),
            image_urls=[str(i.get("src")) for i in images[:6] if isinstance(i, dict) and i.get("src")],
            has_video=bool(VIDEO_RE.search(desc)),
            variant_count=len(prod.get("variations") or []),
            product_type=str(cats[0])[:80] if cats else "",
            tags=[str(t.get("name")) for t in prod.get("tags") or [] if isinstance(t, dict)][:10],
            available=prod.get("is_in_stock"),
        ))
    return _finish(summary)


# ----------------------------------------------------------------------------- generic product pages

def product_from_html(html: str, url: str) -> ProductSummary:
    soup = BeautifulSoup(html, "lxml")
    prod = ProductSummary(url=url, title=soup.title.get_text(strip=True)[:200] if soup.title else "")
    for obj in parse_jsonld(soup):
        if "product" not in _types(obj):
            continue
        prod.title = str(obj.get("name") or prod.title)[:200]
        prod.description_words = max(prod.description_words, _words(str(obj.get("description") or "")))
        imgs = [i if isinstance(i, str) else (i.get("url") or i.get("contentUrl")) for i in _as_list(obj.get("image"))]
        imgs = [str(i) for i in imgs if i]
        prod.image_urls = imgs[:6]
        prod.image_count = max(prod.image_count, len(imgs))
        offers = _as_list(obj.get("offers"))
        prices = []
        for off in offers:
            if not isinstance(off, dict):
                continue
            prod.currency = prod.currency or str(off.get("priceCurrency") or "")
            for key in ("price", "lowPrice"):
                p = _to_float(off.get(key))
                if p:
                    prices.append(p)
            spec = off.get("priceSpecification")
            if isinstance(spec, dict):
                p = _to_float(spec.get("price"))
                if p:
                    prices.append(p)
            avail = str(off.get("availability") or "")
            if avail:
                prod.available = "instock" in avail.lower()
        if prices:
            prod.price = min(prices)
        prod.variant_count = max(prod.variant_count, len(offers))
        cat = obj.get("category")
        if isinstance(cat, str):
            prod.product_type = cat[:80]
        break
    if prod.price is None:
        meta = soup.find("meta", attrs={"property": re.compile(r"product:price:amount|og:price:amount", re.I)})
        if meta and meta.get("content"):
            prod.price = _to_float(meta["content"])
        cur = soup.find("meta", attrs={"property": re.compile(r"price:currency", re.I)})
        if cur and cur.get("content"):
            prod.currency = prod.currency or cur["content"]
    if prod.price is None:
        el = soup.select_one("[class*=price], [itemprop=price], [data-price]")
        if el is not None:
            prod.price = _to_float(el.get("content") or el.get("data-price") or el.get_text(" ", strip=True))
    if not prod.image_count:
        gallery = soup.select("[class*=product] img, [class*=gallery] img, [class*=media] img, main img")
        srcs = []
        for img in gallery:
            src = img.get("src") or img.get("data-src") or ""
            if src and not src.startswith("data:") and src not in srcs:
                srcs.append(src)
        prod.image_count = len(srcs)
        prod.image_urls = srcs[:6]
    if not prod.description_words:
        desc = soup.select_one("[class*=description], [itemprop=description], #description")
        if desc is not None:
            prod.description_words = _words(desc.get_text(" ", strip=True))
    prod.has_video = bool(VIDEO_RE.search(html))
    return prod


def catalog_from_products(products: list[ProductSummary]) -> CatalogSummary:
    summary = CatalogSummary(source="product_pages" if products else "none", product_count=len(products),
                             products=products, prices=[p.price for p in products if p.price])
    return _finish(summary)
