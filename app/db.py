"""Persistence (SQLite by default, any SQLAlchemy URL works, e.g. PostgreSQL)."""
from __future__ import annotations

import datetime as dt
from contextlib import contextmanager
from typing import Any, Iterator

from sqlalchemy import (
    JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, create_engine, event, func, select, update,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.models import Business

STATUSES = ["pending", "discovering_website", "sampling", "auditing", "crawling", "finding_person", "finding_email",
            "firmographics", "verifying", "completed", "cancelled", "failed", "skipped", "duplicate"]
IN_PROGRESS = ["discovering_website", "sampling", "auditing", "crawling", "finding_person", "finding_email",
               "firmographics", "verifying"]


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filename: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|running|paused|cancelled|completed
    original_columns: Mapped[list] = mapped_column(JSON, default=list)
    column_map: Mapped[dict] = mapped_column(JSON, default=dict)
    total_rows: Mapped[int] = mapped_column(Integer, default=0)
    duplicates: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class BusinessRow(Base):
    __tablename__ = "businesses"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    row_index: Mapped[int] = mapped_column(Integer)
    original: Mapped[dict] = mapped_column(JSON)
    business: Mapped[dict] = mapped_column(JSON)
    duplicate_of: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # stage checkpoints (resume skips stages that already have data)
    website: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    crawl: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    people: Mapped[list | None] = mapped_column(JSON, nullable=True)
    emails: Mapped[list | None] = mapped_column(JSON, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # SiteSnapshot without page HTML
    audit: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # AuditReport
    firmographics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    fields: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # resolved output columns
    # denormalized summary for filtering/stats
    has_website: Mapped[bool] = mapped_column(Boolean, default=False)
    dm_found: Mapped[bool] = mapped_column(Boolean, default=False)
    email_found: Mapped[bool] = mapped_column(Boolean, default=False)
    email_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    email_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    lead_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    website_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    enriched_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class LogEntry(Base):
    __tablename__ = "logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(Integer, index=True)
    business_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    level: Mapped[str] = mapped_column(String(10), default="INFO")
    message: Mapped[str] = mapped_column(Text)


class DomainSmtp(Base):
    __tablename__ = "domain_smtp"
    domain: Mapped[str] = mapped_column(String(255), primary_key=True)
    accept_all: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    checked_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class EmailVerification(Base):
    __tablename__ = "email_verifications"
    email: Mapped[str] = mapped_column(String(320), primary_key=True)
    status: Mapped[str] = mapped_column(String(32))
    detail: Mapped[str] = mapped_column(Text, default="")
    checked_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class EmailCheckRow(Base):
    __tablename__ = "email_checks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(Integer, index=True)
    business_id: Mapped[int] = mapped_column(Integer, index=True)
    email: Mapped[str] = mapped_column(String(320))
    origin: Mapped[str] = mapped_column(String(32))
    result: Mapped[dict] = mapped_column(JSON)
    verdict: Mapped[str] = mapped_column(String(16), index=True)
    recommendation: Mapped[str] = mapped_column(String(32), index=True)
    score: Mapped[int] = mapped_column(Integer, index=True)
    checked_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class Repository:
    def __init__(self, database_url: str):
        connect_args = {"check_same_thread": False, "timeout": 30} if database_url.startswith("sqlite") else {}
        self.engine = create_engine(database_url, connect_args=connect_args, pool_pre_ping=True)
        if database_url.startswith("sqlite"):
            @event.listens_for(self.engine, "connect")
            def _sqlite_pragmas(dbapi_conn, _record):  # noqa: ANN001
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)
        Base.metadata.create_all(self.engine)
        self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after a database was created (create_all never alters tables)."""
        from sqlalchemy import inspect, text

        existing = {c["name"] for c in inspect(self.engine).get_columns("businesses")}
        with self.engine.begin() as conn:
            for name in ("snapshot", "audit", "firmographics", "fields"):
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE businesses ADD COLUMN {name} JSON"))

    @contextmanager
    def session(self) -> Iterator[Session]:
        with self._sessions() as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    # ------------------------------------------------------------------ jobs
    def create_job(self, filename: str, columns: list[str], column_map: dict, rows: list[dict],
                   businesses: list[Business], duplicates: dict[int, int]) -> Job:
        with self.session() as s:
            job = Job(filename=filename, original_columns=columns, column_map=column_map,
                      total_rows=len(businesses), duplicates=len(duplicates))
            s.add(job)
            s.flush()
            s.add_all([
                BusinessRow(job_id=job.id, row_index=b.row_index, original=row, business=b.model_dump(),
                            duplicate_of=duplicates.get(b.row_index),
                            status="duplicate" if b.row_index in duplicates else "pending")
                for row, b in zip(rows, businesses)
            ])
            return job

    def get_job(self, job_id: int) -> Job | None:
        with self.session() as s:
            return s.get(Job, job_id)

    def list_jobs(self) -> list[Job]:
        with self.session() as s:
            return list(s.scalars(select(Job).order_by(Job.id.desc())))

    def set_job_status(self, job_id: int, status: str) -> None:
        with self.session() as s:
            s.execute(update(Job).where(Job.id == job_id).values(status=status, updated_at=utcnow()))

    def jobs_with_status(self, status: str) -> list[int]:
        with self.session() as s:
            return list(s.scalars(select(Job.id).where(Job.status == status)))

    def delete_job(self, job_id: int) -> None:
        with self.session() as s:
            s.query(EmailCheckRow).filter(EmailCheckRow.job_id == job_id).delete()
            s.query(LogEntry).filter(LogEntry.job_id == job_id).delete()
            s.query(BusinessRow).filter(BusinessRow.job_id == job_id).delete()
            s.query(Job).filter(Job.id == job_id).delete()

    # ------------------------------------------------------------------ businesses
    def pending_business_ids(self, job_id: int, max_attempts: int) -> list[int]:
        with self.session() as s:
            return list(s.scalars(
                select(BusinessRow.id)
                .where(BusinessRow.job_id == job_id,
                       BusinessRow.status.in_(["pending", *IN_PROGRESS]),
                       BusinessRow.attempts < max_attempts)
                .order_by(BusinessRow.row_index)
            ))

    def get_business(self, business_id: int) -> BusinessRow | None:
        with self.session() as s:
            return s.get(BusinessRow, business_id)

    def update_business(self, business_id: int, **values: Any) -> None:
        values["updated_at"] = utcnow()
        with self.session() as s:
            s.execute(update(BusinessRow).where(BusinessRow.id == business_id).values(**values))

    def retry_failed(self, job_id: int) -> int:
        with self.session() as s:
            res = s.execute(update(BusinessRow).where(BusinessRow.job_id == job_id, BusinessRow.status == "failed")
                            .values(status="pending", attempts=0, error=None))
            return res.rowcount or 0

    def reset_skipped(self, job_id: int) -> int:
        with self.session() as s:
            res = s.execute(update(BusinessRow).where(BusinessRow.job_id == job_id, BusinessRow.status == "skipped")
                            .values(status="pending", attempts=0, error=None, audit=None, firmographics=None,
                                    fields=None, result=None))
            return res.rowcount or 0

    def job_businesses(self, job_id: int, include_duplicates: bool = False) -> list[BusinessRow]:
        with self.session() as s:
            q = select(BusinessRow).where(BusinessRow.job_id == job_id)
            if not include_duplicates:
                q = q.where(BusinessRow.status != "duplicate")
            return list(s.scalars(q.order_by(BusinessRow.row_index)))

    def query_leads(self, job_id: int, *, email_status: str | None = None, min_lead: float | None = None,
                    max_website: float | None = None, dm_found: bool | None = None, status: str | None = None,
                    search: str | None = None, limit: int = 100, offset: int = 0) -> tuple[int, list[BusinessRow]]:
        with self.session() as s:
            q = select(BusinessRow).where(BusinessRow.job_id == job_id, BusinessRow.status != "duplicate")
            if email_status == "verified":
                q = q.where(BusinessRow.email_status == "valid")
            elif email_status == "public":
                q = q.where(BusinessRow.email_found.is_(True))
            elif email_status:
                q = q.where(BusinessRow.email_status == email_status)
            if min_lead is not None:
                q = q.where(BusinessRow.lead_score >= min_lead)
            if max_website is not None:
                q = q.where(BusinessRow.website_score < max_website)
            if dm_found is not None:
                q = q.where(BusinessRow.dm_found.is_(dm_found))
            if status:
                q = q.where(BusinessRow.status == status)
            rows = list(s.scalars(q.order_by(BusinessRow.lead_score.desc().nulls_last(), BusinessRow.row_index)))
        if search:
            needle = search.lower()
            rows = [r for r in rows if needle in (r.business.get("name", "") or "").lower()]
        return len(rows), rows[offset:offset + limit]

    def job_stats(self, job_id: int) -> dict[str, Any]:
        with self.session() as s:
            base = select(func.count()).select_from(BusinessRow).where(BusinessRow.job_id == job_id)
            non_dup = base.where(BusinessRow.status != "duplicate")
            count = lambda q: s.scalar(q) or 0  # noqa: E731
            by_status = dict(s.execute(
                select(BusinessRow.status, func.count()).where(BusinessRow.job_id == job_id).group_by(BusinessRow.status)
            ).all())
            total = count(non_dup)
            done = by_status.get("completed", 0) + by_status.get("failed", 0) + by_status.get("skipped", 0)
            return {
                "businesses": total,
                "duplicates": by_status.get("duplicate", 0),
                "by_status": by_status,
                "website_discovered": count(non_dup.where(BusinessRow.has_website.is_(True))),
                "people_discovered": count(non_dup.where(BusinessRow.dm_found.is_(True))),
                "emails_found": count(non_dup.where(BusinessRow.email_found.is_(True))),
                "emails_verified": count(non_dup.where(BusinessRow.email_status == "valid")),
                "accept_all": count(non_dup.where(BusinessRow.email_status == "accept_all")),
                "unknown": count(non_dup.where(BusinessRow.email_status.in_(["unknown", "temporary_failure", "blocked"]))),
                "completed": by_status.get("completed", 0),
                "failed": by_status.get("failed", 0),
                "skipped": by_status.get("skipped", 0),
                "progress": round(100 * done / total, 1) if total else 0.0,
            }

    # ------------------------------------------------------------------ logs
    def add_log(self, job_id: int, message: str, level: str = "INFO", business_id: int | None = None) -> None:
        with self.session() as s:
            s.add(LogEntry(job_id=job_id, business_id=business_id, level=level, message=message[:2000]))

    def get_logs(self, job_id: int, after_id: int = 0, limit: int = 200) -> list[LogEntry]:
        with self.session() as s:
            if after_id:
                q = select(LogEntry).where(LogEntry.job_id == job_id, LogEntry.id > after_id).order_by(LogEntry.id).limit(limit)
                return list(s.scalars(q))
            q = select(LogEntry).where(LogEntry.job_id == job_id).order_by(LogEntry.id.desc()).limit(limit)
            return list(reversed(list(s.scalars(q))))

    # ------------------------------------------------------------------ SMTP cache (SmtpStore protocol)
    cache_days: int = 7

    def get_email_verification(self, email: str) -> tuple[str, str] | None:
        with self.session() as s:
            row = s.get(EmailVerification, email)
            if not row or row.checked_at < utcnow() - dt.timedelta(days=self.cache_days):
                return None
            return row.status, row.detail

    def set_email_verification(self, email: str, status: str, detail: str) -> None:
        with self.session() as s:
            row = s.get(EmailVerification, email)
            if row:
                row.status, row.detail, row.checked_at = status, detail, utcnow()
            else:
                s.add(EmailVerification(email=email, status=status, detail=detail))

    def get_domain_smtp(self, domain: str) -> dict | None:
        with self.session() as s:
            row = s.get(DomainSmtp, domain)
            if not row or row.checked_at < utcnow() - dt.timedelta(days=self.cache_days):
                return None
            return {"accept_all": row.accept_all, "blocked": row.blocked}

    def set_domain_smtp(self, domain: str, accept_all: bool | None, blocked: bool) -> None:
        with self.session() as s:
            row = s.get(DomainSmtp, domain)
            if row:
                row.accept_all, row.blocked, row.checked_at = accept_all, blocked, utcnow()
            else:
                s.add(DomainSmtp(domain=domain, accept_all=accept_all, blocked=blocked))

    # ------------------------------------------------------------------ email verification tab
    def clear_email_checks(self, job_id: int) -> None:
        with self.session() as s:
            s.query(EmailCheckRow).filter(EmailCheckRow.job_id == job_id).delete()

    def add_email_check(self, job_id: int, business_id: int, email: str, origin: str, result: dict,
                        verdict: str, recommendation: str, score: int) -> None:
        with self.session() as s:
            s.add(EmailCheckRow(job_id=job_id, business_id=business_id, email=email, origin=origin, result=result,
                                verdict=verdict, recommendation=recommendation, score=score))

    def email_checks(self, job_id: int, *, recommendation: str | None = None, min_score: int | None = None,
                     search: str | None = None) -> list[EmailCheckRow]:
        with self.session() as s:
            q = select(EmailCheckRow).where(EmailCheckRow.job_id == job_id)
            if recommendation == "keep":
                q = q.where(EmailCheckRow.recommendation.in_(["Send", "Send with caution"]))
            elif recommendation:
                q = q.where(EmailCheckRow.recommendation == recommendation)
            if min_score is not None:
                q = q.where(EmailCheckRow.score >= min_score)
            rows = list(s.scalars(q.order_by(EmailCheckRow.score.desc(), EmailCheckRow.id)))
        if search:
            needle = search.lower()
            rows = [r for r in rows if needle in r.email or needle in (r.result.get("business") or "").lower()]
        return rows

    def email_check_summary(self, job_id: int) -> dict[str, Any]:
        with self.session() as s:
            by_rec = dict(s.execute(select(EmailCheckRow.recommendation, func.count())
                                    .where(EmailCheckRow.job_id == job_id).group_by(EmailCheckRow.recommendation)).all())
            by_verdict = dict(s.execute(select(EmailCheckRow.verdict, func.count())
                                        .where(EmailCheckRow.job_id == job_id).group_by(EmailCheckRow.verdict)).all())
            businesses = s.scalar(select(func.count(func.distinct(EmailCheckRow.business_id)))
                                  .where(EmailCheckRow.job_id == job_id,
                                         EmailCheckRow.recommendation.in_(["Send", "Send with caution"]))) or 0
        return {"total": sum(by_rec.values()), "by_recommendation": by_rec, "by_verdict": by_verdict,
                "businesses_with_usable_email": businesses}
