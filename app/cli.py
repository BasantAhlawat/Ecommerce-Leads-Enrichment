"""Command line: run the whole pipeline without the web UI.

  python -m app.cli run leads.xlsx [--out leads_output.xlsx] [--limit 20] [--concurrency 4]
  python -m app.cli resume 3 [--out leads_output.xlsx]
  python -m app.cli export 3 --out enriched_leads.csv   (legacy multi-sheet export)
  python -m app.cli serve [--host 127.0.0.1] [--port 8000]

The output workbook (same rows as the input + the enabled columns from config/fields.yaml) is
re-saved after every finished row, so it can be watched while the job runs.
"""
from __future__ import annotations

import argparse
import asyncio
import signal
import sys
from pathlib import Path

from app.config import enabled_fields, get_settings, load_fields
from app.db import Repository
from app.email_check import EmailVerificationService
from app.logging_setup import setup_logging
from app.net import HttpClient
from app.output_writer import OutputWriter
from app.pipeline.exporter import (
    build_rows, build_verified_workbook, build_workbook, to_csv_bytes, verified_csv_bytes,
)
from app.pipeline.input_processor import import_businesses
from app.pipeline.orchestrator import EnrichmentEngine
from app.verification import DnsVerifier


def _export(repo: Repository, job_id: int, out: Path) -> None:
    job = repo.get_job(job_id)
    rows = [{"original": r.original, "business": r.business, "result": r.result, "emails": r.emails,
             "people": r.people, "status": r.status, "error": r.error}
            for r in repo.job_businesses(job_id)]
    if out.suffix.lower() == ".csv":
        out.write_bytes(to_csv_bytes(build_rows(job.original_columns, rows)))
    else:
        out.write_bytes(build_workbook(job.filename, job.original_columns, rows))
    print(f"Exported {len(rows)} rows -> {out}")


async def _run(repo: Repository, job_id: int, out: Path | None = None, concurrency: int | None = None) -> str:
    settings = get_settings()
    if concurrency:
        settings.business_concurrency = concurrency
    writer = OutputWriter(repo, job_id, out, load_fields(), min_interval=settings.output_save_interval) if out else None

    def row_done(_bid: int, row_index: int) -> None:
        if writer:
            writer.mark_dirty()
            if writer.save():
                print(f"  row {row_index + 1} done -> {out}")

    engine = EnrichmentEngine(settings, repo, on_row_done=row_done)
    stop = asyncio.Event()
    if sys.platform != "win32":
        asyncio.get_running_loop().add_signal_handler(signal.SIGINT, stop.set)
    print(f"Output columns: {', '.join(enabled_fields())}  |  stages: {', '.join(sorted(engine.stages)) or 'none'}")
    try:
        return await engine.run_job(job_id, stop)
    finally:
        await engine.aclose()
        await asyncio.sleep(0.3)  # let Playwright's driver pipes close before the loop shuts down
        if writer:
            writer.mark_dirty()
            writer.save(force=True)
            print(f"Output -> {out}" + (f"  (last error: {writer.last_error})" if writer.last_error else ""))
        stats = repo.job_stats(job_id)
        print({k: v for k, v in stats.items() if k != "by_status"})


async def _rescore(repo: Repository, job_id: int) -> int:
    engine = EnrichmentEngine(get_settings(), repo)
    try:
        return await engine.rescore_job(job_id)
    finally:
        await engine.aclose()


async def _verify(repo: Repository, job_id: int, include_guesses: bool, use_smtp: bool):
    settings = get_settings()
    http = HttpClient(settings)
    try:
        service = EmailVerificationService(settings, repo, http, DnsVerifier(settings))
        return await service.run(job_id, include_guesses=include_guesses, use_smtp=use_smtp)
    finally:
        await http.aclose()


def _export_verified(repo: Repository, job_id: int, out: Path, level: str) -> None:
    job = repo.get_job(job_id)
    checks = [{"business_id": r.business_id, "email": r.email, "verdict": r.verdict,
               "recommendation": r.recommendation, "score": r.score, "result": r.result}
              for r in repo.email_checks(job_id)]
    businesses = {r.id: {"business": r.business, "result": r.result} for r in repo.job_businesses(job_id)}
    if out.suffix.lower() == ".csv":
        out.write_bytes(verified_csv_bytes(checks, businesses, level))
    else:
        out.write_bytes(build_verified_workbook(job.filename, checks, businesses, level))
    print(f"Exported verified list -> {out}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="lead-enrichment")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="import a file and enrich it")
    p_run.add_argument("file", type=Path)
    p_run.add_argument("--out", type=Path, default=None, help="default: <input>_output.xlsx next to the input")
    p_run.add_argument("--limit", type=int, default=0, help="only the first N businesses (testing)")
    p_run.add_argument("--concurrency", type=int, default=0, help="parallel websites (default from settings)")
    p_resume = sub.add_parser("resume", help="continue an interrupted job")
    p_resume.add_argument("job_id", type=int)
    p_resume.add_argument("--out", type=Path, default=None)
    p_resume.add_argument("--concurrency", type=int, default=0)
    p_export = sub.add_parser("export", help="export a job (xlsx = filled input sheet; csv = legacy flat export)")
    p_export.add_argument("job_id", type=int)
    p_export.add_argument("--out", type=Path, default=Path("enriched_leads.xlsx"))
    p_export.add_argument("--legacy", action="store_true", help="multi-sheet legacy workbook instead of the filled sheet")
    p_rescore = sub.add_parser("rescore", help="re-apply cleaning/scoring rules to saved results (no web requests)")
    p_rescore.add_argument("job_id", type=int)
    p_rescore.add_argument("--out", type=Path, default=Path("enriched_leads.xlsx"))
    p_verify = sub.add_parser("verify", help="verify a job's emails and export the verified list")
    p_verify.add_argument("job_id", type=int)
    p_verify.add_argument("--out", type=Path, default=Path("verified_leads.xlsx"))
    p_verify.add_argument("--no-guesses", action="store_true", help="skip generated (guessed) addresses")
    p_verify.add_argument("--no-smtp", action="store_true", help="skip mailbox (SMTP) checks")
    p_verify.add_argument("--level", choices=["send", "caution"], default="caution")
    sub.add_parser("jobs", help="list jobs")
    p_serve = sub.add_parser("serve", help="start the web dashboard")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)

    settings = get_settings()
    setup_logging(settings.log_dir)
    if args.cmd == "serve":
        import uvicorn

        uvicorn.run("app.api:app", host=args.host, port=args.port)
        return
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    repo = Repository(settings.database_url)

    if args.cmd == "jobs":
        for job in repo.list_jobs():
            print(f"#{job.id}  {job.status:10}  {job.total_rows:6} rows  {job.filename}")
    elif args.cmd == "run":
        imported = import_businesses(args.file.read_bytes(), args.file.name, settings.default_country)
        rows, businesses = imported.rows, imported.businesses
        if args.limit:
            rows, businesses = rows[:args.limit], businesses[:args.limit]
        dups = {k: v for k, v in imported.duplicates.items() if k in {b.row_index for b in businesses}}
        job = repo.create_job(args.file.name, imported.columns, imported.column_map, rows, businesses, dups)
        out = args.out or args.file.with_name(f"{args.file.stem}_output.xlsx")
        print(f"Websites imported: {len(businesses)} ({len(dups)} duplicates) -> job #{job.id}")
        asyncio.run(_run(repo, job.id, out, args.concurrency or None))
    elif args.cmd == "resume":
        job = repo.get_job(args.job_id)
        out = args.out or Path(job.filename).with_name(f"{Path(job.filename).stem}_output.xlsx")
        asyncio.run(_run(repo, args.job_id, out, args.concurrency or None))
    elif args.cmd == "export":
        if args.legacy or args.out.suffix.lower() == ".csv":
            _export(repo, args.job_id, args.out)
        else:
            writer = OutputWriter(repo, args.job_id, args.out, load_fields())
            writer.mark_dirty()
            print(f"Exported -> {args.out}" if writer.save(force=True) else f"Export failed: {writer.last_error}")
    elif args.cmd == "rescore":
        print(f"Re-scored {asyncio.run(_rescore(repo, args.job_id))} businesses")
        _export(repo, args.job_id, args.out)
    elif args.cmd == "verify":
        progress = asyncio.run(_verify(repo, args.job_id, not args.no_guesses, not args.no_smtp))
        print({k: v for k, v in repo.email_check_summary(args.job_id).items()})
        if progress.error:
            print(progress.error)
        _export_verified(repo, args.job_id, args.out, args.level)


if __name__ == "__main__":
    main()
