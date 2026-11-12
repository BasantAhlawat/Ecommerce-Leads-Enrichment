"""Shared context/helpers for the audit checks."""
from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup

from app.models import AuditFinding, BrowserMetrics, ImageAnalysis, PageSnapshot, SiteSnapshot

WORD_RE = re.compile(r"[A-Za-z0-9']+")


class AuditContext:
    def __init__(self, snap: SiteSnapshot, cfg: dict[str, Any], *, browser: list[BrowserMetrics] | None = None,
                 images: list[ImageAnalysis] | None = None, broken_links: tuple[int, int] = (0, 0)):
        self.snap = snap
        self.cfg = cfg
        self.t: dict[str, Any] = cfg.get("thresholds", {})
        self.sig: dict[str, Any] = cfg.get("signatures", {})
        self.checks: dict[str, bool] = cfg.get("checks", {})
        self.browser = browser or []
        self.images = images or []
        self.broken_links = broken_links
        self.skipped: list[str] = []
        self._soups: dict[str, BeautifulSoup] = {}
        self._low_all: str | None = None

    # ------------------------------------------------------------------ config
    def enabled(self, check: str) -> bool:
        return bool(self.checks.get(check, True))

    def th(self, key: str, default: float) -> float:
        return float(self.t.get(key, default))

    # ------------------------------------------------------------------ pages
    def page(self, key: str) -> PageSnapshot | None:
        return self.snap.page(key)

    def pages(self, key: str) -> list[PageSnapshot]:
        return self.snap.pages_of(key)

    def soup(self, page: PageSnapshot) -> BeautifulSoup:
        if page.url not in self._soups:
            self._soups[page.url] = BeautifulSoup(page.html or "", "lxml")
        return self._soups[page.url]

    def text(self, page: PageSnapshot | None) -> str:
        if page is None:
            return ""
        return self.soup(page).get_text(" ", strip=True)

    @property
    def low_all(self) -> str:
        if self._low_all is None:
            self._low_all = self.snap.all_html().lower()
        return self._low_all

    def low(self, page: PageSnapshot | None) -> str:
        return (page.html if page else "").lower()

    def metrics(self, profile: str = "mobile") -> BrowserMetrics | None:
        return next((m for m in self.browser if m.profile == profile and m.ok), None)

    # ------------------------------------------------------------------ fingerprints
    def vendors(self, key: str, haystack: str | None = None) -> list[str]:
        """Names of vendors from signatures[key] whose patterns appear in the html."""
        hay = haystack if haystack is not None else self.low_all
        entries = self.sig.get(key, {})
        found: list[str] = []
        if isinstance(entries, dict):
            for name, spec in entries.items():
                patterns = spec.get("patterns", []) if isinstance(spec, dict) else spec
                if any(p.lower() in hay for p in patterns):
                    found.append(name)
        return found

    def any_pattern(self, key: str, haystack: str | None = None) -> list[str]:
        """Patterns from signatures[key] (a flat list) that appear in the html."""
        hay = haystack if haystack is not None else self.low_all
        return [p for p in self.sig.get(key, []) if p.lower() in hay]

    # ------------------------------------------------------------------ findings
    @staticmethod
    def finding(category: str, check: str, message: str, severity: int = 2, evidence: str = "",
                positive: bool = False) -> AuditFinding:
        return AuditFinding(category=category, check=check, message=message, severity=severity,
                            evidence=evidence[:300], positive=positive)

    def skip(self, check: str, why: str) -> None:
        self.skipped.append(f"{check}: {why}")


def words(text: str) -> int:
    return len(WORD_RE.findall(text or ""))


def score_from_findings(findings: list[AuditFinding]) -> int:
    """100 minus severity-weighted penalties (major 25, normal 12, minor 6)."""
    penalty = {1: 6, 2: 12, 3: 25}
    score = 100 - sum(penalty.get(f.severity, 12) for f in findings if not f.positive)
    return max(0, min(100, score))
