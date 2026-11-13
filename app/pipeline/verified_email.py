"""Verified Email: the first address of a row that MillionVerifier confirms.

Order: decision-maker emails (guessed ones are skipped), then the Support Mails addresses.
Addresses are read from those two columns (input file or this run); nothing is crawled here.
"""
from __future__ import annotations

import json
import re
from typing import Callable, Protocol

import httpx

from app.net import HttpClient
from app.pipeline.extractors import valid_email

API_URL = "https://api.millionverifier.com/api/v3/"
CACHE_PREFIX = "millionverifier:"
DEFAULT_MAILBOXES = ("support", "info")
EMAIL_ITEM_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._%+\-]*@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24})(\s*\(guessed\))?", re.I)


class MillionVerifierError(Exception):
    """Account/API problem (bad key, no credits, network) - no further checks should be attempted."""


class VerificationStore(Protocol):
    def get_email_verification(self, email: str) -> tuple[str, str] | None: ...
    def set_email_verification(self, email: str, status: str, detail: str) -> None: ...


class MillionVerifier:
    def __init__(self, http: HttpClient, api_key: str, timeout: int = 10, store: VerificationStore | None = None):
        self.http, self.api_key, self.timeout, self.store = http, api_key, timeout, store

    async def check(self, email: str) -> str:
        """MillionVerifier result: ok | catch_all | unknown | invalid | disposable."""
        return (await self.verify(email))[0]

    async def verify(self, email: str) -> tuple[str, str]:
        """(result, source) where source is 'DB' for a cached answer or 'API' for a paid call."""
        cached = self.store.get_email_verification(CACHE_PREFIX + email) if self.store else None
        if cached:
            return cached[0], "DB"
        try:
            resp = await self.http.get(API_URL, min_interval=0,
                                       params={"api": self.api_key, "email": email, "timeout": self.timeout})
        except httpx.HTTPError as exc:
            raise MillionVerifierError(f"request failed ({type(exc).__name__})") from exc
        if resp.status >= 400:
            raise MillionVerifierError(f"HTTP {resp.status}")
        try:
            data = json.loads(resp.text or "{}")
        except ValueError as exc:
            raise MillionVerifierError("unreadable response") from exc
        if data.get("error"):
            raise MillionVerifierError(str(data["error"]))
        result = str(data.get("result") or "unknown").lower()
        # "unknown" may resolve on a later run, so only definitive answers are cached.
        if self.store and result != "unknown":
            self.store.set_email_verification(CACHE_PREFIX + email, result, str(data.get("subresult") or ""))
        return result, "API"


def _emails(cell: str) -> list[str]:
    """Addresses in a cell, in order, without the ones marked '(guessed)'."""
    found = [valid_email(m.group(1)) for m in EMAIL_ITEM_RE.finditer(cell or "") if not m.group(2)]
    return [e for e in found if e]


def verification_candidates(decision_makers: str, support_mails: str,
                            mailboxes: list[str] | tuple[str, ...] = DEFAULT_MAILBOXES) -> list[tuple[str, str]]:
    """[(email, kind)] in verification order; kind is 'decision_maker' or 'mailbox'."""
    rank = {box.lower(): i for i, box in enumerate(mailboxes)}
    support = sorted(_emails(support_mails), key=lambda e: rank.get(e.split("@")[0].split("+")[0], len(rank)))
    ordered = [(e, "decision_maker") for e in _emails(decision_makers)] + [(e, "mailbox") for e in support]
    return list(dict.fromkeys(ordered))


async def pick_verified_email(candidates: list[tuple[str, str]], verifier: MillionVerifier,
                              accept: list[str] | tuple[str, ...] = ("ok",), max_checks: int = 4,
                              log: Callable[[str], None] = lambda _m: None) -> tuple[str, str]:
    """(first candidate MillionVerifier accepts or '', outcome like 'a@x.com: catch_all (API); b@x.com: ok (DB)')."""
    seen: set[str] = set()
    outcomes: list[str] = []
    for email, kind in candidates:
        if email in seen:
            continue
        if len(seen) >= max_checks:
            log(f"Verified email: stopped after {max_checks} checks")
            outcomes.append(f"stopped after {max_checks} checks")
            break
        seen.add(email)
        try:
            result, source = await verifier.verify(email)
        except MillionVerifierError as exc:
            log(f"MillionVerifier unavailable: {exc}")
            outcomes.append(f"{email}: API error ({exc})")
            return "", "; ".join(outcomes)
        log(f"MillionVerifier {email} ({kind.replace('_', ' ')}): {result}")
        outcomes.append(f"{email}: {result} ({source})")
        if result in accept:
            return email, "; ".join(outcomes)
    return "", "; ".join(outcomes)
