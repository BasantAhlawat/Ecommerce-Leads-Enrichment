"""Website audit for "Reasons of Outreach"."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from app.config import Settings
from app.models import AuditReport, SiteSnapshot
from app.net import HttpClient
from app.pipeline.audit.images import analyze_images, check_links
from app.pipeline.audit.report import build_report, compose_reasons

log = logging.getLogger("audit")
LogFn = Callable[[str], None]

__all__ = ["AuditRunner", "build_report", "compose_reasons"]


class AuditRunner:
    """Runs the async data collection (images, link sample, browser) and then the static checks."""

    def __init__(self, http: HttpClient, settings: Settings, cfg: dict[str, Any], browser=None):  # noqa: ANN001
        self.http = http
        self.settings = settings
        self.cfg = cfg
        self.browser = browser  # BrowserAuditor | None
        self.sampling = cfg.get("sampling", {})

    async def run(self, snap: SiteSnapshot, *, job_id: int = 0, row_index: int = 0, log_fn: LogFn | None = None,
                  profile=None) -> AuditReport:  # noqa: ANN001 - BusinessProfile | None
        log_fn = log_fn or (lambda _m: None)
        if snap.classification and snap.classification.source == "unavailable":
            why = snap.classification.explanation
            return AuditReport(domain=snap.domain, platform=snap.platform.name,
                               reasons_text=f"Not assessed: {why}", skipped=[why])
        if snap.access_blocked or not snap.page("home"):
            return build_report(snap, self.cfg, profile=profile)
        sig = self.cfg.get("signatures", {})
        checks = self.cfg.get("checks", {})
        need_images = any(checks.get(k, True) for k in ("trust.low_image_quality", "trust.stock_images",
                                                        "trust.ai_image_metadata", "product_quality.low_res_images"))
        tasks: dict[str, asyncio.Task] = {}
        if need_images and snap.catalog.products:
            tasks["images"] = asyncio.create_task(analyze_images(self.http, snap, sig,
                                                                 limit=int(self.sampling.get("image_samples", 8))))
        if checks.get("seo.broken_links", True) and snap.internal_links:
            tasks["links"] = asyncio.create_task(check_links(self.http, snap,
                                                             sample=int(self.sampling.get("link_check_sample", 20)),
                                                             interval=float(self.sampling.get("link_check_interval", 0.5))))
        if self.browser is not None and self.cfg.get("browser", {}).get("enabled", True):
            tasks["browser"] = asyncio.create_task(self.browser.audit(snap, job_id=job_id, row_index=row_index, log_fn=log_fn))

        results: dict[str, Any] = {}
        for name, task in tasks.items():
            try:
                results[name] = await task
            except Exception as exc:  # noqa: BLE001
                log_fn(f"{name} collection failed: {type(exc).__name__}: {str(exc)[:120]}")
                log.debug("%s failed", name, exc_info=True)
        images = results.get("images") or []
        if images:
            ok = [i for i in images if not i.error]
            log_fn(f"Analysed {len(ok)}/{len(images)} product images")
        report = build_report(snap, self.cfg, browser=results.get("browser") or [], images=images,
                              broken_links=results.get("links") or (0, 0), profile=profile)
        if self.browser is not None and self.browser.available is False:
            report.skipped.append("browser checks: Playwright/Chromium not installed")
        return report
