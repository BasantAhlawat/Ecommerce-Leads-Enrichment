from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

import app.api as api_module
import app.config as app_config
from app import email_templates
from app.config import get_settings
from app.models import Business, Person, PersonalizedOpener, PlatformInfo, SiteSnapshot
from app.pipeline.fields import resolve_fields
from tests.test_pipeline import make_engine


def test_templates_load_with_tags_and_selection():
    data = email_templates.load_templates()
    names = [t["name"] for t in data["templates"]]
    assert data["selected"] == "Personalized intro" and len(names) == len(set(names)) >= 2
    first = data["templates"][0]
    assert first["tags"] == ["cold", "first-touch", "personalized"] and "{first_name|there}" in first["message"]


def test_render_placeholders_fallbacks_and_abstention():
    values = email_templates.template_values(
        decision_maker=Person(name="Jane Miller", title="Founder"), company="Acme", website="https://acme.com",
        domain="acme.com", personalized_line="Your refill program stood out.")
    text = email_templates.render("Hi {first_name|there} {last_name},\n\n{personalized_line}\n\n{title} at {company} {unknown}", values)
    assert text == "Hi Jane Miller,\n\nYour refill program stood out.\n\nFounder at Acme {unknown}"
    empty = email_templates.template_values(decision_maker=None, company="Acme", website="", domain="",
                                            personalized_line="NO_VALID_PERSONALIZATION")
    assert email_templates.render("Hi {first_name|there},\n\n{personalized_line}\n\n\nBye {name}", empty) == "Hi there,\n\nBye"


@pytest.mark.parametrize("person, expected", [
    (Person(name="Anushka Salinas", title="CEO"), "Hi Anushka,"),
    (Person(name="Anushka Salinas", first_name="anushka", last_name="salinas", title="CEO"), "Hi Anushka,"),
    (Person(name="Referral Program", title="Partner with us"), "Hi there,"),
    (Person(name="Frequently Asked Questions", title="Founder"), "Hi there,"),
    (Person(name="Charles Hoskinson", title="Early CEO of the Ethereum Foundation"), "Hi there,"),
    (Person(name="Jane Doe", title="Head of Growth at Acme"), "Hi Jane,"),
    (Person(name="frequently@ledger.com", title="Founder"), "Hi there,"),
    (None, "Hi there,"),
])
def test_greeting_uses_only_plausible_company_people(person, expected):
    values = email_templates.template_values(decision_maker=person, company="Acme", website="", domain="acme.com",
                                             personalized_line="")
    assert email_templates.render("Hi {first_name|there},", values) == expected


def test_render_avoids_double_period_after_placeholder():
    assert email_templates.render("Audit for {company}.", {"company": "Wyze Labs, Inc."}) == "Audit for Wyze Labs, Inc."
    assert email_templates.render("Audit for {company}.", {"company": "Acme"}) == "Audit for Acme."


def test_page_headings_are_not_person_names():
    from app.pipeline.extractors import clean_person_name
    for heading in ("Referral Program", "Payment Options", "Frequently Asked Questions", "Grok Bot"):
        assert clean_person_name(heading, set()) is None
    assert clean_person_name("Anushka Salinas", set()) == ("Anushka Salinas", False)


def test_select_template_rewrites_only_the_selection():
    path = email_templates.templates_path()
    before = path.read_text(encoding="utf-8")
    assert email_templates.set_selected("Follow-up") == "Follow-up"
    after = path.read_text(encoding="utf-8")
    assert after.replace('selected="Follow-up"', 'selected="Personalized intro"') == before
    with pytest.raises(KeyError):
        email_templates.set_selected("Missing")
    assert email_templates.set_selected(None) is None and email_templates.selected_template() is None


def test_save_rename_delete_templates_round_trip_and_keep_header():
    path = email_templates.templates_path()
    header = path.read_text(encoding="utf-8").split("<templates")[0]
    tricky = 'Hi {first_name|there},\n\nA & B < C "quoted" ]]> end {mystery}'
    result = email_templates.save_template(None, "  R&D <test>  ", ["cold, warm", "cold", " x "], tricky)
    assert result["template"] == {"name": "R&D <test>", "tags": ["cold", "warm", "x"], "message": tricky}
    assert result["unknown_placeholders"] == ["mystery"]
    loaded = {t["name"]: t for t in email_templates.load_templates()["templates"]}
    assert loaded["R&D <test>"]["message"] == tricky and loaded["R&D <test>"]["tags"] == ["cold", "warm", "x"]
    assert path.read_text(encoding="utf-8").startswith(header) and "<!-- test templates -->" in header

    with pytest.raises(ValueError):
        email_templates.save_template(None, "personalized INTRO", [], "x")
    for name, tags, message in [("", [], "x"), ("Ok", [], "  "), ("Ok", ["t" * 41], "x"), ("Ok", [], "bad \x01")]:
        with pytest.raises(ValueError):
            email_templates.save_template(None, name, tags, message)
    with pytest.raises(KeyError):
        email_templates.save_template("Missing", "Ok", [], "x")

    email_templates.save_template("Personalized intro", "Intro v2", ["cold"], "Hi {first_name}")
    data = email_templates.load_templates()
    assert data["selected"] == "Intro v2" and [t["name"] for t in data["templates"]][0] == "Intro v2"
    email_templates.delete_template("Intro v2")
    assert email_templates.load_templates()["selected"] is None
    with pytest.raises(KeyError):
        email_templates.delete_template("Intro v2")


def test_toggle_field_keeps_comments_and_validates():
    path = app_config.fields_path()
    before = path.read_text(encoding="utf-8")
    app_config.set_field_enabled("visitors", False)
    after = path.read_text(encoding="utf-8")
    assert yaml.safe_load(after)["fields"]["visitors"]["enabled"] is False
    assert after.count("#") == before.count("#") and len(after.splitlines()) == len(before.splitlines())
    assert yaml.safe_load(after)["fields"]["revenue"]["enabled"] == yaml.safe_load(before)["fields"]["revenue"]["enabled"]
    for key, error in [("website", ValueError), ("not_a_field", KeyError)]:
        with pytest.raises(error):
            app_config.set_field_enabled(key, False)


def test_email_message_column_uses_selected_template_and_decision_maker():
    snap = SiteSnapshot(start_url="https://acme.com", platform=PlatformInfo(store_name="Acme Store"),
                        personalized_opener=PersonalizedOpener(text="Your refill program stood out.", source="ollama"))
    cfg = {"email_message": {"enabled": True}}

    def resolve(dm):
        return resolve_fields(cfg, business=Business(row_index=0, name="Acme", website="https://acme.com"), snap=snap,
                              audit=None, firmo=None, people=[], records=[], crawl_emails=[], socials=[], decision_maker=dm)

    with_dm = resolve(Person(name="Jane Miller", title="Founder"))["email_message"]
    assert with_dm.startswith("Hi Jane,\n\nYour refill program stood out.") and "brands like Acme Store grow" in with_dm
    assert resolve(None)["email_message"].startswith("Hi there,")
    email_templates.set_selected(None)
    assert resolve(None) == {"email_message": ""}


def test_settings_api(settings, monkeypatch):
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)
    monkeypatch.setattr(api_module, "EnrichmentEngine", lambda s, repo: make_engine(s, repo))
    monkeypatch.setattr(api_module, "load_fields", lambda: yaml.safe_load(Path(app_config.fields_path()).read_text(encoding="utf-8"))["fields"])
    with TestClient(api_module.app) as client:
        page = client.get("/").text
        assert "Excel columns" in page and "Email template" in page and "Upload Leads" not in page
        fields = {f["key"]: f for f in client.get("/api/fields").json()}
        assert fields["website"]["locked"] and "email_message" in fields
        assert client.put("/api/fields/visitors", json={"enabled": False}).json() == {"key": "visitors", "enabled": False}
        assert client.put("/api/fields/website", json={"enabled": False}).status_code == 400
        assert client.put("/api/fields/nope", json={"enabled": True}).status_code == 404
        data = client.get("/api/templates").json()
        assert data["selected"] == "Personalized intro" and "first_name" in [p["key"] for p in data["placeholders"]]
        assert all("unknown_placeholders" in t for t in data["templates"])
        saved = client.put("/api/templates", json={"name": "API test", "tags": ["a"], "message": "Hi {first_name} {oops}"}).json()
        assert saved["template"]["name"] == "API test" and saved["unknown_placeholders"] == ["oops"]
        assert client.put("/api/templates", json={"name": "api TEST", "tags": [], "message": "x"}).status_code == 400
        assert client.put("/api/templates", json={"original_name": "Missing", "name": "X", "tags": [], "message": "x"}).status_code == 404
        assert client.delete("/api/templates", params={"name": "API test"}).json() == {"ok": True}
        assert client.delete("/api/templates", params={"name": "API test"}).status_code == 404
        assert client.put("/api/templates/selected", json={"name": "Follow-up"}).json() == {"selected": "Follow-up"}
        assert client.put("/api/templates/selected", json={"name": "Missing"}).status_code == 404
        assert client.put("/api/templates/selected", json={"name": None}).json() == {"selected": None}
    get_settings.cache_clear()
