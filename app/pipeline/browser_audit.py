"""Playwright tier: web vitals, image/font/resource timing, click-navigation timing, add-to-cart,
mobile layout checks, screenshots, optional chatbot probe and vision-model rating."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

import httpx

from app.config import Settings
from app.models import BrowserMetrics, ClickTiming, SiteSnapshot
from app.net import HttpClient
from app.pipeline.normalizer import registrable_domain

log = logging.getLogger("browser_audit")
LogFn = Callable[[str], None]

MOBILE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 3, "is_mobile": True, "has_touch": True,
          "user_agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
                        "Version/17.0 Mobile/15E148 Safari/604.1"}
DESKTOP = {"viewport": {"width": 1366, "height": 850}, "device_scale_factor": 1}
MOBILE_4G = {"offline": False, "downloadThroughput": 4 * 1024 * 1024 / 8, "uploadThroughput": 3 * 1024 * 1024 / 8,
             "latency": 60}
AXE_URL = "https://cdnjs.cloudflare.com/ajax/libs/axe-core/4.10.2/axe.min.js"

OBSERVERS_JS = """
() => {
  window.__lee = {lcp: 0, cls: 0, longTasks: 0, tbt: 0};
  try {
    new PerformanceObserver(l => { for (const e of l.getEntries()) window.__lee.lcp = e.startTime; })
      .observe({type: 'largest-contentful-paint', buffered: true});
    new PerformanceObserver(l => { for (const e of l.getEntries()) if (!e.hadRecentInput) window.__lee.cls += e.value; })
      .observe({type: 'layout-shift', buffered: true});
    new PerformanceObserver(l => { for (const e of l.getEntries()) { window.__lee.longTasks++; window.__lee.tbt += Math.max(0, e.duration - 50); } })
      .observe({type: 'longtask', buffered: true});
  } catch (e) {}
}
"""

COLLECT_JS = """
(minTap) => {
  const nav = performance.getEntriesByType('navigation')[0] || {};
  const paint = Object.fromEntries(performance.getEntriesByType('paint').map(p => [p.name, p.startTime]));
  const res = performance.getEntriesByType('resource');
  const imgs = res.filter(r => r.initiatorType === 'img' || /\\.(png|jpe?g|webp|gif|avif|svg)(\\?|$)/i.test(r.name));
  const fonts = res.filter(r => /\\.(woff2?|ttf|otf)(\\?|$)/i.test(r.name) || r.initiatorType === 'css' && /font/i.test(r.name));
  const imgEls = Array.from(document.images);
  const fams = new Set();
  let minFont = 1e9, smallTaps = 0;
  const styles = new Set();
  const sample = Array.from(document.querySelectorAll('body *')).slice(0, 2500);
  for (const el of sample) {
    const cs = getComputedStyle(el);
    const txt = (el.childNodes.length && Array.from(el.childNodes).some(n => n.nodeType === 3 && n.textContent.trim().length > 2));
    if (txt && cs.visibility !== 'hidden' && cs.display !== 'none') {
      const fam = cs.fontFamily.split(',')[0].replace(/["']/g, '').trim();
      if (fam) fams.add(fam);
      const px = parseFloat(cs.fontSize);
      if (px && px < minFont) minFont = px;
    }
  }
  for (const el of document.querySelectorAll('a, button, [role=button], input[type=submit]')) {
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    if (r.width < minTap || r.height < minTap) smallTaps++;
    const cs = getComputedStyle(el);
    if (el.tagName === 'BUTTON' || el.getAttribute('role') === 'button' || /btn|button/i.test(el.className)) {
      styles.add([cs.backgroundColor, cs.color, cs.borderRadius, cs.fontSize, cs.fontWeight, cs.textTransform].join('|'));
    }
  }
  const anim = Array.from(document.styleSheets).reduce((n, s) => { try { for (const r of s.cssRules) if (r.type === 7) n++; } catch (e) {} return n; }, 0);
  return {
    ttfb: nav.responseStart || null,
    dcl: nav.domContentLoadedEventEnd || null,
    load: nav.loadEventEnd || null,
    fcp: paint['first-contentful-paint'] || null,
    lcp: window.__lee ? window.__lee.lcp : null,
    cls: window.__lee ? window.__lee.cls : null,
    tbt: window.__lee ? window.__lee.tbt : null,
    longTasks: window.__lee ? window.__lee.longTasks : null,
    imageCount: imgs.length,
    imageBytes: imgs.reduce((n, r) => n + (r.transferSize || r.encodedBodySize || 0), 0),
    slowestImage: imgs.reduce((m, r) => Math.max(m, r.responseEnd - r.startTime), 0),
    imagesWithoutDimensions: imgEls.filter(i => !i.getAttribute('width') || !i.getAttribute('height')).length,
    imagesNotLazy: imgEls.filter(i => i.loading !== 'lazy').length,
    brokenImages: imgEls.filter(i => i.complete && i.naturalWidth === 0 && i.src && !i.src.startsWith('data:')).length,
    fontFamilies: Array.from(fams).slice(0, 12),
    fontBytes: fonts.reduce((n, r) => n + (r.transferSize || 0), 0),
    minFont: minFont === 1e9 ? null : minFont,
    smallTaps,
    overflow: document.documentElement.scrollWidth > window.innerWidth + 2,
    buttonStyles: styles.size,
    cssAnimations: anim,
  };
}
"""

AXE_CONTRAST_JS = """
async () => {
  if (!window.axe) return null;
  const r = await window.axe.run(document, {runOnly: ['color-contrast']});
  return r.violations.reduce((n, v) => n + v.nodes.length, 0);
}
"""

CART_ITEM_RE = re.compile(r"cart-item|line-item|cart__item|CartItem|cart-drawer__item|\"item_count\":\s*[1-9]|quantity", re.I)
ADD_SELECTORS = [
    "form[action*='/cart/add'] button[type=submit]", "button[name='add']", ".product-form__submit",
    "button.single_add_to_cart_button", "button[data-add-to-cart]", "#AddToCart", "button#product-add-to-cart",
    "button:has-text('Add to cart')", "button:has-text('Add to bag')", "button:has-text('Add to basket')",
    "button:has-text('Buy now')", "a:has-text('Add to cart')",
]
CHAT_OPEN_SELECTORS = {
    "tidio": "#tidio-chat iframe", "gorgias": "#gorgias-chat-container iframe, #chat-button",
    "intercom": ".intercom-launcher, iframe.intercom-launcher-frame", "shopify_inbox": "#ShopifyChat, .shopify-chat-toggle",
    "zendesk": "iframe#launcher", "crisp": ".crisp-client .cc-1brb6", "tawk": "iframe[title*='chat']",
}


def _ms(v: Any) -> int | None:
    try:
        return int(round(float(v))) if v is not None else None
    except (TypeError, ValueError):
        return None


class BrowserAuditor:
    def __init__(self, settings: Settings, audit_cfg: dict[str, Any], http: HttpClient | None = None):
        self.settings = settings
        self.http = http
        self.cfg = audit_cfg.get("browser", {})
        self.th = audit_cfg.get("thresholds", {})
        self.sig = audit_cfg.get("signatures", {})
        self._pw = None
        self._browser = None
        self._sem = asyncio.Semaphore(max(1, settings.browser_concurrency))
        self._axe_src: str | None = None
        self.available: bool | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> bool:
        if self._browser is not None:
            return True
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.available = False
            return False
        try:
            self._pw = await async_playwright().start()
            kwargs: dict[str, Any] = {"headless": bool(self.cfg.get("headless", True))}
            if self.settings.browser_proxy:
                kwargs["proxy"] = {"server": self.settings.browser_proxy}
            self._browser = await self._pw.chromium.launch(**kwargs)
            self.available = True
            return True
        except Exception as exc:  # noqa: BLE001 - missing browser binary etc.
            log.warning("Playwright unavailable: %s", exc)
            self.available = False
            return False

    async def close(self) -> None:
        try:
            if self._browser:
                await self._browser.close()
            if self._pw:
                await self._pw.stop()
        finally:
            self._browser = self._pw = None

    async def _axe(self) -> str | None:
        """axe-core (MPL, free) for contrast checks; cached under data/ after the first download."""
        if self._axe_src is None:
            cached = self.settings.data_dir / "axe.min.js"
            if cached.exists():
                self._axe_src = cached.read_text(encoding="utf-8")
            else:
                self._axe_src = ""
                try:
                    if self.http is not None:
                        resp = await self.http.get(AXE_URL, min_interval=0, max_bytes=2_000_000)
                        status, text = resp.status, resp.text
                    else:
                        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
                            r = await client.get(AXE_URL)
                            status, text = r.status_code, r.text
                    if status == 200 and "axe" in text[:2000]:
                        cached.parent.mkdir(parents=True, exist_ok=True)
                        cached.write_text(text, encoding="utf-8")
                        self._axe_src = text
                except (httpx.HTTPError, OSError) as exc:
                    log.info("axe-core download failed (%s); contrast check disabled", type(exc).__name__)
        return self._axe_src or None

    # ------------------------------------------------------------------ public
    async def audit(self, snap: SiteSnapshot, *, job_id: int, row_index: int, log_fn: LogFn | None = None) -> list[BrowserMetrics]:
        log_fn = log_fn or (lambda _m: None)
        if not await self.start():
            return []
        url = snap.final_url or snap.start_url
        product = snap.page("product")
        results: list[BrowserMetrics] = []
        async with self._sem:
            if self.cfg.get("mobile", True):
                results.append(await self._profile("mobile", url, snap, product_url=None, job_id=job_id,
                                                   row_index=row_index, log_fn=log_fn))
            if self.cfg.get("desktop", True):
                results.append(await self._profile("desktop", url, snap, product_url=product.url if product else None,
                                                   job_id=job_id, row_index=row_index, log_fn=log_fn))
        if self.cfg.get("vision_llm", {}).get("enabled") and results:
            shots = [m.screenshot for m in results if m.screenshot]
            if shots:
                rating = await self._vision_rating(shots, log_fn)
                if rating:
                    results[0].visual_rating = rating
        return results

    # ------------------------------------------------------------------ one profile
    async def _profile(self, profile: str, url: str, snap: SiteSnapshot, *, product_url: str | None, job_id: int,
                       row_index: int, log_fn: LogFn) -> BrowserMetrics:
        m = BrowserMetrics(profile=profile, url=url)
        ctx_kwargs = dict(MOBILE if profile == "mobile" else DESKTOP)
        ctx_kwargs["ignore_https_errors"] = bool(self.settings.browser_ignore_https_errors)
        context = await self._browser.new_context(**ctx_kwargs)
        page = await context.new_page()
        console_errors = failed = 0
        site_domain = registrable_domain(snap.domain) if snap.domain else ""

        def on_console(msg) -> None:  # noqa: ANN001
            nonlocal console_errors
            if msg.type == "error":
                console_errors += 1

        def on_failed(req) -> None:  # noqa: ANN001
            nonlocal failed
            # Third-party trackers blocked by proxies/adblock are not the site's fault: count first-party
            # failures plus documents/scripts/styles from anywhere, ignoring deliberately aborted requests.
            failure = (req.failure or "") if hasattr(req, "failure") else ""
            if "ERR_ABORTED" in str(failure):
                return
            first_party = site_domain and site_domain in urlsplit(req.url).netloc
            if first_party or req.resource_type in ("document", "script", "stylesheet"):
                failed += 1

        page.on("console", on_console)
        page.on("requestfailed", on_failed)
        timeout = int(self.cfg.get("nav_timeout_ms", 30000))
        try:
            await page.add_init_script("(" + OBSERVERS_JS.strip() + ")();")
            if profile == "mobile":
                cdp = await context.new_cdp_session(page)
                await cdp.send("Network.enable")
                await cdp.send("Network.emulateNetworkConditions", MOBILE_4G)
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            try:  # heavy stores may never fire `load` (long-polling trackers); measure anyway after a bounded wait
                await page.wait_for_load_state("load", timeout=min(timeout, 20000))
            except Exception:  # noqa: BLE001
                pass
            await page.wait_for_timeout(int(self.cfg.get("settle_ms", 1500)))
            # scroll to trigger lazy content + layout shifts, then back up
            await page.evaluate("() => window.scrollTo(0, Math.min(document.body.scrollHeight, 2500))")
            await page.wait_for_timeout(600)
            await page.evaluate("() => window.scrollTo(0, 0)")
            await page.wait_for_timeout(300)
            data = await page.evaluate(COLLECT_JS, float(self.th.get("tap_target_min_px", 40)))
            m.ttfb_ms, m.fcp_ms, m.lcp_ms = _ms(data.get("ttfb")), _ms(data.get("fcp")), _ms(data.get("lcp"))
            m.dcl_ms, m.load_ms = _ms(data.get("dcl")), _ms(data.get("load"))
            m.cls = round(float(data.get("cls") or 0), 3) if data.get("cls") is not None else None
            m.tbt_ms, m.long_tasks = _ms(data.get("tbt")), data.get("longTasks")
            m.image_count, m.image_bytes = data.get("imageCount"), data.get("imageBytes")
            m.slowest_image_ms = _ms(data.get("slowestImage"))
            m.images_without_dimensions, m.images_not_lazy = data.get("imagesWithoutDimensions"), data.get("imagesNotLazy")
            m.broken_images = data.get("brokenImages")
            m.font_families, m.font_bytes, m.min_font_px = data.get("fontFamilies") or [], data.get("fontBytes"), data.get("minFont")
            m.small_tap_targets, m.horizontal_overflow = data.get("smallTaps"), data.get("overflow")
            m.button_styles, m.css_animations = data.get("buttonStyles"), data.get("cssAnimations")
            if profile == "desktop":
                axe = await self._axe()
                if axe:
                    try:
                        await page.add_script_tag(content=axe)
                        m.contrast_issues = await asyncio.wait_for(page.evaluate(AXE_CONTRAST_JS), timeout=20)
                    except Exception:  # noqa: BLE001
                        m.contrast_issues = None
            if self.cfg.get("screenshots", True):
                shot_dir = self.settings.screenshot_dir / str(job_id) / str(row_index)
                shot_dir.mkdir(parents=True, exist_ok=True)
                path = shot_dir / f"home_{profile}.png"
                await page.screenshot(path=str(path), full_page=False)
                m.screenshot = str(path)
            m.ok = True
            log_fn(f"{profile}: LCP {m.lcp_ms} ms, CLS {m.cls}, TTFB {m.ttfb_ms} ms, {m.image_count} images "
                   f"({(m.image_bytes or 0) // 1000} KB)")

            if profile == "desktop":
                await self._click_paths(page, m, snap, product_url, min(timeout, 20000), log_fn)
                if self.cfg.get("chatbot_probe"):
                    await self._chat_probe(page, m, snap, log_fn)
        except Exception as exc:  # noqa: BLE001
            m.error = f"{type(exc).__name__}: {str(exc)[:160]}"
            log_fn(f"{profile} browser audit failed: {m.error}")
        finally:
            m.console_errors, m.failed_requests = console_errors, failed
            await context.close()
        return m

    # ------------------------------------------------------------------ interactions
    async def _first_visible(self, page, selector: str, limit: int = 12):  # noqa: ANN001
        loc = page.locator(selector)
        n = min(await loc.count(), limit)
        for i in range(n):
            cand = loc.nth(i)
            try:
                if await cand.is_visible():
                    box = await cand.bounding_box()
                    if box and box["width"] >= 8 and box["height"] >= 8:
                        return cand
            except Exception:  # noqa: BLE001
                continue
        return None

    async def _timed_click(self, page, locator, label: str, timeout: int) -> ClickTiming:  # noqa: ANN001
        from_url = page.url
        t = ClickTiming(label=label, from_url=from_url)
        try:
            await page.keyboard.press("Escape")  # close newsletter/cookie overlays that intercept clicks
        except Exception:  # noqa: BLE001
            pass
        href = ""
        try:
            href = await locator.get_attribute("href") or ""
        except Exception:  # noqa: BLE001
            pass
        started = time.monotonic()
        try:
            async with page.expect_navigation(wait_until="domcontentloaded", timeout=timeout):
                await locator.click(timeout=4000)
            try:
                await page.wait_for_load_state("load", timeout=timeout)
            except Exception:  # noqa: BLE001 - DOM is there; a slow "load" is still a successful navigation
                pass
            t.elapsed_ms = int((time.monotonic() - started) * 1000)
            t.to_url, t.ok = page.url, True
        except Exception as exc:  # noqa: BLE001
            t.elapsed_ms = int((time.monotonic() - started) * 1000)
            if page.url != from_url:  # SPA / soft navigation
                t.to_url, t.ok = page.url, True
            elif href and not href.startswith(("#", "javascript:")):
                # click intercepted (mega menu / overlay): measure the target page directly instead
                target = urljoin(from_url, href)
                started = time.monotonic()
                try:
                    await page.goto(target, wait_until="load", timeout=timeout)
                    t.elapsed_ms = int((time.monotonic() - started) * 1000)
                    t.to_url, t.ok, t.label = page.url, True, f"{label} (direct)"
                except Exception as exc2:  # noqa: BLE001
                    t.error = type(exc2).__name__
            else:
                t.error = type(exc).__name__
        return t

    async def _click_paths(self, page, m: BrowserMetrics, snap: SiteSnapshot, product_url: str | None,  # noqa: ANN001
                           timeout: int, log_fn: LogFn) -> None:
        max_paths = int(self.cfg.get("click_paths", 3))
        if max_paths <= 0:
            return
        host = urlsplit(page.url).netloc
        # 1. first visible main-navigation link to a collection/shop page
        nav = await self._first_visible(page, "header a[href*='/collections/'], nav a[href*='/collections/'], "
                                              "header a[href*='/shop'], nav a[href*='/shop'], "
                                              "header a[href*='/product-category/'], nav a[href*='category']")
        if nav is not None:
            label = ((await nav.inner_text()) or "nav link").strip().split("\n")[0][:40] or "nav link"
            m.clicks.append(await self._timed_click(page, nav, f"nav: {label}", timeout))
        # 2. product card -> product page
        if len(m.clicks) < max_paths:
            card = await self._first_visible(page, "a[href*='/products/'], a[href*='/product/'], .product-card a, "
                                                   ".product-item a, a[href*='/p/']")
            if card is not None:
                m.clicks.append(await self._timed_click(page, card, "product card", timeout))
            elif product_url:
                started = time.monotonic()
                try:
                    await page.goto(product_url, wait_until="load", timeout=timeout)
                    m.clicks.append(ClickTiming(label="product page", from_url=page.url, to_url=product_url,
                                                elapsed_ms=int((time.monotonic() - started) * 1000), ok=True))
                except Exception as exc:  # noqa: BLE001
                    m.clicks.append(ClickTiming(label="product page", from_url=page.url, error=type(exc).__name__))
        # 3. add to cart -> cart
        if len(m.clicks) < max_paths and urlsplit(page.url).netloc == host and re.search(r"/product", page.url):
            try:
                await page.wait_for_timeout(800)
                button = None
                for sel in ADD_SELECTORS:
                    loc = page.locator(sel).first
                    if await loc.count() and await loc.is_visible():
                        button = loc
                        break
                if button is None:
                    m.add_to_cart_ok = False
                    m.clicks.append(ClickTiming(label="add to cart", from_url=page.url, error="button not found"))
                else:
                    before = await page.content()
                    started = time.monotonic()
                    await button.click(timeout=5000)
                    try:
                        await page.wait_for_response(lambda r: "/cart" in r.url or "add" in r.url.lower(), timeout=8000)
                    except Exception:  # noqa: BLE001
                        pass
                    await page.wait_for_timeout(1500)
                    after = await page.content()
                    reacted = after != before or page.url != snap.final_url
                    elapsed = int((time.monotonic() - started) * 1000)
                    m.add_to_cart_ok = bool(reacted)
                    m.clicks.append(ClickTiming(label="add to cart", from_url=page.url, to_url=page.url, elapsed_ms=elapsed,
                                                ok=bool(reacted), error="" if reacted else "no reaction"))
                    cart_url = f"{urlsplit(page.url).scheme}://{host}/cart"
                    started = time.monotonic()
                    await page.goto(cart_url, wait_until="load", timeout=timeout)
                    m.cart_has_item = await self._cart_has_item(page, snap)
                    m.clicks.append(ClickTiming(label="cart page", from_url=cart_url, to_url=page.url,
                                                elapsed_ms=int((time.monotonic() - started) * 1000), ok=True))
            except Exception as exc:  # noqa: BLE001
                m.add_to_cart_ok = False
                m.clicks.append(ClickTiming(label="add to cart", from_url=page.url, error=type(exc).__name__))
        for c in m.clicks:
            log_fn(f"click '{c.label}': {c.elapsed_ms} ms{'' if c.ok else ' (failed: ' + c.error + ')'}")

    async def _cart_has_item(self, page, snap: SiteSnapshot) -> bool | None:  # noqa: ANN001
        """Shopify theme stores: /cart.js item_count. Otherwise: is an 'empty cart' message actually visible?"""
        product = snap.page("product")
        classic_shopify = snap.platform.name == "shopify" and product is not None and "/cart/add" in product.html
        if classic_shopify:
            try:
                count = await page.evaluate("async () => { const r = await fetch('/cart.js', {credentials: 'include'});"
                                            " const j = await r.json(); return j.item_count; }")
                if isinstance(count, (int, float)):
                    return count > 0
            except Exception:  # noqa: BLE001
                pass
        try:
            empty = page.locator("text=/cart is (currently )?empty|your bag is empty|no items in your cart/i").first
            if await empty.count() and await empty.is_visible():
                return False
        except Exception:  # noqa: BLE001
            pass
        html = await page.content()
        return True if CART_ITEM_RE.search(html) else None

    async def _chat_probe(self, page, m: BrowserMetrics, snap: SiteSnapshot, log_fn: LogFn) -> None:  # noqa: ANN001
        """Best effort: open the widget and ask about returns. Works for a few vendors only."""
        low = snap.all_html().lower()
        vendor = next((v for v, spec in self.sig.get("chat", {}).items()
                       if any(p.lower() in low for p in (spec.get("patterns", []) if isinstance(spec, dict) else spec))), None)
        probe: dict[str, Any] = {"vendor": vendor, "url": page.url, "opened": False, "answered": None, "relevant": None}
        m.chat_probe = probe
        if not vendor:
            return
        selector = CHAT_OPEN_SELECTORS.get(vendor)
        if not selector:
            probe["note"] = "no adapter for this vendor"
            return
        try:
            await page.goto(snap.final_url or snap.start_url, wait_until="load", timeout=int(self.cfg.get("nav_timeout_ms", 30000)))
            launcher = page.locator(selector).first
            await launcher.wait_for(state="visible", timeout=10000)
            await launcher.click(timeout=5000)
            probe["opened"] = True
            await page.wait_for_timeout(2000)
            frame = next((f for f in page.frames if f != page.main_frame and await f.locator("textarea, input[type=text]").count()), None)
            target = frame or page
            box = target.locator("textarea, input[type=text]").first
            await box.fill("What is your return policy?")
            await box.press("Enter")
            started = time.monotonic()
            wait_s = 25
            text_before = await target.locator("body").inner_text()
            answered = False
            while time.monotonic() - started < wait_s:
                await page.wait_for_timeout(1500)
                text_now = await target.locator("body").inner_text()
                if len(text_now) > len(text_before) + 40:
                    answered = True
                    break
            probe["answered"], probe["wait_s"] = answered, wait_s
            if answered:
                probe["response_s"] = round(time.monotonic() - started, 1)
                probe["relevant"] = bool(re.search(r"return|refund|exchange|\d+\s*days", text_now[len(text_before):], re.I))
            log_fn(f"chat probe ({vendor}): opened, answered={answered}")
        except Exception as exc:  # noqa: BLE001
            probe["error"] = type(exc).__name__
            log_fn(f"chat probe ({vendor}) failed: {type(exc).__name__}")

    # ------------------------------------------------------------------ vision LLM (optional, local Ollama)
    async def _vision_rating(self, screenshots: list[str], log_fn: LogFn) -> dict | None:
        v = self.cfg.get("vision_llm", {})
        prompt = ("You are a UX reviewer. Rate this e-commerce home page screenshot from 1 (very poor) to 10 (excellent) "
                  "for visual appeal, clarity, typography and trustworthiness as a first-time shopper would. "
                  "Reply as JSON: {\"score\": <number>, \"summary\": \"<one sentence>\"}")
        images = [base64.b64encode(Path(s).read_bytes()).decode() for s in screenshots[:2] if Path(s).exists()]
        if not images:
            return None
        payload = {"model": v.get("model", "qwen2.5vl:7b"), "prompt": prompt, "images": images, "stream": False, "format": "json"}
        try:
            async with httpx.AsyncClient(timeout=float(v.get("timeout_s", 120))) as client:
                resp = await client.post(f"{v.get('url', 'http://localhost:11434').rstrip('/')}/api/generate", json=payload)
                resp.raise_for_status()
                data = json.loads(resp.json().get("response", "{}"))
                if isinstance(data, dict) and "score" in data:
                    log_fn(f"vision rating: {data.get('score')}/10")
                    return {"score": data.get("score"), "summary": str(data.get("summary", ""))[:200], "model": payload["model"]}
        except Exception as exc:  # noqa: BLE001
            log_fn(f"vision rating unavailable: {type(exc).__name__}")
        return None
