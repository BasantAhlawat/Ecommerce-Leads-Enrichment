"""Configurable title vocabulary, category detection and decision-maker priority."""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from app.config import load_roles


class RoleConfig:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.alias_to_canonical: dict[str, str] = {}
        for canonical, aliases in (cfg.get("titles") or {}).items():
            for alias in [canonical, *(aliases or [])]:
                self.alias_to_canonical.setdefault(alias.lower(), canonical)
        aliases_sorted = sorted(self.alias_to_canonical, key=len, reverse=True)
        self.title_alternation = "|".join(re.escape(a).replace(r"\ ", r"\s+") for a in aliases_sorted)
        self._title_re = re.compile(rf"(?<![A-Za-z])(?:{self.title_alternation})(?![A-Za-z])", re.I)
        self.non_decision = set(cfg.get("non_decision_makers") or [])
        self.generic_priority: list[str] = list(cfg.get("generic_priority") or [])
        self.categories: list[tuple[str, re.Pattern, list[str]]] = []
        for key, spec in (cfg.get("categories") or {}).items():
            pattern = re.compile(r"\b(?:" + "|".join(spec.get("match") or []) + ")", re.I)
            self.categories.append((key, pattern, list(spec.get("priority") or [])))

    def find_titles(self, text: str) -> list[tuple[str, str, int]]:
        """All (canonical, matched_text, start) title mentions, in order."""
        out = []
        for m in self._title_re.finditer(text or ""):
            phrase = re.sub(r"\s+", " ", m.group(0).lower())
            canonical = self.alias_to_canonical.get(phrase)
            if canonical:
                out.append((canonical, m.group(0), m.start()))
        return out

    def canonical_title(self, text: str) -> str | None:
        """Best canonical title within a title string ("Owner & Lead Dentist" -> Owner)."""
        found = self.find_titles(text)
        if not found:
            return None
        decision = [f for f in found if f[0] not in self.non_decision]
        return (decision or found)[0][0]

    def detect_category(self, category_text: str, business_name: str = "") -> str | None:
        for text in (category_text, business_name):
            if not text:
                continue
            for key, pattern, _ in self.categories:
                if pattern.search(text):
                    return key
        return None

    def priority_list(self, category_key: str | None) -> list[str]:
        for key, _, priority in self.categories:
            if key == category_key:
                return priority
        return self.generic_priority

    def role_rank(self, role: str | None, category_key: str | None) -> float:
        """1.0 for the most wanted role, decreasing; small for unknown titles; 0 for staff."""
        if not role:
            return 0.02
        if role in self.non_decision:
            return 0.0
        priority = self.priority_list(category_key)
        if role in priority:
            return round(1.0 - priority.index(role) / (len(priority) + 1), 4)
        if role in self.generic_priority:
            return round(0.4 * (1.0 - self.generic_priority.index(role) / (len(self.generic_priority) + 1)), 4)
        return 0.1


@lru_cache
def get_role_config() -> RoleConfig:
    return RoleConfig(load_roles())
