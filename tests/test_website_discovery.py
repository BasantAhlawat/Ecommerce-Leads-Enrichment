import asyncio
import base64

import httpx

from app.models import Business, SearchResult
from app.net import HttpClient
from app.pipeline.normalizer import normalize_business
from app.pipeline.website_discovery import WebsiteDiscovery, name_domain_similarity, score_search_result
from app.search import BingHtml, DuckDuckGoHtml

BUSINESS = normalize_business({"name": "ABC Dental", "city": "Toronto", "phone": "416-555-1234",
                               "address": "123 King St W, Toronto, ON"}, 0)


def test_name_domain_similarity():
    assert name_domain_similarity("ABC Dental", "abcdental.ca") > 0.9
    assert name_domain_similarity("ABC Dental", "abc-dental-toronto.com") > 0.6
    assert name_domain_similarity("ABC Dental", "smilecentre.ca") < 0.5


def test_directories_never_official():
    for url in ["https://www.yelp.ca/biz/abc-dental-toronto", "https://www.facebook.com/abcdental",
                "https://www.yellowpages.ca/bus/Ontario/Toronto/ABC-Dental/1.html", "https://www.google.com/maps/x"]:
        score, _ = score_search_result(BUSINESS, SearchResult(url=url, title="ABC Dental Toronto", snippet="416-555-1234"))
        assert score == 0.0, url


def test_official_scores_higher_than_lookalike():
    official, _ = score_search_result(BUSINESS, SearchResult(url="https://abcdental.ca/", title="ABC Dental | Toronto",
                                                             snippet="Call 416-555-1234. 123 King St W"))
    other, _ = score_search_result(BUSINESS, SearchResult(url="https://bestdentists.com/top-10-toronto/list",
                                                          title="Top 10 dentists", snippet="Toronto"))
    assert official > 0.75 > other


def test_ddg_and_bing_parsers():
    ddg_html = """<div class="result results_links"><h2 class="result__title">
      <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fabcdental.ca%2F&amp;rut=x">ABC Dental</a></h2>
      <a class="result__snippet">Toronto dentist (416) 555-1234</a></div>
      <div class="result result--ad"><a class="result__a" href="https://ad.example/">Ad</a></div>"""
    r = DuckDuckGoHtml.parse(ddg_html, "q")
    assert len(r) == 1 and r[0].url == "https://abcdental.ca/" and "555-1234" in r[0].snippet

    encoded = base64.urlsafe_b64encode(b"https://abcdental.ca/").decode().rstrip("=")
    bing_html = f"""<ol><li class="b_algo"><h2><a href="https://www.bing.com/ck/a?!&amp;&amp;p=x&amp;u=a1{encoded}&amp;ntb=1">
      ABC Dental</a></h2><div class="b_caption"><p>Toronto dentist</p></div></li></ol>"""
    r = BingHtml.parse(bing_html, "q")
    assert r[0].url == "https://abcdental.ca/" and r[0].snippet == "Toronto dentist"


class FakeSearch:
    def __init__(self, results):
        self.results = results
        self.engines = [type("E", (), {"name": "fake"})()]
        self.available = True

    async def search_engines(self, query, max_results=10, limit=2):
        yield "fake", self.results

    async def search(self, query, max_results=10, skip=None):
        return [] if skip else self.results


def test_discover_uses_search_and_homepage_verification(settings):
    results = [
        SearchResult(url="https://www.yelp.ca/biz/abc-dental", title="ABC Dental - Yelp", snippet="", engine="fake"),
        SearchResult(url="https://www.facebook.com/abcdentalto", title="ABC Dental | Facebook", snippet="", engine="fake"),
        SearchResult(url="https://abcdental.ca/services", title="ABC Dental Toronto", snippet="Family dentist",
                     engine="fake"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, html="<title>ABC Dental</title><p>Call 416-555-1234, 123 King St W</p>")

    async def run():
        http = HttpClient(settings, transport=httpx.MockTransport(handler))
        try:
            return await WebsiteDiscovery(http, FakeSearch(results)).discover(BUSINESS)
        finally:
            await http.aclose()

    found = asyncio.run(run())
    assert found.domain == "abcdental.ca" and found.method == "search"
    assert found.url == "https://abcdental.ca/"
    assert any(s.platform == "facebook" for s in found.socials)
    assert found.evidence and found.evidence[0].source_type == "search"


def test_listing_site_with_business_phone_is_rejected(settings):
    results = [SearchResult(url="https://www.localfinder.net/toronto/abc-dental-123", title="ABC Dental - Toronto",
                            snippet="ABC Dental, 123 King St W, Toronto. Call 416-555-1234", engine="fake")]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, html="<title>Some Listings</title><p>Find local businesses</p>")

    async def run():
        http = HttpClient(settings, transport=httpx.MockTransport(handler))
        try:
            return await WebsiteDiscovery(http, FakeSearch(results)).discover(BUSINESS)
        finally:
            await http.aclose()

    found = asyncio.run(run())
    assert found.url is None and found.candidates  # scored, but not accepted


def test_input_website_used_directly(settings):
    b = Business(**{**BUSINESS.model_dump(), "website": "https://abc.ca/", "domain": "abc.ca"})
    found = asyncio.run(WebsiteDiscovery(None, None).discover(b))
    assert found.method == "input" and found.domain == "abc.ca"
