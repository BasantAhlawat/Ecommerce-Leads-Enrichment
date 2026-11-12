"""DNS/MX checks and conservative, optional SMTP mailbox verification.

Statuses:
  domain level : domain_can_receive_email | invalid_domain | unknown
  mailbox level: valid | invalid | accept_all | unknown | temporary_failure | blocked
SMTP never yields certainty: 'valid' only means the server accepted RCPT TO and rejected a random address.
No message is ever sent (the session ends before DATA).
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import smtplib
import socket
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

import dns.exception
import dns.resolver

from app.config import Settings

log = logging.getLogger(__name__)


# ----------------------------------------------------------------------------- DNS

@dataclass
class MxResult:
    status: str  # mx_found | no_mx | nxdomain | error
    hosts: list[str] = field(default_factory=list)

    @property
    def email_status(self) -> str:
        if self.status == "mx_found":
            return "domain_can_receive_email"
        if self.status in ("no_mx", "nxdomain"):
            return "invalid_domain"
        return "unknown"


_preferred_nameserver: str | None = None  # first server that answered; skips dead VPN resolvers next time


def _resolver(timeout: float, nameservers: list[str] | None) -> dns.resolver.Resolver:
    resolver = dns.resolver.Resolver(configure=not nameservers)
    if nameservers:
        resolver.nameservers = nameservers
    if _preferred_nameserver and _preferred_nameserver in resolver.nameservers:
        resolver.nameservers = [_preferred_nameserver] + [n for n in resolver.nameservers if n != _preferred_nameserver]
    resolver.timeout = 1.5  # per server: dead VPN resolvers must not eat the whole budget
    resolver.lifetime = timeout
    return resolver


def _remember(answer) -> None:
    global _preferred_nameserver
    if getattr(answer, "nameserver", None):
        _preferred_nameserver = answer.nameserver


def resolve_txt(name: str, timeout: float = 10.0, nameservers: list[str] | None = None) -> list[str] | None:
    """TXT strings for `name`; [] when none exist, None on lookup error."""
    try:
        answer = _resolver(timeout, nameservers).resolve(name, "TXT")
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    except dns.exception.DNSException:
        return None
    _remember(answer)
    return [b"".join(r.strings).decode("utf-8", "replace") for r in answer]


def resolve_mx(domain: str, timeout: float = 10.0, nameservers: list[str] | None = None) -> MxResult:
    resolver = _resolver(timeout, nameservers)
    try:
        answer = resolver.resolve(domain, "MX")
    except dns.resolver.NXDOMAIN:
        return MxResult("nxdomain")
    except dns.resolver.NoAnswer:
        return MxResult("no_mx")
    except (dns.exception.Timeout, dns.resolver.NoNameservers, dns.resolver.YXDOMAIN, dns.exception.DNSException):
        return MxResult("error")
    _remember(answer)
    records = sorted(answer, key=lambda r: r.preference)
    hosts = [str(r.exchange).rstrip(".") for r in records if str(r.exchange).rstrip(".")]
    if not hosts:  # RFC 7505 null MX: domain explicitly accepts no mail
        return MxResult("no_mx")
    return MxResult("mx_found", hosts)


class DnsVerifier:
    def __init__(self, settings: Settings, resolver: Callable[[str, float], MxResult] | None = None,
                 txt_resolver: Callable[[str, float], list[str] | None] | None = None):
        self.settings = settings
        servers = [s.strip() for s in settings.dns_nameservers.split(",") if s.strip()]
        self.resolver = resolver or (lambda domain, timeout: resolve_mx(domain, timeout, servers or None))
        self.txt_resolver = txt_resolver or (lambda name, timeout: resolve_txt(name, timeout, servers or None))
        self._cache: dict[str, MxResult] = {}
        self._txt_cache: dict[str, list[str] | None] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def txt(self, name: str) -> list[str] | None:
        name = name.lower()
        if name not in self._txt_cache:
            self._txt_cache[name] = await asyncio.to_thread(self.txt_resolver, name, self.settings.dns_timeout)
        return self._txt_cache[name]

    async def mx(self, domain: str) -> MxResult:
        domain = domain.lower()
        if domain in self._cache:
            return self._cache[domain]
        lock = self._locks.setdefault(domain, asyncio.Lock())
        async with lock:
            if domain not in self._cache:
                self._cache[domain] = await asyncio.to_thread(self.resolver, domain, self.settings.dns_timeout)
        return self._cache[domain]


# ----------------------------------------------------------------------------- SMTP

USER_UNKNOWN_HINTS = (
    "user unknown", "unknown user", "no such user", "does not exist", "doesn't exist", "not exist",
    "mailbox unavailable", "mailbox not found", "invalid recipient", "recipient not found", "unknown recipient",
    "no mailbox", "address rejected", "5.1.1", "5.1.0", "not found", "invalid mailbox", "user not found",
    "no such recipient", "undeliverable", "disabled", "inactive",
)
BLOCK_HINTS = (
    "spamhaus", "blocked", "blacklist", "block list", "blocklist", "rbl", "reputation", "banned", "policy",
    "not allowed", "client host", "dynamic ip", "residential", "ptr", "reverse dns", "helo", "too many",
    "rate limit", "abuse", "5.7.1", "5.7.606", "denied",
)


def interpret_rcpt(code: int, message: str) -> str:
    msg = (message or "").lower()
    if 250 <= code <= 252:
        return "valid"
    if code in (452, 552) and any(h in msg for h in ("full", "quota", "insufficient storage")):
        return "mailbox_full"
    if "5.4.1" in msg and "access denied" in msg or "5.1.10" in msg:
        return "invalid"  # Microsoft 365 directory-based edge blocking: recipient does not exist
    if code in (421, 450, 451, 452, 447, 471):
        return "blocked" if any(h in msg for h in ("spamhaus", "blocked", "blacklist", "rbl")) else "temporary_failure"
    if code in (550, 551, 553, 554, 511, 501):
        unknown_user = any(h in msg for h in USER_UNKNOWN_HINTS)
        blocked = any(h in msg for h in BLOCK_HINTS)
        if unknown_user and not blocked:
            return "invalid"
        if blocked:
            return "blocked"
        return "unknown"
    return "unknown"


def sender_ip_blocklisted(message: str) -> bool:
    msg = (message or "").lower()
    lists = ("spamhaus", "blocklist", "blacklist", "spamcop", "barracuda", "sorbs", "dnsbl")
    ours = ("client host", "your ip", "ip address", "blocked using", "listed", "sender ip")
    return any(term in msg for term in lists) and any(o in msg for o in ours)


@dataclass
class SmtpOutcome:
    status: str
    detail: str = ""
    mx_host: str = ""


class SmtpStore(Protocol):
    def get_email_verification(self, email: str) -> tuple[str, str] | None: ...
    def set_email_verification(self, email: str, status: str, detail: str) -> None: ...
    def get_domain_smtp(self, domain: str) -> dict | None: ...
    def set_domain_smtp(self, domain: str, accept_all: bool | None, blocked: bool) -> None: ...


def _decode(msg) -> str:
    return msg.decode(errors="replace") if isinstance(msg, bytes) else str(msg)


def _session_rejected(rcpts: list[str], code: int, msg, stage: str) -> list[tuple[str, int, str]]:
    """Banner/MAIL FROM rejection says nothing about mailboxes: report as blocked or temporary."""
    mapped = 554 if code >= 500 else 451
    return [(r, mapped, f"blocked: {stage} rejected ({code} {_decode(msg)})") for r in rcpts]


def _smtp_session(host: str, helo: str, mail_from: str, rcpts: list[str], timeout: float) -> list[tuple[str, int, str]]:
    """One SMTP session; returns (rcpt, code, message). Raises OSError/SMTPException on connection failure."""
    results: list[tuple[str, int, str]] = []
    with smtplib.SMTP(timeout=timeout) as smtp:
        code, msg = smtp.connect(host, 25)
        if code >= 400:
            return _session_rejected(rcpts, code, msg, "connection")
        code, msg = smtp.ehlo(helo)
        if code >= 400:
            code, msg = smtp.helo(helo)
        code, msg = smtp.mail(mail_from)
        if code >= 400:
            return _session_rejected(rcpts, code, msg, "MAIL FROM")
        for rcpt in rcpts:
            code, msg = smtp.rcpt(rcpt)
            results.append((rcpt, code, _decode(msg)))
        try:
            smtp.rset()
        except smtplib.SMTPException:
            pass
    return results


class SmtpVerifier:
    def __init__(self, settings: Settings, store: SmtpStore | None = None,
                 session_fn: Callable[..., list[tuple[str, int, str]]] | None = None):
        self.settings = settings
        self.store = store
        self.session_fn = session_fn or _smtp_session
        self._sem = asyncio.Semaphore(max(1, settings.smtp_concurrency))
        self._host_last: dict[str, float] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._connect_failures = 0
        self.port25_blocked = False
        self.stop_reason: str | None = None
        self._domain_probes: dict[str, int] = {}
        self._domain_lock: dict[str, asyncio.Lock] = {}

    async def _throttle(self, host: str) -> None:
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            wait = self._host_last.get(host, 0.0) + self.settings.smtp_min_interval_per_host - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._host_last[host] = time.monotonic()

    async def _probe(self, mx_hosts: list[str], rcpts: list[str]) -> tuple[list[tuple[str, int, str]] | None, str, str]:
        """Run a session with retries/backoff. Returns (results|None, mx_host, error)."""
        error = ""
        for attempt in range(self.settings.smtp_max_retries + 1):
            for host in mx_hosts[:2]:
                await self._throttle(host)
                try:
                    async with self._sem:
                        results = await asyncio.to_thread(
                            self.session_fn, host, self.settings.smtp_helo_host, self.settings.smtp_mail_from,
                            rcpts, self.settings.smtp_timeout,
                        )
                    self._connect_failures = 0
                    if results and all(interpret_rcpt(c, m) == "temporary_failure" for _, c, m in results) \
                            and attempt < self.settings.smtp_max_retries:
                        error = "temporary failure"
                        break  # back off, then retry
                    return results, host, ""
                except (OSError, smtplib.SMTPException, socket.timeout) as exc:
                    error = f"{type(exc).__name__}: {exc}"[:200]
                    self._connect_failures += 1
                    if self._connect_failures >= 3:
                        self.port25_blocked = True
                        self.stop_reason = "Outbound port 25 is blocked on this network"
                        log.warning("SMTP port 25 appears blocked from this network; disabling SMTP probing")
                        return None, host, "port 25 blocked"
            if attempt < self.settings.smtp_max_retries:
                await asyncio.sleep(self.settings.smtp_backoff_base * (2 ** attempt))
        return None, mx_hosts[0] if mx_hosts else "", error or "connection failed"

    async def verify(self, domain: str, emails: list[str], mx_hosts: list[str]) -> dict[str, SmtpOutcome]:
        """Verify several addresses on one domain in a single session (with an accept-all probe)."""
        out: dict[str, SmtpOutcome] = {}
        if not emails or not mx_hosts:
            return out
        lock = self._domain_lock.setdefault(domain, asyncio.Lock())
        async with lock:
            todo: list[str] = []
            for email in emails:
                cached = self.store.get_email_verification(email) if self.store else None
                if cached:
                    out[email] = SmtpOutcome(cached[0], cached[1])
                else:
                    todo.append(email)
            if not todo:
                return out
            if self.port25_blocked or self.stop_reason:
                reason = self.stop_reason or "SMTP port 25 blocked on this network"
                return {**out, **{e: SmtpOutcome("unknown", reason) for e in todo}}

            domain_info = self.store.get_domain_smtp(domain) if self.store else None
            if domain_info and domain_info.get("accept_all"):
                return {**out, **{e: SmtpOutcome("accept_all", "domain accepts all recipients") for e in todo}}
            if domain_info and domain_info.get("blocked"):
                return {**out, **{e: SmtpOutcome("unknown", "server blocks verification") for e in todo}}

            budget = self.settings.smtp_max_probes_per_domain - self._domain_probes.get(domain, 0)
            todo = todo[:max(0, budget - 1)]
            if not todo:
                return out
            random_rcpt = f"no-such-user-{secrets.token_hex(6)}@{domain}"
            results, host, error = await self._probe(mx_hosts, [random_rcpt, *todo])
            self._domain_probes[domain] = self._domain_probes.get(domain, 0) + len(todo) + 1
            if results is None:
                for e in todo:
                    out[e] = SmtpOutcome("unknown", error, host)
                return out

            by_rcpt = {r: (c, m) for r, c, m in results}
            random_status = interpret_rcpt(*by_rcpt.get(random_rcpt, (0, "")))
            if sender_ip_blocklisted(by_rcpt.get(random_rcpt, (0, ""))[1]):
                # The refusal is about *our* IP, not the domain: stop probing everywhere and don't cache it.
                self.stop_reason = ("This network's public IP is on a spam blocklist, so mail servers refuse "
                                    "mailbox checks from it")
                log.warning("%s (reply from %s)", self.stop_reason, host)
                return {**out, **{e: SmtpOutcome("unknown", self.stop_reason, host) for e in todo}}
            accept_all = random_status == "valid"
            blocked = random_status == "blocked"
            if self.store:
                self.store.set_domain_smtp(domain, accept_all if random_status in ("valid", "invalid") else None, blocked)
            for e in todo:
                code, msg = by_rcpt.get(e, (0, "no response"))
                status = interpret_rcpt(code, msg)
                if accept_all and status == "valid":
                    status = "accept_all"
                elif status == "valid" and random_status != "invalid":
                    status = "unknown"  # could not prove the server rejects unknown users
                detail = f"{code} {msg}"[:200]
                out[e] = SmtpOutcome(status, detail, host)
                if self.store and status not in ("temporary_failure",):
                    self.store.set_email_verification(e, status, detail)
        return out
