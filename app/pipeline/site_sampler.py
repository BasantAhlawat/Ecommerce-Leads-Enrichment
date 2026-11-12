"""Fetch the small, fixed set of pages an e-commerce audit needs (home, collection, products, cart,
policies, contact...) plus platform catalog endpoints. Raw HTML is kept in memory for the audit only."""
from __future__ import annotations

import asyncio
import re
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from app.config import Settings
from app.models import PageSnapshot, SiteSnapshot
from app.net import FetchResponse, HttpClient
from app.pipeline.catalog import (
    catalog_from_products, parse_shopify_products, parse_woo_products, product_from_html,
)
from app.pipeline.extractors import emails_from_text, phones_from_text, socials_from_links
from app.pipeline.normalizer import extract_domain, registrable_domain
from app.pipeline.platform_detect import detect_platform, parse_shopify_meta

LogFn = Callable[[str], None]

PRODUCT_PATH_RE = re.compile(r"/(products?|p|item|items|shop/[^/]+|produkt|producto|produit)/[^/?#]+", re.I)
COLLECTION_PATH_RE = re.compile(r"/(collections?|product-category|category|categories|shop|c|catalog|store)(/[^?#]*)?$", re.I)
PAGE_HINTS: dict[str, list[str]] = {
    "cart": ["cart", "basket", "bag"],
    "contact": ["contact"],
    "about": ["about", "our-story", "our story", "who we are"],
    "faq": ["faq", "help", "frequently asked"],
    "shipping": ["shipping", "delivery"],
    "returns": ["return", "refund", "exchange"],
    "privacy": ["privacy"],
    "terms": ["terms"],
}
ADDRESS_RE = re.compile(
    r"\b\d{1,6}[A-Za-z]?\s+[A-Z][A-Za-z0-9.'\-]*(?:\s+[A-Z][A-Za-z0-9.'\-]*){0,4}\s+"
    r"(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Boulevard|Blvd\.?|Drive|Dr\.?|Lane|Ln\.?|Way|Court|Ct\.?|Place|Pl\.?|"
    r"Suite|Ste\.?|Unit|Floor|Highway|Hwy|Parkway|Pkwy)\b[^\n<]{0,80}"
)
SKIP_EXT = (".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".pdf", ".zip", ".mp4", ".css", ".js", ".ico", ".woff")


class SiteSampler:
    def __init__(self, http: HttpClient, settings: Settings, audit_cfg: dict[str, Any]):
        self.http = http
        self.settings = settings
        self.cfg = audit_cfg
        self.sampling = audit_cfg.get("sampling", {})
        self.platform_sigs = (audit_cfg.get("signatures") or {}).get("platforms", {})

    # ------------------------------------------------------------------ helpers
    async def _get(self, url: str, snap: SiteSnapshot, *, max_bytes: int | None = None) -> FetchResponse | None:
        try:
            return await self.http.get(url, respect_robots=self.settings.respect_robots, max_bytes=max_bytes)
        except PermissionError:
            snap.errors.append(f"robots: {urlsplit(url).path}")
        except (httpx.HTTPError, OSError) as exc:
            snap.errors.append(f"{urlsplit(url).path or '/'}: {type(exc).__name__}")
        return None

    def _same_site(self, url: str, domain: str) -> bool:
        host = extract_domain(url)
        return bool(host) and (host == domain or host.endswith("." + domain)
                               or registrable_domain(host) == registrable_domain(domain))

    @staticmethod
    def _page(key: str, resp: FetchResponse, html: str | None = None) -> PageSnapshot:
        html = resp.text if html is None and resp.is_html else (html or "")
        soup_title = ""
        if html:
            m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
            soup_title = re.sub(r"\s+", " ", m.group(1)).strip()[:200] if m else ""
        return PageSnapshot(key=key, url=resp.url, status=resp.status, elapsed_ms=resp.elapsed_ms, html=html,
                            title=soup_title, text_chars=len(re.sub(r"<[^>]+>", "", html)) if html else 0)

    async def _fetch_page(self, key: str, url: str, snap: SiteSnapshot, log: LogFn) -> PageSnapshot | None:
        resp = await self._get(url, snap)
        if resp is None:
            return None
        if not resp.is_html and resp.status < 400:
            return None
        page = self._page(key, resp)
        snap.pages.append(page)
        log(f"Fetched {key}: {urlsplit(resp.url).path or '/'} ({resp.status}, {resp.elapsed_ms} ms)")
        return page

    # ------------------------------------------------------------------ main
    async def sample(self, start_url: str, log: LogFn | None = None) -> SiteSnapshot:
        log = log or (lambda _m: None)
        snap = SiteSnapshot(start_url=start_url, domain=extract_domain(start_url))

        home_resp = await self._get(start_url, snap)
        if home_resp is None:
            snap.errors.insert(0, "homepage unreachable")
            return snap
        if home_resp.status >= 400:
            snap.pages.append(self._page("home", home_resp, ""))
            snap.errors.insert(0, f"homepage HTTP {home_resp.status}")
            snap.access_blocked = home_resp.status in (401, 403, 429, 503)
            return snap
        if not home_resp.is_html:
            snap.errors.insert(0, "homepage is not HTML")
            return snap
        snap.final_url = home_resp.url
        snap.domain = extract_domain(home_resp.url) or snap.domain
        base = f"{urlsplit(home_resp.url).scheme}://{urlsplit(home_resp.url).netloc}"
        home = self._page("home", home_resp)
        snap.pages.append(home)
        log(f"Homepage {home_resp.status} in {home_resp.elapsed_ms} ms")

        soup = BeautifulSoup(home.html, "lxml")
        links: list[tuple[str, str]] = []
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href.lower().startswith(("mailto:", "tel:", "javascript:", "#", "data:", "sms:")):
                continue
            links.append((urljoin(home_resp.url, href), a.get_text(" ", strip=True)[:120].lower()))
        internal = []
        for url, _ in links:
            if url.startswith("http") and self._same_site(url, snap.domain) and not url.lower().endswith(SKIP_EXT):
                clean = url.split("#")[0]
                if clean not in internal:
                    internal.append(clean)
        snap.internal_links = internal[:400]
        snap.socials = socials_from_links(links, home_resp.url, "website")
        text = soup.get_text("\n", strip=True)
        snap.emails = sorted({h.email for h in emails_from_text(home.html, home_resp.url, "website")})
        snap.phones = phones_from_text(text, self.settings.default_country)[:5]
        snap.addresses = list(dict.fromkeys(m.group(0).strip() for m in ADDRESS_RE.finditer(text)))[:3]

        # platform + catalog
        snap.platform = detect_platform(home.html, home_resp.headers, self.platform_sigs)
        log(f"Platform: {snap.platform.name}")
        product_urls: list[str] = []
        if snap.platform.name == "shopify":
            meta = await self._get(f"{base}/meta.json", snap)
            if meta and meta.status == 200:
                parse_shopify_meta(meta.content, snap.platform)
            prods = await self._get(f"{base}/products.json?limit=250", snap)
            if prods and prods.status == 200:
                cat = parse_shopify_products(prods.content, base)
                if cat:
                    snap.catalog = cat
                    product_urls = [p.url for p in cat.products]
                    log(f"Shopify catalog: {cat.product_count} products, median {cat.median_price}")
        elif snap.platform.name == "woocommerce":
            prods = await self._get(f"{base}/wp-json/wc/store/v1/products?per_page=100", snap)
            if prods and prods.status == 200:
                cat = parse_woo_products(prods.content)
                if cat:
                    snap.catalog = cat
                    product_urls = [p.url for p in cat.products if p.url]
                    log(f"WooCommerce catalog: {cat.product_count} products, median {cat.median_price}")

        # product + collection pages
        n_products = int(self.sampling.get("product_pages", 3))
        if snap.catalog.source != "none":
            n_products = 1  # structured data already covers descriptions/images; one page for layout checks
        if not product_urls:
            product_urls = [u for u in internal if PRODUCT_PATH_RE.search(urlsplit(u).path)]
        collection_urls = [u for u in internal if COLLECTION_PATH_RE.search(urlsplit(u).path)
                           and not PRODUCT_PATH_RE.search(urlsplit(u).path)]
        if not collection_urls and snap.platform.name == "shopify":
            collection_urls = [f"{base}/collections/all"]
        collection_products: list[str] = []
        for url in collection_urls[: int(self.sampling.get("collection_pages", 1))]:
            page = await self._fetch_page("collection", url, snap, log)
            if page:
                csoup = BeautifulSoup(page.html, "lxml")
                for a in csoup.find_all("a", href=True):
                    u = urljoin(page.url, a["href"]).split("#")[0]
                    if PRODUCT_PATH_RE.search(urlsplit(u).path) and self._same_site(u, snap.domain) \
                            and u not in collection_products:
                        collection_products.append(u)
        if not product_urls:
            product_urls = collection_products
        fetched_products = []
        attempts = 0
        # catalog handles can 404 on headless storefronts; after the first miss prefer links seen on real pages
        linked = [*collection_products, *(u for u in internal if PRODUCT_PATH_RE.search(urlsplit(u).path))]
        ordered = list(dict.fromkeys([*product_urls[:1], *linked, *product_urls[1:]]))
        for url in ordered:
            if len(fetched_products) >= n_products or attempts >= n_products + 3:
                break
            attempts += 1
            page = await self._fetch_page("product", url, snap, log)
            if page and page.status < 400:
                fetched_products.append(product_from_html(page.html, page.url))
        if snap.catalog.source == "none" and fetched_products:
            snap.catalog = catalog_from_products(fetched_products)
        elif fetched_products and snap.catalog.products:
            # enrich structured catalog with on-page video detection / currency
            if any(p.has_video for p in fetched_products):
                snap.catalog.products[0].has_video = True
            if not snap.catalog.currency:
                snap.catalog.currency = next((p.currency for p in fetched_products if p.currency), "")

        # auxiliary pages: prefer links found on the home page, else try defaults (max 2 each)
        extra_defaults: dict[str, list[str]] = self.sampling.get("extra_pages", {})
        for key, hints in PAGE_HINTS.items():
            candidates: list[str] = []
            for url, anchor in links:
                if not url.startswith("http") or not self._same_site(url, snap.domain):
                    continue
                path = urlsplit(url).path.lower()
                if any(h in path or (anchor and h in anchor) for h in hints):
                    if key == "shipping" and "return" in path:
                        continue
                    if key == "faq" and "help" in path and "faq" not in path and "faq" not in anchor:
                        candidates.append(url)
                        continue
                    candidates.insert(0, url)
            for default in extra_defaults.get(key, [])[:2]:
                candidates.append(base + default)
            seen: set[str] = set()
            for url in candidates:
                url = url.split("#")[0]
                if url in seen or any(p.url == url for p in snap.pages):
                    seen.add(url)
                    continue
                seen.add(url)
                page = await self._fetch_page(key, url, snap, log)
                if page and page.status < 400 and page.text_chars > 200:
                    break
                if len(seen) >= 3:
                    break

        # contact details are often only on the contact/about pages
        for key in ("contact", "about", "shipping", "returns"):
            page = snap.page(key)
            if page is None:
                continue
            for hit in emails_from_text(page.html, page.url, "website"):
                if hit.email not in snap.emails:
                    snap.emails.append(hit.email)
            ptext = BeautifulSoup(page.html, "lxml").get_text("\n", strip=True)
            for phone in phones_from_text(ptext, self.settings.default_country)[:3]:
                if phone not in snap.phones:
                    snap.phones.append(phone)
            for m in ADDRESS_RE.finditer(ptext):
                addr = m.group(0).strip()
                if addr not in snap.addresses and len(snap.addresses) < 5:
                    snap.addresses.append(addr)

        # robots + sitemap
        robots = await self._get(f"{base}/robots.txt", snap, max_bytes=200_000)
        snap.has_robots = bool(robots and robots.status == 200)
        sitemap_urls = [f"{base}/sitemap.xml"]
        if robots and robots.status == 200:
            sitemap_urls = re.findall(r"(?im)^sitemap:\s*(\S+)", robots.text) or sitemap_urls
        sm = await self._get(sitemap_urls[0], snap, max_bytes=100_000)
        snap.has_sitemap = bool(sm and sm.status == 200 and b"<" in sm.content[:200])
        return snap
