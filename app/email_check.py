"""Email verification tab: multi-step deliverability checks and a send/don't-send recommendation.

Pipeline per address (same steps commercial verifiers use):
  syntax -> typo suggestion -> disposable domain -> role/free mailbox -> MX -> SPF/DMARC ->
  SMTP handshake (RCPT TO + random-address catch-all probe, never DATA) -> optional external verifier.
Results are a ranking signal; no verifier can promise delivery.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import httpx

from app.config import Settings
from app.db import Repository
from app.net import HttpClient
from app.pipeline.email_patterns import classify_local
from app.pipeline.extractors import valid_email
from app.pipeline.normalizer import is_freemail, registrable_domain
from app.verification import DnsVerifier, MxResult, SmtpVerifier

log = logging.getLogger(__name__)

SYNTAX_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._%+\-]{0,62}[a-z0-9_\-])?@(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
TYPO_DOMAINS = {
    "gmial.com": "gmail.com", "gmai.com": "gmail.com", "gamil.com": "gmail.com", "gmail.co": "gmail.com",
    "gmail.con": "gmail.com", "gmaill.com": "gmail.com", "gnail.com": "gmail.com", "gmal.com": "gmail.com",
    "hotmial.com": "hotmail.com", "hotmal.com": "hotmail.com", "hotmail.co": "hotmail.com", "hotmail.con": "hotmail.com",
    "yaho.com": "yahoo.com", "yahooo.com": "yahoo.com", "yahoo.co": "yahoo.com", "yahoo.con": "yahoo.com",
    "outlok.com": "outlook.com", "outllook.com": "outlook.com", "outlook.co": "outlook.com", "icloud.co": "icloud.com",
    "iclod.com": "icloud.com", "rogers.co": "rogers.com", "sympatico.com": "sympatico.ca",
}
ORIGIN_POINTS = {"website": 30, "search": 20, "provider": 10, "guess_pattern": 5, "guess": -10}
ORIGIN_LABELS = {"website": "Published on website", "search": "Found in public search", "provider": "From provider",
                 "guess_pattern": "Guess (pattern seen on site)", "guess": "Guess (common pattern)"}
STATUS_TEXT = {
    "valid": "mail server confirmed the mailbox",
    "accept_all": "server accepts any address (catch-all), so the mailbox can't be confirmed",
    "mailbox_full": "mailbox is full",
    "invalid": "mail server says the mailbox does not exist",
    "blocked": "mail server refused the check",
    "temporary_failure": "mail server asked to retry later",
    "unknown": "mail server gave no clear answer",
    "not_checked": "mailbox not checked",
}


@lru_cache
def disposable_domains(path: str) -> frozenset[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            return frozenset(ln.strip().lower() for ln in fh if ln.strip() and not ln.startswith("#"))
    except OSError:
        return frozenset()


@dataclass
class Candidate:
    business_id: int
    business: str
    email: str
    origin: str
    person: str | None
    is_best: bool
    source: str | None = None
    business_domain: str | None = None


@dataclass
class EmailCheck:
    email: str
    origin: str
    business: str = ""
    person: str | None = None
    is_best: bool = False
    source: str | None = None
    syntax_ok: bool = True
    suggestion: str | None = None
    disposable: bool = False
    role: bool = False
    free: bool = False
    domain_mismatch: bool = False
    mx_status: str = "error"
    mx_host: str = ""
    spf: bool | None = None
    dmarc: bool | None = None
    smtp_status: str = "not_checked"
    smtp_detail: str = ""
    provider: str | None = None
    provider_status: str | None = None
    verdict: str = "unknown"
    score: int = 0
    recommendation: str = "Do not send"
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def score_check(c: EmailCheck) -> EmailCheck:
    """Fill verdict/score/recommendation/reasons from the raw check results."""
    reasons: list[str] = []
    status = c.provider_status or c.smtp_status
    hard_fail = None
    if not c.syntax_ok:
        hard_fail = "invalid email syntax"
    elif c.disposable:
        hard_fail = "disposable/temporary email domain"
    elif c.mx_status in ("no_mx", "nxdomain"):
        hard_fail = "domain cannot receive email (no mail server)"
    elif status == "invalid":
        hard_fail = STATUS_TEXT["invalid"]
    if hard_fail:
        c.verdict, c.score, c.recommendation, c.reasons = "invalid", 0, "Do not send", [hard_fail]
        return c

    score = 40 if c.mx_status == "mx_found" else 25
    if c.mx_status != "mx_found":
        reasons.append("mail server lookup failed")
    score += ORIGIN_POINTS.get(c.origin, 0)
    reasons.append(ORIGIN_LABELS.get(c.origin, c.origin).lower())
    if c.spf:
        score += 5
    if c.dmarc:
        score += 5
    if c.spf is False and c.dmarc is False:
        reasons.append("domain has no SPF/DMARC (less maintained mail setup)")
    if c.role:
        score -= 5
        reasons.append("shared/role mailbox (info@, sales@ ...)")
    if c.domain_mismatch:
        score -= 15 if c.free else 10
        reasons.append("free mailbox although the business has its own domain (may belong to a third party)"
                       if c.free else "email domain differs from the business website")
    if c.suggestion:
        score -= 30
        reasons.append(f"possible typo, did you mean {c.suggestion}?")

    if status == "valid":
        score, verdict = max(score, 85) + 10, "valid"
    elif status == "accept_all":
        verdict = "catch_all"
    elif status == "mailbox_full":
        score, verdict = min(score, 30), "risky"
    else:
        verdict = "unverified"
    if c.suggestion and verdict == "unverified":
        verdict = "risky"
    reasons.append(STATUS_TEXT.get(status, status))

    c.score = max(0, min(100, score))
    c.verdict = verdict
    c.recommendation = "Send" if c.score >= 75 else "Send with caution" if c.score >= 50 else "Do not send"
    c.reasons = reasons
    return c


def static_checks(c: EmailCheck, disposable: frozenset[str]) -> EmailCheck:
    domain = c.email.split("@")[-1]
    c.syntax_ok = bool(SYNTAX_RE.match(c.email)) and ".." not in c.email
    c.suggestion = c.email.split("@")[0] + "@" + TYPO_DOMAINS[domain] if domain in TYPO_DOMAINS else None
    c.disposable = domain in disposable or any(domain.endswith("." + d) for d in disposable)
    c.role = classify_local(c.email.split("@")[0]) == "generic"
    c.free = is_freemail(domain)
    return c


# ----------------------------------------------------------------------------- optional external verifiers

class ExternalVerifier:
    name = "external"

    async def check(self, email: str) -> tuple[str, str]:
        """Return (status, detail) using the same status vocabulary as SMTP checks."""
        raise NotImplementedError


class ReacherVerifier(ExternalVerifier):
    """Self-hosted open-source Reacher backend (docker run -p 8080:8080 reacherhq/backend)."""

    name = "reacher"

    def __init__(self, http: HttpClient, url: str, secret: str = ""):
        self.http, self.url, self.secret = http, url.rstrip("/"), secret

    async def check(self, email: str) -> tuple[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.secret:
            headers["x-reacher-secret"] = self.secret
        resp = await self.http.get(f"{self.url}/v0/check_email", method="POST", headers=headers,
                                   content=json.dumps({"to_email": email}).encode(), min_interval=0)
        if resp.status >= 400:
            return "unknown", f"reacher HTTP {resp.status}"
        data = json.loads(resp.text or "{}")
        smtp = data.get("smtp") or {}
        reach = data.get("is_reachable")
        if reach == "safe":
            return "valid", "reacher: safe"
        if reach == "invalid":
            return "invalid", "reacher: invalid"
        if smtp.get("is_catch_all"):
            return "accept_all", "reacher: catch-all"
        if smtp.get("has_full_inbox"):
            return "mailbox_full", "reacher: full inbox"
        return "unknown", f"reacher: {reach}"


class ZeroBounceVerifier(ExternalVerifier):
    """Paid API with a small free monthly allowance. Only used for addresses SMTP couldn't settle."""

    name = "zerobounce"

    def __init__(self, http: HttpClient, api_key: str):
        self.http, self.api_key = http, api_key

    async def check(self, email: str) -> tuple[str, str]:
        resp = await self.http.get("https://api.zerobounce.net/v2/validate", min_interval=0.5,
                                   params={"api_key": self.api_key, "email": email, "ip_address": ""})
        if resp.status >= 400:
            return "unknown", f"zerobounce HTTP {resp.status}"
        data = json.loads(resp.text or "{}")
        status, sub = data.get("status", "unknown"), data.get("sub_status", "")
        mapped = {"valid": "valid", "invalid": "invalid", "catch-all": "accept_all", "spamtrap": "invalid",
                  "abuse": "invalid", "do_not_mail": "invalid"}.get(status, "unknown")
        return mapped, f"zerobounce: {status} {sub}".strip()


# ----------------------------------------------------------------------------- job runner

@dataclass
class Progress:
    total: int = 0
    done: int = 0
    running: bool = False
    error: str | None = None
    smtp_used: bool = False


class EmailVerificationService:
    def __init__(self, settings: Settings, repo: Repository, http: HttpClient, dns: DnsVerifier,
                 smtp_session_fn=None):
        self.settings = settings
        self.repo = repo
        self.http = http
        self.dns = dns
        self.smtp_session_fn = smtp_session_fn
        self.progress: dict[int, Progress] = {}
        self.external: list[ExternalVerifier] = []
        if settings.reacher_url:
            self.external.append(ReacherVerifier(http, settings.reacher_url, settings.reacher_secret))
        if "zerobounce" in settings.optional_provider_list and settings.zerobounce_api_key:
            self.external.append(ZeroBounceVerifier(http, settings.zerobounce_api_key))

    def candidates(self, job_id: int, include_guesses: bool) -> list[Candidate]:
        out: list[Candidate] = []
        for row in self.repo.job_businesses(job_id):
            if row.status != "completed":
                continue
            res, name = row.result or {}, (row.business or {}).get("name", "")
            dm, best = res.get("decision_maker_name"), res.get("email")
            seen: set[str] = set()
            guesses = 0
            records = sorted(row.emails or [], key=lambda e: (e.get("source_type") == "generated",
                                                              not e.get("pattern_observed")))
            for e in records:
                email = valid_email(e.get("email", ""))
                if not email or email in seen:
                    continue
                st = e.get("source_type", "")
                if st == "generated":
                    if not include_guesses or e.get("person_name") != dm:
                        continue
                    if guesses >= self.settings.smtp_max_candidates_per_person:
                        continue
                    guesses += 1
                    origin = "guess_pattern" if e.get("pattern_observed") else "guess"
                elif st in ("website", "pdf", "jsonld"):
                    origin = "website"
                elif st == "search":
                    origin = "search"
                else:
                    origin = "provider"
                seen.add(email)
                website_domain = res.get("domain") or ""
                out.append(Candidate(row.id, name, email, origin, e.get("person_name"), email == best,
                                     e.get("source") if str(e.get("source", "")).startswith("http") else None,
                                     registrable_domain(website_domain) if website_domain else None))
        return out

    async def _domain_info(self, domain: str) -> tuple[MxResult, bool | None, bool | None]:
        mx = await self.dns.mx(domain)
        if mx.status != "mx_found":
            return mx, None, None
        spf_txt, dmarc_txt = await asyncio.gather(self.dns.txt(domain), self.dns.txt(f"_dmarc.{domain}"))
        spf = None if spf_txt is None else any(t.lower().startswith("v=spf1") for t in spf_txt)
        dmarc = None if dmarc_txt is None else any(t.lower().startswith("v=dmarc1") for t in dmarc_txt)
        return mx, spf, dmarc

    async def run(self, job_id: int, include_guesses: bool = True, use_smtp: bool = True) -> Progress:
        progress = Progress(running=True)
        self.progress[job_id] = progress
        try:
            cands = self.candidates(job_id, include_guesses)
            progress.total = len(cands)
            self.repo.clear_email_checks(job_id)
            self.repo.add_log(job_id, f"Email verification started: {len(cands)} addresses")
            # Parallel sessions only across different mail servers; each server keeps its own spacing.
            run_settings = self.settings.model_copy(update={"smtp_max_probes_per_domain": 25,
                                                            "smtp_concurrency": max(self.settings.smtp_concurrency, 3),
                                                            "smtp_max_retries": min(self.settings.smtp_max_retries, 1),
                                                            "smtp_backoff_base": 5.0, "smtp_timeout": 12.0})
            self.repo.cache_days = self.settings.verification_cache_days
            smtp = SmtpVerifier(run_settings, store=self.repo, session_fn=self.smtp_session_fn) if use_smtp else None
            progress.smtp_used = smtp is not None
            disposable = disposable_domains(str(self.settings.config_dir / "disposable_domains.txt"))

            by_domain: dict[str, list[Candidate]] = {}
            for c in cands:
                by_domain.setdefault(c.email.split("@")[1], []).append(c)
            sem = asyncio.Semaphore(4)

            async def handle(domain: str, group: list[Candidate]) -> None:
                async with sem:
                    checks = [static_checks(EmailCheck(email=c.email, origin=c.origin, business=c.business,
                                                       person=c.person, is_best=c.is_best, source=c.source),
                                            disposable) for c in group]
                    for c, ch in zip(group, checks):
                        ch.domain_mismatch = bool(c.business_domain) and \
                            registrable_domain(domain) != c.business_domain
                    mx, spf, dmarc = await self._domain_info(domain)
                    for ch in checks:
                        ch.mx_status, ch.mx_host = mx.status, (mx.hosts[0] if mx.hosts else "")
                        ch.spf, ch.dmarc = spf, dmarc
                    testable = [ch for ch in checks if ch.syntax_ok and not ch.disposable and mx.status == "mx_found"]
                    if smtp and testable and not smtp.stop_reason:
                        for i in range(0, len(testable), 10):  # at most 10 recipients per SMTP session
                            chunk = testable[i:i + 10]
                            outcomes = await smtp.verify(domain, [ch.email for ch in chunk], mx.hosts)
                            for ch in chunk:
                                if ch.email in outcomes:
                                    ch.smtp_status, ch.smtp_detail = outcomes[ch.email].status, outcomes[ch.email].detail
                    for ext in self.external:
                        for ch in testable:
                            if ch.provider_status in ("valid", "invalid") or ch.smtp_status in ("valid", "invalid"):
                                continue
                            try:
                                ch.provider_status, detail = await ext.check(ch.email)
                                ch.provider = ext.name
                                ch.smtp_detail = (ch.smtp_detail + " | " if ch.smtp_detail else "") + detail
                            except (httpx.HTTPError, OSError, ValueError) as exc:
                                log.warning("%s check failed for %s: %s", ext.name, ch.email, type(exc).__name__)
                    for c, ch in zip(group, checks):
                        score_check(ch)
                        self.repo.add_email_check(job_id, c.business_id, ch.email, ch.origin, ch.as_dict(),
                                                  ch.verdict, ch.recommendation, ch.score)
                    progress.done += len(group)

            await asyncio.gather(*(handle(d, g) for d, g in by_domain.items()))
            summary = self.repo.email_check_summary(job_id)
            self.repo.add_log(job_id, f"Email verification finished: {summary['by_recommendation']}")
            if smtp and smtp.stop_reason:
                progress.error = (f"Mailbox checks stopped: {smtp.stop_reason}. Other checks completed. Run from a "
                                  "network with a clean IP, or configure a Reacher server / ZeroBounce key.")
        except Exception as exc:  # surface in the UI instead of failing silently
            progress.error = f"{type(exc).__name__}: {exc}"
            log.exception("Verification for job %s failed", job_id)
        finally:
            progress.running = False
        return progress
