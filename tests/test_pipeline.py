import asyncio
import io

import httpx
import pandas as pd

from app.db import Repository
from app.net import HttpClient
from app.pipeline.crawler import WebsiteCrawler, link_priority
from app.pipeline.exporter import build_rows, build_workbook, safe_cell, to_csv_bytes
from app.pipeline.extractors import PeopleExtractor
from app.pipeline.input_processor import import_businesses
from app.pipeline.orchestrator import EnrichmentEngine
from app.pipeline.roles import get_role_config
from app.verification import DnsVerifier, MxResult

SITE = {
    "/robots.txt": "User-agent: *\nDisallow: /private\n",
    "/": """<html><head><title>ABC Dental | Toronto Dentist</title>
        <meta name="viewport" content="width=device-width"><link rel="icon" href="/favicon.ico"></head>
        <body><nav><a href="/about-us">About Us</a><a href="/our-team">Our Team</a><a href="/contact">Contact</a>
        <a href="/private/admin">Admin</a><a href="/blog/post-1">Blog</a>
        <a href="https://www.facebook.com/abcdental">Facebook</a><a href="https://instagram.com/abcdental">IG</a></nav>
        <p>Call <a href="tel:4165551234">(416) 555-1234</a></p><footer>&copy; 2019 ABC Dental</footer></body></html>""",
    "/about-us": "<html><body><h1>About</h1><p>Dr. John Smith, DDS - Owner</p>"
                 "<p>Founded by John Smith in 2005, ABC Dental serves Toronto.</p></body></html>",
    "/our-team": "<html><body><div class='card'><h3>Jane Miller</h3><p>Practice Manager</p>"
                 "<p>jane.miller@abcdental.ca</p></div><div><h3>Alex Kim</h3><p>Dental Hygienist</p></div></body></html>",
    "/contact": "<html><body><a href='mailto:info@abcdental.ca'>info@abcdental.ca</a></body></html>",
    "/blog/post-1": "<html><body>Blog</body></html>",
}


def site_handler(request: httpx.Request) -> httpx.Response:
    if request.url.host != "abcdental.ca":
        return httpx.Response(404)
    body = SITE.get(request.url.path)
    if body is None:
        return httpx.Response(404, text="nope")
    ctype = "text/plain" if request.url.path == "/robots.txt" else "text/html; charset=utf-8"
    return httpx.Response(200, text=body, headers={"content-type": ctype})


def test_link_priority():
    assert link_priority("https://a.ca/about-us", "") < link_priority("https://a.ca/blog/x", "")
    assert link_priority("https://a.ca/x", "Meet the Team") < 100


def test_crawler_respects_robots_and_limits(settings):
    async def run():
        http = HttpClient(settings, transport=httpx.MockTransport(site_handler))
        try:
            crawler = WebsiteCrawler(http, settings, PeopleExtractor(get_role_config()))
            return await crawler.crawl("https://abcdental.ca/", "ABC Dental")
        finally:
            await http.aclose()

    result = asyncio.run(run())
    paths = [p.url.split("abcdental.ca")[1] for p in result.pages]
    assert paths[0] == "/"
    assert paths.index("/about-us") < paths.index("/blog/post-1")
    assert "/private/admin" not in paths and result.robots_skipped == 1
    assert {"info@abcdental.ca", "jane.miller@abcdental.ca"} <= {e.email for e in result.emails}
    assert result.homepage and result.homepage.copyright_year == 2019


CSV = (
    "business_name,category,address,city,phone,website,rating,review_count,maps_url,notes\n"
    "ABC Dental,Dentist,123 King St,Toronto,416-555-1234,https://abcdental.ca,4.4,183,https://maps.google.com/?cid=1,=HYPERLINK(\"x\")\n"
    "XYZ Salon,Hair Salon,55 Queen St,Toronto,416-555-9999,,4.7,92,https://maps.google.com/?cid=2,\n"
    "ABC Dental,Dentist,123 King St,Toronto,(416) 555-1234,,4.4,183,,\n"
)


def make_engine(settings, repo):
    http = HttpClient(settings, transport=httpx.MockTransport(site_handler))
    dns = DnsVerifier(settings, resolver=lambda d, t: MxResult("mx_found", [f"mx.{d}"]))
    return EnrichmentEngine(settings, repo, http=http, dns=dns)


def test_end_to_end_pipeline_and_export(settings):
    repo = Repository(settings.database_url)
    imported = import_businesses(CSV.encode(), "leads.csv")
    job = repo.create_job("leads.csv", imported.columns, imported.column_map, imported.rows,
                          imported.businesses, imported.duplicates)

    async def run():
        engine = make_engine(settings, repo)
        try:
            return await engine.run_job(job.id)
        finally:
            await engine.aclose()

    assert asyncio.run(run()) == "completed"
    stats = repo.job_stats(job.id)
    assert stats["businesses"] == 2 and stats["duplicates"] == 1 and stats["completed"] == 2

    rows = {r.business["name"]: r for r in repo.job_businesses(job.id)}
    assert "phone" not in rows["ABC Dental"].fields  # prefilled in the input, so not looked up again
    abc = rows["ABC Dental"].result
    assert abc["decision_maker_name"] == "John Smith"
    assert abc["decision_maker_title"].endswith("Owner")
    assert abc["decision_maker_source"] == "https://abcdental.ca/about-us"
    assert "john.smith@abcdental.ca (first.last, domain_can_receive_email)" in abc["email_candidates"]
    assert abc["email_status"] in ("domain_can_receive_email",)
    assert abc["email"] in ("info@abcdental.ca", "john.smith@abcdental.ca")
    assert abc["facebook_url"] == "https://www.facebook.com/abcdental"
    assert abc["evidence_json"]["person"]["source"] == "https://abcdental.ca/about-us"
    assert isinstance(abc["website_quality_score"], int) and 0 <= abc["lead_quality_score"] <= 100

    xyz = rows["XYZ Salon"].result
    assert xyz["official_website"] == "" and xyz["website_quality_score"] == ""
    assert "no website" in xyz["lead_quality_reasons"] and xyz["lead_quality_score"] >= 50
    assert xyz["decision_maker_name"] == "" and xyz["email"] == ""

    export_rows = [{"original": r.original, "business": r.business, "result": r.result, "emails": r.emails,
                    "people": r.people, "status": r.status, "error": r.error}
                   for r in repo.job_businesses(job.id)]
    df = build_rows(imported.columns, export_rows)
    assert list(df.columns[:len(imported.columns)]) == imported.columns
    assert "lead_quality_score" in df.columns and len(df) == 2
    xlsx = build_workbook("leads.csv", imported.columns, export_rows)
    sheets = pd.read_excel(io.BytesIO(xlsx), sheet_name=None, dtype=str)
    assert list(sheets) == ["Leads", "Emails", "People", "All Data", "Evidence", "Read Me"]
    leads = sheets["Leads"]
    assert leads.loc[0, "Business"] in ("ABC Dental", "XYZ Salon")
    abc_lead = leads[leads["Business"] == "ABC Dental"].iloc[0]
    assert abc_lead["Decision Maker"] == "John Smith" and abc_lead["Best Email"] == abc["email"]
    assert abc_lead["Email Type"] == "Published on website"
    assert "jane.miller@abcdental.ca" in set(sheets["Emails"]["Email"])
    assert "john.smith@abcdental.ca" in set(sheets["Emails"]["Email"])
    assert "John Smith" in set(sheets["People"]["Name"])
    full = sheets["All Data"]
    assert full.loc[0, "notes"].startswith("'=")  # formula injection neutralized
    assert full.loc[0, "phone"] == "416-555-1234"
    assert "evidence_json" not in full.columns
    assert b"business_name" in to_csv_bytes(df)


def test_personalized_opener_is_persisted_and_reused_on_resume(settings, monkeypatch):
    from app.models import Evidence, PersonalizedOpener
    from app.pipeline.opener import OpenerGenerator

    calls = []

    async def generate(generator, snap, log, recipient=None):
        if snap.personalized_opener is None:
            assert recipient is not None and recipient.name == "John Smith"
            calls.append(snap.start_url)
            snap.personalized_opener = PersonalizedOpener(
                text="Your Toronto practice puts its team front and center.", source="ollama", strategy="specific_observation",
                evidence=[Evidence(value="ABC Dental", source="https://abcdental.ca/", source_type="website")])
        return snap.personalized_opener

    monkeypatch.setattr(OpenerGenerator, "generate", generate)
    repo = Repository(settings.database_url)
    imported = import_businesses(CSV.encode(), "leads.csv")
    job = repo.create_job("leads.csv", imported.columns, imported.column_map, imported.rows,
                          imported.businesses, imported.duplicates)

    async def run():
        engine = make_engine(settings, repo)
        try:
            return await engine.run_job(job.id)
        finally:
            await engine.aclose()

    assert asyncio.run(run()) == "completed"
    row = next(row for row in repo.job_businesses(job.id) if row.business["name"] == "ABC Dental")
    assert row.fields["personalized_line"] == "Your Toronto practice puts its team front and center."
    assert row.snapshot["personalized_opener"]["evidence"][0]["source"] == "https://abcdental.ca/"
    repo.update_business(row.id, status="pending", firmographics=None)
    assert asyncio.run(run()) == "completed" and len(calls) == 1


def test_resume_skips_completed_work(settings):
    repo = Repository(settings.database_url)
    imported = import_businesses(CSV.encode(), "leads.csv")
    job = repo.create_job("leads.csv", imported.columns, imported.column_map, imported.rows,
                          imported.businesses, imported.duplicates)
    first, second = repo.pending_business_ids(job.id, settings.max_attempts)
    # Simulate a crash mid-way: first business finished, second was crawling.
    repo.update_business(first, status="completed")
    repo.update_business(second, status="crawling")
    assert repo.pending_business_ids(job.id, settings.max_attempts) == [second]

    async def run():
        engine = make_engine(settings, repo)
        try:
            return await engine.run_job(job.id)
        finally:
            await engine.aclose()

    asyncio.run(run())
    assert repo.get_business(first).result is None  # completed work was not repeated
    assert repo.get_business(second).status == "completed"


def test_rescore_uses_saved_data_only(settings):
    repo = Repository(settings.database_url)
    imported = import_businesses(CSV.encode(), "leads.csv")
    job = repo.create_job("leads.csv", imported.columns, imported.column_map, imported.rows,
                          imported.businesses, imported.duplicates)

    async def run():
        engine = make_engine(settings, repo)
        try:
            await engine.run_job(job.id)
            first = repo.job_businesses(job.id)[0]
            people = first.people
            people[0]["name"] = "Roofing " + people[0]["name"]  # simulate an older, dirtier extraction
            repo.update_business(first.id, people=people)
            engine.http.client._transport = httpx.MockTransport(lambda r: httpx.Response(500))  # no web needed
            return await engine.rescore_job(job.id)
        finally:
            await engine.aclose()

    assert asyncio.run(run()) == 2
    abc = repo.job_businesses(job.id)[0]
    assert abc.result["decision_maker_name"] == "John Smith"
    assert abc.status == "completed" and abc.result["email"]


def test_safe_cell():
    assert safe_cell("=1+1") == "'=1+1"
    assert safe_cell("+1 416-555-1234") == "+1 416-555-1234"
    assert safe_cell("@SUM(A1)") == "'@SUM(A1)"
    assert safe_cell("-2+3+cmd|' /C calc'!A0") == "'-2+3+cmd|' /C calc'!A0"
