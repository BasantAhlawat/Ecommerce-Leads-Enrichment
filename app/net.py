"""Polite async HTTP client: per-host throttling, robots.txt, size limits."""
from __future__ import annotations

import asyncio
import ssl
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from app.config import Settings

ROBOTS_AGENT = "LeadEnrichmentEngine"


@dataclass
class FetchResponse:
    url: str
    status: int
    content_type: str
    content: bytes
    elapsed_ms: int
    encoding: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.content.decode(self.encoding or "utf-8", errors="replace")

    @property
    def is_html(self) -> bool:
        ct = self.content_type.lower()
        return "html" in ct or (not ct and self.content[:200].lstrip().lower().startswith((b"<!doctype", b"<html")))

    @property
    def is_pdf(self) -> bool:
        return "pdf" in self.content_type.lower() or self.content[:5] == b"%PDF-"


def _ssl_verify(settings: Settings):
    if not settings.use_system_ca:
        return True
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        return True


class HttpClient:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        kwargs = {}
        if transport is not None:
            kwargs["transport"] = transport
        else:
            kwargs["verify"] = _ssl_verify(settings)
        self.client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(settings.page_timeout, connect=min(settings.page_timeout, 10.0)),
            headers={
                "User-Agent": settings.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.8",
            },
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=10),
            **kwargs,
        )
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._host_last: dict[str, float] = {}
        self._robots: dict[str, RobotFileParser | None] = {}
        self._robots_locks: dict[str, asyncio.Lock] = {}

    async def aclose(self) -> None:
        await self.client.aclose()

    async def throttle(self, host: str, min_interval: float) -> None:
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            wait = self._host_last.get(host, 0.0) + min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._host_last[host] = time.monotonic()

    async def _load_robots(self, scheme: str, host: str) -> RobotFileParser | None:
        key = f"{scheme}://{host}"
        if key in self._robots:
            return self._robots[key]
        lock = self._robots_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key in self._robots:
                return self._robots[key]
            parser: RobotFileParser | None = None
            try:
                await self.throttle(host, self.settings.per_domain_min_interval)
                resp = await self.client.get(f"{key}/robots.txt")
                if resp.status_code >= 500:
                    parser = RobotFileParser()
                    parser.disallow_all = True  # RFC 9309: server error => assume full disallow
                elif resp.status_code < 400:
                    parser = RobotFileParser()
                    parser.parse(resp.text.splitlines())
            except httpx.HTTPError:
                parser = None
            self._robots[key] = parser
            return parser

    async def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        parser = await self._load_robots(parts.scheme, parts.netloc)
        if parser is None:
            return True
        return parser.can_fetch(ROBOTS_AGENT, url)

    async def get(
        self,
        url: str,
        *,
        min_interval: float | None = None,
        max_bytes: int | None = None,
        respect_robots: bool = False,
        params: dict | None = None,
        headers: dict | None = None,
        method: str = "GET",
        data: dict | None = None,
        content: bytes | None = None,
    ) -> FetchResponse:
        """Fetch a URL. Raises httpx.HTTPError on network failure and PermissionError on robots block."""
        if respect_robots and not await self.allowed(url):
            raise PermissionError(f"robots.txt disallows {url}")
        host = urlsplit(url).netloc
        await self.throttle(host, self.settings.per_domain_min_interval if min_interval is None else min_interval)
        limit = max_bytes or self.settings.max_page_bytes
        started = time.monotonic()
        async with self.client.stream(method, url, params=params, headers=headers, data=data,
                                      content=content) as resp:
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.aiter_bytes():
                chunks.append(chunk)
                size += len(chunk)
                if size >= limit:
                    break
            return FetchResponse(
                url=str(resp.url),
                status=resp.status_code,
                content_type=resp.headers.get("content-type", ""),
                content=b"".join(chunks)[:limit],
                elapsed_ms=int((time.monotonic() - started) * 1000),
                encoding=resp.charset_encoding,
                headers={k.lower(): v for k, v in resp.headers.items()},
            )
