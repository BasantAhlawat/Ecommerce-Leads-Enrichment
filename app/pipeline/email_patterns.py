"""Email local-part patterns: detection from observed emails and candidate generation."""
from __future__ import annotations

import re
from collections import Counter

from app.pipeline.normalizer import ascii_fold

# Ordered by how common each pattern is for small businesses.
PATTERNS: dict[str, str] = {
    "first": "{f}",
    "first.last": "{f}.{l}",
    "flast": "{fi}{l}",
    "firstlast": "{f}{l}",
    "f.last": "{fi}.{l}",
    "first_last": "{f}_{l}",
    "firstl": "{f}{li}",
    "last.first": "{l}.{f}",
    "first-last": "{f}-{l}",
    "last": "{l}",
    "lastf": "{l}{fi}",
}

GENERIC_LOCALS = {
    "info", "contact", "hello", "hi", "office", "admin", "administration", "reception", "frontdesk", "front.desk",
    "appointments", "appointment", "booking", "bookings", "book", "sales", "support", "service", "services",
    "enquiries", "enquiry", "inquiries", "inquiry", "mail", "email", "team", "help", "careers", "jobs", "hr",
    "billing", "accounts", "accounting", "marketing", "media", "press", "privacy", "webmaster", "noreply",
    "no-reply", "donotreply", "events", "orders", "order", "reservations", "reservation", "manager", "owner",
    "general", "clinic", "dental", "smile", "smiles", "care", "patients", "patientcare", "hotel", "frontoffice",
    "invoices", "feedback", "customerservice", "custserv", "studio", "salon", "shop", "store", "realty",
    "legal", "law", "staff", "welcome", "connect", "office1", "office2", "catering", "rentals", "leasing",
}

_CRED = {"dds", "dmd", "md", "phd", "jr", "sr", "ii", "iii", "iv", "mba", "cpa", "bds", "dc", "od", "nd", "dvm"}
_HONORIFIC = {"dr", "mr", "mrs", "ms", "miss", "prof"}


def split_name(full_name: str) -> tuple[str, str]:
    """'Dr. John A. Smith, DDS' -> ('john', 'smith'); ascii, lowercase, letters only."""
    text = ascii_fold(full_name).lower()
    tokens = [re.sub(r"[^a-z]", "", t) for t in re.split(r"[\s,]+", text)]
    tokens = [t for t in tokens if t and t not in _CRED and t not in _HONORIFIC]
    tokens = [t for t in tokens if len(t) > 1]  # drop middle initials
    if len(tokens) < 2:
        return (tokens[0], "") if tokens else ("", "")
    return tokens[0], tokens[-1]


def render(pattern: str, first: str, last: str) -> str | None:
    template = PATTERNS.get(pattern)
    if not template or not first or ("{l" in template and not last):
        return None
    return template.format(f=first, l=last, fi=first[0], li=last[0] if last else "")


def generate_candidates(first: str, last: str, domain: str, patterns: list[str] | None = None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for pattern in patterns or list(PATTERNS):
        local = render(pattern, first, last)
        if local and local not in seen:
            seen.add(local)
            out.append((f"{local}@{domain}", pattern))
    return out


def detect_pattern(local: str, first: str, last: str) -> str | None:
    local = local.lower()
    for pattern in PATTERNS:
        if render(pattern, first, last) == local:
            return pattern
    return None


def classify_local(local: str) -> str:
    local = local.lower()
    base = re.sub(r"\d+$", "", local)
    if local in GENERIC_LOCALS or base in GENERIC_LOCALS:
        return "generic"
    if any(local.startswith(g + sep) for g in ("info", "contact", "office", "admin", "reception", "hello") for sep in ".-_"):
        return "generic"
    return "unknown"


def infer_domain_pattern(emails: list[str], people_names: list[str]) -> tuple[str | None, int, list[str]]:
    """Infer the domain's pattern from published emails that match known people.

    Returns (pattern, supporting_count, examples). Falls back to a weak 'first.last' guess when two or more
    emails look like 'word.word' but no person names could be matched.
    """
    names = [split_name(n) for n in people_names]
    names = [(f, l) for f, l in names if f and l]
    votes: Counter[str] = Counter()
    examples: dict[str, list[str]] = {}
    for email in emails:
        local = email.split("@")[0]
        if classify_local(local) == "generic":
            continue
        for first, last in names:
            pattern = detect_pattern(local, first, last)
            if pattern and pattern not in ("last",):
                votes[pattern] += 1
                examples.setdefault(pattern, []).append(email)
                break
    if votes:
        pattern, count = votes.most_common(1)[0]
        return pattern, count, examples[pattern]
    shaped = [e for e in emails if re.fullmatch(r"[a-z]{2,}\.[a-z]{2,}", e.split("@")[0])
              and classify_local(e.split("@")[0]) != "generic"]
    if len(shaped) >= 2:
        return "first.last", 0, shaped[:3]
    return None, 0, []
