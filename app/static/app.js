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

const execution = { jobId: null, afterId: 0, lines: [], busy: false, running: false,
                    polling: false, timer: null, generation: 0, pausing: false, canResume: false };

function executeMessage(text, error = false) {
  $("#execute-msg").textContent = text;
  $("#execute-msg").className = error ? "warn" : "muted";
}

function executeControls() {
  $("#execute-file").disabled = execution.busy;
  $("#execute-button").disabled = execution.busy || execution.running || !$("#execute-file").files.length;
  $("#execute-pause").disabled = execution.busy || !execution.running || execution.pausing;
  $("#execute-cancel").disabled = execution.busy || !execution.running;
  $("#execute-resume").disabled = execution.busy || execution.running || !execution.canResume;
  $("#execute-job-select").disabled = execution.busy || execution.running;
}

async function loadExecutionJobs() {
  const jobs = await api("/api/jobs");
  const select = $("#execute-job-select");
  const placeholder = el("option", "Select a run");
  placeholder.value = "";
  select.replaceChildren(placeholder, ...jobs.map((job) => {
    const option = el("option", `#${job.id} - ${job.filename} - ${job.status}`);
    option.value = job.id;
    return option;
  }));
  select.value = execution.jobId || "";
  return jobs;
}

function displayExecution(job) {
  const stats = job.stats;
  execution.running = job.running;
  execution.canResume = !job.running && (job.status === "paused" || job.status === "pending");
  if (!job.running) execution.pausing = false;
  $("#execute-job-title").textContent = `#${job.id} - ${job.filename}`;
  $("#execute-progress").value = stats.progress || 0;
  $("#execute-percent").textContent = `${Math.round(stats.progress || 0)}%`;
  const processed = (stats.completed || 0) + (stats.skipped || 0) + (stats.failed || 0);
  $("#execute-counts").textContent = `${processed} / ${stats.businesses} rows - ${stats.completed || 0} completed - ${stats.skipped || 0} skipped - ${stats.failed || 0} failed - ${stats.duplicates || 0} duplicates`;
  executeMessage(execution.pausing ? "Stopping active requests..." :
    job.running ? "Running" : job.status === "completed" ? "Run completed" :
    job.status === "paused" ? "Paused" : job.status === "cancelled" ? "Run cancelled. Partial output saved." :
    job.status === "failed" ? "Run failed. See logs." : "Ready to resume", job.status === "failed");
  $("#execute-output").classList.remove("hidden");
  $("#execute-output-path").textContent = job.output_path;
  $("#execute-download").classList.toggle("hidden", !job.output_available);
  $("#execute-download").href = `/api/jobs/${job.id}/output`;
  $("#execute-output-error").textContent = job.output_error || "";
  $("#execute-log-download").classList.remove("hidden");
  $("#execute-log-download").href = `/api/jobs/${job.id}/logs/download`;
  const option = $("#execute-job-select").querySelector(`option[value="${job.id}"]`);
  if (option) option.textContent = `#${job.id} - ${job.filename} - ${job.status}`;
  executeControls();
}

async function pollExecution() {
  if (!execution.jobId || execution.polling) return;
  execution.polling = true;
  const jobId = execution.jobId;
  const generation = execution.generation;
  let retry = false;
  try {
    const [job, logs] = await Promise.all([
      api(`/api/jobs/${jobId}`),
      api(`/api/jobs/${jobId}/logs?after_id=${execution.afterId}&limit=1000`),
    ]);
    if (generation !== execution.generation) return;
    displayExecution(job);
    const viewer = $("#execute-logs");
    const follow = viewer.scrollHeight - viewer.scrollTop - viewer.clientHeight < 40;
    if (logs.length) {
      execution.afterId = logs[logs.length - 1].id;
      execution.lines.push(...logs.map((entry) => `${entry.ts} [${entry.level}] ${entry.message}`));
      execution.lines = execution.lines.slice(-3000);
      viewer.textContent = execution.lines.join("\n");
      const current = [...logs].reverse().find((entry) => entry.message.includes(" | "));
      if (current) $("#execute-current").textContent = current.message;
      if (follow) viewer.scrollTop = viewer.scrollHeight;
    }
    retry = job.running || logs.length === 1000;
  } catch (err) {
    if (generation === execution.generation) {
      executeMessage(`Could not refresh: ${err.message}`, true);
      retry = true;
    }
  } finally {
    execution.polling = false;
    if (generation !== execution.generation) {
      pollExecution();
    } else if (retry) {
      execution.timer = setTimeout(pollExecution, 1500);
    }
  }
}

function watchExecution(jobId) {
  clearTimeout(execution.timer);
  execution.generation += 1;
  execution.jobId = Number(jobId);
  execution.afterId = 0;
  execution.lines = [];
  execution.pausing = false;
  $("#execute-logs").textContent = "Loading logs...";
  $("#execute-current").textContent = "";
  localStorage.setItem("lee-execute-job", String(jobId));
  $("#execute-job-select").value = String(jobId);
  pollExecution();
}

$("#execute-file").addEventListener("change", executeControls);
$("#execute-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const file = $("#execute-file").files[0];
  if (!file || execution.busy || execution.running) return;
  execution.busy = true;
  executeControls();
  executeMessage("Importing file...");
  let job;
  try {
    const body = new FormData();
    body.append("file", file);
    job = await api("/api/jobs", { method: "POST", body });
    const result = await api(`/api/jobs/${job.id}/start`, { method: "POST" });
    if (!result.started) throw new Error("This run is already active");
    execution.running = true;
    watchExecution(job.id);
    await loadExecutionJobs();
  } catch (err) {
    if (job) {
      execution.jobId = job.id;
      execution.canResume = true;
      localStorage.setItem("lee-execute-job", String(job.id));
    }
    executeMessage(`Could not execute: ${err.message}`, true);
  } finally {
    execution.busy = false;
    executeControls();
  }
});

$("#execute-pause").addEventListener("click", async () => {
  execution.busy = true;
  execution.pausing = true;
  executeControls();
  try {
    const result = await api(`/api/jobs/${execution.jobId}/pause`, { method: "POST" });
    execution.pausing = false;
    execution.running = false;
    executeMessage(result.pausing ? "Paused. Active requests stopped." : "Run is no longer active");
  } catch (err) {
    execution.pausing = false;
    executeMessage(`Could not pause: ${err.message}`, true);
  } finally {
    execution.busy = false;
    executeControls();
  }
});

$("#execute-cancel").addEventListener("click", async () => {
  if (!execution.jobId || !window.confirm("Cancel this run? Partial output will be saved; this run cannot be resumed.")) return;
  execution.busy = true;
  executeControls();
  try {
    const result = await api(`/api/jobs/${execution.jobId}/cancel`, { method: "POST" });
    execution.running = false;
    executeMessage(result.cancelled ? "Run cancelled. Partial output saved." : "Run is no longer active");
    await pollExecution();
    await loadExecutionJobs();
  } catch (err) {
    executeMessage(`Could not cancel: ${err.message}`, true);
  } finally {
    execution.busy = false;
    executeControls();
  }
});

$("#execute-resume").addEventListener("click", async () => {
  execution.busy = true;
  executeControls();
  try {
    await api(`/api/jobs/${execution.jobId}/start`, { method: "POST" });
    execution.running = true;
    watchExecution(execution.jobId);
  } catch (err) {
    executeMessage(`Could not resume: ${err.message}`, true);
  } finally {
    execution.busy = false;
    executeControls();
  }
});

$("#execute-job-select").addEventListener("change", (event) => {
  if (event.target.value) watchExecution(event.target.value);
});

async function loadExecution() {
  executeControls();
  const jobs = await loadExecutionJobs();
  const stored = Number(localStorage.getItem("lee-execute-job"));
  const job = jobs.find((entry) => entry.running) || jobs.find((entry) => entry.id === stored);
  if (job) watchExecution(job.id);
}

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
loadExecution().catch((err) => executeMessage(`Could not load runs: ${err.message}`, true));
