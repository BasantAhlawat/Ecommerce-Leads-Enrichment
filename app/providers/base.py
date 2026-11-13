"""Provider interface. New sources (incl. paid APIs) plug in without touching the pipeline."""
from __future__ import annotations

from abc import ABC
from dataclasses import dataclass, field
from typing import Any, Callable

from app.models import (
    AuditReport, Business, CrawlResult, EmailRecord, Firmographics, Person, PersonHit, SiteSnapshot, SocialProfile,
    WebsiteResult,
)


@dataclass
class BusinessContext:
    """Everything known about one business so far; passed to every provider."""

    business: Business
    business_id: int = 0
    category_key: str | None = None
    website: WebsiteResult | None = None
    crawl: CrawlResult | None = None
    people: list[Person] = field(default_factory=list)
    decision_maker: Person | None = None
    socials: list[SocialProfile] = field(default_factory=list)
    email_domain: str | None = None
    snapshot: SiteSnapshot | None = None
    audit: AuditReport | None = None
    firmographics: Firmographics | None = None
    fields: dict[str, Any] = field(default_factory=dict)  # row's fields still to look up (prefilled ones disabled)
    original: dict[str, Any] = field(default_factory=dict)  # the input row as uploaded
    stages: set[str] = field(default_factory=set)
    log: Callable[[str], None] = lambda _m: None

    @property
    def domain(self) -> str | None:
        if self.crawl and self.crawl.domain:
            return self.crawl.domain
        if self.snapshot and self.snapshot.domain:
            return self.snapshot.domain
        return self.website.domain if self.website else None


class EnrichmentProvider(ABC):
    """Base class. Override only the capabilities a provider supports."""

    name: str = "base"
    paid: bool = False

    async def find_person(self, business: BusinessContext) -> list[PersonHit]:
        return []

    async def find_email(self, person: Person | None, business: BusinessContext) -> list[EmailRecord]:
        return []

    async def verify_emails(self, emails: list[EmailRecord], business: BusinessContext) -> None:
        """Update status/signals of the given records in place."""
        return None

    async def verify_email(self, email: EmailRecord, business: BusinessContext) -> EmailRecord:
        await self.verify_emails([email], business)
        return email
