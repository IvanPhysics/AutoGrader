/* AutoGrader GUI. Plain JavaScript, no build step. Talks to the local server in autograder/gui.py. */
"use strict";

const TOKEN = document.querySelector('meta[name="ag-token"]').content;
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

// ------------------------------------------------------------------------------------ helpers
/** Build an element. Text children are always inserted as text (never parsed as HTML). */
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style") el.style.cssText = v;
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (k === "html") el.innerHTML = v; // only ever given sanitized HTML
    else if (typeof v !== "string" && k in el) el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat(Infinity)) {
    if (c == null || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}
/** Children for append/replaceChildren: flattens arrays and drops null/false (which the DOM would print). */
const kids = (...c) => c.flat(Infinity).filter((x) => x != null && x !== false).map((x) => (x instanceof Node ? x : document.createTextNode(String(x))));
const chip = (text, kind = "") => h("span", { class: `chip ${kind}` }, text);
const grow = () => h("span", { class: "grow" });

function pts(x) {
  if (x == null || Number.isNaN(Number(x))) return "–";
  const r = Math.round(Number(x) * 100) / 100;
  return Number.isInteger(r) ? String(r) : String(r);
}
const money = (x) => (x == null ? "–" : `$${Number(x).toFixed(2)}`);
const plural = (n, one, many) => `${n} ${n === 1 ? one : many || one + "s"}`;
const size = (n) => (n < 1024 ? `${n} B` : n < 1048576 ? `${Math.round(n / 1024)} KB` : `${(n / 1048576).toFixed(1)} MB`);
const num = (n) => Number(n).toLocaleString();
function when(x) {
  if (!x) return "";
  const d = typeof x === "number" ? new Date(x * 1000) : new Date(x);
  return Number.isNaN(d.getTime()) ? String(x) : d.toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
}
const debounce = (fn, ms) => {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
};
/** Server messages are written for the command line; drop the "(run `autograder …`)" hints. */
const cleanMsg = (s) => String(s).replace(/\s*\([^()]*`autograder [^`]*`[^()]*\)/g, "");

async function api(method, path, body) {
  const opt = { method, headers: { "X-AutoGrader-Token": TOKEN } };
  if (body !== undefined) {
    opt.headers["Content-Type"] = "application/json";
    opt.body = JSON.stringify(body);
  }
  let r;
  try {
    r = await fetch(path, opt);
  } catch {
    throw new Error("Cannot reach AutoGrader. Is it still running? Start it again with AutoGrader.command (or `autograder gui`) and reload this page.");
  }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const e = new Error(cleanMsg(data.error || `HTTP ${r.status}`));
    e.status = r.status;
    throw e;
  }
  return data;
}
const GET = (p) => api("GET", p);
const POST = (p, b = {}) => api("POST", p, b);
const PUT = (p, b = {}) => api("PUT", p, b);
const DEL = (p) => api("DELETE", p);
const P = (rest = "") => `/api/p/${S.pid}${rest}`;

function toast(msg, kind = "", ms = 4500) {
  const el = h("div", { class: `toast ${kind}` }, msg);
  $("#toasts").append(el);
  setTimeout(() => el.classList.add("hide"), ms);
  setTimeout(() => el.remove(), ms + 400);
}
function fail(e) {
  console.error(e);
  toast(e && e.message ? e.message : String(e), "bad", 8000);
}
async function withBusy(btn, fn) {
  if (btn) { btn.disabled = true; btn.classList.add("busy"); }
  try {
    return await fn();
  } catch (e) {
    fail(e);
    return undefined;
  } finally {
    if (btn && btn.isConnected) { btn.disabled = false; btn.classList.remove("busy"); }
  }
}

function modal({ title, body, actions = [], wide = false, onClose }) {
  const back = h("div", { class: "modal-back" });
  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    back.remove();
    document.removeEventListener("keydown", onKey, true);
    if (onClose) onClose();
  };
  const onKey = (e) => {
    if (e.key === "Escape" && $$(".modal-back").pop() === back) { e.stopImmediatePropagation(); close(); }
  };
  // An action closes the dialog unless it returns "keep" or throws (the error is shown).
  const buttons = actions.map((a) =>
    h("button", {
      class: `btn ${a.kind || ""}`, type: "button", disabled: a.disabled,
      onclick: async (ev) => {
        if (!a.onClick) return close();
        const btn = ev.currentTarget;
        btn.disabled = true;
        btn.classList.add("busy");
        let r;
        try {
          r = await a.onClick(close);
        } catch (e) {
          fail(e);
          r = "keep";
        } finally {
          if (btn.isConnected) { btn.disabled = false; btn.classList.remove("busy"); }
        }
        if (r !== "keep") close();
      },
    }, a.label));
  const box = h("div", { class: `modal${wide ? " wide" : ""}`, role: "dialog", "aria-modal": "true" },
    h("div", { class: "modal-head" }, h("h2", {}, title), h("button", { class: "icon-btn", type: "button", onclick: close, "aria-label": "Close" }, "×")),
    h("div", { class: "modal-body" }, body),
    buttons.length ? h("div", { class: "modal-foot" }, buttons) : null);
  back.append(box);
  back.addEventListener("mousedown", (e) => { if (e.target === back) close(); });
  document.body.append(back);
  document.addEventListener("keydown", onKey, true);
  const first = box.querySelector("input, textarea, select");
  if (first) setTimeout(() => first.focus(), 30);
  return close;
}
function confirmBox(title, text, okLabel = "OK", kind = "primary") {
  return new Promise((resolve) => {
    let answered = false;
    modal({
      title,
      body: typeof text === "string" ? h("p", {}, text) : text,
      actions: [
        { label: "Cancel", onClick: () => { answered = true; resolve(false); return true; } },
        { label: okLabel, kind, onClick: () => { answered = true; resolve(true); return true; } },
      ],
      onClose: () => { if (!answered) resolve(false); },
    });
  });
}
function errorBox(e) {
  return h("div", { class: "notice bad" }, h("b", {}, "Something went wrong. "), e.message || String(e));
}

/** A text box for a file or folder path, with native "Choose…" buttons on macOS. */
function pathInput({ value = "", placeholder = "", mode = "file", prompt = "Choose", zip = false, onChange }) {
  const inp = h("input", { type: "text", value: value || "", placeholder, spellcheck: "false", autocomplete: "off" });
  inp.addEventListener("input", () => onChange && onChange(inp.value.trim()));
  const pick = (m, btn) => withBusy(btn, async () => {
    const r = await POST("/api/pick", { mode: m, prompt });
    if (!r.cancelled && r.paths.length) {
      inp.value = r.paths[0];
      if (onChange) onChange(inp.value);
    }
  });
  const btns = [];
  if (S.state && S.state.can_pick) {
    btns.push(h("button", { class: "btn small", type: "button", onclick: (e) => pick(mode, e.currentTarget) }, mode === "folder" ? "Folder…" : "Choose…"));
    if (zip) btns.push(h("button", { class: "btn small", type: "button", onclick: (e) => pick("file", e.currentTarget) }, ".zip…"));
  }
  const el = h("div", { class: "path-input" }, inp, btns);
  el.input = inp;
  return el;
}
function field(label, control, hint) {
  return h("label", { class: "field" }, h("span", {}, label), control, hint ? h("span", { class: "hint" }, hint) : null);
}

// -------------------------------------------------------------------------------------- state
const S = {
  state: null, // /api/state
  pid: null,
  tab: "materials",
  ov: null, // overview of the open homework
  gs: null, // Gradescope login status
  roster: null,
  grades: null,
  sel: null, // grading selection
  estimate: null,
  editor: { pid: null, name: "problems", text: null, saved: null, exists: false, mode: "split" },
  review: { filter: "all", search: "", open: null },
  upload: { plan: null, opts: { overwrite: false, skip_flagged: false, adjustment_only: false, upload_comments: null }, rubricActions: null },
  lastJobs: {}, // pid (or "global") -> kind -> job id
  lastHash: "",
  renderSeq: 0,
};
const editorDirty = () => S.editor.text != null && S.editor.text !== S.editor.saved;

// ---------------------------------------------------------------------------------- providers
// ------------------------------------------------------------------------- AI model pickers
const allProviders = () => (S.state && S.state.providers) || [];
function findModel(id) {
  for (const p of allProviders()) {
    const m = (p.catalog || []).find((x) => x.id === id);
    if (m) return { ...m, provider: p.id };
  }
  return null;
}
/** "Claude Opus 5.5" for a catalog id, the id itself otherwise. */
const modelName = (id) => (findModel(id) || {}).name || id;
function modelOptionText(m) {
  const pr = m.price;
  return `${m.name} — ${m.tier_label}${pr ? ` · $${pr[0]} in / $${pr[1]} out` : ""}`;
}
/**
 * A <select> of AI models, most capable first (one group per provider when there are several).
 * value: {provider, model} or null; same: label of a first option meaning "same as the grading
 * model" (picked as null); onPick(value) may be async: if it throws, the old choice comes back.
 */
function modelSelect({ providers, value, same, onPick }) {
  const groups = [];
  if (same) groups.push(h("option", { value: "", selected: !value }, same));
  for (const pid of providers) {
    const info = provInfo(pid);
    const cat = info.catalog || [];
    const opts = cat.map((m) => h("option", { value: `${pid}|${m.id}`, selected: !!value && value.provider === pid && value.model === m.id }, modelOptionText(m)));
    if (value && value.provider === pid && value.model && !cat.some((m) => m.id === value.model)) {
      opts.push(h("option", { value: `${pid}|${value.model}`, selected: true }, `${value.model} (not in the list)`));
    }
    groups.push(providers.length > 1 ? h("optgroup", { label: info.label }, opts) : opts);
  }
  const sel = h("select", { class: "model-select" }, groups);
  const about = h("div", { class: "faint small model-about" });
  const drawAbout = () => {
    const [, ...rest] = sel.value.split("|");
    const m = sel.value ? findModel(rest.join("|")) : null;
    about.textContent = m ? `${m.blurb[0].toUpperCase()}${m.blurb.slice(1)}. Prices per million tokens.` : sel.value ? "A model id that is not in the list: its price is unknown." : "";
  };
  drawAbout();
  let last = sel.value;
  sel.addEventListener("change", async () => {
    const v = sel.value;
    const [provider, ...rest] = v.split("|");
    drawAbout();
    try {
      await onPick(v ? { provider, model: rest.join("|") } : null);
      last = v;
    } catch (e) {
      sel.value = last;
      drawAbout();
      fail(e);
    }
  });
  return h("div", { class: "model-pick" }, sel, about);
}
/** A model picker that saves at once (Grade tab, Materials, One-Click). purpose: "grade" or "prepare". */
function quickModelPicker(purpose, after) {
  const g = S.ov.config.grading;
  const onPick = async (v) => {
    const r = await POST(P("/model"), { purpose, model: v ? v.model : "", provider: v ? v.provider : undefined });
    S.ov = await GET(P());
    S.estimate = null;
    await refreshState();
    const name = purpose === "prepare" && !r.prepare_model ? "the grading model" : modelName(purpose === "prepare" ? r.prepare_model : r.model);
    toast(`${purpose === "prepare" ? "Materials" : "Grading"}: ${name}.`, "ok", 2500);
    if (purpose === "grade" && !r.key.set) toast(`No ${provInfo(r.provider).label} API key yet: add it under Settings (top right).`, "", 6000);
    if (after) await after(); else await renderMain();
  };
  return purpose === "prepare"
    ? modelSelect({ providers: [g.provider], value: g.prepare_model ? { provider: g.provider, model: g.prepare_model } : null,
      same: `Same as the grading model (${modelName(g.model)})`, onPick })
    : modelSelect({ providers: allProviders().map((p) => p.id), value: { provider: g.provider, model: g.model }, onPick });
}
const TIER_HINT = "Higher tiers read handwriting and follow physics arguments more reliably, and cost more. To choose, grade a few students with two models and compare them on the Review tab.";

/** The AI provider of the open homework (Claude when none is open). */
const PROVIDER = () => (S.ov && S.ov.config && S.ov.config.grading.provider) || "anthropic";
function provInfo(id = PROVIDER()) {
  return ((S.state && S.state.providers) || []).find((p) => p.id === id) || { id, short: id, label: id, models: [], env: [], prices: {} };
}
/** Short name of the AI that grades the open homework, for labels: "Claude", "OpenAI", "Gemini", "Muse". */
const AI = () => provInfo().short;
const keyFor = (id = PROVIDER()) => ((S.state && S.state.api_keys) || {})[id] || { set: false };
/** Short name of the AI behind a model id (the model that made a grade), else the current one. */
function aiOf(model) {
  const m = String(model || "").toLowerCase();
  const id = m.startsWith("claude") ? "anthropic" : /^(gpt|o\d)/.test(m) ? "openai" : m.startsWith("gemini") ? "gemini" : m.startsWith("muse") ? "muse" : null;
  return id ? provInfo(id).short : AI();
}

// --------------------------------------------------------------------------------------- jobs
const JOBS = {}; // id -> {data, lines, next, onDone: []}
let pollTimer = null;

function trackJob(job, onDone) {
  let t = JOBS[job.id];
  if (!t) t = JOBS[job.id] = { data: job, lines: [], next: 0, onDone: [] };
  if (onDone) t.onDone.push(onDone);
  const key = job.project_id || "global";
  (S.lastJobs[key] ||= {})[job.kind] = job.id;
  if (!pollTimer) pollTimer = setTimeout(pollJobs, 400);
  return t;
}
function lastJob(kind, pid = S.pid) {
  const id = (S.lastJobs[pid || "global"] || {})[kind];
  return id && JOBS[id] ? JOBS[id] : null;
}
function runningJob(pid = S.pid) {
  return Object.values(JOBS).find((t) => t.data.project_id === pid && t.data.status === "running") || null;
}
async function pollJobs() {
  pollTimer = null;
  for (const t of Object.values(JOBS).filter((x) => x.data.status === "running")) {
    try {
      const d = await GET(`/api/jobs/${t.data.id}?since=${t.next}`);
      t.lines.push(...d.lines);
      t.next = d.next;
      t.data = d;
      updateJobViews(t);
      if (d.status !== "running") await jobFinished(t);
    } catch (e) {
      if (e.status === 404 || e.status === 403) {
        t.data = { ...t.data, status: "error", error: "lost track of this task (AutoGrader was restarted)" };
        updateJobViews(t);
      }
    }
  }
  // While grading, keep the review grid fresh.
  const g = runningJob();
  const typing = document.activeElement && /INPUT|TEXTAREA/.test(document.activeElement.tagName);
  if (g && g.data.kind === "grade" && S.tab === "review" && !S.review.open && !typing && Date.now() - (S.lastGridRefresh || 0) > 5000) {
    S.lastGridRefresh = Date.now();
    reloadGrades().catch(() => {});
  }
  if (Object.values(JOBS).some((x) => x.data.status === "running")) pollTimer = setTimeout(pollJobs, 800);
}
async function jobFinished(t) {
  const d = t.data;
  if (d.status === "done") toast(`${d.title}: finished.`, "ok");
  else if (d.status === "cancelled") toast(`${d.title}: stopped. Work finished so far is saved.`);
  else toast(`${d.title} failed: ${cleanMsg(d.error || "")}`, "bad", 9000);
  for (const f of t.onDone) {
    try { await f(d); } catch (e) { console.error(e); }
  }
  try {
    await refreshState();
    if (d.project_id && d.project_id === S.pid) {
      S.ov = await GET(P());
      if (d.kind === "prepare" && !editorDirty()) S.editor.text = null;
      if (d.kind === "grade") { S.roster = null; S.estimate = null; }
      if (d.kind === "upload") S.upload.plan = null;
      if (d.kind === "oneclick") {
        S.roster = null; S.estimate = null; S.upload.plan = null; S.grades = null;
        if (!editorDirty()) S.editor.text = null;
      }
      if (!(S.tab === "materials" && editorDirty())) await renderMain();
      else renderTabsOnly();
      if (S.review.open && d.kind === "grade") openDetail(S.review.open.sid, S.review.open.qid);
    }
    if (d.kind === "gs-login") refreshGs();
  } catch (e) { console.error(e); }
}
function jobPanel(t) {
  if (!t) return null;
  const id = t.data.id;
  const el = h("div", { class: "job", "data-job": id },
    h("div", { class: "job-head" },
      h("span", { class: "job-dot" }), h("b", {}, t.data.title), h("span", { class: "job-status" }), grow(),
      h("button", {
        class: "btn small job-cancel", type: "button",
        onclick: (e) => withBusy(e.currentTarget, async () => { t.data = { ...t.data, ...(await POST(`/api/jobs/${id}/cancel`)), lines: [] }; updateJobViews(t); }),
      }, "Stop"),
      h("button", {
        class: "btn small ghost job-close", type: "button",
        onclick: () => {
          const key = t.data.project_id || "global";
          if (S.lastJobs[key] && S.lastJobs[key][t.data.kind] === id) delete S.lastJobs[key][t.data.kind];
          el.remove();
        },
      }, "Hide")),
    h("div", { class: "progress" }, h("div", { class: "bar" })),
    h("pre", { class: "log" }));
  fillJob(el, t);
  return el;
}
function updateJobViews(t) {
  $$(`[data-job="${t.data.id}"]`).forEach((el) => fillJob(el, t));
  $$(`[data-ocsteps="${t.data.id}"]`).forEach((el) => fillSteps(el, t.data));
}
function fillJob(el, t) {
  const d = t.data;
  el.dataset.status = d.status;
  const labels = { running: d.cancel_requested ? "stopping…" : "running…", done: "finished", error: "failed", cancelled: "stopped" };
  let status = labels[d.status] || d.status;
  const prog = $(".progress", el);
  const bar = $(".bar", el);
  if (d.progress && d.progress[1]) {
    prog.hidden = false;
    prog.classList.remove("indet");
    bar.style.width = `${((100 * d.progress[0]) / d.progress[1]).toFixed(1)}%`;
    status += `  ${d.progress[0]} / ${d.progress[1]}`;
  } else {
    prog.hidden = d.status !== "running";
    prog.classList.toggle("indet", d.status === "running");
  }
  $(".job-status", el).textContent = status;
  $(".job-cancel", el).hidden = d.status !== "running" || !["grade", "upload", "oneclick", "prepare"].includes(d.kind);
  $(".job-close", el).hidden = d.status === "running";
  const log = $(".log", el);
  const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  log.textContent = t.lines.length ? t.lines.join("\n") : "Starting…";
  if (atBottom) log.scrollTop = log.scrollHeight;
}

// ------------------------------------------------------------------------------- top bar
function renderTopbar() {
  const pk = $("#pill-key");
  if (S.pid && S.ov) {
    const info = provInfo();
    const k = keyFor(info.id);
    pk.className = `pill ${k.set ? "ok" : "bad"}`;
    pk.textContent = k.set ? `${info.short} API key` : `Add ${info.short} API key`;
    pk.title = k.set ? `This homework uses ${info.label}. Key ${k.source === "environment" ? `from ${k.env}` : "saved in Settings"} (${k.hint || ""})`
      : `This homework uses ${info.label}, which needs an API key`;
  } else {
    const n = Object.values((S.state && S.state.api_keys) || {}).filter((k) => k.set).length;
    pk.className = `pill ${n ? "ok" : "bad"}`;
    pk.textContent = n ? `API keys (${n})` : "Add an API key";
    pk.title = "AI provider API keys (Claude, OpenAI, Gemini, Muse)";
  }
  const pg = $("#pill-gs");
  pg.className = `pill ${S.gs == null ? "" : S.gs.logged_in ? "ok" : ""}`;
  pg.textContent = S.gs == null ? "Gradescope …" : S.gs.logged_in ? "Gradescope: logged in" : "Gradescope: not logged in";
}
async function refreshGs() {
  try {
    S.gs = await GET(`/api/gradescope/status${S.pid ? `?project=${S.pid}` : ""}`);
  } catch {
    S.gs = { logged_in: false };
  }
  renderTopbar();
  if (S.tab === "upload" && S.pid) {
    const box = $("#gs-account");
    if (box) box.replaceWith(accountCard());
  }
}
async function refreshState() {
  S.state = await GET("/api/state");
  renderSidebar();
  renderTopbar();
}

function keyBlock(info, reopen) {
  const k = keyFor(info.id);
  const inp = h("input", { type: "password", placeholder: info.key_placeholder || "API key", autocomplete: "off", spellcheck: "false" });
  const used = S.pid && PROVIDER() === info.id;
  const save = (btn) => withBusy(btn, async () => {
    const r = await POST("/api/settings/api-key", { key: inp.value, provider: info.id });
    S.state.api_keys = r.api_keys;
    S.state.api_key = r.api_keys.anthropic;
    inp.value = "";
    renderTopbar();
    toast(`${info.label} key saved.`, "ok");
    reopen();
  });
  inp.addEventListener("keydown", (e) => { if (e.key === "Enter" && inp.value.trim()) save(null); });
  return h("div", { class: "key-block" },
    h("div", { class: "row" }, h("b", {}, info.label), used ? chip("this homework", "accent") : null,
      k.set ? chip(k.source === "environment" ? `from ${k.env}` : `saved ${k.hint || ""}`, "ok") : chip("no key"), grow(),
      h("a", { href: info.keys_url, target: "_blank", rel: "noopener noreferrer", class: "small" }, "Get a key ↗")),
    h("div", { class: "row" }, h("div", { class: "grow" }, inp),
      h("button", { class: "btn small primary", type: "button", onclick: (e) => save(e.currentTarget) }, k.set ? "Replace" : "Save"),
      k.source === "saved" ? h("button", {
        class: "btn small", type: "button",
        onclick: (e) => withBusy(e.currentTarget, async () => {
          if (!(await confirmBox(`Remove the saved ${info.label} key?`, `AutoGrader cannot use ${info.label} until you add a key again.`, "Remove", "danger"))) return;
          const r = await api("DELETE", "/api/settings/api-key", { provider: info.id });
          S.state.api_keys = r.api_keys;
          S.state.api_key = r.api_keys.anthropic;
          renderTopbar();
          reopen();
        }),
      }, "Remove") : null),
    k.source === "environment" ? h("div", { class: "faint small" }, `The ${k.env} environment variable takes priority over a saved key.`) : null);
}
function settingsModal() {
  let ws = S.state.workspace;
  const reopen = () => { close(); settingsModal(); };
  const body = h("div", { class: "stack" },
    h("h3", {}, "AI provider API keys"),
    h("p", { class: "muted small", style: "margin:0" }, "Each homework uses one provider (Settings tab → AI model). Add a key for the providers you use. Keys are saved in ~/.autograder/credentials.json, readable only by your macOS user, and are never shown again."),
    (S.state.providers || []).map((info) => keyBlock(info, reopen)),
    h("div", { class: "sep" }),
    h("h3", {}, "Homework folder"),
    h("p", { class: "muted small" }, "New homework is created here, and every folder in it that holds an autograder.yaml is listed on the left."),
    pathInput({ value: ws, mode: "folder", prompt: "Choose the folder for your homework projects", onChange: (v) => { ws = v; } }),
    h("div", { class: "row" }, h("button", {
      class: "btn", type: "button",
      onclick: (e) => withBusy(e.currentTarget, async () => {
        S.state = await POST("/api/workspace", { path: ws });
        renderSidebar();
        toast("Homework folder changed.", "ok");
      }),
    }, "Use this folder")),
    h("div", { class: "sep" }),
    h("h3", {}, "Gradescope"),
    h("p", { class: "muted small" }, S.gs && S.gs.logged_in ? "You are logged in. AutoGrader keeps only Gradescope's session cookie (in ~/.autograder)." : "Log in from a homework's Upload tab."),
    S.gs && S.gs.has_saved_session ? h("button", {
      class: "btn", type: "button",
      onclick: (e) => withBusy(e.currentTarget, async () => {
        S.gs = await POST("/api/gradescope/logout");
        renderTopbar();
        toast("Logged out of Gradescope on this computer.");
      }),
    }, "Log out of Gradescope") : null);
  const close = modal({ title: "Settings", body, actions: [{ label: "Done", kind: "primary" }] });
}

// ------------------------------------------------------------------------------- sidebar
function renderSidebar() {
  const side = $("#sidebar");
  const projects = (S.state && S.state.projects) || [];
  const list = h("div", { class: "proj-list" },
    projects.length ? projects.map((p) => {
      const g = p.grades || {};
      return h("a", { class: `proj${p.id === S.pid ? " active" : ""}`, href: `#/p/${p.id}/${p.id === S.pid ? S.tab : defaultTab(p)}` },
        h("div", { class: "t" }, p.title),
        h("div", { class: "s", title: p.path }, `…/${p.path.split("/").slice(-2).join("/")}`),
        p.error ? h("div", { class: "chips" }, chip("cannot read", "bad")) : h("div", { class: "chips" },
          p.approved ? chip("reviewed", "ok") : Object.values(p.materials || {}).every(Boolean) ? chip("ready", "accent") : chip("materials", "warn"),
          g.graded ? chip(`${g.graded} graded`, "accent") : null,
          g.pending ? chip(`${g.pending} to review`, "warn") : null));
    }) : h("div", { class: "muted small", style: "padding:10px" }, "No homework yet."));
  side.replaceChildren(
    h("div", { class: "side-head" }, h("h3", {}, "Homework"), grow(),
      h("button", { class: "btn small primary", type: "button", onclick: newHomeworkModal }, "+ New")),
    list,
    h("div", { class: "side-foot" },
      h("div", {}, "Homework folder"),
      h("div", { class: "ws" }, S.state ? S.state.workspace : ""),
      h("button", { class: "btn small", type: "button", onclick: openExistingModal }, "Open another folder…")));
}
function defaultTab(p) {
  if (!Object.values(p.materials || {}).every(Boolean)) return "materials";
  if (p.grades && p.grades.graded) return "review";
  return "grade";
}

// -------------------------------------------------------------------------------- routing
function parseHash() {
  const m = location.hash.match(/^#\/p\/(\w+)(?:\/(\w+))?/);
  return m ? { pid: m[1], tab: TABS[m[2]] ? m[2] : "materials" } : { pid: null, tab: null };
}
async function onRoute() {
  const r = parseHash();
  const leavingEditor = S.tab === "materials" && (r.pid !== S.pid || r.tab !== "materials");
  if (leavingEditor && editorDirty()) {
    if (!window.confirm(`You have unsaved changes in ${S.editor.name}.md. Leave without saving?`)) {
      history.replaceState(null, "", S.lastHash || "#/");
      return;
    }
    S.editor.text = null;
  }
  S.lastHash = location.hash;
  if (r.pid !== S.pid) {
    closeDrawer();
    S.pid = r.pid;
    S.ov = S.roster = S.grades = S.sel = S.estimate = null;
    S.upload.plan = S.upload.rubricActions = null;
    S.upload.opts.upload_comments = null;
    S.editor = { pid: null, name: "problems", text: null, saved: null, exists: false, mode: S.editor.mode };
    if (S.pid) refreshGs();
  }
  const newTab = r.tab || "materials";
  if (newTab !== S.tab || r.pid !== S.lastPid) $("#main").scrollTop = 0;
  S.tab = newTab;
  S.lastPid = r.pid;
  if (S.tab !== "review") closeDrawer();
  renderSidebar();
  await renderMain();
}
function go(tab) {
  location.hash = `#/p/${S.pid}/${tab}`;
}

const TABS = {
  materials: { label: "Materials", n: 1, render: renderMaterials },
  grade: { label: "Grade", n: 2, render: renderGrade },
  review: { label: "Review", n: 3, render: renderReview },
  upload: { label: "Upload", n: 4, render: renderUpload },
  settings: { label: "Settings", render: renderSettings },
};

async function renderMain() {
  const main = $("#main");
  const seq = ++S.renderSeq;
  if (!S.pid) {
    main.replaceChildren(welcome());
    return;
  }
  if (!S.ov) {
    main.replaceChildren(h("div", { class: "empty" }, "Loading…"));
    try {
      S.ov = await GET(P());
    } catch (e) {
      if (seq === S.renderSeq) main.replaceChildren(errorBox(e));
      return;
    }
  }
  if (seq !== S.renderSeq) return;
  const body = h("div", {});
  renderTopbar();
  main.replaceChildren(...kids(projectHeader(), tabsNav(), oneClickPanel(), body));
  try {
    await TABS[S.tab].render(body);
  } catch (e) {
    body.append(errorBox(e));
    console.error(e);
  }
}
function renderTabsOnly() {
  const nav = $(".tabs");
  if (nav) nav.replaceWith(tabsNav());
}
function projectHeader() {
  const ov = S.ov;
  return h("div", { class: "phead" },
    h("div", { class: "grow" }, h("h1", {}, ov.title), h("div", { class: "path" }, ov.root)),
    h("button", { class: "btn small", type: "button", onclick: () => reveal("project") }, "Show in Finder"),
    h("button", {
      class: "btn primary", type: "button", disabled: !!runningJob(), id: "btn-oneclick",
      title: "Materials → grade → report → upload to Gradescope, with no review in between",
      onclick: (e) => withBusy(e.currentTarget, () => oneClickModal()),
    }, "⚡ One-Click Grading"));
}
function tabsNav() {
  const ov = S.ov;
  const done = {
    materials: ov.gate.ok,
    grade: ov.grades.graded > 0,
    review: ov.grades.graded > 0 && ov.grades.pending === 0,
    upload: false,
  };
  return h("nav", { class: "tabs" }, Object.entries(TABS).map(([key, t]) =>
    h("a", { class: `tab${S.tab === key ? " active" : ""}`, href: `#/p/${S.pid}/${key}` },
      t.n ? h("span", { class: `num${done[key] && S.tab !== key ? " done" : ""}` }, done[key] && S.tab !== key ? "✓" : t.n) : null,
      t.label,
      key === "review" && ov.grades.pending ? h("span", { class: "badge" }, ov.grades.pending) : null)));
}
function reveal(target) {
  return POST(P("/reveal"), { target }).catch(fail);
}

// -------------------------------------------------------------------------------- welcome
function welcome() {
  const anyKey = Object.values(S.state.api_keys || {}).some((k) => k.set);
  const steps = [
    ["Set up", "Point AutoGrader at the Gradescope exports and the problem set."],
    ["Materials", "The AI writes what is missing: problems, solution, rubric. Read and edit them if you like."],
    ["Grade", "Pick sections and questions, see the cost, and let the AI grade."],
    ["Review", "Optional: check flagged grades next to the student's pages; fix any by hand."],
    ["Upload", "Preview, then write the grades (and, if you want, the comments) into Gradescope."],
  ];
  const projects = S.state.projects;
  return h("div", { class: "welcome" },
    h("h1", {}, "AutoGrader"),
    h("p", { class: "muted" }, "AI-assisted grading of physics homework from Gradescope, with Claude, OpenAI, Gemini or Meta's Muse. Go step by step and look at whatever you want, or let ⚡ One-Click Grading do all five steps at once."),
    h("div", { class: "steps" }, steps.map(([t, d], i) => h("div", { class: "step" }, h("span", { class: "n" }, `STEP ${i + 1}`), h("b", {}, t), h("p", {}, d)))),
    !anyKey ? h("div", { class: "notice warn", style: "margin-bottom:14px" },
      h("b", {}, "Add an API key first. "), "The AI (Claude, OpenAI, Gemini or Muse) needs it to read and grade. ",
      h("a", { href: "#", onclick: (e) => { e.preventDefault(); settingsModal(); } }, "Open Settings")) : null,
    h("div", { class: "row" },
      h("button", { class: "btn primary", type: "button", onclick: newHomeworkModal }, "+ New homework"),
      h("button", { class: "btn", type: "button", onclick: openExistingModal }, "Open a homework folder…")),
    projects.length ? h("div", { class: "card", style: "margin-top:22px" },
      h("div", { class: "card-head" }, h("h2", {}, "Your homework")),
      h("div", { class: "card-body" }, h("table", { class: "tbl" },
        h("thead", {}, h("tr", {}, h("th", {}, "Homework"), h("th", {}, "Materials"), h("th", { class: "num" }, "Graded"), h("th", { class: "num" }, "To review"), h("th", {}, ""))),
        h("tbody", {}, projects.map((p) => h("tr", {},
          h("td", {}, h("a", { href: `#/p/${p.id}/${defaultTab(p)}` }, p.title)),
          h("td", {}, p.error ? chip("can't read", "bad") : p.approved ? chip("reviewed", "ok") : Object.values(p.materials || {}).every(Boolean) ? chip("ready", "accent") : chip("missing", "warn")),
          h("td", { class: "num" }, (p.grades || {}).graded || 0),
          h("td", { class: "num" }, (p.grades || {}).pending || 0),
          h("td", { class: "num row-actions" }, h("button", {
            class: "btn small ghost del-btn", type: "button", title: `Delete ${p.title}`, "aria-label": `Delete ${p.title}`,
            onclick: () => deleteHomeworkModal(p),
          }, "Delete…")))))))) : null);
}

/** Delete a homework: its folder goes to the Trash (or, for one opened from elsewhere, it can just leave the list). */
function deleteHomeworkModal(p) {
  const g = p.grades || {};
  const what = [
    "the materials (problems, solution, rubric)",
    g.graded ? `${plural(g.graded, "AI grade")}${g.submissions ? ` for ${plural(g.submissions, "student")}` : ""}` : null,
    "the report and the Gradescope exports copied into it",
  ].filter(Boolean);
  const busy = runningJob(p.id);
  const done = async (r, msg) => {
    if (S.pid === p.id) location.hash = "#/";
    await refreshState();
    if (!S.pid) await renderMain();
    toast(msg, "ok", 6000);
    return r;
  };
  modal({
    title: `Delete “${p.title}”?`,
    body: h("div", { class: "stack" },
      busy ? h("div", { class: "notice warn small" }, h("b", {}, `“${busy.data.title}” is running for this homework. `), "Stop it first (open the homework), then delete.") : null,
      h("p", { style: "margin:0" }, "The folder moves to the Trash with everything in it: ", what.join(", "), "."),
      h("div", { class: "path-box" }, p.path),
      h("p", { class: "muted small", style: "margin:0" }, `Nothing is erased until you empty the Trash. To undo, drag the folder from the Trash back to where it was (above)${p.outside_workspace ? ", then list it again with Open a homework folder…" : "; it shows up here again"}. Nothing on Gradescope changes.`),
      p.outside_workspace ? h("p", { class: "muted small", style: "margin:0" }, "This folder is outside your homework folder, so you can also just take it off the list and leave the folder where it is.") : null),
    actions: [
      { label: "Cancel" },
      p.outside_workspace ? {
        label: "Remove from list only", disabled: !!busy,
        onClick: async () => {
          await POST("/api/projects/forget", { id: p.id });
          return done(true, `“${p.title}” is off the list. The folder was not changed.`);
        },
      } : null,
      {
        label: "Move to Trash", kind: "danger", disabled: !!busy,
        onClick: async () => {
          const r = await POST(`/api/p/${p.id}/delete`, {});
          return done(true, r.where === "the Trash" ? `Moved “${p.title}” to the Trash.` : `Moved “${p.title}” to ${r.moved_to}.`);
        },
      },
    ].filter(Boolean),
  });
}

// -------------------------------------------------------------------------- new homework
function slug(s) {
  return s.trim().replace(/[^\w.-]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 60);
}
function newHomeworkModal() {
  const last = S.state.last_model && findModel(S.state.last_model.model) ? S.state.last_model : null;
  const F = { scores_csv: "", submissions_dir: "", evaluations_dir: "", course: "", assignment: "", level: "graduate", scoring: "negative", course_id: "", folder: "", problems: [], solutions: [], rubric: [], default_points: S.state.default_points || 20,
    provider: last ? last.provider : "anthropic", model: last ? last.model : provInfo("anthropic").default_model };
  const keyHint = h("span", {});
  const drawKeyHint = () => keyHint.replaceChildren(...kids(keyFor(F.provider).set ? "" : h("span", { class: "warn-text" }, `No ${provInfo(F.provider).label} API key yet: add it under Settings before grading. `),
    "Change it any time on the Grade tab; Settings can also pick a different model for writing the materials."));
  drawKeyHint();
  let folderTouched = false;
  const folderInput = h("input", { type: "text", placeholder: "e.g. PHYS580_HW4", spellcheck: "false" });
  const assignmentInput = h("input", { type: "text", placeholder: "e.g. Homework 4" });
  const autoFolder = () => {
    if (folderTouched) return;
    F.folder = slug(`${F.course} ${F.assignment}`.replace(/\s+/g, " ").replace(/Homework\s*/i, "HW"));
    folderInput.value = F.folder;
  };
  folderInput.addEventListener("input", () => { folderTouched = true; F.folder = folderInput.value.trim(); });
  assignmentInput.addEventListener("input", () => { F.assignment = assignmentInput.value; autoFolder(); });
  const courseInput = h("input", { type: "text", placeholder: "e.g. PHYS 580" });
  courseInput.addEventListener("input", () => { F.course = courseInput.value; autoFolder(); });

  const fileList = (kind) => {
    const ul = h("ul", { class: "file-list" });
    const draw = () => ul.replaceChildren(...F[kind].map((p, i) => h("li", {}, h("span", { class: "name", title: p }, p.split("/").pop()),
      h("button", { class: "icon-btn", type: "button", "aria-label": "Remove", onclick: () => { F[kind].splice(i, 1); draw(); } }, "×"))));
    const typed = h("input", { type: "text", placeholder: "or paste a file path and press Enter", spellcheck: "false" });
    typed.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && typed.value.trim()) { e.preventDefault(); F[kind].push(typed.value.trim()); typed.value = ""; draw(); }
    });
    return h("div", { class: "col", style: "gap:4px" }, ul,
      h("div", { class: "row" },
        S.state.can_pick ? h("button", {
          class: "btn small", type: "button",
          onclick: (e) => withBusy(e.currentTarget, async () => {
            const r = await POST("/api/pick", { mode: "files", prompt: `Choose ${kind} files` });
            F[kind].push(...r.paths);
            draw();
          }),
        }, "Add files…") : null,
        h("div", { class: "grow" }, typed)));
  };

  const body = h("div", { class: "stack" },
    h("p", { class: "muted small" }, "On Gradescope, open the assignment and download: Review Grades → Download Grades (CSV), and Export Submissions (zip). Export Evaluations is optional (it has the existing rubric and makes uploading faster)."),
    field("Grades CSV (Download Grades)", pathInput({
      placeholder: "…/Homework_4_scores.csv", prompt: "Choose the Gradescope grades CSV",
      onChange: (v) => {
        F.scores_csv = v;
        if (!assignmentInput.value && v) {
          const name = v.split("/").pop().replace(/\.csv$/i, "").replace(/_scores$/, "").replace(/_/g, " ").replace(/\s+-\s+Due.*$/i, "");
          assignmentInput.value = F.assignment = name;
          autoFolder();
        }
      },
    }), "Gives the roster, sections, lateness and each question's points."),
    field("Submissions (Export Submissions)", pathInput({ placeholder: "folder or .zip", mode: "folder", zip: true, prompt: "Choose the Export Submissions folder or zip", onChange: (v) => { F.submissions_dir = v; } }), "A .zip is unpacked into the homework folder."),
    field("Evaluations (Export Evaluations), optional", pathInput({ placeholder: "folder or .zip", mode: "folder", zip: true, prompt: "Choose the Export Evaluations folder or zip", onChange: (v) => { F.evaluations_dir = v; } })),
    h("div", { class: "grid2" },
      field("Course", courseInput),
      field("Assignment", assignmentInput),
      field("Level", h("select", { onchange: (e) => { F.level = e.target.value; } }, h("option", { value: "graduate" }, "Graduate"), h("option", { value: "undergraduate" }, "Undergraduate"))),
      field("Rubric scoring", h("select", { onchange: (e) => { F.scoring = e.target.value; } }, h("option", { value: "negative" }, "Negative (deduct from full marks)"), h("option", { value: "positive" }, "Positive (earn points per item)"))),
      field("Gradescope course ID (optional now)", h("input", { type: "text", inputmode: "numeric", placeholder: "number in gradescope.com/courses/…", oninput: (e) => { F.course_id = e.target.value.trim(); } })),
      field("Points per problem", h("input", { type: "number", min: "0", step: "any", value: F.default_points, oninput: (e) => { F.default_points = e.target.value; } }),
        "Used when Gradescope set no point values (it then lists every question at 1 pt). Change each problem's points later on the Materials tab."),
      field("Folder name", folderInput, `Created in ${S.state.workspace}`)),
    field("AI model", modelSelect({ providers: allProviders().map((x) => x.id), value: { provider: F.provider, model: F.model },
      onPick: (v) => { F.provider = v.provider; F.model = v.model; drawKeyHint(); } }), keyHint),
    h("div", { class: "sep" }),
    field("Problem statement (needed before grading)", fileList("problems"), "PDF, images, LaTeX, Markdown or text. You can also add it later."),
    field("Solutions, optional", fileList("solutions")),
    field("Rubric, optional", fileList("rubric")));
  const create = async (oneClick) => {
    if (!F.folder) F.folder = folderInput.value.trim();
    if (!F.scores_csv && !(await confirmBox("No grades CSV?", "Without the Gradescope grades CSV AutoGrader does not know the roster, sections or question points. Create the homework anyway?", "Create anyway"))) return "keep";
    const r = await POST("/api/projects", F);
    S.state = r.state;
    renderSidebar();
    toast("Homework created.", "ok");
    location.hash = `#/p/${r.id}/materials`;
    if (oneClick) {
      await onRoute();
      oneClickModal().catch(fail);
    }
    return true;
  };
  modal({
    title: "New homework", wide: true, body,
    actions: [
      { label: "Cancel" },
      {
        label: "Create homework", kind: "",
        onClick: () => create(false),
      },
      {
        label: "Create, then ⚡ One-Click Grading…", kind: "primary",
        onClick: () => create(true),
      },
    ],
  });
}
function openExistingModal() {
  let path = "";
  modal({
    title: "Open a homework folder",
    body: h("div", { class: "stack" },
      h("p", { class: "muted small" }, "Choose a folder that contains an autograder.yaml (made by AutoGrader before)."),
      pathInput({ mode: "folder", prompt: "Choose a homework folder", onChange: (v) => { path = v; } })),
    actions: [
      { label: "Cancel" },
      {
        label: "Open", kind: "primary",
        onClick: async () => {
          const r = await POST("/api/projects/open", { path });
          S.state = r.state;
          renderSidebar();
          location.hash = `#/p/${r.id}/materials`;
          return true;
        },
      },
    ],
  });
}

// ---------------------------------------------------------------------------- one-click
const OC_STEPS = [["materials", "Materials"], ["grade", "Grade"], ["review", "Review (skipped)"], ["report", "Report"], ["upload", "Upload"]];

function fillSteps(el, d) {
  const cur = OC_STEPS.findIndex(([k]) => k === d.step);
  const upload = d.result && d.result.steps ? d.result.steps.upload : undefined;
  el.replaceChildren(...OC_STEPS.map(([k, label], i) => {
    let st = "todo";
    if (d.status === "done" && !(d.result && d.result.stopped)) st = k === "upload" && upload === null ? "off" : "done";
    else if (i < cur) st = "done";
    else if (i === cur) st = d.status === "running" ? "now" : d.status === "error" ? "bad" : "stopped";
    return h("span", { class: `ocstep ${st}` }, st === "done" ? "✓ " : st === "bad" ? "✗ " : "", label);
  }));
}
function oneClickSummary(d) {
  const r = d.result;
  if (!r || !r.steps) return null;
  const st = r.steps;
  const bits = [];
  const made = Object.keys(st.materials || {});
  bits.push(made.length ? `materials: ${made.map((m) => `${m}.md`).join(", ")} created` : "materials already there");
  if (st.grade) bits.push(`${st.grade.graded} graded${st.grade.errors ? `, ${st.grade.errors} failed` : ""}`);
  if (st.review && st.review.flagged) bits.push(`${st.review.flagged} flagged (not reviewed)`);
  if (st.upload) bits.push(`${st.upload.verified} uploaded and verified${st.upload.failed ? `, ${st.upload.failed} with problems` : ""}${st.upload.plan.error ? `, ${st.upload.plan.error} not uploadable` : ""}`);
  else if (st.upload === null) bits.push("not uploaded");
  if (r.cost != null) bits.push(`API cost ≈ ${money(r.cost)}`);
  return h("div", { class: "row small", style: "margin-top:8px" }, h("span", { class: "muted" }, bits.join(" · ")), grow(),
    h("a", { href: `#/p/${S.pid}/review` }, "Look at the grades →"),
    st.upload ? h("a", { href: `#/p/${S.pid}/upload` }, "Upload tab →") : null);
}
function oneClickPanel() {
  const t = lastJob("oneclick");
  if (!t) return null;
  const steps = h("div", { class: "ocsteps", "data-ocsteps": t.data.id });
  fillSteps(steps, t.data);
  return h("div", { class: "card oneclick-card" },
    h("div", { class: "card-head" }, h("h2", {}, "⚡ One-Click Grading"), grow(), steps),
    h("div", { class: "card-body" }, jobPanel(t), t.data.status !== "running" ? oneClickSummary(t.data) : null));
}

async function oneClickModal() {
  const ov = S.ov;
  const cfg = ov.config;
  if (!S.roster) {
    try { S.roster = await GET(P("/roster")); } catch (e) { throw new Error(`${e.message} Check the Gradescope export paths in Settings.`); }
  }
  if (S.gs == null) await refreshGs();
  const R = S.roster;
  const secs = Object.keys(R.sections);
  const def = (R.default_sections || []).filter((x) => secs.includes(x));
  const canUpload = !!(cfg.gradescope.course_id && S.gs && S.gs.logged_in);
  const F = {
    sections: new Set(def.length ? def : secs), upload: canUpload,
    upload_comments: cfg.gradescope.upload_comments !== false, overwrite: false, create_rubric_items: true,
  };
  const missing = MATERIALS.filter((m) => !ov.materials[m].exists);
  const haveProblems = ov.inputs.problems.files.length > 0 || ov.materials.problems.exists;
  const chosen = () => R.submissions.filter((x) => x.pdf && (x.sections.length ? x.sections.some((k) => F.sections.has(k)) : F.sections.has("(none)")));
  const countEl = h("div", { class: "muted small" });
  const estEl = h("div", {});
  let startBtn = null;
  const update = () => {
    const n = chosen().length;
    countEl.textContent = `${plural(n, "submission")} selected · ${plural(R.questions.length, "question")} each. Questions that already have a grade are kept, not redone.`;
    uploadOpts.hidden = !F.upload;
    startBtn = startBtn || $(".modal-foot .btn.oc-start");
    if (startBtn) {
      startBtn.disabled = !n || !haveProblems || !keyFor().set || !!runningJob();
      startBtn.className = `btn oc-start ${F.upload ? "danger" : "primary"}`;
      startBtn.textContent = F.upload ? "Grade and upload" : "Grade (no upload)";
    }
  };
  const chk = (key, label, hint, disabled = false) => h("label", { class: "check", title: hint || "" },
    h("input", { type: "checkbox", checked: F[key], disabled, onchange: (e) => { F[key] = e.target.checked; estEl.replaceChildren(); update(); } }), label);
  const body = () => {
    const all = secs.every((k) => F.sections.has(k));
    const real = [...F.sections].filter((x) => x !== "(none)");
    return {
      sections: all ? [] : real.length ? real : ["\u0000none"], include_unassigned: F.sections.has("(none)"),
      upload: F.upload, upload_comments: F.upload_comments, overwrite: F.overwrite, create_rubric_items: F.create_rubric_items,
    };
  };
  const secChips = h("div", { class: "sel-chips" }, Object.entries(R.sections).map(([k, n]) => {
    const c = h("label", { class: `sel-chip${F.sections.has(k) ? " on" : ""}` },
      h("input", { type: "checkbox", checked: F.sections.has(k), onchange: (e) => { if (e.target.checked) F.sections.add(k); else F.sections.delete(k); c.classList.toggle("on", e.target.checked); estEl.replaceChildren(); update(); } }),
      k === "(none)" ? "No section" : `Section ${k}`, h("span", { class: "cnt" }, n));
    return c;
  }));
  const uploadOpts = h("div", { class: "col", style: "gap:6px;margin-left:24px" },
    chk("upload_comments", "Post comments to students", "The comment for each question (and any late-penalty note). Off: only rubric items and points are written."),
    chk("create_rubric_items", "Create rubric items that Gradescope does not have yet", "Needed when the rubric was written by the AI. Existing items are never changed or deleted."),
    chk("overwrite", "Replace grades that already exist on Gradescope", "Off: questions already graded on Gradescope (e.g. by a TA) are left alone."));
  let closeM = () => {};
  // Models: grading, and (when materials are still to be written) the model that writes them.
  const matLi = h("li", {});
  const gradeLi = h("li", {});
  const keyNote = h("div", {});
  const pickHost = h("div", { class: "model-grid" });
  const drawModels = () => {
    const g = S.ov.config.grading;
    const info = provInfo();
    matLi.replaceChildren(...kids(h("b", {}, "Materials: "), missing.length ? `${modelName(g.prepare_model || g.model)} creates ${missing.map((x) => `${x}.md`).join(", ")} from your files.` : "problems.md, solution.md and rubric.md are used as they are.",
      ov.points && ov.points.questions.length ? h("span", { class: "muted" }, ` Points: ${pointsSummary(ov.points)} (`,
        h("a", { href: `#/p/${S.pid}/materials`, onclick: () => closeM() }, "change"), ").") : null));
    gradeLi.replaceChildren(h("b", {}, "Grade: "), `${modelName(g.model)} (${g.effort} effort) grades every selected question.`);
    keyNote.replaceChildren(...kids(!keyFor().set ? h("div", { class: "notice warn small" }, `No ${info.label} API key yet. `, h("a", { href: "#", onclick: (e) => { e.preventDefault(); settingsModal(); } }, "Add one in Settings"), ".") : null));
    const after = async () => { estEl.replaceChildren(); drawModels(); update(); renderMain().catch(fail); };
    pickHost.replaceChildren(...kids(
      field("Grading model", quickModelPicker("grade", after)),
      missing.length ? field("Model for the materials", quickModelPicker("prepare", after)) : null));
  };
  const estBtn = ov.materials.rubric.exists ? h("button", {
    class: "btn small", type: "button",
    onclick: (e) => withBusy(e.currentTarget, async () => {
      estEl.replaceChildren(h("span", { class: "muted small" }, "Reading the PDFs (the first time takes a little while) …"));
      const b = body();
      const r = await POST(P("/estimate"), { sections: b.sections, include_unassigned: b.include_unassigned });
      const est = r.estimate;
      estEl.replaceChildren(h("div", { class: "small" }, r.jobs ? h("span", {}, `${r.jobs} question grades to do · estimated API cost `, h("b", {}, est && est.estimated_cost_usd != null ? `≈ ${money(est.estimated_cost_usd)}` : "unknown for this model"))
        : "Everything selected already has a grade: grading costs nothing; the rest of the steps still run."));
    }),
  }, "Estimate cost") : null;
  const m = modal({
    title: "⚡ One-Click Grading", wide: true,
    body: h("div", { class: "stack" },
      h("p", { class: "muted small", style: "margin:0" }, "All five steps in one go, without stopping for review. Everything stays editable afterwards: look at any grade on the Review tab, change it, and upload again."),
      h("ol", { class: "oc-list small" },
        matLi,
        gradeLi,
        h("li", {}, h("b", {}, "Review: "), "skipped. Grades the AI flags are used as they are and stay marked on the Review tab."),
        h("li", {}, h("b", {}, "Report: "), "results/report.html and results/grades.csv."),
        h("li", {}, h("b", {}, "Upload: "), "optional. Rubric items Gradescope does not have yet are created first (like Create missing items on the Upload tab); then the grades are written and each one is read back to check it.")),
      pickHost,
      keyNote,
      !haveProblems ? h("div", { class: "notice bad small" }, "Add the problem statement first (Materials tab → Your files).") : null,
      gradescopePointsNotice(ov.points, " Grading still runs; upload those questions once the values match (run One-Click again: nothing is regraded)."),
      h("div", { class: "row" }, h("b", { class: "small" }, "Sections"), secChips),
      countEl,
      h("div", { class: "sep" }),
      chk("upload", "Upload the grades to Gradescope", "", !canUpload),
      !canUpload ? h("div", { class: "faint small", style: "margin-left:24px" },
        !cfg.gradescope.course_id ? "Uploading needs the Gradescope course ID" : "Uploading needs a Gradescope login", ": ",
        h("a", { href: `#/p/${S.pid}/upload`, onclick: () => closeM() }, "set it up on the Upload tab"), ".") : null,
      uploadOpts,
      h("div", { class: "notice small" }, "Questions where the AI found no answer are not uploaded as a 0: they are listed at the end for you to look at. The AI's grades can be wrong; spot-check the report."),
      h("div", { class: "row" }, estBtn, estEl)),
    actions: [
      { label: "Cancel" },
      {
        label: "Grade and upload", kind: "danger oc-start",
        onClick: async () => {
          const r = await POST(P("/oneclick"), body());
          trackJob(r.job);
          S.ov = await GET(P());
          await renderMain();
          $("#main").scrollTop = 0;
          return true;
        },
      },
    ],
  });
  closeM = m;
  drawModels();
  update();
}

// ------------------------------------------------------------------------------ materials
const MATERIALS = ["problems", "solution", "rubric"];
const KIND_INFO = {
  problems: { label: "Problem statement", required: true, hint: "Required. PDF, images, LaTeX, Markdown or text." },
  solutions: { label: "Solutions", hint: "Optional. Without one, the AI writes a worked solution." },
  rubric: { label: "Rubric", hint: "Optional. Without one, the AI drafts a rubric (you can edit it)." },
};

async function renderMaterials(root) {
  const left = h("div", { id: "mat-left" });
  const right = h("div", { id: "mat-editor" });
  root.append(h("div", { class: "mat-layout" }, left, right));
  renderMatLeft(left);
  await renderEditor(right);
}
async function refreshOverview() {
  S.ov = await GET(P());
  renderTabsOnly();
}
function renderMatLeft(left = $("#mat-left")) {
  if (!left) return;
  const ov = S.ov;
  // --- your files
  const kinds = Object.keys(KIND_INFO).map((kind) => {
    const info = KIND_INFO[kind];
    const files = ov.inputs[kind].files;
    const typed = h("input", { type: "text", placeholder: "paste a file path, press Enter", spellcheck: "false", hidden: S.state.can_pick });
    const add = async (paths) => {
      if (!paths.length) return;
      await POST(P(`/inputs/${kind}`), { paths });
      await refreshOverview();
      renderMatLeft();
      toast(`Added ${plural(paths.length, "file")}.`, "ok");
    };
    typed.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && typed.value.trim()) { e.preventDefault(); add([typed.value.trim()]).catch(fail); }
    });
    return h("div", { class: "inputs-kind" },
      h("div", { class: "kh" }, h("b", {}, info.label),
        info.required && !files.length && !ov.materials.problems.exists ? chip("needed", "bad") : files.length ? chip(plural(files.length, "file"), "ok") : chip("none"),
        grow(), h("button", { class: "btn small ghost", type: "button", onclick: () => reveal(`inputs:${kind}`) }, "Open folder")),
      files.length ? h("ul", { class: "file-list" }, files.map((f) => h("li", {},
        h("span", { class: "name", title: f.name }, f.name), h("span", { class: "faint" }, size(f.size)),
        h("button", {
          class: "icon-btn", type: "button", title: "Remove", "aria-label": `Remove ${f.name}`,
          onclick: async () => {
            if (!(await confirmBox("Remove this file?", `${f.name} is moved to the homework's .autograder/removed_inputs folder (not deleted). The materials already made from it stay as they are.`, "Remove"))) return;
            try {
              await DEL(P(`/inputs/${kind}/${encodeURIComponent(f.name)}`));
              await refreshOverview();
              renderMatLeft();
            } catch (e) { fail(e); }
          },
        }, "×")))) : null,
      h("div", { class: "row" },
        S.state.can_pick ? h("button", {
          class: "btn small", type: "button",
          onclick: (e) => withBusy(e.currentTarget, async () => {
            const r = await POST("/api/pick", { mode: "files", prompt: `Choose ${info.label.toLowerCase()} files` });
            await add(r.paths);
          }),
        }, "Add files…") : null,
        S.state.can_pick ? h("a", { href: "#", class: "small", onclick: (e) => { e.preventDefault(); typed.hidden = !typed.hidden; if (!typed.hidden) typed.focus(); } }, "type a path") : null),
      typed,
      h("div", { class: "faint small", style: "margin-top:3px" }, info.hint),
      kind === "rubric" && ov.sources.evaluations_dir.exists ? h("button", {
        class: "btn small", type: "button", style: "margin-top:6px",
        onclick: (e) => withBusy(e.currentTarget, () => importRubric()),
      }, "Use Gradescope's existing rubric") : null);
  });
  // --- generate
  const pj = lastJob("prepare");
  const regen = new Set();
  const haveProblems = ov.inputs.problems.files.length > 0 || ov.materials.problems.exists;
  const missing = MATERIALS.filter((m) => !ov.materials[m].exists);
  const genBtn = h("button", {
    class: "btn primary", type: "button", disabled: !haveProblems || !!runningJob(),
    onclick: (e) => withBusy(e.currentTarget, async () => {
      if (regen.size && !(await confirmBox("Regenerate?", `This replaces ${[...regen].map((x) => `${x}.md`).join(", ")} (including your edits) with new versions from ${AI()}.`, "Regenerate", "danger"))) return;
      const r = await POST(P("/prepare"), { regenerate: [...regen] });
      trackJob(r.job);
      renderMatLeft();
    }),
  }, missing.length ? `Create ${missing.length === 3 ? "materials" : missing.map((m) => `${m}.md`).join(" + ")} with ${AI()}` : "Regenerate selected");
  const updateGen = () => {
    if (!missing.length) genBtn.disabled = !regen.size || !!runningJob();
  };
  updateGen();
  const genCard = h("div", { class: "card" },
    h("div", { class: "card-head" }, h("h2", {}, "Create materials")),
    h("div", { class: "card-body" },
      h("p", { class: "muted small", style: "margin-top:0" }, `The AI turns your files into three Markdown files (problems, solution, rubric), writing whatever you did not provide. You can read and edit them on the right.`),
      field("AI model for the materials", quickModelPicker("prepare"), "Runs once per homework, so a stronger model here costs little. The grading model is chosen on the Grade tab."),
      h("div", { class: "col", style: "gap:5px;margin:8px 0 10px" }, MATERIALS.map((m) => h("div", { class: "row" },
        ov.materials[m].exists ? chip("ready", "ok") : chip("missing", "warn"), h("span", { class: "mono" }, `${m}.md`), grow(),
        ov.materials[m].exists ? h("label", { class: "check small muted" }, h("input", { type: "checkbox", onchange: (e) => { if (e.target.checked) regen.add(m); else regen.delete(m); updateGen(); } }), "regenerate") : null))),
      !haveProblems ? h("div", { class: "notice warn small", style: "margin-bottom:8px" }, "Add the problem statement first.") : null,
      genBtn,
      jobPanel(pj)));
  // --- review (optional unless Settings → Require approval)
  const ap = ov.approval;
  const chk = ov.check;
  const required = ov.gate.require_approval;
  const reviewer = h("input", { type: "text", value: S.state.user || "" });
  const apCard = h("div", { class: "card" },
    h("div", { class: "card-head" }, h("h2", {}, required ? "Review & approve" : "Review (optional)"), grow(),
      ap.ok ? chip("reviewed", "ok") : required ? chip("approval required", "warn") : chip("optional")),
    h("div", { class: "card-body stack" },
      ap.ok
        ? h("div", { class: "notice ok small" }, `Marked as reviewed by ${ap.record.reviewer} on ${when(ap.record.approved_at)}.`)
        : required
          ? h("div", { class: "notice warn small" }, h("b", {}, "Grading is locked "), "until you approve the three files (you turned this on in Settings).",
            ap.reasons.length ? h("ul", {}, ap.reasons.map((r) => h("li", {}, cleanMsg(r)))) : null)
          : h("div", { class: "notice small" }, chk.errors.length ? "Once the three files exist, grading can start. " : h("span", {}, h("b", {}, "Ready to grade. "), "Reviewing is optional: "),
            "read and edit the files on the right whenever you like. Marking them as reviewed only records who checked them."),
      chk.errors.length ? h("div", { class: "notice bad small" }, h("b", {}, "Needed before grading:"), h("ul", {}, chk.errors.map((r) => h("li", {}, cleanMsg(r))))) : null,
      chk.warnings.length ? h("div", { class: "notice small" }, h("b", {}, "Check:"), h("ul", {}, chk.warnings.map((r) => h("li", {}, r)))) : null,
      ap.ok ? null : h("div", { class: "row" }, h("div", { class: "grow" }, field("Reviewer", reviewer)),
        h("button", {
          class: `btn ${required ? "ok" : ""}`, type: "button", style: "align-self:flex-end", disabled: chk.errors.length > 0,
          onclick: (e) => withBusy(e.currentTarget, async () => {
            if (editorDirty()) throw new Error(`Save ${S.editor.name}.md first.`);
            await POST(P("/approve"), { reviewer: reviewer.value });
            await refreshOverview();
            await refreshState();
            renderMatLeft();
            toast(required ? "Materials approved. You can grade now." : "Marked as reviewed.", "ok");
          }),
        }, required ? "Approve materials" : "Mark as reviewed")),
      h("p", { class: "faint small", style: "margin:0" }, required
        ? "Changing any of the files later locks grading again until you re-approve."
        : "To lock grading until the files are approved, turn on “Require approval before grading” in Settings.")));
  left.replaceChildren(
    h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "Your files")), h("div", { class: "card-body" }, kinds)),
    pointsCard(), genCard, apCard);
  left.style.cssText = "display:flex;flex-direction:column;gap:16px";
}
// ------------------------------------------------------------------------------- points
/** After the points changed: tell what was rescaled, and reload what shows the old numbers. */
function afterPointsChange(res) {
  // on the Materials tab the points card shows the Gradescope difference itself
  const lines = ((res && res.lines) || []).filter((l) => S.tab !== "materials" || !l.startsWith("Gradescope differs"));
  if (lines.length) toast(lines.join(" "), S.tab !== "materials" && res.gradescope && res.gradescope.length ? "" : "ok", 9000);
  if (res && res.rubric && res.rubric.length && S.editor.pid === S.pid && S.editor.name === "rubric") S.editor.text = null;
  S.grades = null;
}
function gradescopePointsNotice(pv, extra = "") {
  if (!pv || !pv.gradescope_mismatch || !pv.gradescope_mismatch.length) return null;
  return h("div", { class: "notice warn small" }, h("b", {}, "Gradescope's points differ: "), `${pv.mismatch_text}. `,
    "Before uploading, set the same values in Gradescope (the assignment's Edit Outline page); AutoGrader can't change them there. Until then those questions are not uploaded.", extra);
}
function pointsCard() {
  const pv = S.ov.points;
  const head = h("div", { class: "card-head" }, h("h2", {}, "Problems and points"), grow(),
    pv.questions.length ? chip(`total ${pts(pv.total)} pts`) : null);
  if (!pv.questions.length) {
    return h("div", { class: "card" }, head, h("div", { class: "card-body" },
      h("div", { class: "notice small" }, "No problems are listed yet. They come from the Gradescope grades CSV; you can also add them in ",
        h("a", { href: `#/p/${S.pid}/settings` }, "Settings → Questions"), ".")));
  }
  const vals = Object.fromEntries(pv.questions.map((q) => [q.id, String(q.points)]));
  const inputs = {};
  const totalEl = h("span", { class: "small muted" });
  const saveBtn = h("button", { class: "btn small primary", type: "button" }, "Save points");
  const valid = () => pv.questions.every((q) => Number(vals[q.id]) > 0);
  const changed = () => pv.questions.filter((q) => Number(vals[q.id]) !== q.points);
  const update = () => {
    const sum = pv.questions.reduce((a, q) => a + (Number(vals[q.id]) || 0), 0);
    totalEl.textContent = valid() ? `Total ${pts(sum)} pts` : "Every problem needs more than 0 points.";
    saveBtn.disabled = !valid() || !changed().length || !!runningJob();
  };
  const rows = pv.questions.map((q) => {
    inputs[q.id] = h("input", {
      type: "number", min: "0", step: "any", value: vals[q.id], style: "width:90px", "aria-label": `Points for Q${q.id}`,
      oninput: (e) => { vals[q.id] = e.target.value; update(); },
    });
    const gsDiff = q.gradescope != null && Math.abs(q.gradescope - q.points) > 1e-9;
    return h("tr", {}, h("td", { class: "mono", style: "width:56px" }, `Q${q.id}`), h("td", {}, q.title),
      h("td", { style: "width:110px" }, inputs[q.id]),
      h("td", { class: `small ${gsDiff ? "" : "faint"}`, style: `width:90px;${gsDiff ? "color:var(--warn)" : ""}` }, q.gradescope == null ? "–" : `${pts(q.gradescope)}`));
  });
  const allInput = h("input", { type: "number", min: "0", step: "any", placeholder: String(pv.default), style: "width:80px", "aria-label": "Points for every problem" });
  const setAll = () => {
    const v = allInput.value || String(pv.default);
    for (const q of pv.questions) { vals[q.id] = v; inputs[q.id].value = v; }
    update();
  };
  saveBtn.onclick = (e) => withBusy(e.currentTarget, async () => {
    if (editorDirty() && S.editor.name === "rubric") throw new Error("Save rubric.md first: the points change rescales it.");
    const body = Object.fromEntries(pv.questions.map((q) => [q.id, Number(vals[q.id])]));
    const r = await POST(P("/points"), { points: body });
    afterPointsChange(r);
    await refreshOverview();
    renderMatLeft();
    if (S.editor.text == null) await renderEditor();
  });
  update();
  const allSame = pv.questions.every((q) => q.points === pv.questions[0].points);
  return h("div", { class: "card" }, head, h("div", { class: "card-body stack" },
    pv.gradescope_unset && allSame && pv.questions[0].points === 1 && pv.default !== 1
      ? h("div", { class: "notice warn small" }, "Gradescope set no point values for this assignment (it lists every question at 1 pt), so each problem is worth only 1 pt here. ",
        h("button", { class: "btn small", type: "button", onclick: () => { allInput.value = String(pv.default); setAll(); } }, `Use ${pts(pv.default)} pts each`),
        " then Save points.")
      : pv.gradescope_unset
        ? h("div", { class: "notice small" }, "Gradescope set no point values for this assignment (it lists every question at 1 pt), so ",
          allSame ? `each problem is worth ${ptsWord(pv.questions[0].points)} here` : "AutoGrader uses the points below", ". Change any of them.")
        : null,
    h("table", { class: "tbl" }, h("thead", {}, h("tr", {}, h("th", {}, "Problem"), h("th", {}, "Title"), h("th", {}, "Points"), h("th", { title: "From the Gradescope grades CSV" }, "Gradescope"))), h("tbody", {}, rows)),
    h("div", { class: "row" }, h("span", { class: "small muted" }, "Set every problem to"), allInput,
      h("button", { class: "btn small", type: "button", onclick: setAll }, "Set all"), grow(), totalEl, saveBtn),
    h("p", { class: "faint small", style: "margin:0" }, ov_hasRubricOrGrades()
      ? "Saving rescales rubric.md and the grades already made to the new points (every deduction × new/old), so nothing has to be regraded."
      : `${AI()} writes the solution and rubric for these points.`),
    gradescopePointsNotice(pv)));
}
const ptsWord = (x) => `${pts(x)} pt${Number(x) === 1 ? "" : "s"}`;
/** "20 pts each (120 total)" or "Q1 10, Q2 25, … (55 total)". */
function pointsSummary(pv) {
  const qs = pv.questions;
  if (qs.every((q) => q.points === qs[0].points)) return `${pts(qs[0].points)} pts each, ${pts(pv.total)} total`;
  return `${qs.map((q) => `Q${q.id} ${pts(q.points)}`).join(", ")} (${pts(pv.total)} total)`;
}
const ov_hasRubricOrGrades = () => !!(S.ov && (S.ov.materials.rubric.exists || S.ov.grades.graded));

async function importRubric(force = false) {
  try {
    const r = await POST(P("/import-rubric"), { force });
    toast(`Imported Gradescope's rubric: ${r.questions} questions, ${r.items} items.`, "ok");
  } catch (e) {
    if (e.status === 409) {
      if (await confirmBox("Replace rubric.md?", "materials/rubric.md already exists. Replace it with Gradescope's rubric?", "Replace", "danger")) return importRubric(true);
      return;
    }
    throw e;
  }
  await refreshOverview();
  if (!editorDirty()) S.editor.text = null;
  else if (S.editor.name === "rubric") toast("You have unsaved edits in rubric.md. Press Revert to load the imported rubric.", "", 7000);
  await renderMain();
}

async function loadMaterial(name) {
  const d = await GET(P(`/material/${name}`));
  Object.assign(S.editor, { pid: S.pid, name, text: d.text, saved: d.text, exists: d.exists });
}
async function saveMaterial() {
  const E = S.editor;
  await PUT(P(`/material/${E.name}`), { text: E.text });
  E.saved = E.text;
  E.exists = true;
  await refreshOverview();
  renderMatLeft();
  updateEditorStatus();
  refreshState().catch(() => {});
  toast(`Saved ${E.name}.md.`, "ok", 2500);
}
async function renderEditor(root = $("#mat-editor")) {
  const E = S.editor;
  if (E.pid !== S.pid || E.text == null) await loadMaterial(E.name);
  const ta = h("textarea", { spellcheck: "false", placeholder: E.exists ? "" : `materials/${E.name}.md does not exist yet. Create it with ${AI()} (left), or write it here and save.` });
  ta.value = E.text;
  const preview = h("div", { class: "preview" });
  const bodyEl = h("div", { class: `editor-body ${E.mode}` }, ta, preview);
  const status = h("span", { class: "small muted", id: "ed-status" });
  const rstatus = h("span", { class: "rubric-status", id: "ed-rubric" });
  const drawPreview = () => {
    const html = renderMarkdown(E.text);
    if (html == null) preview.replaceChildren(h("div", { class: "notice small" }, "Preview needs an internet connection (it loads the Markdown and LaTeX renderer)."), h("div", { class: "plain" }, E.text));
    else preview.innerHTML = html;
  };
  const validate = async () => {
    if (E.name !== "rubric") return;
    try {
      const r = await POST(P("/rubric/validate"), { text: E.text });
      rstatus.replaceChildren(r.ok
        ? h("span", {}, chip("valid", "ok"), ` ${plural(r.questions.length, "question")}, ${plural(r.items, "item")}, ${pts(r.points)} pts`, r.warnings.length ? h("span", { class: "muted" }, ` · ${plural(r.warnings.length, "warning")}`) : null)
        : h("span", {}, chip("cannot read", "bad"), " ", h("span", { style: "color:var(--bad)" }, r.error)));
    } catch { /* ignore */ }
  };
  const schedule = debounce(drawPreview, 250);
  const scheduleValidate = debounce(validate, 500);
  ta.addEventListener("input", () => {
    E.text = ta.value;
    updateEditorStatus();
    schedule();
    scheduleValidate();
  });
  ta.addEventListener("keydown", (e) => {
    if (e.key === "Tab" && !e.shiftKey) {
      e.preventDefault();
      ta.setRangeText("  ", ta.selectionStart, ta.selectionEnd, "end");
      ta.dispatchEvent(new Event("input"));
    }
  });
  const modeSeg = h("div", { class: "seg" }, ["edit", "split", "preview"].map((m) =>
    h("button", {
      type: "button", class: E.mode === m ? "on" : "",
      onclick: (e) => {
        E.mode = m;
        bodyEl.className = `editor-body ${m}`;
        $$("button", e.currentTarget.parentNode).forEach((b) => b.classList.toggle("on", b === e.currentTarget));
      },
    }, m[0].toUpperCase() + m.slice(1))));
  const tabs = h("div", { class: "editor-tabs" }, MATERIALS.map((m) =>
    h("button", {
      type: "button", class: `tab${E.name === m ? " active" : ""}`,
      onclick: async () => {
        if (m === E.name) return;
        if (editorDirty() && !window.confirm(`Discard unsaved changes in ${E.name}.md?`)) return;
        try {
          await loadMaterial(m);
          await renderEditor(root);
        } catch (e) { fail(e); }
      },
    }, `${m}.md`, !S.ov.materials[m].exists ? h("span", { class: "dot missing", title: "missing" }) : null)));
  const help = E.name === "rubric" ? h("details", { class: "help", style: "padding:8px 12px;border-top:1px solid var(--border)" },
    h("summary", {}, "Rubric format"),
    h("pre", {}, "## Q5: Coherent states [20 pts, negative scoring]\n\n- [5.1] -0 pts: Correct\n- [5.2] -3 pts: (f) incorrect\n- [5.3] -2 pts: (b) sign error in the commutator\n\nAny other text under a question is guidance for the grader:\ncommon mistakes, accepted alternative methods, partial credit."),
    h("div", { class: "muted" }, "Negative scoring: weights are deductions from full marks (Gradescope's default). Positive scoring: “+3 pts” items add up to the question's points. Item ids must be unique.")) : null;
  root.replaceChildren(h("div", { class: "card editor-card" },
    tabs,
    h("div", { class: "editor-bar" }, modeSeg, rstatus, grow(), status,
      h("button", {
        class: "btn small", type: "button", title: "Discard unsaved changes",
        onclick: async () => {
          if (editorDirty() && !window.confirm("Discard your unsaved changes and reload the file?")) return;
          try { await loadMaterial(E.name); await renderEditor(root); } catch (e) { fail(e); }
        },
      }, "Revert"),
      h("button", { class: "btn small primary", type: "button", id: "ed-save", onclick: (e) => withBusy(e.currentTarget, saveMaterial) }, "Save")),
    bodyEl, help));
  updateEditorStatus();
  drawPreview();
  validate();
}
function updateEditorStatus() {
  const st = $("#ed-status");
  if (!st) return;
  const dirty = editorDirty();
  st.textContent = dirty ? "Unsaved changes (⌘S to save)" : S.editor.exists ? "Saved" : "Not created yet";
  st.style.color = dirty ? "var(--warn)" : "";
  const b = $("#ed-save");
  if (b && !b.classList.contains("busy")) b.disabled = !dirty;
}

/** Markdown + LaTeX → sanitized HTML, or null when the renderers did not load (offline). */
function renderMarkdown(md) {
  if (!window.marked || !window.DOMPurify) return null;
  const math = [];
  const keep = (tex, display) => { math.push({ tex, display }); return `@@MATH${math.length - 1}@@`; };
  let src = String(md || "").replace(/\\\$/g, "@@DOLLAR@@");
  src = src.replace(/\$\$([\s\S]+?)\$\$/g, (_, t) => keep(t, true))
    .replace(/\\\[([\s\S]+?)\\\]/g, (_, t) => keep(t, true))
    .replace(/\\\(([\s\S]+?)\\\)/g, (_, t) => keep(t, false))
    .replace(/\$([^\s$](?:[^$\n]*?[^\s$])?)\$/g, (_, t) => keep(t, false));
  let html = window.DOMPurify.sanitize(window.marked.parse(src, { gfm: true }));
  html = html.replace(/@@MATH(\d+)@@/g, (_, i) => {
    const m = math[Number(i)];
    if (window.katex) {
      try {
        return window.katex.renderToString(m.tex, { displayMode: m.display, throwOnError: false, output: "html" });
      } catch { /* fall through */ }
    }
    const esc = m.tex.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
    return `<code>${m.display ? "$$" : "$"}${esc}${m.display ? "$$" : "$"}</code>`;
  });
  return html.replace(/@@DOLLAR@@/g, "$");
}

// ---------------------------------------------------------------------------------- grade
function initSelection() {
  if (S.sel) return;
  const secs = Object.keys(S.roster.sections);
  const def = (S.roster.default_sections || []).filter((s) => secs.includes(s));
  S.sel = {
    sections: new Set(def.length ? def : secs),
    questions: new Set(S.roster.questions.map((q) => q.id)),
    excluded: new Set(),
    force: false,
    workers: S.ov.config.grading.workers,
    search: "",
  };
}
function inSection(s) {
  return s.sections.length ? s.sections.some((x) => S.sel.sections.has(x)) : S.sel.sections.has("(none)");
}
function isChosen(s) {
  return inSection(s) && !S.sel.excluded.has(s.id) && s.pdf;
}
function selectionBody() {
  const R = S.roster;
  const allSecs = Object.keys(R.sections);
  const allOn = allSecs.every((k) => S.sel.sections.has(k));
  const secs = [...S.sel.sections].filter((x) => x !== "(none)");
  const body = { sections: allOn ? [] : secs.length ? secs : ["\u0000none"], include_unassigned: S.sel.sections.has("(none)") };
  const chosen = R.submissions.filter(isChosen);
  const inSec = R.submissions.filter((s) => inSection(s) && s.pdf);
  if (chosen.length !== inSec.length) body.students = chosen.map((s) => s.id);
  const allQ = R.questions.every((q) => S.sel.questions.has(q.id));
  body.questions = allQ ? [] : [...S.sel.questions];
  body.force = S.sel.force;
  body.workers = S.sel.workers;
  return { body, count: chosen.length };
}

async function renderGrade(root) {
  if (!S.roster) {
    try {
      S.roster = await GET(P("/roster"));
    } catch (e) {
      root.append(errorBox(e), h("p", {}, h("a", { href: `#/p/${S.pid}/settings` }, "Check the Gradescope export paths in Settings →")));
      return;
    }
  }
  initSelection();
  const R = S.roster;
  const ov = S.ov;
  const sel = S.sel;
  const locked = !ov.gate.ok;

  // ---- students
  const tbody = h("tbody", {});
  const countEl = h("span", { class: "muted small" });
  const headBox = h("input", { type: "checkbox", title: "Select all / none" });
  const search = h("input", { type: "text", placeholder: "Filter by name or email", value: sel.search, style: "max-width:260px" });
  const drawRows = () => {
    const q = sel.search.toLowerCase();
    const rows = R.submissions.filter((s) => !q || s.name.toLowerCase().includes(q) || s.emails.join(" ").toLowerCase().includes(q) || s.id.includes(q));
    tbody.replaceChildren(...rows.map((s) => {
      const on = inSection(s);
      const nQ = R.questions.length;
      return h("tr", { class: on ? "" : "dim" },
        h("td", {}, h("input", {
          type: "checkbox", checked: isChosen(s), disabled: !on || !s.pdf,
          onchange: (e) => { if (e.target.checked) sel.excluded.delete(s.id); else sel.excluded.add(s.id); S.estimate = null; drawCount(); },
        })),
        h("td", {}, h("div", { style: "font-weight:600" }, s.name), h("div", { class: "faint small" }, s.emails.join(", "))),
        h("td", {}, s.sections.join(", ") || h("span", { class: "faint" }, "none")),
        h("td", { class: "num" }, s.late_hours > 0 ? h("span", { title: "hours late" }, `${s.late_hours.toFixed(1)} h`) : ""),
        h("td", {}, s.graded.length ? chip(`${s.graded.length}/${nQ} graded`, s.graded.length === nQ ? "ok" : "accent") : chip("not graded")),
        h("td", {}, s.pending ? chip(`${s.pending} to review`, "warn") : ""),
        h("td", {}, s.pdf ? "" : chip("no PDF", "bad")));
    }));
    drawCount();
  };
  const drawCount = () => {
    const chosen = R.submissions.filter(isChosen).length;
    const inSec = R.submissions.filter((s) => inSection(s) && s.pdf).length;
    countEl.textContent = `${chosen} of ${R.submissions.length} submissions selected`;
    headBox.checked = chosen > 0 && chosen === inSec;
    headBox.indeterminate = chosen > 0 && chosen < inSec;
    updateRunButtons();
  };
  headBox.addEventListener("change", () => {
    R.submissions.filter(inSection).forEach((s) => (headBox.checked ? sel.excluded.delete(s.id) : sel.excluded.add(s.id)));
    S.estimate = null;
    drawRows();
  });
  search.addEventListener("input", () => { sel.search = search.value; drawRows(); });
  const secChips = h("div", { class: "sel-chips" }, Object.entries(R.sections).map(([k, n]) => {
    const c = h("label", { class: `sel-chip${sel.sections.has(k) ? " on" : ""}` },
      h("input", {
        type: "checkbox", checked: sel.sections.has(k),
        onchange: (e) => {
          if (e.target.checked) sel.sections.add(k); else sel.sections.delete(k);
          c.classList.toggle("on", e.target.checked);
          S.estimate = null;
          drawRows();
        },
      }),
      k === "(none)" ? "No section" : `Section ${k}`, h("span", { class: "cnt" }, n));
    return c;
  }));
  const studentsCard = h("div", { class: "card" },
    h("div", { class: "card-head" }, h("h2", {}, "1 · Students"), grow(), countEl),
    h("div", { class: "card-body stack" },
      h("div", { class: "row" }, h("b", { class: "small" }, "Sections"), secChips),
      h("div", { class: "row" }, search, grow(), h("span", { class: "faint small" }, "Untick a student to skip them.")),
      h("div", { class: "tbl-wrap" }, h("table", { class: "tbl" },
        h("thead", {}, h("tr", {}, h("th", { style: "width:30px" }, headBox), h("th", {}, "Student"), h("th", {}, "Section"), h("th", { class: "num" }, "Late"), h("th", {}, "Status"), h("th", {}, ""), h("th", {}, ""))),
        tbody)),
      R.missing.length ? h("div", { class: "faint small" }, `No submission: ${R.missing.map((m) => m.name).join(", ")}`) : null));

  // ---- questions
  const qCard = h("div", { class: "card" },
    h("div", { class: "card-head" }, h("h2", {}, "2 · Questions")),
    h("div", { class: "card-body stack" },
      h("div", { class: "sel-chips" }, R.questions.map((q) => {
        const c = h("label", { class: `sel-chip${sel.questions.has(q.id) ? " on" : ""}`, title: q.title },
          h("input", {
            type: "checkbox", checked: sel.questions.has(q.id),
            onchange: (e) => { if (e.target.checked) sel.questions.add(q.id); else sel.questions.delete(q.id); c.classList.toggle("on", e.target.checked); S.estimate = null; updateRunButtons(); },
          }),
          `Q${q.id}`, h("span", { class: "cnt" }, `${pts(q.points)} pts`));
        return c;
      })),
      h("div", { class: "row" },
        h("label", { class: "check" }, h("input", { type: "checkbox", checked: sel.force, onchange: (e) => { sel.force = e.target.checked; S.estimate = null; drawEstimate(); } }), "Regrade questions that already have a grade"),
        grow(),
        h("label", { class: "row small muted" }, "Parallel requests", h("input", { type: "number", min: 1, max: 16, value: sel.workers, style: "width:70px", onchange: (e) => { sel.workers = Math.max(1, Number(e.target.value) || 1); } })))));

  // ---- run
  const estBox = h("div", {});
  const estBtn = h("button", {
    class: "btn", type: "button",
    onclick: (e) => {
      startBtn.disabled = true;
      withBusy(e.currentTarget, async () => {
        estBox.replaceChildren(h("div", { class: "muted small" }, "Reading the PDFs (the first time takes a little while) …"));
        try {
          S.estimate = await POST(P("/estimate"), selectionBody().body);
        } finally { drawEstimate(); }
      }).then(updateRunButtons);
    },
  }, "Estimate cost");
  const startBtn = h("button", {
    class: "btn primary", type: "button",
    onclick: (e) => withBusy(e.currentTarget, async () => {
      const { body, count } = selectionBody();
      const est = S.estimate && S.estimate.estimate;
      const msg = h("div", {},
        h("p", {}, `${modelName(ov.config.grading.model)} grades ${S.estimate ? plural(S.estimate.jobs, "question") : "the selected questions"} for ${plural(count, "submission")}.`),
        est && est.estimated_cost_usd != null ? h("p", {}, "Estimated API cost: ", h("b", {}, `about ${money(est.estimated_cost_usd)}`), h("span", { class: "muted" }, " (a rough guess; the real cost appears on the Review tab).")) : null,
        h("p", { class: "muted small" }, "Grades are saved as they arrive; you can stop at any time and continue later."));
      if (!(await confirmBox("Start grading?", msg, "Start grading"))) return;
      const r = await POST(P("/grade"), body);
      trackJob(r.job);
      await refreshOverview();
      drawJob();
    }).then(updateRunButtons),
  }, "Start grading");
  const jobBox = h("div", {});
  const drawJob = () => jobBox.replaceChildren(jobPanel(lastJob("grade")) || "");
  function drawEstimate() {
    const E = S.estimate;
    if (!E) { estBox.replaceChildren(); return; }
    const est = E.estimate;
    estBox.replaceChildren(h("div", { class: "notice", style: "margin-top:12px" },
      E.jobs === 0
        ? h("div", {}, h("b", {}, "Nothing to grade. "), "Everything selected already has a grade. Tick “Regrade” to redo.")
        : h("div", { class: "row", style: "align-items:flex-start;gap:24px" },
          h("div", {}, h("div", { class: "muted small" }, "Estimated cost"), h("div", { class: "big-cost" }, est.estimated_cost_usd != null ? `≈ ${money(est.estimated_cost_usd)}` : "unknown")),
          h("div", { class: "estimate" },
            h("span", { class: "k" }, "Question grades"), h("span", {}, `${E.jobs} (${plural(E.submissions, "submission")})`),
            h("span", { class: "k" }, "Input (page images)"), h("span", {}, `${num(est.image_tokens)} tokens · ${money(est.input_cost_usd)}`),
            h("span", { class: "k" }, "Output (thinking + answer)"), h("span", {}, `~${num(est.output_tokens_guess)} tokens · ${money(est.output_cost_usd)}`),
            h("span", { class: "k" }, "Model"), h("span", {}, `${modelName(E.model)}${modelName(E.model) !== E.model ? ` (${E.model})` : ""}, ${ov.config.grading.effort} effort`))),
      E.skipped.length ? h("div", { class: "small muted", style: "margin-top:6px" }, `Skipped: ${E.skipped.join("; ")}`) : null,
      E.jobs ? h("div", { class: "faint small", style: "margin-top:6px" }, "Output length varies a lot between answers, so treat this as a rough guide.") : null));
  }
  function updateRunButtons() {
    const { count } = selectionBody();
    const none = count === 0 || sel.questions.size === 0;
    const busy = !!runningJob();
    estBtn.disabled = none || busy;
    startBtn.disabled = none || busy || locked || !keyFor().set;
  }
  const runCard = h("div", { class: "card" },
    h("div", { class: "card-head" }, h("h2", {}, "3 · Grade")),
    h("div", { class: "card-body" },
      h("div", { class: "row", style: "margin-bottom:10px;align-items:flex-end" },
        h("div", { class: "grow" }, field("AI model", quickModelPicker("grade"), `Effort: ${ov.config.grading.effort} (Settings tab). ${TIER_HINT}`))),
      !keyFor().set ? h("div", { class: "notice warn small", style: "margin-bottom:10px" }, `This homework uses ${provInfo().label}. Add its API key in `,
        h("a", { href: "#", onclick: (e) => { e.preventDefault(); settingsModal(); } }, "Settings"), " to grade (or pick another provider on the Settings tab).") : null,
      h("div", { class: "row" }, estBtn, startBtn, grow(),
        ov.grades.graded ? h("a", { href: `#/p/${S.pid}/review` }, "Review grades →") : null),
      estBox, jobBox));

  root.append(...kids(
    locked ? h("div", { class: "notice warn", style: "margin-bottom:16px" },
      h("b", {}, ov.check.errors.length ? "Grading needs the materials first. " : "Grading is locked until the materials are approved (Settings → Require approval). "),
      h("a", { href: `#/p/${S.pid}/materials` }, "Go to Materials →")) : null,
    studentsCard, qCard, runCard));
  drawRows();
  drawEstimate();
  drawJob();
}

// --------------------------------------------------------------------------------- review
async function reloadGrades() {
  S.grades = await GET(P("/grades"));
  const host = $("#review-root");
  if (host) drawReview(host);
}
async function renderReview(root) {
  if (!S.ov.rubric) {
    root.append(h("div", { class: "notice" }, "No rubric yet. ", h("a", { href: `#/p/${S.pid}/materials` }, "Prepare the materials first →")));
    return;
  }
  const host = h("div", { id: "review-root" }, h("div", { class: "empty" }, "Loading grades…"));
  root.append(host);
  S.grades = await GET(P("/grades"));
  drawReview(host);
}
function rowMatches(r, f) {
  const cells = Object.values(r.cells);
  if (f === "review") return cells.some((c) => c.pending);
  if (f === "override") return cells.some((c) => c.source === "override");
  if (f === "errors") return cells.some((c) => c.status !== "graded");
  return true;
}
function visibleRows() {
  const G = S.grades;
  const q = S.review.search.toLowerCase();
  return G.rows.filter((r) => rowMatches(r, S.review.filter) && (!q || r.name.toLowerCase().includes(q) || r.emails.join(" ").toLowerCase().includes(q)));
}
function drawReview(host) {
  const G = S.grades;
  const rows = G.rows;
  const cellsAll = rows.flatMap((r) => Object.values(r.cells));
  const n = {
    graded: cellsAll.filter((c) => c.status === "graded").length,
    pending: cellsAll.filter((c) => c.pending).length,
    override: cellsAll.filter((c) => c.source === "override").length,
    errors: cellsAll.filter((c) => c.status !== "graded").length,
  };
  const totals = rows.filter((r) => r.complete).map((r) => r.total);
  const avg = totals.length ? totals.reduce((a, b) => a + b, 0) / totals.length : null;
  const hasGs = rows.some((r) => Object.values(r.cells).some((c) => c.gs != null));
  const running = runningJob();
  const stats = h("div", { class: "stats" },
    h("div", { class: "stat" }, h("div", { class: "v" }, `${rows.length}`), h("div", { class: "l" }, `submissions graded${G.ungraded.length ? ` · ${G.ungraded.length} not yet` : ""}`)),
    h("div", { class: `stat ${n.pending ? "warn" : "ok"}` }, h("div", { class: "v" }, n.pending), h("div", { class: "l" }, "grades to review")),
    h("div", { class: "stat ovr" }, h("div", { class: "v" }, n.override), h("div", { class: "l" }, "changed by you")),
    n.errors ? h("div", { class: "stat bad" }, h("div", { class: "v" }, n.errors), h("div", { class: "l" }, "failed (regrade them)")) : null,
    h("div", { class: "stat" }, h("div", { class: "v" }, avg == null ? "–" : `${pts(avg)}`), h("div", { class: "l" }, `average of ${pts(G.total_points)}`)),
    h("div", { class: "stat" }, h("div", { class: "v" }, money(G.cost)), h("div", { class: "l" }, "API cost so far")));
  const comp = G.comparison && G.comparison.total ? h("details", { class: "card", style: "margin-bottom:14px" },
    h("summary", { class: "card-head", style: "cursor:pointer" }, h("h2", {}, "Agreement with the scores already on Gradescope"), grow(),
      h("span", { class: "muted small" }, `totals identical ${G.comparison.total.exact}/${G.comparison.total.n} · mean difference ${pts(G.comparison.total.mae)} pts`)),
    h("div", { class: "card-body" }, h("table", { class: "tbl" },
      h("thead", {}, h("tr", {}, h("th", {}, "Question"), h("th", { class: "num" }, "Compared"), h("th", { class: "num" }, "Identical"), h("th", { class: "num" }, "Mean |difference|"), h("th", { class: "num" }, "Bias (AutoGrader − Gradescope)"))),
      h("tbody", {}, Object.entries(G.comparison.questions).filter(([, s]) => s).map(([qid, s]) => h("tr", {},
        h("td", {}, `Q${qid}`), h("td", { class: "num" }, s.n), h("td", { class: "num" }, s.exact), h("td", { class: "num" }, pts(s.mae)), h("td", { class: "num" }, (s.bias > 0 ? "+" : "") + pts(s.bias)))))))) : null;
  const filters = [["all", "All"], ["review", `To review (${rows.filter((r) => rowMatches(r, "review")).length})`], ["override", "Changed by you"], ["errors", "Failed"]];
  const search = h("input", { type: "text", placeholder: "Search students", value: S.review.search, style: "max-width:220px" });
  const gridHost = h("div", {});
  search.addEventListener("input", () => { S.review.search = search.value; drawGrid(gridHost); });
  const toolbar = h("div", { class: "row", style: "margin-bottom:10px" },
    h("div", { class: "seg" }, filters.map(([k, label]) => h("button", {
      type: "button", class: S.review.filter === k ? "on" : "",
      onclick: () => { S.review.filter = k; drawReview(host); },
    }, label))),
    search, grow(),
    n.pending ? h("button", { class: "btn small", type: "button", onclick: () => nextPending(null) }, "Review next flagged →") : null,
    h("button", {
      class: "btn small", type: "button",
      onclick: (e) => withBusy(e.currentTarget, async () => {
        const r = await POST(P("/report"), { open: true });
        toast(`Wrote ${r.html.split("/").pop()} and ${r.csv.split("/").pop()} in results/.`, "ok");
      }),
    }, "Open report"),
    h("button", {
      class: "btn small", type: "button",
      onclick: (e) => withBusy(e.currentTarget, async () => { await POST(P("/report"), {}); await reveal("csv"); }),
    }, "Export CSV"));
  host.replaceChildren(...kids(
    running && running.data.kind === "grade" ? h("div", { class: "notice info small", style: "margin-bottom:12px" }, "Grading is running; this table refreshes as grades arrive. ", h("a", { href: `#/p/${S.pid}/grade` }, "See progress →")) : null,
    stats, comp, toolbar, gridHost,
    h("div", { class: "legend", style: "margin-top:10px" },
      h("span", { class: "l-pending" }, "needs your review"), h("span", { class: "l-error" }, "failed"),
      h("span", { class: "l-ovr" }, "changed by you"), h("span", { class: "l-full" }, "full marks"),
      hasGs ? h("span", {}, "small grey number = score already on Gradescope (red when different)") : null),
    G.ungraded.length ? h("p", { class: "faint small" }, `Not graded yet: ${G.ungraded.map((u) => u.name).join(", ")}`) : null));
  drawGrid(gridHost);
}
function drawGrid(gridHost) {
  const G = S.grades;
  const rows = visibleRows();
  const hasGs = G.rows.some((r) => r.gs_total != null);
  const open = S.review.open;
  if (!rows.length) {
    gridHost.replaceChildren(h("div", { class: "empty" }, G.rows.length ? "No students match." : "No grades yet. Grade on the Grade tab."));
    return;
  }
  gridHost.replaceChildren(h("div", { class: "grid-wrap" }, h("table", { class: "ggrid" },
    h("thead", {}, h("tr", {},
      h("th", { class: "name" }, "Student"),
      G.questions.map((q) => h("th", { title: q.title }, `Q${q.id}`, h("span", { class: "pts" }, `${pts(q.points)} pts`))),
      h("th", {}, "Total", h("span", { class: "pts" }, `${pts(G.total_points)}`)),
      hasGs ? h("th", {}, "On Gradescope") : null)),
    h("tbody", {}, rows.map((r) => h("tr", {},
      h("td", { class: "name" }, h("div", { class: "n", title: r.name }, r.name),
        h("div", { class: "m" }, [r.sections.join(","), r.late_hours > 0 ? `${r.late_hours.toFixed(1)} h late` : ""].filter(Boolean).join(" · "))),
      G.questions.map((q) => {
        const c = r.cells[q.id];
        if (!c) return h("td", {}, h("div", { class: "cell none" }, "–"));
        const cls = ["cell"];
        if (c.status !== "graded") cls.push("error");
        else if (c.pending) cls.push("pending");
        if (c.source === "override") cls.push("override");
        if (c.status === "graded" && c.score >= q.points - 1e-9) cls.push("full");
        if (open && open.sid === r.id && open.qid === q.id) cls.push("sel");
        const diff = c.gs != null && c.score != null && Math.abs(c.gs - c.score) > 1e-6;
        return h("td", {}, h("button", {
          class: cls.join(" "), type: "button", "data-sid": r.id, "data-qid": q.id,
          title: c.status !== "graded" ? `Failed: ${c.reason}` : c.pending ? `Needs review: ${c.reason}` : c.source === "override" ? "Changed by you" : "",
          onclick: () => openDetail(r.id, q.id),
        }, h("span", { class: "sc" }, c.status === "graded" ? pts(c.score) : "!"),
        c.gs != null ? h("span", { class: `sub${diff ? " diff" : ""}` }, `GS ${pts(c.gs)}`) : null));
      }),
      h("td", { class: "tot" }, r.total == null ? "–" : pts(r.total), r.complete ? "" : h("span", { class: "faint", title: "not every question graded" }, " *")),
      hasGs ? h("td", { class: "gs" }, r.gs_total == null ? "" : pts(r.gs_total)) : null))))));
}

// ---------------------------------------------------------------------- grade detail drawer
function closeDrawer() {
  const d = $(".drawer");
  if (d) d.remove();
  const b = $(".drawer-back");
  if (b) b.remove();
  document.removeEventListener("keydown", drawerKeys, true);
  if (S.review.open) {
    S.review.open = null;
    $$(".cell.sel").forEach((c) => c.classList.remove("sel"));
  }
}
function computeScore(q, applied, adj) {
  const total = q.items.filter((i) => applied.has(i.id)).reduce((s, i) => s + i.weight, 0);
  const raw = (q.scoring === "negative" ? q.points - total : total) + adj;
  return Math.round(Math.min(Math.max(raw, 0), q.points) * 10000) / 10000;
}
const isCorrectMarker = (i) => Math.abs(i.weight) < 1e-9 && ["correct", "fullcredit", "allcorrect"].includes(i.description.toLowerCase().replace(/[^a-z]/g, ""));
function orderedCells() {
  const out = [];
  for (const r of visibleRows()) for (const q of S.grades.questions) if (r.cells[q.id]) out.push({ sid: r.id, qid: q.id, c: r.cells[q.id] });
  return out;
}
function nextPending(from) {
  const all = S.grades.rows.flatMap((r) => S.grades.questions.filter((q) => r.cells[q.id]).map((q) => ({ sid: r.id, qid: q.id, c: r.cells[q.id] })));
  let i = from ? all.findIndex((x) => x.sid === from.sid && x.qid === from.qid) : -1;
  for (let k = 1; k <= all.length; k++) {
    const x = all[(i + k) % all.length];
    if (x.c.pending && !(from && x.sid === from.sid && x.qid === from.qid)) return openDetail(x.sid, x.qid);
  }
  toast("Nothing else needs review.", "ok");
  return null;
}
function step(dir) {
  // same question, next/previous student in the current list
  const o = S.review.open;
  if (!o) return;
  const rows = visibleRows().filter((r) => r.cells[o.qid]);
  const i = rows.findIndex((r) => r.id === o.sid);
  const j = i + dir;
  if (j >= 0 && j < rows.length) openDetail(rows[j].id, o.qid);
}
function drawerKeys(e) {
  if ($(".modal-back") || $(".lightbox")) return;
  const typing = /INPUT|TEXTAREA|SELECT/.test(document.activeElement && document.activeElement.tagName);
  if (e.key === "Escape") { e.preventDefault(); closeDrawer(); return; }
  if (typing) {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") { e.preventDefault(); const b = $("#dr-save"); if (b && !b.disabled) b.click(); }
    return;
  }
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.key === "j" || e.key === "ArrowDown") { e.preventDefault(); step(1); }
  else if (e.key === "k" || e.key === "ArrowUp") { e.preventDefault(); step(-1); }
  else if (e.key === "n") { e.preventDefault(); nextPending(S.review.open); }
  else if (e.key === "a") { const b = $("#dr-accept"); if (b && !b.disabled) { e.preventDefault(); b.click(); } }
}
async function openDetail(sid, qid) {
  S.review.open = { sid, qid };
  $$(".cell.sel").forEach((c) => c.classList.remove("sel"));
  const cellBtn = $(`.cell[data-sid="${sid}"][data-qid="${CSS.escape(qid)}"]`);
  if (cellBtn) { cellBtn.classList.add("sel"); cellBtn.scrollIntoView({ block: "nearest", inline: "nearest" }); }
  let drawer = $(".drawer");
  if (!drawer) {
    const back = h("div", { class: "drawer-back", onclick: closeDrawer });
    drawer = h("div", { class: "drawer", role: "dialog", "aria-label": "Grade details" });
    document.body.append(back, drawer);
    document.addEventListener("keydown", drawerKeys, true);
  }
  drawer.replaceChildren(h("div", { class: "drawer-head" }, h("h2", {}, "Loading…"), grow(), h("button", { class: "icon-btn", type: "button", onclick: closeDrawer }, "×")),
    h("div", { class: "empty" }, "Loading the pages…"));
  let d;
  try {
    d = await GET(P(`/grades/${encodeURIComponent(sid)}/${encodeURIComponent(qid)}`));
  } catch (e) {
    drawer.replaceChildren(h("div", { class: "drawer-head" }, h("h2", {}, "Error"), grow(), h("button", { class: "icon-btn", type: "button", onclick: closeDrawer }, "×")), h("div", { style: "padding:16px" }, errorBox(e)));
    return;
  }
  if (!S.review.open || S.review.open.sid !== sid || S.review.open.qid !== qid) return; // user moved on
  drawDetail(drawer, d);
}
function drawDetail(drawer, d) {
  const q = d.question;
  const raw = d.raw || {};
  const who = aiOf(raw.model); // the AI that made this grade
  const ov = raw.override;
  const graded = raw.status === "graded";
  const init = {
    items: new Set(ov ? ov.applied_item_ids ?? raw.applied_item_ids ?? [] : raw.applied_item_ids || []),
    adj: Number((ov ? ov.point_adjustment ?? raw.point_adjustment : raw.point_adjustment) || 0),
    comment: (ov ? ov.comment ?? raw.comment : raw.comment) || "",
  };
  const F = { items: new Set(init.items), adj: init.adj, comment: init.comment };
  const aiItems = new Set(raw.applied_item_ids || []);
  const late = Number(raw.late_adjustment || 0);
  const dirty = () => F.adj !== init.adj || F.comment !== init.comment || F.items.size !== init.items.size || [...F.items].some((i) => !init.items.has(i));

  // ---- pages
  const used = d.pages.filter((p) => p.used);
  const others = d.pages.filter((p) => !p.used);
  let showAll = used.length === 0;
  const pagesEl = h("div", { class: "pages" });
  const drawPages = () => {
    const list = showAll ? d.pages : used;
    pagesEl.replaceChildren(...kids(
      d.pages.length ? h("div", { class: "row small muted", style: "width:100%;max-width:900px" },
        used.length ? `Pages ${who} read for Q${q.id}: ${used.map((p) => p.number).join(", ")}` : "No pages were matched to this question.",
        grow(),
        others.length ? h("button", { class: "btn small", type: "button", onclick: () => { showAll = !showAll; drawPages(); } }, showAll ? "Only those pages" : `Show all ${d.pages.length} pages`) : null)
        : h("div", { class: "empty" }, "No pages (the PDF is missing from the export)."),
      list.map((p) => h("div", { class: `page${p.used ? "" : " unused"}` },
        h("div", { class: "ph" }, `Page ${p.number}`,
          p.tags && p.tags.length ? chip(`tagged ${p.tags.join(", ")}`) : p.auto_tags && p.auto_tags.length ? chip(`found ${p.auto_tags.join(", ")}`, "accent") : null,
          p.used ? chip(`sent to ${who}`, "ok") : null),
        h("img", { src: `${p.url}?t=${encodeURIComponent(TOKEN)}`, loading: "lazy", alt: `Page ${p.number}`, onclick: (e) => lightbox(e.currentTarget.src) })))));
  };
  drawPages();

  // ---- form
  const scoreEl = h("div", { class: "score-big" });
  const scoreNote = h("div", { class: "small muted" });
  const saveBtn = h("button", { class: "btn primary", type: "button", id: "dr-save" }, "Save my grade");
  const update = () => {
    const sc = computeScore(q, F.items, F.adj + late);
    scoreEl.replaceChildren(pts(sc), h("span", { class: "of" }, ` / ${pts(q.points)}`));
    const isDirty = dirty();
    scoreNote.textContent = isDirty ? "Edited, not saved yet" : ov ? `Your grade (saved ${when(ov.at)}${ov.by ? ` by ${ov.by}` : ""})` : graded ? `${who}'s grade` : "Not graded";
    saveBtn.disabled = !isDirty;
    const acc = $("#dr-accept");
    if (acc) acc.disabled = isDirty;
    $$(".item", drawer).forEach((el) => el.classList.toggle("on", F.items.has(el.dataset.id)));
  };
  const items = h("div", { class: "items" }, q.items.map((it) => {
    const cb = h("input", { type: "checkbox", checked: F.items.has(it.id) });
    const neg = q.scoring === "negative" ? it.weight > 0 : it.weight < 0;
    const el = h("label", { class: "item", "data-id": it.id },
      cb, h("span", { class: `w ${Math.abs(it.weight) < 1e-9 ? "" : neg ? "neg" : "pos"}` }, it.signed),
      h("span", {}, h("div", { class: "d" }, it.description), h("div", { class: "id" }, `[${it.id}]${aiItems.has(it.id) ? ` · chosen by ${who}` : ""}`)));
    cb.addEventListener("change", () => {
      if (cb.checked) {
        F.items.add(it.id);
        if (isCorrectMarker(it)) q.items.forEach((o) => { if (o.id !== it.id && Math.abs(o.weight) > 1e-9) F.items.delete(o.id); });
        else q.items.forEach((o) => { if (isCorrectMarker(o)) F.items.delete(o.id); });
      } else F.items.delete(it.id);
      $$(".item input", drawer).forEach((x) => { x.checked = F.items.has(x.closest(".item").dataset.id); });
      update();
    });
    return el;
  }));
  const adjInput = h("input", { type: "number", step: "0.5", value: String(F.adj), style: "width:110px" });
  adjInput.addEventListener("input", () => { F.adj = Number(adjInput.value) || 0; update(); });
  const comment = h("textarea", { rows: 4, placeholder: "Comment the student will see on Gradescope" });
  comment.value = F.comment;
  comment.addEventListener("input", () => { F.comment = comment.value; update(); });

  saveBtn.addEventListener("click", () => withBusy(saveBtn, async () => {
    const nd = await POST(P(`/grades/${encodeURIComponent(d.submission_id)}/${encodeURIComponent(q.id)}/override`),
      { applied_item_ids: [...F.items], point_adjustment: F.adj, comment: F.comment, by: S.state.user });
    toast("Saved your grade.", "ok", 2000);
    drawDetail(drawer, nd);
    await afterEdit();
  }));
  const acceptBtn = graded && d.pending && !ov ? h("button", {
    class: "btn ok", type: "button", id: "dr-accept", title: "Keyboard: a",
    onclick: (e) => withBusy(e.currentTarget, async () => {
      const nd = await POST(P(`/grades/${encodeURIComponent(d.submission_id)}/${encodeURIComponent(q.id)}/accept`));
      await afterEdit();
      drawDetail(drawer, nd);
      toast("Accepted. Press n for the next flagged grade.", "ok", 2500);
    }),
  }, `Accept ${who}'s grade`) : null;
  const revertBtn = ov ? h("button", {
    class: "btn", type: "button",
    onclick: (e) => withBusy(e.currentTarget, async () => {
      if (!(await confirmBox(`Go back to ${who}'s grade?`, "Your rubric choices, adjustment and comment for this question are removed (a copy is kept in grades.json).", `Use ${who}'s grade`))) return;
      const nd = await POST(P(`/grades/${encodeURIComponent(d.submission_id)}/${encodeURIComponent(q.id)}/clear-override`));
      await afterEdit();
      drawDetail(drawer, nd);
    }),
  }, `Use ${who}'s grade`) : null;
  const regradeBtn = h("button", {
    class: "btn", type: "button", disabled: !!runningJob() || !keyFor().set,
    onclick: (e) => withBusy(e.currentTarget, async () => {
      if (!(await confirmBox(`Regrade with ${AI()}?`, `${AI()} grades Q${q.id} for ${d.student} again (one API request, usually a few cents to ~$0.30).${ov ? " Your saved grade stays in place until you choose the AI's grade." : ""}`, "Regrade"))) return;
      const r = await POST(P(`/grades/${encodeURIComponent(d.submission_id)}/${encodeURIComponent(q.id)}/regrade`));
      trackJob(r.job);
      jobHost.replaceChildren(jobPanel(JOBS[r.job.id]));
    }),
  }, `Regrade with ${AI()}`);
  const jobHost = h("div", {});

  const status = !raw.status
    ? h("div", { class: "notice small" }, "Not graded yet.")
    : !graded
      ? h("div", { class: "notice bad small" }, h("b", {}, "Grading failed: "), raw.error || raw.review_reason || "")
      : ov
        ? h("div", { class: "notice small", style: "background:var(--ovr-weak)" }, h("b", {}, "You changed this grade."), ` ${who} gave ${pts(raw.score)}.`)
        : d.pending
          ? h("div", { class: "notice warn small" }, h("b", {}, "Needs your review: "), raw.review_reason || "flagged")
          : raw.reviewed
            ? h("div", { class: "notice ok small" }, "Reviewed and accepted.")
            : null;

  const ev = raw.evidence || [];
  const form = h("div", { class: "gform" },
    h("div", { class: "row", style: "align-items:flex-end;flex-wrap:nowrap" }, h("div", { style: "min-width:0" }, scoreEl, scoreNote), grow(),
      d.existing_gs != null ? h("div", { class: "small muted", style: "text-align:right" }, "On Gradescope now", h("div", { style: "font-size:18px;font-weight:700;color:var(--text)" }, pts(d.existing_gs))) : null),
    h("div", { style: "margin:10px 0" }, status),
    h("h3", { style: "margin-top:12px" }, `Rubric (${q.scoring} scoring)`),
    items,
    h("div", { class: "row" },
      h("label", { class: "field" }, h("span", {}, "Point adjustment"), adjInput),
      late ? h("div", { class: "small", style: "align-self:flex-end;padding-bottom:7px" }, chip(`late ${pts(late)}`, "warn"), " ", h("span", { class: "muted" }, raw.late_comment || "")) : null),
    raw.adjustment_reason ? h("div", { class: "small muted", style: "margin-top:4px" }, `${who}'s reason for its adjustment: ${raw.adjustment_reason}`) : null,
    h("label", { class: "field", style: "margin-top:10px" }, h("span", {}, "Comment to the student"), comment),
    h("div", { class: "actions-bar" }, acceptBtn, saveBtn, revertBtn, grow(), regradeBtn),
    jobHost,
    ev.length ? h("div", { style: "margin-top:16px" }, h("h3", {}, `What ${who} saw`), h("ul", { class: "evidence" }, ev.map((x) => h("li", {}, h("b", {}, `p. ${x.page}`), x.note)))) : null,
    graded ? h("div", { class: "kv", style: "margin-top:14px" },
      h("span", { class: "k" }, "Confidence"), h("span", {}, raw.confidence != null ? `${Math.round(raw.confidence * 100)}%` : "–"),
      h("span", { class: "k" }, "Answer found"), h("span", {}, raw.answer_found === false ? "no" : "yes"),
      h("span", { class: "k" }, "Pages sent"), h("span", {}, `${(raw.pages_used || []).join(", ") || "–"} (${raw.page_scope || ""})`),
      h("span", { class: "k" }, "Model"), h("span", {}, raw.model || "–"),
      h("span", { class: "k" }, "Graded"), h("span", {}, when(raw.graded_at))) : null,
    q.notes ? h("details", { class: "help", style: "margin-top:14px" }, h("summary", {}, "Rubric notes for this question"), h("pre", {}, q.notes)) : null,
    h("p", { class: "faint small", style: "margin-top:16px" }, h("span", { class: "kbd" }, "j"), " / ", h("span", { class: "kbd" }, "k"), " next / previous student · ",
      h("span", { class: "kbd" }, "n"), " next flagged · ", h("span", { class: "kbd" }, "a"), " accept · ", h("span", { class: "kbd" }, "⌘↵"), " save · ", h("span", { class: "kbd" }, "Esc"), " close"));

  const cells = orderedCells().filter((x) => x.qid === q.id);
  const idx = cells.findIndex((x) => x.sid === d.submission_id);
  drawer.replaceChildren(
    h("div", { class: "drawer-head" },
      h("div", {}, h("h2", {}, `${d.student} — Q${q.id}: ${q.title}`),
        h("div", { class: "small muted" }, [d.emails.join(", "), d.sections.length ? `section ${d.sections.join(",")}` : "", d.late_hours > 0 ? `${d.late_hours.toFixed(1)} h late` : ""].filter(Boolean).join(" · "))),
      grow(),
      h("button", { class: "btn small", type: "button", disabled: idx <= 0, onclick: () => step(-1), title: "k" }, "↑ Previous"),
      h("button", { class: "btn small", type: "button", disabled: idx < 0 || idx >= cells.length - 1, onclick: () => step(1), title: "j" }, "Next ↓"),
      h("button", { class: "btn small", type: "button", onclick: () => nextPending(S.review.open), title: "n" }, "Next flagged →"),
      h("button", { class: "icon-btn", type: "button", onclick: closeDrawer, "aria-label": "Close" }, "×")),
    h("div", { class: "drawer-body" }, pagesEl, form));
  update();
}
async function afterEdit() {
  await reloadGrades();
  if (S.review.open) {
    const c = $(`.cell[data-sid="${S.review.open.sid}"][data-qid="${CSS.escape(S.review.open.qid)}"]`);
    if (c) c.classList.add("sel");
  }
  S.ov = await GET(P());
  renderTabsOnly();
  refreshState().catch(() => {});
}
function lightbox(src) {
  const lb = h("div", { class: "lightbox", onclick: (e) => { if (e.target === lb) lb.remove(); } });
  const img = h("img", { src, alt: "", onclick: () => lb.classList.toggle("full") });
  lb.append(img);
  const onKey = (e) => { if (e.key === "Escape") { e.stopPropagation(); lb.remove(); document.removeEventListener("keydown", onKey, true); } };
  document.addEventListener("keydown", onKey, true);
  document.body.append(lb);
}

// --------------------------------------------------------------------------------- upload
function accountCard() {
  const gs = S.gs;
  const email = h("input", { type: "email", placeholder: "you@school.edu", autocomplete: "username" });
  const password = h("input", { type: "password", placeholder: "Gradescope password", autocomplete: "current-password" });
  const login = (btn) => withBusy(btn, async () => {
    S.gs = { ...(await POST("/api/gradescope/login", { email: email.value, password: password.value, project: S.pid })), has_saved_session: true };
    password.value = "";
    renderTopbar();
    toast(S.gs.logged_in ? "Logged in to Gradescope." : "Login finished but Gradescope shows no session.", S.gs.logged_in ? "ok" : "bad");
    $("#gs-account").replaceWith(accountCard());
  });
  password.addEventListener("keydown", (e) => { if (e.key === "Enter") login(null); });
  const bj = lastJob("gs-login", "global");
  return h("div", { class: "card", id: "gs-account" },
    h("div", { class: "card-head" }, h("h2", {}, "Gradescope account"), grow(),
      gs == null ? chip("checking…") : gs.logged_in ? chip("logged in", "ok") : chip("not logged in", "warn")),
    h("div", { class: "card-body stack" },
      gs && gs.logged_in
        ? h("div", { class: "row" }, h("span", { class: "muted small" }, "AutoGrader uses your Gradescope session to read rubrics and write grades. Only the session cookie is kept (in ~/.autograder, readable only by you)."), grow(),
          h("button", { class: "btn small", type: "button", onclick: (e) => withBusy(e.currentTarget, async () => { S.gs = await POST("/api/gradescope/logout"); renderTopbar(); $("#gs-account").replaceWith(accountCard()); }) }, "Log out"))
        : h("div", { class: "stack" },
          h("div", { class: "grid2" }, field("Email", email), field("Password", password)),
          h("div", { class: "row" },
            h("button", { class: "btn primary", type: "button", onclick: (e) => login(e.currentTarget) }, "Log in"),
            h("span", { class: "muted small" }, "or"),
            h("button", {
              class: "btn", type: "button",
              onclick: (e) => withBusy(e.currentTarget, async () => {
                const r = await POST("/api/gradescope/login-browser", { project: S.pid });
                trackJob(r.job, async (jd) => { if (jd.result && jd.result.logged_in) { await refreshGs(); } });
                $("#gs-account").replaceWith(accountCard());
              }),
            }, "Log in with a browser window (school SSO)")),
          h("p", { class: "faint small", style: "margin:0" }, "Your password is sent only to Gradescope and is never saved. The browser option needs Playwright: pip install playwright && python -m playwright install chromium."),
          jobPanel(bj))));
}
async function renderUpload(root) {
  if (S.gs == null) refreshGs();
  const ov = S.ov;
  const cfg = ov.config.gradescope;
  if (!S.roster) {
    try { S.roster = await GET(P("/roster")); } catch { /* shown below */ }
  }
  if (S.roster) initSelection();

  // course
  const courseId = h("input", { type: "text", inputmode: "numeric", value: cfg.course_id ?? "", placeholder: "e.g. 123456", style: "max-width:180px" });
  const courseCard = h("div", { class: "card" },
    h("div", { class: "card-head" }, h("h2", {}, "Course"), grow(), cfg.course_id ? chip(`course ${cfg.course_id}`, "ok") : chip("course ID needed", "warn")),
    h("div", { class: "card-body stack" },
      h("div", { class: "row", style: "align-items:flex-end" },
        field("Gradescope course ID", courseId), h("button", {
          class: "btn", type: "button", style: "margin-bottom:0",
          onclick: (e) => withBusy(e.currentTarget, async () => {
            const v = courseId.value.trim();
            if (v && !/^\d+$/.test(v)) throw new Error("The course ID is the number in the course's address, e.g. 123456.");
            const c = structuredClone(ov.config);
            c.gradescope.course_id = v ? Number(v) : null;
            await PUT(P("/config"), { config: c });
            S.ov = await GET(P());
            toast("Saved.", "ok", 2000);
            await renderMain();
          }),
        }, "Save"),
        h("div", { class: "small muted" }, `Assignment ID: ${cfg.assignment_id ?? "unknown (set it in Settings)"}`)),
      h("p", { class: "faint small", style: "margin:0" }, "Open the course on Gradescope; its address is gradescope.com/courses/123456. The number is the course ID.")));

  // upload plan
  const o = S.upload.opts;
  if (o.upload_comments == null) o.upload_comments = cfg.upload_comments !== false;
  const opt = (key, label, hint) => h("label", { class: "check", title: hint || "" }, h("input", { type: "checkbox", checked: o[key], onchange: (e) => { o[key] = e.target.checked; S.upload.plan = null; drawPlan(); } }), label);
  const planHost = h("div", {});
  const jobHost = h("div", {});
  const sb = S.roster ? selectionBody() : null;
  const selSummary = S.roster ? (() => {
    const secs = [...S.sel.sections].map((s) => (s === "(none)" ? "no section" : s));
    const allQ = S.roster.questions.every((q) => S.sel.questions.has(q.id));
    return `${plural(sb.count, "student")} (sections ${secs.join(", ") || "none"}) · ${allQ ? "all questions" : [...S.sel.questions].map((q) => `Q${q}`).join(", ")}`;
  })() : "";
  const previewBtn = h("button", {
    class: "btn primary", type: "button", disabled: !ov.grades.graded || !!runningJob(),
    onclick: (e) => withBusy(e.currentTarget, async () => {
      if (!S.gs || !S.gs.logged_in) throw new Error("Log in to Gradescope first.");
      const body = { ...selectionBody().body, overwrite: o.overwrite, include_flagged: !o.skip_flagged,
        adjustment_only: o.adjustment_only, upload_comments: o.upload_comments };
      const r = await POST(P("/upload/plan"), body);
      S.upload.plan = null;
      trackJob(r.job, (jd) => { if (jd.status === "done") S.upload.plan = jd.result; });
      drawPlan();
    }),
  }, "Preview upload");
  function drawPlan() {
    const pj = lastJob("upload-plan");
    const uj = lastJob("upload");
    const plan = S.upload.plan;
    jobHost.replaceChildren(...[uj && uj.data.status === "running" ? jobPanel(uj) : null, pj && !plan ? jobPanel(pj) : null, uj && uj.data.status !== "running" ? jobPanel(uj) : null].filter(Boolean));
    if (!plan) { planHost.replaceChildren(); return; }
    const c = plan.counts;
    const writeBtn = h("button", {
      class: "btn danger", type: "button", disabled: !c.write || !!runningJob(),
      onclick: (e) => withBusy(e.currentTarget, async () => {
        const ok = await confirmBox(`Write ${plural(c.write, "grade")} to Gradescope?`,
          h("div", {}, h("p", {}, `This changes ${plural(c.write, "question grade")} on Gradescope for course ${cfg.course_id}. Each one is read back to check it. ${plan.rows.some((r) => r.action === "write" && r.comment_posted === false) ? "Comments are not posted." : "Comments to students are posted too."}`),
            h("p", { class: "muted small" }, "If this assignment's grades are not published on Gradescope yet, students see nothing until you publish them; if they are, students see the changes right away. A log of every write is kept in gradescope/upload_journal.jsonl.")),
          `Write ${c.write}`, "danger");
        if (!ok) return;
        const r = await POST(P("/upload/commit"), { plan_id: plan.plan_id });
        trackJob(r.job);
        S.upload.plan = null;
        drawPlan();
      }),
    }, `Write ${plural(c.write, "grade")} to Gradescope`);
    const order = { error: 0, write: 1, skip: 2 };
    const rows = [...plan.rows].sort((a, b) => order[a.action] - order[b.action] || a.student.localeCompare(b.student));
    planHost.replaceChildren(h("div", { style: "margin-top:14px" },
      h("div", { class: "row", style: "margin-bottom:8px" }, chip(`${c.write} to write`, "accent"), chip(`${c.skip} skipped`), c.error ? chip(`${c.error} problems`, "bad") : null, grow(), writeBtn),
      c.error ? h("div", { class: "notice bad small", style: "margin-bottom:8px" }, "Rows marked “problem” are not written. Their notes say why (often a rubric item that does not exist on Gradescope yet: use “Rubric items” below).") : null,
      h("div", { class: "tbl-wrap" }, h("table", { class: "tbl" },
        h("thead", {}, h("tr", {}, h("th", {}, ""), h("th", {}, "Student"), h("th", {}, "Q"), h("th", { class: "num" }, "AutoGrader"), h("th", { class: "num" }, "Gradescope now"), h("th", {}, "Note"))),
        h("tbody", {}, rows.map((r) => h("tr", { class: r.action === "skip" ? "dim" : "" },
          h("td", {}, r.action === "write" ? chip("write", "accent") : r.action === "error" ? chip("problem", "bad") : chip("skip")),
          h("td", {}, r.student), h("td", {}, `Q${r.question_id}`),
          h("td", { class: "num" }, r.score == null ? "" : pts(r.score)),
          h("td", { class: "num" }, r.previous_gs_score == null ? "" : pts(r.previous_gs_score)),
          h("td", { class: "small muted" }, r.reason || (r.comment_posted === false ? "comment not posted" : r.comments ? `comment: ${r.comments.slice(0, 80)}${r.comments.length > 80 ? "…" : ""}` : "")))))))));
  }
  const uploadCard = h("div", { class: "card" },
    h("div", { class: "card-head" }, h("h2", {}, "2 · Upload grades")),
    h("div", { class: "card-body stack" },
      !ov.grades.graded ? h("div", { class: "notice small" }, "No grades yet.") : null,
      gradescopePointsNotice(ov.points, h("span", {}, " ", h("a", { href: `#/p/${S.pid}/materials` }, "Points on the Materials tab →"))),
      ov.grades.pending ? h("div", { class: "notice small" }, `${plural(ov.grades.pending, "grade")} ${ov.grades.pending === 1 ? "is" : "are"} flagged for review. Reviewing is optional: they are uploaded as they are unless you tick “Skip grades flagged for review”. `, h("a", { href: `#/p/${S.pid}/review` }, "Look at them →")) : null,
      S.roster ? h("div", { class: "small" }, h("span", { class: "muted" }, "Selection: "), selSummary, " · ", h("a", { href: `#/p/${S.pid}/grade` }, "change on the Grade tab")) : null,
      h("div", { class: "col", style: "gap:6px" },
        opt("upload_comments", "Post comments to students", "The comment for each question (the AI's or yours) plus any late-penalty note. Off: only rubric items and points are written, and comments already on Gradescope stay as they are."),
        opt("overwrite", "Replace grades that already exist on Gradescope", "Without this, questions already graded on Gradescope are skipped."),
        opt("skip_flagged", "Skip grades flagged for review (upload them after you look at them)"),
        opt("adjustment_only", "Use point adjustments instead of rubric items", "For questions whose Gradescope rubric differs from rubric.md. With comments on, the applied rubric items are listed in the comment.")),
      h("div", { class: "row" }, previewBtn, h("span", { class: "muted small" }, "Reads Gradescope and shows exactly what would change. Nothing is written yet.")),
      jobHost, planHost));
  drawPlan();

  // rubric items
  const rubHost = h("div", {});
  const rj = () => lastJob("push-rubric");
  const drawRub = () => rubHost.replaceChildren(jobPanel(rj()) || "");
  const rubricCard = h("div", { class: "card" },
    h("div", { class: "card-head" }, h("h2", {}, "1 · Rubric items on Gradescope")),
    h("div", { class: "card-body stack" },
      h("p", { class: "muted small", style: "margin:0" }, "Do this before uploading. Grades are written by ticking Gradescope rubric items, so every item in rubric.md must exist there with the same description and points. ",
        h("b", {}, "Create missing items"), " adds the ones Gradescope does not have (existing items are never changed); ", h("b", {}, "Compare rubric"), " only lists the differences."),
      h("div", { class: "row" },
        h("button", {
          class: "btn", type: "button",
          onclick: (e) => withBusy(e.currentTarget, async () => {
            if (!S.gs || !S.gs.logged_in) throw new Error("Log in to Gradescope first.");
            const r = await POST(P("/push-rubric"), { commit: false });
            trackJob(r.job, drawRub);
            drawRub();
          }),
        }, "Compare rubric"),
        h("button", {
          class: "btn primary", type: "button",
          onclick: (e) => withBusy(e.currentTarget, async () => {
            if (!S.gs || !S.gs.logged_in) throw new Error("Log in to Gradescope first.");
            if (!(await confirmBox("Create missing rubric items?", "AutoGrader adds the rubric.md items that Gradescope does not have yet. Existing items are never changed or deleted.", "Create items"))) return;
            const r = await POST(P("/push-rubric"), { commit: true });
            trackJob(r.job, drawRub);
            drawRub();
          }),
        }, "Create missing items")),
      rubHost));
  drawRub();
  root.append(accountCard(), courseCard, rubricCard, uploadCard);
}

// ------------------------------------------------------------------------------- settings
function renderSettings(root) {
  const C = structuredClone(S.ov.config);
  const bind = (obj, key, type = "text") => {
    const set = (v) => {
      if (type === "number") obj[key] = v === "" ? null : Number(v);
      else if (type === "int") obj[key] = v === "" ? null : parseInt(v, 10);
      else obj[key] = v === "" && obj[key] == null ? null : v;
    };
    return h("input", { type: type === "text" ? "text" : "number", value: obj[key] ?? "", step: type === "number" ? "any" : "1", oninput: (e) => set(e.target.value.trim()) });
  };
  const select = (obj, key, options) => h("select", { onchange: (e) => { obj[key] = e.target.value; } },
    options.map(([v, l]) => h("option", { value: v, selected: obj[key] === v }, l)));
  const check = (obj, key, label) => h("label", { class: "check" }, h("input", { type: "checkbox", checked: !!obj[key], onchange: (e) => { obj[key] = e.target.checked; } }), label);
  const path = (obj, key, mode, zip = false) => pathInput({ value: obj[key] || "", mode, zip, onChange: (v) => { obj[key] = v || null; } });
  const efforts = ["low", "medium", "high", "xhigh", "max"].map((x) => [x, x]);

  // questions table
  const qBody = h("tbody", {});
  const drawQ = () => qBody.replaceChildren(...C.questions.map((q, i) => h("tr", {},
    h("td", { style: "width:90px" }, bind(q, "id")), h("td", {}, bind(q, "title")), h("td", { style: "width:110px" }, bind(q, "points", "number")),
    h("td", { style: "width:40px" }, h("button", { class: "icon-btn", type: "button", onclick: () => { C.questions.splice(i, 1); drawQ(); } }, "×")))));
  drawQ();
  // late rules
  const lBody = h("tbody", {});
  const drawL = () => lBody.replaceChildren(...C.late_policy.rules.map((r, i) => {
    const pct = h("input", { type: "number", step: "any", value: String(Math.round(r.penalty_fraction * 10000) / 100), oninput: (e) => { r.penalty_fraction = (Number(e.target.value) || 0) / 100; } });
    return h("tr", {},
      h("td", { style: "width:150px" }, bind(r, "after_hours", "number")), h("td", { style: "width:130px" }, pct), h("td", {}, bind(r, "comment")),
      h("td", { style: "width:40px" }, h("button", { class: "icon-btn", type: "button", onclick: () => { C.late_policy.rules.splice(i, 1); drawL(); } }, "×")));
  }));
  drawL();
  const sectionsInput = h("input", { type: "text", value: (C.grading.sections || []).join(", "), placeholder: "empty = all sections", oninput: (e) => { C.grading.sections = e.target.value.split(",").map((s) => s.trim()).filter(Boolean); } });

  // AI provider + models (grading, and optionally another for writing the materials)
  const providers = S.state.providers || [];
  const pinfo = () => providers.find((x) => x.id === C.grading.provider) || providers[0];
  const gradeHost = h("div", {});
  const prepHost = h("div", {});
  const baseInput = h("input", { type: "text", value: C.grading.base_url || "", spellcheck: "false",
    oninput: (e) => { C.grading.base_url = e.target.value.trim() || null; } });
  const keyLine = h("div", { class: "small" });
  const customProv = h("select", {}, providers.map((x) => h("option", { value: x.id }, x.label)));
  const customId = h("input", { type: "text", spellcheck: "false", placeholder: "model id, e.g. claude-opus-4-8" });
  const customBox = h("div", { class: "row", hidden: true },
    field("Provider", customProv), h("div", { class: "grow" }, field("Model id", customId)),
    h("button", {
      class: "btn small", type: "button", style: "align-self:flex-end",
      onclick: () => {
        const id = customId.value.trim();
        if (!id) return;
        setGrading(customProv.value, id);
        customBox.hidden = true;
      },
    }, "Use it"));
  function setGrading(provider, model) {
    if (provider !== C.grading.provider) {
      C.grading.prepare_model = null;  // the materials model must be from the same provider
      C.grading.base_url = null;
      baseInput.value = "";
    }
    C.grading.provider = provider;
    C.grading.model = model;
    drawProvider();
  }
  function drawProvider() {
    const info = pinfo();
    gradeHost.replaceChildren(modelSelect({
      providers: providers.map((x) => x.id), value: { provider: C.grading.provider, model: C.grading.model },
      onPick: (v) => setGrading(v.provider, v.model),
    }));
    prepHost.replaceChildren(modelSelect({
      providers: [C.grading.provider], value: C.grading.prepare_model ? { provider: C.grading.provider, model: C.grading.prepare_model } : null,
      same: `Same as the grading model (${modelName(C.grading.model)})`,
      onPick: (v) => { C.grading.prepare_model = v ? v.model : null; },
    }));
    baseInput.placeholder = { anthropic: "https://api.anthropic.com", openai: "https://api.openai.com/v1", gemini: "https://generativelanguage.googleapis.com/v1beta", muse: "https://api.meta.ai/v1" }[info.id] || "";
    const k = keyFor(info.id);
    keyLine.replaceChildren(...kids(k.set ? chip(`${info.short} API key ${k.source === "environment" ? `from ${k.env}` : "saved"}`, "ok") : chip(`no ${info.short} API key`, "warn"), " ",
      h("a", { href: "#", onclick: (e) => { e.preventDefault(); settingsModal(); } }, k.set ? "Manage keys" : "Add it in Settings"),
      info.id === "muse" ? h("span", { class: "faint" }, " · The “-contributor” Muse models are not suggested: Meta may train on their inputs, and these are student pages.") : null));
  }
  drawProvider();

  const card = (title, ...body) => h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, title)), h("div", { class: "card-body stack" }, ...body));
  const saveBtn = h("button", {
    class: "btn primary", type: "button",
    onclick: (e) => withBusy(e.currentTarget, async () => {
      for (const q of C.questions) if (!q.id || q.points == null) throw new Error("Every question needs an id and points.");
      if (editorDirty() && S.editor.name === "rubric") throw new Error("Save rubric.md on the Materials tab first: changing points rescales it.");
      const saved = await PUT(P("/config"), { config: C });
      if (saved.points) afterPointsChange(saved.points);
      S.ov = await GET(P());
      S.roster = null;
      S.sel = null;
      await refreshState();
      toast("Settings saved.", "ok");
      await renderMain();
    }),
  }, "Save settings");
  root.append(
    card("Assignment",
      h("div", { class: "grid2" },
        field("Course", bind(C, "course")), field("Assignment", bind(C, "assignment")),
        field("Level", select(C, "level", [["graduate", "Graduate"], ["undergraduate", "Undergraduate"]])),
        field("Rubric scoring", select(C.rubric, "scoring", [["negative", "Negative (deduct from full marks)"], ["positive", "Positive (earn points)"]])))),
    card("Gradescope exports",
      field("Grades CSV (Download Grades)", path(C.gradescope, "scores_csv", "file")),
      field("Submissions (Export Submissions folder)", path(C.gradescope, "submissions_dir", "folder")),
      field("Evaluations (Export Evaluations folder), optional", path(C.gradescope, "evaluations_dir", "folder")),
      field("Sections override CSV, optional", path(C, "sections_csv", "file"), "A CSV with columns email,section that replaces the sections from Gradescope."),
      check(C.gradescope, "upload_comments", "Post comments to students when uploading (the default on the Upload tab and for One-Click Grading)"),
      h("div", { class: "grid3" },
        field("Course ID", bind(C.gradescope, "course_id", "int")), field("Assignment ID", bind(C.gradescope, "assignment_id", "int")),
        field("Seconds between writes", bind(C.gradescope, "request_delay", "number"))),
      h("p", { class: "faint small", style: "margin:0" }, "Relative paths are relative to the homework folder.")),
    card("Questions",
      h("p", { class: "muted small", style: "margin:0" }, "Read from the grades CSV (20 points each when Gradescope set none). The ids must match the rubric's Q numbers. Changing a problem's points rescales rubric.md and the grades already made."),
      h("table", { class: "tbl" }, h("thead", {}, h("tr", {}, h("th", {}, "Id"), h("th", {}, "Title"), h("th", {}, "Points"), h("th", {}, ""))), qBody),
      h("div", {}, h("button", { class: "btn small", type: "button", onclick: () => { C.questions.push({ id: String(C.questions.length + 1), title: "", points: 10 }); drawQ(); } }, "+ Add question"))),
    card("AI model",
      h("div", { class: "model-grid" },
        field("Model for grading", gradeHost), field("Effort when grading", select(C.grading, "effort", efforts)),
        field("Model for writing the materials", prepHost, "Transcribing the problems, solving them and drafting the rubric. A stronger model here costs little: it runs once per homework."),
        field("Effort when writing materials", select(C.grading, "prepare_effort", efforts))),
      h("p", { class: "faint small", style: "margin:0" }, TIER_HINT, " ",
        h("a", { href: "#", onclick: (e) => { e.preventDefault(); customBox.hidden = !customBox.hidden; if (!customBox.hidden) { customProv.value = C.grading.provider; customId.focus(); } } }, "Use a model id that isn't listed")),
      customBox,
      keyLine,
      h("div", { class: "grid3" },
        field("API address, optional", baseInput),
        field("Parallel requests", bind(C.grading, "workers", "int")),
        field("Pages sent per question", select(C.grading, "page_routing", [["assigned", "Pages tagged for the question"], ["all", "Every page"]])),
        field("Flag for review below confidence", bind(C.grading, "review_confidence_threshold", "number")),
        field("Default sections", sectionsInput),
        field("Image size (px, long side)", bind(C.grading, "max_image_px", "int")),
        field("JPEG quality", bind(C.grading, "jpeg_quality", "int"))),
      field("Prefix for every Gradescope comment", bind(C.grading, "comment_prefix"), "e.g. “[AI-assisted grading] ”"),
      check(C.grading, "use_fallbacks", "Use the server-side fallback when a request is refused (Claude Fable, Opus and Sonnet; Haiku has none)")),
    card("Human review",
      check(C.grading, "require_approval", "Require approval of the materials before grading"),
      h("p", { class: "faint small", style: "margin:0" }, "Off (the default): reviewing problems.md, solution.md, rubric.md and the grades is optional, and grading and uploading never wait for it. On: grading stays locked until the three files are approved, and locks again if one of them changes. One-Click Grading never reviews grades; it stops before grading if this is on and the files are not approved.")),
    card("Late penalty",
      check(C.late_policy, "enabled", "Deduct points from late submissions"),
      h("table", { class: "tbl" }, h("thead", {}, h("tr", {}, h("th", {}, "More than (hours late)"), h("th", {}, "Deduct (% of points)"), h("th", {}, "Comment"), h("th", {}, ""))), lBody),
      h("div", {}, h("button", { class: "btn small", type: "button", onclick: () => { C.late_policy.rules.push({ after_hours: 0, penalty_fraction: 0.1, comment: "Late reduction." }); drawL(); } }, "+ Add rule")),
      h("p", { class: "faint small", style: "margin:0" }, "The rule with the largest threshold below the lateness applies, to each question. Changes apply to grades made afterwards.")),
    h("div", { class: "row", style: "margin-top:16px" }, saveBtn, h("span", { class: "faint small" }, "Saved to autograder.yaml. The first save keeps a copy of the hand-written file as autograder.yaml.bak."), grow(),
      h("button", { class: "btn small ghost", type: "button", onclick: () => reveal("config") }, "Show autograder.yaml")));
}

// ----------------------------------------------------------------------------------- boot
document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
    e.preventDefault();
    if (S.tab === "materials" && S.pid && editorDirty()) {
      const b = $("#ed-save");
      withBusy(b, saveMaterial);
    }
  }
});
window.addEventListener("beforeunload", (e) => {
  if (editorDirty()) { e.preventDefault(); e.returnValue = ""; }
});
window.addEventListener("hashchange", () => { onRoute().catch(fail); });

async function boot() {
  $("#pill-key").addEventListener("click", settingsModal);
  $("#btn-settings").addEventListener("click", settingsModal);
  $("#pill-gs").addEventListener("click", () => { if (S.pid) go("upload"); else settingsModal(); });
  try {
    S.state = await GET("/api/state");
  } catch (e) {
    $("#main").replaceChildren(errorBox(e));
    return;
  }
  for (const j of S.state.jobs) trackJob(j);
  renderTopbar();
  renderSidebar();
  if (!S.pid && !parseHash().pid) refreshGs();
  await onRoute();
}
boot().catch(fail);
