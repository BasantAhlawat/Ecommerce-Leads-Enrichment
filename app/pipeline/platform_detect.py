"""E-commerce platform fingerprinting + Shopify /meta.json store facts."""
from __future__ import annotations

import json
import re
from typing import Any

from app.models import PlatformInfo

GENERATOR_RE = re.compile(r'<meta[^>]+name=["\']generator["\'][^>]+content=["\']([^"\']+)', re.I)
POWERED_RE = re.compile(r'powered by\s+(shopify|woocommerce|bigcommerce|magento|prestashop|wix|squarespace)', re.I)


def detect_platform(html: str, headers: dict[str, str] | None, signatures: dict[str, list[str]]) -> PlatformInfo:
    info = PlatformInfo()
    low = html.lower()
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    hits: dict[str, list[str]] = {}
    for platform, patterns in signatures.items():
        for pat in patterns:
            if pat.lower() in low:
                hits.setdefault(platform, []).append(pat)
    if "x-shopify-stage" in headers or "x-shopid" in headers or "shopify" in headers.get("powered-by", "").lower():
        hits.setdefault("shopify", []).append("header")
    if "bigcommerce" in headers.get("x-powered-by", "").lower():
        hits.setdefault("bigcommerce", []).append("header")
    gen = GENERATOR_RE.search(html)
    if gen:
        g = gen.group(1).lower()
        for platform in signatures:
            if platform.replace("_", "") in g.replace(" ", "").replace("-", ""):
                hits.setdefault(platform, []).append(f"generator: {gen.group(1)[:40]}")
    pw = POWERED_RE.search(html)
    if pw:
        hits.setdefault(pw.group(1).lower(), []).append("powered by")
    if hits:
        best = max(hits.items(), key=lambda kv: len(kv[1]))
        info.name = best[0]
        info.evidence = best[1][:4]
    else:
        info.name = "custom"
    return info


def parse_shopify_meta(raw: str | bytes, info: PlatformInfo) -> PlatformInfo:
    """Shopify exposes /meta.json with country/province/currency for every store."""
    try:
        data: dict[str, Any] = json.loads(raw)
    except (ValueError, TypeError):
        return info
    if not isinstance(data, dict):
        return info
    info.country = str(data.get("country") or "")
    info.province = str(data.get("province") or "")
    info.city = str(data.get("city") or "")
    info.currency = str(data.get("currency") or "")
    info.store_name = str(data.get("name") or "")
    if data.get("myshopify_domain") or data.get("currency"):
        info.name = "shopify"
        if "meta.json" not in info.evidence:
            info.evidence.append("meta.json")
    return info
