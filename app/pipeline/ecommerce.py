"""Rule-based "is this an online store?" check from technical store signals (no AI)."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.models import EcommerceCheck, SiteSnapshot

STORE_PLATFORMS = {"shopify": "Shopify", "woocommerce": "WooCommerce", "bigcommerce": "BigCommerce",
                   "magento": "Magento", "prestashop": "PrestaShop", "opencart": "OpenCart", "shopware": "Shopware",
                   "ecwid": "Ecwid", "volusion": "Volusion", "salesforce_commerce": "Salesforce Commerce"}
PRODUCT_DATA_RE = re.compile(r'"@type"\s*:\s*\[?\s*"(?:product|productgroup|offer|aggregateoffer)"'
                             r'|property=["\']og:type["\'][^>]*content=["\']product', re.I)
BUY_BUTTON_RE = re.compile(r"add[\s_-]?to[\s_-]?(?:cart|bag|basket)|/cart/add|buy[\s_-]now", re.I)
CART_PATH_RE = re.compile(r"/(?:cart|basket|bag|checkout)(?:/|$|\.)", re.I)
MIN_SIGNALS = 2


def detect_ecommerce(snap: SiteSnapshot) -> EcommerceCheck:
    if not any(page.status and page.status < 400 for page in snap.pages):
        why = snap.errors[0] if snap.errors else "no page could be loaded"
        return EcommerceCheck(reason=f"website unreachable ({why[:120]})")
    signals: list[str] = []
    platform = STORE_PLATFORMS.get(snap.platform.name)
    if platform:
        signals.append(f"{platform} store")
    if snap.catalog.product_count:
        signals.append(f"{snap.catalog.product_count} products in catalog")
    html = snap.all_html()
    if PRODUCT_DATA_RE.search(html):
        signals.append("product data on pages")
    if BUY_BUTTON_RE.search(html):
        signals.append("add-to-cart / buy button")
    if any(CART_PATH_RE.search(urlsplit(page.url).path + "/") for page in snap.pages_of("cart")):
        signals.append("cart page")
    return EcommerceCheck(is_ecommerce=len(signals) >= MIN_SIGNALS, signals=signals,
                          reason=", ".join(signals) or "no store signals")
