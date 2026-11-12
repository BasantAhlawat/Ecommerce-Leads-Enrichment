"""Domain knowledge base (config/domains): profile resolution, auto-registration, point evaluation, strict reasons."""
from __future__ import annotations

import yaml

import app.pipeline.business_profiles as profiles
from app.config import load_audit
from app.models import Business, PageSnapshot, SiteSnapshot
from app.pipeline.audit.report import build_report
from app.pipeline.business_profiles import (
    compose_point_reasons, domain_slug, evaluate_points, format_points, register_new_types, resolve_profile,
)
from app.pipeline.fields import resolve_fields
from app.pipeline.firmographics import classify_business_type

CFG = load_audit()

HOSPITAL_HOME = """<html><head><title>City Hospital</title><meta name="viewport" content="width=device-width"></head><body>
<nav><a href="/doctors">Our Doctors</a><a href="/departments">Departments</a><a href="/book-appointment">Book an Appointment</a>
<a href="/privacy-policy">Privacy</a><a href="/contact">Contact</a></nav>
<h1>City Hospital - multi-speciality medical center</h1>
<p>Emergency 24x7: <a href="tel:+911234567890">+91 12345 67890</a>. We accept all major insurance and cashless TPA.</p>
<p>Meet our doctors: Dr. Sharma, Dr. Patel. Opening hours Mon - Sat 8:00 am - 8:00 pm.</p>
<footer>12 Health Road, Pune. <iframe src="https://www.google.com/maps/embed?x"></iframe></footer></body></html>"""

CLINIC_NO_BOOKING = """<html><head><title>Smile Dental Clinic</title></head><body><h1>Smile Dental Clinic</h1>
<p>Call us to schedule. Dr. Lee and Dr. Kim.</p><a href="/services">Services</a></body></html>"""


def _snap(html: str, domain: str = "cityhospital.com", **kw) -> SiteSnapshot:
    snap = SiteSnapshot(start_url=f"https://{domain}", final_url=f"https://{domain}/", domain=domain, **kw)
    snap.pages.append(PageSnapshot(key="home", url=f"https://{domain}/", status=200, html=html, title="home"))
    return snap


def test_resolve_profile_merges_types_and_flags_unknown():
    p = resolve_profile("Health & Wellness", "Manufacturer, Distributor, Telepharmacy Kiosk")
    assert p.domain_file == "health_wellness.yaml" and p.known_types == ["Manufacturer", "Distributor"]
    assert p.new_types == ["Telepharmacy Kiosk"]
    assert "product_documentation" in p.required and "wholesale_terms" in p.required  # union, required wins
    assert "wholesale_terms" not in p.recommended
    generic = resolve_profile("Fashion & Apparel", "")
    assert generic.domain_file == "default.yaml" and "buy_flow" in generic.required and not generic.business_types


def test_register_new_type_appends_to_domain_file_and_creates_missing_domain():
    p = resolve_profile("Health & Wellness", "Hospital, Telepharmacy Kiosk")
    assert register_new_types("Health & Wellness", p) == ["Telepharmacy Kiosk"]
    assert register_new_types("Health & Wellness", resolve_profile("Health & Wellness", "Telepharmacy Kiosk")) == []
    path = profiles.domains_dir() / "health_wellness.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    entry = data["business_types"]["Telepharmacy Kiosk"]
    assert entry["needs_review"] is True and entry["required"] == data["default_points"]["required"]
    assert data["business_types"]["Hospital"]["required"][0] == "appointment_booking"  # hand-written content intact
    assert path.read_text(encoding="utf-8").startswith("# Healthcare domain")  # comments preserved (text append)

    p2 = resolve_profile("Automotive & Tools", "Garage")
    assert p2.domain_file == "default.yaml" and p2.new_types == ["Garage"]
    assert register_new_types("Automotive & Tools", p2) == ["Garage"]
    new_path = profiles.domains_dir() / f"{domain_slug('Automotive & Tools')}.yaml"
    created = yaml.safe_load(new_path.read_text(encoding="utf-8"))
    assert created["domain"] == "Automotive & Tools" and created["business_types"]["Garage"]["needs_review"] is True
    assert resolve_profile("Automotive & Tools", "Garage").known_types == ["Garage"]


def test_hospital_profile_reports_only_its_points():
    snap = _snap(HOSPITAL_HOME, phones=["+911234567890"], addresses=["12 Health Road, Pune"],
                 internal_links=["https://cityhospital.com/doctors", "https://cityhospital.com/departments",
                                 "https://cityhospital.com/book-appointment", "https://cityhospital.com/privacy-policy"])
    assert classify_business_type(snap) == "Service Provider"
    profile = resolve_profile("Health & Wellness", "Hospital")
    report = build_report(snap, CFG, profile=profile)
    by_key = {p.key: p for p in report.points}
    assert report.business_type == "Hospital" and set(by_key) == set(profile.point_keys)
    for key in ("appointment_booking", "emergency_contact", "team_profiles", "services_overview", "insurance_info",
                "location_and_hours", "privacy_policy"):
        assert by_key[key].status == "present", key
    assert by_key["support_automation"].status == "missing" and by_key["patient_portal"].status == "missing"
    assert by_key["page_speed"].status in ("present", "not checked")  # browser metrics absent offline
    assert "buy_flow" not in by_key  # e-commerce checks are not part of a hospital profile
    text = report.reasons_text
    assert text.startswith("[Required]") and "Chatbot / automated customer support" in text
    assert "Add-to-cart" not in text and "return / refund" not in text
    assert text.index("[Required]") < text.index("[Recommended]")


def test_clinic_missing_booking_is_first_reason_and_column_shows_status():
    snap = _snap(CLINIC_NO_BOOKING, domain="smile.com", internal_links=["https://smile.com/services"])
    report = build_report(snap, CFG, profile=resolve_profile("Health & Wellness", "Clinic"))
    assert report.reasons_text.startswith("[Required] Online appointment booking / scheduling: no online appointment booking")
    out = resolve_fields({"important_points": {"enabled": True, "format": "status"},
                          "reasons_of_outreach": {"enabled": True}, "sub_category": {"enabled": True}},
                         business=Business(row_index=0, name="Smile"), snap=snap, audit=report, firmo=None,
                         people=[], records=[], crawl_emails=[], socials=[])
    assert "Online appointment booking / scheduling: missing (required)" in out["important_points"]
    assert "Doctor / specialist / team profiles: present (required)" in out["important_points"]
    assert format_points(report.points, "missing").startswith("Online appointment booking")
    assert 0 <= report.overall_score <= 100


def test_evaluate_points_marks_disabled_checks_as_not_checked_and_no_missing_summary():
    snap = _snap(HOSPITAL_HOME, phones=["+911234567890"], addresses=["12 Health Road, Pune"],
                 internal_links=["https://cityhospital.com/doctors", "https://cityhospital.com/departments"])
    cfg = {**CFG, "checks": {**CFG["checks"], "business.no_patient_portal": False, "engagement.no_chat": False,
                             "engagement.chat_not_ai": False, "engagement.chatbot_probe": False}}
    profile = resolve_profile("Health & Wellness", "Hospital")
    report = build_report(snap, cfg, profile=profile)
    by_key = {p.key: p for p in report.points}
    assert by_key["patient_portal"].status == "not checked" and by_key["support_automation"].status == "not checked"
    only_present = [p for p in report.points if p.status == "present"]
    text = compose_point_reasons(only_present + [p for p in report.points if p.status == "not checked"], cfg)
    assert text.startswith("No missing important points (") and "not checked" in text
    assert evaluate_points(profile, report, cfg)[0].key == profile.required[0]


def test_legacy_report_without_profile_is_unchanged():
    snap = _snap(CLINIC_NO_BOOKING, domain="smile.com")
    report = build_report(snap, CFG)
    assert report.points == [] and report.reasons_text.startswith("[Very high]")
    assert "Business essentials" not in report.reasons_text
