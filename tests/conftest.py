from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings, load_audit, load_fields  # noqa: E402

TEST_TEMPLATES = """<?xml version="1.0" encoding="UTF-8"?>
<!-- test templates -->
<templates selected="Personalized intro">
  <template>
    <name>Personalized intro</name>
    <tags>cold, first-touch, personalized</tags>
    <message><![CDATA[Hi {first_name|there},

{personalized_line}

We help e-commerce brands like {company} grow.]]></message>
  </template>
  <template>
    <name>Follow-up</name>
    <tags>follow-up</tags>
    <message><![CDATA[Hi {first_name|there}, following up about {company}.]]></message>
  </template>
</templates>
"""


@pytest.fixture(autouse=True)
def all_fields_enabled(monkeypatch, tmp_path: Path):
    """Legacy pipeline tests expect every stage to run; the shipped fields.yaml enables only the audit.
    Browser checks are disabled so tests never try to launch Chromium. The domain knowledge base is copied
    to a temp folder so auto-registered business types never touch config/domains."""
    import copy
    import shutil

    import app.pipeline.business_profiles as profiles
    import app.pipeline.niches as niches
    import app.pipeline.orchestrator as orch

    domains = tmp_path / "domains"
    shutil.copytree(ROOT / "config" / "domains", domains)
    monkeypatch.setattr(profiles, "domains_dir", lambda: domains)
    niche_file = tmp_path / "niche.yaml"
    niche_file.write_text("active: null\n", encoding="utf-8")
    monkeypatch.setattr(niches, "settings_path", lambda: niche_file)
    import app.config as app_config
    import app.email_templates as email_templates

    templates_file = tmp_path / "email_templates.xml"
    templates_file.write_text(TEST_TEMPLATES, encoding="utf-8")
    monkeypatch.setattr(email_templates, "templates_path", lambda: templates_file)
    fields_file = tmp_path / "fields.yaml"
    shutil.copy(ROOT / "config" / "fields.yaml", fields_file)
    monkeypatch.setattr(app_config, "fields_path", lambda: fields_file)

    fields = copy.deepcopy(load_fields())
    for cfg in fields.values():
        cfg["enabled"] = True
    audit = copy.deepcopy(load_audit())
    audit.setdefault("classification", {})["enabled"] = False
    audit.setdefault("opener", {})["enabled"] = False
    audit.setdefault("browser", {})["enabled"] = False
    audit.setdefault("sampling", {})["link_check_interval"] = 0.0
    monkeypatch.setattr(orch, "load_fields", lambda: fields)
    monkeypatch.setattr(orch, "load_audit", lambda: audit)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        database_url=f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        data_dir=tmp_path,
        log_dir=tmp_path / "logs",
        search_enabled=False,
        per_domain_min_interval=0.0,
        search_min_interval=0.0,
        use_system_ca=False,
        smtp_verify_enabled=False,
        business_concurrency=2,
    )
