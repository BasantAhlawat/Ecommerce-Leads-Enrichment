"""Optional paid providers. Disabled by default; enabled only when listed in LEE_OPTIONAL_PROVIDERS
and an API key is configured. Add ApolloProvider/ProspeoProvider the same way."""
from __future__ import annotations

import json

import httpx

from app.config import Settings
from app.models import EmailRecord, Person
from app.net import HttpClient
from app.providers.base import BusinessContext, EnrichmentProvider


class HunterProvider(EnrichmentProvider):
    name = "hunter"
    paid = True

    def __init__(self, http: HttpClient, api_key: str):
        self.http = http
        self.api_key = api_key

    async def find_email(self, person: Person | None, business: BusinessContext) -> list[EmailRecord]:
        if not person or not business.email_domain or not person.first_name:
            return []
        try:
            resp = await self.http.get(
                "https://api.hunter.io/v2/email-finder",
                params={"domain": business.email_domain, "first_name": person.first_name,
                        "last_name": person.last_name, "api_key": self.api_key},
                min_interval=1.0,
            )
        except httpx.HTTPError:
            return []
        if resp.status != 200:
            return []
        data = (json.loads(resp.text) or {}).get("data") or {}
        email = data.get("email")
        if not email:
            return []
        return [EmailRecord(email=email.lower(), domain=email.split("@")[1].lower(), kind="personal",
                            person_name=person.name, source="hunter.io", source_type="provider:hunter",
                            signals=["generated_base"], status_detail=f"hunter score {data.get('score')}")]


def load_optional_providers(settings: Settings, http: HttpClient) -> list[EnrichmentProvider]:
    providers: list[EnrichmentProvider] = []
    enabled = settings.optional_provider_list
    if "hunter" in enabled and settings.hunter_api_key:
        providers.append(HunterProvider(http, settings.hunter_api_key))
    return providers
