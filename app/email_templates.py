"""Email templates stored in config/email_templates.xml, rendered with {placeholder|fallback} values."""
from __future__ import annotations

import re
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from app.config import get_settings

PLACEHOLDER_HELP = {
    "first_name": "Decision maker's first name",
    "last_name": "Decision maker's last name",
    "name": "Decision maker's full name",
    "title": "Decision maker's job title",
    "company": "Store / business name",
    "website": "Website URL",
    "domain": "Website domain, e.g. acme.com",
    "personalized_line": "AI personalized opening line",
}
PLACEHOLDERS = tuple(PLACEHOLDER_HELP)
NO_PERSONALIZATION = "NO_VALID_PERSONALIZATION"
_PLACEHOLDER = re.compile(r"\{(\w+)(?:\|([^{}]*))?\}")
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_LOCK = threading.Lock()


def templates_path() -> Path:
    return get_settings().config_dir / "email_templates.xml"


def load_templates() -> dict[str, Any]:
    path = templates_path()
    if not path.exists():
        return {"selected": None, "templates": []}
    root = ET.parse(path).getroot()  # trusted local config file
    templates = []
    for node in root.findall("template"):
        name = (node.findtext("name") or "").strip()
        if not name:
            continue
        tags = [t.strip() for t in (node.findtext("tags") or "").split(",") if t.strip()]
        templates.append({"name": name, "tags": tags, "message": (node.findtext("message") or "").strip("\n")})
    names = [t["name"] for t in templates]
    selected = root.get("selected")
    return {"selected": selected if selected in names else None, "templates": templates}


def selected_template() -> dict[str, Any] | None:
    data = load_templates()
    return next((t for t in data["templates"] if t["name"] == data["selected"]), None)


def set_selected(name: str | None) -> str | None:
    with _LOCK:
        data = load_templates()
        if name and name not in [t["name"] for t in data["templates"]]:
            raise KeyError(f"Unknown template: {name}")
        path = templates_path()
        text = path.read_text(encoding="utf-8")
        value = (name or "").replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
        text, count = re.subn(r'(<templates\b[^>]*?\sselected=")[^"]*(")', lambda m: m.group(1) + value + m.group(2), text, count=1)
        if not count:
            text = re.sub(r"<templates\b", lambda m: f'<templates selected="{value}"', text, count=1)
        path.write_text(text, encoding="utf-8")
    return load_templates()["selected"]


def unknown_placeholders(message: str) -> list[str]:
    return sorted({m.group(1) for m in _PLACEHOLDER.finditer(message)} - set(PLACEHOLDERS))


def _write(selected: str | None, templates: list[dict[str, Any]]) -> None:
    """Rewrite the template list, keeping everything before <templates> (XML declaration + help comment)."""
    path = templates_path()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    start = text.find("<templates")
    head = text[:start] if start >= 0 else '<?xml version="1.0" encoding="UTF-8"?>\n'
    lines = [f'<templates selected="{escape(selected or "", {chr(34): "&quot;"})}">']
    for t in templates:
        message = t["message"].replace("]]>", "]]]]><![CDATA[>")
        lines += ["  <template>", f"    <name>{escape(t['name'])}</name>",
                  f"    <tags>{escape(', '.join(t['tags']))}</tags>",
                  f"    <message><![CDATA[{message}]]></message>", "  </template>"]
    lines.append("</templates>")
    path.write_text(head + "\n".join(lines) + "\n", encoding="utf-8")


def save_template(original_name: str | None, name: str, tags: list[str], message: str) -> dict[str, Any]:
    name = " ".join((name or "").split())
    tags = list(dict.fromkeys(t for raw in tags for t in (" ".join(p.split()) for p in raw.split(",")) if t))
    message = (message or "").replace("\r\n", "\n").strip("\n")
    if not 1 <= len(name) <= 120:
        raise ValueError("Template name must be 1-120 characters")
    if len(tags) > 20 or any(len(t) > 40 for t in tags):
        raise ValueError("Use at most 20 tags of up to 40 characters")
    if not message.strip() or len(message) > 20000:
        raise ValueError("Message must be 1-20000 characters")
    if any(_INVALID_XML.search(value) for value in (name, message, *tags)):
        raise ValueError("Text contains unsupported control characters")
    with _LOCK:
        data = load_templates()
        templates, selected = data["templates"], data["selected"]
        names = [t["name"] for t in templates]
        if original_name and original_name not in names:
            raise KeyError(f"Unknown template: {original_name}")
        if any(n.casefold() == name.casefold() and n != original_name for n in names):
            raise ValueError("A template with this name already exists")
        template = {"name": name, "tags": tags, "message": message}
        if original_name:
            templates[names.index(original_name)] = template
            if selected == original_name:
                selected = name
        else:
            templates.append(template)
        _write(selected, templates)
    return {"template": template, "unknown_placeholders": unknown_placeholders(message)}


def delete_template(name: str) -> None:
    with _LOCK:
        data = load_templates()
        if name not in [t["name"] for t in data["templates"]]:
            raise KeyError(f"Unknown template: {name}")
        _write(None if data["selected"] == name else data["selected"],
               [t for t in data["templates"] if t["name"] != name])


def render(message: str, values: dict[str, str]) -> str:
    def fill(match: re.Match) -> str:
        key, fallback = match.group(1), match.group(2)
        if key not in PLACEHOLDERS:
            return match.group(0)
        value = (values.get(key) or "").strip() or (fallback or "")
        if value.endswith(".") and match.string[match.end():match.end() + 1] == ".":
            value = value[:-1]
        return value

    text = _PLACEHOLDER.sub(fill, message)
    text = "\n".join(line.rstrip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_OTHER_ORG = re.compile(r"\b(?:of|at|from)\s+(?:the\s+)?([A-Z][\w&'.\- ]{2,})")


def greeting_person(person: Any, company: str) -> Any:
    """The decision maker, or None when the name/title doesn't look like someone working at this company."""
    if person is None:
        return None
    name = (getattr(person, "name", "") or "").strip()
    parts = re.sub(r"[\u200e\u200f]", "", name).split()
    if not 2 <= len(parts) <= 3 or not all(re.fullmatch(r"[A-Z][a-zA-Z'\-]+", p) for p in parts):
        return None
    from app.pipeline.extractors import NAME_STOPWORDS

    if any(p.lower() in NAME_STOPWORDS for p in parts):
        return None
    title = getattr(person, "title", "") or ""
    brand = {t for t in re.findall(r"[a-z0-9]+", company.lower()) if len(t) > 2}
    for org in _OTHER_ORG.findall(title):
        if not brand & set(re.findall(r"[a-z0-9]+", org.lower())):
            return None
    return person


def template_values(*, decision_maker: Any, company: str, website: str, domain: str, personalized_line: str) -> dict[str, str]:
    decision_maker = greeting_person(decision_maker, company or domain)
    name = re.sub(r"[\u200e\u200f]", "", (getattr(decision_maker, "name", "") or "")).strip() if decision_maker else ""
    parts = name.split()
    return {
        "first_name": parts[0] if parts else "",
        "last_name": parts[-1] if len(parts) > 1 else "",
        "name": name,
        "title": ((getattr(decision_maker, "title", "") or getattr(decision_maker, "role", "") or "") if decision_maker else ""),
        "company": company,
        "website": website,
        "domain": domain,
        "personalized_line": "" if personalized_line.strip() == NO_PERSONALIZATION else personalized_line,
    }
