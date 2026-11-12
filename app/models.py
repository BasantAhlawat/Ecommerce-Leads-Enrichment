"""Domain models shared by all pipeline stages."""
from __future__ import annotations

from pydantic import BaseModel, Field


class Evidence(BaseModel):
    value: str
    source: str  # URL, or a method marker such as "generated_from_pattern"
    source_type: str  # website | jsonld | pdf | search | linkedin | generated | input | dns | smtp
    snippet: str | None = None


class Business(BaseModel):
    row_index: int
    name: str
    name_key: str = ""
    category: str = ""
    address: str = ""
    city: str = ""
    country: str = ""
    phone: str = ""  # E.164 when parseable, otherwise cleaned raw
    phone_digits: str = ""
    website: str = ""
    domain: str = ""
    rating: float | None = None
    review_count: int | None = None
    maps_url: str = ""


class SocialProfile(BaseModel):
    platform: str  # linkedin_person | linkedin_company | facebook | instagram | x | youtube | tiktok
    url: str
    name: str | None = None
    title: str | None = None
    company: str | None = None
    source: str
    source_type: str


class PersonHit(BaseModel):
    """A single observation of a person (one page / one search result)."""

    name: str
    title: str | None = None
    role: str | None = None  # canonical title from roles.yaml
    source: str
    source_type: str
    snippet: str | None = None
    email: str | None = None
    linkedin_url: str | None = None
    signals: list[str] = Field(default_factory=list)


class Person(BaseModel):
    name: str
    first_name: str = ""
    last_name: str = ""
    title: str | None = None
    role: str | None = None
    email: str | None = None
    linkedin_url: str | None = None
    signals: list[str] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    confidence: float = 0.0
    role_rank: float = 0.0
    rank_score: float = 0.0


class EmailHit(BaseModel):
    email: str
    source: str
    source_type: str  # website | jsonld | pdf | search
    context: str | None = None


class EmailRecord(BaseModel):
    email: str
    domain: str
    kind: str = "unknown"  # personal | generic | unknown
    person_name: str | None = None
    source: str  # URL or generated_from_pattern / generated_guess
    source_type: str  # website | search | generated | jsonld | pdf
    pattern: str | None = None
    pattern_observed: bool = False
    status: str = "not_checked"
    status_detail: str | None = None
    signals: list[str] = Field(default_factory=list)
    confidence: float = 0.0


class HomepageSignals(BaseModel):
    url: str
    status: int = 0
    https: bool = False
    elapsed_ms: int = 0
    html_bytes: int = 0
    has_viewport: bool = False
    title: str = ""
    meta_description: str = ""
    generator: str = ""
    copyright_year: int | None = None
    has_tel_link: bool = False
    has_form: bool = False
    has_cta_text: bool = False
    table_layout: bool = False
    has_flash: bool = False
    jquery_version: str | None = None
    has_favicon: bool = False
    has_jsonld: bool = False


class CrawlPage(BaseModel):
    url: str
    depth: int
    status: int
    content_type: str = ""
    title: str = ""
    text_chars: int = 0


class CrawlResult(BaseModel):
    start_url: str
    final_url: str = ""
    domain: str = ""
    pages: list[CrawlPage] = Field(default_factory=list)
    emails: list[EmailHit] = Field(default_factory=list)
    phones: list[str] = Field(default_factory=list)
    people: list[PersonHit] = Field(default_factory=list)
    socials: list[SocialProfile] = Field(default_factory=list)
    org_names: list[str] = Field(default_factory=list)
    homepage: HomepageSignals | None = None
    access_blocked: bool = False  # site refuses automated access (401/403/429); not crawled further
    errors: list[str] = Field(default_factory=list)
    robots_skipped: int = 0


class WebsiteCandidate(BaseModel):
    url: str
    domain: str
    score: float
    reasons: list[str] = Field(default_factory=list)
    source: str = ""
    name_match: float = 0.0
    phone_on_homepage: bool = False


class WebsiteResult(BaseModel):
    url: str | None = None
    domain: str | None = None
    method: str = "none"  # input | search | none
    confidence: float = 0.0
    evidence: list[Evidence] = Field(default_factory=list)
    candidates: list[WebsiteCandidate] = Field(default_factory=list)
    socials: list[SocialProfile] = Field(default_factory=list)


class SearchResult(BaseModel):
    url: str
    title: str = ""
    snippet: str = ""
    engine: str = ""
    query: str = ""


# ----------------------------------------------------------------------------- e-commerce audit

class PlatformInfo(BaseModel):
    name: str = "unknown"  # shopify | woocommerce | bigcommerce | magento | wix | squarespace | ... | custom
    evidence: list[str] = Field(default_factory=list)
    currency: str = ""
    country: str = ""
    province: str = ""
    city: str = ""
    store_name: str = ""


class ProductSummary(BaseModel):
    url: str = ""
    title: str = ""
    price: float | None = None
    currency: str = ""
    description_words: int = 0
    image_count: int = 0
    image_urls: list[str] = Field(default_factory=list)
    has_video: bool = False
    variant_count: int = 0
    product_type: str = ""
    tags: list[str] = Field(default_factory=list)
    available: bool | None = None


class CatalogSummary(BaseModel):
    source: str = "none"  # shopify_json | woo_api | product_pages | none
    product_count: int = 0
    products: list[ProductSummary] = Field(default_factory=list)  # sampled
    prices: list[float] = Field(default_factory=list)
    currency: str = ""
    product_types: list[str] = Field(default_factory=list)
    median_price: float | None = None
    mean_price: float | None = None


class PageSnapshot(BaseModel):
    key: str  # home | collection | product | cart | contact | about | faq | shipping | returns | privacy | terms | robots | sitemap
    url: str
    status: int = 0
    elapsed_ms: int = 0
    html: str = ""  # not persisted; used only while the row is being processed
    title: str = ""
    text_chars: int = 0


class BusinessClassification(BaseModel):
    category: str = ""
    niche: str = ""
    business_types: list[str] = Field(default_factory=list)
    source: str = ""
    model: str = ""
    confidence: float | None = None
    explanation: str = ""
    evidence: list[Evidence] = Field(default_factory=list)


class PersonalizedOpener(BaseModel):
    text: str = ""
    strategy: str = ""
    source: str = ""
    model: str = ""
    confidence: float | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    explanation: str = ""


class EcommerceCheck(BaseModel):
    is_ecommerce: bool = False
    signals: list[str] = Field(default_factory=list)
    reason: str = ""


class SiteSnapshot(BaseModel):
    start_url: str
    final_url: str = ""
    domain: str = ""
    platform: PlatformInfo = Field(default_factory=PlatformInfo)
    catalog: CatalogSummary = Field(default_factory=CatalogSummary)
    pages: list[PageSnapshot] = Field(default_factory=list)
    internal_links: list[str] = Field(default_factory=list)
    socials: list[SocialProfile] = Field(default_factory=list)
    emails: list[str] = Field(default_factory=list)
    phones: list[str] = Field(default_factory=list)
    addresses: list[str] = Field(default_factory=list)
    has_robots: bool | None = None
    has_sitemap: bool | None = None
    access_blocked: bool = False
    errors: list[str] = Field(default_factory=list)
    classification: BusinessClassification | None = None
    ecommerce: EcommerceCheck | None = None
    personalized_opener: PersonalizedOpener | None = None

    def page(self, key: str) -> PageSnapshot | None:
        return next((p for p in self.pages if p.key == key and p.status and p.status < 400), None)

    def pages_of(self, key: str) -> list[PageSnapshot]:
        return [p for p in self.pages if p.key == key and p.status and p.status < 400]

    def all_html(self) -> str:
        return "\n".join(p.html for p in self.pages if p.html)


class ImageAnalysis(BaseModel):
    url: str
    bytes: int = 0
    width: int = 0
    height: int = 0
    sharpness: float | None = None
    format: str = ""
    stock_hint: bool = False
    ai_hint: bool = False
    error: str = ""


class ClickTiming(BaseModel):
    label: str
    from_url: str
    to_url: str = ""
    elapsed_ms: int = 0
    ok: bool = False
    error: str = ""


class BrowserMetrics(BaseModel):
    """Collected with Playwright. None = not measured."""
    profile: str = "mobile"  # mobile | desktop
    url: str = ""
    ok: bool = False
    error: str = ""
    ttfb_ms: int | None = None
    fcp_ms: int | None = None
    lcp_ms: int | None = None
    dcl_ms: int | None = None
    load_ms: int | None = None
    cls: float | None = None
    tbt_ms: int | None = None
    long_tasks: int | None = None
    image_count: int | None = None
    image_bytes: int | None = None
    slowest_image_ms: int | None = None
    images_without_dimensions: int | None = None
    images_not_lazy: int | None = None
    broken_images: int | None = None
    font_families: list[str] = Field(default_factory=list)
    font_bytes: int | None = None
    min_font_px: float | None = None
    small_tap_targets: int | None = None
    horizontal_overflow: bool | None = None
    console_errors: int | None = None
    failed_requests: int | None = None
    button_styles: int | None = None
    contrast_issues: int | None = None
    css_animations: int | None = None
    screenshot: str = ""
    clicks: list[ClickTiming] = Field(default_factory=list)
    add_to_cart_ok: bool | None = None
    cart_has_item: bool | None = None
    chat_widget_opened: bool | None = None
    chat_probe: dict | None = None
    visual_rating: dict | None = None


class AuditFinding(BaseModel):
    category: str
    check: str
    message: str
    severity: int = 2  # 1 minor .. 3 major
    evidence: str = ""  # URL or short metric string
    positive: bool = False  # what the store does well (not written to the reasons cell)


class AuditCategoryResult(BaseModel):
    key: str
    label: str
    priority: str
    score: int | None = None  # 0..100, higher = better
    findings: list[AuditFinding] = Field(default_factory=list)


class ImportantPoint(BaseModel):
    """One point from config/domains that the Business Type must have, with its status on this website."""
    key: str
    label: str
    required: bool = True
    status: str = "not checked"  # present | missing | not checked
    detail: str = ""
    severity: int = 0


class AuditReport(BaseModel):
    domain: str = ""
    platform: str = "unknown"
    business_domain: str = ""  # Category used to pick the domain file
    business_type: str = ""
    points: list[ImportantPoint] = Field(default_factory=list)
    categories: list[AuditCategoryResult] = Field(default_factory=list)
    browser: list[BrowserMetrics] = Field(default_factory=list)
    images: list[ImageAnalysis] = Field(default_factory=list)
    reasons_text: str = ""
    overall_score: int | None = None
    skipped: list[str] = Field(default_factory=list)  # checks that could not run (and why)

    def findings(self) -> list[AuditFinding]:
        return [f for c in self.categories for f in c.findings]


class Firmographics(BaseModel):
    country: str = ""
    state: str = ""
    city: str = ""
    category: str = ""
    sub_category: str = ""
    business_type: str = ""
    visitors: int | None = None
    visitors_source: str = ""
    revenue: str = ""
    revenue_source: str = ""
    est_revenue: str = ""
    est_revenue_source: str = ""  # search | formula
    avg_ticket: float | None = None
    currency: str = ""
    evidence: list[Evidence] = Field(default_factory=list)
    socials: list[SocialProfile] = Field(default_factory=list)

