import asyncio

from app.config import load_scoring
from app.models import Business, EmailRecord, HomepageSignals, Person
from app.pipeline.scoring import email_confidence, lead_quality_score, person_confidence, website_quality_score
from app.verification import MxResult, SmtpVerifier, interpret_rcpt

CFG = load_scoring()


def test_person_confidence_signals():
    p = Person(name="John Smith", signals=["website_role", "website_mention", "linkedin_confirms"])
    assert person_confidence(p, CFG) == 0.9
    assert person_confidence(Person(name="X Y", signals=["search_confirms"]), CFG) == 0.1


def test_email_confidence():
    published = EmailRecord(email="john.smith@abc.ca", domain="abc.ca", source="u", source_type="website",
                            signals=["published_on_website", "person_domain_match", "mx_exists"])
    assert email_confidence(published, CFG) == 0.8
    generated = EmailRecord(email="john@abc.ca", domain="abc.ca", source="generated_guess", source_type="generated",
                            signals=["generated_base", "mx_exists"])
    assert email_confidence(generated, CFG) < email_confidence(published, CFG)
    published.status = "invalid"
    assert email_confidence(published, CFG) == 0.0


def test_website_quality_penalties():
    good = HomepageSignals(url="https://a.ca", https=True, has_viewport=True, elapsed_ms=500, title="A",
                           meta_description="d", has_tel_link=True, has_favicon=True, copyright_year=2026)
    bad = HomepageSignals(url="http://a.ca", https=False, has_viewport=False, elapsed_ms=7000, copyright_year=2015)
    gscore, _ = website_quality_score(good, CFG, year=2026)
    bscore, issues = website_quality_score(bad, CFG, year=2026)
    assert gscore == 100
    assert bscore < 30 and "no HTTPS" in issues
    assert website_quality_score(None, CFG) == (None, [])


def test_lead_score_independent_and_bounded():
    b = Business(row_index=0, name="ABC", rating=4.8, review_count=400)
    no_site, _ = lead_quality_score(b, website_missing=True, website_score=None, category_key="dental",
                                    decision_maker=None, email=None, cfg=CFG)
    good_site, _ = lead_quality_score(b, website_missing=False, website_score=95, category_key="dental",
                                      decision_maker=None, email=None, cfg=CFG)
    assert 0 <= good_site < no_site <= 100


def test_interpret_rcpt():
    assert interpret_rcpt(250, "OK") == "valid"
    assert interpret_rcpt(550, "5.1.1 User unknown") == "invalid"
    assert interpret_rcpt(550, "5.7.1 Service unavailable; client host blocked using Spamhaus") == "blocked"
    assert interpret_rcpt(451, "greylisted, try later") == "temporary_failure"
    assert interpret_rcpt(550, "Rejected") == "unknown"


class _Store:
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


def test_smtp_accept_all_and_valid(settings):
    settings.smtp_verify_enabled = True
    settings.smtp_min_interval_per_host = 0
    calls = []

    def accept_everything(host, helo, mail_from, rcpts, timeout):
        calls.append(rcpts)
        return [(r, 250, "OK") for r in rcpts]

    store = _Store()
    v = SmtpVerifier(settings, store=store, session_fn=accept_everything)
    out = asyncio.run(v.verify("abc.ca", ["john@abc.ca"], ["mx.abc.ca"]))
    assert out["john@abc.ca"].status == "accept_all"
    # second call is served from cache: the server is not probed again
    asyncio.run(v.verify("abc.ca", ["john@abc.ca"], ["mx.abc.ca"]))
    assert len(calls) == 1

    def strict(host, helo, mail_from, rcpts, timeout):
        return [(r, 250 if r.startswith("john") else 550, "OK" if r.startswith("john") else "5.1.1 user unknown")
                for r in rcpts]

    v2 = SmtpVerifier(settings, store=_Store(), session_fn=strict)
    out = asyncio.run(v2.verify("xyz.ca", ["john@xyz.ca", "bob@xyz.ca"], ["mx.xyz.ca"]))
    assert out["john@xyz.ca"].status == "valid"
    assert out["bob@xyz.ca"].status == "invalid"


def test_smtp_port_blocked_marks_unknown(settings):
    settings.smtp_min_interval_per_host = 0
    settings.smtp_max_retries = 0

    def refuse(*_a):
        raise ConnectionRefusedError("refused")

    v = SmtpVerifier(settings, store=None, session_fn=refuse)
    for d in ("a.ca", "b.ca", "c.ca"):
        out = asyncio.run(v.verify(d, [f"x@{d}"], [f"mx1.{d}", f"mx2.{d}"]))
        assert out[f"x@{d}"].status == "unknown"
    assert v.port25_blocked


def test_mx_status_mapping():
    assert MxResult("mx_found", ["mx"]).email_status == "domain_can_receive_email"
    assert MxResult("no_mx").email_status == "invalid_domain"
    assert MxResult("error").email_status == "unknown"
