from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="LEE_", extra="ignore")

    database_url: str = f"sqlite:///{(BASE_DIR / 'data' / 'leads.db').as_posix()}"
    data_dir: Path = BASE_DIR / "data"
    log_dir: Path = BASE_DIR / "logs"
    config_dir: Path = BASE_DIR / "config"

    use_system_ca: bool = True
    default_country: str = "CA"
    user_agent: str = "Mozilla/5.0 (compatible; LeadEnrichmentEngine/0.1)"

    # Concurrency / politeness
    business_concurrency: int = 5
    crawl_concurrency: int = 5
    search_concurrency: int = 1
    search_min_interval: float = 5.0
    search_block_cooldown: float = 900.0
    per_domain_min_interval: float = 1.0

    # Crawler limits
    max_pages_per_domain: int = 20
    max_depth: int = 2
    max_non_priority_pages: int = 5
    page_timeout: float = 12.0
    max_page_bytes: int = 3_000_000
    max_pdfs_per_domain: int = 3
    max_pdf_bytes: int = 5_000_000
    respect_robots: bool = True
    use_playwright: bool = False

    # Discovery
    search_enabled: bool = True
    search_engines: str = "duckduckgo,bing"
    searxng_url: str = ""
    website_accept_threshold: float = 0.5
    public_web_search_enabled: bool = True
    linkedin_discovery_enabled: bool = True

    # Verification
    dns_timeout: float = 10.0
    dns_nameservers: str = ""  # optional override, e.g. "1.1.1.1,8.8.8.8"
    smtp_verify_enabled: bool = False
    smtp_helo_host: str = "verifier.example.com"
    smtp_mail_from: str = "verify@example.com"
    smtp_timeout: float = 15.0
    smtp_concurrency: int = 1
    verification_cache_days: int = 7
    reacher_url: str = ""  # self-hosted Reacher backend, e.g. http://localhost:8080 (free, open source)
    reacher_secret: str = ""  # optional x-reacher-secret header
    zerobounce_api_key: str = ""  # optional paid API (has a small free monthly tier); needs "zerobounce" in optional_providers
    smtp_min_interval_per_host: float = 10.0
    smtp_max_retries: int = 2
    smtp_backoff_base: float = 10.0
    smtp_max_probes_per_domain: int = 6
    smtp_max_candidates_per_person: int = 3
    millionverifier_api_key: str = ""  # Verified Email column; set LEE_MILLIONVERIFIER_API_KEY in .env
    millionverifier_timeout: int = 10  # seconds MillionVerifier waits on the recipient server (2-60)

    # Jobs
    max_attempts: int = 3
    auto_resume: bool = True
    max_upload_mb: int = 50

    # Optional (paid) providers: disabled unless explicitly listed and configured
    optional_providers: str = ""
    hunter_api_key: str = ""

    # Audit / output
    fields_file: str = "fields.yaml"
    audit_file: str = "audit.yaml"
    output_save_interval: float = 2.0  # min seconds between incremental saves of the output workbook
    browser_concurrency: int = 2  # parallel Playwright pages (memory bound)
    browser_proxy: str = ""  # e.g. http://proxy:8080 for the corporate test run
    browser_ignore_https_errors: bool = False
    pagespeed_api_key: str = ""  # optional Google PageSpeed Insights key (free); adds Lighthouse metrics
    screenshot_dir: Path = BASE_DIR / "data" / "screenshots"

    @property
    def search_engine_list(self) -> list[str]:
        return [e.strip().lower() for e in self.search_engines.split(",") if e.strip()]

    @property
    def optional_provider_list(self) -> list[str]:
        return [e.strip().lower() for e in self.optional_providers.split(",") if e.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


def _load_yaml(name: str, config_dir: Path | None = None) -> dict[str, Any]:
    path = (config_dir or get_settings().config_dir) / name
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


@lru_cache
def load_roles() -> dict[str, Any]:
    return _load_yaml("roles.yaml")


@lru_cache
def load_scoring() -> dict[str, Any]:
    return _load_yaml("scoring.yaml")


@lru_cache
def load_fields() -> dict[str, Any]:
    return _load_yaml(get_settings().fields_file).get("fields", {})


def fields_path() -> Path:
    return get_settings().config_dir / get_settings().fields_file


LOCKED_FIELDS = {"website"}


def set_field_enabled(key: str, enabled: bool) -> None:
    """Flip one field's `enabled:` line in fields.yaml without rewriting (and losing) its comments."""
    import re

    if key in LOCKED_FIELDS:
        raise ValueError(f"{key} is always written")
    path = fields_path()
    text = path.read_text(encoding="utf-8")
    if key not in (yaml.safe_load(text) or {}).get("fields", {}):
        raise KeyError(f"Unknown field: {key}")
    pattern = rf"(^  {re.escape(key)}:[ \t]*\r?\n(?:    .*\r?\n)*?    enabled:[ \t]*)(true|false)"
    text, count = re.subn(pattern, lambda m: m.group(1) + ("true" if enabled else "false"), text, count=1, flags=re.M)
    if not count:
        raise ValueError(f"No enabled flag found for {key}")
    path.write_text(text, encoding="utf-8")
    load_fields.cache_clear()


@lru_cache
def load_audit() -> dict[str, Any]:
    return _load_yaml(get_settings().audit_file)


@lru_cache
def load_categories() -> dict[str, Any]:
    try:
        return _load_yaml("categories.yaml")
    except FileNotFoundError:
        return {}


def enabled_fields(fields: dict[str, Any] | None = None) -> list[str]:
    fields = fields if fields is not None else load_fields()
    return [k for k, v in fields.items() if (v or {}).get("enabled")]


# Which pipeline stages each output field needs.
FIELD_STAGES: dict[str, set[str]] = {
    "website": set(),
    "business_name": {"snapshot"},
    "country": {"snapshot"},
    "state": {"snapshot"},
    "category": {"snapshot"},
    "sub_category": {"snapshot"},
    "business_type": {"snapshot"},
    "ecommerce": {"snapshot"},
    "visitors": {"search"},
    "avg_ticket_cost": {"snapshot"},
    "revenue": {"search"},
    "est_revenue": {"search", "snapshot"},
    "decision_makers": {"crawl", "people", "emails"},
    "support_mails": {"crawl"},
    "verified_email": {"verified_email"},
    "verified_email_outcome": {"verified_email"},
    "phone": {"crawl"},
    "social_handles": {"snapshot"},
    "reasons_of_outreach": {"snapshot", "audit"},
    "personalized_line": {"snapshot", "opener", "crawl", "people"},
    "email_message": {"snapshot", "opener", "crawl", "people"},
    "important_points": {"snapshot", "audit"},
}


def required_stages(fields: dict[str, Any] | None = None) -> set[str]:
    fields = fields if fields is not None else load_fields()
    stages: set[str] = set()
    for name in enabled_fields(fields):
        stages |= FIELD_STAGES.get(name, set())
    social = fields.get("social_handles") or {}
    if social.get("enabled") and social.get("search_missing"):
        stages.add("search")
    return stages
