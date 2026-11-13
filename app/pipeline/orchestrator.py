"""Pipeline orchestration with per-stage checkpoints (resume) and controlled concurrency."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Any, Callable

from app.config import Settings, load_audit, load_fields, load_scoring, required_stages
from app.db import Repository, utcnow
from app.models import (
    AuditReport, Business, CrawlResult, EmailHit, EmailRecord, Firmographics, Person, PersonHit, SiteSnapshot,
    SocialProfile, WebsiteResult,
)
from app.net import HttpClient
from app.pipeline.audit import AuditRunner
from app.pipeline.browser_audit import BrowserAuditor
from app.pipeline.classification import BusinessClassifier
from app.pipeline.business_types import BUSINESS_TYPES
from app.pipeline.ecommerce import detect_ecommerce
from app.pipeline.crawler import WebsiteCrawler
from app.pipeline.email_discovery import business_email_domain, choose_best, published_records
from app.pipeline.extractors import PeopleExtractor, valid_email
from app.pipeline.fields import (
    input_columns, prefilled_fields, resolve_fields, search_missing_socials, source_columns,
)
from app.pipeline import niches as niche_cfg
from app.pipeline.opener import OpenerGenerator
from app.pipeline.firmographics import estimate_revenue, location_from_site, traffic_and_revenue
from app.pipeline.normalizer import is_email_guess_site
from app.pipeline.person_discovery import (
    has_strong_decision_maker, merge_hits, people_to_hits, pick_decision_maker, rank_people,
)
from app.pipeline.roles import get_role_config
from app.pipeline.scoring import email_confidence, lead_quality_score, website_quality_score
from app.pipeline.site_sampler import SiteSampler
from app.pipeline.website_discovery import WebsiteDiscovery
from app.providers.base import BusinessContext, EnrichmentProvider
from app.providers.optional import load_optional_providers
from app.providers.public import (
    DNSProvider, EmailPatternProvider, LinkedInDiscoveryProvider, SearchProvider, SMTPProvider, WebsiteProvider,
)
from app.pipeline.verified_email import (
    DEFAULT_MAILBOXES, MillionVerifier, pick_verified_email, verification_candidates,
)
from app.search import SearchService
from app.verification import DnsVerifier, SmtpVerifier

log = logging.getLogger("enrichment")


class EnrichmentEngine:
    def __init__(self, settings: Settings, repo: Repository, *, http: HttpClient | None = None,
                 search: SearchService | None = None, dns: DnsVerifier | None = None,
                 smtp: SmtpVerifier | None = None, fields: dict[str, Any] | None = None,
                 audit_cfg: dict[str, Any] | None = None, on_row_done: Callable[[int, int], None] | None = None):
        self.settings = settings
        self.repo = repo
        self.http = http or HttpClient(settings)
        self.roles = get_role_config()
        self.scoring = load_scoring()
        self.fields = fields if fields is not None else load_fields()
        self.audit_cfg = audit_cfg if audit_cfg is not None else load_audit()
        self.stages = required_stages(self.fields)
        self.on_row_done = on_row_done
        self.extractor = PeopleExtractor(self.roles)
        need_search = settings.search_enabled and ("search" in self.stages or "people" in self.stages)
        if search is None and need_search:
            search = SearchService.from_settings(self.http, settings)
        self.search = search if settings.search_enabled else None
        self.discovery = WebsiteDiscovery(self.http, self.search, settings.website_accept_threshold)
        self.crawler = WebsiteCrawler(self.http, settings, self.extractor)
        self.sampler = SiteSampler(self.http, settings, self.audit_cfg)
        self.classifier = BusinessClassifier(self.audit_cfg.get("classification", {}), niche_cfg.taxonomy(),
                                             (self.fields.get("business_type") or {}).get("types", {}))
        self.target_niches: list[dict[str, str]] = []
        self.ecommerce_only = False
        self.input_columns: dict[str, str] = {}
        self.source_columns: dict[str, str] = {}
        self.niche_groups: dict[str, str] = {}
        self.opener = OpenerGenerator({**self.audit_cfg.get("classification", {}), **self.audit_cfg.get("opener", {})})
        browser_enabled = "audit" in self.stages and self.audit_cfg.get("browser", {}).get("enabled", True)
        self.browser = BrowserAuditor(settings, self.audit_cfg, http=self.http) if browser_enabled else None
        self.auditor = AuditRunner(self.http, settings, self.audit_cfg, browser=self.browser)
        self.dns = dns or DnsVerifier(settings)
        self.smtp = smtp or SmtpVerifier(settings, store=repo)
        self._crawl_sem = asyncio.Semaphore(max(1, settings.crawl_concurrency))

        self.website_provider = WebsiteProvider()
        self.search_provider = SearchProvider(self.search, self.extractor, self.roles) \
            if self.search and settings.public_web_search_enabled else None
        self.linkedin_provider = LinkedInDiscoveryProvider(self.search, self.roles) \
            if self.search and settings.linkedin_discovery_enabled else None
        self.pattern_provider = EmailPatternProvider()
        self.optional_providers: list[EnrichmentProvider] = load_optional_providers(settings, self.http)
        self.verifiers: list[EnrichmentProvider] = [DNSProvider(self.dns), SMTPProvider(self.smtp, self.dns, settings)]
        self.millionverifier = MillionVerifier(self.http, settings.millionverifier_api_key,
                                               settings.millionverifier_timeout, store=repo) \
            if settings.millionverifier_api_key else None

    async def aclose(self) -> None:
        if self.browser is not None:
            await self.browser.close()
        await self.http.aclose()

    # ------------------------------------------------------------------ offline re-scoring
    async def rescore_job(self, job_id: int) -> int:
        """Re-apply current cleaning/selection/scoring rules to completed rows using saved data only
        (no crawling or searching). Returns the number of rows updated."""
        count = 0
        job = self.repo.get_job(job_id)
        self.source_columns = source_columns(job.original_columns, self.fields) if job else {}
        for row in self.repo.job_businesses(job_id):
            if row.status != "completed" or row.website is None:
                continue
            business = Business(**row.business)
            ctx = BusinessContext(business=business, business_id=row.id, original=row.original or {},
                                  log=self._logger(job_id, row.id, business.name),
                                  category_key=self.roles.detect_category(business.category, business.name))
            website = WebsiteResult(**row.website)
            crawl = CrawlResult(**row.crawl) if row.crawl else None
            ctx.website, ctx.crawl, ctx.socials = website, crawl, list(website.socials)
            ctx.snapshot = SiteSnapshot(**row.snapshot) if row.snapshot else None
            ctx.audit = AuditReport(**row.audit) if row.audit else None
            ctx.firmographics = Firmographics(**row.firmographics) if row.firmographics else None
            ctx.email_domain = business_email_domain(ctx.domain, crawl.emails if crawl else [])

            saved_people = [Person(**p) for p in row.people or []]
            people = rank_people(merge_hits(people_to_hits(saved_people), self.roles, ctx.category_key, business.name),
                                 self.roles, ctx.category_key, self.scoring)
            ctx.people, ctx.decision_maker = people, pick_decision_maker(people)

            saved = [EmailRecord(**e) for e in row.emails or []]
            hits = [EmailHit(email=valid_email(e.email), source=e.source, source_type=e.source_type) for e in saved
                    if e.source_type in ("website", "pdf", "jsonld", "search") and not is_email_guess_site(e.source)
                    and valid_email(e.email)]
            records = {r.email: r for r in published_records(hits, people, ctx.email_domain)}
            dm = ctx.decision_maker
            if dm and not any(r.person_name == dm.name for r in records.values()):
                for r in await self.pattern_provider.find_email(dm, ctx):
                    records.setdefault(r.email, r)
            self.repo.update_business(row.id, people=[p.model_dump(mode="json") for p in people])
            await self._finalize(ctx, website, crawl, people, list(records.values()))
            count += 1
        return count

    # ------------------------------------------------------------------ job loop
    async def run_job(self, job_id: int, stop: asyncio.Event | None = None) -> str:
        stop = stop or asyncio.Event()
        self.repo.set_job_status(job_id, "running")
        self.target_niches = niche_cfg.get_targets()
        self.ecommerce_only = niche_cfg.get_ecommerce_only()
        job = self.repo.get_job(job_id)
        self.input_columns = input_columns(job.original_columns, self.fields) if job else {}
        self.source_columns = source_columns(job.original_columns, self.fields) if job else {}
        self.niche_groups = niche_cfg.get_groups()
        self.classifier.taxonomy = niche_cfg.taxonomy()
        labels = "; ".join(f"{target['domain']} / {target['niche']}" for target in self.target_niches)
        self.repo.add_log(job_id, "Enrichment started" + (
            f" - target niches: {labels} (match any; other niches are skipped)"
            if self.target_niches else " - no active niche (all niches)")
            + ("; only e-commerce websites" if self.ecommerce_only else "; all website types"))
        log.info("Job %s started", job_id)
        while not stop.is_set():
            ids = self.repo.pending_business_ids(job_id, self.settings.max_attempts)
            if not ids:
                break
            queue: asyncio.Queue[int] = asyncio.Queue()
            for business_id in ids:
                queue.put_nowait(business_id)

            async def worker() -> None:
                while not stop.is_set():
                    try:
                        business_id = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    await self.process_business(job_id, business_id)

            await asyncio.gather(*(worker() for _ in range(max(1, self.settings.business_concurrency))))
        remaining = self.repo.pending_business_ids(job_id, self.settings.max_attempts)
        status = "paused" if remaining else "completed"
        self.repo.set_job_status(job_id, status)
        self.repo.add_log(job_id, f"Enrichment {status}")
        log.info("Job %s %s", job_id, status)
        return status

    def _logger(self, job_id: int, business_id: int, name: str):
        def write(message: str, level: str = "INFO") -> None:
            line = f"{name} | {message}"
            log.log(logging.ERROR if level == "ERROR" else logging.INFO, line)
            try:
                self.repo.add_log(job_id, line, level, business_id)
            except Exception:  # logging must never break enrichment
                log.exception("Could not persist log line")
        return write

    # ------------------------------------------------------------------ one business
    async def process_business(self, job_id: int, business_id: int) -> None:
        row = self.repo.get_business(business_id)
        if row is None:
            return
        business = Business(**row.business)
        jlog = self._logger(job_id, business_id, business.name)
        ctx = BusinessContext(business=business, log=jlog, business_id=business_id, original=row.original or {},
                              category_key=self.roles.detect_category(business.category, business.name))
        try:
            await self._enrich(row, ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # one bad business must not stop the job
            attempts = (row.attempts or 0) + 1
            status = "failed" if attempts >= self.settings.max_attempts else "pending"
            self.repo.update_business(business_id, status=status, attempts=attempts,
                                      error=f"{type(exc).__name__}: {exc}"[:500])
            jlog(f"Error ({attempts}/{self.settings.max_attempts}): {type(exc).__name__}: {exc}", "ERROR")
            log.debug("Business %s failed", business_id, exc_info=True)

    async def _enrich(self, row, ctx: BusinessContext) -> None:
        b, jlog, bid = ctx.business, ctx.log, row.id
        update = lambda **kw: self.repo.update_business(bid, **kw)  # noqa: E731
        targets = self.target_niches
        ecommerce_only = self.ecommerce_only
        filtering = bool(targets or ecommerce_only)
        prefilled = prefilled_fields(row.original or {}, self.input_columns)
        ctx.fields = {k: {**v, "enabled": False} if k in prefilled else v for k, v in self.fields.items()}
        row_stages = required_stages(ctx.fields)
        stages = ctx.stages = row_stages | {"snapshot"} if filtering else row_stages
        defer_opener = "people" in stages  # generate after contact discovery so the recipient can be used
        jlog("Started" if not row.website else "Resuming")
        if prefilled:
            jlog("Kept from input (not looked up): " + ", ".join(
                self.fields[k].get("label", k) for k in self.fields if k in prefilled))
        if self._verify_enabled(self.fields) and stages.issubset({"verified_email"}):
            await self._verify_only_row(ctx, update)
            return

        # 1. Website discovery
        if row.website is None:
            update(status="discovering_website")
            website = await self.discovery.discover(b, jlog)
            update(website=website.model_dump(mode="json"), has_website=bool(website.url))
        else:
            website = WebsiteResult(**row.website)
        ctx.website = website
        ctx.socials = list(website.socials)

        # 2. Site snapshot + audit (e-commerce pages; HTML kept in memory only)
        snap: SiteSnapshot | None = None
        audit: AuditReport | None = None
        category = business_type = ""
        if website.url and ("snapshot" in stages or "audit" in stages):
            needs_audit = "audit" in stages and row.audit is None
            needs_snapshot_fields = "snapshot" in stages and (row.firmographics is None or row.snapshot is None)
            needs_opener = "opener" in stages and (row.snapshot or {}).get("personalized_opener") is None
            if needs_audit or needs_snapshot_fields or needs_opener:
                update(status="sampling")
                async with self._crawl_sem:
                    snap = await self.sampler.sample(website.url, jlog)
                snap.ecommerce = detect_ecommerce(snap)
                jlog(f"E-commerce: {'yes' if snap.ecommerce.is_ecommerce else 'no'} ({snap.ecommerce.reason})")
                saved = SiteSnapshot(**row.snapshot) if row.snapshot else None
                if saved and saved.classification and saved.classification.source != "unavailable" \
                        and (saved.classification.niche or not targets) \
                        and all(t in BUSINESS_TYPES for t in saved.classification.business_types):
                    snap.classification = saved.classification
                classification = await self.classifier.classify(snap, jlog)
                category, business_type = classification.category, ", ".join(classification.business_types)
                in_niche = niche_cfg.matches_filters(targets, ecommerce_only, classification, snap.ecommerce)[0]
                needs_audit = needs_audit and in_niche
                if saved:
                    snap.personalized_opener = saved.personalized_opener
                if "opener" in stages and in_niche and not defer_opener:
                    await self.opener.generate(snap, jlog)
                update(snapshot=_snapshot_summary(snap))
                if needs_audit:
                    update(status="auditing")
                    if targets:
                        target = next(target for target in targets if niche_cfg.matches(target, classification)[0])
                        profile = niche_cfg.niche_profile(target, self.niche_groups)
                    else:
                        profile = niche_cfg.niche_profile({"domain": category, "niche": business_type}, self.niche_groups)
                    jlog(f"Business type: {business_type or 'unknown'} ({category or 'no category'}) -> "
                         f"{len(profile.required)} required / {len(profile.recommended)} recommended points")
                    audit = await self.auditor.run(snap, job_id=row.job_id, row_index=row.row_index, log_fn=jlog,
                                                   profile=profile)
                    update(audit=audit.model_dump(mode="json"))
                    jlog(f"Audit: {audit.reasons_text[:300]}")
        if snap is None and row.snapshot:
            snap = SiteSnapshot(**row.snapshot)
        if filtering:
            ok, why = niche_cfg.matches_filters(targets, ecommerce_only, snap.classification if snap else None,
                                                snap.ecommerce if snap else None) \
                if website.url else (False, "no website found")
            if not ok:
                self._skip(ctx, website, snap, why)
                return
        if audit is None and row.audit:
            audit = AuditReport(**row.audit)

        # 3. Full crawl (people / emails)
        crawl: CrawlResult | None = None
        if "crawl" in stages:
            if website.url and row.crawl is None:
                update(status="crawling")
                async with self._crawl_sem:
                    crawl = await self.crawler.crawl(website.url, b.name, b.country or self.settings.default_country, jlog)
                update(crawl=crawl.model_dump(mode="json"))
                jlog(f"Crawled {len(crawl.pages)} page(s), {len(crawl.emails)} email(s), {len(crawl.people)} person mention(s)")
            elif row.crawl:
                crawl = CrawlResult(**row.crawl)
        ctx.crawl = crawl
        ctx.email_domain = business_email_domain(ctx.domain, crawl.emails if crawl else [])

        # 4. People
        people: list[Person] = []
        if "people" in stages:
            if row.people is None:
                update(status="finding_person")
                people = await self._find_people(ctx)
                update(people=[p.model_dump(mode="json") for p in people])
            else:
                people = rank_people([Person(**p) for p in row.people], self.roles, ctx.category_key, self.scoring)
        ctx.people = people
        ctx.decision_maker = pick_decision_maker(people)
        dm = ctx.decision_maker
        if "people" in stages:
            jlog(f"Found person: {dm.name} ({dm.title or dm.role})" if dm else "No decision-maker found")

        if snap is not None and "opener" in stages and defer_opener:
            await self.opener.generate(snap, jlog, recipient=dm)
            update(snapshot=_snapshot_summary(snap))

        # 5. Emails
        records: list[EmailRecord] = []
        if "emails" in stages:
            if row.emails is None:
                update(status="finding_email")
                records = await self._find_emails(ctx)
                update(emails=[r.model_dump(mode="json") for r in records])
            else:
                records = [EmailRecord(**r) for r in row.emails]

        # 6. Firmographics (location/category from the site, traffic/revenue from search)
        firmo: Firmographics | None = None
        if "snapshot" in stages or "search" in stages:
            if row.firmographics is None:
                update(status="firmographics")
                firmo = await self._firmographics(ctx, snap, jlog, category, business_type)
                update(firmographics=firmo.model_dump(mode="json"))
            else:
                firmo = Firmographics(**row.firmographics)
        ctx.snapshot, ctx.audit, ctx.firmographics = snap, audit, firmo
        await self._finalize(ctx, website, crawl, people, records)

    def _skip(self, ctx: BusinessContext, website: WebsiteResult, snap: SiteSnapshot | None, why: str) -> None:
        found = snap.classification if snap and snap.classification else None
        values = {"website": website.url or ctx.business.website or "",
                  "category": found.category if found else "",
                  "sub_category": found.niche if found else "",
                  "business_type": ", ".join(found.business_types) if found else ""}
        fields = {k: v for k, v in values.items() if ((ctx.fields or self.fields).get(k) or {}).get("enabled")}
        self.repo.update_business(ctx.business_id, status="skipped", error=f"Not target niche: {why}"[:500],
                                  fields=fields, enriched_at=utcnow())
        ctx.log(f"Skipped (outside selected niche/business-type filters): {why}")
        if self.on_row_done:
            try:
                self.on_row_done(ctx.business_id, ctx.business.row_index)
            except Exception:  # noqa: BLE001 - output writing must not fail the row
                log.exception("on_row_done callback failed")

    async def _firmographics(self, ctx: BusinessContext, snap: SiteSnapshot | None, jlog,  # noqa: ANN001
                             category: str = "", business_type: str = "") -> Firmographics:
        f = Firmographics()
        cfg = ctx.fields or self.fields
        stages = ctx.stages or self.stages
        if snap is not None:
            f.country, f.state, f.city, f.evidence = location_from_site(snap, "")
            if any((cfg.get(key) or {}).get("enabled") for key in ("category", "sub_category", "business_type")):
                classification = snap.classification or await self.classifier.classify(snap, jlog)
                if (cfg.get("category") or {}).get("enabled"):
                    f.category = classification.category
                if (cfg.get("sub_category") or {}).get("enabled"):
                    f.sub_category = classification.niche
                if (cfg.get("business_type") or {}).get("enabled"):
                    f.business_type = ", ".join(classification.business_types)
            if snap.classification:
                f.evidence.extend(snap.classification.evidence)
            f.avg_ticket = snap.catalog.median_price
            f.currency = snap.catalog.currency or snap.platform.currency
        brand = snap.platform.store_name if snap and snap.platform.store_name else ctx.business.name
        if "search" in stages and self.search is not None and any(
            cfg.get(key, {}).get("enabled") for key in ("visitors", "revenue", "est_revenue")
        ):
            found = await traffic_and_revenue(self.search, brand, ctx.domain or "", jlog)
            f.visitors, f.visitors_source = found.visitors, found.visitors_source
            f.revenue, f.revenue_source = found.revenue, found.revenue_source
            f.est_revenue, f.est_revenue_source = found.est_revenue, found.est_revenue_source
            f.evidence.extend(found.evidence)
            cr = float((cfg.get("est_revenue") or {}).get("conversion_rate", 0.015))
            estimate_revenue(f, f.avg_ticket, cr, f.currency)
            jlog(f"Firmographics: visitors={f.visitors or 'n/a'} revenue={f.revenue or 'n/a'} est={f.est_revenue or 'n/a'}")
        social_cfg = cfg.get("social_handles") or {}
        if social_cfg.get("enabled"):
            existing = [*(snap.socials if snap else []), *ctx.socials, *(ctx.crawl.socials if ctx.crawl else [])]
            f.socials = await search_missing_socials(self.search, brand, ctx.domain or "", existing, social_cfg, jlog)
        return f

    async def _finalize(self, ctx: BusinessContext, website: WebsiteResult, crawl: CrawlResult | None,
                        people: list[Person], records: list[EmailRecord]) -> None:
        """Verification, scoring and the final result row."""
        b, jlog, dm = ctx.business, ctx.log, ctx.decision_maker
        bid = ctx.business_id
        update = lambda **kw: self.repo.update_business(bid, **kw)  # noqa: E731

        # 7. Verification
        if records:
            update(status="verifying")
            for verifier in self.verifiers:
                await verifier.verify_emails(records, ctx)
        for rec in records:
            rec.confidence = email_confidence(rec, self.scoring)
        best = choose_best(records, dm)
        if best:
            jlog(f"Best email: {best.email} [{best.source_type}, {best.status}] confidence {best.confidence:.2f}")
        elif "emails" in (ctx.stages or self.stages):
            jlog("No email found")

        # 8. Scores + result
        audit = ctx.audit
        if audit is not None and audit.overall_score is not None:
            website_score = audit.overall_score
            issues = [f.message for f in audit.findings() if not f.positive][:10]
        else:
            website_score, issues = website_quality_score(crawl.homepage if crawl else None, self.scoring)
            if crawl and crawl.homepage is None:
                if crawl.access_blocked:
                    issues = ["not assessed: site blocks automated access"]
                elif crawl.errors:
                    website_score, issues = 0, [f"website broken/unreachable ({crawl.errors[0]})"]
        lead, reasons = lead_quality_score(
            b, website_missing=not website.url,
            website_score=website_score, category_key=ctx.category_key, decision_maker=dm, email=best,
            cfg=self.scoring,
        )
        result = build_result(ctx, people, dm, records, best, website_score, issues, lead, reasons)
        snap = ctx.snapshot
        fields = resolve_fields(
            ctx.fields or self.fields, business=b, snap=snap, audit=audit, firmo=ctx.firmographics, people=people, records=records,
            crawl_emails=[h.email for h in (crawl.emails if crawl else [])],
            crawl_phones=list(crawl.phones if crawl else []),
            socials=list(crawl.socials if crawl else []) + list(ctx.socials), decision_maker=dm,
        )
        if "verified_email" in fields or "verified_email_outcome" in fields:
            self._set_verified(fields, *await self._verified_email(ctx, fields))
        now = utcnow()
        update(
            status="completed", result=result, fields=fields, emails=[r.model_dump(mode="json") for r in records], error=None,
            dm_found=dm is not None, email_found=best is not None and best.source_type != "generated",
            email_status=best.status if best else None, email_confidence=best.confidence if best else None,
            lead_score=lead, website_score=website_score, enriched_at=now,
        )
        jlog(f"Completed: lead score {lead}, website score {website_score if website_score is not None else 'n/a'}")
        if self.on_row_done:
            try:
                self.on_row_done(bid, b.row_index)
            except Exception:  # noqa: BLE001 - output writing must not fail the row
                log.exception("on_row_done callback failed")

    @staticmethod
    def _verify_enabled(fields: dict[str, Any]) -> bool:
        return any((fields.get(k) or {}).get("enabled") for k in ("verified_email", "verified_email_outcome"))

    @staticmethod
    def _set_verified(fields: dict[str, Any], verified: str, outcome: str) -> None:
        if "verified_email" in fields:
            fields["verified_email"] = verified
        if "verified_email_outcome" in fields:
            fields["verified_email_outcome"] = outcome

    async def _verified_email(self, ctx: BusinessContext, resolved: dict[str, Any]) -> tuple[str, str]:
        """Verify the row's Decision Maker / Support Mails cells: looked up in this run, else taken from the input."""
        cfg = (ctx.fields or self.fields).get("verified_email") or {}

        def cell(key: str) -> str:
            if key in resolved:
                return str(resolved[key] or "")
            return str(ctx.original.get(self.source_columns.get(key, "")) or "")

        candidates = verification_candidates(cell("decision_makers"), cell("support_mails"),
                                             cfg.get("mailboxes") or DEFAULT_MAILBOXES)
        if not candidates:
            ctx.log("Verified email: no decision-maker or support email to verify")
            return "", "no email to verify"
        if self.millionverifier is None:
            ctx.log("Verified email: LEE_MILLIONVERIFIER_API_KEY not set, nothing verified")
            return "", "not checked: API key not set"
        verified, outcome = await pick_verified_email(candidates, self.millionverifier, cfg.get("accept") or ["ok"],
                                                      int(cfg.get("max_checks", 4)), ctx.log)
        ctx.log(f"Verified email: {verified or 'none verified'}")
        return verified, outcome

    async def _verify_only_row(self, ctx: BusinessContext, update) -> None:  # noqa: ANN001
        fields: dict[str, Any] = {"website": ctx.business.website or ""}
        fields.update({k: "" for k in ("verified_email", "verified_email_outcome")
                       if (ctx.fields.get(k) or {}).get("enabled")})
        if self._verify_enabled(ctx.fields):
            update(status="verifying")
            self._set_verified(fields, *await self._verified_email(ctx, {}))
        verified = fields.get("verified_email", "")
        update(status="completed", fields=fields, error=None, email_found=bool(verified),
               email_status="valid" if verified else None, email_confidence=1.0 if verified else None,
               enriched_at=utcnow())
        ctx.log(f"Completed: verified email {verified or 'not found'}")
        if self.on_row_done:
            try:
                self.on_row_done(ctx.business_id, ctx.business.row_index)
            except Exception:  # noqa: BLE001 - output writing must not fail the row
                log.exception("on_row_done callback failed")

    async def _find_people(self, ctx: BusinessContext) -> list[Person]:
        hits: list[PersonHit] = list(await self.website_provider.find_person(ctx))

        def rebuild() -> list[Person]:
            ranked = rank_people(merge_hits(hits, self.roles, ctx.category_key, ctx.business.name), self.roles,
                                 ctx.category_key, self.scoring)
            ctx.people = ranked
            ctx.decision_maker = pick_decision_maker(ranked)
            return ranked

        people = rebuild()
        if not has_strong_decision_maker(people):
            for provider in [self.search_provider, *self.optional_providers]:
                if provider:
                    hits.extend(await provider.find_person(ctx))
            people = rebuild()
        if self.linkedin_provider and (not ctx.decision_maker or not ctx.decision_maker.linkedin_url):
            hits.extend(await self.linkedin_provider.find_person(ctx))
            people = rebuild()
        return people

    async def _find_emails(self, ctx: BusinessContext) -> list[EmailRecord]:
        records: dict[str, EmailRecord] = {}

        def add(items: list[EmailRecord]) -> None:
            for r in items:
                records.setdefault(r.email, r)

        add(await self.website_provider.find_email(ctx.decision_maker, ctx))
        if not records and self.search_provider:
            add(await self.search_provider.find_email(ctx.decision_maker, ctx))
        published = len(records)
        dm = ctx.decision_maker
        dm_has_public = dm is not None and any(r.person_name == dm.name and r.source_type != "generated"
                                               for r in records.values())
        if dm and not dm_has_public:
            add(await self.pattern_provider.find_email(dm, ctx))
            for provider in self.optional_providers:
                add(await provider.find_email(dm, ctx))
        ctx.log(f"Emails: {published} published, {len(records) - published} generated")
        return list(records.values())


def _snapshot_summary(snap: SiteSnapshot) -> dict[str, Any]:
    """Persist the snapshot without page HTML (which can be megabytes per site)."""
    data = snap.model_dump(mode="json")
    for page in data.get("pages", []):
        page["html"] = ""
    return data


def _display_title(person: Person) -> str:
    """Credentials such as 'DDS' or 'Dr.' read better as their canonical role."""
    if person.role and (not person.title or len(person.title.strip(" .")) <= 3):
        return person.role if not person.title else f"{person.role} ({person.title})"
    return person.title or person.role or ""


def _social(socials: list[SocialProfile], platform: str) -> str:
    ranked = sorted((s for s in socials if s.platform == platform),
                    key=lambda s: {"website": 0, "input": 1}.get(s.source_type, 2))
    return ranked[0].url if ranked else ""


def build_result(ctx: BusinessContext, people: list[Person], dm: Person | None, records: list[EmailRecord],
                 best: EmailRecord | None, website_score: int | None, issues: list[str], lead: int,
                 reasons: list[str]) -> dict[str, Any]:
    website = ctx.website or WebsiteResult()
    crawl = ctx.crawl
    socials = list(crawl.socials if crawl else []) + list(ctx.socials)
    generated = [r for r in records if r.source_type == "generated" and dm and r.person_name == dm.name]
    published = [r for r in records if r.source_type != "generated"]

    sources: list[str] = []
    def add_source(url: str | None) -> None:  # noqa: E306
        if url and url.startswith("http") and url not in sources:
            sources.append(url)
    add_source(website.url)
    if dm:
        for ev in dm.evidence:
            add_source(ev.source)
    if best:
        add_source(best.source)
    for s in socials:
        add_source(s.source if s.source_type != "input" else None)

    evidence: dict[str, Any] = {
        "website": {"value": website.url, "source": website.evidence[0].source if website.evidence else None,
                    "source_type": website.method, "confidence": website.confidence,
                    "candidates": [c.model_dump() for c in website.candidates[:3]]},
    }
    if dm:
        first = dm.evidence[0] if dm.evidence else None
        evidence["person"] = {"value": dm.name, "source": first.source if first else None,
                              "source_type": first.source_type if first else None,
                              "signals": dm.signals, "confidence": dm.confidence,
                              "all_evidence": [e.model_dump() for e in dm.evidence]}
        evidence["title"] = {"value": dm.title or dm.role, "role": dm.role,
                             "source": first.source if first else None}
    if best:
        evidence["email"] = {"value": best.email, "source": best.source, "source_type": best.source_type,
                             "verification": best.status, "detail": best.status_detail, "pattern": best.pattern,
                             "signals": best.signals, "confidence": best.confidence}
    evidence["other_people"] = [{"name": p.name, "title": p.title, "role": p.role, "confidence": p.confidence,
                                 "source": p.evidence[0].source if p.evidence else None} for p in people[:8]
                                if not dm or p.name != dm.name]
    evidence["emails"] = [{"email": r.email, "source": r.source, "source_type": r.source_type, "status": r.status,
                           "confidence": r.confidence} for r in records[:15]]

    if best is None:
        email_source = ""
    elif best.source_type == "generated":
        email_source = best.source
    else:
        email_source = f"{best.source_type}: {best.source}"
    observed_pattern = next((r.pattern for r in generated if r.pattern_observed), None)
    return {
        "official_website": website.url or "",
        "domain": ctx.domain or "",
        "website_discovery_method": website.method,
        "website_confidence": website.confidence or "",
        "decision_maker_name": dm.name if dm else "",
        "decision_maker_title": _display_title(dm) if dm else "",
        "decision_maker_source": (dm.evidence[0].source if dm and dm.evidence else ""),
        "person_confidence": dm.confidence if dm else "",
        "email": best.email if best else "",
        "email_person": (best.person_name or ("(business mailbox)" if best.kind == "generic" else "")) if best else "",
        "email_source": email_source,
        "email_status": best.status if best else "",
        "email_confidence": best.confidence if best else "",
        "email_pattern": (best.pattern if best and best.pattern else observed_pattern) or "",
        "email_candidates": "; ".join(f"{r.email} ({r.pattern}, {r.status})" for r in generated[:6]),
        "all_public_emails": "; ".join(r.email for r in published),
        "decision_maker_linkedin": (dm.linkedin_url or "") if dm else "",
        "linkedin_url": _social(socials, "linkedin_company") or ((dm.linkedin_url or "") if dm else ""),
        "facebook_url": _social(socials, "facebook"),
        "instagram_url": _social(socials, "instagram"),
        "x_url": _social(socials, "x"),
        "youtube_url": _social(socials, "youtube"),
        "website_quality_score": website_score if website_score is not None else "",
        "website_issues": "; ".join(issues),
        "platform": ctx.snapshot.platform.name if ctx.snapshot else "",
        "reasons_of_outreach": ctx.audit.reasons_text if ctx.audit else "",
        "lead_quality_score": lead,
        "lead_quality_reasons": "; ".join(reasons),
        "source_urls": " ; ".join(sources[:15]),
        "evidence_json": evidence,
        "enriched_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
    }
