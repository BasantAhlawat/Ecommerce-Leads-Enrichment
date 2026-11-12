"use strict";

const $ = (sel) => document.querySelector(sel);

async function api(path, options = {}) {
  const res = await fetch(path, options);
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch (_) { /* not json */ }
    throw new Error(detail);
  }
  return res.json();
}

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (cls) node.className = cls;
  return node;
}

const sendJson = (method, path, body) => api(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

function status(selector, text, isError = false) {
  const node = $(selector);
  node.textContent = isError ? `${text}. Restart the dashboard (python -m app.cli serve) if this persists.` : text;
  node.className = isError ? "warn" : "muted";
}

// ---------------------------------------------------------------- tabs
document.querySelectorAll(".tab").forEach((btn) => btn.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach((b) => {
    b.classList.toggle("active", b === btn);
    if (b === btn) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  });
  document.querySelectorAll(".page").forEach((p) => p.classList.toggle("active", p.id === `page-${btn.dataset.page}`));
}));

// ---------------------------------------------------------------- Excel columns
async function loadFields() {
  const fields = await api("/api/fields");
  $("#fields").replaceChildren(...fields.map((field) => {
    const li = el("li");
    const label = el("label");
    const box = el("input");
    box.type = "checkbox";
    box.checked = field.enabled;
    box.disabled = field.locked;
    box.addEventListener("change", async () => {
      box.disabled = true;
      try {
        const res = await sendJson("PUT", `/api/fields/${encodeURIComponent(field.key)}`, { enabled: box.checked });
        box.checked = res.enabled;
        status("#fields-msg", `${field.label}: ${res.enabled ? "enabled" : "disabled"}`);
      } catch (err) {
        box.checked = !box.checked;
        status("#fields-msg", `Could not save ${field.label}: ${err.message}`, true);
      } finally {
        box.disabled = field.locked;
      }
    });
    label.append(box, el("span", field.label));
    if (field.locked) label.append(el("span", "always on", "muted"));
    li.append(label);
    return li;
  }));
}

// ---------------------------------------------------------------- templates (shared state)
const state = { templates: [], selected: null, placeholders: [], editing: null, dirty: false };
const SAMPLE = { first_name: "Jane", last_name: "Miller", name: "Jane Miller", title: "Founder", company: "Acme Store",
                 website: "https://acme.com", domain: "acme.com", personalized_line: "(AI personalized line appears here)" };
const PLACEHOLDER_RE = /\{(\w+)(?:\|([^{}]*))?\}/g;

function render(message) {
  const keys = new Set(state.placeholders.map((p) => p.key));
  const text = message.replace(PLACEHOLDER_RE, (match, key, fallback) => (keys.has(key) ? (SAMPLE[key] || fallback || "") : match));
  return text.split("\n").map((line) => line.trimEnd()).join("\n").replace(/\n{3,}/g, "\n\n").trim();
}

function unknownFields(message) {
  const keys = new Set(state.placeholders.map((p) => p.key));
  return [...new Set([...message.matchAll(PLACEHOLDER_RE)].map((m) => m[1]).filter((k) => !keys.has(k)))];
}

function tagChips(tags) { return tags.map((tag) => el("li", tag, "badge")); }

async function loadTemplates() {
  const data = await api("/api/templates");
  state.templates = data.templates;
  state.selected = data.selected;
  state.placeholders = data.placeholders;
  renderSelect();
  renderList();
  renderInsertMenu();
}

// ---------------------------------------------------------------- settings: selected template
function showSelected(name) {
  const template = state.templates.find((t) => t.name === name);
  $("#template-tags").replaceChildren(...(template ? tagChips(template.tags) : []));
  $("#template-preview").textContent = template ? template.message : "No template selected: the Email Message column stays empty.";
}

function renderSelect() {
  const none = el("option", "None");
  none.value = "";
  $("#template-select").replaceChildren(none, ...state.templates.map((t) => {
    const opt = el("option", t.name);
    opt.value = t.name;
    return opt;
  }));
  $("#template-select").value = state.selected || "";
  showSelected(state.selected);
}

$("#template-select").addEventListener("change", async (e) => {
  const select = e.target;
  select.disabled = true;
  try {
    const res = await sendJson("PUT", "/api/templates/selected", { name: select.value || null });
    state.selected = res.selected;
    select.value = res.selected || "";
    showSelected(res.selected);
    renderList();
    status("#template-msg", res.selected ? `Selected: ${res.selected}` : "No template selected");
  } catch (err) {
    select.value = state.selected || "";
    status("#template-msg", `Could not save: ${err.message}`, true);
  } finally {
    select.disabled = false;
  }
});

// ---------------------------------------------------------------- editor: list + form
function confirmDiscard() {
  return !state.dirty || confirm("Discard unsaved changes to this template?");
}

function renderList() {
  $("#template-list").replaceChildren(...state.templates.map((t) => {
    const li = el("li");
    const btn = el("button", null, t.name === state.editing ? "template-item current" : "template-item");
    btn.type = "button";
    if (t.name === state.editing) btn.setAttribute("aria-current", "true");
    const title = el("span", t.name, "template-name");
    btn.append(title);
    if (t.name === state.selected) btn.append(el("span", "in use", "badge valid"));
    if (t.unknown_placeholders && t.unknown_placeholders.length) btn.append(el("span", "unknown fields", "badge accept_all"));
    const tags = el("span", t.tags.join(", "), "muted");
    btn.append(tags);
    btn.addEventListener("click", () => { if (confirmDiscard()) openTemplate(t.name); });
    li.append(btn);
    return li;
  }));
}

function openTemplate(name) {
  const template = state.templates.find((t) => t.name === name);
  state.editing = template ? template.name : null;
  $("#edit-title").textContent = template ? `Edit: ${template.name}` : "New template";
  $("#edit-name").value = template ? template.name : "";
  $("#edit-tags").value = template ? template.tags.join(", ") : "";
  $("#edit-message").value = template ? template.message : "Hi {first_name|there},\n\n{personalized_line}\n\n";
  $("#delete-template").disabled = !template;
  $("#edit-msg").textContent = "";
  state.dirty = false;
  hideSuggestions();
  refreshEditor();
  renderList();
}

function parseTags(value) { return [...new Set(value.split(",").map((t) => t.trim().replace(/\s+/g, " ")).filter(Boolean))]; }

function refreshEditor() {
  const message = $("#edit-message").value;
  $("#edit-tag-chips").replaceChildren(...tagChips(parseTags($("#edit-tags").value)));
  $("#edit-preview").textContent = render(message) || "(empty)";
  const unknown = unknownFields(message);
  $("#unknown-fields").textContent = unknown.length
    ? `Unknown fields (copied into emails as written): ${unknown.map((k) => `{${k}}`).join(", ")}`
    : "";
}

["#edit-name", "#edit-tags", "#edit-message"].forEach((sel) => $(sel).addEventListener("input", () => {
  state.dirty = true;
  refreshEditor();
}));

$("#new-template").addEventListener("click", () => { if (confirmDiscard()) { openTemplate(null); $("#edit-name").focus(); } });

$("#template-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = { original_name: state.editing, name: $("#edit-name").value, tags: parseTags($("#edit-tags").value),
                 message: $("#edit-message").value };
  if (!body.name.trim()) { status("#edit-msg", "Enter a template name", true); $("#edit-name").focus(); return; }
  $("#save-template").disabled = true;
  try {
    const res = await sendJson("PUT", "/api/templates", body);
    await loadTemplates();
    openTemplate(res.template.name);
    status("#edit-msg", res.unknown_placeholders.length
      ? `Saved, but check unknown fields: ${res.unknown_placeholders.map((k) => `{${k}}`).join(", ")}` : "Saved");
  } catch (err) {
    status("#edit-msg", `Could not save: ${err.message}`, true);
  } finally {
    $("#save-template").disabled = false;
  }
});

$("#delete-template").addEventListener("click", async () => {
  const name = state.editing;
  if (!name || !confirm(`Delete template "${name}"? This cannot be undone.`)) return;
  try {
    await api(`/api/templates?${new URLSearchParams({ name })}`, { method: "DELETE" });
    state.dirty = false;
    await loadTemplates();
    openTemplate(null);
    status("#edit-msg", `Deleted ${name}`);
  } catch (err) {
    status("#edit-msg", `Could not delete: ${err.message}`, true);
  }
});

window.addEventListener("beforeunload", (e) => { if (state.dirty) { e.preventDefault(); e.returnValue = ""; } });

// ---------------------------------------------------------------- field insertion + autocomplete
const textarea = $("#edit-message");
const suggest = { items: [], index: 0, start: -1 };

function insertAt(start, end, text) {
  textarea.focus();
  textarea.setRangeText(text, start, end, "end");
  textarea.dispatchEvent(new Event("input"));
}

function renderInsertMenu() {
  const first = el("option", "Insert field...");
  first.value = "";
  $("#insert-field").replaceChildren(first, ...state.placeholders.map((p) => {
    const opt = el("option", `{${p.key}} - ${p.description}`);
    opt.value = p.key;
    return opt;
  }));
}

$("#insert-field").addEventListener("change", (e) => {
  const key = e.target.value;
  e.target.value = "";
  if (key) insertAt(textarea.selectionStart, textarea.selectionEnd, `{${key}}`);
});

function hideSuggestions() {
  suggest.items = [];
  suggest.start = -1;
  $("#suggestions").classList.add("hidden");
  textarea.removeAttribute("aria-activedescendant");
  textarea.setAttribute("aria-expanded", "false");
}

function showSuggestions() {
  const before = textarea.value.slice(0, textarea.selectionStart);
  const match = before.match(/\{(\w*)$/);
  if (!match || textarea.selectionStart !== textarea.selectionEnd) { hideSuggestions(); return; }
  const prefix = match[1].toLowerCase();
  suggest.items = state.placeholders.filter((p) => p.key.startsWith(prefix) || p.description.toLowerCase().includes(prefix));
  if (!suggest.items.length) { hideSuggestions(); return; }
  suggest.start = before.length - match[0].length;
  suggest.index = Math.min(suggest.index, suggest.items.length - 1);
  $("#suggestions").replaceChildren(...suggest.items.map((p, i) => {
    const li = el("li", null, i === suggest.index ? "active" : "");
    li.id = `suggestion-${i}`;
    li.setAttribute("role", "option");
    li.setAttribute("aria-selected", String(i === suggest.index));
    li.append(el("code", `{${p.key}}`), el("span", p.description, "muted"));
    li.addEventListener("mousedown", (e) => { e.preventDefault(); acceptSuggestion(i); });
    return li;
  }));
  $("#suggestions").classList.remove("hidden");
  textarea.setAttribute("aria-expanded", "true");
  textarea.setAttribute("aria-activedescendant", `suggestion-${suggest.index}`);
}

function acceptSuggestion(i) {
  const item = suggest.items[i];
  if (!item) return;
  const end = textarea.selectionStart;
  const closes = textarea.value[end] === "}";
  insertAt(suggest.start, closes ? end + 1 : end, `{${item.key}}`);
  hideSuggestions();
}

textarea.addEventListener("input", () => { suggest.index = 0; showSuggestions(); });
textarea.addEventListener("click", showSuggestions);
textarea.addEventListener("blur", () => setTimeout(hideSuggestions, 100));
textarea.addEventListener("keydown", (e) => {
  if (!suggest.items.length) return;
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    const step = e.key === "ArrowDown" ? 1 : -1;
    suggest.index = (suggest.index + step + suggest.items.length) % suggest.items.length;
    showSuggestions();
  } else if (e.key === "Enter" || e.key === "Tab") {
    e.preventDefault();
    acceptSuggestion(suggest.index);
  } else if (e.key === "Escape") {
    e.preventDefault();
    hideSuggestions();
  }
});

// ---------------------------------------------------------------- e-commerce filter
async function loadWebsiteFilter() {
  const data = await api("/api/niches");
  $("#ecommerce-only").checked = data.ecommerce_only;
  showFilterStatus(data.ecommerce_only);
}

function showFilterStatus(on) {
  status("#filter-msg", on ? "Only e-commerce websites" : "All websites");
}

$("#ecommerce-only").addEventListener("change", async (e) => {
  const box = e.target;
  box.disabled = true;
  try {
    const res = await sendJson("PUT", "/api/niches/ecommerce-only", { enabled: box.checked });
    box.checked = res.ecommerce_only;
    showFilterStatus(res.ecommerce_only);
  } catch (err) {
    box.checked = !box.checked;
    status("#filter-msg", `Could not save: ${err.message}`, true);
  } finally {
    box.disabled = false;
  }
});

// ---------------------------------------------------------------- start
loadWebsiteFilter().catch((err) => status("#filter-msg", `Could not load filter: ${err.message}`, true));
loadFields().catch((err) => status("#fields-msg", `Could not load columns: ${err.message}`, true));
loadTemplates()
  .then(() => openTemplate(state.selected || (state.templates[0] && state.templates[0].name) || null))
  .catch((err) => status("#template-msg", `Could not load templates: ${err.message}`, true));
