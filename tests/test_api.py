import time

import httpx
from fastapi.testclient import TestClient

import app.api as api_module
from app.config import get_settings
from app.net import HttpClient
from app.pipeline.orchestrator import EnrichmentEngine
from app.verification import DnsVerifier, MxResult
from tests.test_pipeline import CSV, site_handler


def test_api_upload_start_leads_export(settings, monkeypatch):
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)

    def engine_factory(s, repo):
        return EnrichmentEngine(s, repo, http=HttpClient(s, transport=httpx.MockTransport(site_handler)),
                                dns=DnsVerifier(s, resolver=lambda d, t: MxResult("mx_found", [f"mx.{d}"])))

    monkeypatch.setattr(api_module, "EnrichmentEngine", engine_factory)
    with TestClient(api_module.app) as client:
        assert client.get("/").status_code == 200
        bad = client.post("/api/jobs", files={"file": ("x.txt", b"hello", "text/plain")})
        assert bad.status_code == 400

        job = client.post("/api/jobs", files={"file": ("leads.csv", CSV.encode(), "text/csv")}).json()
        assert job["imported"] == 3 and job["unique"] == 2
        assert client.post(f"/api/jobs/{job['id']}/start").json() == {"started": True}

        deadline = time.time() + 20
        while time.time() < deadline:
            detail = client.get(f"/api/jobs/{job['id']}").json()
            if detail["stats"]["progress"] >= 100 and not detail["running"]:
                break
            time.sleep(0.2)
        assert detail["stats"]["completed"] == 2

        leads = client.get(f"/api/jobs/{job['id']}/leads", params={"dm_found": "true"}).json()
        assert leads["total"] == 1 and leads["items"][0]["decision_maker"] == "John Smith"
        assert client.get(f"/api/jobs/{job['id']}/logs").json()

        xlsx = client.get(f"/api/jobs/{job['id']}/export", params={"format": "xlsx"})
        assert xlsx.status_code == 200 and xlsx.content[:2] == b"PK"
        csv = client.get(f"/api/jobs/{job['id']}/export", params={"format": "csv"})
        assert b"decision_maker_name" in csv.content
    get_settings.cache_clear()
