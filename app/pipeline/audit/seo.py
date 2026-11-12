"""06 SEO & technical: structured data, duplicate titles, broken links, metadata, headings, alt text, sitemap."""
from __future__ import annotations

import re
from collections import Counter

from app.models import AuditFinding
from app.pipeline.audit.base import AuditContext
from app.pipeline.extractors import _types, parse_jsonld

CAT = "seo"


def run(ctx: AuditContext) -> list[AuditFinding]:
    out: list[AuditFinding] = []
    home = ctx.page("home")
    products = ctx.pages("product")
    html_pages = [p for p in ctx.snap.pages if p.status and p.status < 400 and p.html]
    if not home:
        return out

    if ctx.enabled("seo.no_structured_data"):
        types: set[str] = set()
        for p in [home, *products]:
            for obj in parse_jsonld(ctx.soup(p)):
                types |= _types(obj)
        missing = []
        if products and "product" not in types:
            missing.append("Product")
        if not ({"organization", "onlinestore", "store", "localbusiness", "website", "webSite".lower()} & types):
            missing.append("Organization/WebSite")
        if products and "breadcrumblist" not in types:
            missing.append("BreadcrumbList")
        if not types:
            out.append(ctx.finding(CAT, "no_structured_data", "no structured data (schema.org JSON-LD) at all", 2, home.url))
        elif missing:
            out.append(ctx.finding(CAT, "no_structured_data", "missing structured data: " + ", ".join(missing), 1,
                                   products[0].url if products else home.url))

    if ctx.enabled("seo.duplicate_titles") and len(html_pages) >= 4:
        titles = Counter(p.title.strip().lower() for p in html_pages if p.title.strip())
        dups = {t: n for t, n in titles.items() if n > 1}
        if dups and sum(dups.values()) / len(html_pages) >= ctx.th("duplicate_title_ratio_poor", 0.3):
            t = next(iter(dups))
            out.append(ctx.finding(CAT, "duplicate_titles", f"{sum(dups.values())} of {len(html_pages)} pages share the same "
                                   f"title ('{t[:40]}')", 2, home.url))

    if ctx.enabled("seo.broken_links"):
        broken, checked = ctx.broken_links
        if checked and broken / checked >= ctx.th("broken_link_ratio_poor", 0.1):
            out.append(ctx.finding(CAT, "broken_links", f"{broken} of {checked} sampled internal links are broken", 2, home.url))
        elif checked and broken:
            out.append(ctx.finding(CAT, "broken_links", f"{broken} broken internal link(s) in a sample of {checked}", 1, home.url))

    if ctx.enabled("seo.missing_meta"):
        problems = []
        for p in [home, *products[:2]]:
            soup = ctx.soup(p)
            if not soup.title or not soup.title.get_text(strip=True):
                problems.append("title")
            if soup.find("meta", attrs={"name": re.compile("^description$", re.I)}) is None:
                problems.append("meta description")
            if soup.find("meta", attrs={"property": re.compile("^og:title$", re.I)}) is None:
                problems.append("Open Graph tags")
        if problems:
            c = Counter(problems)
            out.append(ctx.finding(CAT, "missing_meta", "missing " + ", ".join(f"{k} ({n} pages)" if n > 1 else k
                                                                       for k, n in c.items()), 2 if "title" in c else 1, home.url))
    if ctx.enabled("seo.no_canonical"):
        no_canon = [p for p in [home, *products] if ctx.soup(p).find("link", rel=lambda v: v and "canonical" in v) is None]
        if len(no_canon) == len([home, *products]):
            out.append(ctx.finding(CAT, "no_canonical", "no canonical URLs (duplicate-content risk)", 1, home.url))
    if ctx.enabled("seo.missing_h1"):
        no_h1 = [p for p in [home, *products] if ctx.soup(p).find("h1") is None]
        if no_h1:
            out.append(ctx.finding(CAT, "missing_h1", f"{len(no_h1)} page(s) without an H1 heading", 1, no_h1[0].url))
    if ctx.enabled("seo.images_without_alt"):
        imgs = [i for p in [home, *products] for i in ctx.soup(p).find_all("img")]
        if len(imgs) >= 6:
            no_alt = [i for i in imgs if not (i.get("alt") or "").strip()]
            if len(no_alt) / len(imgs) > ctx.th("alt_missing_ratio_poor", 0.3):
                out.append(ctx.finding(CAT, "images_without_alt", f"{len(no_alt)}/{len(imgs)} images lack alt text", 1, home.url))
    if ctx.enabled("seo.no_sitemap") and ctx.snap.has_sitemap is False:
        out.append(ctx.finding(CAT, "no_sitemap", "no XML sitemap" + ("" if ctx.snap.has_robots else " and no robots.txt"), 1,
                               ctx.snap.final_url))
    return out
