"""Bounded, polite website crawler focused on about/team/contact pages."""
from __future__ import annotations

import asyncio
import heapq
import re
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.config import Settings
from app.models import CrawlPage, CrawlResult, EmailHit
from app.net import HttpClient
from app.pipeline.extractors import PeopleExtractor, emails_from_text, extract_page, pdf_to_text
from app.pipeline.normalizer import extract_domain, registrable_domain

PRIORITY_KEYWORDS = [
    "about", "about-us", "team", "our-team", "staff", "leadership", "contact", "contact-us", "meet-the-team",
    "meet-the-doctor", "doctors", "dentists", "management", "owner", "founder", "people", "who-we-are",
    "our-story", "meet", "agents", "brokers", "providers", "practitioners", "bio", "company",
]
SKIP_EXTENSIONS = (
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico", ".bmp", ".tif", ".mp4", ".mov", ".avi", ".mp3",
    ".wav", ".zip", ".rar", ".7z", ".gz", ".exe", ".dmg", ".css", ".js", ".json", ".xml", ".doc", ".docx",
    ".xls", ".xlsx", ".ppt", ".pptx", ".woff", ".woff2", ".ttf", ".eot", ".ics", ".rss",
)
SKIP_PATH_RE = re.compile(r"/(wp-admin|wp-login|cart|checkout|account|login|signin|register|feed|tag|category|"
                          r"author|page/\d+|search|cdn-cgi|wp-json|xmlrpc)(/|$)", re.I)

LogFn = Callable[[str], None]


def normalize_link(url: str) -> str:
    parts = urlsplit(url)
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, ""))


def link_priority(url: str, anchor: str) -> int:
    """Lower is better. Keyword pages get 0..len(keywords); others 100."""
    path = urlsplit(url).path.lower()
    slug = path.strip("/").split("/")[-1] if path.strip("/") else ""
    haystack = f"{path} {anchor.lower()}"
    for idx, kw in enumerate(PRIORITY_KEYWORDS):
        if slug == kw:
            return idx
    for idx, kw in enumerate(PRIORITY_KEYWORDS):
        if kw.replace("-", " ") in haystack.replace("-", " ").replace("_", " "):
            return len(PRIORITY_KEYWORDS) + idx
    return 100


class WebsiteCrawler:
    def __init__(self, http: HttpClient, settings: Settings, people_extractor: PeopleExtractor):
        self.http = http
        self.settings = settings
        self.people_extractor = people_extractor

    def _same_site(self, url: str, site_domain: str) -> bool:
        host = extract_domain(url)
        return bool(host) and (host == site_domain or host.endswith("." + site_domain)
                               or registrable_domain(host) == registrable_domain(site_domain))

    async def _render(self, url: str) -> str | None:
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            return None
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page(user_agent=self.settings.user_agent)
                await page.goto(url, timeout=int(self.settings.page_timeout * 1000), wait_until="networkidle")
                return await page.content()
            finally:
                await browser.close()

    async def crawl(self, start_url: str, business_name: str = "", default_country: str = "CA",
                    log: LogFn | None = None) -> CrawlResult:
        log = log or (lambda _m: None)
        s = self.settings
        result = CrawlResult(start_url=start_url, domain=extract_domain(start_url))
        queue: list[tuple[int, int, int, str]] = []
        counter = 0
        heapq.heappush(queue, (-1, 0, counter, normalize_link(start_url)))
        visited: set[str] = set()
        pdf_links: list[str] = []
        non_priority_pages = 0
        emails: dict[str, EmailHit] = {}
        socials: dict[str, object] = {}

        while queue and len(result.pages) < s.max_pages_per_domain:
            priority, depth, _, url = heapq.heappop(queue)
            if url in visited:
                continue
            visited.add(url)
            if priority >= 100:
                if non_priority_pages >= s.max_non_priority_pages:
                    continue
                non_priority_pages += 1
            is_home = not result.pages
            try:
                resp = await self.http.get(url, respect_robots=s.respect_robots)
            except PermissionError:
                result.robots_skipped += 1
                log(f"robots.txt disallows {url}")
                if is_home:
                    result.errors.append("homepage disallowed by robots.txt")
                    result.access_blocked = True
                    break
                continue
            except (httpx.HTTPError, OSError) as exc:
                result.errors.append(f"{url}: {type(exc).__name__}")
                if is_home:
                    log(f"Homepage fetch failed: {type(exc).__name__}")
                    break
                continue

            if is_home:
                result.final_url = resp.url
                final_domain = extract_domain(resp.url)
                if final_domain and final_domain != result.domain:
                    log(f"Redirected to {final_domain}")
                    result.domain = final_domain
            final_norm = normalize_link(resp.url)
            if final_norm != url and final_norm in visited:
                continue  # redirect to a page we already processed
            visited.add(final_norm)
            path_name = urlsplit(resp.url).path or "/"
            if resp.status >= 400:
                result.pages.append(CrawlPage(url=resp.url, depth=depth, status=resp.status,
                                              content_type=resp.content_type))
                if is_home:
                    result.errors.append(f"homepage HTTP {resp.status}")
                    if resp.status in (401, 403, 429):
                        result.access_blocked = True
                        log(f"Website refuses automated access (HTTP {resp.status}); not crawling")
                    break
                continue
            if resp.is_pdf:
                pdf_links.append(resp.url)
                continue
            if not resp.is_html:
                continue

            html = resp.text
            if is_home and s.use_playwright and len(re.sub(r"<[^>]+>", "", html).strip()) < 300:
                rendered = await self._render(resp.url)
                if rendered:
                    log("Rendered homepage with Playwright (script-heavy site)")
                    html = rendered

            log(f"Crawling {path_name}")
            page = await asyncio.to_thread(
                extract_page, html, resp.url, people_extractor=self.people_extractor, business_name=business_name,
                default_country=default_country, is_homepage=is_home, status=resp.status, elapsed_ms=resp.elapsed_ms,
            )
            result.pages.append(CrawlPage(url=resp.url, depth=depth, status=resp.status,
                                          content_type=resp.content_type, title=page.title, text_chars=len(page.text)))
            if page.homepage:
                result.homepage = page.homepage
            for hit in page.emails:
                emails.setdefault(hit.email, hit)
            for phone in page.phones:
                if phone not in result.phones:
                    result.phones.append(phone)
            for social in page.socials:
                socials.setdefault(social.url, social)
            result.people.extend(page.people)
            for org in page.org_names:
                if org not in result.org_names:
                    result.org_names.append(org)

            if depth >= s.max_depth:
                continue
            for link, anchor in page.links:
                if not link.lower().startswith(("http://", "https://")) or not self._same_site(link, result.domain):
                    continue
                norm = normalize_link(link)
                path = urlsplit(norm).path.lower()
                if path.endswith(".pdf"):
                    if norm not in pdf_links and link_priority(norm, anchor) < 100:
                        pdf_links.append(norm)
                    continue
                if norm in visited or path.endswith(SKIP_EXTENSIONS) or SKIP_PATH_RE.search(path):
                    continue
                counter += 1
                heapq.heappush(queue, (link_priority(norm, anchor), depth + 1, counter, norm))

        for pdf_url in pdf_links[: s.max_pdfs_per_domain]:
            try:
                resp = await self.http.get(pdf_url, respect_robots=s.respect_robots, max_bytes=s.max_pdf_bytes)
            except (PermissionError, httpx.HTTPError, OSError):
                continue
            if resp.status >= 400 or not resp.is_pdf:
                continue
            log(f"Reading PDF {urlsplit(pdf_url).path}")
            text = await asyncio.to_thread(pdf_to_text, resp.content)
            for hit in emails_from_text(text, pdf_url, "pdf"):
                emails.setdefault(hit.email, hit)
            result.people.extend(self.people_extractor.extract(text, pdf_url, "pdf", business_name))

        result.emails = list(emails.values())
        result.socials = list(socials.values())  # type: ignore[arg-type]
        return result
