"""Free public search providers with fallback, throttling and CAPTCHA/block detection.

Blocks are never bypassed: a blocked engine is put on cooldown and the next engine is tried.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from urllib.parse import parse_qs, urlsplit

import httpx
from bs4 import BeautifulSoup

from app.config import Settings
from app.models import SearchResult
from app.net import HttpClient

log = logging.getLogger(__name__)


class SearchBlocked(Exception):
    pass


class SearchEngine(ABC):
    name: str = "base"

    def __init__(self, http: HttpClient, settings: Settings):
        self.http = http
        self.settings = settings

    @abstractmethod
    async def search(self, query: str, max_results: int = 10) -> list[SearchResult]: ...


class DuckDuckGoHtml(SearchEngine):
    name = "duckduckgo"
    URL = "https://html.duckduckgo.com/html/"

    async def search(self, query: str, max_results: int = 10) -> list[SearchResult]:
        resp = await self.http.get(self.URL, method="POST", data={"q": query, "kl": "wt-wt"},
                                   min_interval=self.settings.search_min_interval)
        if resp.status in (202, 403, 429) or "anomaly" in resp.text[:20000].lower():
            raise SearchBlocked(f"duckduckgo status {resp.status}")
        return self.parse(resp.text, query)[:max_results]

    @staticmethod
    def parse(html: str, query: str = "") -> list[SearchResult]:
        soup = BeautifulSoup(html, "lxml")
        out: list[SearchResult] = []
        for div in soup.select("div.result"):
            if "result--ad" in (div.get("class") or []):
                continue
            a = div.select_one("a.result__a")
            if not a or not a.get("href"):
                continue
            href = a["href"]
            if "uddg=" in href:
                href = parse_qs(urlsplit(href).query).get("uddg", [href])[0]
            if href.startswith("//"):
                href = "https:" + href
            if "duckduckgo.com/y.js" in href:
                continue
            snippet = div.select_one(".result__snippet")
            out.append(SearchResult(url=href, title=a.get_text(" ", strip=True),
                                    snippet=snippet.get_text(" ", strip=True) if snippet else "",
                                    engine="duckduckgo", query=query))
        return out


class BingHtml(SearchEngine):
    name = "bing"
    URL = "https://www.bing.com/search"

    async def search(self, query: str, max_results: int = 10) -> list[SearchResult]:
        resp = await self.http.get(self.URL, params={"q": query},
                                   min_interval=self.settings.search_min_interval)
        lower = resp.text[:30000].lower()
        if resp.status in (403, 429) or "/captcha" in resp.url.lower() or "captcha" in lower and "b_algo" not in lower:
            raise SearchBlocked(f"bing status {resp.status}")
        return self.parse(resp.text, query)[:max_results]

    @staticmethod
    def decode_href(href: str) -> str:
        if "bing.com/ck/a" in href:
            u = parse_qs(urlsplit(href).query).get("u", [""])[0]
            if u.startswith("a1"):
                raw = u[2:]
                try:
                    return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace")
                except (ValueError, UnicodeDecodeError):
                    return href
        return href

    @classmethod
    def parse(cls, html: str, query: str = "") -> list[SearchResult]:
        soup = BeautifulSoup(html, "lxml")
        out: list[SearchResult] = []
        for li in soup.select("li.b_algo"):
            a = li.select_one("h2 a")
            if not a or not a.get("href"):
                continue
            snippet = li.select_one(".b_caption p") or li.select_one(".b_lineclamp2, .b_lineclamp3, .b_lineclamp4")
            out.append(SearchResult(url=cls.decode_href(a["href"]), title=a.get_text(" ", strip=True),
                                    snippet=snippet.get_text(" ", strip=True) if snippet else "",
                                    engine="bing", query=query))
        return out


class SearxngEngine(SearchEngine):
    """Self-hosted SearXNG instance (JSON format must be enabled)."""

    name = "searxng"

    async def search(self, query: str, max_results: int = 10) -> list[SearchResult]:
        base = self.settings.searxng_url.rstrip("/")
        resp = await self.http.get(f"{base}/search", params={"q": query, "format": "json"},
                                   headers={"Accept": "application/json"}, min_interval=1.0)
        if resp.status == 429:
            raise SearchBlocked("searxng rate limited")
        if resp.status >= 400:
            return []
        data = json.loads(resp.text or "{}")
        return [SearchResult(url=r.get("url", ""), title=r.get("title", ""), snippet=r.get("content", ""),
                             engine="searxng", query=query)
                for r in data.get("results", [])[:max_results] if r.get("url")]


ENGINE_TYPES: dict[str, type[SearchEngine]] = {
    "duckduckgo": DuckDuckGoHtml,
    "bing": BingHtml,
    "searxng": SearxngEngine,
}


class SearchService:
    """Tries engines in order, with cooldown on blocks and an in-memory result cache."""

    def __init__(self, engines: list[SearchEngine], settings: Settings):
        self.engines = engines
        self.settings = settings
        self._sem = asyncio.Semaphore(max(1, settings.search_concurrency))
        self._cooldown: dict[str, float] = {}
        self._cache: OrderedDict[tuple[str, str], list[SearchResult]] = OrderedDict()

    @classmethod
    def from_settings(cls, http: HttpClient, settings: Settings) -> "SearchService":
        names = list(settings.search_engine_list)
        if settings.searxng_url and "searxng" not in names:
            names.insert(0, "searxng")
        engines = [ENGINE_TYPES[n](http, settings) for n in names if n in ENGINE_TYPES]
        return cls(engines, settings)

    @property
    def available(self) -> bool:
        return bool(self.engines)

    def _active(self) -> list[SearchEngine]:
        now = time.monotonic()
        return [e for e in self.engines if self._cooldown.get(e.name, 0) <= now]

    async def _run(self, engine: SearchEngine, query: str, max_results: int) -> list[SearchResult] | None:
        key = (engine.name, query)
        if key in self._cache:
            return self._cache[key]
        async with self._sem:
            try:
                results = await engine.search(query, max_results)
            except SearchBlocked as exc:
                self._cooldown[engine.name] = time.monotonic() + self.settings.search_block_cooldown
                log.warning("Search engine %s blocked/limited (%s); cooling down", engine.name, exc)
                return None
            except (httpx.HTTPError, OSError, ValueError) as exc:
                log.warning("Search engine %s failed: %s", engine.name, type(exc).__name__)
                return None
        self._cache[key] = results
        if len(self._cache) > 2000:
            self._cache.popitem(last=False)
        return results

    async def search(self, query: str, max_results: int = 10, skip: set[str] | None = None) -> list[SearchResult]:
        """First engine that answers wins."""
        for engine in self._active():
            if skip and engine.name in skip:
                continue
            results = await self._run(engine, query, max_results)
            if results is not None:
                return results
        return []

    async def search_engines(self, query: str, max_results: int = 10, limit: int = 2):
        """Yield (engine_name, results) from up to `limit` engines, for callers that want cross-checks."""
        used = 0
        for engine in self._active():
            if used >= limit:
                break
            results = await self._run(engine, query, max_results)
            if results is None:
                continue
            used += 1
            yield engine.name, results
