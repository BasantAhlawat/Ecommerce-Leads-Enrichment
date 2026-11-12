"""03 Website performance: server speed (static) + web vitals / click timing / image loading (browser)."""
from __future__ import annotations

import re

from bs4 import BeautifulSoup

from app.models import AuditFinding
from app.pipeline.audit.base import AuditContext

CAT = "performance"


def _ms(v: int | None) -> str:
    return f"{v / 1000:.1f}s" if v is not None else "n/a"


def run(ctx: AuditContext) -> list[AuditFinding]:
    out: list[AuditFinding] = []
    home = ctx.page("home")
    mobile = ctx.metrics("mobile")
    desktop = ctx.metrics("desktop")
    primary = mobile or desktop

    # ---- static: server response time of the HTML documents
    if ctx.enabled("performance.slow_server") and home:
        html_pages = [p for p in ctx.snap.pages if p.status and p.status < 400 and p.html]
        slow = [p for p in html_pages if p.elapsed_ms > ctx.th("slow_html_fetch_ms", 3000)]
        ttfb = primary.ttfb_ms if primary and primary.ttfb_ms is not None else None
        if ttfb is not None and ttfb > ctx.th("very_slow_ttfb_ms", 2500):
            out.append(ctx.finding(CAT, "slow_server", f"very slow server response (TTFB {_ms(ttfb)})", 3, home.url))
        elif ttfb is not None and ttfb > ctx.th("slow_ttfb_ms", 1200):
            out.append(ctx.finding(CAT, "slow_server", f"slow server response (TTFB {_ms(ttfb)})", 2, home.url))
        elif ttfb is None and home.elapsed_ms > ctx.th("slow_html_fetch_ms", 3000):
            out.append(ctx.finding(CAT, "slow_server", f"home page HTML took {_ms(home.elapsed_ms)} to download", 2, home.url))
        elif len(slow) >= 2:
            out.append(ctx.finding(CAT, "slow_server", f"{len(slow)} pages took over {_ms(int(ctx.th('slow_html_fetch_ms', 3000)))}",
                                   1, slow[0].url))

    # ---- browser: web vitals
    if primary is None:
        for check in ("slow_lcp", "layout_shift", "slow_click_navigation", "console_errors", "long_tasks"):
            if ctx.enabled(f"performance.{check}"):
                ctx.skip(f"performance.{check}", "browser audit not available")
    else:
        if ctx.enabled("performance.slow_lcp") and primary.lcp_ms is not None:
            lcp = primary.lcp_ms
            if lcp > ctx.th("lcp_poor_ms", 4000):
                out.append(ctx.finding(CAT, "slow_lcp", f"slow {primary.profile} page load (LCP {_ms(lcp)}, load {_ms(primary.load_ms)})",
                                       3, primary.url))
            elif lcp > ctx.th("lcp_needs_improvement_ms", 2500):
                out.append(ctx.finding(CAT, "slow_lcp", f"{primary.profile} page load needs improvement (LCP {_ms(lcp)})", 2,
                                       primary.url))
            else:
                out.append(ctx.finding(CAT, "lcp_ok", f"fast {primary.profile} load (LCP {_ms(lcp)})", 1, "", positive=True))
        if ctx.enabled("performance.layout_shift") and primary.cls is not None:
            if primary.cls > ctx.th("cls_poor", 0.25):
                out.append(ctx.finding(CAT, "layout_shift", f"heavy layout shifts while loading (CLS {primary.cls:.2f})", 3,
                                       primary.url))
            elif primary.cls > ctx.th("cls_needs_improvement", 0.10):
                out.append(ctx.finding(CAT, "layout_shift", f"noticeable layout shifts (CLS {primary.cls:.2f})", 2,
                                       primary.url))
        if ctx.enabled("performance.long_tasks"):
            if primary.tbt_ms is not None and primary.tbt_ms > ctx.th("tbt_poor_ms", 600):
                out.append(ctx.finding(CAT, "long_tasks", f"page freezes on heavy JavaScript (blocking time {_ms(primary.tbt_ms)})",
                                       2, primary.url))
            elif primary.long_tasks is not None and primary.long_tasks > ctx.th("long_tasks_poor", 8):
                out.append(ctx.finding(CAT, "long_tasks", f"{primary.long_tasks} long JavaScript tasks block interaction", 1,
                                       primary.url))
        if ctx.enabled("performance.console_errors"):
            errs = (primary.console_errors or 0)
            failed = (primary.failed_requests or 0)
            if errs >= 5 or failed >= 5:
                out.append(ctx.finding(CAT, "console_errors",
                                       f"broken interactions likely: {errs} JavaScript errors, {failed} failed requests", 2,
                                       primary.url))
        if ctx.enabled("performance.slow_click_navigation"):
            clicks = [c for m in ctx.browser for c in m.clicks]
            failed_clicks = [c for c in clicks if not c.ok]
            slow = [c for c in clicks if c.ok and c.elapsed_ms > ctx.th("click_nav_slow_ms", 3000)]
            very_slow = [c for c in slow if c.elapsed_ms > ctx.th("click_nav_very_slow_ms", 6000)]
            if very_slow:
                c = very_slow[0]
                out.append(ctx.finding(CAT, "slow_click_navigation",
                                       f"clicking '{c.label}' took {_ms(c.elapsed_ms)} to show the next page", 3, c.from_url))
            elif slow:
                c = slow[0]
                out.append(ctx.finding(CAT, "slow_click_navigation",
                                       f"clicking '{c.label}' took {_ms(c.elapsed_ms)} to show the next page", 2, c.from_url))
            if failed_clicks and len(failed_clicks) >= 2:
                out.append(ctx.finding(CAT, "slow_click_navigation",
                                       f"{len(failed_clicks)} of {len(clicks)} test clicks did not lead anywhere "
                                       f"({failed_clicks[0].label}: {failed_clicks[0].error})", 2, failed_clicks[0].from_url))

    # ---- images (browser when available, else static)
    if ctx.enabled("performance.heavy_images"):
        if primary and primary.image_bytes is not None:
            mb = primary.image_bytes / 1_000_000
            if mb > ctx.th("image_total_mb_poor", 2.5):
                out.append(ctx.finding(CAT, "heavy_images",
                                       f"{mb:.1f} MB of images on the {primary.profile} home page"
                                       + (f", slowest took {_ms(primary.slowest_image_ms)}" if primary.slowest_image_ms else ""),
                                       2 if mb < 2 * ctx.th("image_total_mb_poor", 2.5) else 3, primary.url))
            elif primary.slowest_image_ms and primary.slowest_image_ms > ctx.th("image_load_poor_ms", 3000):
                out.append(ctx.finding(CAT, "heavy_images", f"slowest image took {_ms(primary.slowest_image_ms)} to load", 1,
                                       primary.url))
        else:
            big = [i for i in ctx.images if i.bytes > ctx.th("single_image_kb_poor", 500) * 1000]
            if big and len(big) >= max(2, len(ctx.images) // 3):
                out.append(ctx.finding(CAT, "heavy_images",
                                       f"{len(big)} oversized product images (>{int(ctx.th('single_image_kb_poor', 500))} KB)",
                                       2, big[0].url))
    if home:
        soup: BeautifulSoup = ctx.soup(home)
        imgs = soup.find_all("img")
        if imgs:
            if ctx.enabled("performance.images_without_dimensions"):
                nodim = [i for i in imgs if not (i.get("width") and i.get("height")) and "style" not in i.attrs]
                if len(nodim) / len(imgs) > 0.5 and len(nodim) >= 4:
                    out.append(ctx.finding(CAT, "images_without_dimensions",
                                           f"{len(nodim)}/{len(imgs)} images have no width/height (causes layout shifts)",
                                           1, home.url))
            if ctx.enabled("performance.no_lazy_loading"):
                lazy = [i for i in imgs if (i.get("loading") or "").lower() == "lazy" or i.get("data-src") or i.get("data-srcset")]
                if len(imgs) >= 12 and not lazy:
                    out.append(ctx.finding(CAT, "no_lazy_loading", f"{len(imgs)} images load eagerly (no lazy loading)",
                                           1, home.url))
    return out
