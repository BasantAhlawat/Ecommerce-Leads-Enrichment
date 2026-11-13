import time
from pathlib import Path

import httpx
import openpyxl
from fastapi.testclient import TestClient

import asyncio
from types import SimpleNamespace
import app.api as api_module
from app.config import get_settings
from app.db import Repository
from app.net import HttpClient
from app.pipeline.input_processor import import_businesses
from app.pipeline.orchestrator import EnrichmentEngine
from app.verification import DnsVerifier, MxResult
from tests.test_pipeline import CSV, site_handler


def test_dashboard_startup_pauses_interrupted_jobs_without_running(settings, monkeypatch):
    settings.auto_resume = True
    repo = Repository(settings.database_url)
    imported = import_businesses(CSV.encode(), "leads.csv")
    job = repo.create_job("leads.csv", imported.columns, imported.column_map, imported.rows,
                          imported.businesses, imported.duplicates)
    repo.set_job_status(job.id, "running")
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)

    def unexpected_start(manager, job_id):
        raise AssertionError("Dashboard startup must not start enrichment")

    monkeypatch.setattr(api_module.JobManager, "start", unexpected_start)
    with TestClient(api_module.app) as client:
        detail = client.get(f"/api/jobs/{job.id}").json()
        assert detail["status"] == "paused"
        assert detail["running"] is False
        assert not api_module.app.state.manager.tasks


def test_api_upload_start_leads_export(settings, monkeypatch):
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)
    monkeypatch.setattr(api_module, "OUTPUT_DIR", settings.data_dir / "EnrichedData")
    engines = []

    def engine_factory(s, repo):
        engine = EnrichmentEngine(s, repo, http=HttpClient(s, transport=httpx.MockTransport(site_handler)),
                                  dns=DnsVerifier(s, resolver=lambda d, t: MxResult("mx_found", [f"mx.{d}"])))
        engines.append(engine)
        return engine

    monkeypatch.setattr(api_module, "EnrichmentEngine", engine_factory)
    with TestClient(api_module.app) as client:
        assert client.get("/").status_code == 200
        bad = client.post("/api/jobs", files={"file": ("x.txt", b"hello", "text/plain")})
        assert bad.status_code == 400

        job = client.post("/api/jobs", files={"file": ("leads.csv", CSV.encode(), "text/csv")}).json()
        assert job["imported"] == 3 and job["unique"] == 2
        assert not job["running"] and not job["output_available"]
        assert client.get(f"/api/jobs/{job['id']}/output").status_code == 404
        engines[0].fields = {**engines[0].fields, "business_name": {"enabled": False}}
        assert client.put("/api/templates/selected", json={"name": "Follow-up"}).status_code == 200
        assert client.post(f"/api/jobs/{job['id']}/start").json() == {"started": True}
        assert len(engines) == 2 and engines[1].fields["business_name"]["enabled"]

        deadline = time.time() + 20
        while time.time() < deadline:
            detail = client.get(f"/api/jobs/{job['id']}").json()
            if detail["stats"]["progress"] >= 100 and not detail["running"]:
                break
            time.sleep(0.2)
        assert detail["stats"]["completed"] == 2
        assert detail["output_available"] and not detail["output_error"]
        output = Path(detail["output_path"])
        assert output.parent == settings.data_dir / "EnrichedData"
        workbook = openpyxl.load_workbook(output)
        headers = [cell.value for cell in workbook["Leads"][1]]
        assert "business_name" in headers
        assert workbook["Leads"].cell(2, headers.index("business_name") + 1).value == "ABC Dental"
        assert "following up about ABC Dental" in workbook["Leads"].cell(2, headers.index("Email Message") + 1).value
        workbook.close()
        assert client.get(f"/api/jobs/{job['id']}/output").content[:2] == b"PK"

        leads = client.get(f"/api/jobs/{job['id']}/leads", params={"dm_found": "true"}).json()
        assert leads["total"] == 1 and leads["items"][0]["decision_maker"] == "John Smith"
        assert client.get(f"/api/jobs/{job['id']}/logs").json()
        logs = client.get(f"/api/jobs/{job['id']}/logs/download")
        assert logs.status_code == 200 and "Businesses imported" in logs.text and "Output saved:" in logs.text

        xlsx = client.get(f"/api/jobs/{job['id']}/export", params={"format": "xlsx"})
        assert xlsx.status_code == 200 and xlsx.content[:2] == b"PK"
        csv = client.get(f"/api/jobs/{job['id']}/export", params={"format": "csv"})
        assert b"decision_maker_name" in csv.content
    
def test_job_manager_pause_and_cancel_interrupt_active_work(settings, monkeypatch, tmp_path):
    monkeypatch.setattr(api_module, "OUTPUT_DIR", tmp_path / "output")
    repo = Repository(settings.database_url)
    imported = import_businesses(CSV.encode(), "leads.csv")
    jobs = [repo.create_job("leads.csv", imported.columns, imported.column_map, imported.rows,
                            imported.businesses, imported.duplicates) for _ in range(3)]
    started = asyncio.Queue()
    interrupted = set()

    class BlockingEngine:
        fields = {}

        def __init__(self, engine_settings, engine_repo):
            self.settings, self.repo = engine_settings, engine_repo

        async def run_job(self, job_id, stop):
            self.repo.set_job_status(job_id, "running")
            await started.put(job_id)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                interrupted.add(job_id)
                raise

        async def aclose(self):
            pass

    monkeypatch.setattr(api_module, "EnrichmentEngine", BlockingEngine)
    manager = api_module.JobManager(SimpleNamespace(settings=settings, repo=repo))

    async def exercise():
        assert manager.start(jobs[0].id)
        assert await started.get() == jobs[0].id
        assert await manager.pause(jobs[0].id)
        assert interrupted == {jobs[0].id}
        assert repo.get_job(jobs[0].id).status == "paused"
        assert not manager.is_running(jobs[0].id)

        assert manager.start(jobs[1].id)
        assert await started.get() == jobs[1].id
        assert await manager.cancel(jobs[1].id)
        assert repo.get_job(jobs[1].id).status == "cancelled"
        assert not manager.is_running(jobs[1].id)

        assert manager.start(jobs[2].id)
        assert await started.get() == jobs[2].id
        assert await manager.cancel(jobs[2].id)

    asyncio.run(exercise())
    get_settings.cache_clear()
