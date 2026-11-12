"""Business-model essentials (healthcare / services / B2B): appointment booking, emergency contact, team profiles,
insurance info, patient portal, prescription upload, privacy policy, location & hours, services overview,
quote request, certifications, product documentation, wholesale terms.

Every check emits `no_<key>` when absent and `<key>_ok` when present. Which of them matter for a website is decided
by the Business Type profile (config/domains); unrelated checks are simply ignored there."""
from __future__ import annotations

import re

from app.models import AuditFinding
from app.pipeline.audit.base import AuditContext

CAT = "business"

APPOINTMENT_RE = re.compile(r"book(?:ing)?\s+(?:an?\s+)?appointment|schedule\s+(?:an?\s+|your\s+)?(?:appointment|visit|consultation)|"
                            r"make\s+an\s+appointment|request\s+an\s+appointment|book\s+(?:now|online|a\s+(?:visit|consultation|test|slot))|"
                            r"/appointments?\b|/book(?:ing|-online|-now)?\b|calendly\.com|zocdoc\.com|acuityscheduling|practo\.com|"
                            r"docplanner|setmore\.com|simplybook\.me|healthie|getjobber|square\s*appointments|book\s+a\s+demo", re.I)
CONSULT_RE = re.compile(r"tele-?(?:health|medicine|consult\w*)|video\s+(?:consult\w*|visit|call\s+with)|online\s+consult\w*|"
                        r"virtual\s+(?:visit|consult\w*|care)|e-?consult\w*|consult\s+(?:a\s+doctor\s+)?online", re.I)
TEAM_RE = re.compile(r"/(?:our-)?(?:doctors?|physicians?|specialists?|team|our-team|staff|consultants?|providers?|surgeons?|dentists?)(?:/|$|\?|\")|"
                     r"meet\s+(?:our|the)\s+(?:doctors?|team|specialists?|physicians?|experts?)|our\s+(?:doctors|specialists|physicians|consultants|surgeons)", re.I)
DR_RE = re.compile(r"\bDr\.?\s+[A-Z][a-z]+")
EMERGENCY_RE = re.compile(r"emergency|24\s*[x/×]\s*7|24\s*hours|helpline|ambulance|urgent\s+care|out[- ]of[- ]hours", re.I)
INSURANCE_RE = re.compile(r"insurance|cashless|\bTPA\b|medicare|medicaid|\bNHS\b|\bBUPA\b|we\s+accept\s+(?:most|all|the\s+following)|"
                          r"payment\s+plans?|financing\s+(?:options|available)|\bHSA\b|\bFSA\b", re.I)
PORTAL_RE = re.compile(r"patient\s+(?:portal|login|log\s*in|area|dashboard)|download\s+(?:your\s+)?reports?|(?:lab\s+)?reports?\s+online|"
                       r"view\s+(?:your\s+)?(?:test\s+)?results|my\s*chart|/portal\b", re.I)
PRESCRIPTION_RE = re.compile(r"upload\s+(?:your\s+)?prescription|prescription\s+upload|\brx\s+upload|send\s+(?:us\s+)?(?:your\s+)?prescription|"
                             r"valid\s+prescription\s+(?:is\s+)?required|prescription\s+required", re.I)
HOURS_RE = re.compile(r"(?:opening|office|working|business|clinic|store)\s+hours|hours\s+of\s+operation|"
                      r"\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?\s*[-–to]+\s*(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*|"
                      r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\s*[-–to]+\s*\d{1,2}(?::\d{2})?\s*(?:am|pm)", re.I)
MAP_RE = re.compile(r"google\.com/maps|maps\.google|maps\.app\.goo\.gl|openstreetmap|mapbox|/directions", re.I)
SERVICES_RE = re.compile(r"/(?:services?|treatments?|departments?|specialit(?:y|ies)|procedures?|what-we-do|solutions?|facilities)(?:/|$|\?|\")|"
                         r"our\s+(?:services|treatments|departments|specialities|specialties|facilities)", re.I)
QUOTE_RE = re.compile(r"request\s+(?:a\s+)?(?:quote|quotation|pricing|proposal|sample)|get\s+(?:a\s+)?(?:quote|quotation|pricing)|"
                      r"\brfq\b|enquir[ey]\s+(?:now|form)|inquir[ey]\s+(?:now|form)|send\s+(?:an?\s+)?(?:enquiry|inquiry)|"
                      r"contact\s+(?:our\s+)?sales|bulk\s+(?:enquiry|inquiry|order\s+form)|talk\s+to\s+(?:an\s+expert|sales)", re.I)
CERT_RE = re.compile(r"iso\s*[-:]?\s*\d{4,5}|\bfda\b\s*(?:approved|registered|cleared|certified)?|\bce\s*(?:mark(?:ed|ing)?|certified)|"
                     r"\bgmp\b|who[- ]gmp|\bnabh\b|\bnabl\b|\bjci\b|\bhipaa\b|\bcdsco\b|\bukca\b|\bmdr\b|accredit(?:ed|ation)|"
                     r"certif(?:ied|ication)s?\b", re.I)
DOC_RE = re.compile(r"(?:catalog(?:ue)?|brochure|datasheet|data\s+sheet|spec(?:ification)?\s+sheet|technical\s+(?:data|specifications?)|"
                    r"user\s+manual|product\s+manual|\bIFU\b|\bSDS\b|\bMSDS\b)[^\"'<>]{0,80}\.pdf|\.pdf[^\"'<>]{0,80}(?:catalog|brochure|datasheet|spec)|"
                    r"download\s+(?:our\s+)?(?:catalog(?:ue)?|brochure|datasheet|spec(?:ification)?s?|technical\s+data)|spec\s+sheet", re.I)
WHOLESALE_RE = re.compile(r"wholesale|trade\s+(?:account|customers?|pricing|login)|minimum\s+order|\bmoq\b|bulk\s+(?:pricing|discounts?|orders?)|"
                          r"(?:dealer|distributor|reseller|b2b)\s+(?:login|portal|pricing|enquiry|inquiry|program)|\bb2b\b|tier(?:ed)?\s+pricing", re.I)


def run(ctx: AuditContext) -> list[AuditFinding]:
    out: list[AuditFinding] = []
    home = ctx.page("home")
    if home is None:
        return out
    hay = ctx.low_all
    links = " ".join(ctx.snap.internal_links)
    about_text = ctx.text(ctx.page("about")) + " " + ctx.text(home)
    home_url = home.url

    def check(key: str, present: bool, missing_msg: str, ok_msg: str, severity: int = 2, evidence: str = "") -> None:
        if not ctx.enabled(f"{CAT}.no_{key}"):
            return
        if present:
            out.append(ctx.finding(CAT, f"{key}_ok", ok_msg, 1, evidence, positive=True))
        else:
            out.append(ctx.finding(CAT, f"no_{key}", missing_msg, severity, evidence or home_url))

    check("appointment_booking", bool(APPOINTMENT_RE.search(hay) or APPOINTMENT_RE.search(links)),
          "no online appointment booking / scheduling (patients must call)", "online appointment booking available", 3)
    check("online_consultation", bool(CONSULT_RE.search(hay)),
          "no telehealth / online consultation option", "online consultation offered")
    team_hits = bool(TEAM_RE.search(hay) or TEAM_RE.search(links)) or len(set(DR_RE.findall(about_text))) >= 2
    check("team_profiles", team_hits, "no doctor / specialist / team profiles (no faces behind the service)", "team profiles present")
    check("emergency_contact", bool(EMERGENCY_RE.search(hay)) and bool(ctx.snap.phones or re.search(r"tel:", hay)),
          "no emergency / 24x7 contact shown", "emergency contact shown", 3)
    check("insurance_info", bool(INSURANCE_RE.search(hay)),
          "no insurance / payment coverage information", "insurance / payment information present")
    check("patient_portal", bool(PORTAL_RE.search(hay) or PORTAL_RE.search(links)),
          "no patient portal / online reports", "patient portal available")
    check("prescription_upload", bool(PRESCRIPTION_RE.search(hay)),
          "no prescription upload option", "prescription upload available")
    privacy = ctx.page("privacy") is not None or bool(re.search(r"privacy", links, re.I)) or "privacy policy" in hay
    check("privacy_policy", privacy, "no privacy policy linked", "privacy policy published", 2)
    hours = bool(HOURS_RE.search(hay))
    loc = bool(ctx.snap.addresses) or bool(MAP_RE.search(hay))
    detail = [] if loc else ["no address / map"]
    if not hours:
        detail.append("no opening hours")
    check("location_hours", loc and hours, "location / hours incomplete: " + ", ".join(detail), "address, map and opening hours shown")
    check("services_overview", bool(SERVICES_RE.search(hay) or SERVICES_RE.search(links)),
          "no services / treatments / departments overview", "services overview present")
    check("quote_request", bool(QUOTE_RE.search(hay)),
          "no request-a-quote / B2B enquiry form", "quote / enquiry form present")
    check("certifications", bool(CERT_RE.search(about_text)) or bool(re.search(r"iso\s*[-:]?\s*\d{4,5}|\bfda\b|\bce\s*mark|\bgmp\b|accredit", hay, re.I)),
          "no certifications / accreditations shown (ISO, FDA, CE, GMP...)", "certifications shown")
    check("product_documentation", bool(DOC_RE.search(hay) or DOC_RE.search(links)),
          "no downloadable catalogue / spec sheets / brochures", "product documentation downloadable")
    check("wholesale_terms", bool(WHOLESALE_RE.search(hay)),
          "no wholesale / trade terms (MOQ, bulk pricing, dealer login)", "wholesale / trade terms present")
    return out
