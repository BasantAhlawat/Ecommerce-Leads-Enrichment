"""Target product niche (domain -> sub-niche) and outreach parameter groups, stored in config/niche.yaml.

Domains and sub-niches come from config/categories.yaml plus custom niches added in the dashboard. When a niche is
active, only websites classified into that domain + sub-niche are enriched further."""
from __future__ import annotations

import copy
import re
import threading
from pathlib import Path
from typing import Any

import yaml

from app.config import get_settings, load_audit, load_categories
from app.models import BusinessClassification, EcommerceCheck
from app.pipeline import business_profiles as profiles

MODES = ("required", "recommended", "off")
DEFAULT_GROUPS = {"conversion": "required", "trust": "required", "performance": "required", "transparency": "required",
                  "product_quality": "recommended", "engagement": "recommended", "ui": "recommended",
                  "seo": "recommended", "retention": "recommended", "business": "off"}
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 &/()',.+-]{1,59}")
_LOCK = threading.Lock()


def settings_path() -> Path:
    return get_settings().config_dir / "niche.yaml"


def _state() -> dict[str, Any]:
    path = settings_path()
    data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}
    return {"active": data.get("active"), "ecommerce_only": bool(data.get("ecommerce_only", False)),
            "groups": {**DEFAULT_GROUPS, **(data.get("groups") or {})},
            "custom": {d: list(v or []) for d, v in (data.get("custom") or {}).items()}}


def _save(state: dict[str, Any]) -> None:
    text = ("# Dashboard Niche tab state.\n"
            "# active: selected product niches (empty = every niche); legacy single targets are also supported.\n"
            "# ecommerce_only: only process websites detected as online stores (platform, catalog, product data, cart).\n"
            "# groups: audit parameter groups used for Reasons of Outreach (required | recommended | off).\n"
            "# custom: niches added from the dashboard, per domain.\n")
    settings_path().write_text(text + yaml.safe_dump(state, sort_keys=False, allow_unicode=True, width=200),
                               encoding="utf-8")


def taxonomy() -> dict[str, dict[str, list[str]]]:
    base = copy.deepcopy(load_categories())
    for domain, names in _state()["custom"].items():
        if domain in base:
            for name in names:
                base[domain].setdefault(name, [name.lower()])
    return base


def _group_labels() -> dict[str, str]:
    cats = load_audit().get("categories") or {}
    return {key: str((cats.get(key) or {}).get("label") or key) for key in dict.fromkeys([*cats, *DEFAULT_GROUPS])}


def catalog() -> dict[str, Any]:
    state = _state()
    domains = [{"domain": domain, "niches": [{"name": name, "custom": name in state["custom"].get(domain, [])}
                                             for name in niches]}
               for domain, niches in taxonomy().items()]
    groups = [{"key": key, "label": label, "mode": state["groups"].get(key, "off")} for key, label in _group_labels().items()]
    return {"active": get_active(), "targets": get_targets(), "domains": domains, "groups": groups,
            "ecommerce_only": get_ecommerce_only()}


def get_ecommerce_only() -> bool:
    return _state()["ecommerce_only"]


def set_ecommerce_only(enabled: bool) -> bool:
    with _LOCK:
        state = _state()
        state["ecommerce_only"] = bool(enabled)
        _save(state)
    return get_ecommerce_only()


def _clean(name: str) -> str:
    name = " ".join((name or "").split())
    if not NAME_RE.fullmatch(name):
        raise ValueError("Invalid niche name")
    return name


def add_custom(domain: str, name: str) -> str:
    name = _clean(name)
    if domain not in load_categories():
        raise KeyError(f"Unknown domain: {domain}")
    with _LOCK:
        if any(existing.lower() == name.lower() for existing in taxonomy()[domain]):
            raise ValueError("This niche already exists in the domain")
        state = _state()
        state["custom"].setdefault(domain, []).append(name)
        _save(state)
    return name


def remove_custom(domain: str, name: str) -> None:
    with _LOCK:
        state = _state()
        if name not in state["custom"].get(domain, []):
            raise KeyError(f"Not a custom niche: {name}")
        state["custom"][domain].remove(name)
        if not state["custom"][domain]:
            del state["custom"][domain]
        active = state["active"] or []
        if isinstance(active, dict):
            active = [active]
        state["active"] = [target for target in active if target != {"domain": domain, "niche": name}]
        _save(state)


def get_active() -> dict[str, str] | None:
    return next(iter(get_targets()), None)


def get_targets() -> list[dict[str, str]]:
    active = _state()["active"] or []
    if isinstance(active, dict):
        active = [active]
    known = taxonomy()
    targets = []
    for target in active:
        domain, niche = target.get("domain"), target.get("niche")
        if niche in known.get(domain, {}):
            value = {"domain": domain, "niche": niche}
            if value not in targets:
                targets.append(value)
    return targets


def set_targets(targets: list[dict[str, str]]) -> list[dict[str, str]]:
    with _LOCK:
        known = taxonomy()
        selected = []
        for target in targets:
            domain, niche = target.get("domain"), target.get("niche")
            if not domain or not niche or niche not in known.get(domain, {}):
                raise KeyError(f"Unknown niche: {domain} / {niche}")
            value = {"domain": domain, "niche": niche}
            if value not in selected:
                selected.append(value)
        state = _state()
        state["active"] = selected
        _save(state)
    return get_targets()


def set_active(domain: str | None, niche: str | None) -> dict[str, str] | None:
    with _LOCK:
        state = _state()
        if domain and niche:
            if niche not in taxonomy().get(domain, {}):
                raise KeyError(f"Unknown niche: {domain} / {niche}")
            state["active"] = {"domain": domain, "niche": niche}
        else:
            state["active"] = None
        _save(state)
    return get_active()


def get_groups() -> dict[str, str]:
    return _state()["groups"]


def set_groups(groups: dict[str, str]) -> dict[str, str]:
    known = _group_labels()
    bad = [k for k, v in groups.items() if k not in known or v not in MODES]
    if bad:
        raise ValueError(f"Invalid parameter groups: {', '.join(bad)}")
    with _LOCK:
        state = _state()
        state["groups"].update(groups)
        _save(state)
    return state["groups"]


def point_group(spec: dict[str, Any]) -> str:
    checks = spec.get("checks") or []
    return str(checks[0]).split(".", 1)[0] if checks else ""


def niche_profile(active: dict[str, str], groups: dict[str, str]) -> profiles.BusinessProfile:
    required: list[str] = []
    recommended: list[str] = []
    for key, spec in profiles.load_points().items():
        mode = groups.get(point_group(spec or {}), "off")
        if mode == "required":
            required.append(key)
        elif mode == "recommended":
            recommended.append(key)
    return profiles.BusinessProfile(domain=active["domain"], business_types=[active["niche"]],
                                    known_types=[active["niche"]], required=required, recommended=recommended)


def matches(active: dict[str, str], classification: BusinessClassification | None) -> tuple[bool, str]:
    if classification is None or classification.source == "unavailable":
        why = classification.explanation if classification else "website could not be classified"
        return False, f"not classified ({why[:160]})"
    found = f"{classification.category or 'unknown'} / {classification.niche or 'unknown niche'}"
    if classification.category.lower() != active["domain"].lower() or classification.niche.lower() != active["niche"].lower():
        return False, f"classified as {found}"
    return True, ""


def matches_any(targets: list[dict[str, str]], classification: BusinessClassification | None) -> tuple[bool, str]:
    if not targets or any(matches(target, classification)[0] for target in targets):
        return True, ""
    return matches(targets[0], classification)


def matches_filters(targets: list[dict[str, str]], ecommerce_only: bool,
                    classification: BusinessClassification | None,
                    ecommerce: EcommerceCheck | None = None) -> tuple[bool, str]:
    ok, why = matches_any(targets, classification)
    if not ok or not ecommerce_only:
        return ok, why
    if ecommerce and ecommerce.is_ecommerce:
        return True, ""
    return False, f"not an e-commerce website ({ecommerce.reason if ecommerce and ecommerce.reason else 'no store signals'})"
