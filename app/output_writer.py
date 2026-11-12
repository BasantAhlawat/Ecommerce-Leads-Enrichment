"""Incremental output workbook: the input sheet with the enabled columns filled in, saved after every row."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.db import Repository
from app.pipeline.exporter import safe_cell, useful_columns
from app.pipeline.fields import input_columns

log = logging.getLogger("output")

HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
FILLED_FILL = PatternFill("solid", fgColor="2E7D32")
WRAP = Alignment(vertical="top", wrap_text=True)
TOP = Alignment(vertical="top", wrap_text=False)
STATUS_LABELS = {"completed": "Done", "failed": "Failed", "pending": "Queued", "duplicate": "Duplicate",
                 "skipped": "Skipped"}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text).lower())


class OutputWriter:
    def __init__(self, repo: Repository, job_id: int, out_path: Path, fields_cfg: dict[str, Any],
                 *, min_interval: float = 2.0):
        self.repo = repo
        self.job_id = job_id
        self.out_path = out_path
        self.fields = {k: v for k, v in fields_cfg.items() if (v or {}).get("enabled")}
        self.min_interval = min_interval
        self._last_save = 0.0
        self._dirty = False
        self._lock = threading.Lock()
        self.last_error: str | None = None

    # ------------------------------------------------------------------ layout
    def _columns(self, original: list[str]) -> tuple[list[str], dict[str, str]]:
        """Return (ordered headers, field_key -> header). Reuse input columns whose header matches a field label
        (fuzzy, so 'Resons of Outreach' still maps to 'Reasons of Outreach')."""
        headers = list(original)
        found = input_columns(original, self.fields)
        mapping: dict[str, str] = {}
        for key, cfg in self.fields.items():
            label = cfg.get("label", key)
            existing = found.get(key)
            if key == "sub_category" and existing and _slug(existing) == "subcategory" and label != existing:
                headers[headers.index(existing)] = label
                existing = label
            if existing is None:
                headers.append(label)
                existing = label
            mapping[key] = existing
        status_col = "Enrichment Status"
        if status_col not in headers:
            headers.append(status_col)
        return headers, mapping

    # ------------------------------------------------------------------ build
    def build(self) -> Workbook:
        job = self.repo.get_job(self.job_id)
        rows = self.repo.job_businesses(self.job_id, include_duplicates=True)
        originals = useful_columns(job.original_columns, [{"original": r.original} for r in rows])
        headers, mapping = self._columns(originals)
        filled_headers = set(mapping.values())

        wb = Workbook()
        ws = wb.active
        ws.title = "Leads"
        ws.append(headers)
        for idx, h in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=idx)
            cell.font = HEADER_FONT
            cell.fill = FILLED_FILL if h in filled_headers else HEADER_FILL
        ws.freeze_panes = "A2"
        reasons_header = mapping.get("reasons_of_outreach")
        wrap_headers = {h for h in (reasons_header, mapping.get("email_message")) if h}
        for r in rows:
            values = {h: r.original.get(h, "") for h in originals}
            fields = r.fields or {}
            for key, header in mapping.items():
                val = fields.get(key, "")
                prefilled = bool(str(values.get(header) or "").strip())
                if not prefilled or (key == "website" and val):  # prefilled input cells are kept; URLs normalized
                    values[header] = val if val is not None else ""
            if r.status == "duplicate":
                values["Enrichment Status"] = "Duplicate"
            else:
                values["Enrichment Status"] = STATUS_LABELS.get(r.status, r.status.replace("_", " ").title())
                if r.status in ("failed", "skipped") and r.error:
                    values["Enrichment Status"] += f": {r.error[:120]}"
            ws.append([safe_cell(values.get(h, "")) for h in headers])
        for idx, h in enumerate(headers, start=1):
            letter = get_column_letter(idx)
            if h in wrap_headers:
                ws.column_dimensions[letter].width = 110 if h == reasons_header else 80
                for cell in ws[letter][1:]:
                    cell.alignment = WRAP
            else:
                width = max([len(str(h))] + [len(str(c.value or "")) for c in ws[letter][1:50]])
                ws.column_dimensions[letter].width = min(60, max(12, width + 2))
                for cell in ws[letter][1:]:
                    cell.alignment = TOP

        self._audit_sheet(wb, rows)
        self._readme_sheet(wb, job.filename)
        return wb

    def _audit_sheet(self, wb: Workbook, rows) -> None:  # noqa: ANN001
        ws = wb.create_sheet("Audit Details")
        ws.append(["Website", "Platform", "Overall Score", "Category", "Priority", "Category Score", "Finding", "Evidence"])
        for c in ws[1]:
            c.font, c.fill = HEADER_FONT, HEADER_FILL
        ws.freeze_panes = "A2"
        for r in rows:
            audit = r.audit or {}
            website = (r.fields or {}).get("website") or (r.business or {}).get("website", "")
            opener = (r.snapshot or {}).get("personalized_opener") or {}
            for evidence in opener.get("evidence", []):
                ws.append([website, audit.get("platform", ""), "", "Personalized line", opener.get("strategy", ""), "",
                           safe_cell(evidence.get("value", "")), safe_cell(evidence.get("source", ""))])
            if opener.get("source") == "unavailable":
                ws.append([website, "", "", "Personalized line", "Not generated", "",
                           safe_cell(opener.get("explanation", "")), ""])
            if not audit:
                continue
            for p in audit.get("points", []):
                ws.append([website, audit.get("platform", ""), audit.get("overall_score", ""),
                           f"Important point ({audit.get('business_type') or 'generic'})",
                           "Required" if p.get("required") else "Recommended", "",
                           safe_cell(f"{p.get('label', '')}: {p.get('status', '')}"), safe_cell(p.get("detail", ""))])
            for cat in audit.get("categories", []):
                for f in cat.get("findings", []):
                    if f.get("positive"):
                        continue
                    ws.append([website, audit.get("platform", ""), audit.get("overall_score", ""), cat.get("label", ""),
                               cat.get("priority", ""), cat.get("score", ""), safe_cell(f.get("message", "")),
                               safe_cell(f.get("evidence", ""))])
            for skipped in audit.get("skipped", []):
                ws.append([website, audit.get("platform", ""), audit.get("overall_score", ""), "(not assessed)", "", "",
                           safe_cell(skipped), ""])
        for idx, width in enumerate([32, 12, 10, 30, 12, 10, 90, 50], start=1):
            ws.column_dimensions[get_column_letter(idx)].width = width

    def _readme_sheet(self, wb: Workbook, filename: str) -> None:
        ws = wb.create_sheet("Read Me")
        lines = [
            f"Source file: {filename}",
            "Green header columns were filled by the Lead Enrichment Engine; other columns are copied from the input.",
            "Reasons of Outreach: '[Required|Recommended] Important point: what is missing | ...' - only the points that the "
            "website's Business Type must have (config/domains/<category>.yaml), required ones first.",
            "Important Points of Business: every point of the Business Type with present / missing / not checked.",
            "Audit Details sheet: one row per finding with the page it was observed on and the per-category score (0-100, higher = better).",
            "Enrichment Status: Done / Failed (with reason) / Queued. Re-run `resume` to retry failed rows.",
            "Enable or disable output columns in config/fields.yaml; tune checks in config/audit.yaml.",
        ]
        for ln in lines:
            ws.append([ln])
        ws.column_dimensions["A"].width = 140

    # ------------------------------------------------------------------ save
    def mark_dirty(self) -> None:
        self._dirty = True

    def save(self, force: bool = False) -> bool:
        with self._lock:
            now = time.monotonic()
            if not force and (not self._dirty or now - self._last_save < self.min_interval):
                return False
            try:
                wb = self.build()
                tmp = self.out_path.with_suffix(self.out_path.suffix + ".tmp")
                self.out_path.parent.mkdir(parents=True, exist_ok=True)
                wb.save(tmp)
                os.replace(tmp, self.out_path)
                self._dirty, self._last_save, self.last_error = False, now, None
                return True
            except PermissionError:
                self.last_error = f"{self.out_path.name} is open in another program; will retry"
                log.warning(self.last_error)
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("Could not write output workbook")
            return False
