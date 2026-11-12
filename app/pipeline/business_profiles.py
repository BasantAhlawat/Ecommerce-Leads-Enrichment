"""Domain knowledge base: which "important points" a Business Type must have (config/domains/*.yaml).

One YAML file per Category ("domain"), `points.yaml` defines the points and maps them to audit checks.
Unknown business types are appended to the domain file with `needs_review: true` so they can be refined by hand."""
from __future__ import annotations

import datetime as dt
import logging
import re
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from app.config import get_settings
from app.models import AuditFinding, AuditReport, ImportantPoint

log = logging.getLogger("profiles")
_LOCK = threading.Lock()


def domains_dir() -> Path:
    return get_settings().config_dir / "domains"


def domain_slug(category: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (category or "").lower().replace("&", " ")).strip("_")
    return slug or "default"


class BusinessProfile(BaseModel):
    domain: str = "default"
    domain_file: str = ""
    business_types: list[str] = Field(default_factory=list)
    known_types: list[str] = Field(default_factory=list)
    new_types: list[str] = Field(default_factory=list)
    required: list[str] = Field(default_factory=list)
    recommended: list[str] = Field(default_factory=list)

    @property
    def point_keys(self) -> list[str]:
        return [*self.required, *(k for k in self.recommended if k not in self.required)]


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_points() -> dict[str, dict[str, Any]]:
    return _read(domains_dir() / "points.yaml")


def load_domain(category: str) -> tuple[dict[str, Any], Path]:
    path = domains_dir() / f"{domain_slug(category)}.yaml"
    data = _read(path)
    if not data:
        path = domains_dir() / "default.yaml"
        data = _read(path)
    return data, path


def split_types(business_type: str) -> list[str]:
    return [t.strip() for t in (business_type or "").split(",") if t.strip()]


def resolve_profile(category: str, business_type: str) -> BusinessProfile:
    """Union of the point lists of every matched type (required wins over recommended)."""
    data, path = load_domain(category)
    types_cfg: dict[str, Any] = data.get("business_types") or {}
    defaults: dict[str, Any] = data.get("default_points") or {}
    profile = BusinessProfile(domain=str(data.get("domain") or "default"), domain_file=path.name,
                              business_types=split_types(business_type))
    required: list[str] = []
    recommended: list[str] = []
    for name in profile.business_types:
        spec = types_cfg.get(name)
        if spec is None:
            profile.new_types.append(name)
            spec = defaults
        else:
            profile.known_types.append(name)
        required += [k for k in (spec or {}).get("required") or [] if k not in required]
        recommended += [k for k in (spec or {}).get("recommended") or [] if k not in recommended]
    if not profile.business_types:
        required = list(defaults.get("required") or [])
        recommended = list(defaults.get("recommended") or [])
    profile.required = required
    profile.recommended = [k for k in recommended if k not in required]
    return profile


def register_new_types(category: str, profile: BusinessProfile) -> list[str]:
    """Append unknown business types to the domain file (created from default.yaml if missing). Returns added names."""
    if not profile.new_types:
        return []
    added: list[str] = []
    with _LOCK:
        path = domains_dir() / f"{domain_slug(category)}.yaml"
        if not path.exists():
            default = _read(domains_dir() / "default.yaml")
            text = (f"# Auto-created {dt.date.today()} for Category \"{category}\" from default.yaml - review the point lists.\n"
                    f"domain: {_yaml_scalar(category or 'default')}\n\n"
                    + yaml.safe_dump({"default_points": default.get("default_points") or {}}, sort_keys=False, width=200)
                    + "\nbusiness_types:\n")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        data = _read(path)
        existing = data.get("business_types") or {}
        defaults = data.get("default_points") or {}
        text = path.read_text(encoding="utf-8")
        if not re.search(r"^business_types:\s*(#.*)?$", text, re.M):
            text = text.rstrip("\n") + "\nbusiness_types:\n"
        if _has_top_level_key_after(text, "business_types"):
            log.warning("%s: 'business_types' must be the last top-level key; new types were not written", path.name)
            return []
        for name in profile.new_types:
            if name in existing:
                continue
            block = yaml.safe_dump({name: {"needs_review": True, "required": list(defaults.get("required") or []),
                                           "recommended": list(defaults.get("recommended") or [])}},
                                   sort_keys=False, width=200, default_flow_style=None)
            indented = "".join("  " + line + "\n" for line in block.rstrip("\n").splitlines())
            text = text.rstrip("\n") + f"\n  # auto-added {dt.date.today()} - needs review\n" + indented
            added.append(name)
        if added:
            path.write_text(text, encoding="utf-8")
    return added


def _has_top_level_key_after(text: str, key: str) -> bool:
    seen = False
    for line in text.splitlines():
        if re.match(rf"^{re.escape(key)}:", line):
            seen = True
            continue
        if seen and re.match(r"^[A-Za-z_][^:\n]*:", line):
            return True
    return False


def _yaml_scalar(value: str) -> str:
    return yaml.safe_dump(value, default_style=None).strip().removesuffix("\n...").strip()


# ----------------------------------------------------------------------------- evaluation

def evaluate_points(profile: BusinessProfile, report: AuditReport, cfg: dict[str, Any]) -> list[ImportantPoint]:
    """Status of every point in the profile from the audit findings."""
    registry = load_points()
    checks_cfg: dict[str, bool] = cfg.get("checks", {})
    categories_run = {c.key for c in report.categories}
    skipped = {s.split(":", 1)[0].strip() for s in report.skipped}

    def is_skipped(check: str) -> bool:
        return check in skipped or any(check.startswith(p[:-1]) for p in skipped if p.endswith("*"))

    findings: dict[str, list[AuditFinding]] = defaultdict(list)
    for f in report.findings():
        findings[f"{f.category}.{f.check}"].append(f)
    out: list[ImportantPoint] = []
    for key in profile.point_keys:
        spec = registry.get(key)
        if spec is None:
            out.append(ImportantPoint(key=key, label=key.replace("_", " "), required=key in profile.required,
                                      status="not checked", detail="point not defined in points.yaml"))
            continue
        negatives: list[AuditFinding] = []
        ran = False
        for check in spec.get("checks") or []:
            cat = check.split(".", 1)[0]
            if not checks_cfg.get(check, True) or cat not in categories_run or is_skipped(check):
                continue
            ran = True
            negatives += [f for f in findings.get(check, []) if not f.positive]
        positives = [f for c in (spec.get("positive") or []) for f in findings.get(c, []) if f.positive]
        if negatives:
            status, detail = "missing", "; ".join(dict.fromkeys(f.message for f in sorted(negatives, key=lambda f: -f.severity)))
        elif ran:
            status, detail = "present", "; ".join(dict.fromkeys(f.message for f in positives))
        else:
            status, detail = "not checked", "check disabled or could not run"
        out.append(ImportantPoint(key=key, label=str(spec.get("label") or key), required=key in profile.required,
                                  status=status, detail=detail[:400], severity=max((f.severity for f in negatives), default=0)))
    return out


def compose_point_reasons(points: list[ImportantPoint], cfg: dict[str, Any]) -> str:
    """Strict mode: only missing important points, required first, then by severity."""
    out_cfg = cfg.get("output", {})
    sep = out_cfg.get("separator", " | ")
    budget = int(out_cfg.get("max_findings", 14))
    missing = sorted((p for p in points if p.status == "missing"), key=lambda p: (not p.required, -p.severity))
    parts = [f"[{'Required' if p.required else 'Recommended'}] {p.label}: {p.detail}" for p in missing[:budget]]
    if parts:
        return sep.join(parts)
    bits = []
    if present := sum(1 for p in points if p.status == "present"):
        bits.append(f"{present} present")
    if unchecked := sum(1 for p in points if p.status == "not checked"):
        bits.append(f"{unchecked} not checked")
    return "No missing important points" + (f" ({', '.join(bits)})" if bits else "")


def format_points(points: list[ImportantPoint], fmt: str = "status") -> str:
    if fmt == "missing":
        return "; ".join(p.label for p in points if p.status == "missing")
    if fmt == "labels":
        return "; ".join(p.label for p in points)
    return "; ".join(f"{p.label}: {p.status}" + (" (required)" if p.required else "") for p in points)


def overall_from_points(points: list[ImportantPoint]) -> int | None:
    scored = [(p.status == "present", 2 if p.required else 1) for p in points if p.status in ("present", "missing")]
    if not scored:
        return None
    return int(round(100 * sum(w for ok, w in scored if ok) / sum(w for _, w in scored)))
