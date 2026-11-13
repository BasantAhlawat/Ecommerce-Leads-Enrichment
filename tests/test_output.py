"""Website-only input, field resolution and the incremental output workbook."""
from __future__ import annotations

import asyncio
import io
from pathlib import Path

import openpyxl
import pytest
from unittest.mock import patch

from app.config import load_fields, required_stages
from app.db import Repository
from app.models import AuditReport, Business, CatalogSummary, Firmographics, PageSnapshot, PlatformInfo, SearchResult, SiteSnapshot, SocialProfile
from app.output_writer import OutputWriter
from app.pipeline.fields import resolve_fields, search_missing_socials
from app.pipeline.firmographics import categorize, classify_business_type, estimate_revenue, traffic_and_revenue
from app.pipeline.input_processor import import_businesses

HEADERS = ["Website", "Country", "State", "Category", "Sub Category", "Visitors", "Avg. Ticket Cost", "Revenue",
           "Est Revenue", "Decision Maker Name:Contact Array", "Support Mails", "Social Media Handles", "Resons of Outreach"]


def _xlsx(rows: list[list[str]], headers: list[str] = HEADERS) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(headers)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_prefilled_input_columns_are_detected_per_row():
    from app.pipeline.fields import input_columns, prefilled_fields

    cfg = {"website": {"enabled": True, "label": "Website"}, "business_name": {"enabled": True, "label": "Business Name"},
           "state": {"enabled": True, "label": "State"}, "revenue": {"enabled": True, "label": "Revenue"},
           "phone": {"enabled": False, "label": "Phone Number"}}
    columns = input_columns(["website", "Business Name", "State", "Reported Revenue", "Phone Number"], cfg)
    assert columns == {"website": "website", "business_name": "Business Name", "state": "State"}
    row = {"website": "https://a.com", "Business Name": "Acme", "State": "  "}
    assert prefilled_fields(row, columns) == {"business_name"}


def test_import_website_only_rows():
    data = _xlsx([["ouraring.com"], ["https://www.allbirds.com/"], ["ouraring.com"], [""]])
    imported = import_businesses(data, "leads.xlsx")
    assert [b.domain for b in imported.businesses] == ["ouraring.com", "allbirds.com", "ouraring.com"]
    assert imported.businesses[0].name == "Ouraring" and imported.businesses[1].website == "https://www.allbirds.com/"
    assert imported.duplicates == {2: 0}


def test_import_store_cell_with_domain_line():
    data = _xlsx([["Oura\nouraring.com", "Custom Cart", "$34.3M"]], headers=["Store", "Platform", "Revenue/mo"])
    imported = import_businesses(data, "scraper.xlsx")
    b = imported.businesses[0]
    assert b.name == "Oura" and b.domain == "ouraring.com"


def test_resolve_fields_only_enabled():
    fields = {k: {**v, "enabled": k in ("website", "reasons_of_outreach", "support_mails", "social_handles",
                                         "avg_ticket_cost", "country", "state", "est_revenue")}
              for k, v in load_fields().items()}
    snap = SiteSnapshot(start_url="https://x.com", final_url="https://x.com/", domain="x.com",
                        platform=PlatformInfo(name="shopify", currency="USD"),
                        catalog=CatalogSummary(source="shopify_json", prices=[10, 20, 30], median_price=20.0, mean_price=20.0,
                                               currency="USD"),
                        emails=["support@x.com", "jane@x.com", "info@x.com"],
                        socials=[SocialProfile(platform="instagram", url="https://instagram.com/x", source="s", source_type="website"),
                                 SocialProfile(platform="linkedin_company", url="https://linkedin.com/company/x", source="s", source_type="website")])
    audit = AuditReport(domain="x.com", reasons_text="[Very high] Trust & credibility: no customer reviews")
    firmo = Firmographics(country="US", state="Texas", visitors=100_000)
    estimate_revenue(firmo, 20.0, 0.015, "USD")
    out = resolve_fields(fields, business=Business(row_index=0, name="X", website="https://x.com", domain="x.com"), snap=snap,
                         audit=audit, firmo=firmo, people=[], records=[], crawl_emails=[], socials=[])
    assert out["website"] == "https://x.com" and out["reasons_of_outreach"].startswith("[Very high]")
    assert out["support_mails"] == "support@x.com, jane@x.com, info@x.com"
    assert out["social_handles"] == "https://linkedin.com/company/x, https://instagram.com/x"
    assert out["avg_ticket_cost"] == "20.00 USD" and out["country"] == "United States" and out["state"] == "Texas"
    assert out["est_revenue"] == "$30K/mo (est.)" and "visitors" not in out and "decision_makers" not in out


def test_output_writer_fills_matching_input_columns(tmp_path: Path, settings):
    repo = Repository(settings.database_url)
    data = _xlsx([["good.com"], ["bad.com"]])
    imported = import_businesses(data, "leads.xlsx")
    job = repo.create_job("leads.xlsx", imported.columns, imported.column_map, imported.rows, imported.businesses, {})
    rows = repo.job_businesses(job.id)
    repo.update_business(rows[0].id, status="completed", snapshot={"start_url": "https://good.com/", "personalized_opener": {
                             "source": "ollama", "strategy": "specific_observation", "evidence": [
                                 {"value": "Courses for busy professionals", "source": "https://good.com/about/"}]}},
                         fields={"website": "https://good.com/",
                                                                 "category": "Health & Wellness",
                                                                 "sub_category": "Sports Nutrition",
                                                                 "business_type": "Manufacturer",
                                                                 "reasons_of_outreach": "No significant issues found",
                                                                 "phone": "+14164897663, +16475550123",
                                                                 "personalized_line": "Your focus on busy professionals feels refreshingly practical."},
                         audit={"platform": "shopify", "overall_score": 90, "categories": [
                             {"key": "trust", "label": "Trust & credibility", "priority": "Very high", "score": 88,
                              "findings": [{"check": "no_about_page", "message": "no About page", "evidence": "https://good.com/",
                                            "positive": False, "severity": 1, "category": "trust"}]}], "skipped": []})
    repo.update_business(rows[1].id, status="failed", error="ConnectError")

    out = tmp_path / "leads_output.xlsx"
    fields = {k: {**v, "enabled": True} for k, v in load_fields().items()}
    writer = OutputWriter(repo, job.id, out, fields, min_interval=0)
    writer.mark_dirty()
    assert writer.save() and out.exists()
    wb = openpyxl.load_workbook(out)
    ws = wb["Leads"]
    headers = [c.value for c in ws[1]]
    expected = ["Subcategory" if header == "Sub Category" else header for header in HEADERS]
    assert headers[:13] == expected and headers[13:] == ["Business Name", "Business Type", "E-commerce", "Verified Email", "Verify Email Outcome", "Phone Number", "personalized line", "Email Message", "Important Points of Business", "Enrichment Status"]
    r1 = [c.value for c in ws[2]]
    assert r1[3] == "Health & Wellness" and r1[4] == "Sports Nutrition" and r1[14] == "Manufacturer"
    assert r1[0] == "https://good.com/" and r1[12] == "No significant issues found" and r1[22] == "Done"
    assert r1[16] in (None, "") and r1[17] in (None, "")
    assert r1[18] == "+14164897663, +16475550123" and ws.cell(2, 19).data_type == "s"
    assert r1[19] == "Your focus on busy professionals feels refreshingly practical."
    r2 = [c.value for c in ws[3]]
    assert r2[0] == "bad.com" and r2[22].startswith("Failed: ConnectError")
    audit_rows = list(wb["Audit Details"].iter_rows(min_row=2, values_only=True))
    assert any(row[0] == "https://good.com/" and row[6] == "no About page" for row in audit_rows)
    assert any(row[3] == "Personalized line" and row[7] == "https://good.com/about/" for row in audit_rows)
    # throttled second save is skipped until dirty again
    assert writer.save() is False


def test_business_type_is_not_product_subcategory():
    snap = SiteSnapshot(start_url="https://example.com", pages=[PageSnapshot(key="home", url="https://example.com", status=200,
                                           html='<title>Medical clinic</title><h1>Medical clinic</h1><p>Schedule an appointment</p>')])
    assert categorize(snap, {"Medical": {"Equipment": ["medical"]}}) == ("Medical", "Service Provider")


def test_three_classification_fields_are_independent_and_configurable():
    from app.models import BusinessClassification

    keys = ("category", "sub_category", "business_type")
    disabled = {key: {**load_fields()[key], "enabled": False} for key in keys}
    assert all(not cfg["enabled"] for cfg in disabled.values())
    assert [disabled[key]["label"] for key in keys] == ["Category", "Subcategory", "Business Type"]
    assert required_stages(disabled) == set()
    snap = SiteSnapshot(start_url="https://fuel.com", classification=BusinessClassification(
        category="Health & Wellness", niche="Sports Nutrition", business_types=["Manufacturer", "Distributor"], source="ollama"))
    firmo = Firmographics(category="Health & Wellness", sub_category="Sports Nutrition", business_type="Manufacturer, Distributor")

    def resolve(config, snapshot):
        return resolve_fields(config, business=Business(row_index=0, name="Fuel"), snap=snapshot,
                              audit=None, firmo=firmo, people=[], records=[], crawl_emails=[], socials=[])

    expected = {"category": "Health & Wellness", "sub_category": "Sports Nutrition", "business_type": "Manufacturer, Distributor"}
    enabled = {key: {**value, "enabled": True} for key, value in disabled.items()}
    assert resolve(enabled, snap) == expected
    assert resolve(enabled, None) == expected
    assert resolve(disabled, snap) == {}
    for key in keys:
        assert resolve({key: enabled[key]}, snap) == {key: expected[key]}
        assert required_stages({key: enabled[key]}) == {"snapshot"}


def test_phone_field_combines_sources_and_is_optional():
    cfg = {"phone": {"enabled": True}}

    def resolve(config, business_phone="", snap=None, crawl_phones=None):
        return resolve_fields(config, business=Business(row_index=0, name="Acme", phone=business_phone),
                              snap=snap, audit=None, firmo=None, people=[], records=[], crawl_emails=[],
                              socials=[], crawl_phones=crawl_phones)

    snap = SiteSnapshot(start_url="https://acme.com", phones=["+14164897663"])
    assert resolve(cfg, "+1 (416) 489-7663", snap,
                   ["+1 416 489 7663", "+16475550123", "", "  +16475550123  "])["phone"] == "+14164897663, +16475550123"
    assert required_stages(cfg) == {"crawl"}
    disabled = {"phone": {"enabled": False}}
    assert resolve(disabled) == {} and required_stages(disabled) == set()
    assert resolve(cfg)["phone"] == ""


def test_business_type_manufacturer_distributor_and_unknown():
    snap = SiteSnapshot(start_url="https://example.com", pages=[PageSnapshot(key="about", url="https://example.com/about", status=200,
                                           html='<p>We manufacture equipment and are an authorized distributor.</p>')])
    assert classify_business_type(snap) == "Manufacturer / Producer, Distributor / Wholesaler"
    assert classify_business_type(SiteSnapshot(start_url="https://example.com")) == ""


def test_revenue_search_prefers_reported_over_estimates():
    class Search:
        queries = []

        async def search(self, query, max_results=8):
            self.queries.append(query)
            return [SearchResult(url="https://growjo.com/company/Acme", title="Acme annual revenue",
                                 snippet="Acme estimated annual revenue is $12 million."),
                    SearchResult(url="https://acme.com/investors", title="Acme financial results",
                                 snippet="Acme reported annual revenue of $15,000,000 in 2025.")]

    search = Search()
    found = asyncio.run(traffic_and_revenue(search, "Acme", "acme.com", lambda message: None))
    assert len(search.queries) == 5
    assert "reported_revenue" not in " ".join(search.queries)
    assert found.revenue == "$15.0M/yr (reported, acme.com, 2025)"
    assert found.est_revenue == "$12.0M/yr (est., growjo.com)"
    estimate_revenue(found, 20, 0.015)
    assert found.est_revenue == found.revenue


def test_estimated_search_revenue_precedes_formula_and_rejects_lookalike_host():
    class Search:
        async def search(self, query, max_results=8):
            return [SearchResult(url="https://fakegrowjo.com/company/acme", title="Acme",
                                 snippet="Acme estimated revenue is $99 million."),
                    SearchResult(url="https://growjo.com/company/acme", title="Acme",
                                 snippet="Acme estimated revenue is $2.5 million.")]

    found = asyncio.run(traffic_and_revenue(Search(), "Acme", "acme.com", lambda message: None))
    assert found.revenue == ""
    assert found.est_revenue == "$2.5M (est., growjo.com, period unspecified)"
    found.visitors = 100_000
    estimate_revenue(found, 20, 0.015)
    assert found.est_revenue_source == "https://growjo.com/company/acme"


def test_social_search_only_missing_profiles_with_company_domain_evidence():
    class Search:
        queries = []

        async def search(self, query, max_results=5):
            self.queries.append(query)
            return [SearchResult(url="https://facebook.com/sharer", title="Acme", snippet="acme.com"),
                    SearchResult(url="https://facebook.com/another", title="Acme", snippet="anotheracme.com"),
                    SearchResult(url="https://facebook.com/acme?utm_source=search", title="Acme official", snippet="Visit acme.com")]

    search = Search()
    existing = [SocialProfile(platform="instagram", url="https://instagram.com/acme", source="https://acme.com", source_type="website")]
    cfg = {"enabled": True, "search_missing": True, "search_platforms": ["instagram", "facebook"]}
    profiles = asyncio.run(search_missing_socials(search, "Acme", "acme.com", existing, cfg, lambda message: None))
    assert len(search.queries) == 1 and "facebook.com" in search.queries[0]
    assert [profile.url for profile in profiles] == ["https://facebook.com/acme"]
    firmo = Firmographics(socials=profiles)
    restored = Firmographics.model_validate(firmo.model_dump())
    out = resolve_fields({"social_handles": cfg}, business=Business(row_index=0, name="Acme"), snap=None,
                         audit=None, firmo=restored, people=[], records=[], crawl_emails=[], socials=existing)
    assert out["social_handles"] == "https://facebook.com/acme, https://instagram.com/acme"
    assert required_stages({"social_handles": cfg}) == {"snapshot", "search"}
    assert required_stages({"social_handles": {**cfg, "search_missing": False}}) == {"snapshot"}


def test_business_type_keyword_fallback_uses_fixed_types():
    snap = SiteSnapshot(start_url="https://acme.com", pages=[PageSnapshot(key="home", url="https://acme.com", status=200,
                        html='<script type="application/ld+json">{"@type":"Hospital"}</script><h1>Acme</h1>')])
    assert classify_business_type(snap) == "Service Provider"
    snap.pages[0].html = '<p>Wholesale pricing for bulk orders.</p>'
    assert classify_business_type(snap) == "Distributor / Wholesaler"
    from app.models import ProductSummary

    snap.catalog.products = [ProductSummary(url="https://acme.com/product/a", title="Widget")]
    snap.pages[0].html = '<h1>Our shop</h1><a href="/cart">Cart</a>'
    assert classify_business_type(snap) == "Retailer / Reseller"
    snap.pages[0].html = '<p>Take our online courses for therapists.</p>'
    snap.catalog.products = []
    assert classify_business_type(snap) == "Product Developer / Provider"


@pytest.mark.parametrize("labels, expected", [
    (["Manufacturer / Producer", "retailer / reseller"], ["Manufacturer / Producer", "Retailer / Reseller"]),
    (["Online Course Platform"], ["Product Developer / Provider"]),
    (["Spaceship Maker", "Service Provider"], ["Service Provider"]),
    (["Spaceship Maker"], None),
])
def test_ollama_business_types_limited_to_fixed_list(labels, expected):
    import httpx
    import json
    from app.pipeline.business_types import BUSINESS_TYPES
    from app.pipeline.classification import BusinessClassifier

    snap = SiteSnapshot(start_url="https://acme.com", pages=[PageSnapshot(key="home", url="https://acme.com", status=200,
                        html="<h1>Acme makes and sells chairs</h1>")])
    answer = {"category": "", "business_types": labels, "confidence": 0.9, "explanation": "x",
              "evidence": [{"url": "https://acme.com", "quote": "Acme makes and sells chairs"}]}

    async def post(client, url, **kwargs):
        if url.endswith("/api/show"):
            return httpx.Response(200, request=httpx.Request("POST", url), json={})
        assert json.loads(kwargs["json"]["messages"][1]["content"])["allowed_business_types"] == BUSINESS_TYPES
        return httpx.Response(200, request=httpx.Request("POST", url), json={"message": {"content": json.dumps(answer)}})

    with patch("httpx.AsyncClient.post", post):
        result = asyncio.run(BusinessClassifier({"enabled": True}, {}, {}).classify(snap, lambda m: None))
    if expected is None:
        assert result.source == "unavailable" and "not in the allowed list" in result.explanation
    else:
        assert result.source == "ollama" and result.business_types == expected


def test_ollama_classification_ignores_clinic_testimonials_and_checkpoints_result():
    from app.pipeline.classification import BusinessClassifier, classification_pages

    snap = SiteSnapshot(start_url="https://courses.com", pages=[PageSnapshot(key="home", url="https://courses.com", status=200,
                        html='<h1>Online continuing education courses</h1><div class="testimonials"><span class="quote">Use these in the clinic</span></div>')])
    assert "clinic" not in classification_pages(snap, 9000)[0]["text"]
    answer = {"category": "Digital & Subscriptions", "business_types": ["Product Developer / Provider"], "confidence": 0.95,
              "explanation": "The company sells online courses, not clinical care.",
              "evidence": [{"url": "https://courses.com", "quote": "Online continuing education courses"}]}

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            import json
            return {"message": {"content": json.dumps(answer)}}

    async def post(client, url, **kwargs):
        if url.endswith("/api/show"):
            import httpx
            return httpx.Response(200, request=httpx.Request("POST", url), json={"capabilities": ["completion"]})
        assert url == "http://localhost:11434/api/chat"
        assert kwargs["json"]["stream"] is False
        assert "NOT its customers" in kwargs["json"]["messages"][0]["content"]
        return Response()

    classifier = BusinessClassifier({"enabled": True}, {"Digital & Subscriptions": {}}, {"Clinic": []})
    with patch("httpx.AsyncClient.post", post):
        result = asyncio.run(classifier.classify(snap, lambda message: None))
    assert result.business_types == ["Product Developer / Provider"] and result.source == "ollama"
    restored = SiteSnapshot.model_validate(snap.model_dump())
    assert restored.classification.evidence[0].source == "https://courses.com"
    assert asyncio.run(classifier.classify(restored, lambda message: None)) == result


def test_ollama_failure_abstains_instead_of_keyword_fallback():
    from app.pipeline.classification import BusinessClassifier

    snap = SiteSnapshot(start_url="https://courses.com", pages=[PageSnapshot(key="home", url="https://courses.com", status=200,
                        html='<p>Testimonials mention the clinic.</p>')])
    classifier = BusinessClassifier({"enabled": True, "model": "example:cloud"}, {}, {"Clinic": ["clinic"]})
    result = asyncio.run(classifier.classify(snap, lambda message: None))
    assert result.source == "unavailable" and not result.business_types
    assert "local model" in result.explanation


def test_ollama_unavailable_does_not_produce_ecommerce_outreach():
    from app.models import BusinessClassification
    from app.pipeline.audit import AuditRunner

    snap = SiteSnapshot(start_url="https://courses.com", classification=BusinessClassification(
        source="unavailable", explanation="Ollama timed out"))
    runner = AuditRunner(None, None, {})
    report = asyncio.run(runner.run(snap))
    assert report.reasons_text == "Not assessed: Ollama timed out"
    assert report.categories == [] and report.points == []


def test_ollama_rejects_unsubstantiated_quotes():
    from app.pipeline.classification import BusinessClassifier
    import httpx
    import json

    snap = SiteSnapshot(start_url="https://courses.com", pages=[PageSnapshot(key="home", url="https://courses.com", status=200,
                        html='<h1>Online continuing education courses</h1>')])
    answer = {"category": "Digital & Subscriptions", "business_types": ["Clinic"], "confidence": 0.95,
              "explanation": "Unsupported claim", "evidence": [{"url": "https://courses.com", "quote": "We operate a medical clinic"}]}

    async def post(client, url, **kwargs):
        if url.endswith("/api/show"):
            return httpx.Response(200, request=httpx.Request("POST", url), json={"capabilities": ["completion"]})
        return httpx.Response(200, request=httpx.Request("POST", url), json={"message": {"content": json.dumps(answer)}})

    with patch("httpx.AsyncClient.post", post):
        result = asyncio.run(BusinessClassifier({"enabled": True}, {"Digital & Subscriptions": {}}, {}).classify(
            snap, lambda message: None))
    assert result.source == "unavailable" and not result.business_types
    assert "does not match" in result.explanation


def test_ollama_missing_model_is_reported_before_inference():
    import httpx
    from app.pipeline.classification import BusinessClassifier

    snap = SiteSnapshot(start_url="https://courses.com", pages=[PageSnapshot(key="home", url="https://courses.com", status=200,
                        html='<h1>Online continuing education courses</h1>')])

    async def post(client, url, **kwargs):
        assert url.endswith("/api/show")
        return httpx.Response(404, request=httpx.Request("POST", url), json={"error": "model not found"})

    with patch("httpx.AsyncClient.post", post):
        result = asyncio.run(BusinessClassifier({"enabled": True}, {}, {}).classify(snap, lambda message: None))
    assert result.source == "unavailable" and "cannot load qwen2.5:7b: model not found" in result.explanation


def test_ollama_cloud_requires_opt_in_and_preserves_evidence_validation():
    import httpx
    import json
    from app.pipeline.classification import BusinessClassifier

    cfg = {"enabled": True, "model": "gemma4:31b-cloud", "allow_cloud": True}
    answer = {"category": "Digital & Subscriptions", "business_types": ["Product Developer / Provider"],
              "confidence": 0.95, "explanation": "The company offers online courses.",
              "evidence": [{"url": "https://courses.com", "quote": "Online continuing education courses"}]}

    def snapshot():
        return SiteSnapshot(start_url="https://courses.com", pages=[PageSnapshot(
            key="home", url="https://courses.com", status=200, html="<h1>Online continuing education courses</h1>")])

    async def post(client, url, **kwargs):
        if url.endswith("/api/show"):
            return httpx.Response(200, json={"remote_host": "https://ollama.com", "remote_model": "gemma4:31b"})
        assert kwargs["json"]["model"] == "gemma4:31b-cloud"
        assert "Required JSON schema (no extra fields)" in kwargs["json"]["messages"][0]["content"]
        return httpx.Response(200, request=httpx.Request("POST", url),
                      json={"message": {"content": "```json\n" + json.dumps(answer) + "\n```"}})

    with patch("httpx.AsyncClient.post", post):
        result = asyncio.run(BusinessClassifier(cfg, {"Digital & Subscriptions": {}}, {}).classify(snapshot(), lambda message: None))
        assert result.source == "ollama" and result.model == "gemma4:31b-cloud"
        assert result.business_types == ["Product Developer / Provider"] and len(result.evidence) == 1
        answer["evidence"][0]["quote"] = "We operate a medical clinic"
        invalid = asyncio.run(BusinessClassifier(cfg, {"Digital & Subscriptions": {}}, {}).classify(snapshot(), lambda message: None))
        assert invalid.source == "unavailable" and "does not match" in invalid.explanation
        blocked = asyncio.run(BusinessClassifier({**cfg, "allow_cloud": False, "model": "custom-alias"}, {}, {}).classify(
            snapshot(), lambda message: None))
        assert blocked.source == "unavailable" and "allow_cloud" in blocked.explanation


@pytest.mark.parametrize("problem", ["", "quote", "long", "sentences", "disclosure", "confidence", "provided_disclosure"])
def test_personalized_opener_grounding_limits_and_checkpoint(problem):
    import httpx
    import json
    from app.pipeline.opener import OpenerGenerator

    snap = SiteSnapshot(start_url="https://courses.com", pages=[PageSnapshot(
        key="home", url="https://courses.com", status=200,
        html="<h1>Online continuing education courses for busy professionals</h1>")])
    answer = {"sentences": ["Your focus on continuing education for busy professionals feels refreshingly practical."],
              "strategy": "specific_observation", "confidence": 0.95, "sender_disclosure_used": "",
              "evidence": [{"url": "https://courses.com", "quote": "Online continuing education courses for busy professionals"}]}
    cfg = {"enabled": True}
    if problem == "quote":
        answer["evidence"][0]["quote"] = "We operate a medical clinic"
    elif problem == "long":
        answer["sentences"] = ["A" * 321]
    elif problem == "sentences":
        answer["sentences"] = ["First sentence. Second sentence. Third sentence."]
    elif problem == "disclosure":
        answer["strategy"] = "voluntary_disclosure"
        answer["sender_disclosure_used"] = "I used to run a clinic."
    elif problem == "confidence":
        answer["confidence"] = 0.5
    elif problem == "provided_disclosure":
        cfg["sender_disclosure"] = "I run a small education platform."
        answer["strategy"] = "voluntary_disclosure"
        answer["sender_disclosure_used"] = cfg["sender_disclosure"]
        answer["sentences"].insert(0, cfg["sender_disclosure"])
    calls = []

    async def post(client, url, **kwargs):
        calls.append(url)
        if url.endswith("/api/show"):
            return httpx.Response(200, request=httpx.Request("POST", url), json={})
        if "format" not in kwargs["json"]:
            prompt = kwargs["json"]["messages"][0]["content"]
            assert "Basant, founder of BrivoDigital" in prompt
            assert "Write ONE short, natural opening line" in prompt
            facts = json.loads(kwargs["json"]["messages"][1]["content"])
            assert facts["SENDER_PROFILE"]["verified_personal_facts"] == ([cfg["sender_disclosure"]] if cfg.get("sender_disclosure") else [])
            assert "NO_VALID_PERSONALIZATION" in prompt
            return httpx.Response(200, request=httpx.Request("POST", url),
                                  json={"message": {"content": " ".join(answer["sentences"])}})
        return httpx.Response(200, request=httpx.Request("POST", url),
                              json={"message": {"content": "```json\n" + json.dumps(answer) + "\n```"}})

    generator = OpenerGenerator(cfg)
    with patch("httpx.AsyncClient.post", post):
        result = asyncio.run(generator.generate(snap, lambda message: None))
        accepted = problem in ("", "provided_disclosure")
        assert result.source == ("ollama" if accepted else "unavailable")
        assert bool(result.text) == accepted
        restored = SiteSnapshot.model_validate(snap.model_dump())
        assert asyncio.run(generator.generate(restored, lambda message: None)) == result
        assert len(calls) == (2 if problem in ("long", "sentences") else 3)


def test_personalized_opener_opt_out_and_missing_evidence():
    from app.pipeline.opener import OpenerGenerator

    with patch("httpx.AsyncClient.post", side_effect=AssertionError("No model call expected")):
        for cfg, source in [({"enabled": False}, "disabled"),
                            ({"enabled": True}, "unavailable"),
                            ({"enabled": True, "model": "gemma4:31b-cloud"}, "unavailable"),
                            ({"enabled": True, "url": "https://external.example", "allow_cloud": True}, "unavailable")]:
            result = asyncio.run(OpenerGenerator(cfg).generate(SiteSnapshot(start_url="https://courses.com"), lambda message: None))
            assert result.source == source and not result.text
    assert required_stages({"personalized_line": {"enabled": True}}) == {"snapshot", "opener", "crawl", "people"}
    assert required_stages({"personalized_line": {"enabled": False}}) == set()


def test_personalized_line_is_the_only_opener_column():
    from app.models import PersonalizedOpener

    assert "personalized_opener" not in load_fields() and "personalized_line" in load_fields()
    cfg = {"personalized_line": {"enabled": True}}
    snap = SiteSnapshot(start_url="https://courses.com", personalized_opener=PersonalizedOpener(
        text="Your therapist-led approach to continuing education stood out.", source="ollama"))
    def resolve(fields):
        return resolve_fields(fields, business=Business(row_index=0, name="Courses"), snap=snap,
                              audit=None, firmo=None, people=[], records=[], crawl_emails=[], socials=[])
    assert resolve(cfg) == {"personalized_line": snap.personalized_opener.text}
    assert required_stages({"personalized_line": {"enabled": True}}) == {"snapshot", "opener", "crawl", "people"}
    assert resolve({"personalized_line": {"enabled": False}}) == {}


@pytest.mark.parametrize("source_type, source, verified", [
    ("website", "https://courses.com/team", True),
    ("input", "https://courses.com/team", False),
    ("website", "https://unrelated.com/team", False),
])
def test_personalized_line_only_uses_same_site_public_recipient_evidence(source_type, source, verified):
    import httpx
    import json
    from app.models import Evidence, Person
    from app.pipeline.opener import OpenerGenerator

    snap = SiteSnapshot(start_url="https://courses.com", pages=[PageSnapshot(
        key="home", url="https://courses.com", status=200, html="<h1>Online continuing education courses</h1>")])
    recipient = Person(name="John Smith", title="Founder", evidence=[Evidence(
        value="John Smith", source=source, source_type=source_type, snippet="John Smith is the founder of Courses.")])
    answer = {"sentences": ["Your founder-led approach to education stood out." if verified else "Your focus on continuing education stood out."],
              "strategy": "specific_observation", "confidence": 0.95, "sender_disclosure_used": "",
              "evidence": [{"url": source if verified else "https://courses.com",
                            "quote": "John Smith is the founder of Courses." if verified else "Online continuing education courses"}]}

    async def post(client, url, **kwargs):
        if url.endswith("/api/show"):
            return httpx.Response(200, request=httpx.Request("POST", url), json={})
        context = json.loads(kwargs["json"]["messages"][1]["content"])["verified_recipient"]
        assert bool(context) == verified
        if verified:
            assert context["name"] == "John Smith" and context["evidence"][0]["url"] == source
        if "format" not in kwargs["json"]:
            return httpx.Response(200, request=httpx.Request("POST", url),
                                  json={"message": {"content": " ".join(answer["sentences"])}})
        return httpx.Response(200, request=httpx.Request("POST", url), json={"message": {"content": json.dumps(answer)}})

    with patch("httpx.AsyncClient.post", post):
        result = asyncio.run(OpenerGenerator({"enabled": True}).generate(snap, lambda message: None, recipient=recipient))
    assert result.source == "ollama" and result.evidence[0].source == (source if verified else "https://courses.com")


def test_opener_prompt_abstention_is_saved_without_review():
    import httpx
    from app.pipeline.opener import OpenerGenerator

    snap = SiteSnapshot(start_url="https://example.com", pages=[PageSnapshot(
        key="home", url="https://example.com", status=200, html="<h1>Welcome to our company</h1>")])
    calls = []

    async def post(client, url, **kwargs):
        calls.append(url)
        data = {} if url.endswith("/api/show") else {"message": {"content": "NO_VALID_PERSONALIZATION"}}
        return httpx.Response(200, request=httpx.Request("POST", url), json=data)

    generator = OpenerGenerator({"enabled": True})
    with patch("httpx.AsyncClient.post", post):
        result = asyncio.run(generator.generate(snap, lambda message: None))
        assert result.text == "NO_VALID_PERSONALIZATION" and result.source == "ollama"
        assert asyncio.run(generator.generate(snap, lambda message: None)) == result
        assert len(calls) == 2
