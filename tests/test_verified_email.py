import asyncio
import json

import httpx

from app.config import load_fields
from app.db import Repository
from app.net import HttpClient
from app.pipeline.input_processor import import_businesses
from app.pipeline.orchestrator import EnrichmentEngine
from app.pipeline.verified_email import (
    MillionVerifier, MillionVerifierError, pick_verified_email, verification_candidates,
)


class FakeVerifier:
    def __init__(self, results: dict[str, str], error_on: str | None = None):
        self.results, self.error_on, self.checked = results, error_on, []

    async def verify(self, email: str) -> tuple[str, str]:
        self.checked.append(email)
        if email == self.error_on:
            raise MillionVerifierError("insufficient credits")
        return self.results.get(email, "invalid"), "API"


def test_candidates_put_decision_maker_first_and_skip_guesses():
    out = verification_candidates("Founder:jane@acme.com (guessed), CEO:Bob@Acme.com, COO:Sam Lee, CTO:n/a",
                                  "care@acme.com, info@acme.com, support@acme.com")
    assert out == [("bob@acme.com", "decision_maker"), ("support@acme.com", "mailbox"),
                   ("info@acme.com", "mailbox"), ("care@acme.com", "mailbox")]


def test_candidates_skip_empty_cells():
    assert verification_candidates("", "") == []
    assert verification_candidates("Owner:jane@acme.com (guessed)", "") == []
    assert verification_candidates("", "hello@acme.com, info@acme.com") == [("info@acme.com", "mailbox"),
                                                                          ("hello@acme.com", "mailbox")]


def test_pick_prefers_verified_decision_maker():
    v = FakeVerifier({"jane@acme.com": "ok", "support@acme.com": "ok"})
    cands = [("jane@acme.com", "decision_maker"), ("support@acme.com", "mailbox")]
    assert asyncio.run(pick_verified_email(cands, v)) == ("jane@acme.com", "jane@acme.com: ok (API)")
    assert v.checked == ["jane@acme.com"]


def test_pick_falls_back_to_support_when_decision_maker_fails():
    v = FakeVerifier({"jane@acme.com": "catch_all", "support@acme.com": "ok"})
    cands = [("jane@acme.com", "decision_maker"), ("support@acme.com", "mailbox")]
    assert asyncio.run(pick_verified_email(cands, v)) == (
        "support@acme.com", "jane@acme.com: catch_all (API); support@acme.com: ok (API)")
    assert asyncio.run(pick_verified_email(cands, FakeVerifier({"jane@acme.com": "catch_all"}),
                                           accept=["ok", "catch_all"]))[0] == "jane@acme.com"


def test_pick_stops_on_api_error_and_respects_max_checks():
    v = FakeVerifier({"support@acme.com": "ok"}, error_on="jane@acme.com")
    cands = [("jane@acme.com", "decision_maker"), ("support@acme.com", "mailbox")]
    assert asyncio.run(pick_verified_email(cands, v)) == ("", "jane@acme.com: API error (insufficient credits)")
    v = FakeVerifier({"support@acme.com": "ok"})
    assert asyncio.run(pick_verified_email(cands, v, max_checks=1)) == (
        "", "jane@acme.com: invalid (API); stopped after 1 checks")


def test_verified_email_only_run_reads_input_columns_without_crawling(settings):
    csv = ("Business Name,Decision Maker Name:Contact Array,Support Mails\n"
           "Acme,Founder:jane@acme.com (guessed),\"care@acme.com, info@acme.com\"\n"
           "Beta,CEO:bob@beta.com,support@beta.com\n"
           "Gamma,,\n")
    repo = Repository(settings.database_url)
    imported = import_businesses(csv.encode(), "leads.csv")
    job = repo.create_job("leads.csv", imported.columns, imported.column_map, imported.rows,
                          imported.businesses, imported.duplicates)
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(404)

    fields = {k: {**v, "enabled": k in ("verified_email", "verified_email_outcome")} for k, v in load_fields().items()}
    verifier = FakeVerifier({"info@acme.com": "ok", "bob@beta.com": "ok"})

    async def run():
        engine = EnrichmentEngine(settings, repo, http=HttpClient(settings, transport=httpx.MockTransport(handler)),
                                  fields=fields)
        engine.millionverifier = verifier

        async def unexpected_discovery(*_args, **_kwargs):
            raise AssertionError("Verified Email-only runs must not discover websites")

        engine.discovery.discover = unexpected_discovery
        try:
            return await engine.run_job(job.id)
        finally:
            await engine.aclose()

    assert asyncio.run(run()) == "completed"
    out = {r.business["name"]: r.fields["verified_email"] for r in repo.job_businesses(job.id)}
    assert out == {"Acme": "info@acme.com", "Beta": "bob@beta.com", "Gamma": ""}
    outcomes = {r.business["name"]: r.fields["verified_email_outcome"] for r in repo.job_businesses(job.id)}
    assert outcomes == {"Acme": "info@acme.com: ok (API)", "Beta": "bob@beta.com: ok (API)",
                        "Gamma": "no email to verify"}
    assert sorted(verifier.checked) == ["bob@beta.com", "info@acme.com"]
    assert requests == []


class FakeResponse:
    def __init__(self, data: dict, status: int = 200):
        self.status, self.text = status, json.dumps(data)


class FakeHttp:
    def __init__(self, data: dict):
        self.data, self.calls = data, []

    async def get(self, url, **kw):
        self.calls.append(kw["params"])
        return FakeResponse(self.data)


class MemoryStore:
    def __init__(self):
        self.rows: dict[str, tuple[str, str]] = {}

    def get_email_verification(self, email):
        return self.rows.get(email)

    def set_email_verification(self, email, status, detail):
        self.rows[email] = (status, detail)


def test_millionverifier_client_parses_and_caches():
    http, store = FakeHttp({"result": "ok", "subresult": "ok", "error": ""}), MemoryStore()
    mv = MillionVerifier(http, "KEY", store=store)
    assert asyncio.run(mv.verify("jane@acme.com")) == ("ok", "API")
    assert asyncio.run(mv.verify("jane@acme.com")) == ("ok", "DB")
    assert len(http.calls) == 1 and http.calls[0]["email"] == "jane@acme.com"


def test_millionverifier_client_raises_on_api_error():
    mv = MillionVerifier(FakeHttp({"error": "Insufficient credits", "result": ""}), "KEY")
    try:
        asyncio.run(mv.check("jane@acme.com"))
    except MillionVerifierError as exc:
        assert "credits" in str(exc).lower()
    else:
        raise AssertionError("expected MillionVerifierError")
