import asyncio
import io

import pandas as pd

from app.db import Repository
from app.email_check import EmailCheck, EmailVerificationService, score_check, static_checks
from app.pipeline.exporter import build_verified_workbook
from app.pipeline.extractors import valid_email
from app.pipeline.input_processor import import_businesses
from app.verification import DnsVerifier, MxResult, SmtpVerifier, interpret_rcpt
from tests.test_pipeline import CSV, make_engine


def check(**kw) -> EmailCheck:
    base = dict(email="info@abc.ca", origin="website", mx_status="mx_found", spf=True, dmarc=True)
    base.update(kw)
    return score_check(EmailCheck(**base))


def test_hard_failures_are_do_not_send():
    assert check(syntax_ok=False).recommendation == "Do not send"
    assert check(disposable=True).verdict == "invalid"
    assert check(mx_status="nxdomain").score == 0
    assert check(smtp_status="invalid").recommendation == "Do not send"


def test_scores_reflect_evidence():
    assert check(smtp_status="valid", origin="guess").recommendation == "Send"
    published_catch_all = check(smtp_status="accept_all", role=True)
    assert published_catch_all.verdict == "catch_all" and published_catch_all.recommendation == "Send"
    assert check(origin="guess", smtp_status="accept_all").recommendation == "Do not send"
    assert check(origin="guess_pattern", smtp_status="accept_all").recommendation == "Send with caution"
    assert check(origin="search", spf=False, dmarc=False).recommendation == "Send with caution"
    assert check(smtp_status="mailbox_full").score <= 30
    developer = check(email="dev@gmail.com", free=True, domain_mismatch=True)
    assert developer.score < check(role=True).score


def test_static_checks():
    c = static_checks(EmailCheck(email="bob@gmial.com", origin="website"), frozenset({"mailinator.com"}))
    assert c.suggestion == "bob@gmail.com"
    assert static_checks(EmailCheck(email="x@mailinator.com", origin="website"), frozenset({"mailinator.com"})).disposable
    assert static_checks(EmailCheck(email="info@abc.ca", origin="website"), frozenset()).role


def test_interpret_special_replies():
    assert interpret_rcpt(452, "4.2.2 mailbox full") == "mailbox_full"
    assert interpret_rcpt(550, "5.4.1 Recipient address rejected: Access denied. AS(201806281)") == "invalid"


def test_blocklisted_sender_ip_stops_probing(settings):
    settings.smtp_min_interval_per_host = 0
    calls = []

    def spamhaus(host, helo, mail_from, rcpts, timeout):
        calls.append(host)
        return [(r, 550, "5.7.1 Service unavailable, Client host [1.2.3.4] blocked using Spamhaus") for r in rcpts]

    store = _MemStore()
    v = SmtpVerifier(settings, store=store, session_fn=spamhaus)
    first = asyncio.run(v.verify("a.ca", ["x@a.ca"], ["mx.a.ca"]))
    second = asyncio.run(v.verify("b.ca", ["y@b.ca"], ["mx.b.ca"]))
    assert first["x@a.ca"].status == second["y@b.ca"].status == "unknown"
    assert v.stop_reason and len(calls) == 1  # stopped after the first refusal
    assert not store.emails and not store.domains  # our IP's problem is not cached against the domain


def test_glued_page_text_before_email():
    assert valid_email("phone416-489-7663emailinfo@rooferstoronto.ca") == "info@rooferstoronto.ca"
    assert valid_email("1l7416-489-7663info@rooferstoronto.ca") == "info@rooferstoronto.ca"
    assert valid_email("emailinfo@rooferstoronto.ca") == "info@rooferstoronto.ca"
    assert valid_email("contactus@abc.ca") == "contactus@abc.ca"
    assert valid_email("emily@abc.ca") == "emily@abc.ca"


class _MemStore:
    def __init__(self):
        self.emails, self.domains = {}, {}

    def get_email_verification(self, email):
        return self.emails.get(email)

    def set_email_verification(self, email, status, detail):
        self.emails[email] = (status, detail)

    def get_domain_smtp(self, domain):
        return self.domains.get(domain)

    def set_domain_smtp(self, domain, accept_all, blocked):
        self.domains[domain] = {"accept_all": accept_all, "blocked": blocked}


def test_verification_run_and_export(settings):
    repo = Repository(settings.database_url)
    imported = import_businesses(CSV.encode(), "leads.csv")
    job = repo.create_job("leads.csv", imported.columns, imported.column_map, imported.rows,
                          imported.businesses, imported.duplicates)
    settings.smtp_min_interval_per_host = 0
    sessions = []

    def fake_mail_server(host, helo, mail_from, rcpts, timeout):
        sessions.append(rcpts)
        ok = ("info@", "john.smith@", "jane.miller@")
        return [(r, 250, "OK") if r.startswith(ok) else (r, 550, "5.1.1 user unknown") for r in rcpts]

    async def run():
        engine = make_engine(settings, repo)
        try:
            await engine.run_job(job.id)
            dns = DnsVerifier(settings, resolver=lambda d, t: MxResult("mx_found", [f"mx.{d}"]),
                              txt_resolver=lambda n, t: ["v=DMARC1; p=none"] if n.startswith("_dmarc") else ["v=spf1 -all"])
            service = EmailVerificationService(settings, repo, engine.http, dns, smtp_session_fn=fake_mail_server)
            return await service.run(job.id, include_guesses=True, use_smtp=True)
        finally:
            await engine.aclose()

    progress = asyncio.run(run())
    assert progress.error is None and progress.done == progress.total > 0
    assert len(sessions) == 1  # one SMTP session for the whole domain
    rows = {r.email: r for r in repo.email_checks(job.id)}
    assert rows["info@abcdental.ca"].recommendation == "Send"
    assert rows["john.smith@abcdental.ca"].verdict == "valid"
    guesses = [r for e, r in rows.items() if r.origin.startswith("guess") and e != "john.smith@abcdental.ca"]
    assert guesses and all(r.recommendation == "Do not send" for r in guesses)
    assert repo.email_check_summary(job.id)["businesses_with_usable_email"] == 1

    checks = [{"business_id": r.business_id, "email": r.email, "verdict": r.verdict,
               "recommendation": r.recommendation, "score": r.score, "result": r.result}
              for r in repo.email_checks(job.id)]
    businesses = {r.id: {"business": r.business, "result": r.result} for r in repo.job_businesses(job.id)}
    sheets = pd.read_excel(io.BytesIO(build_verified_workbook("leads.csv", checks, businesses)), sheet_name=None)
    assert list(sheets) == ["Ready to Send", "All Checked Emails", "Removed", "Read Me"]
    ready = sheets["Ready to Send"]
    assert len(ready) == 1 and ready.loc[0, "Business"] == "ABC Dental"
    assert ready.loc[0, "Recommendation"] == "Send"
    assert set(sheets["Removed"]["Recommendation"]) == {"Do not send"}
