"""Excel/CSV export. Excel = readable multi-sheet workbook; CSV = flat file with every column."""
from __future__ import annotations

import datetime as dt
import io
import json
import re
from typing import Any, Iterable
from urllib.parse import urlsplit

import pandas as pd
from openpyxl import Workbook
from openpyxl.formatting.rule import ColorScaleRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

ENRICHMENT_COLUMNS = [
    "official_website", "domain", "website_discovery_method", "website_confidence",
    "decision_maker_name", "decision_maker_title", "decision_maker_source", "person_confidence",
    "email", "email_person", "email_source", "email_status", "email_confidence", "email_pattern", "email_candidates",
    "all_public_emails",
    "decision_maker_linkedin", "linkedin_url", "facebook_url", "instagram_url", "x_url", "youtube_url",
    "website_quality_score", "website_issues", "platform", "reasons_of_outreach", "lead_quality_score", "lead_quality_reasons",
    "source_urls", "evidence_json", "enrichment_status", "enrichment_error", "enriched_at",
]
_PHONE_LIKE = re.compile(r"^[+\-]?[\d\s().\-/]+(?:,\s*[+\-]?[\d\s().\-/]+)*$")
_NUMERIC = re.compile(r"^-?\d+(\.\d+)?$")
_KEEP_TEXT_COLS = re.compile(r"phone|tel|zip|postal|post_code|postcode|id$|_id|code", re.I)
EXCEL_CELL_LIMIT = 32000


def safe_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula injection while leaving phone numbers intact."""
    if isinstance(value, str) and value and value[0] in "=+-@\t\r" and not _PHONE_LIKE.match(value):
        return "'" + value
    return value


def useful_columns(original_columns: list[str], rows: list[dict[str, Any]]) -> list[str]:
    """Drop spreadsheet artifacts: 'Unnamed: N' columns that are empty in every row."""
    return [c for c in original_columns
            if not (c.startswith("Unnamed:") and not any(str(r["original"].get(c, "")).strip() for r in rows))]


def build_rows(original_columns: list[str], rows: Iterable[dict[str, Any]]) -> pd.DataFrame:
    """rows: dicts with 'original' (dict) and 'result' (dict | None) and 'status'/'error'."""
    rows = list(rows)
    original_columns = useful_columns(original_columns, rows)
    out_cols = list(original_columns)
    rename = {c: (f"{c}_enriched" if c in original_columns else c) for c in ENRICHMENT_COLUMNS}
    out_cols += [rename[c] for c in ENRICHMENT_COLUMNS]
    records = []
    for row in rows:
        record = {c: row["original"].get(c, "") for c in original_columns}
        result = row.get("result") or {}
        for c in ENRICHMENT_COLUMNS:
            record[rename[c]] = result.get(c, "")
        record[rename["enrichment_status"]] = row.get("status", "")
        record[rename["enrichment_error"]] = row.get("error") or ""
        records.append(record)
    df = pd.DataFrame.from_records(records, columns=out_cols)
    for col in original_columns:
        values = [v for v in df[col] if isinstance(v, str) and v != ""]
        if values and not _KEEP_TEXT_COLS.search(col) and all(_NUMERIC.match(v) for v in values) \
                and not any(v.startswith("0") and len(v) > 1 and not v.startswith("0.") for v in values):
            df[col] = pd.to_numeric(df[col].replace("", None), errors="coerce")
    return df


def _sanitize(df: pd.DataFrame, limit: int | None = None) -> pd.DataFrame:
    def fix(v: Any) -> Any:
        if isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        if isinstance(v, str) and limit and len(v) > limit:
            v = v[:limit] + "…"
        return safe_cell(v)

    return df.apply(lambda col: col.map(fix))


def to_csv_bytes(df: pd.DataFrame) -> bytes:
    return _sanitize(df).to_csv(index=False).encode("utf-8-sig")


# ----------------------------------------------------------------------------- Excel workbook

EMAIL_STATUS_LABELS = {
    "valid": "Verified (mail server confirmed)",
    "accept_all": "Can't confirm (server accepts all)",
    "domain_can_receive_email": "Domain receives email (mailbox not checked)",
    "invalid": "Invalid (mailbox rejected)",
    "invalid_domain": "Invalid (domain has no mail server)",
    "unknown": "Unknown",
    "temporary_failure": "Unknown (temporary failure)",
    "blocked": "Unknown (server blocked check)",
    "mailbox_full": "Mailbox full",
    "not_checked": "Not checked",
}
WEBSITE_METHOD_LABELS = {"input": "From your file", "search": "Found by web search", "none": "Not found"}
STATUS_LABELS = {"completed": "Done", "failed": "Failed", "pending": "Not processed yet"}
SIGNAL_LABELS = {
    "website_role": "title shown on website", "website_mention": "named on website",
    "structured_data": "in website structured data", "linkedin_confirms": "LinkedIn search result",
    "search_confirms": "public search result",
}

HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
ENRICHED_FILL = PatternFill("solid", fgColor="2E7D32")
LINK_FONT = Font(color="0563C1", underline="single")
GOOD_FILL = PatternFill("solid", fgColor="E2F0D9")
MAYBE_FILL = PatternFill("solid", fgColor="FFF2CC")
BAD_FILL = PatternFill("solid", fgColor="F8D7DA")
CELL_ALIGN = Alignment(vertical="top", wrap_text=False)
FULL_DATA_CELL_LIMIT = 1000  # the CSV keeps full values


def email_type(rec: dict[str, Any]) -> str:
    source_type = rec.get("source_type", "")
    if source_type in ("website", "pdf", "jsonld"):
        return "Published on website"
    if source_type == "search":
        return "Found in public search"
    if source_type == "generated":
        return "Guess (matches pattern seen on site)" if rec.get("pattern_observed") else "Guess (common pattern)"
    if source_type.startswith("provider:"):
        return f"From {source_type.split(':', 1)[1]}"
    return source_type


def _email_fill(rec: dict[str, Any] | None) -> PatternFill | None:
    if not rec:
        return None
    if rec.get("status") in ("invalid", "invalid_domain"):
        return BAD_FILL
    if rec.get("source_type") != "generated" or rec.get("status") == "valid":
        return GOOD_FILL
    return MAYBE_FILL


def _short_url(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    path = parts.path.rstrip("/")
    text = host + path
    return text if len(text) <= 60 else text[:57] + "..."


def _pct(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _num(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and _NUMERIC.match(value.strip()):
        return float(value)
    return None


def _set_cell(ws: Worksheet, row: int, col: int, value: Any, kind: str, limit: int = EXCEL_CELL_LIMIT) -> None:
    if value is None or value == "":
        return
    cell = ws.cell(row=row, column=col)
    cell.alignment = CELL_ALIGN
    if kind == "url" and isinstance(value, str) and value.lower().startswith(("http://", "https://")):
        cell.value = safe_cell(_short_url(value))
        cell.hyperlink = value[:2000]
        cell.font = LINK_FONT
    elif kind == "pct":
        cell.value = value
        cell.number_format = "0%"
    elif kind == "num":
        cell.value = value
    else:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False) \
            if isinstance(value, (dict, list)) else value
        if isinstance(text, str):
            text = text.replace("\r", " ").replace("\n", " ")
            if len(text) > limit:
                text = text[:limit] + f"... [{len(text):,} chars, full text in CSV]"
            text = safe_cell(text)
        cell.value = text


def _write_table(ws: Worksheet, columns: list[tuple[str, float, str]], rows: list[list[Any]], *,
                 enriched_from: int | None = None, freeze: str = "B2", limit: int = EXCEL_CELL_LIMIT) -> None:
    """columns: (header, width, kind) with kind in text|url|pct|num."""
    for c_idx, (header, width, _) in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=c_idx, value=header)
        cell.font = HEADER_FONT
        cell.fill = ENRICHED_FILL if enriched_from and c_idx >= enriched_from else HEADER_FILL
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(c_idx)].width = width
    ws.row_dimensions[1].height = 32
    for r_idx, values in enumerate(rows, start=2):
        for c_idx, ((_, _, kind), value) in enumerate(zip(columns, values), start=1):
            _set_cell(ws, r_idx, c_idx, value, kind, limit)
        ws.row_dimensions[r_idx].height = 18
    ws.freeze_panes = freeze
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{len(rows) + 1}"


def _score_scale(ws: Worksheet, col: int, n_rows: int) -> None:
    if n_rows:
        letter = get_column_letter(col)
        ws.conditional_formatting.add(
            f"{letter}2:{letter}{n_rows + 1}",
            ColorScaleRule(start_type="num", start_value=0, start_color="F8696B", mid_type="num", mid_value=50,
                           mid_color="FFEB84", end_type="num", end_value=100, end_color="63BE7B"),
        )


def _best_email_record(row: dict[str, Any]) -> dict[str, Any] | None:
    email = (row.get("result") or {}).get("email")
    return next((e for e in row.get("emails") or [] if e.get("email") == email), None) if email else None


def _leads_sheet(ws: Worksheet, rows: list[dict[str, Any]]) -> None:
    columns = [
        ("Business", 32, "text"), ("Category", 20, "text"), ("Phone", 16, "text"), ("Address", 40, "text"),
        ("Rating", 8, "num"), ("Reviews", 9, "num"), ("Lead Score", 10, "num"), ("Why This Lead", 45, "text"),
        ("Website", 30, "url"), ("Website Found Via", 18, "text"), ("Website Score", 10, "num"),
        ("Website Issues", 40, "text"),
        ("Decision Maker", 24, "text"), ("Title", 22, "text"), ("Person Confidence", 11, "pct"),
        ("Best Email", 34, "text"), ("Email Belongs To", 22, "text"), ("Email Type", 30, "text"),
        ("Email Status", 38, "text"), ("Email Confidence", 11, "pct"),
        ("Other Public Emails", 40, "text"), ("Guessed Emails (Decision Maker)", 45, "text"),
        ("Decision Maker LinkedIn", 28, "url"), ("Company LinkedIn", 28, "url"), ("Facebook", 28, "url"),
        ("Instagram", 28, "url"), ("Google Maps", 20, "url"), ("Enrichment Status", 14, "text"),
    ]
    ordered = sorted(rows, key=lambda r: -(_num((r.get("result") or {}).get("lead_quality_score")) or -1))
    data, fills = [], []
    for row in ordered:
        b, res = row.get("business") or {}, row.get("result") or {}
        best = _best_email_record(row)
        published = [e for e in row.get("emails") or [] if e.get("source_type") != "generated"
                     and e.get("email") != res.get("email")]
        guesses = [e["email"] for e in row.get("emails") or [] if e.get("source_type") == "generated"
                   and e.get("person_name") == res.get("decision_maker_name") and e.get("email") != res.get("email")]
        data.append([
            b.get("name"), b.get("category"), b.get("phone"), b.get("address"), b.get("rating"), b.get("review_count"),
            _num(res.get("lead_quality_score")), res.get("lead_quality_reasons"),
            res.get("official_website"), WEBSITE_METHOD_LABELS.get(res.get("website_discovery_method", ""), ""),
            _num(res.get("website_quality_score")), res.get("website_issues"),
            res.get("decision_maker_name"), res.get("decision_maker_title"), _pct(res.get("person_confidence")),
            res.get("email"), res.get("email_person"), email_type(best) if best else "",
            EMAIL_STATUS_LABELS.get(res.get("email_status", ""), res.get("email_status", "")),
            _pct(res.get("email_confidence")),
            "; ".join(f"{e['email']} ({(e.get('person_name') or 'business')})" for e in published[:6]),
            "; ".join(guesses[:4]),
            res.get("decision_maker_linkedin"), res.get("linkedin_url") if "/company/" in (res.get("linkedin_url") or "") else "",
            res.get("facebook_url"), res.get("instagram_url"), b.get("maps_url"),
            STATUS_LABELS.get(row.get("status", ""), row.get("status", "")),
        ])
        fills.append(_email_fill(best))
    _write_table(ws, columns, data)
    email_col = [c[0] for c in columns].index("Best Email") + 1
    for r_idx, fill in enumerate(fills, start=2):
        if fill:
            for c in range(email_col, email_col + 5):
                ws.cell(row=r_idx, column=c).fill = fill
    headers = [c[0] for c in columns]
    _score_scale(ws, headers.index("Lead Score") + 1, len(data))
    _score_scale(ws, headers.index("Website Score") + 1, len(data))


def _emails_sheet(ws: Worksheet, rows: list[dict[str, Any]]) -> None:
    columns = [("Business", 32, "text"), ("Email", 36, "text"), ("Belongs To", 24, "text"), ("Type", 32, "text"),
               ("Status", 38, "text"), ("Confidence", 11, "pct"), ("Pattern", 12, "text"),
               ("Chosen As Best", 9, "text"), ("Found At", 40, "url")]
    data, fills = [], []
    for row in rows:
        best = (row.get("result") or {}).get("email")
        emails = sorted(row.get("emails") or [], key=lambda e: (e.get("source_type") == "generated",
                                                               -(e.get("confidence") or 0)))
        for e in emails:
            data.append([
                (row.get("business") or {}).get("name"), e.get("email"),
                e.get("person_name") or ("business mailbox" if e.get("kind") == "generic" else ""),
                email_type(e), EMAIL_STATUS_LABELS.get(e.get("status", ""), e.get("status", "")),
                _pct(e.get("confidence")), e.get("pattern") or "", "Yes" if e.get("email") == best else "",
                e.get("source") if str(e.get("source", "")).startswith("http") else "",
            ])
            fills.append(_email_fill(e))
    _write_table(ws, columns, data)
    for r_idx, fill in enumerate(fills, start=2):
        if fill:
            ws.cell(row=r_idx, column=2).fill = fill


def _people_sheet(ws: Worksheet, rows: list[dict[str, Any]]) -> None:
    columns = [("Business", 32, "text"), ("Name", 24, "text"), ("Title", 26, "text"), ("Role", 18, "text"),
               ("Decision Maker", 10, "text"), ("Confidence", 11, "pct"), ("Evidence", 45, "text"),
               ("Found At", 40, "url"), ("LinkedIn", 30, "url")]
    data = []
    for row in rows:
        dm = (row.get("result") or {}).get("decision_maker_name")
        for p in row.get("people") or []:
            evidence = p.get("evidence") or []
            data.append([
                (row.get("business") or {}).get("name"), p.get("name"), p.get("title"), p.get("role"),
                "Yes" if p.get("name") == dm else "", _pct(p.get("confidence")),
                ", ".join(SIGNAL_LABELS.get(s, s) for s in p.get("signals") or []),
                evidence[0]["source"] if evidence else "", p.get("linkedin_url"),
            ])
    _write_table(ws, columns, data)


def _evidence_sheet(ws: Worksheet, rows: list[dict[str, Any]]) -> None:
    columns = [("Business", 32, "text"), ("Field", 14, "text"), ("Value", 36, "text"), ("Source", 45, "url"),
               ("Source Type", 16, "text"), ("Details", 60, "text")]
    data = []
    for row in rows:
        name = (row.get("business") or {}).get("name")
        ev = (row.get("result") or {}).get("evidence_json") or {}
        for field in ("website", "person", "title", "email"):
            item = ev.get(field)
            if not item or not item.get("value"):
                continue
            details = []
            if item.get("verification"):
                details.append(f"status: {EMAIL_STATUS_LABELS.get(item['verification'], item['verification'])}")
            if item.get("pattern"):
                details.append(f"pattern: {item['pattern']}")
            if item.get("signals"):
                details.append("signals: " + ", ".join(SIGNAL_LABELS.get(s, s) for s in item["signals"]))
            if item.get("detail"):
                details.append(str(item["detail"]))
            source = item.get("source") or ""
            data.append([name, field.title(), item.get("value"), source,
                         WEBSITE_METHOD_LABELS.get(item.get("source_type"), item.get("source_type") or ""),
                         "; ".join(details)])
    _write_table(ws, columns, data)


def _full_data_sheet(ws: Worksheet, df: pd.DataFrame, n_original: int) -> None:
    df = df.drop(columns=[c for c in df.columns if c.startswith("evidence_json")])
    columns = []
    for idx, col in enumerate(df.columns):
        sample = [len(str(v)) for v in df[col].head(100).tolist() if v is not None and v == v]
        width = min(max([len(str(col))] + sample) + 2, 40)
        kind = "url" if idx >= n_original and col.endswith(("_url", "website", "_source", "_linkedin")) else "text"
        columns.append((str(col), max(width, 9), kind))
    data = [[None if (isinstance(v, float) and v != v) else v for v in record]
            for record in df.itertuples(index=False, name=None)]
    _write_table(ws, columns, data, enriched_from=n_original + 1, limit=FULL_DATA_CELL_LIMIT)


def _readme_sheet(ws: Worksheet, filename: str, rows: list[dict[str, Any]]) -> None:
    results = [r.get("result") or {} for r in rows]
    count = lambda pred: sum(1 for res in results if pred(res))  # noqa: E731
    lines: list[tuple[str, Any]] = [
        ("Lead Enrichment Report", ""),
        ("Source file", filename),
        ("Exported", dt.datetime.now().strftime("%Y-%m-%d %H:%M")),
        ("", ""),
        ("Businesses", len(rows)),
        ("Website found", count(lambda r: r.get("official_website"))),
        ("Decision maker found", count(lambda r: r.get("decision_maker_name"))),
        ("Any email", count(lambda r: r.get("email"))),
        ("Email published on website / search", count(lambda r: r.get("all_public_emails"))),
        ("Email verified by mail server", count(lambda r: r.get("email_status") == "valid")),
        ("", ""),
        ("SHEETS", ""),
        ("Leads", "One row per business, best prospects first. Start here."),
        ("Emails", "Every email found or guessed, with where it came from."),
        ("People", "Every person found, with title and source page."),
        ("All Data", "Your original columns (blue headers) + all enrichment columns (green headers)."),
        ("Evidence", "Source of every website, person, title and email."),
        ("", ""),
        ("EMAIL COLORS", ""),
        ("Green", "Email was published on the website / in public search (or verified by the mail server)."),
        ("Yellow", "Guessed address (name + common pattern). Not confirmed. Use with care."),
        ("Red", "Invalid."),
        ("", ""),
        ("EMAIL STATUS", ""),
        *[(label, "") for label in EMAIL_STATUS_LABELS.values()],
        ("", ""),
        ("SCORES", ""),
        ("Lead Score (0-100)", "How good a prospect for website outreach: weak/missing website, reviews, rating, "
                               "decision maker and email found."),
        ("Website Score (0-100)", "Quality of the current website (higher = better site, smaller opportunity)."),
        ("Person / Email Confidence", "How well supported the value is by public evidence. A ranking signal, "
                                      "not a guarantee."),
        ("", ""),
        ("Note", f"Cells longer than {FULL_DATA_CELL_LIMIT} characters are shortened in 'All Data'; "
                 "the CSV download keeps the full text."),
    ]
    for r_idx, (label, value) in enumerate(lines, start=1):
        a = ws.cell(row=r_idx, column=1, value=label)
        ws.cell(row=r_idx, column=2, value=value)
        if label.isupper() or r_idx == 1:
            a.font = Font(bold=True, color="1F3A5F", size=14 if r_idx == 1 else 12)
        elif label:
            a.font = Font(bold=True)
    ws.column_dimensions["A"].width = 36
    ws.column_dimensions["B"].width = 100
    fills = {"Green": GOOD_FILL, "Yellow": MAYBE_FILL, "Red": BAD_FILL}
    for r_idx, (label, _) in enumerate(lines, start=1):
        if label in fills:
            ws.cell(row=r_idx, column=1).fill = fills[label]


def build_workbook(filename: str, original_columns: list[str], rows: list[dict[str, Any]]) -> bytes:
    """rows: dicts with original, business, result, emails, people, status, error."""
    wb = Workbook()
    _leads_sheet(wb.active, rows)
    wb.active.title = "Leads"
    _emails_sheet(wb.create_sheet("Emails"), rows)
    _people_sheet(wb.create_sheet("People"), rows)
    df = build_rows(original_columns, rows)
    _full_data_sheet(wb.create_sheet("All Data"), df, len(useful_columns(original_columns, rows)))
    _evidence_sheet(wb.create_sheet("Evidence"), rows)
    _readme_sheet(wb.create_sheet("Read Me"), filename, rows)
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


# ----------------------------------------------------------------------------- verified list

VERDICT_LABELS = {
    "valid": "Valid (mailbox confirmed)",
    "catch_all": "Catch-all (domain accepts any address)",
    "unverified": "Unverified (server gave no answer)",
    "risky": "Risky",
    "invalid": "Invalid",
}
REC_FILLS = {"Send": GOOD_FILL, "Send with caution": MAYBE_FILL, "Do not send": BAD_FILL}
CHECK_LABELS = {"valid": "Mailbox exists", "accept_all": "Catch-all", "invalid": "Does not exist",
                "mailbox_full": "Mailbox full", "blocked": "Server refused check",
                "temporary_failure": "Retry later", "unknown": "No clear answer", "not_checked": "Not checked"}


def _yn(value: Any) -> str:
    return "Yes" if value is True else "No" if value is False else "?"


def ready_to_send_rows(checks: list[dict[str, Any]], businesses: dict[int, dict[str, Any]],
                       level: str = "caution") -> list[dict[str, Any]]:
    """One row per business: its best address that passed verification at the requested level."""
    allowed = {"Send"} if level == "send" else {"Send", "Send with caution"}
    best: dict[int, dict[str, Any]] = {}
    others: dict[int, list[str]] = {}
    for c in checks:
        if c["recommendation"] not in allowed:
            continue
        bid = c["business_id"]
        current = best.get(bid)
        key = (c["score"], c["result"].get("is_best", False))
        if current is None or key > (current["score"], current["result"].get("is_best", False)):
            if current is not None:
                others.setdefault(bid, []).append(current["email"])
            best[bid] = c
        else:
            others.setdefault(bid, []).append(c["email"])
    out = []
    for bid, c in best.items():
        b = businesses.get(bid, {})
        out.append({"check": c, "business": b.get("business") or {}, "result": b.get("result") or {},
                    "others": others.get(bid, [])})
    out.sort(key=lambda r: (-(_num(r["result"].get("lead_quality_score")) or 0), -r["check"]["score"]))
    return out


READY_COLUMNS = [
    ("Business", 32, "text"), ("Category", 20, "text"), ("Phone", 16, "text"), ("Address", 40, "text"),
    ("Website", 28, "url"), ("Decision Maker", 22, "text"), ("Title", 20, "text"), ("Email", 34, "text"),
    ("Belongs To", 20, "text"), ("How Found", 26, "text"), ("Recommendation", 16, "text"),
    ("Verification Score", 12, "num"), ("Result", 32, "text"), ("Why", 60, "text"),
    ("Other Usable Emails", 36, "text"), ("Lead Score", 10, "num"), ("Google Maps", 18, "url"),
]


def _ready_values(r: dict[str, Any]) -> list[Any]:
    c, b, res = r["check"], r["business"], r["result"]
    detail = c["result"]
    return [
        b.get("name"), b.get("category"), b.get("phone"), b.get("address"), res.get("official_website"),
        res.get("decision_maker_name"), res.get("decision_maker_title"), c["email"],
        detail.get("person") or ("business mailbox" if detail.get("role") else ""),
        ORIGIN_TEXT.get(detail.get("origin"), detail.get("origin")),
        c["recommendation"], c["score"], VERDICT_LABELS.get(c["verdict"], c["verdict"]),
        "; ".join(detail.get("reasons") or []), "; ".join(r["others"][:5]),
        _num(res.get("lead_quality_score")), b.get("maps_url"),
    ]


CHECK_COLUMNS = [
    ("Business", 32, "text"), ("Email", 34, "text"), ("Belongs To", 20, "text"), ("How Found", 26, "text"),
    ("Recommendation", 16, "text"), ("Score", 8, "num"), ("Result", 32, "text"), ("Syntax OK", 9, "text"),
    ("Disposable", 10, "text"), ("Role Mailbox", 10, "text"), ("Free Provider", 10, "text"),
    ("Mail Server (MX)", 30, "text"), ("SPF", 6, "text"), ("DMARC", 7, "text"), ("Mailbox Check", 18, "text"),
    ("Server Reply", 50, "text"), ("Why", 60, "text"), ("Found At", 36, "url"),
]


def _check_values(c: dict[str, Any]) -> list[Any]:
    d = c["result"]
    status = d.get("provider_status") or d.get("smtp_status")
    mx = d.get("mx_host") or {"no_mx": "none", "nxdomain": "domain does not exist", "error": "lookup failed"}.get(
        d.get("mx_status"), "")
    return [
        d.get("business"), c["email"], d.get("person") or "", ORIGIN_TEXT.get(d.get("origin"), d.get("origin")),
        c["recommendation"], c["score"], VERDICT_LABELS.get(c["verdict"], c["verdict"]), _yn(d.get("syntax_ok")),
        _yn(d.get("disposable")), _yn(d.get("role")), _yn(d.get("free")), mx, _yn(d.get("spf")),
        _yn(d.get("dmarc")), CHECK_LABELS.get(status, status), d.get("smtp_detail"),
        "; ".join(d.get("reasons") or []), d.get("source"),
    ]


ORIGIN_TEXT = {"website": "Published on website", "search": "Found in public search", "provider": "From provider",
               "guess_pattern": "Guess (pattern seen on site)", "guess": "Guess (common pattern)"}


def _fill_by_recommendation(ws: Worksheet, recs: list[str], col: int) -> None:
    for r_idx, rec in enumerate(recs, start=2):
        fill = REC_FILLS.get(rec)
        if fill:
            ws.cell(row=r_idx, column=col).fill = fill
            ws.cell(row=r_idx, column=2).fill = fill


def build_verified_workbook(filename: str, checks: list[dict[str, Any]], businesses: dict[int, dict[str, Any]],
                            level: str = "caution") -> bytes:
    """checks: dicts with business_id, email, verdict, recommendation, score, result."""
    wb = Workbook()
    ready = ready_to_send_rows(checks, businesses, level)
    ws = wb.active
    ws.title = "Ready to Send"
    _write_table(ws, READY_COLUMNS, [_ready_values(r) for r in ready])
    rec_col = [c[0] for c in READY_COLUMNS].index("Recommendation") + 1
    for r_idx, r in enumerate(ready, start=2):
        fill = REC_FILLS.get(r["check"]["recommendation"])
        for col in (rec_col, [c[0] for c in READY_COLUMNS].index("Email") + 1):
            ws.cell(row=r_idx, column=col).fill = fill
    _score_scale(ws, [c[0] for c in READY_COLUMNS].index("Lead Score") + 1, len(ready))

    ordered = sorted(checks, key=lambda c: (c["result"].get("business") or "", -c["score"]))
    ws_all = wb.create_sheet("All Checked Emails")
    _write_table(ws_all, CHECK_COLUMNS, [_check_values(c) for c in ordered])
    _fill_by_recommendation(ws_all, [c["recommendation"] for c in ordered], 5)

    removed = [c for c in ordered if c["recommendation"] == "Do not send"]
    ws_rm = wb.create_sheet("Removed")
    _write_table(ws_rm, CHECK_COLUMNS, [_check_values(c) for c in removed])
    _fill_by_recommendation(ws_rm, [c["recommendation"] for c in removed], 5)

    ws_rd = wb.create_sheet("Read Me")
    counts = {k: sum(1 for c in checks if c["recommendation"] == k) for k in REC_FILLS}
    lines = [
        ("Verified Email List", ""), ("Source file", filename),
        ("Exported", dt.datetime.now().strftime("%Y-%m-%d %H:%M")),
        ("Included", "Only 'Send'" if level == "send" else "'Send' and 'Send with caution'"), ("", ""),
        ("Emails checked", len(checks)), ("Send", counts["Send"]), ("Send with caution", counts["Send with caution"]),
        ("Do not send", counts["Do not send"]), ("Businesses ready to contact", len(ready)), ("", ""),
        ("CHECKS PERFORMED", ""),
        ("1. Syntax", "Address is well-formed."),
        ("2. Typo", "Common provider typos (gmial.com, hotmial.com ...)."),
        ("3. Disposable", "Temporary/throwaway email domains are rejected."),
        ("4. Role / free", "info@, sales@ ... (shared mailbox) and gmail/outlook etc. are flagged."),
        ("5. Mail server (MX)", "Domain must have a mail server, or the address can't receive email."),
        ("6. SPF / DMARC", "Signs the domain's email is actively managed."),
        ("7. Mailbox check (SMTP)", "Asks the recipient's mail server if the mailbox exists, then a random "
                                    "address to detect catch-all servers. No email is sent."),
        ("", ""), ("RECOMMENDATION", ""),
        ("Send", "Score 75+: mailbox confirmed, or published by the business on a well-configured domain."),
        ("Send with caution", "Score 50-74: likely fine but not confirmed (e.g. catch-all server). Send in "
                              "small batches and watch bounces."),
        ("Do not send", "Invalid, disposable, no mail server, or an unconfirmed guess. Removed from 'Ready to Send'."),
        ("", ""),
        ("Note", "No verifier can guarantee delivery. Catch-all servers and providers like Yahoo/Microsoft often "
                 "hide whether a mailbox exists."),
    ]
    for r_idx, (label, value) in enumerate(lines, start=1):
        a = ws_rd.cell(row=r_idx, column=1, value=label)
        ws_rd.cell(row=r_idx, column=2, value=value)
        if r_idx == 1 or label.isupper():
            a.font = Font(bold=True, color="1F3A5F", size=14 if r_idx == 1 else 12)
        elif label:
            a.font = Font(bold=True)
        if label in REC_FILLS and r_idx > 12:
            a.fill = REC_FILLS[label]
    ws_rd.column_dimensions["A"].width = 30
    ws_rd.column_dimensions["B"].width = 100
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def verified_csv_bytes(checks: list[dict[str, Any]], businesses: dict[int, dict[str, Any]],
                       level: str = "caution") -> bytes:
    ready = ready_to_send_rows(checks, businesses, level)
    df = pd.DataFrame([_ready_values(r) for r in ready], columns=[c[0] for c in READY_COLUMNS])
    return to_csv_bytes(df)
