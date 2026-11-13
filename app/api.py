"""FastAPI backend + static dashboard."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.config import LOCKED_FIELDS, get_settings, load_fields, set_field_enabled
from app.db import Repository
from app import email_templates
from app.email_check import EmailVerificationService
from app.logging_setup import setup_logging
from app.output_writer import OutputWriter
from app.pipeline import niches
from app.pipeline.exporter import (
    build_rows, build_verified_workbook, build_workbook, to_csv_bytes, verified_csv_bytes,
)
from app.pipeline.input_processor import import_businesses
from app.pipeline.orchestrator import EnrichmentEngine

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"
OUTPUT_DIR = Path(__file__).resolve().parent.parent / "EnrichedData"


class JobManager:
    def __init__(self, engine: EnrichmentEngine):
        self.engine = engine
        self.tasks: dict[int, asyncio.Task] = {}
        self.stops: dict[int, asyncio.Event] = {}
        self.stop_status: dict[int, str] = {}
        self.writers: dict[int, OutputWriter] = {}

    def output_path(self, job_id: int) -> Path:
        job = self.engine.repo.get_job(job_id)
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(job.filename).stem).strip("_")[:80] or "leads"
        return OUTPUT_DIR / f"{stem}_job_{job_id}.xlsx"

    def is_running(self, job_id: int) -> bool:
        task = self.tasks.get(job_id)
        return task is not None and not task.done()

    def start(self, job_id: int) -> bool:
        if self.is_running(job_id):
            return False
        if any(not task.done() for task in self.tasks.values()):
            raise ValueError("Stop the active run before starting another file")
        engine = EnrichmentEngine(self.engine.settings, self.engine.repo)
        writer = OutputWriter(engine.repo, job_id, self.output_path(job_id), engine.fields,
                              min_interval=engine.settings.output_save_interval)
        self.writers[job_id] = writer

        def row_done(business_id: int, row_index: int) -> None:
            writer.mark_dirty()
            writer.save()

        engine.on_row_done = row_done
        stop = asyncio.Event()
        self.stops[job_id] = stop
        self.stop_status.pop(job_id, None)
        task = asyncio.create_task(self._run(job_id, engine, writer, stop))

        def _done(t: asyncio.Task) -> None:
            if not t.cancelled() and t.exception():
                log.error("Job %s crashed: %r", job_id, t.exception())

        task.add_done_callback(_done)
        self.tasks[job_id] = task
        return True

    async def _run(self, job_id: int, engine: EnrichmentEngine, writer: OutputWriter,
                   stop: asyncio.Event) -> None:
        try:
            writer.mark_dirty()
            await asyncio.to_thread(writer.save, force=True)
            await engine.run_job(job_id, stop)
        except asyncio.CancelledError:
            status = self.stop_status.pop(job_id, "paused")
            engine.repo.set_job_status(job_id, status)
            engine.repo.add_log(job_id, f"Enrichment {status}")
            raise
        except Exception as exc:
            engine.repo.set_job_status(job_id, "failed")
            engine.repo.add_log(job_id, f"Run failed: {type(exc).__name__}: {exc}", "ERROR")
            raise
        finally:
            try:
                writer.mark_dirty()
                await asyncio.to_thread(writer.save, force=True)
                engine.repo.add_log(job_id, f"Output save failed: {writer.last_error}" if writer.last_error
                                    else f"Output saved: {writer.out_path}", "ERROR" if writer.last_error else "INFO")
            finally:
                await engine.aclose()

    async def _interrupt(self, job_id: int, status: str) -> bool:
        task = self.tasks.get(job_id)
        stop = self.stops.get(job_id)
        if not task or task.done() or not stop:
            return False
        self.stop_status[job_id] = status
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return True

    async def pause(self, job_id: int) -> bool:
        return await self._interrupt(job_id, "paused")

    async def cancel(self, job_id: int) -> bool:
        return await self._interrupt(job_id, "cancelled")

    async def shutdown(self) -> None:
        for stop in self.stops.values():
            stop.set()
        running = [t for t in self.tasks.values() if not t.done()]
        if running:
            _, pending = await asyncio.wait(running, timeout=20)
            for task in pending:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    setup_logging(settings.log_dir)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    repo = Repository(settings.database_url)
    engine = EnrichmentEngine(settings, repo)
    manager = JobManager(engine)
    app.state.repo, app.state.engine, app.state.manager, app.state.settings = repo, engine, manager, settings
    app.state.verifier = EmailVerificationService(settings, repo, engine.http, engine.dns)
    app.state.verify_tasks = {}
    app.state.port25 = None
    for job_id in repo.jobs_with_status("running"):
        repo.set_job_status(job_id, "paused")
        log.info("Interrupted job %s paused; explicit start required", job_id)
    yield
    for task in app.state.verify_tasks.values():
        task.cancel()
    await manager.shutdown()
    await engine.aclose()


app = FastAPI(title="Lead Enrichment Engine", version="0.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _repo() -> Repository:
    return app.state.repo


def _job_or_404(job_id: int):
    job = _repo().get_job(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    return job


def _job_dict(job) -> dict:
    manager = app.state.manager
    output = manager.output_path(job.id)
    writer = manager.writers.get(job.id)
    return {
        "id": job.id, "filename": job.filename, "status": job.status,
        "running": app.state.manager.is_running(job.id), "total_rows": job.total_rows,
        "duplicates": job.duplicates, "created_at": job.created_at.isoformat() if job.created_at else None,
        "column_map": job.column_map,
        "output_path": str(output), "output_available": output.is_file(),
        "output_error": writer.last_error if writer else None,
    }


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health() -> dict:
    s = app.state.settings
    return {"ok": True, "search_engines": [e.name for e in app.state.engine.search.engines] if app.state.engine.search else [],
            "smtp_verify_enabled": s.smtp_verify_enabled, "use_playwright": s.use_playwright}


@app.post("/api/jobs")
async def upload(file: UploadFile = File(...)) -> dict:
    settings = app.state.settings
    filename = Path(file.filename or "upload").name
    if not re.search(r"\.(xlsx|xlsm|csv)$", filename, re.I):
        raise HTTPException(400, "Upload an .xlsx or .csv file")
    data = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"File larger than {settings.max_upload_mb} MB")
    try:
        imported = await asyncio.to_thread(import_businesses, data, filename, settings.default_country)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # malformed spreadsheets raise many exception types
        raise HTTPException(400, f"Could not read file: {type(exc).__name__}") from exc
    job = _repo().create_job(filename, imported.columns, imported.column_map, imported.rows,
                             imported.businesses, imported.duplicates)
    _repo().add_log(job.id, f"Businesses imported: {len(imported.businesses)} "
                            f"({len(imported.duplicates)} duplicates removed)")
    return {**_job_dict(job), "imported": len(imported.businesses), "unique": imported.unique_count}


@app.get("/api/jobs")
def list_jobs() -> list[dict]:
    return [_job_dict(j) for j in _repo().list_jobs()]


@app.get("/api/jobs/{job_id}")
def job_detail(job_id: int) -> dict:
    job = _job_or_404(job_id)
    return {**_job_dict(job), "stats": _repo().job_stats(job_id)}


@app.post("/api/jobs/{job_id}/start")
async def start_job(job_id: int) -> dict:
    job = _job_or_404(job_id)
    if job.status == "cancelled":
        raise HTTPException(409, "This run was cancelled. Upload the file again to start a new run.")
    started = _niche_call(app.state.manager.start, job_id)
    return {"started": started}


@app.get("/api/jobs/{job_id}/output")
def job_output(job_id: int) -> FileResponse:
    _job_or_404(job_id)
    output = app.state.manager.output_path(job_id)
    if not output.is_file():
        raise HTTPException(404, "Output has not been saved yet")
    return FileResponse(output, filename=output.name,
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.post("/api/jobs/{job_id}/pause")
async def pause_job(job_id: int) -> dict:
    _job_or_404(job_id)
    return {"pausing": await app.state.manager.pause(job_id)}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: int) -> dict:
    _job_or_404(job_id)
    return {"cancelled": await app.state.manager.cancel(job_id)}


@app.post("/api/jobs/{job_id}/retry-failed")
def retry_failed(job_id: int) -> dict:
    _job_or_404(job_id)
    return {"reset": _repo().retry_failed(job_id)}


@app.post("/api/jobs/{job_id}/recheck-skipped")
def recheck_skipped(job_id: int) -> dict:
    _job_or_404(job_id)
    if app.state.manager.is_running(job_id):
        raise HTTPException(409, "Pause the job first")
    return {"reset": _repo().reset_skipped(job_id)}


# ----------------------------------------------------------------------------- niches

class NicheBody(BaseModel):
    domain: str | None = Field(default=None, max_length=80)
    niche: str | None = Field(default=None, max_length=80)


class NicheSelectionBody(NicheBody):
    targets: list[NicheBody] | None = Field(default=None, max_length=200)


class GroupsBody(BaseModel):
    groups: dict[str, str] = Field(max_length=30)


class EcommerceOnlyBody(BaseModel):
    enabled: bool


def _niche_call(fn, *args):  # noqa: ANN001, ANN202
    try:
        return fn(*args)
    except KeyError as exc:
        raise HTTPException(404, str(exc.args[0] if exc.args else exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/niches")
def niche_catalog() -> dict:
    return niches.catalog()


@app.put("/api/niches/active")
def niche_set_active(body: NicheSelectionBody) -> dict:
    if body.targets is not None:
        return {"targets": _niche_call(niches.set_targets, [target.model_dump() for target in body.targets])}
    return {"active": _niche_call(niches.set_active, body.domain, body.niche)}


@app.post("/api/niches/custom")
def niche_add_custom(body: NicheBody) -> dict:
    if not body.domain or not body.niche:
        raise HTTPException(400, "Domain and niche name are required")
    return {"niche": _niche_call(niches.add_custom, body.domain, body.niche)}


@app.put("/api/niches/ecommerce-only")
def niche_set_ecommerce_only(body: EcommerceOnlyBody) -> dict:
    return {"ecommerce_only": niches.set_ecommerce_only(body.enabled)}


@app.delete("/api/niches/custom")
def niche_remove_custom(domain: str, niche: str) -> dict:
    _niche_call(niches.remove_custom, domain, niche)
    return {"ok": True}


@app.put("/api/niches/groups")
def niche_set_groups(body: GroupsBody) -> dict:
    return {"groups": _niche_call(niches.set_groups, body.groups)}


# ----------------------------------------------------------------------------- output columns + email templates

class EnabledBody(BaseModel):
    enabled: bool


class TemplateBody(BaseModel):
    name: str | None = Field(default=None, max_length=120)


class TemplateEditBody(BaseModel):
    original_name: str | None = Field(default=None, max_length=120)
    name: str = Field(max_length=200)
    tags: list[str] = Field(default_factory=list, max_length=40)
    message: str = Field(max_length=20000)


@app.get("/api/fields")
def list_fields() -> list[dict]:
    return [{"key": key, "label": (cfg or {}).get("label", key), "enabled": bool((cfg or {}).get("enabled")),
             "locked": key in LOCKED_FIELDS} for key, cfg in load_fields().items()]


@app.put("/api/fields/{key}")
def toggle_field(key: str, body: EnabledBody) -> dict:
    _niche_call(set_field_enabled, key, body.enabled)
    return {"key": key, "enabled": bool(load_fields()[key].get("enabled"))}


@app.get("/api/templates")
def list_templates() -> dict:
    data = email_templates.load_templates()
    for template in data["templates"]:
        template["unknown_placeholders"] = email_templates.unknown_placeholders(template["message"])
    return {**data, "placeholders": [{"key": k, "description": v} for k, v in email_templates.PLACEHOLDER_HELP.items()]}


@app.put("/api/templates")
def save_template(body: TemplateEditBody) -> dict:
    return _niche_call(email_templates.save_template, body.original_name, body.name, body.tags, body.message)


@app.delete("/api/templates")
def delete_template(name: str) -> dict:
    _niche_call(email_templates.delete_template, name)
    return {"ok": True}


@app.put("/api/templates/selected")
def select_template(body: TemplateBody) -> dict:
    return {"selected": _niche_call(email_templates.set_selected, body.name)}


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: int) -> dict:
    _job_or_404(job_id)
    if app.state.manager.is_running(job_id):
        raise HTTPException(409, "Pause the job before deleting it")
    _repo().delete_job(job_id)
    return {"deleted": True}


@app.get("/api/jobs/{job_id}/logs")
def job_logs(job_id: int, after_id: int = 0, limit: int = Query(200, le=1000)) -> list[dict]:
    return [{"id": e.id, "ts": e.ts.replace(tzinfo=dt.timezone.utc).astimezone().strftime("%H:%M:%S"),
             "level": e.level, "message": e.message}
            for e in _repo().get_logs(job_id, after_id, limit)]


@app.get("/api/jobs/{job_id}/logs/download")
def download_job_logs(job_id: int) -> Response:
    _job_or_404(job_id)
    lines = []
    cursor = -1
    while True:
        entries = _repo().get_logs(job_id, cursor, 1000)
        if not entries:
            break
        lines.extend(f"{entry.ts.isoformat()} [{entry.level}] {entry.message}" for entry in entries)
        cursor = entries[-1].id
    return Response("\n".join(lines), media_type="text/plain",
                    headers={"Content-Disposition": f'attachment; filename="job_{job_id}_logs.txt"'})


@app.get("/api/jobs/{job_id}/leads")
def job_leads(
    job_id: int,
    email_status: str | None = None,
    min_lead: float | None = None,
    max_website: float | None = None,
    dm_found: bool | None = None,
    status: str | None = None,
    q: str | None = None,
    limit: int = Query(100, le=1000),
    offset: int = 0,
) -> dict:
    _job_or_404(job_id)
    total, rows = _repo().query_leads(job_id, email_status=email_status or None, min_lead=min_lead,
                                      max_website=max_website, dm_found=dm_found, status=status or None,
                                      search=q, limit=limit, offset=offset)
    items = []
    for r in rows:
        res = r.result or {}
        items.append({
            "id": r.id, "row": r.row_index + 1, "name": r.business.get("name"), "category": r.business.get("category"),
            "city": r.business.get("city"), "status": r.status, "error": r.error,
            "website": res.get("official_website") or (r.website or {}).get("url") or "",
            "decision_maker": res.get("decision_maker_name", ""), "title": res.get("decision_maker_title", ""),
            "person_confidence": res.get("person_confidence", ""),
            "email": res.get("email", ""), "email_status": res.get("email_status", ""),
            "email_confidence": res.get("email_confidence", ""), "email_source": res.get("email_source", ""),
            "website_score": res.get("website_quality_score", ""), "lead_score": res.get("lead_quality_score", ""),
            "linkedin": res.get("decision_maker_linkedin") or res.get("linkedin_url", ""),
            "evidence": res.get("evidence_json"),
        })
    return {"total": total, "items": items}


@app.get("/api/jobs/{job_id}/export")
def export(job_id: int, format: str = Query("xlsx", pattern="^(xlsx|csv)$")) -> Response:
    job = _job_or_404(job_id)
    rows = [{"original": r.original, "business": r.business, "result": r.result, "emails": r.emails,
             "people": r.people, "status": r.status, "error": r.error}
            for r in _repo().job_businesses(job_id)]
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(job.filename).stem)[:60] or "leads"
    if format == "csv":
        return Response(to_csv_bytes(build_rows(job.original_columns, rows)), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="enriched_{stem}.csv"'})
    return Response(build_workbook(job.filename, job.original_columns, rows),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="enriched_{stem}.xlsx"'})


# ----------------------------------------------------------------------------- email verification

async def _port25_open() -> bool:
    """Can this machine reach mail servers on port 25? (Most home/cloud networks block it.)"""
    cached = app.state.port25
    if cached and cached[1] > dt.datetime.now() - dt.timedelta(minutes=10):
        return cached[0]
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection("gmail-smtp-in.l.google.com", 25), 8)
        writer.close()
        ok = True
    except (OSError, asyncio.TimeoutError):
        ok = False
    app.state.port25 = (ok, dt.datetime.now())
    return ok


@app.get("/api/verification/capabilities")
async def verification_capabilities() -> dict:
    s = app.state.settings
    return {
        "port25_open": await _port25_open(),
        "mail_from": s.smtp_mail_from,
        "helo_host": s.smtp_helo_host,
        "identity_configured": not s.smtp_mail_from.endswith("example.com") and "example.com" not in s.smtp_helo_host,
        "external": [e.name for e in app.state.verifier.external],
    }


@app.post("/api/jobs/{job_id}/verify")
async def start_verification(job_id: int, include_guesses: bool = True, use_smtp: bool = True) -> dict:
    _job_or_404(job_id)
    task = app.state.verify_tasks.get(job_id)
    if task and not task.done():
        return {"started": False}
    use_smtp = use_smtp and await _port25_open()
    app.state.verify_tasks[job_id] = asyncio.create_task(
        app.state.verifier.run(job_id, include_guesses=include_guesses, use_smtp=use_smtp))
    return {"started": True, "smtp": use_smtp}


@app.get("/api/jobs/{job_id}/verification")
def verification_status(job_id: int) -> dict:
    _job_or_404(job_id)
    p = app.state.verifier.progress.get(job_id)
    return {
        "running": bool(p and p.running), "total": p.total if p else None, "done": p.done if p else None,
        "error": p.error if p else None, "smtp_used": p.smtp_used if p else None,
        "summary": _repo().email_check_summary(job_id),
    }


@app.get("/api/jobs/{job_id}/verification/results")
def verification_results(job_id: int, recommendation: str | None = None, min_score: int | None = None,
                         q: str | None = None, limit: int = Query(100, le=1000), offset: int = 0) -> dict:
    _job_or_404(job_id)
    rows = _repo().email_checks(job_id, recommendation=recommendation or None, min_score=min_score, search=q)
    return {"total": len(rows), "items": [
        {"email": r.email, "business": r.result.get("business"), "person": r.result.get("person"),
         "origin": r.origin, "verdict": r.verdict, "recommendation": r.recommendation, "score": r.score,
         "mx": r.result.get("mx_status"), "spf": r.result.get("spf"), "dmarc": r.result.get("dmarc"),
         "smtp": r.result.get("provider_status") or r.result.get("smtp_status"),
         "role": r.result.get("role"), "free": r.result.get("free"), "disposable": r.result.get("disposable"),
         "reasons": r.result.get("reasons"), "detail": r.result.get("smtp_detail")}
        for r in rows[offset:offset + limit]]}


@app.get("/api/jobs/{job_id}/verification/export")
def verification_export(job_id: int, format: str = Query("xlsx", pattern="^(xlsx|csv)$"),
                        level: str = Query("caution", pattern="^(send|caution)$")) -> Response:
    job = _job_or_404(job_id)
    checks = [{"business_id": r.business_id, "email": r.email, "verdict": r.verdict,
               "recommendation": r.recommendation, "score": r.score, "result": r.result}
              for r in _repo().email_checks(job_id)]
    if not checks:
        raise HTTPException(409, "Run verification first")
    businesses = {r.id: {"business": r.business, "result": r.result} for r in _repo().job_businesses(job_id)}
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(job.filename).stem)[:60] or "leads"
    if format == "csv":
        return Response(verified_csv_bytes(checks, businesses, level), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="verified_{stem}.csv"'})
    return Response(build_verified_workbook(job.filename, checks, businesses, level),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="verified_{stem}.xlsx"'})
