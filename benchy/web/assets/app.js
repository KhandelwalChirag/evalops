/* Benchy web app — dependency-free SPA.
 * Vanilla ES modules: hash router, REST client, SSE live stream, evidence viewer.
 * The API is the only backend; nothing here talks to Docker or a database.
 */

const API = "/api/v1";
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

/* Async renders capture the route generation they started with. Any write
 * after an await goes through pageHost()/isCurrent() so a slow request cannot
 * clobber a newer route or a closed drawer. */
const isCurrent = (gen) => gen === state.generation;
const pageHost = (gen) => {
  if (!isCurrent(gen)) return null;
  return $("#app");
};

const blankSetupForm = () => ({
  repoUrl: "", commit: "", subdir: ".", benchmarkFamily: "terminal-bench",
  benchmarkIds: [], scope: "full", taskIds: [],
  provider: "", modelRef: "", modelMode: "configured", baseUrl: "",
  apiKey: "", apiKeyEnv: "", useEnvKey: false,
  assistantHarness: "builtin",
  trialsPerTask: 1, verificationRepeats: 2, maxUsd: 5, maxWallClockS: 3600,
  concurrency: null,
});

const state = {
  health: null,
  healthError: "",
  system: { health: null, issues: null, capacity: null, available: false, checked: false, checkedAt: 0, loading: false, error: "" },
  route: "",
  routed: false,
  generation: 0,
  drawerGeneration: 0,
  runs: [],
  benchmarks: [],
  benchmarkJob: null,
  models: [],
  harnesses: [],
  agents: [],
  run: null,
  trials: [],
  events: [],
  artifacts: [],
  checkpoints: [],
  stream: null,
  lastSeq: 0,
  refreshTimer: null,
  runRefreshTimer: null,
  finalizeTimer: null,
  finalizePolls: 0,
  runClockTimer: null,
  selectedTrial: null,
  filter: "all",
  tab: "overview",
  setup: {
    step: 1,
    options: null,
    optionsAt: 0,
    optionsError: "",
    optionsPromise: null,
    form: blankSetupForm(),
    sessionId: "",
    session: null,
    editMode: false,
    starting: false,
    creating: false,
    startError: "",
    formError: "",
    errorFields: {},
    startedAt: 0,
    poll: null,
    pollSession: "",
    focusStep: false,
    resumeLoading: false,
    resumeError: "",
    finished: false,
    test: { loading: false, result: null, error: "" },
  },
  wizard: { step: 1, source: null, agent: null, harness: null, busy: false, edit: false, extraGate: false },
  handoff: {
    repoUrl: "", commit: "", subdir: ".", family: "terminal-bench",
    benchmark: "", tasks: [], models: [], trials: 1, repeats: 2,
    timeout: 600, autoRepair: true, autoVerify: true,
    busy: false, stage: "", result: null, run: null, repair: null, verification: null,
    error: "", poll: null,
  },
  compare: { left: "", right: "" },
  liveLog: "",
  incidents: [],
  incident: { current: null, tab: "diagnosis", trace: null, traceError: "" },
};

/* ------------------------------------------------------------------ */
/* utilities                                                          */
/* ------------------------------------------------------------------ */
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const short = (value, n = 12) => {
  const s = String(value ?? "");
  return s.length > n ? s.slice(0, n) + "…" : s;
};
const fmtNum = (n) => Number(n ?? 0).toLocaleString("en-US");
const fmtMoney = (n, known = true) => {
  if (!known) return "unknown";
  const v = Number(n ?? 0);
  if (v === 0) return "$0.00";
  if (v < 0.01) return "$" + v.toFixed(4);
  return "$" + v.toFixed(2);
};
const costStatusOf = (value, fallbackKnown = true) => {
  const s = String(value || "").toUpperCase();
  if (s === "UNKNOWN" || s === "KNOWN_FREE" || s === "KNOWN") return s;
  return fallbackKnown ? "KNOWN" : "UNKNOWN";
};
const fmtCost = (n, status, fallbackKnown = true) => {
  const s = costStatusOf(status, fallbackKnown);
  if (s === "UNKNOWN") return "unknown";
  if (s === "KNOWN_FREE") return "$0.00 free";
  return fmtMoney(n, true);
};
const costBadge = (status) => {
  const s = costStatusOf(status);
  const cls = s === "UNKNOWN" ? "warn" : "pass";
  const label = s === "UNKNOWN" ? "unknown" : s === "KNOWN_FREE" ? "known free" : "priced";
  return `<span class="badge ${cls}">${label}</span>`;
};
const costStatusLabel = (status) => {
  const s = costStatusOf(status);
  return s === "UNKNOWN" ? "price unknown" : s === "KNOWN_FREE" ? "known free" : "priced";
};
const fmtBudget = (budget) => {
  if (!budget) return "";
  const usd = budget.max_usd == null ? "no USD cap" : `USD cap ${fmtMoney(budget.max_usd)}`;
  const enforce = budget.usd_cap_enforceable === false ? " (not enforceable for unpriced calls)" : "";
  const prompt = `${budget.prompt_tokens ?? 0}/${budget.max_prompt_tokens ?? "?"} prompt`;
  const completion = `${budget.completion_tokens ?? 0}/${budget.max_completion_tokens ?? "?"} completion`;
  return `${usd}${enforce} · ${prompt} · ${completion}`;
};
const fmtDuration = (s) => {
  const v = Number(s ?? 0);
  if (!v) return "—";
  if (v < 60) return v.toFixed(1) + "s";
  const m = Math.floor(v / 60), r = Math.round(v % 60);
  return `${m}m ${r}s`;
};
const relTime = (ts) => {
  if (!ts) return "—";
  const diff = Date.now() / 1000 - Number(ts);
  if (diff < 60) return "just now";
  if (diff < 3600) return Math.floor(diff / 60) + "m ago";
  if (diff < 86400) return Math.floor(diff / 3600) + "h ago";
  return Math.floor(diff / 86400) + "d ago";
};
const clock = (ts) => new Date(Number(ts || 0) * 1000).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const dateTime = (ts) => ts ? new Date(Number(ts) * 1000).toLocaleString() : "—";

function badge(status) {
  const s = String(status || "unknown").toLowerCase();
  return `<span class="badge ${esc(s)}">${esc(status || "unknown")}</span>`;
}

/* ------------------------------------------------------------------ */
/* measurement provenance                                             */
/* ------------------------------------------------------------------ */
/*
 * A fixture arm runs the whole pipeline against the deterministic local model.
 * It is not a model measurement (ops/NORTH_STAR.md excludes it from every
 * count), so it is badged and never presented as the latest measurement.
 * Derived from the recorded arm provider, never from a task label or a run id;
 * the API's derived `provenance` wins when the server already sent one.
 */
function isFixtureModel(model) {
  const provider = String(model?.provider || "");
  const endpoint = String(model?.endpoint_id || "");
  const base = String(model?.base_url || "");
  return provider === "benchy-fake" || endpoint === "mep_benchy_fake" || base.startsWith("fake://");
}

function runProvenance(run) {
  const reported = run?.provenance;
  if (reported && reported.kind) {
    return { kind: String(reported.kind), measurement: reported.measurement !== false };
  }
  const metadata = run?.spec?.metadata || {};
  const declared = String(metadata.kind || "").toLowerCase();
  if (["fixture", "planted", "demo", "mixed"].includes(declared)) return { kind: declared, measurement: false };
  if (metadata.demo === true) return { kind: "demo", measurement: false };
  const arms = Array.isArray(run?.spec?.arms) ? run.spec.arms : [];
  const fixtureArms = arms.filter((arm) => isFixtureModel(arm?.model));
  if (fixtureArms.length && fixtureArms.length === arms.length) return { kind: "fixture", measurement: false };
  if (fixtureArms.length) return { kind: "mixed", measurement: false };
  return { kind: "model", measurement: true };
}

function provenanceBadge(run) {
  const prov = runProvenance(run);
  if (prov.measurement) return "";
  return `<span class="badge warn" title="Not a benchmark measurement — excluded from every count.">${esc(prov.kind)}</span>`;
}

function defaultModelRefs(models) {
  // Never default to the fixture arm: an empty selection falls back to the
  // first real endpoint model, or stays empty so the arm is an explicit choice.
  const real = (models || []).filter((model) => !isFixtureModel(model));
  return real.length ? [real[0].ref] : [];
}

function trialClass(t) {
  if (t.excluded) return "excluded";
  if (t.verdict === "PASS") return "pass";
  if (t.verdict === "FAIL") return "fail";
  return String(t.state || "pending").toLowerCase();
}

function toast(message, kind = "info", timeout = 4200) {
  const stack = $("#toast-stack");
  const node = document.createElement("div");
  node.className = `toast ${kind}`;
  node.textContent = message;
  stack.appendChild(node);
  setTimeout(() => { node.style.opacity = "0"; setTimeout(() => node.remove(), 180); }, timeout);
}

async function api(path, options = {}) {
  const headers = { Accept: "application/json", ...(options.headers || {}) };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  if (options.idempotencyKey) headers["Idempotency-Key"] = options.idempotencyKey;
  const response = await fetch(API + path, {
    method: options.method || "GET",
    headers,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
  });
  const text = await response.text();
  let payload = null;
  try { payload = text ? JSON.parse(text) : null; } catch { payload = text; }
  if (!response.ok) {
    const detail = payload && typeof payload === "object" ? (payload.detail || payload.title || JSON.stringify(payload)) : String(payload);
    const err = new Error(detail || `HTTP ${response.status}`);
    err.status = response.status;
    err.payload = payload;
    throw err;
  }
  return payload;
}

const uid = () => (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));

function copy(text) {
  navigator.clipboard?.writeText(text).then(() => toast("Copied", "ok", 1400)).catch(() => toast("Copy failed", "error"));
}

/* Incident copilot surfaces. Approval still goes through the existing
 * run-actions API; the browser never executes a repair itself. */
const INCIDENT_EXECUTABLE_ACTIONS = new Set(["RESTART_TRIAL", "QUARANTINE_TASK"]);
const ACTOR_STORAGE_KEY = "benchy:actor";
const currentActor = () => {
  try { return localStorage.getItem(ACTOR_STORAGE_KEY) || "local"; } catch { return "local"; }
};
const rememberActor = (name) => {
  try { if (name) localStorage.setItem(ACTOR_STORAGE_KEY, name); } catch { /* private mode */ }
};
function domText(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.textContent = String(text ?? "");
  return node;
}
function traceDetails(summary, text) {
  const details = document.createElement("details");
  details.className = "mt-12";
  details.appendChild(domText("summary", "muted small", summary));
  const pre = document.createElement("pre");
  pre.className = "codeblock mt-8";
  pre.style.maxHeight = "320px";
  pre.textContent = String(text ?? "");
  details.appendChild(pre);
  return details;
}

/* ------------------------------------------------------------------ */
/* modal + drawer                                                     */
/* ------------------------------------------------------------------ */
function closeOverlay() {
  // Invalidate any in-flight drawer render. A second close (route change plus
  // scrim click) must not dereference an already-removed drawer.
  state.drawerGeneration += 1;
  $$(".scrim").forEach((el) => el.remove());
  $$(".modal").forEach((el) => el.remove());
  const root = $("#drawer-root");
  const drawer = root ? $(".drawer", root) : null;
  if (drawer && root) {
    drawer.classList.remove("show");
    setTimeout(() => {
      // Only clear the drawer we closed; a new drawer may have opened since.
      if (root.isConnected && $(".drawer", root) === drawer) root.innerHTML = "";
    }, 180);
  }
}

function modal({ title, body, confirm = "Confirm", cancel = "Cancel", danger = false, requireReason = false, reasonLabel = "Reason", extra = "", collect = false }) {
  return new Promise((resolve) => {
    const root = $("#modal-root");
    root.innerHTML = `
      <div class="scrim show"></div>
      <div class="modal show" role="dialog" aria-modal="true" aria-label="${esc(title)}">
        <div class="modal-head"><h3>${esc(title)}</h3><button class="icon-btn drawer-close" data-close>×</button></div>
        <div class="modal-body">
          <div class="muted small">${body || ""}</div>
          ${requireReason ? `<div class="field mt-16"><label for="modal-reason">${esc(reasonLabel)}</label><textarea id="modal-reason" placeholder="Why? This is recorded in the audit."></textarea></div>` : ""}
          ${extra}
        </div>
        <div class="modal-foot">
          <button class="btn" data-close>${esc(cancel)}</button>
          <button class="btn ${danger ? "btn-danger" : "btn-primary"}" id="modal-confirm">${esc(confirm)}</button>
        </div>
      </div>`;
    const finish = (value) => { root.innerHTML = ""; resolve(value); };
    $$("[data-close]", root).forEach((b) => b.addEventListener("click", () => finish(null)));
    $(".scrim", root)?.addEventListener("click", () => finish(null));
    $("#modal-confirm", root).addEventListener("click", () => {
      const values = {};
      if (collect) $$("input, select, textarea", root).forEach((el) => { if (el.id) values[el.id] = el.value; });
      if (requireReason) {
        const reason = $("#modal-reason", root)?.value.trim() || "";
        if (!reason) { toast("A reason is required", "error"); return; }
        finish(collect ? { reason, values } : { reason });
      } else finish(collect ? { values } : true);
    });
    setTimeout(() => ($("#modal-reason", root) || $("#confirm-focus", root) || $("#modal-confirm", root))?.focus(), 30);
  });
}

/* ------------------------------------------------------------------ */
/* markdown (small, safe renderer for reports)                        */
/* ------------------------------------------------------------------ */
function inlineMd(text) {
  let t = esc(text);
  t = t.replace(/`([^`]+)`/g, "<code>$1</code>");
  t = t.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  t = t.replace(/\*([^*]+)\*/g, "<em>$1</em>");
  t = t.replace(/\[([^\]]+)\]\((https?:[^)]+)\)/g, '<a href="$2" target="_blank" rel="noreferrer">$1</a>');
  return t;
}

function mdToHtml(md) {
  const lines = String(md || "").replace(/\r/g, "").split("\n");
  const out = [];
  let i = 0;
  let inCode = false;
  let code = [];
  let list = null;
  let para = [];
  const flushPara = () => { if (para.length) { out.push(`<p>${inlineMd(para.join(" ")).replace(/&lt;br&gt;/g, "<br>")}</p>`); para = []; } };
  const flushList = () => { if (list) { out.push(`<${list}><li>${listItems.join("</li><li>")}</li></${list}>`); list = null; listItems = []; } };
  let listItems = [];
  while (i < lines.length) {
    const line = lines[i];
    if (line.trim().startsWith("```")) {
      flushPara(); flushList();
      if (inCode) { out.push(`<pre><code>${esc(code.join("\n"))}</code></pre>`); code = []; inCode = false; }
      else inCode = true;
      i++; continue;
    }
    if (inCode) { code.push(line); i++; continue; }
    if (/^\s*\|/.test(line) && i + 1 < lines.length && /^\s*\|\s*:?-{2,}/.test(lines[i + 1])) {
      flushPara(); flushList();
      const headers = line.split("|").slice(1, -1).map((x) => x.trim());
      i += 2;
      const rows = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) {
        rows.push(lines[i].split("|").slice(1, -1).map((x) => x.trim()));
        i++;
      }
      out.push(`<div class="table-wrap"><table><thead><tr>${headers.map((h) => `<th>${inlineMd(h)}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${inlineMd(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
      continue;
    }
    let m;
    if ((m = line.match(/^(#{1,4})\s+(.*)$/))) {
      flushPara(); flushList();
      const lvl = Math.min(m[1].length, 3);
      out.push(`<h${lvl}>${inlineMd(m[2])}</h${lvl}>`); i++; continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      flushPara();
      if (list !== "ul") { flushList(); list = "ul"; }
      listItems.push(inlineMd(line.replace(/^\s*[-*]\s+/, ""))); i++; continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      flushPara();
      if (list !== "ol") { flushList(); list = "ol"; }
      listItems.push(inlineMd(line.replace(/^\s*\d+\.\s+/, ""))); i++; continue;
    }
    if (/^\s*>\s?/.test(line)) { flushPara(); flushList(); out.push(`<blockquote>${inlineMd(line.replace(/^\s*>\s?/, ""))}</blockquote>`); i++; continue; }
    if (!line.trim()) { flushPara(); flushList(); i++; continue; }
    para.push(line.trim() + (line.endsWith("  ") ? "<br>" : "")); i++;
  }
  flushPara(); flushList();
  return `<div class="md">${out.join("\n")}</div>`;
}

/* ------------------------------------------------------------------ */
/* shell / router                                                     */
/* ------------------------------------------------------------------ */
const NAV = [
  ["", "home"], ["runs", "runs"], ["setup", "setup"], ["onboard", "onboard"],
  ["benchmarks", "benchmarks"], ["models", "models"], ["harnesses", "harnesses"],
  ["agents", "agents"], ["handoff", "handoff"], ["compare", "compare"], ["settings", "settings"],
];

function setActiveNav(section) {
  $$(".mainnav a[data-nav]").forEach((a) => a.classList.toggle("active", a.dataset.nav === section));
  const more = $("#nav-more");
  if (more) {
    const inMenu = $$(".nav-menu a[data-nav]", more).some((a) => a.dataset.nav === section);
    more.classList.toggle("active", inMenu);
  }
}

function parseRoute() {
  const hash = location.hash.replace(/^#\/?/, "");
  const parts = hash.split("/").filter(Boolean).map((part) => part.split("?")[0]);
  if (!parts.length) return { page: "home", parts: [] };
  if (parts[0] === "runs" && parts[1]) {
    if (parts[2] === "trials" && parts[3]) return { page: "trial", parts, runId: parts[1], trialId: parts[3] };
    return { page: "run", parts, runId: parts[1], tab: parts[2] || "overview" };
  }
  if (parts[0] === "setup" && parts[1]) return { page: "setup", parts, sessionId: parts[1] };
  return { page: parts[0], parts };
}

async function route() {
  const firstRoute = !state.routed;
  state.routed = true;
  const generation = ++state.generation;
  stopHandoffPoll();
  stopSetupPoll();
  stopRunClock();
  closeStream();
  closeOverlay();
  const r = parseRoute();
  state.route = r.page;
  state.tab = r.tab || "overview";
  setActiveNav(r.page === "run" || r.page === "trial" ? "runs" : r.page);
  const app = $("#app");
  if (!app || !isCurrent(generation)) return;
  app.innerHTML = `<div class="loading-line"><span class="spinner"></span> loading</div>`;
  try {
    if (r.page === "home") await renderHome();
    else if (r.page === "runs") await renderRuns();
    else if (r.page === "run") await renderRun(r.runId);
    else if (r.page === "trial") await renderRun(r.runId, r.trialId);
    else if (r.page === "setup") await renderSetup(r.sessionId || "");
    else if (r.page === "onboard") renderOnboard();
    else if (r.page === "handoff") await renderHandoff();
    else if (r.page === "new-run") renderNewRun(parseQuery());
    else if (r.page === "benchmarks") await renderBenchmarks();
    else if (r.page === "models") await renderModels();
    else if (r.page === "harnesses") await renderHarnesses();
    else if (r.page === "agents") await renderAgents();
    else if (r.page === "settings") await renderSettings();
    else if (r.page === "compare") await renderCompare();
    else app.innerHTML = `<div class="empty"><div class="icon">404</div><h3>No such page</h3><p>The route <code class="code">${esc(location.hash)}</code> does not exist.</p><a class="btn" href="#/">Go home</a></div>`;
  } catch (err) {
    console.error(err);
    if (!isCurrent(generation) || !app.isConnected) return;
    app.innerHTML = `<div class="empty"><div class="icon">!</div><h3>Something went wrong</h3><p>${esc(err.message || String(err))}</p><button class="btn" data-reload>Reload</button></div>`;
    app.querySelector("[data-reload]")?.addEventListener("click", () => location.reload());
  }
  window.scrollTo({ top: 0, behavior: "instant" });
  // Keyboard/screen-reader route changes land on the new page content rather
  // than leaving focus on the navigation link that was just used. The initial
  // load keeps focus on the document so the skip link is the first tab stop.
  if (!firstRoute) app.focus({ preventScroll: true });
}

function parseQuery() {
  const raw = (location.hash.split("?")[1] || "");
  return Object.fromEntries(new URLSearchParams(raw));
}

function navigate(path) { location.hash = "#/" + path.replace(/^#?\//, ""); }

/* ------------------------------------------------------------------ */
/* health pill + system snapshot                                      */
/* ------------------------------------------------------------------ */
async function loadHealth() {
  try {
    state.health = await api("/health");
    state.healthError = "";
    const pill = $("#runtime-pill");
    if (pill) {
      pill.classList.remove("bad");
      pill.classList.add("ok");
      pill.title = `API online · worker ${state.health.worker.running ? "running" : "not running"} · ${state.health.storage}`;
    }
    if ($("#runtime-label")) $("#runtime-label").textContent = `${state.health.runtime}${state.health.isolated ? " · isolated" : " · local"}`;
    if ($("#footer-version")) $("#footer-version").textContent = "v" + state.health.version;
    return state.health;
  } catch (err) {
    state.health = null;
    state.healthError = err.message || "API offline";
    const pill = $("#runtime-pill");
    if (pill) {
      pill.classList.remove("ok");
      pill.classList.add("bad");
      pill.title = state.healthError;
    }
    if ($("#runtime-label")) $("#runtime-label").textContent = "API offline";
    return null;
  }
}

async function loadSetupOptions(force = false) {
  const s = state.setup;
  if (!force && s.options && Date.now() - s.optionsAt < 60_000) return s.options;
  if (!force && s.optionsPromise) return s.optionsPromise;
  s.optionsPromise = api("/setup/options")
    .then((data) => {
      s.options = data;
      s.optionsAt = Date.now();
      s.optionsError = "";
      ensureSetupDefaults();
      return data;
    })
    .catch((err) => {
      s.optionsError = err.message || "Setup options are unavailable";
      throw err;
    })
    .finally(() => { s.optionsPromise = null; });
  return s.optionsPromise;
}

async function loadSystemSnapshot(force = false) {
  const sys = state.system;
  if (sys.loading) return sys;
  if (sys.checked && !force && Date.now() - (sys.checkedAt || 0) < 30_000) return sys;
  sys.loading = true;
  const probe = (path) => api(path).then((data) => ({ ok: true, data })).catch((err) => ({ ok: false, status: err.status, message: err.message }));
  const [health, issues, capacity] = await Promise.all([
    probe("/system/health"),
    probe("/system/issues?limit=200"),
    probe("/system/capacity"),
  ]);
  state.system = {
    health: health.ok ? health.data : null,
    issues: issues.ok ? issues.data : null,
    capacity: capacity.ok ? capacity.data : null,
    available: health.ok || issues.ok || capacity.ok,
    checked: true,
    checkedAt: Date.now(),
    loading: false,
    error: !health.ok && !issues.ok && !capacity.ok
      ? ([401, 403, 404].includes(Number(health.status || issues.status || capacity.status)) ? "" : (health.message || issues.message || capacity.message || ""))
      : "",
  };
  return state.system;
}

/* ------------------------------------------------------------------ */
/* overview command center                                            */
/* ------------------------------------------------------------------ */
const RUN_ACTIVE = new Set(["RUNNING", "QUEUED", "PAUSED"]);

function latestEventText(events) {
  const quiet = new Set(["sandbox.log", "budget.update", "lease.acquired", "lease.released", "lease.expired", "checkpoint.created", "checkpoint.accepted", "evidence.manifest"]);
  const list = events || [];
  const event = [...list].reverse().find((item) => !quiet.has(item.kind))
    || [...list].reverse().find((item) => item.kind !== "sandbox.log");
  if (!event) return "No events recorded yet.";
  const parts = [];
  if (event.trial_id) parts.push(short(event.trial_id, 12));
  parts.push(event.kind);
  const data = event.data || {};
  if (data.to) parts.push(`→ ${data.to}`);
  else if (data.status) parts.push(`→ ${data.status}`);
  else if (data.verdict) parts.push(`→ ${data.verdict}`);
  else if (data.message) parts.push(`· ${String(data.message).slice(0, 120)}`);
  else if (data.reason) parts.push(`· ${String(data.reason).slice(0, 120)}`);
  else if (data.type) parts.push(`· ${data.type}`);
  return parts.join(" ");
}

async function renderHome() {
  const gen = state.generation;
  const [stats, runsData, harnesses, benchmarks] = await Promise.all([
    api("/stats"), api("/runs?limit=100"), api("/harnesses"), api("/benchmarks"),
  ]);
  const [health] = await Promise.all([loadHealth(), loadSystemSnapshot(), loadSetupOptions().catch(() => null)]);
  const app = pageHost(gen);
  if (!app) return;
  state.runs = runsData.items;
  state.harnesses = harnesses.items;
  state.benchmarks = benchmarks.items;
  const activeRuns = runsData.items.filter((run) => RUN_ACTIVE.has(run.status));
  const focus = activeRuns[0] || runsData.items[0] || null;
  // A fixture/demo/planted run is not a measurement: it may be the newest run,
  // but the focus line must say so instead of citing it as the latest result.
  const focusProvenance = focus ? runProvenance(focus) : null;
  let focusEvents = [];
  if (focus) {
    try {
      const events = await api(`/runs/${encodeURIComponent(focus.run_id)}/events?limit=40`);
      focusEvents = events.items || [];
    } catch { /* the run panel still works without a timeline */ }
  }
  if (!pageHost(gen)) return;
  const capacity = state.setup.options?.capacity;
  const sysCap = state.system.capacity;
  const rec = sysCap?.recommendation;
  const apiCheck = systemCheck("api");
  const workerCheck = systemCheck("worker");
  const runtimeCheck = systemCheck("runtime");
  const capacityCheck = systemCheck("capacity");
  const apiTone = apiCheck ? checkTone(apiCheck.status) : (health ? "ok" : "bad");
  const workerTone = workerCheck ? checkTone(workerCheck.status) : (health?.worker?.running ? "ok" : "warn");
  const runtimeTone = runtimeCheck ? checkTone(runtimeCheck.status) : (health ? (health.isolated ? "ok" : "warn") : "bad");
  const capacityTone = rec ? (rec.concurrency > 0 ? "ok" : "bad") : capacityCheck ? checkTone(capacityCheck.status) : (capacity?.docker_reachable ? "ok" : "warn");
  const apiVersion = apiCheck?.data?.version || health?.version;
  const apiValue = apiCheck ? (apiCheck.status === "pass" ? (apiVersion ? `v${apiVersion}` : "online") : apiCheck.status) : (health ? "online" : "offline");
  const apiDetail = apiCheck?.detail || (health ? `${health.storage} storage · project ${health.project_id}` : (state.healthError || "not reachable"));
  const workerValue = workerCheck ? (workerCheck.data?.running ? "running" : "stopped") : (health?.worker?.running ? "running" : "stopped");
  const workerDetail = workerCheck?.detail || (health ? `${health.worker.executed ?? 0} trials executed · ${health.worker.node_id || "local"}` : "unknown");
  const runtimeValue = runtimeCheck ? (runtimeCheck.data?.isolated ? "isolated" : runtimeCheck.data?.driver || runtimeCheck.status) : (health ? (health.isolated ? "isolated" : health.runtime) : "unknown");
  const runtimeDetail = runtimeCheck?.detail || (health ? (health.isolated ? "Docker boundary" : "local process — not a security boundary") : "API offline");
  const checkSlots = capacityCheck?.data?.available;
  const capacitySlots = typeof checkSlots === "number" ? checkSlots : Number(checkSlots?.containers ?? capacityCheck?.data?.recommendation?.concurrency ?? 0);
  const capacityValue = rec ? `${fmtNum(rec.concurrency)} suggested` : capacityCheck ? `${fmtNum(capacitySlots)} available` : capacity ? `${capacity.suggested_concurrency} suggested` : "unavailable";
  const capacityDetail = rec ? `${fmtNum(sysCap.active?.trials || 0)} active trial(s) · capped by ${rec.capped_by || "unknown"} · worker ${fmtNum(sysCap.worker?.max_workers ?? "?")}` : capacityCheck?.detail || (capacity ? `${capacity.cpus} CPU · ${fmtNum(capacity.memory_mb)} MB · ${capacity.docker_reachable ? "Docker reachable" : "Docker unavailable"}` : "system capacity endpoint unavailable");
  const latest = runsData.items[0];
  const recent = runsData.items.filter((run) => !RUN_ACTIVE.has(run.status)).slice(0, 8);
  const totalBenchmarkVersions = benchmarks.items.reduce((n, b) => n + b.versions.length, 0);
  const frozen = harnesses.items.filter((h) => h.status === "frozen");
  app.innerHTML = `
    <div class="page-head command-head">
      <div>
        <div class="eyebrow">Command center</div>
        <h1>Evaluation control room</h1>
        <div class="sub">Start a guided evaluation, watch the worker, and open the evidence. This page reads live API state only — nothing is simulated.</div>
      </div>
      <div class="flex gap-8 wrap">
        <a class="btn btn-primary" href="#/setup">Start evaluation →</a>
        ${latest ? `<a class="btn" href="#/runs/${encodeURIComponent(latest.run_id)}">Open ${esc(short(latest.run_id, 18))}</a>` : ""}
      </div>
    </div>

    <div class="status-strip">
      ${statusCard("API", apiValue, apiDetail, apiTone)}
      ${statusCard("Worker", workerValue, workerDetail, workerTone)}
      ${statusCard("Runtime", runtimeValue, runtimeDetail, runtimeTone)}
      ${statusCard("Capacity", capacityValue, capacityDetail, capacityTone)}
    </div>

    <div class="command-grid mt-20">
      <div class="panel panel-body command-now">
        <div class="flex between center wrap gap-8">
          <div><div class="kicker">What is happening now</div><div class="card-title">${focus ? esc(focus.run_id) : "No run yet"}</div></div>
          ${focus ? `${badge(focus.status)}${provenanceBadge(focus)}` : '<span class="badge plain">idle</span>'}
        </div>
        ${focus ? `
          <div class="now-line mt-12"><span class="pulse ${RUN_ACTIVE.has(focus.status) ? "live" : ""}"></span>${esc(latestEventText(focusEvents))}</div>
          ${focusProvenance && !focusProvenance.measurement
            ? `<div class="muted small mt-8">No measurement yet — the newest run is a ${esc(focusProvenance.kind)} run, and a ${esc(focusProvenance.kind)} run is not a benchmark measurement.</div>`
            : `<div class="muted small mt-8">${esc(focus.harness?.name || "harness")} on ${esc(focus.benchmark ? `${focus.benchmark.benchmark_id.replace("bmk_", "")} @${focus.benchmark.version}` : "—")} · ${focus.totals?.passed ?? 0}/${focus.totals?.scored ?? 0} scored · ${fmtCost(focus.totals?.cost_usd, focus.totals?.cost_status, !(focus.totals?.unknown_price_calls))}</div>`}
          <div class="flex gap-8 mt-12 wrap"><a class="btn btn-small btn-primary" href="#/runs/${encodeURIComponent(focus.run_id)}">${RUN_ACTIVE.has(focus.status) ? "Watch live run" : "Open run"}</a><a class="btn btn-small" href="#/runs">All runs</a></div>
        ` : `
          <div class="now-line mt-12"><span class="pulse"></span>Ready for the first evaluation. The wizard resolves the repo, runs onboarding gates, and starts a measured run.</div>
          <div class="flex gap-8 mt-12 wrap"><a class="btn btn-small btn-primary" href="#/setup">Start evaluation</a><button class="btn btn-small" id="home-demo">Run the fixture demo</button></div>
        `}
      </div>
      <div id="system-panel">${renderSystemPanel()}</div>
    </div>

    <div class="section-head"><div><h2>Active and recent runs</h2><div class="sub">${activeRuns.length ? `${activeRuns.length} active` : "No active run"} · ${fmtNum(stats.runs)} total runs · ${fmtNum(stats.trials)} trials · ${stats.excluded} exclusions disclosed</div></div><a class="link small" href="#/runs">All runs →</a></div>
    ${runsData.items.length ? `<div class="panel flush"><div class="run-list">${[...activeRuns, ...recent].slice(0, 8).map(runRow).join("")}</div></div>` : `
      <div class="empty"><div class="icon">◎</div><h3>No measurements yet</h3><p>A run needs a repository, a benchmark version, and a model. Start with the guided wizard or use the deterministic fixture.</p><div class="flex gap-8 wrap" style="justify-content:center"><a class="btn btn-primary" href="#/setup">Start evaluation</a><button class="btn" id="home-demo-empty">Run the fixture demo</button></div></div>`}

    <div class="grid cols-4 mt-24">
      ${quickLink("Frozen harnesses", `${frozen.length}`, "#/harnesses", "Execution contracts discovered by onboarding.")}
      ${quickLink("Benchmark versions", `${totalBenchmarkVersions}`, "#/benchmarks", "Immutable versions with task health and verifier mode.")}
      ${quickLink("Models & endpoints", `${state.models.length || (state.setup.options?.models?.length || 0)}`, "#/models", "Providers, pricing, and key presence.")}
      ${quickLink("Evidence reports", `${fmtNum(stats.runs)}`, "#/runs", "Inspect, verify, or download a run report.")}
    </div>
  `;
  $("#home-demo")?.addEventListener("click", runDemo);
  $("#home-demo-empty")?.addEventListener("click", runDemo);
  bindSystemPanel();
}

function statusCard(label, value, detail, tone) {
  return `<div class="status-card ${esc(tone || "")}">
    <div class="flex between center gap-8"><span class="kicker">${esc(label)}</span><span class="status-dot ${esc(tone || "")}"></span></div>
    <div class="status-value">${esc(value)}</div>
    <div class="status-detail">${esc(detail)}</div>
  </div>`;
}

function quickLink(title, value, href, detail) {
  return `<a class="card card-hover quick-link" href="${href}"><div class="flex between center"><div class="kicker">${esc(title)}</div><span class="stat-value mono">${esc(value)}</span></div><div class="card-sub mt-8">${esc(detail)}</div></a>`;
}

function systemCheckRows(health) {
  if (!health || typeof health !== "object") return [];
  const raw = health.checks || health.components || [];
  const rows = [];
  if (Array.isArray(raw)) {
    raw.forEach((item, index) => {
      if (!item || typeof item !== "object") return;
      rows.push({
        id: item.id || item.name || item.component || `check-${index + 1}`,
        name: item.id || item.name || item.component || `check ${index + 1}`,
        status: item.status || item.state || "unknown",
        detail: item.detail || item.message || "",
        data: item.data || {},
      });
    });
  } else if (raw && typeof raw === "object") {
    Object.entries(raw).forEach(([name, value]) => {
      rows.push({
        id: name,
        name,
        status: typeof value === "string" ? value : (value?.status || value?.state || "unknown"),
        detail: typeof value === "object" ? (value?.detail || value?.message || "") : "",
        data: typeof value === "object" ? (value?.data || value || {}) : {},
      });
    });
  }
  return rows;
}

function systemCheck(id) {
  return systemCheckRows(state.system.health).find((row) => row.id === id) || null;
}

function checkTone(status) {
  const value = String(status || "").toLowerCase();
  if (["pass", "ok", "healthy", "running"].includes(value)) return "ok";
  if (["fail", "failed", "error", "critical", "broken", "stopped"].includes(value)) return "bad";
  if (["warn", "warning", "unknown"].includes(value)) return "warn";
  return "";
}

function systemIssueItems(issues) {
  if (!issues) return [];
  const raw = Array.isArray(issues) ? issues : (issues.items || issues.issues || []);
  return Array.isArray(raw) ? raw.filter((item) => item && typeof item === "object") : [];
}

function systemIssueCounts() {
  const counts = state.system.issues?.counts || {};
  const items = systemIssueItems(state.system.issues);
  return {
    critical: Number(counts.critical || items.filter((item) => item.severity === "critical").length || 0),
    warning: Number(counts.warning || items.filter((item) => item.severity === "warning").length || 0),
    info: Number(counts.info || items.filter((item) => item.severity === "info").length || 0),
    total: Number(counts.total || items.length || 0),
  };
}

function issueHref(issue) {
  if (issue?.run_id && issue?.trial_id) return `#/runs/${encodeURIComponent(issue.run_id)}/trials/${encodeURIComponent(issue.trial_id)}`;
  if (issue?.run_id) return `#/runs/${encodeURIComponent(issue.run_id)}`;
  if (issue?.benchmark_version_id) return "#/benchmarks";
  return "";
}

function issueRow(issue) {
  const href = issueHref(issue);
  const title = esc(issue.title || issue.message || issue.code || issue.kind || "Issue reported");
  const detail = issue.detail && issue.detail !== issue.title ? ` — ${esc(issue.detail)}` : "";
  const ask = issue?.run_id
    ? ` <button type="button" class="link tiny" data-ask-issue-run="${esc(issue.run_id)}" data-ask-issue-trial="${esc(issue.trial_id || "")}" data-ask-issue-task="${esc(issue.task_id || "")}" data-ask-issue-focus="${esc(`issue ${issue.code || issue.kind || "reported"}: ${issue.title || issue.detail || ""}`)}">Ask assistant</button>`
    : "";
  return `<div class="system-issue"><span class="badge ${esc(issue.severity || "info")}">${esc(issue.severity || "info")}</span><span>${href ? `<a class="link" href="${href}">${title}</a>` : title}${detail}${ask}</span></div>`;
}

function capacityApplyButton(rec) {
  const current = state.system.capacity?.worker?.max_workers;
  const target = Number(rec?.concurrency || 0);
  if (!target) return "";
  if (Number(current) === target) return `<span class="badge plain">worker matches recommendation</span>`;
  return `<button type="button" class="btn btn-small" data-apply-capacity="${target}">Apply ${target} concurrency</button>`;
}

async function applyCapacity(target) {
  const rec = state.system.capacity?.recommendation;
  const result = await modal({
    title: "Apply recommended concurrency",
    body: `<div>Set the worker concurrency to <strong>${fmtNum(target)}</strong>? This changes the worker setting only. It never rewrites a running plan, a saved plan, or an immutable run spec.</div>
      <div class="muted small mt-8">${esc(rec?.reason || "Capacity recommendation from the local system API.")}</div>`,
    confirm: "Apply concurrency",
  });
  if (!result) return;
  try {
    await api("/system/capacity:apply", {
      method: "POST",
      body: { max_workers: Number(target), confirm: true, reason: "apply dashboard capacity recommendation" },
      idempotencyKey: uid(),
    });
    toast(`Worker concurrency set to ${target}`, "ok");
    await Promise.all([loadHealth(), loadSystemSnapshot(true)]);
    if (state.route === "home") renderHome();
    else if (state.route === "run" || state.route === "trial") renderRunShell();
  } catch (err) {
    toast(err.message, "error", 7000);
  }
}

function bindSystemPanel() {
  $$("[data-system-refresh]").forEach((button) => button.addEventListener("click", async () => {
    button.disabled = true;
    await loadSystemSnapshot(true);
    if (state.route === "home") renderHome();
    else if (state.route === "run" || state.route === "trial") renderRunShell();
    else button.disabled = false;
  }));
  $$("[data-apply-capacity]").forEach((button) => button.addEventListener("click", () => applyCapacity(button.dataset.applyCapacity)));
  $$("[data-ask-issue-run]").forEach((button) => button.addEventListener("click", (event) => {
    event.preventDefault();
    askAssistant({
      runId: button.dataset.askIssueRun,
      trialId: button.dataset.askIssueTrial || "",
      taskId: button.dataset.askIssueTask || "",
      focus: button.dataset.askIssueFocus || "",
    });
  }));
  bindAskAssistant();
}

function renderSystemPanel() {
  const sys = state.system;
  const health = sys.health;
  const checks = systemCheckRows(health);
  const issues = systemIssueItems(sys.issues);
  const counts = systemIssueCounts();
  const cap = sys.capacity;
  const rec = cap?.recommendation;
  const status = health?.status || (sys.available ? "reported" : "not available");
  const summary = health?.summary || {};
  const failingChecks = checks.filter((row) => !["pass", "ok", "healthy"].includes(String(row.status).toLowerCase()));
  if (!sys.available) {
    return `<div class="card system-panel">
      <div class="flex between center gap-8"><div><div class="kicker">System health & issues</div><div class="card-title">Core signals only</div></div><div class="flex gap-6"><span class="badge plain">older server</span><button type="button" class="btn btn-small" data-system-refresh>Retry</button></div></div>
      <div class="notice info mt-12"><div>The system observation API is not available on this server. The dashboard falls back to <code class="code">/api/v1/health</code> and run-level Guardian data.</div></div>
      <div class="small mt-12">
        <div class="flex between gap-8"><span class="muted">API</span><span class="mono">${state.health ? "online" : "offline"}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">Worker</span><span class="mono">${state.health?.worker?.running ? "running" : "stopped"}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">Runtime</span><span class="mono">${esc(state.health?.runtime || "unknown")}${state.health?.isolated ? " · isolated" : ""}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">Run issues</span><span class="mono">Open a run for Guardian and exclusion detail</span></div>
      </div>
    </div>`;
  }
  return `<div class="card system-panel">
    <div class="flex between center gap-8"><div><div class="kicker">System health & issues</div><div class="card-title">${health?.ok ? "System healthy" : failingChecks.length ? "Needs attention" : "Issues reported"}</div></div><div class="flex gap-6 wrap">${badge(status)}<button type="button" class="btn btn-small" data-system-refresh>Refresh</button></div></div>
    ${health ? `<div class="system-summary mt-8"><span class="mono tiny">${Number(summary.pass || 0)} pass</span><span class="mono tiny">${Number(summary.warn || 0)} warn</span><span class="mono tiny">${Number(summary.fail || 0)} fail</span><span class="mono tiny muted">${esc(health.version ? "v" + health.version : "")}</span></div>` : ""}
    ${failingChecks.length ? `<div class="system-checks mt-10">${failingChecks.slice(0, 4).map((row) => `<div class="system-check"><span class="status-dot ${checkTone(row.status)}"></span><span class="name">${esc(row.name)} <span class="muted">· ${esc(row.detail || row.status)}</span></span><span class="mono tiny">${esc(row.status)}</span></div>`).join("")}</div>` : ""}
    <details class="system-checks-wrap mt-8"><summary class="muted small">All health checks · ${checks.length}</summary><div class="system-checks mt-8">${checks.map((row) => `<div class="system-check"><span class="status-dot ${checkTone(row.status)}"></span><span class="name">${esc(row.name)}</span><span class="mono tiny">${esc(row.status)}</span></div>`).join("")}</div></details>
    <div class="kicker mt-12">Capacity</div>
    ${rec ? `<div class="system-capacity mt-8">
      <div class="flex between center gap-8 wrap"><span><strong class="mono">${fmtNum(rec.concurrency)}</strong> <span class="muted small">concurrent trial(s)</span></span>${capacityApplyButton(rec)}</div>
      <div class="muted tiny mt-4">${esc(rec.reason || "")}</div>
      <div class="mono tiny mt-4">capped by ${esc(rec.capped_by || "unknown")} · worker ${fmtNum(cap.worker?.max_workers ?? "?")} · ${fmtNum(cap.active?.trials || 0)} active trial(s)</div>
      <div class="muted tiny mt-4">Advisory only. Applying changes the worker setting; it never rewrites a run.</div>
    </div>` : `<div class="muted small mt-8">Capacity endpoint unavailable; using the core health signal.</div>`}
    <div class="flex between center gap-8 mt-12"><div class="kicker">Issues · ${fmtNum(counts.total)}</div><span class="mono tiny">${fmtNum(counts.critical)} critical · ${fmtNum(counts.warning)} warning · ${fmtNum(counts.info)} info</span></div>
    ${!sys.issues ? `<div class="notice warn mt-8"><div>The issue feed is unavailable on this server; health checks above are still live.</div></div>` : issues.length ? `<div class="system-issues mt-8">${issues.slice(0, 6).map(issueRow).join("")}</div>` : `<div class="muted small mt-8">No open system issues reported.</div>`}
    ${sys.issues?.truncated ? `<div class="muted tiny mt-8">Showing ${fmtNum(sys.issues.returned || issues.length)} of ${fmtNum(counts.total)} issues.</div>` : ""}
  </div>`;
}

function runRow(run) {
  const totals = run.totals || {};
  const bench = run.benchmark ? `${run.benchmark.benchmark_id.replace("bmk_", "")} @${run.benchmark.version}` : "—";
  const harness = run.harness ? run.harness.name : "—";
  const known = !(run.totals?.unknown_price_calls ?? run.summary?.cost?.unknown_price_calls);
  return `<a class="run-row" href="#/runs/${encodeURIComponent(run.run_id)}">
    <div class="id">${esc(run.run_id)}</div>
    <div class="what"><div class="name">${esc(harness)} ${provenanceBadge(run)} <span class="faint">on</span> ${esc(bench)}</div><div class="meta">${esc(run.spec.task_ids.join(", "))}</div></div>
    <div class="score">${totals.passed ?? 0}<span class="den">/${totals.scored ?? 0}</span> scored <span class="faint">· ${totals.excluded ?? 0} excl</span></div>
    <div class="score">${fmtCost(totals.cost_usd, totals.cost_status, known)}</div>
    <div class="right">${badge(run.status)}</div>
  </a>`;
}

async function runDemo() {
  if (state.wizard.busy) return;
  state.wizard.busy = true;
  try {
    toast("Onboarding the fixture harness, then starting the 2-task demo…");
    await route();
    const run = await api("/demo/run", { method: "POST", body: { inject_oom: true }, idempotencyKey: uid() });
    toast("Demo run started", "ok");
    navigate(`runs/${run.run_id}`);
  } catch (err) {
    toast(err.message, "error", 7000);
  } finally {
    state.wizard.busy = false;
  }
}

/* ------------------------------------------------------------------ */
/* runs list                                                          */
/* ------------------------------------------------------------------ */
async function renderRuns() {
  const gen = state.generation;
  const status = state.filter === "all" ? "" : state.filter.toUpperCase();
  const data = await api(`/runs?limit=100${status ? `&status=${encodeURIComponent(status)}` : ""}`);
  const app = pageHost(gen);
  if (!app) return;
  state.runs = data.items;
  app.innerHTML = `
    <div class="page-head">
      <div><div class="eyebrow">Measurements</div><h1>Runs</h1><div class="sub">Every run is a frozen spec, a trial matrix, and a portable bundle. Nothing is deleted; exclusions are shown, not hidden.</div></div>
      <div class="flex gap-8"><a class="btn" href="#/compare">Compare runs</a><a class="btn" href="#/new-run">Advanced builder</a><a class="btn btn-primary" href="#/setup">Start evaluation</a></div>
    </div>
    <div class="filters mb-16">
      ${["all", "running", "completed", "failed", "paused", "queued"].map((s) => `<button class="chip ${state.filter === s ? "active" : ""}" data-filter="${s}">${s === "all" ? "All" : s[0].toUpperCase() + s.slice(1)}</button>`).join("")}
    </div>
    ${state.runs.length ? `<div class="panel flush"><div class="run-list">${state.runs.map(runRow).join("")}</div></div>` : `
      <div class="empty"><div class="icon">◎</div><h3>No runs${status ? " with this status" : ""}</h3><p>Start from the guided wizard, or use the deterministic fixture demo to see recovery and evidence.</p><div class="flex gap-8 wrap" style="justify-content:center"><a class="btn btn-primary" href="#/setup">Start evaluation</a><button class="btn" id="demo-btn">Run fixture demo</button><a class="btn" href="#/new-run">Advanced builder</a></div></div>`}
  `;
  $$("[data-filter]").forEach((b) => b.addEventListener("click", () => { state.filter = b.dataset.filter; renderRuns(); }));
  $("#demo-btn")?.addEventListener("click", runDemo);
}

/* ------------------------------------------------------------------ */
/* run console                                                        */
/* ------------------------------------------------------------------ */
async function renderRun(runId, openTrialId = null) {
  const gen = state.generation;
  const [run, trialsData, eventsData, artifacts] = await Promise.all([
    api(`/runs/${encodeURIComponent(runId)}`),
    api(`/runs/${encodeURIComponent(runId)}/trials?limit=2000`),
    api(`/runs/${encodeURIComponent(runId)}/events?limit=2000`),
    api(`/runs/${encodeURIComponent(runId)}/evidence`).catch(() => ({ artifacts: [] })),
    loadSystemSnapshot().catch(() => state.system),
  ]);
  if (!pageHost(gen)) return;
  state.run = run; state.trials = trialsData.items; state.events = eventsData.items;
  state.finalizePolls = 0;
  state.lastSeq = eventsData.items.length ? eventsData.items[eventsData.items.length - 1].seq : 0;
  state.artifacts = artifacts.artifacts || [];
  state.selectedTrial = openTrialId || state.selectedTrial || (state.trials.find((t) => t.state === "RUNNING") || state.trials[0])?.trial_id || null;
  state.liveLog = buildLogText(runId, state.selectedTrial);
  renderRunShell(gen);
  connectStream(runId);
  if (openTrialId) openTrialDrawer(runId, openTrialId);
}

function runClockValues(run) {
  const counts = run.trial_counts || {};
  const total = state.trials.length || run.plan?.trials || 0;
  const done = (counts.VERDICT || 0) + (counts.DEAD || 0);
  const started = Number(run.started_at || run.created_at || 0);
  const finished = Number(run.finished_at || 0);
  const elapsed = started ? Math.max(0, (finished || Date.now() / 1000) - started) : 0;
  const eta = run.status === "RUNNING" && done > 0 && total > done ? elapsed * (total - done) / done : null;
  return { total, done, elapsed, eta, pct: total ? Math.round(100 * done / total) : 0 };
}

function fmtSpan(seconds) {
  const value = Number(seconds || 0);
  if (value < 1) return value > 0 ? `${value.toFixed(1)}s` : "0s";
  return fmtDuration(value);
}

function runStatusSentence(run) {
  return {
    DRAFT: "Draft run — not started.",
    PLANNED: "Plan frozen — waiting for start.",
    QUEUED: "Queued for the worker. No container is running yet.",
    RUNNING: "The worker is executing trials. Live events stream below.",
    PAUSED: "Paused — no new trials are being claimed.",
    COMPLETED: "Run completed. Evidence and report are available below.",
    FAILED: "Run failed. Inspect the timeline and Guardian issues.",
    CANCELLED: "Run cancelled. Non-terminal trials are excluded with reasons.",
  }[run.status] || `Run status ${run.status}.`;
}

function runIssueSummary(run) {
  const totals = run.totals || {};
  const summary = run.summary || {};
  const recovery = { ...(run.recovery || {}), ...(summary.recovery || {}) };
  const guardian = recovery.guardian_signals || recovery.guardian || [];
  const guardianProposal = run.recovery?.guardian_proposal || summary.recovery?.guardian_proposal || null;
  const retries = Number(recovery.retries ?? state.trials.reduce((n, t) => n + Math.max(0, Number(t.attempts || 0) - 1), 0));
  const unstable = Number(summary.integrity?.verifier_unstable_trials ?? state.trials.filter((t) => t.failure_class === "VERIFIER_UNSTABLE").length);
  const unknown = Number(totals.unknown_price_calls ?? summary.cost?.unknown_price_calls ?? state.trials.reduce((n, t) => n + Number(t.verification?.gateway?.unknown_price_calls || 0), 0));
  const missingEvidence = Number((summary.integrity?.missing_evidence_trials || []).length);
  const excluded = Number(totals.excluded || 0);
  const guardianCodes = new Set(guardian.map((signal) => signal.code));
  const issues = [];
  if (excluded) issues.push(["warn", `${excluded} trial(s) excluded — every exclusion has a reason and evidence.`]);
  if (retries) issues.push(["info", `${retries} retr${retries === 1 ? "y" : "ies"} recorded. Bounded and disclosed.`]);
  if (unstable) issues.push(["warn", `${unstable} verifier-unstable trial(s) excluded from the denominator.`]);
  if (unknown && !guardianCodes.has("UNKNOWN_PRICE")) issues.push(["warn", `${unknown} model call(s) have no known price. Cost is unknown, never $0.00 known.`]);
  if (run.bundle && !run.bundle.verified) issues.push(["danger", `Evidence bundle verification failed: ${(run.bundle.errors || []).join("; ")}`]);
  if (missingEvidence) issues.push(["warn", `${missingEvidence} terminal trial(s) have no evidence reference.`]);
  const guardianMessages = guardian.map((signal) => ({
    level: signal.level || "info",
    text: `${signal.code || "guardian"}${signal.task_id ? ` · ${signal.task_id}` : ""}${signal.trial_id ? ` · ${short(signal.trial_id, 14)}` : ""} — ${signal.detail || ""}`,
  }));
  if (guardianProposal) guardianMessages.push({ level: "info", text: `Guardian proposal: ${guardianProposal.summary || guardianProposal.kind || guardianProposal.proposal_id || "review required"}` });
  return { issues, guardianMessages, retries, unstable, unknown, excluded, guardianProposal };
}

function runSystemObservations(run) {
  const sys = state.system;
  const health = sys.health;
  const checks = systemCheckRows(health).filter((row) => ["api", "worker", "runtime", "docker", "capacity", "models", "benchmarks"].includes(row.id));
  const allIssues = systemIssueItems(sys.issues);
  const benchmarkIds = new Set(
    [...(run.benchmarks || []).map((item) => item.benchmark_version_id), run.benchmark?.benchmark_version_id]
      .filter(Boolean)
  );
  const issues = allIssues.filter((issue) => {
    if (issue.run_id === run.run_id) return true;
    if (!issue.run_id && ["worker", "docker", "capacity"].includes(issue.kind) && ["critical", "warning"].includes(issue.severity)) return true;
    if (issue.kind === "benchmark" && issue.benchmark_version_id && benchmarkIds.has(issue.benchmark_version_id)) return true;
    return false;
  });
  const counts = {
    critical: issues.filter((issue) => issue.severity === "critical").length,
    warning: issues.filter((issue) => issue.severity === "warning").length,
    info: issues.filter((issue) => issue.severity === "info").length,
  };
  return {
    available: sys.available,
    issuesAvailable: !!sys.issues,
    health,
    ok: health?.ok,
    status: health?.status || "reported",
    summary: health?.summary || {},
    checks: checks.filter((row) => !["api", "models", "benchmarks"].includes(row.id) || !["pass", "ok", "healthy"].includes(String(row.status).toLowerCase())).slice(0, 6),
    issues,
    counts,
  };
}

function renderRunShell(gen = state.generation) {
  const run = state.run;
  if (!run || !isCurrent(gen)) return;
  const app = pageHost(gen);
  if (!app) return;
  const totals = run.totals || {};
  const unknown = run.summary?.cost?.unknown_price_calls
    ?? run.totals?.unknown_price_calls
    ?? state.trials.reduce((n, t) => n + (t.verification?.gateway?.unknown_price_calls || 0), 0);
  const costKnown = !unknown;
  const clock = runClockValues(run);
  const active = RUN_ACTIVE.has(run.status);
  const issueSummary = runIssueSummary(run);
  const systemObs = runSystemObservations(run);
  const issueCount = issueSummary.issues.length + issueSummary.guardianMessages.filter((item) => item.level === "warn" || item.level === "critical").length;
  const latest = latestEventText(state.events);
  app.innerHTML = `
    <div class="run-head">
      <div>
        <div class="eyebrow">Run command</div>
        <div class="flex center gap-10 wrap"><h1 class="run-id">${esc(run.run_id)}</h1>${badge(run.status)}${provenanceBadge(run)}${run.bundle && run.bundle.verified ? '<span class="badge pass" data-run-verified>evidence verified</span>' : ""}</div>
        <div class="run-meta">
          <span><span class="kicker">harness</span> ${esc(run.harness?.name || "—")} <span class="faint">${short(run.harness?.content_hash, 10)}</span></span>
          <span><span class="kicker">benchmark</span> ${(run.benchmarks && run.benchmarks.length > 1 ? run.benchmarks.map((b) => b.benchmark_id.replace("bmk_", "")).join(" + ") : (run.benchmark?.benchmark_id || "—"))} <span class="faint">${run.benchmarks && run.benchmarks.length > 1 ? `${run.benchmarks.length} versions` : "@" + esc(run.benchmark?.version || "")}</span></span>
          <span><span class="kicker">models</span> ${(run.models || []).map((m) => esc(m.model_id)).join(", ")}</span>
          <span><span class="kicker">runtime</span> ${esc(run.plan?.node_requirements?.runtime || "—")}</span>
          <span><span class="kicker">started</span> ${dateTime(run.started_at || run.created_at)}</span>
        </div>
      </div>
      <div class="run-actions">
        ${active ? `<button class="btn btn-small" data-run-act="pause">Pause</button>` : ""}
        ${run.status === "PAUSED" ? `<button class="btn btn-small" data-run-act="resume">Resume</button>` : ""}
        ${active ? `<button class="btn btn-small btn-danger" data-run-act="cancel">Cancel</button>` : ""}
        ${run.status === "COMPLETED" || run.status === "FAILED" || run.status === "CANCELLED" ? `<button class="btn btn-small" data-run-act="verify">Verify evidence</button>` : ""}
        <button class="btn btn-small" data-ask-assistant>Ask assistant</button>
        <button class="btn btn-small" data-run-act="repair" title="Execute proposed/approved guardian repair actions">Repair</button>
        <a class="btn btn-small" href="#/runs/${encodeURIComponent(run.run_id)}/report">Report</a>
      </div>
    </div>

    <div class="run-snapshot mt-16">
      <div class="snapshot-status">
        <div class="flex between center gap-8"><span class="kicker">Execution</span><span class="mono tiny">${esc(run.status)}</span></div>
        <div class="snapshot-sentence">${esc(runStatusSentence(run))}</div>
        <div class="snapshot-activity"><span class="pulse ${active ? "live" : ""}"></span>${esc(latest)}</div>
        <div class="confidence mt-12"><span class="small">${clock.done}/${clock.total || "?"} terminal</span><div class="bar"><i style="width:${clock.pct}%"></i></div><span class="small mono">${clock.pct}%</span></div>
      </div>
      <div class="snapshot-metrics">
        <div class="snapshot-metric"><span class="kicker">Score</span><strong class="mono">${totals.passed ?? 0}<span class="faint">/${totals.scored ?? 0}</span></strong><span class="snap-label">${totals.scored ? Math.round(100 * (totals.passed || 0) / totals.scored) : 0}% pass</span></div>
        <div class="snapshot-metric"><span class="kicker">Excluded</span><strong class="mono">${totals.excluded ?? 0}</strong><span class="snap-label">reasons recorded</span></div>
        <div class="snapshot-metric"><span class="kicker">Retries</span><strong class="mono">${issueSummary.retries}</strong><span class="snap-label">bounded + disclosed</span></div>
        <div class="snapshot-metric"><span class="kicker">Spend</span><strong class="mono">${fmtCost(totals.cost_usd, totals.cost_status ?? (costKnown ? "KNOWN" : "UNKNOWN"), costKnown)}</strong><span class="snap-label">${unknown ? `${unknown} unknown-price calls` : (costStatusOf(totals.cost_status ?? run.summary?.cost?.cost_status) === "KNOWN_FREE" ? "known free (explicit $0.00)" : "all calls priced")}</span></div>
        <div class="snapshot-metric"><span class="kicker">Elapsed</span><strong class="mono" id="run-elapsed-value">${fmtSpan(clock.elapsed)}</strong><span class="snap-label">${active ? "since start" : "total"}</span></div>
        <div class="snapshot-metric"><span class="kicker">ETA</span><strong class="mono" id="run-eta-value">${clock.eta == null ? "—" : fmtSpan(clock.eta)}</strong><span class="snap-label">${clock.eta != null ? "estimate from progress" : ["COMPLETED", "FAILED", "CANCELLED"].includes(run.status) ? "run terminal" : run.status === "PAUSED" ? "paused" : "not enough data"}</span></div>
      </div>
      <div class="muted tiny mt-8">Budget: ${esc(fmtBudget(totals.budget || run.plan?.budget || {max_usd: run.spec?.budget?.max_usd, max_prompt_tokens: run.spec?.budget?.max_prompt_tokens, max_completion_tokens: run.spec?.budget?.max_completion_tokens, prompt_tokens: totals.prompt_tokens || 0, completion_tokens: totals.completion_tokens || 0, usd_cap_enforceable: costStatusOf(totals.cost_status, !(totals.unknown_price_calls)) !== "UNKNOWN"}))}</div>
    </div>

    <div class="card run-issues mt-12">
      <div class="flex between center wrap gap-8">
        <div><div class="kicker">Guardian & issues</div><div class="card-title">${issueCount ? `${issueCount} item(s) need attention` : "No issues recorded"}</div></div>
        <div class="flex gap-6 wrap">${badge(issueCount ? "review" : "clear")}<span class="badge plain">${fmtNum((totals.prompt_tokens || 0) + (totals.completion_tokens || 0))} tokens</span>${issueSummary.guardianProposal ? '<span class="badge notice">guardian proposal</span>' : ""}<button class="btn btn-small" data-ask-assistant>Ask assistant</button></div>
      </div>
      <div class="issue-list mt-8">
        ${issueSummary.issues.length || issueSummary.guardianMessages.length
          ? [...issueSummary.guardianMessages.slice(0, 3).map((item) => `<div class="issue-row ${esc(item.level)}"><span class="issue-dot"></span><span>${esc(item.text)}</span></div>`), ...issueSummary.issues.slice(0, 5).map(([tone, text]) => `<div class="issue-row ${esc(tone)}"><span class="issue-dot"></span><span>${esc(text)}</span></div>`)].join("")
          : `<div class="muted small">No exclusions, retries, unstable verifiers, unknown prices, or Guardian signals are recorded for this run.</div>`}
      </div>
      <div class="run-system-obs mt-12">
        <div class="flex between center wrap gap-8">
          <div><div class="kicker">System observation</div><div class="card-title">${systemObs.available ? (systemObs.ok ? "Health pass" : "Health needs attention") : "System API unavailable"}</div></div>
          <div class="flex gap-6 wrap">${systemObs.available ? badge(systemObs.status) : '<span class="badge plain">older server</span>'}<button type="button" class="btn btn-small" data-system-refresh>Refresh</button></div>
        </div>
        ${systemObs.available ? `
          <div class="muted tiny mt-6">${fmtNum(systemObs.summary.pass || 0)} pass · ${fmtNum(systemObs.summary.warn || 0)} warn · ${fmtNum(systemObs.summary.fail || 0)} fail · ${systemObs.issuesAvailable ? `${fmtNum(systemObs.counts.critical)} critical / ${fmtNum(systemObs.counts.warning)} warning / ${fmtNum(systemObs.counts.info)} info run-relevant issue(s)` : "issue feed unavailable"}</div>
          ${systemObs.checks.length ? `<div class="system-checks mt-8">${systemObs.checks.map((row) => `<div class="system-check"><span class="status-dot ${checkTone(row.status)}"></span><span class="name">${esc(row.name)} <span class="muted">· ${esc(row.detail || row.status)}</span></span><span class="mono tiny">${esc(row.status)}</span></div>`).join("")}</div>` : ""}
          ${systemObs.issuesAvailable ? (systemObs.issues.length ? `<div class="system-issues mt-8">${systemObs.issues.slice(0, 5).map(issueRow).join("")}</div>` : `<div class="muted small mt-8">The system API reports no run-relevant issues.</div>`) : `<div class="muted small mt-8">The issue feed is unavailable; health checks above are still live.</div>`}
        ` : `<div class="muted small mt-8">This server does not expose system health/issues. Local Guardian and exclusion evidence above is authoritative.</div>`}
      </div>
    </div>

    ${(run.plan?.warnings || []).length ? `<div class="notice warn mt-16"><div><strong>Plan warnings</strong> · ${run.plan.warnings.map(esc).join(" · ")}</div></div>` : ""}
    ${run.bundle && !run.bundle.verified ? `<div class="notice danger mt-16"><div><strong>Evidence verification failed.</strong> ${esc((run.bundle.errors || []).join("; "))}</div></div>` : ""}

    <div class="tabs" role="tablist">
      ${[["overview", "Overview"], ["trials", "Trials"], ["timeline", "Timeline"], ["terminal", "Live terminal"], ["evidence", "Evidence"], ["checkpoints", "Checkpoints"], ["assistant", "Assistant"], ["report", "Report"]].map(([id, label]) => `<button role="tab" class="${state.tab === id ? "active" : ""}" data-tab="${id}">${label}</button>`).join("")}
    </div>
    <div id="run-tab"></div>
  `;
  $$("[data-tab]").forEach((b) => b.addEventListener("click", () => { state.tab = b.dataset.tab; renderRunShell(); }));
  $$("[data-run-act]").forEach((b) => b.addEventListener("click", () => runAction(b.dataset.runAct)));
  bindAskAssistant();
  if (active) startRunClock();
  else stopRunClock();
  bindSystemPanel();
  renderRunTab();
}

function startRunClock() {
  stopRunClock();
  state.runClockTimer = setInterval(() => {
    if (!state.run || !["run", "trial"].includes(state.route)) return;
    const clock = runClockValues(state.run);
    const elapsed = $("#run-elapsed-value");
    const eta = $("#run-eta-value");
    if (elapsed) elapsed.textContent = fmtSpan(clock.elapsed);
    if (eta) eta.textContent = clock.eta == null ? "—" : fmtSpan(clock.eta);
  }, 5000);
}

function stopRunClock() {
  clearInterval(state.runClockTimer);
  state.runClockTimer = null;
}

function renderRunTab() {
  const host = $("#run-tab");
  if (!host) return;
  if (state.tab === "overview") host.innerHTML = viewOverview();
  else if (state.tab === "trials") host.innerHTML = viewTrialsTable();
  else if (state.tab === "timeline") host.innerHTML = viewTimeline(1000);
  else if (state.tab === "terminal") host.innerHTML = viewTerminalLarge();
  else if (state.tab === "evidence") host.innerHTML = viewEvidence();
  else if (state.tab === "checkpoints") { host.innerHTML = viewCheckpoints(); loadRunCheckpoints(host); return; }
  else if (state.tab === "assistant") { host.innerHTML = viewAssistantIncidents(); loadRunIncidents(host); bindAskAssistant(host); return; }
  else if (state.tab === "report") { host.innerHTML = `<div class="loading-line"><span class="spinner"></span> loading report</div>`; loadReport(host); return; }
  bindRunTab();
}

function viewOverview() {
  return `<div class="split">
    <div>
      <div class="flex between center mb-8"><div><div class="kicker">Trial grid</div><div class="card-sub">One cell per (task, model, trial). Click to inspect.</div></div>
        <div class="filters">${["all", "running", "pass", "fail", "excluded"].map((f) => `<button class="chip ${state.filter === f ? "active" : ""}" data-tfilter="${f}">${f}</button>`).join("")}</div>
      </div>
      <div class="panel panel-body">${trialGrid()}</div>
      <div class="section-head" style="margin-top:24px"><div><h2>Event timeline</h2><div class="sub">State changes, model calls, verifier repeats, and recovery actions.</div></div><a class="link small" href="#" data-tab-jump="timeline">Open full →</a></div>
      <div class="panel panel-body">${viewTimeline(80)}</div>
    </div>
    <div>
      <div class="flex between center mb-8"><div><div class="kicker">Live terminal</div><div class="card-sub">${state.selectedTrial ? esc(state.selectedTrial) : "select a trial"}</div></div>
        <div class="flex gap-6"><button class="btn btn-small" data-terminal-copy>Copy</button></div></div>
      <div class="terminal">
        <div class="thead"><span>agent · stdout</span><div class="term-toolbar"><button data-term-trial>change trial</button><button data-term-follow>follow</button></div></div>
        <div class="tbody" id="term-body">${renderTerminalText()}</div>
      </div>
      <div class="card mt-16">
        <div class="kicker">Recovery & automation</div>
        ${(state.run.summary?.recovery?.actions || []).length ? (state.run.summary.recovery.actions.slice(-6).map((a) => `<div class="tl-row" style="grid-template-columns:1fr"><div class="m"><span class="a">${esc(a.type)}</span> · ${esc(a.reason)}</div></div>`).join("")) : `<div class="muted small mt-8">No interventions yet. Automatic retries appear here with a reason.</div>`}
      </div>
      <div class="card mt-16">
        <div class="kicker">Frozen inputs</div>
        <div class="muted small mt-8"><div class="flex between gap-8"><span>spec hash</span><span class="hash">${short(state.run.spec_hash, 24)}</span></div>
        <div class="flex between gap-8 mt-4"><span>manifest</span><span class="hash">${short(state.run.harness?.content_hash, 24)}</span></div>
        <div class="flex between gap-8 mt-4"><span>benchmark digest</span><span class="hash">${short(state.run.benchmark?.digest, 24)}</span></div>
        <div class="flex between gap-8 mt-4"><span>verifier repeats</span><span class="mono">${state.run.spec.verification.repeats}×</span></div></div>
      </div>
    </div>
  </div>`;
}

function trialGrid() {
  const trials = state.filter === "all" ? state.trials : state.trials.filter((t) => {
    if (state.filter === "excluded") return t.excluded;
    if (state.filter === "pass") return t.verdict === "PASS" && !t.excluded;
    if (state.filter === "fail") return t.verdict === "FAIL" && !t.excluded;
    if (state.filter === "running") return ["RUNNING", "PROVISIONING", "VERIFYING", "COLLECTING", "READY"].includes(t.state);
    return true;
  });
  if (!trials.length) return `<div class="empty" style="padding:28px"><h3>No trials in this filter</h3><p>The matrix is frozen when the run starts.</p></div>`;
  return `<div class="trial-grid">${trials.map((t) => {
    const cls = trialClass(t);
    const p = t.excluded ? 100 : t.verdict || t.state === "VERDICT" ? 100 : ["RUNNING", "VERIFYING", "COLLECTING", "READY"].includes(t.state) ? 60 : ["PROVISIONING"].includes(t.state) ? 30 : 0;
    const label = t.excluded ? "excluded" : (t.verdict || t.state);
    return `<button class="trial-cell ${cls}" style="--p:${p}%" data-trial="${esc(t.trial_id)}" title="${esc(t.task_id)} · ${esc(t.model_id)} · ${esc(t.state)}">
      <div class="tid">${esc(t.task_id)}</div>
      <div class="tstate">${esc(label)}</div>
      <div class="tbottom"><span>${esc(t.model_id)}</span><span>${t.attempts ? "×" + t.attempts : ""}</span></div>
    </button>`;
  }).join("")}</div>`;
}

function viewTrialsTable() {
  if (!state.trials.length) return `<div class="empty"><h3>No trials</h3></div>`;
  return `<div class="panel flush"><div class="table-wrap"><table>
    <thead><tr><th>Trial</th><th>Task</th><th>Model</th><th>State</th><th>Verdict</th><th>Failure</th><th>Attempts</th><th>Confidence</th><th>Cost</th><th>Duration</th></tr></thead>
    <tbody>${state.trials.map((t) => `<tr data-trial="${esc(t.trial_id)}" style="cursor:pointer">
      <td class="mono tiny">${short(t.trial_id, 16)}</td><td><strong>${esc(t.task_id)}</strong></td><td class="mono tiny">${esc(t.model_id)}</td>
      <td>${badge(t.state)}</td><td>${badge(t.excluded ? "excluded" : (t.verdict || "—"))}</td><td class="mono tiny">${esc(t.failure_class === "NONE" ? "—" : t.failure_class)}</td>
      <td class="mono">${t.attempts}</td><td class="mono tiny">${esc(t.verification?.confidence || "—")}</td><td class="mono">${fmtCost(t.cost_usd, t.cost_status, t.verification?.gateway?.price_known !== false)}</td><td class="mono">${fmtDuration(t.duration_s)}</td>
    </tr>`).join("")}</tbody></table></div></div>`;
}

function viewTimeline(limit = 200) {
  const events = state.events.slice(-limit).reverse();
  if (!events.length) return `<div class="muted small">No events yet.</div>`;
  return `<div class="timeline">${events.map((e) => {
    const d = e.data || {};
    let msg = "";
    let cls = "";
    if (e.kind === "trial.state") msg = `<span class="k">${esc(d.from)}</span> → <span class="k">${esc(d.to)}</span>${d.verdict ? ` · ${esc(d.verdict)}` : ""}${d.reason ? ` · ${esc(String(d.reason).slice(0, 160))}` : ""}`;
    else if (e.kind === "trial.result") { msg = `verdict=${esc(d.verdict || "none")} class=${esc(d.failure_class || "NONE")}${d.excluded ? " · excluded" : ""}`; cls = d.verdict === "PASS" ? "s" : d.verdict === "FAIL" ? "e" : ""; }
    else if (e.kind === "gateway.call") msg = `model call · ${esc(d.model || "")} · ${d.prompt_tokens || 0}+${d.completion_tokens || 0} tok · ${fmtCost(d.cost_usd, d.cost_status, d.price_known !== false)} · HTTP ${d.status || 200}`;
    else if (e.kind === "verifier.repeat") { msg = `verifier ${d.repeat}: ${esc(d.verdict)} · ${fmtDuration(d.duration_s)}`; cls = d.verdict === "PASS" ? "s" : "e"; }
    else if (e.kind === "verifier.unstable") { msg = `VERIFIER_UNSTABLE · ${esc(d.confidence || "")} · trial excluded, not a model loss`; cls = "e"; }
    else if (e.kind === "sandbox.log") return "";
    else if (e.kind.startsWith("action.")) { msg = `<span class="a">${esc((d.type || ""))}</span> · ${esc(d.reason || "")}`; cls = "a"; }
    else if (e.kind === "sandbox.oom") { msg = `OOM detected · ${esc(d.reason || "")}`; cls = "e"; }
    else if (e.kind === "budget.killed") { msg = `budget killed · ${esc(d.reason || "")}`; cls = "e"; }
    else if (e.kind === "run.finished") { msg = `run finished · ${esc(d.status)}`; cls = "s"; }
    else msg = esc(Object.keys(d).length ? JSON.stringify(d).slice(0, 240) : "");
    return `<div class="tl-row"><div class="t">${clock(e.ts)}</div><div class="m">${e.trial_id ? `<span class="dim">${short(e.trial_id, 10)}</span> ` : ""}<span class="k">${esc(e.kind)}</span> · <span class="${cls}">${msg}</span></div></div>`;
  }).join("")}</div>`;
}

function buildLogText(runId, trialId) {
  if (!trialId) return "";
  return state.events.filter((e) => e.kind === "sandbox.log" && (!trialId || e.trial_id === trialId)).map((e) => e.data?.chunk || "").join("");
}

function renderTerminalText() {
  const text = state.liveLog || "";
  if (!text) return `<span class="dim">Waiting for agent output…</span>`;
  return esc(text).replace(/(\[demo-harness\][^\n]*)/g, '<span class="accent">$1</span>');
}

function viewTerminalLarge() {
  return `<div class="split">
    <div class="terminal" style="min-height:520px">
      <div class="thead"><span>${esc(state.selectedTrial || "select a trial")} · agent stdout</span><div class="term-toolbar"><button data-terminal-copy>copy</button><button data-term-select>select trial</button></div></div>
      <div class="tbody" id="term-body" style="max-height:560px">${renderTerminalText()}</div>
    </div>
    <div class="panel"><div class="panel-head"><strong class="small">Trials</strong><span class="faint tiny">${state.trials.length}</span></div><div class="panel-body" style="max-height:560px;overflow:auto">${state.trials.map((t) => `<button class="artifact" style="display:block;width:100%;text-align:left;margin-bottom:6px;background:${t.trial_id === state.selectedTrial ? "var(--panel-3)" : "var(--panel)"}" data-term-pick="${esc(t.trial_id)}"><div class="name">${esc(t.task_id)}</div><div class="meta"><span>${esc(t.state)}</span><span>${esc(t.model_id)}</span></div></button>`).join("")}</div></div>
  </div>`;
}

function viewEvidence() {
  const bundle = state.run?.bundle;
  return `<div class="flex between center mb-16 wrap gap-12">
    <div><div class="kicker">Evidence bundle</div><div class="card-sub">${bundle ? esc(bundle.path) : "Not exported yet — the run must finish."}</div></div>
    <div class="flex gap-8">${bundle ? `<button class="btn btn-small" data-run-act="verify">Verify bundle</button><button class="btn btn-small" data-copy="${esc(`benchy verify ${bundle.path}`)}">Copy verify command</button>` : ""}</div>
  </div>
  ${bundle ? `<div class="notice ${bundle.verified ? "ok" : "danger"} mb-16"><div>${bundle.verified ? "Bundle verified: manifest digest and every artifact hash recomputed." : "Bundle verification failed: " + esc((bundle.errors || []).join("; "))}<div class="hash mt-4">${esc(bundle.digest || "")}</div></div></div>` : ""}
  <div class="kicker mb-8">${state.artifacts.length} content-addressed artifacts</div>
  ${state.artifacts.length ? `<div class="evidence-grid">${state.artifacts.map((a) => `<div class="artifact">
    <div class="name" title="${esc(a.name)}">${esc(a.name)}</div>
    <div class="meta"><span>${esc(a.kind)}</span><span>${fmtBytes(a.size)}</span></div>
    <div class="sha">${esc(a.sha256)}</div>
    <div class="flex gap-6 mt-8"><a class="btn btn-small" href="${API}/runs/${encodeURIComponent(state.run.run_id)}/evidence/${esc(a.sha256)}" target="_blank" rel="noreferrer">Open</a><button class="btn btn-small" data-copy="${esc(a.sha256)}">Copy hash</button></div>
  </div>`).join("")}</div>` : `<div class="empty"><h3>No artifacts yet</h3><p>Artifacts are written as trials progress.</p></div>`}`;
}

function viewCheckpoints() {
  return `<div class="flex between center mb-16 wrap gap-12">
    <div><div class="kicker">Checkpoints</div><div class="card-sub">Per-trial checkpoint records captured before execution. Preview validates a checkpoint against the trial's environment and manifest. Applying a restore is not exposed by the API.</div></div>
    <button class="btn btn-small" data-cp-reload>Refresh</button>
  </div>
  <div id="checkpoint-host"><div class="loading-line"><span class="spinner"></span> loading checkpoints</div></div>`;
}

async function loadRunCheckpoints(host) {
  const checkpointHost = $("#checkpoint-host", host);
  if (!checkpointHost) return;
  const reload = $("[data-cp-reload]", host);
  if (reload && !reload.dataset.bound) {
    reload.dataset.bound = "1";
    reload.addEventListener("click", () => { if (reload.isConnected) loadRunCheckpoints(host); });
  }
  const runId = state.run?.run_id;
  if (!runId) return;
  try {
    const data = await api(`/handoff/runs/${encodeURIComponent(runId)}/checkpoints`);
    if (!checkpointHost.isConnected) return;
    state.checkpoints = data.checkpoints || [];
    checkpointHost.innerHTML = state.checkpoints.length ? `<div class="panel flush"><div class="table-wrap"><table>
      <thead><tr><th>Checkpoint</th><th>Trial</th><th>Attempt</th><th>Kind</th><th>Resume</th><th>Created</th><th></th></tr></thead>
      <tbody>${state.checkpoints.map((c) => `<tr>
        <td class="mono tiny">${short(c.checkpoint_id, 22)}</td>
        <td class="mono tiny"><a class="link" href="#/runs/${encodeURIComponent(runId)}/trials/${encodeURIComponent(c.trial_id)}">${short(c.trial_id, 18)}</a></td>
        <td class="mono">${c.attempt}</td><td>${badge(c.kind)}</td><td class="mono tiny">${esc(c.resume_mode)}</td>
        <td class="mono tiny">${relTime(c.created_at)}</td>
        <td class="right"><button class="btn btn-small" data-cp-preview="${esc(c.trial_id)}">Preview restore</button></td>
      </tr>`).join("")}</tbody></table></div></div>` : `<div class="empty"><h3>No checkpoints</h3><p>Checkpoints are recorded when the runtime captures trial state. Completed runs may legitimately have none.</p></div>`;
    $$("[data-cp-preview]", checkpointHost).forEach((b) => b.addEventListener("click", () => previewCheckpoint(runId, b.dataset.cpPreview)));
  } catch (err) {
    if (checkpointHost.isConnected) checkpointHost.innerHTML = `<div class="notice danger"><div>${esc(err.message)}</div></div>`;
  }
}

async function previewCheckpoint(runId, trialId) {
  const gen = state.generation;
  try {
    const data = await api(`/handoff/runs/${encodeURIComponent(runId)}/checkpoints/${encodeURIComponent(trialId)}/restore`);
    if (!isCurrent(gen)) return;
    const checkpoint = data.checkpoint || {};
    const validation = data.validation || {};
    const body = `<div class="flex gap-6 wrap">${badge(data.restorable ? "restorable" : "blocked")}<span class="badge plain">${esc(checkpoint.kind || "checkpoint")}</span><span class="badge plain">${esc(checkpoint.resume_mode || "none")}</span></div>
      <div class="small mt-12">
        <div class="flex between gap-8"><span class="muted">checkpoint</span><span class="hash">${esc(checkpoint.checkpoint_id || "—")}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">trial</span><span class="mono tiny">${esc(checkpoint.trial_id || trialId)}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">attempt</span><span class="mono">${checkpoint.attempt ?? "—"}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">env digest</span><span class="hash">${short(checkpoint.env_digest, 32)}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">manifest hash</span><span class="hash">${short(checkpoint.manifest_hash, 32)}</span></div>
      </div>
      <div class="notice ${data.restorable ? "ok" : "danger"} mt-16"><div>${data.restorable ? "Checkpoint validates against this trial's environment and manifest." : "Checkpoint cannot be restored: " + esc(validation.reason || data.restore_error || "validation failed")}</div></div>
      ${data.restored_count != null ? `<div class="muted small mt-8">${fmtNum(data.restored_count)} files in the restored snapshot preview${data.restored_files?.length ? " (paths shown below)" : ""}.</div><pre class="codeblock mt-8" style="max-height:220px">${esc((data.restored_files || []).join("\n"))}</pre>` : ""}
      <div class="muted tiny mt-8">This is a read-only preview. Applying a restore is not exposed by the API in v2.</div>`;
    await modal({ title: "Checkpoint preview", body, confirm: "Close", cancel: "Close" });
  } catch (err) { toast(err.message, "error", 7000); }
}

function fmtBytes(n) {
  const v = Number(n || 0);
  if (v < 1024) return v + " B";
  if (v < 1024 * 1024) return (v / 1024).toFixed(1) + " KB";
  return (v / 1024 / 1024).toFixed(1) + " MB";
}

async function loadReport(host) {
  const runId = state.run?.run_id;
  if (!host || !runId) return;
  try {
    const response = await fetch(`${API}/runs/${encodeURIComponent(runId)}/report?format=md`);
    if (!response.ok) throw new Error("Report is not ready yet");
    const md = await response.text();
    if (!host.isConnected || state.tab !== "report" || state.run?.run_id !== runId) return;
    host.innerHTML = `<div class="flex between center mb-16 wrap gap-8">
      <div class="kicker">Final report</div>
      <div class="flex gap-6">
        <button class="btn btn-small" data-download="md">Download .md</button>
        <button class="btn btn-small" data-download="json">Download .json</button>
        <button class="btn btn-small" data-download="html">Download .html</button>
      </div></div>${mdToHtml(md)}`;
    $$("[data-download]", host).forEach((b) => b.addEventListener("click", () => downloadReport(b.dataset.download, runId)));
  } catch (err) {
    if (!host.isConnected || state.tab !== "report") return;
    host.innerHTML = `<div class="empty"><div class="icon">◷</div><h3>Report not ready</h3><p>${esc(err.message)}. The report is generated when every trial is terminal and the evidence bundle verifies.</p></div>`;
  }
}

async function downloadReport(format, runId = state.run?.run_id) {
  if (!runId) return;
  const response = await fetch(`${API}/runs/${encodeURIComponent(runId)}/report?format=${format}`);
  if (!response.ok) { toast("Report not ready", "error"); return; }
  const blob = await response.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `${runId}-report.${format}`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

function bindRunTab() {
  $$("[data-trial]").forEach((el) => el.addEventListener("click", () => openTrialDrawer(state.run.run_id, el.dataset.trial)));
  $$("[data-tfilter]").forEach((b) => b.addEventListener("click", () => { state.filter = b.dataset.tfilter; renderRunTab(); }));
  $$("[data-term-pick]").forEach((b) => b.addEventListener("click", () => { state.selectedTrial = b.dataset.termPick; state.liveLog = buildLogText(state.run.run_id, state.selectedTrial); renderRunTab(); }));
  $$("[data-term-select]").forEach((b) => b.addEventListener("click", pickTrial));
  $$("[data-term-trial]").forEach((b) => b.addEventListener("click", pickTrial));
  $$("[data-tab-jump]").forEach((b) => b.addEventListener("click", (e) => { e.preventDefault(); state.tab = b.dataset.tabJump; renderRunShell(); }));
  $$("[data-terminal-copy]").forEach((b) => b.addEventListener("click", () => copy(state.liveLog || "")));
  $$("[data-copy]").forEach((b) => b.addEventListener("click", () => copy(b.dataset.copy)));
  if (state.tab === "overview") {
    const body = $("#term-body");
    if (body) body.scrollTop = body.scrollHeight;
  }
}

async function pickTrial() {
  if (!state.trials.length) return;
  const options = state.trials.map((t) => `<option value="${esc(t.trial_id)}" ${t.trial_id === state.selectedTrial ? "selected" : ""}>${esc(t.task_id)} · ${esc(t.state)} · ${esc(t.model_id)}</option>`).join("");
  const result = await modal({ title: "Select a trial", body: `<select id="trial-select" aria-label="Trial">${options}</select>`, confirm: "Open", collect: true });
  if (result) {
    const value = result.values?.["trial-select"];
    if (value) { state.selectedTrial = value; state.liveLog = buildLogText(state.run.run_id, value); renderRunTab(); }
  }
}

async function runAction(action) {
  if (!state.run) return;
  const gen = state.generation;
  const runId = state.run.run_id;
  const labels = { pause: ["Pause run", "New trials stop claiming; in-flight trials finish."], resume: ["Resume run", "Requeued trials continue."], cancel: ["Cancel run", "Non-terminal trials are excluded with a reason."], verify: ["Verify evidence", "Recompute the manifest and every artifact hash."], repair: ["Run guardian repair", "Executes proposed or approved bounded repair actions and records each outcome. Recipe-patch proposals still need human review."] };
  const [title, body] = labels[action] || [action, ""];
  const result = await modal({ title, body, confirm: action === "cancel" ? "Cancel run" : title, danger: action === "cancel", requireReason: ["pause", "cancel"].includes(action) });
  if (!result || !isCurrent(gen)) return;
  try {
    if (action === "verify") {
      const res = await api(`/runs/${encodeURIComponent(runId)}:verify`, { method: "POST", body: {} });
      toast(res.ok ? `Verified ${res.artifacts_checked} artifacts` : "Verification failed", res.ok ? "ok" : "error", 7000);
      if (isCurrent(gen)) await renderRun(runId);
      return;
    }
    if (action === "repair") {
      const res = await api(`/handoff/runs/${encodeURIComponent(runId)}:repair`, { method: "POST", body: {}, idempotencyKey: uid() });
      toast(`Repair: ${res.executed.length} executed · ${res.escalated.length} escalated`, res.escalated.length ? "info" : "ok", 7000);
      if (isCurrent(gen)) await renderRun(runId);
      return;
    }
    await api(`/runs/${encodeURIComponent(runId)}/actions`, { method: "POST", body: { type: action.toUpperCase(), reason: result.reason || "user action" }, idempotencyKey: uid() });
    toast("Action accepted", "ok");
    if (isCurrent(gen)) await renderRun(runId);
  } catch (err) { toast(err.message, "error", 6000); }
}

/* ------------------------------------------------------------------ */
/* live stream                                                        */
/* ------------------------------------------------------------------ */
const SSE_KINDS = ["trial.state", "trial.result", "trial.excluded", "trial.interrupted", "sandbox.log", "sandbox.oom", "sandbox.created", "sandbox.destroyed", "gateway.call", "verifier.repeat", "verifier.unstable", "action.proposed", "action.succeeded", "action.failed", "budget.update", "budget.killed", "run.finished", "run.paused", "run.resumed", "run.queued", "run.started", "evidence.manifest", "evidence.verify", "lease.acquired", "lease.expired", "lease.released", "checkpoint.created", "checkpoint.rejected"];

function connectStream(runId) {
  closeStream();
  if (!runId) return;
  const gen = state.generation;
  const es = new EventSource(`${API}/runs/${encodeURIComponent(runId)}/stream?after=${state.lastSeq}`);
  state.stream = es;
  const handle = (e) => {
    if (state.run?.run_id !== runId) return;
    let event;
    try { event = JSON.parse(e.data); } catch { return; }
    if (!event || !event.seq) return;
    state.lastSeq = Math.max(state.lastSeq, event.seq);
    state.events.push(event);
    if (state.events.length > 4000) state.events = state.events.slice(-3000);
    if (event.kind === "sandbox.log" && (!state.selectedTrial || event.trial_id === state.selectedTrial)) {
      state.liveLog += event.data?.chunk || "";
      const body = $("#term-body");
      if (body) {
        body.innerHTML = renderTerminalText();
        body.scrollTop = body.scrollHeight;
      }
    }
    scheduleRunRefresh(runId);
  };
  SSE_KINDS.forEach((kind) => es.addEventListener(kind, handle));
  es.addEventListener("stream.end", () => {
    // The stream closes the moment the run is terminal, but finalize() writes
    // the report and exports the evidence bundle *after* the status flips.
    // Re-read once on end so the terminal page is rendered from a finalized
    // run (refreshRunNow keeps polling while the bundle is still missing).
    closeStream();
    refreshRunNow(runId, gen);
  });
  es.onerror = () => { /* EventSource reconnects automatically with Last-Event-ID semantics via query. */ };
}

function closeStream() {
  if (state.stream) { try { state.stream.close(); } catch {} state.stream = null; }
  clearTimeout(state.runRefreshTimer);
  clearTimeout(state.finalizeTimer);
}

const RUN_TERMINAL_STATES = ["COMPLETED", "FAILED", "CANCELLED"];
const FINALIZE_POLL_INTERVAL_MS = 500;
const FINALIZE_POLL_LIMIT = 60;

/* finalize() marks the run terminal first, then renders the report and exports
   and verifies the evidence bundle. A poll that lands in that window renders a
   terminal run with no bundle, and the event stream has already ended, so
   waiting on the first terminal poll alone leaves the page without the
   "evidence verified" badge until a manual reload. Poll until the bundle lands;
   a FAILED run legitimately never gets one, so it is not retried. */
function awaitingEvidenceBundle(run) {
  return (run.status === "COMPLETED" || run.status === "CANCELLED") && !run.bundle;
}

async function refreshRunNow(runId, gen) {
  if (gen !== state.generation || state.run?.run_id !== runId) return;
  try {
    const [run, trials] = await Promise.all([api(`/runs/${encodeURIComponent(runId)}`), api(`/runs/${encodeURIComponent(runId)}/trials?limit=2000`)]);
    if (gen !== state.generation || state.run?.run_id !== runId) return;
    state.run = run; state.trials = trials.items;
    const terminal = RUN_TERMINAL_STATES.includes(run.status);
    if (state.tab === "evidence" || terminal) {
      const evidence = await api(`/runs/${encodeURIComponent(runId)}/evidence`).catch(() => ({ artifacts: [] }));
      if (gen !== state.generation || state.run?.run_id !== runId) return;
      state.artifacts = evidence.artifacts || [];
    }
    if (!state.selectedTrial) state.selectedTrial = state.trials[0]?.trial_id || null;
    if (terminal && awaitingEvidenceBundle(run) && state.finalizePolls < FINALIZE_POLL_LIMIT) {
      state.finalizePolls += 1;
      clearTimeout(state.finalizeTimer);
      state.finalizeTimer = setTimeout(() => refreshRunNow(runId, gen), FINALIZE_POLL_INTERVAL_MS);
    } else if (terminal) {
      closeStream();
    }
    renderRunShell(gen);
  } catch { /* stream survives a transient API error */ }
}

function scheduleRunRefresh(runId) {
  clearTimeout(state.runRefreshTimer);
  const gen = state.generation;
  state.runRefreshTimer = setTimeout(() => refreshRunNow(runId, gen), 350);
}

/* ------------------------------------------------------------------ */
/* trial drawer                                                       */
/* ------------------------------------------------------------------ */
async function openTrialDrawer(runId, trialId) {
  const root = $("#drawer-root");
  if (!root) return;
  const drawerGen = ++state.drawerGeneration;
  root.innerHTML = `<div class="scrim show"></div><div class="drawer" role="dialog" aria-modal="true"><div class="loading-line"><span class="spinner"></span> loading trial</div></div>`;
  const drawer = $(".drawer", root);
  if (!drawer) return;
  requestAnimationFrame(() => { if (drawer.isConnected) drawer.classList.add("show"); });
  $(".scrim", root)?.addEventListener("click", closeOverlay);
  const current = () => drawerGen === state.drawerGeneration && drawer.isConnected;
  try {
    const trial = await api(`/runs/${encodeURIComponent(runId)}/trials/${encodeURIComponent(trialId)}`);
    if (!current()) return;
    let tab = "overview";
    const render = () => {
      if (!current()) return;
      drawer.innerHTML = `
        <div class="drawer-head">
          <div><div class="kicker">Trial detail</div><h2>${esc(trial.task_id)} <span class="faint">· ${short(trial.trial_id, 18)}</span></h2><div class="flex gap-6 mt-8 wrap">${badge(trial.state)}${trial.verdict ? badge(trial.verdict) : ""}${trial.excluded ? badge("excluded") : ""}<span class="badge plain">${esc(trial.model_id)}</span></div></div>
          <button class="drawer-close" data-close aria-label="Close">×</button>
        </div>
        <div class="drawer-tabs">${[["overview", "Overview"], ["terminal", "Terminal"], ["transcript", "Transcript"], ["verifier", "Verifier"], ["files", "Files"], ["events", "Events"], ["recovery", "Recovery"], ["checkpoints", "Checkpoints"]].map(([id, label]) => `<button class="${tab === id ? "active" : ""}" data-dtab="${id}">${label}</button>`).join("")}</div>
        <div class="drawer-body" id="drawer-body">${drawerBody(trial, tab)}</div>`;
      $$("[data-close]", drawer).forEach((b) => b.addEventListener("click", closeOverlay));
      $$("[data-dtab]", drawer).forEach((b) => b.addEventListener("click", () => { if (!current()) return; tab = b.dataset.dtab; render(); }));
      $$("[data-copy]", drawer).forEach((b) => b.addEventListener("click", () => copy(b.dataset.copy)));
      $$("[data-drawer-cp-preview]", drawer).forEach((b) => b.addEventListener("click", () => previewCheckpoint(runId, trialId)));
      $("[data-drawer-ask]", drawer)?.addEventListener("click", () => askAssistant({ runId, trialId }));
      const retry = $("[data-retry-trial]", drawer);
      if (retry) retry.addEventListener("click", async () => {
        const pageGen = state.generation;
        const result = await modal({ title: "Retry trial", body: "A retry is an explicit action, recorded with a reason. Completed terminal trials are not otherwise re-executed on resume.", confirm: "Retry", requireReason: true });
        if (!result) return;
        try {
          await api(`/runs/${encodeURIComponent(runId)}/actions`, { method: "POST", body: { type: "RETRY_TRIAL", trial_id: trialId, reason: result.reason }, idempotencyKey: uid() });
          toast("Trial requeued", "ok"); closeOverlay(); if (isCurrent(pageGen)) renderRun(runId);
        } catch (err) { toast(err.message, "error"); }
      });
      const repair = $("[data-drawer-repair]", drawer);
      if (repair) repair.addEventListener("click", async () => {
        const pageGen = state.generation;
        const result = await modal({ title: "Run guardian repair", body: "Executes proposed or approved bounded repair actions for this run and records each outcome. Recipe-patch proposals still need human review.", confirm: "Repair" });
        if (!result) return;
        try {
          const res = await api(`/handoff/runs/${encodeURIComponent(runId)}:repair`, { method: "POST", body: {}, idempotencyKey: uid() });
          toast(`Repair: ${res.executed.length} executed · ${res.escalated.length} escalated`, res.escalated.length ? "info" : "ok", 7000);
          closeOverlay();
          if (isCurrent(pageGen)) renderRun(runId);
        } catch (err) { toast(err.message, "error", 7000); }
      });
      if (tab === "transcript") loadTranscript(drawer, runId, trialId);
      if (tab === "checkpoints") loadTrialCheckpoints(drawer, runId, trialId);
    };
    render();
  } catch (err) {
    if (!current()) return;
    drawer.innerHTML = `<div class="drawer-head"><h2>Trial</h2><button class="drawer-close" data-close aria-label="Close">×</button></div><div class="drawer-body"><div class="notice danger">${esc(err.message)}</div></div>`;
    $$("[data-close]", drawer).forEach((b) => b.addEventListener("click", closeOverlay));
  }
}

async function loadTrialCheckpoints(drawer, runId, trialId) {
  const host = $("#trial-checkpoint-host", drawer);
  if (!host) return;
  try {
    const data = await api(`/handoff/runs/${encodeURIComponent(runId)}/checkpoints`);
    if (!host.isConnected) return;
    const items = (data.checkpoints || []).filter((c) => c.trial_id === trialId);
    host.innerHTML = items.length ? `<div class="panel flush"><table><thead><tr><th>Checkpoint</th><th>Attempt</th><th>Kind</th><th>Resume</th><th>Created</th><th></th></tr></thead><tbody>${items.map((c) => `<tr><td class="mono tiny">${short(c.checkpoint_id, 22)}</td><td class="mono">${c.attempt}</td><td>${badge(c.kind)}</td><td class="mono tiny">${esc(c.resume_mode)}</td><td class="mono tiny">${relTime(c.created_at)}</td><td class="right"><button class="btn btn-small" data-drawer-cp-preview>Preview restore</button></td></tr>`).join("")}</tbody></table></div><div class="muted tiny mt-8">Preview is read-only. Applying a restore is not exposed by the API in v2.</div>` : `<div class="empty"><h3>No checkpoint for this trial</h3><p>Checkpoints are recorded when the runtime captures trial state; not every trial has one.</p></div>`;
    $$("[data-drawer-cp-preview]", host).forEach((b) => b.addEventListener("click", () => previewCheckpoint(runId, trialId)));
  } catch (err) {
    if (host.isConnected) host.innerHTML = `<div class="notice danger"><div>${esc(err.message)}</div></div>`;
  }
}

function drawerBody(t, tab) {
  const d = t.to_dict ? t.to_dict() : t;
  const evidence = d.evidence || {};
  const v = d.verification || {};
  const attempts = d.attempts_detail || [];
  if (tab === "overview") {
    return `<div class="grid cols-2">
      <div class="card"><div class="kicker">State</div><div class="stat-value" style="font-size:18px">${esc(d.state)}</div><div class="muted small mt-8">${d.excluded ? "Excluded: " + esc(d.exclude_reason) : d.failure_class !== "NONE" ? "Failure class: " + esc(d.failure_class) : "No failure recorded"}</div>
        ${d.verdict ? `<div class="mt-12">${badge(d.verdict)} <span class="muted small">${esc(v.confidence || "")}</span></div>` : ""}
        ${["VERDICT", "DEAD"].includes(d.state) ? `<button class="btn btn-small mt-12" data-retry-trial>Retry trial</button>` : ""}
        <button class="btn btn-small mt-8" data-drawer-ask>Ask assistant</button>
        <div class="muted tiny mt-6">Diagnosis is proposal-only; approving a repair uses the run-actions API.</div>
      </div>
      <div class="card"><div class="kicker">Measurement</div>
        <div class="small mt-8"><div class="flex between"><span class="muted">Model</span><span class="mono">${esc(d.model_id)}</span></div>
        <div class="flex between mt-4"><span class="muted">Trial index</span><span class="mono">${d.trial_index}</span></div>
        <div class="flex between mt-4"><span class="muted">Attempts</span><span class="mono">${d.attempts}</span></div>
        <div class="flex between mt-4"><span class="muted">Cost</span><span class="mono">${fmtCost(d.cost_usd, d.cost_status, v.gateway?.price_known !== false)}</span></div>
        <div class="flex between mt-4"><span class="muted">Tokens</span><span class="mono">${fmtNum(d.prompt_tokens)} / ${fmtNum(d.completion_tokens)}</span></div>
        <div class="flex between mt-4"><span class="muted">Duration</span><span class="mono">${fmtDuration(d.duration_s)}</span></div></div>
      </div>
    </div>
    <div class="card mt-16"><div class="kicker">Evidence refs</div><div class="mt-8">${Object.entries(evidence).length ? Object.entries(evidence).map(([k, value]) => `<div class="flex between gap-8 mt-4"><span class="small">${esc(k)}</span><span class="hash">${esc(String(value).slice(0, 40))}</span></div>`).join("") : '<span class="muted small">No evidence refs recorded.</span>'}</div></div>
    <div class="card mt-16"><div class="kicker">Environment</div><div class="hash mt-8">env ${esc(d.env_digest || "—")}</div><div class="hash mt-4">manifest ${esc(d.manifest_hash || "—")}</div></div>`;
  }
  if (tab === "terminal") {
    const logs = (d.events || []).filter((e) => e.kind === "sandbox.log").map((e) => e.data?.chunk || "").join("");
    return `<div class="terminal"><div class="thead"><span>agent · ${esc(d.trial_id)}</span><button class="btn btn-small" data-copy="${esc(logs)}">copy</button></div><div class="tbody" style="max-height:520px">${logs ? esc(logs) : '<span class="dim">No terminal output recorded.</span>'}</div></div>`;
  }
  if (tab === "transcript") return `<div id="transcript-host"><div class="loading-line"><span class="spinner"></span> loading transcript</div></div>`;
  if (tab === "verifier") {
    const reps = v.repeats || [];
    return `<div class="notice ${v.failure_class === "VERIFIER_UNSTABLE" ? "danger" : v.verdict === "PASS" ? "ok" : "warn"} mb-16"><div><strong>${esc(v.failure_class || "verification")}</strong> · confidence ${esc(v.confidence || "—")} · ${reps.length} repeat(s) on identical artifacts${v.excluded ? " · excluded from the denominator" : ""}</div></div>
      ${reps.length ? reps.map((r) => `<div class="card mb-8"><div class="flex between center"><div><span class="badge ${r.verdict === "PASS" ? "pass" : "fail"}">${esc(r.verdict)}</span> <span class="muted small">repeat ${r.repeat} · exit ${r.exit_code} · ${fmtDuration(r.duration_s)}</span></div><span class="mono tiny">${esc(r.command)}</span></div><pre class="codeblock mt-8" style="max-height:260px">${esc(r.output || "")}</pre></div>`).join("") : `<div class="empty"><h3>No verifier runs</h3><p>The trial did not reach verification.</p></div>`}`;
  }
  if (tab === "files") {
    const arts = d.artifact_index || [];
    return arts.length ? `<div class="evidence-grid">${arts.map((a) => `<div class="artifact"><div class="name">${esc(a.name)}</div><div class="meta"><span>${esc(a.kind)}</span><span>${fmtBytes(a.size)}</span></div><div class="sha">${esc(a.sha256)}</div><div class="flex gap-6 mt-8"><a class="btn btn-small" href="${API}/runs/${encodeURIComponent(d.run_id)}/evidence/${esc(a.sha256)}" target="_blank" rel="noreferrer">Open</a></div></div>`).join("")}</div>` : `<div class="empty"><h3>No files yet</h3><p>Patches, artifacts, transcripts, and verifier logs appear here.</p></div>`;
  }
  if (tab === "events") {
    return `<div class="timeline">${(d.events || []).slice().reverse().map((e) => `<div class="tl-row"><div class="t">${clock(e.ts)}</div><div class="m"><span class="k">${esc(e.kind)}</span>${e.data && Object.keys(e.data).length ? ` · ${esc(JSON.stringify(e.data).slice(0, 400))}` : ""}</div></div>`).join("") || '<div class="muted small">No events.</div>'}</div>`;
  }
  if (tab === "checkpoints") {
    return `<div class="kicker">Checkpoint inventory</div><div class="card-sub">Latest checkpoint for this trial, plus the full run inventory via the handoff endpoint.</div><div id="trial-checkpoint-host" class="mt-12"><div class="loading-line"><span class="spinner"></span> loading checkpoints</div></div>`;
  }
  if (tab === "recovery") {
    return `<div class="kicker">Attempts</div>${attempts.length ? `<div class="panel flush mt-8"><table><thead><tr><th>#</th><th>State</th><th>Class</th><th>Reason</th><th>Started</th></tr></thead><tbody>${attempts.map((a) => `<tr><td class="mono">${a.attempt}</td><td>${badge(a.state)}</td><td class="mono tiny">${esc(a.failure_class)}</td><td class="small">${esc(String(a.reason || "").slice(0, 160))}</td><td class="mono tiny">${dateTime(a.started_at)}</td></tr>`).join("")}</tbody></table></div>` : `<div class="muted small mt-8">No attempts.</div>`}
      <div class="kicker mt-24">Actions</div>${(d.actions || []).length ? d.actions.map((a) => `<div class="card mt-8"><div class="flex between"><span class="mono tiny">${esc(a.type)}</span><span class="badge ${a.status === "SUCCEEDED" ? "pass" : "warn"}">${esc(a.status)}</span></div><div class="small muted mt-4">${esc(a.reason)}</div></div>`).join("") : `<div class="muted small mt-8">No actions.</div>`}
      <div class="kicker mt-24">Checkpoint</div>${d.checkpoint ? `<div class="card mt-8"><div class="small"><div class="flex between"><span class="muted">id</span><span class="hash">${esc(d.checkpoint.checkpoint_id)}</span></div><div class="flex between mt-4"><span class="muted">kind</span><span class="mono">${esc(d.checkpoint.kind)}</span></div><div class="flex between mt-4"><span class="muted">resume</span><span class="mono">${esc(d.checkpoint.resume_mode)}</span></div></div><button class="btn btn-small mt-12" data-drawer-cp-preview>Preview restore</button><div class="muted tiny mt-8">Read-only validation; applying a restore is not exposed by the API in v2.</div></div>` : `<div class="muted small mt-8">No checkpoint.</div>`}
      <div class="kicker mt-24">Repair</div><button class="btn btn-small mt-8" data-drawer-repair>Run guardian repair</button><div class="muted tiny mt-8">Executes proposed or approved run-level repair actions. Recipe patches remain review-only.</div>`;
  }
  return "";
}

async function loadTranscript(drawer, runId, trialId) {
  const host = $("#transcript-host", drawer);
  if (!host) return;
  try {
    const response = await fetch(`${API}/runs/${encodeURIComponent(runId)}/transcript?trial_id=${encodeURIComponent(trialId)}`);
    if (!response.ok) throw new Error("No transcript recorded");
    const text = await response.text();
    if (!host.isConnected) return;
    const calls = text.split("\n").filter(Boolean).map((line) => { try { return JSON.parse(line); } catch { return null; } }).filter(Boolean);
    host.innerHTML = calls.length ? calls.map((c) => `<div class="card mb-8"><div class="flex between"><span class="mono tiny">${esc(c.model)} · HTTP ${c.status} · ${c.usage?.prompt_tokens || 0}+${c.usage?.completion_tokens || 0} tok</span>${costBadge(c.cost_status ?? (c.price_known ? "KNOWN" : "UNKNOWN"))}</div><details class="mt-8"><summary class="muted small">request</summary><pre class="codeblock">${esc((c.request?.messages || []).map((m) => `[${m.role}]\n${m.content}`).join("\n\n"))}</pre></details><details class="mt-4"><summary class="muted small">response</summary><pre class="codeblock">${esc(c.response || "")}</pre></details></div>`).join("") : `<div class="empty"><h3>Empty transcript</h3></div>`;
  } catch (err) {
    if (host.isConnected) host.innerHTML = `<div class="empty"><h3>No transcript</h3><p>${esc(err.message)}</p></div>`;
  }
}

/* ------------------------------------------------------------------ */
/* assistant incident drawer                                          */
/* ------------------------------------------------------------------ */
function incidentPct(value) {
  const n = Number(value ?? 0);
  return `${Math.round(Math.max(0, Math.min(1, n)) * 100)}%`;
}

function incidentTarget(action) {
  if (action.trial_id) return `trial ${short(action.trial_id, 18)}`;
  if (action.task_id) return `task ${action.task_id}`;
  return "run";
}

function incidentActionCard(action, index, incident) {
  const executable = INCIDENT_EXECUTABLE_ACTIONS.has(String(action.type || "").toUpperCase());
  const approvals = (incident.approvals || []).filter((item) => item.type === action.type);
  return `<div class="card mb-8">
    <div class="flex between center wrap gap-8">
      <div><div class="flex center gap-6 wrap"><span class="badge notice">${esc(action.type || "ACTION")}</span><span class="badge plain">${incidentPct(action.confidence)}</span></div>
      <div class="small mt-6">${esc(action.reason || "")}</div></div>
      <div class="mono tiny muted">${esc(incidentTarget(action))}</div>
    </div>
    ${approvals.length ? approvals.map((item) => `<div class="notice ok mt-8"><div>Approved by <strong>${esc(item.actor?.id || "local")}</strong> · ${esc(item.status)} · ${esc(item.action_id)} · ${relTime(item.created_at)}<div class="muted tiny mt-4">Execution went through <code class="code">POST /runs/${esc(incident.run_id)}/actions</code>; this incident remains proposal-only.</div></div></div>`).join("") : ""}
    ${executable
      ? `<button class="btn btn-small btn-primary mt-10" data-incident-approve="${index}">Approve action</button>`
      : `<div class="muted tiny mt-10">Advisory only — the existing run-actions API does not execute <code class="code">${esc(action.type)}</code>. Review it with the Guardian/proposal flow instead.</div>`}
  </div>`;
}

function incidentDiagnosisView(incident) {
  const d = incident.diagnosis || {};
  const a = incident.assistant || {};
  const fallback = incident.status === "FALLBACK";
  return `
    <div class="notice ${fallback ? "warn" : "info"}">
      <div><strong>${fallback ? "Deterministic fallback" : "Assistant diagnosis"}</strong> — ${esc(incident.status)} · ${esc(incident.mode)}
        <div class="mt-6">${fallback
          ? "The live assistant was unavailable or its answer was not trustworthy, so this diagnosis was built from recorded Guardian, exclusion, and system-health signals. It is not a model diagnosis."
          : "The configured assistant returned a grounded diagnosis at or above the confidence threshold."}</div>
        ${incident.error ? `<div class="muted tiny mt-6">${esc(incident.error)}</div>` : ""}
      </div>
    </div>
    <div class="grid cols-2 mt-16">
      <div class="card"><div class="kicker">Summary</div><div class="card-title mt-6">${esc(d.summary || "—")}</div>
        <div class="muted small mt-8">Severity ${badge(d.severity || "info")} · confidence <strong>${incidentPct(d.confidence)}</strong> · needs human ${d.needs_human ? "yes" : "no"}</div></div>
      <div class="card"><div class="kicker">Assistant</div>
        <div class="small mt-6"><div class="flex between gap-8"><span class="muted">selected</span><span class="mono tiny">${esc(a.label || a.kind || "deterministic")}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">used</span><span class="mono">${a.used ? "yes" : "no"}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">tokens</span><span class="mono">${fmtNum(a.prompt_tokens || 0)} / ${fmtNum(a.completion_tokens || 0)}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">cost</span><span class="mono">${fmtMoney(a.cost_usd || 0)}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">duration</span><span class="mono">${fmtDuration(a.duration_s)}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">agent run</span><span class="mono tiny">${esc(short(incident.agent_run_id, 22))}</span></div></div>
        <button class="btn btn-small mt-10" data-incident-refresh>Diagnose again</button></div>
    </div>
    <div class="card mt-12"><div class="kicker">Likely cause</div><div class="small mt-6">${esc(d.likely_cause || "—")}</div></div>
    <div class="card mt-12"><div class="kicker">Next checks</div>${(d.next_checks || []).length ? `<ol class="muted small mt-8" style="padding-left:18px;line-height:1.8">${d.next_checks.map((item) => `<li>${esc(item)}</li>`).join("")}</ol>` : `<div class="muted small mt-8">No next checks recorded.</div>`}</div>
    ${(incident.filtered_actions || []).length ? `<div class="notice warn mt-12"><div><strong>${incident.filtered_actions.length} recommendation(s) were dropped.</strong> The copilot only recommends existing repair action types and ids from this run.<ul class="mt-6" style="padding-left:18px">${incident.filtered_actions.map((item) => `<li><code class="code">${esc(item.type || "unknown")}</code> — ${esc(item.reason || "")}</li>`).join("")}</ul></div></div>` : ""}`;
}

function incidentEvidenceView(incident) {
  const d = incident.diagnosis || {};
  const summary = incident.context_summary || {};
  return `<div class="card"><div class="kicker">Evidence cited by the diagnosis</div>
    ${(d.evidence || []).length ? `<ul class="small mt-8" style="padding-left:18px;line-height:1.8">${d.evidence.map((item) => `<li class="mono tiny">${esc(item)}</li>`).join("")}</ul>` : `<div class="muted small mt-8">No evidence was cited. This diagnosis cannot support a confident cause.</div>`}</div>
    <div class="card mt-12"><div class="kicker">Bounded context summary</div>
      <div class="small mt-8"><div class="flex between gap-8"><span class="muted">trials</span><span class="mono">${fmtNum(summary.trials || 0)}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">terminal / scored / excluded</span><span class="mono">${fmtNum(summary.terminal || 0)} / ${fmtNum(summary.scored || 0)} / ${fmtNum(summary.excluded || 0)}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">failure classes</span><span class="mono tiny">${esc(Object.keys(summary.failure_classes || {}).join(", ") || "none")}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">guardian codes</span><span class="mono tiny">${esc((summary.guardian_codes || []).join(", ") || "none")}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">issue codes</span><span class="mono tiny">${esc((summary.issue_codes || []).join(", ") || "none")}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">event kinds</span><span class="mono tiny">${esc((summary.event_kinds || []).join(", ") || "none")}</span></div></div>
      <div class="muted tiny mt-8">Raw logs, transcripts, and model payloads are not part of incident evidence. The trace view lists every redaction.</div></div>`;
}

function incidentActionsView(incident) {
  const actions = (incident.diagnosis || {}).recommended_actions || [];
  const approvals = incident.approvals || [];
  const rejections = incident.rejections || [];
  return `<div class="notice info"><div><strong>Proposal only.</strong> Nothing on this page executes automatically. <em>Approve action</em> posts the existing run-actions API with the approver name recorded on the action. Recommendations the run-actions API does not support stay advisory.</div></div>
    <div class="flex between center wrap gap-8 mt-16"><div><div class="kicker">Recommended actions</div><div class="card-sub">${actions.length ? `${actions.length} recommendation(s) from this incident` : "No repair recommendation"}</div></div>
      <div class="flex gap-6 wrap">${approvals.length ? `<span class="badge pass">${approvals.length} approved</span>` : ""}${rejections.length ? `<span class="badge rejected">${rejections.length} rejected</span>` : ""}<button class="btn btn-small" data-incident-reject>Reject incident</button></div></div>
    ${actions.length ? actions.map((action, index) => incidentActionCard(action, index, incident)).join("") : `<div class="empty"><h3>No recommended action</h3><p>The diagnosis did not recommend a repair. Use the next checks above.</p></div>`}
    ${approvals.length ? `<div class="card mt-16"><div class="kicker">Approval audit</div>${approvals.map((item) => `<div class="flex between gap-8 mt-6"><span class="small"><strong>${esc(item.actor?.id || "local")}</strong> approved <span class="mono tiny">${esc(item.type)}</span> · ${esc(item.reason || "")}</span><span class="mono tiny muted">${dateTime(item.created_at)}</span></div>`).join("")}</div>` : ""}
    ${rejections.length ? `<div class="card mt-12"><div class="kicker">Rejections</div>${rejections.map((item) => `<div class="flex between gap-8 mt-6"><span class="small"><strong>${esc(item.actor?.id || "local")}</strong> rejected · ${esc(item.reason || "")}</span><span class="mono tiny muted">${dateTime(item.created_at)}</span></div>`).join("")}</div>` : ""}`;
}

function renderIncidentTrace(host, trace) {
  const wrap = document.createElement("div");
  const banner = domText("div", "notice info", "Read-only incident trace. The prompt, bounded context, assistant response, and tool steps are shown after redaction. Nothing here can execute an action.");
  wrap.appendChild(banner);

  const budget = trace.budgets || {};
  const limits = budget.limits || {};
  const meta = document.createElement("div");
  meta.className = "card mt-16";
  meta.appendChild(domText("div", "kicker", "Budgets and usage"));
  const rows = [
    ["proposal only", trace.proposal_only ? "yes" : "no"],
    ["prompt chars", `${fmtNum(budget.prompt_chars || 0)} / ${fmtNum(limits.max_output_chars || 0)} max output chars`],
    ["context chars", fmtNum(budget.context_chars || 0)],
    ["tokens", `${fmtNum(budget.prompt_tokens || 0)} prompt / ${fmtNum(budget.completion_tokens || 0)} completion (caps ${fmtNum(limits.max_prompt_tokens || 0)} / ${fmtNum(limits.max_completion_tokens || 0)})`],
    ["wall clock", `${fmtNum(limits.timeout_s || 0)}s request · ${fmtNum(limits.max_wall_clock_s || 0)}s max`],
    ["cost", fmtMoney(budget.cost_usd || 0)],
    ["assistant status", `${budget.assistant_status || "—"}${budget.fallback ? " · deterministic fallback" : ""}`],
    ["trace sha", trace.trace_sha || "—"],
  ];
  const metaList = document.createElement("div");
  metaList.className = "small mt-8";
  rows.forEach(([label, value]) => {
    const row = document.createElement("div");
    row.className = "flex between gap-8 mt-4";
    row.appendChild(domText("span", "muted", label));
    row.appendChild(domText("span", "mono tiny", value));
    metaList.appendChild(row);
  });
  meta.appendChild(metaList);
  wrap.appendChild(meta);

  const prompt = trace.prompt || {};
  const promptBlock = document.createElement("div");
  promptBlock.className = "card mt-12";
  promptBlock.appendChild(domText("div", "kicker", "Prompt"));
  promptBlock.appendChild(domText("div", "muted tiny mt-4", `${fmtNum(prompt.chars || 0)} chars · sha256 ${prompt.sha256 || "—"}`));
  promptBlock.appendChild(traceDetails("Show redacted prompt", prompt.text || ""));
  wrap.appendChild(promptBlock);

  const steps = trace.steps || [];
  const stepBlock = document.createElement("div");
  stepBlock.className = "mt-16";
  stepBlock.appendChild(domText("div", "kicker", `Steps · tool calls and decisions (${steps.length})`));
  if (!steps.length) {
    stepBlock.appendChild(domText("div", "muted small mt-8", "No agent steps were recorded for this incident."));
  }
  steps.forEach((step) => {
    const card = document.createElement("div");
    card.className = "card mb-8";
    const head = document.createElement("div");
    head.className = "flex between center wrap gap-8";
    head.appendChild(domText("span", "mono tiny", `#${step.index ?? "?"} ${step.kind || "step"} · ${step.name || ""}`));
    const bits = document.createElement("span");
    bits.className = "flex gap-6 wrap";
    bits.appendChild(domText("span", `badge ${step.status === "ok" ? "pass" : step.status === "fallback" ? "notice" : "warn"}`, step.status || "unknown"));
    bits.appendChild(domText("span", "mono tiny muted", `${fmtDuration(step.duration_s)} · ${fmtNum(step.prompt_tokens || 0)}+${fmtNum(step.completion_tokens || 0)} tok`));
    head.appendChild(bits);
    card.appendChild(head);
    card.appendChild(traceDetails("input", JSON.stringify(step.input || {}, null, 2)));
    card.appendChild(traceDetails("output", JSON.stringify(step.output || {}, null, 2)));
    stepBlock.appendChild(card);
  });
  wrap.appendChild(stepBlock);

  const contextBlock = document.createElement("div");
  contextBlock.className = "card mt-12";
  contextBlock.appendChild(domText("div", "kicker", "Bounded context"));
  contextBlock.appendChild(domText("div", "muted tiny mt-4", "The exact redacted JSON supplied to the assistant."));
  contextBlock.appendChild(traceDetails("Show context JSON", JSON.stringify(trace.context || {}, null, 2)));
  wrap.appendChild(contextBlock);

  const responseBlock = document.createElement("div");
  responseBlock.className = "card mt-12";
  responseBlock.appendChild(domText("div", "kicker", "Assistant response"));
  responseBlock.appendChild(traceDetails("Show redacted response", JSON.stringify(trace.response || {}, null, 2)));
  wrap.appendChild(responseBlock);

  const redactions = trace.redactions || [];
  const redactionBlock = document.createElement("div");
  redactionBlock.className = "card mt-12";
  redactionBlock.appendChild(domText("div", "kicker", `Redactions (${redactions.length})`));
  if (!redactions.length) {
    redactionBlock.appendChild(domText("div", "muted small mt-8", "No credential, truncation, or sensitive-event marker was found in this trace."));
  } else {
    redactions.forEach((item) => {
      const row = document.createElement("div");
      row.className = "flex between gap-8 mt-4";
      row.appendChild(domText("span", "mono tiny", item.path || "trace"));
      row.appendChild(domText("span", `badge ${item.kind === "secret" ? "fail" : "warn"}`, item.kind || "redacted"));
      redactionBlock.appendChild(row);
      if (item.detail) redactionBlock.appendChild(domText("div", "muted tiny", item.detail));
    });
  }
  redactionBlock.appendChild(domText("div", "muted tiny mt-8", trace.fallback_reason ? `Fallback reason: ${trace.fallback_reason}` : "Assistant used: no fallback was needed."));
  wrap.appendChild(redactionBlock);

  host.replaceChildren(wrap);
}

async function loadIncidentTrace(drawer, incident, current) {
  const host = $("#incident-trace-host", drawer);
  if (!host) return;
  host.replaceChildren(domText("div", "loading-line", "loading trace"));
  try {
    const trace = await api(`/assistant/incidents/${encodeURIComponent(incident.incident_id)}/trace`);
    if (!current() || !host.isConnected) return;
    state.incident.trace = trace;
    renderIncidentTrace(host, trace);
  } catch (err) {
    if (!current() || !host.isConnected) return;
    host.replaceChildren(domText("div", "notice danger", err.message || "Trace unavailable"));
  }
}

async function approveIncidentAction(incident, action) {
  const type = String(action.type || "").toUpperCase();
  if (!INCIDENT_EXECUTABLE_ACTIONS.has(type)) {
    toast(`${action.type} is advisory only; the run-actions API does not execute it`, "error", 7000);
    return;
  }
  const target = incidentTarget(action);
  const result = await modal({
    title: `Approve ${type}`,
    body: `<div><strong>${esc(type)}</strong> on ${esc(target)} for run <code class="code">${esc(incident.run_id)}</code>.</div>
      <div class="mt-8">This posts the existing run-actions API and records the approver on the action audit. The incident itself stays proposal-only; nothing executes before this confirmation.</div>
      <div class="muted small mt-8">${esc(action.reason || "")}</div>`,
    confirm: "Approve action",
    requireReason: true,
    reasonLabel: "Approval reason (recorded)",
    collect: true,
    extra: `<div class="field"><label for="approval-actor">Approved by</label><input id="approval-actor" type="text" maxlength="120" autocomplete="off" value="${esc(currentActor())}" /><div class="hint">Recorded as the action actor in the audit log. The local API has no login; this name is self-asserted, not authenticated.</div></div>`,
  });
  if (!result) return;
  const actor = String(result.values?.["approval-actor"] || "").trim();
  if (!actor) { toast("An approver name is required", "error"); return; }
  rememberActor(actor);
  const body = { type, reason: result.reason, actor, incident_id: incident.incident_id };
  if (action.trial_id) body.trial_id = action.trial_id;
  if (action.task_id) body.task_id = action.task_id;
  try {
    await api(`/runs/${encodeURIComponent(incident.run_id)}/actions`, {
      method: "POST", body, idempotencyKey: uid(),
    });
    toast(`${type} approved by ${actor}`, "ok", 7000);
    return true;
  } catch (err) {
    toast(err.message, "error", 8000);
    return false;
  }
}

async function rejectIncident(incident) {
  const result = await modal({
    title: "Reject incident recommendation",
    body: "<div>Record that this incident's recommendations were reviewed and rejected. No action is executed and the incident stays proposal-only.</div>",
    confirm: "Reject incident",
    danger: true,
    requireReason: true,
    reasonLabel: "Rejection reason (recorded)",
    collect: true,
    extra: `<div class="field"><label for="approval-actor">Rejected by</label><input id="approval-actor" type="text" maxlength="120" autocomplete="off" value="${esc(currentActor())}" /><div class="hint">Recorded on the run audit event. Nothing was executed.</div></div>`,
  });
  if (!result) return false;
  const actor = String(result.values?.["approval-actor"] || "").trim();
  if (!actor) { toast("A reviewer name is required", "error"); return false; }
  rememberActor(actor);
  try {
    await api(`/assistant/incidents/${encodeURIComponent(incident.incident_id)}:reject`, {
      method: "POST",
      body: { reason: result.reason, actor },
      idempotencyKey: uid(),
    });
    toast(`Incident rejected by ${actor}; no action executed`, "ok", 7000);
    return true;
  } catch (err) {
    toast(err.message, "error", 8000);
    return false;
  }
}

async function askAssistant({ runId, trialId = "", taskId = "", focus = "", incidentId = "", initialTab = "diagnosis" }) {
  const root = $("#drawer-root");
  if (!root) return;
  if (!runId) { toast("The assistant needs a run to diagnose", "error", 6000); return; }
  state.incident.tab = initialTab;
  state.incident.trace = null;
  const drawerGen = ++state.drawerGeneration;
  root.innerHTML = `<div class="scrim show"></div><div class="drawer" role="dialog" aria-modal="true"><div class="loading-line"><span class="spinner"></span> asking the incident assistant</div><div class="drawer-body"><div class="muted small">The configured assistant reads a bounded, redacted incident context. This can take up to its configured budget. It cannot execute an action or edit a task, verifier, score, or measurement.</div></div></div>`;
  const drawer = $(".drawer", root);
  if (!drawer) return;
  requestAnimationFrame(() => { if (drawer.isConnected) drawer.classList.add("show"); });
  $(".scrim", root)?.addEventListener("click", closeOverlay);
  const current = () => drawerGen === state.drawerGeneration && drawer.isConnected;

  let incident;
  try {
    if (incidentId) {
      incident = await api(`/assistant/incidents/${encodeURIComponent(incidentId)}`);
    } else {
      const body = { run_id: runId };
      if (trialId) body.trial_id = trialId;
      if (taskId) body.task_id = taskId;
      if (focus) body.focus = String(focus).slice(0, 1000);
      incident = await api("/assistant/incidents", { method: "POST", body, idempotencyKey: uid() });
    }
  } catch (err) {
    if (!current()) return;
    drawer.innerHTML = `<div class="drawer-head"><div><div class="kicker">Assistant incident</div><h2>Diagnosis unavailable</h2></div><button class="drawer-close" data-close aria-label="Close">×</button></div><div class="drawer-body"><div class="notice danger">${esc(err.message || String(err))}</div><div class="muted small mt-12">No action was executed. Fix the API/assistant configuration and ask again.</div></div>`;
    $$("[data-close]", drawer).forEach((b) => b.addEventListener("click", closeOverlay));
    return;
  }
  if (!current()) return;
  state.incident.current = incident;

  const render = () => {
    if (!current()) return;
    const tabs = [["diagnosis", "Diagnosis"], ["evidence", "Evidence"], ["actions", `Actions${(incident.diagnosis?.recommended_actions || []).length ? ` (${incident.diagnosis.recommended_actions.length})` : ""}`], ["trace", "Trace"]];
    const fallback = incident.status === "FALLBACK";
    drawer.innerHTML = `
      <div class="drawer-head">
        <div><div class="kicker">Assistant incident</div><h2>${esc(incident.incident_id)}</h2>
          <div class="flex gap-6 mt-8 wrap">${badge(incident.status)}<span class="badge plain">${esc(incident.mode)}</span><span class="badge notice">proposal only</span><span class="badge ${fallback ? "warn" : "pass"}">confidence ${incidentPct(incident.diagnosis?.confidence)}</span></div>
          <div class="muted tiny mt-6">run ${esc(incident.run_id)}${incident.trial_id ? ` · trial ${esc(short(incident.trial_id, 20))}` : ""}${incident.task_id ? ` · task ${esc(incident.task_id)}` : ""} · ${relTime(incident.created_at)}</div>
        </div>
        <button class="drawer-close" data-close aria-label="Close">×</button>
      </div>
      <div class="drawer-tabs">${tabs.map(([id, label]) => `<button class="${state.incident.tab === id ? "active" : ""}" data-incident-tab="${id}">${label}</button>`).join("")}</div>
      <div class="drawer-body">
        <div class="notice info mb-16"><div><strong>Proposal only · no auto-execution.</strong> This diagnosis is stored audit evidence, not an executed repair. Approving a recommendation uses the existing run-actions API and records who approved it.</div></div>
        <div id="incident-body">${state.incident.tab === "evidence" ? incidentEvidenceView(incident) : state.incident.tab === "actions" ? incidentActionsView(incident) : state.incident.tab === "trace" ? '<div id="incident-trace-host"><div class="loading-line"><span class="spinner"></span> loading trace</div></div>' : incidentDiagnosisView(incident)}</div>
      </div>`;
    $$("[data-close]", drawer).forEach((b) => b.addEventListener("click", closeOverlay));
    $$("[data-incident-tab]", drawer).forEach((b) => b.addEventListener("click", () => {
      if (!current()) return;
      state.incident.tab = b.dataset.incidentTab;
      render();
    }));
    $$("[data-incident-approve]", drawer).forEach((b) => b.addEventListener("click", async () => {
      const action = (incident.diagnosis?.recommended_actions || [])[Number(b.dataset.incidentApprove)];
      if (!action) return;
      b.disabled = true;
      const approved = await approveIncidentAction(incident, action);
      if (!current()) return;
      if (approved) {
        try { incident = await api(`/assistant/incidents/${encodeURIComponent(incident.incident_id)}`); state.incident.current = incident; } catch { /* keep prior view */ }
        render();
        if (state.route === "run" || state.route === "trial") renderRunShell();
      } else b.disabled = false;
    }));
    $("[data-incident-reject]", drawer)?.addEventListener("click", async () => {
      const rejected = await rejectIncident(incident);
      if (!current()) return;
      if (rejected) {
        try { incident = await api(`/assistant/incidents/${encodeURIComponent(incident.incident_id)}`); state.incident.current = incident; } catch { /* keep prior view */ }
        render();
      }
    });
    $("[data-incident-refresh]", drawer)?.addEventListener("click", () => {
      if (current()) askAssistant({ runId: incident.run_id, trialId: incident.trial_id || "", taskId: incident.task_id || "", focus: incident.request?.focus || "" });
    });
    if (state.incident.tab === "trace") loadIncidentTrace(drawer, incident, current);
  };
  render();
}

/* ------------------------------------------------------------------ */
/* run incident list + entry points                                   */
/* ------------------------------------------------------------------ */
function viewAssistantIncidents() {
  return `<div class="flex between center mb-16 wrap gap-12">
    <div><div class="kicker">Assistant incident copilot</div><div class="card-sub">Ask the configured assistant to diagnose this run from a bounded, redacted context. Every result is proposal-only; approval goes through the existing run-actions API and records the approver.</div></div>
    <button class="btn btn-small btn-primary" data-ask-assistant>Ask assistant</button>
  </div>
  <div id="run-incidents-host"><div class="loading-line"><span class="spinner"></span> loading incidents</div></div>`;
}

async function loadRunIncidents(host) {
  const incidentHost = host ? $("#run-incidents-host", host) : null;
  if (!incidentHost) return;
  const runId = state.run?.run_id;
  if (!runId) return;
  try {
    const data = await api(`/assistant/incidents?run_id=${encodeURIComponent(runId)}&limit=50`);
    if (!incidentHost.isConnected) return;
    state.incidents = data.items || [];
    incidentHost.innerHTML = state.incidents.length ? `<div class="grid cols-2">${state.incidents.map((item) => `<div class="card">
      <div class="flex between center wrap gap-8"><div><div class="kicker">${esc(item.mode)}</div><div class="card-sub mono tiny">${esc(item.incident_id)}</div></div>
        <div class="flex gap-6 wrap">${badge(item.status)}<span class="badge notice">proposal only</span></div></div>
      <div class="small mt-8">${esc(item.diagnosis?.summary || "")}</div>
      <div class="muted tiny mt-6">severity ${esc(item.diagnosis?.severity || "info")} · confidence ${incidentPct(item.diagnosis?.confidence)} · ${relTime(item.created_at)}${item.trial_id ? ` · trial ${esc(short(item.trial_id, 16))}` : ""}</div>
      <div class="flex gap-6 mt-10 wrap"><button class="btn btn-small" data-incident-open="${esc(item.incident_id)}">Open diagnosis</button><button class="btn btn-small" data-incident-open="${esc(item.incident_id)}" data-incident-open-tab="trace">Trace</button><button class="btn btn-small" data-ask-assistant>Ask again</button></div>
    </div>`).join("")}</div>` : `<div class="empty"><h3>No incident diagnosis yet</h3><p>Ask the assistant to diagnose this run. The result is a proposal that you review before any action is executed.</p><button class="btn btn-primary" data-ask-assistant>Ask assistant</button></div>`;
    $$("[data-incident-open]", incidentHost).forEach((b) => b.addEventListener("click", () => {
      askAssistant({ runId, incidentId: b.dataset.incidentOpen, initialTab: b.dataset.incidentOpenTab || "diagnosis" });
    }));
    $$("[data-ask-assistant]", incidentHost).forEach((b) => b.addEventListener("click", () => askAssistant({ runId })));
  } catch (err) {
    if (incidentHost.isConnected) incidentHost.innerHTML = `<div class="notice danger"><div>${esc(err.message)}</div></div>`;
  }
}

function bindAskAssistant(root = document) {
  $$("[data-ask-assistant]", root).forEach((b) => {
    if (b.dataset.askBound) return;
    b.dataset.askBound = "1";
    b.addEventListener("click", () => {
      const runId = b.dataset.askRun || state.run?.run_id || "";
      const trialId = b.dataset.askTrial || "";
      askAssistant({ runId, trialId });
    });
  });
}

function renderOnboard(gen = state.generation) {
  const w = state.wizard;
  const app = pageHost(gen);
  if (!app) return;
  const step = w.harness ? (w.harness.status === "frozen" ? 4 : 3) : w.source ? 2 : 1;
  app.innerHTML = `
    <div class="page-head"><div><div class="eyebrow">Hands-off onboarding</div><h1>Connect a harness</h1><div class="sub">Benchy clones the exact commit, inventories the repo, proposes a headless manifest, and runs nine deterministic gates. The agent never writes the repo, tests, or verifier.</div></div><div class="flex gap-8"><a class="btn" href="#/harnesses">All harnesses</a></div></div>
    <div class="stepper">${[["1", "Connect"], ["2", "Review"], ["3", "Gates"], ["4", "Freeze"]].map(([n, label], i) => `<div class="step ${step === i + 1 ? "active" : step > i + 1 ? "done" : ""}"><span class="n">${step > i + 1 ? "✓" : n}</span>${label}</div>`).join("")}</div>
    <div id="wizard-host">${wizardView(step)}</div>
  `;
  bindWizard(step);
}

function wizardView(step) {
  const w = state.wizard;
  if (w.busy) {
    return `<div class="panel panel-body"><div class="loading-line"><span class="spinner"></span> ${esc(w.busyLabel || "working")}…</div><div class="muted small">Onboarding runs in this process. Cloning, installing, and the smoke task can take a minute. Gate logs are kept as evidence.</div></div>`;
  }
  if (step === 1) {
    return `<div class="split-even">
      <div class="card">
        <div class="card-title">Repository</div><div class="card-sub mb-16">Public HTTPS URL, exact commit recommended. For a private repo use a token-backed mirror in v2.</div>
        <div class="field"><label for="repo-url">Repository URL</label><input id="repo-url" type="text" placeholder="https://github.com/org/harness" value="${esc(w.repoUrl || "")}" /><div class="hint">Fixture: <button class="link" style="background:none;border:0;padding:0" data-fixture>use the demo harness</button> · no network required.</div></div>
        <div class="form-row"><div class="field"><label for="repo-commit">Commit / branch</label><input id="repo-commit" type="text" placeholder="40-hex SHA, branch, or empty for HEAD" value="${esc(w.commit || "")}" /></div><div class="field"><label for="repo-subdir">Subdirectory</label><input id="repo-subdir" type="text" value="${esc(w.subdir || ".")}" /></div></div>
        <div class="field"><label for="repo-family">Benchmark family hint</label><select id="repo-family"><option value="terminal-bench">Terminal-Bench</option><option value="swe-bench">SWE-bench</option><option value="custom">Custom suite</option></select><div class="hint">A hint only; gates decide what the manifest can run.</div></div>
        <button class="btn btn-primary" id="scan-btn">Scan repository</button>
      </div>
      <div class="card">
        <div class="kicker">What onboarding does</div>
        <ol class="muted small" style="padding-left:18px;line-height:1.9">
          <li>Clone the exact commit into a probe sandbox.</li>
          <li>Inventory README, package files, entrypoints, CI, env names.</li>
          <li>Bounded agent proposes install, entrypoint, headless flags, model contract, artifacts, resources.</li>
          <li>Nine required gates run: clone, install, reproducible build, headless boot, one task, gateway transcript, clean exit, no task mutation, resources.</li>
          <li>Freeze only when every required gate passes.</li>
        </ol>
        <div class="notice info mt-16"><div><strong>Agents propose, gates dispose.</strong> A prompt injection cannot grant a missing tool: the write, test-edit, verifier-edit, gold-read, and control-plane verbs do not exist.</div></div>
        <div class="notice warn mt-8"><div><strong>Local process mode is not a security boundary.</strong> Docker mode is the isolated runtime. The run report labels which runtime was used.</div></div>
      </div>
    </div>`;
  }
  const h = w.harness;
  const gates = h.gates || h.gate_report?.checks || [];
  const passed = h.status === "frozen" || h.status === "gated";
  const manifestText = JSON.stringify(h.manifest || {}, null, 2);
  if (step === 2 || step === 3 || step === 4) {
    return `<div class="split">
      <div>
        <div class="card">
          <div class="flex between center wrap gap-8"><div><div class="kicker">Manifest</div><div class="card-title">${esc(h.name)} <span class="faint">${esc(h.version)}</span></div><div class="card-sub">${esc(h.manifest_id)} · ${esc(h.status)}</div></div><div class="confidence" style="min-width:170px"><span class="small">${Math.round((h.confidence || 0) * 100)}% confidence</span><div class="bar"><i style="width:${Math.round((h.confidence || 0) * 100)}%"></i></div></div></div>
          <div class="flex gap-8 mt-16 wrap">${badge(h.status)} ${h.manifest?.capabilities?.network ? '<span class="badge plain">network</span>' : '<span class="badge plain">no egress</span>'} <span class="badge plain">${esc(h.manifest?.headless?.stdin || "closed")} stdin</span><span class="badge plain">${esc(h.engine || "process")}</span></div>
          ${h.unresolved?.length ? `<div class="notice warn mt-16"><div>${h.unresolved.map(esc).join("<br/>")}</div></div>` : ""}
          ${h.unsupported_reason ? `<div class="notice danger mt-16"><div><strong>Unsupported:</strong> ${esc(h.unsupported_reason)}</div></div>` : ""}
        </div>
        <div class="card mt-16">
          <div class="flex between center"><div class="kicker">Proposed manifest</div><button class="btn btn-small" id="edit-manifest">${w.edit ? "Cancel edit" : "Edit JSON"}</button></div>
          ${w.edit ? `<textarea id="manifest-edit" class="mt-8" spellcheck="false" aria-label="Harness manifest JSON">${esc(manifestText)}</textarea><div class="flex gap-8 mt-8"><button class="btn btn-primary btn-small" id="retry-gates">Save & re-run gates</button><span class="muted tiny">A human edit is allowed; the agent cannot edit benchmark content.</span></div>` : `<pre class="codeblock mt-8" style="max-height:310px">${esc(manifestText.slice(0, 16000))}</pre>`}
        </div>
        <div class="card mt-16"><div class="kicker">Onboarding report</div><div class="mt-8">${mdToHtml(h.report_md || "")}</div></div>
      </div>
      <div>
        <div class="card">
          <div class="flex between center"><div class="kicker">Required gates</div><span class="badge ${passed ? "pass" : "fail"}">${passed ? "all passed" : "blocked"}</span></div>
          <div class="gate-list mt-12">${gates.map((g) => `<div class="gate-row" data-gate="${esc(g.id || g.gate_id)}" style="cursor:pointer" title="Open gate log"><span class="gate-dot ${esc(g.status)}">${g.status === "pass" ? "✓" : g.status === "fail" ? "×" : "·"}</span><div><div class="gate-name">${esc(g.id || g.gate_id)} ${g.required ? "" : '<span class="faint">(optional)</span>'}</div><div class="gate-detail">${esc(g.detail || "")}</div></div></div>`).join("") || '<div class="muted small">No gate report.</div>'}</div>
        </div>
        <div class="card mt-16">
          <div class="kicker">Source</div>
          <div class="small mt-8"><div class="flex between gap-8"><span class="muted">repo</span><span class="mono tiny truncate">${esc(w.source?.repo_url || "")}</span></div><div class="flex between gap-8 mt-4"><span class="muted">commit</span><span class="mono tiny">${short(w.source?.commit, 16)}</span></div><div class="flex between gap-8 mt-4"><span class="muted">license</span><span class="mono tiny">${esc(w.source?.license || "unknown")}</span></div></div>
          <button class="btn btn-small mt-12" data-copy="${esc(w.source?.commit || "")}">Copy commit</button>
        </div>
        <div class="card mt-16">
          <div class="kicker">Next</div>
          ${h.status === "frozen" ? `<div class="notice ok mt-8"><div>Manifest frozen. It is immutable and can be cited by a run.</div></div><a class="btn btn-primary btn-wide mt-12" href="#/new-run?harness=${encodeURIComponent(h.manifest_id)}&benchmark=${encodeURIComponent(w.benchmark || "")}">Create a run →</a>` : h.status === "gated" ? `<button class="btn btn-primary btn-wide" id="freeze-btn">Freeze manifest</button><div class="muted tiny mt-8">Freezing records the content hash and enables benchmark selection.</div>` : `<div class="notice danger mt-8"><div>The manifest did not pass all required gates. Edit it and re-run gates, or choose another commit.</div></div><button class="btn btn-wide mt-12" id="retry-only">Re-run gates</button>`}
          <a class="btn btn-ghost btn-wide mt-8" href="#/onboard" id="restart-wizard">Scan another repo</a>
        </div>
      </div>
    </div>`;
  }
  return "";
}

function bindWizard(step) {
  const w = state.wizard;
  $("[data-fixture]")?.addEventListener("click", () => { $("#repo-url").value = "fixture://demo-harness"; });
  $("#scan-btn")?.addEventListener("click", scanRepo);
  $("#edit-manifest")?.addEventListener("click", () => { w.edit = !w.edit; renderOnboard(); });
  $("#retry-gates")?.addEventListener("click", async () => {
    try {
      const manifest = JSON.parse($("#manifest-edit").value);
      await retryGates(manifest);
    } catch (err) { toast("Manifest is not valid JSON: " + err.message, "error"); }
  });
  $("#retry-only")?.addEventListener("click", () => retryGates(null));
  $("#freeze-btn")?.addEventListener("click", freezeHarness);
  $$("[data-gate]", document).forEach((row) => row.addEventListener("click", async () => {
    try {
      const response = await fetch(`${API}/harnesses/${encodeURIComponent(w.harness.manifest_id)}/gates/${encodeURIComponent(row.dataset.gate)}`);
      const text = await response.text();
      await modal({ title: `Gate ${row.dataset.gate}`, body: `<pre class="codeblock" style="max-height:460px">${esc(text)}</pre>`, confirm: "Close", cancel: "Close" });
    } catch (err) { toast(err.message, "error"); }
  }));
  $("#restart-wizard")?.addEventListener("click", (e) => { e.preventDefault(); state.wizard = { step: 1, source: null, agent: null, harness: null, busy: false, edit: false }; renderOnboard(); });
}

async function scanRepo() {
  const w = state.wizard;
  const gen = state.generation;
  const repo = $("#repo-url").value.trim();
  if (!repo) { toast("Repository URL is required", "error"); return; }
  w.repoUrl = repo; w.commit = $("#repo-commit").value.trim(); w.subdir = $("#repo-subdir").value.trim() || "."; w.family = $("#repo-family").value;
  w.busy = true; w.busyLabel = "cloning and onboarding";
  renderOnboard(gen);
  try {
    const source = await api("/sources", { method: "POST", body: { repo_url: repo, commit: w.commit, subdir: w.subdir }, idempotencyKey: uid() });
    if (!isCurrent(gen)) return;
    w.source = source;
    w.busyLabel = "scanning and running gates";
    renderOnboard(gen);
    const scan = await api("/harnesses:scan", { method: "POST", body: { source_id: source.source_id, benchmark_family: w.family, hints: {} }, idempotencyKey: uid() });
    if (!isCurrent(gen)) return;
    w.agent = scan;
    const harness = await api(`/harnesses/${encodeURIComponent(scan.harness_id)}`);
    if (!isCurrent(gen)) return;
    w.harness = harness;
    w.busy = false;
    toast(scan.gates_passed ? "Gates passed — review and freeze" : "Onboarding finished with failed gates", scan.gates_passed ? "ok" : "error", 6000);
  } catch (err) {
    if (!isCurrent(gen)) return;
    w.busy = false;
    toast(err.message, "error", 8000);
  }
  if (isCurrent(gen)) renderOnboard(gen);
}

async function retryGates(manifest) {
  const w = state.wizard;
  const gen = state.generation;
  w.busy = true; w.busyLabel = "re-running gates"; renderOnboard(gen);
  try {
    const body = { reason: "manual edit", manifest };
    const harness = await api(`/harnesses/${encodeURIComponent(w.harness.manifest_id)}:retry-gates`, { method: "POST", body, idempotencyKey: uid() });
    if (!isCurrent(gen)) return;
    w.harness = harness;
    w.edit = false;
    toast(harness.status === "gated" ? "Gates passed" : "Gates still failing", harness.status === "gated" ? "ok" : "error", 6000);
  } catch (err) { if (isCurrent(gen)) toast(err.message, "error", 7000); }
  if (!isCurrent(gen)) return;
  w.busy = false; renderOnboard(gen);
}

async function freezeHarness() {
  const w = state.wizard;
  const gen = state.generation;
  try {
    const harness = await api(`/harnesses/${encodeURIComponent(w.harness.manifest_id)}:freeze`, { method: "POST", body: { reason: "all required gates passed" }, idempotencyKey: uid() });
    if (!isCurrent(gen)) return;
    w.harness = harness;
    toast("Manifest frozen", "ok");
    renderOnboard(gen);
  } catch (err) { if (isCurrent(gen)) toast(err.message, "error", 7000); }
}

/* ------------------------------------------------------------------ */
/* guided evaluation setup (#/setup)                                  */
/* ------------------------------------------------------------------ */
const SETUP_STEP_LABELS = ["Repository", "Benchmark", "Model", "Assistant", "Review"];
// Server-owned setup job phases (benchy/setup.py SETUP_PHASES). The UI never
// invents a phase: it renders session.job.phase from the API.
const SETUP_PHASE_ORDER = ["resolving", "cloning", "gates", "freeze", "plan", "queued"];
const SETUP_PHASE_LABELS = {
  resolving: "Resolve repository and exact commit",
  cloning: "Clone or check out the resolved commit",
  gates: "Run onboarding gates",
  freeze: "Freeze the gated harness",
  plan: "Plan the run",
  queued: "Queue the run for the worker",
};

function resetSetupState() {
  stopSetupPoll();
  const options = state.setup.options;
  const optionsAt = state.setup.optionsAt;
  state.setup = {
    step: 1, options, optionsAt, optionsError: "", optionsPromise: null,
    form: blankSetupForm(), sessionId: "", session: null,
    editMode: false,
    starting: false, creating: false, startError: "", formError: "", errorFields: {},
    startedAt: 0, poll: null, pollSession: "", focusStep: false,
    resumeLoading: false, resumeError: "", finished: false,
    test: { loading: false, result: null, error: "" },
  };
  ensureSetupDefaults();
}

function ensureSetupDefaults() {
  const s = state.setup;
  const opts = s.options;
  if (!opts) return;
  const form = s.form;
  const providers = opts.providers || [];
  if (!form.provider || !providers.some((p) => p.id === form.provider)) {
    const configured = providers.filter((p) => p.model_count > 0);
    // Prefer a provider that offers a real model. The fixture provider is only
    // chosen when nothing else is configured, and its arm is still left empty
    // below (the fixture is never pre-selected as the model under test).
    const real = configured.filter((p) => (p.models || []).some((m) => !isFixtureModel(m)));
    const chosen = real[0] || configured[0]
      || providers.find((p) => p.id === "openai-compatible") || providers[0];
    form.provider = chosen?.id || "";
  }
  const provider = providers.find((p) => p.id === form.provider);
  const models = provider?.models || [];
  if (!form.modelRef) {
    // Never pre-select the fixture arm: on a fresh install it is the only
    // model, and defaulting to it would let Continue start a fixture run
    // without the operator choosing an arm. A real endpoint model may be
    // offered; with none the arm stays empty and step 3 refuses with
    // "A model id is required." until one is chosen explicitly (CLI parity).
    const preferred = models.find((m) => !isFixtureModel(m));
    if (preferred) form.modelRef = preferred.ref || preferred.model_id;
    // Keep the configured-model branch when the provider has models, so the
    // panel cannot silently flip to the free-text "Other model id" input.
    form.modelMode = models.length ? "configured" : "custom";
  }
  if (!form.baseUrl) form.baseUrl = provider?.base_url || "";
  if (!form.apiKeyEnv) form.apiKeyEnv = provider?.api_key_env || "";
  if (!form.benchmarkIds.length && (opts.benchmark_versions || []).length) {
    const versions = opts.benchmark_versions || [];
    // Prefer a healthy Terminal-Bench-style suite for the default fixture/demo
    // harness; the first healthy suite may be patch-mode and not executable by
    // that harness.
    const first = versions.find((v) => v.health === "healthy" && /terminal-bench/i.test(`${v.benchmark_id} ${v.benchmark_name}`))
      || versions.find((v) => v.health === "healthy")
      || versions[0];
    form.benchmarkIds = [first.benchmark_version_id];
    form.taskIds = (first.tasks || []).map((task) => task.task_id);
  }
}

function setupFormFromSession(session) {
  const form = blankSetupForm();
  const model = session?.model || {};
  const budget = session?.budget || {};
  form.repoUrl = session?.repo?.repo_url || "";
  form.commit = session?.repo?.commit || "";
  form.subdir = session?.repo?.subdir || ".";
  form.benchmarkIds = [...(session?.benchmark_version_ids || [])];
  form.scope = session?.scope || "full";
  form.taskIds = [...(session?.requested_task_ids || [])];
  form.provider = model.provider || "";
  form.modelRef = model.model_ref || model.model_id || "";
  form.modelMode = (state.setup.options?.models || []).some((item) => item.ref === form.modelRef) ? "configured" : "custom";
  form.baseUrl = model.base_url || "";
  form.apiKeyEnv = model.api_key_env || "";
  form.useEnvKey = Boolean(model.api_key_env);
  form.apiKey = "";
  form.assistantHarness = session?.assistant_harness?.id || "builtin";
  form.trialsPerTask = Number(session?.trials_per_task || 1);
  form.verificationRepeats = Number(session?.verification_repeats || 2);
  form.maxUsd = budget.max_usd ?? null;
  form.maxWallClockS = budget.max_wall_clock_s ?? null;
  return form;
}

function setupProvider() {
  return (state.setup.options?.providers || []).find((p) => p.id === state.setup.form.provider) || null;
}

function setupSelectedVersions() {
  const wanted = new Set(state.setup.form.benchmarkIds || []);
  return (state.setup.options?.benchmark_versions || []).filter((v) => wanted.has(v.benchmark_version_id));
}

function setupVersionTasks() {
  const rows = [];
  setupSelectedVersions().forEach((version) => {
    (version.tasks || []).forEach((task) => {
      rows.push({
        task_id: task.task_id,
        health: task.health || version.health || "unknown",
        verifier_mode: task.verifier_mode || version.verifier_mode,
        benchmark_version_id: version.benchmark_version_id,
        benchmark_name: version.benchmark_name,
      });
    });
  });
  return rows;
}

function setupEstimated() {
  const form = state.setup.form;
  const versions = setupSelectedVersions();
  let taskRows = 0;
  if (form.scope === "subset") {
    const selected = new Set(form.taskIds || []);
    taskRows = setupVersionTasks().filter((row) => selected.has(row.task_id)).length;
  } else {
    taskRows = versions.reduce((n, version) => n + Number(version.task_count || 0), 0);
  }
  const trials = Math.max(1, Number(form.trialsPerTask || 1));
  return { versions: versions.length, tasks: taskRows, trials: taskRows * trials, models: 1 };
}

function selectedSetupModel() {
  const models = state.setup.options?.models || [];
  return models.find((m) => m.ref === state.setup.form.modelRef) || null;
}

function setupConcurrencyPreview() {
  const form = state.setup.form;
  const capacity = state.setup.options?.capacity || {};
  const resolution = capacity.concurrency || {};
  const chosen = form.concurrency === null || form.concurrency === undefined || form.concurrency === ""
    ? null
    : Number(form.concurrency);
  const recommended = Number(resolution.recommended ?? resolution.concurrency ?? capacity.suggested_concurrency ?? 0);
  if (chosen) {
    return {
      value: chosen,
      source: "explicit",
      recommended,
      reason: `explicit choice: ${chosen} concurrent trial(s); the capacity recommendation (${recommended}) is recorded but never applied`,
    };
  }
  return {
    value: Number(resolution.concurrency ?? capacity.suggested_concurrency ?? 0),
    source: resolution.source || "recommended",
    recommended,
    reason: resolution.reason || capacity.suggested_concurrency_reason || "Capacity is read from /setup/options.",
  };
}

function setupNeedsOverrides() {
  const form = state.setup.form;
  const model = selectedSetupModel();
  return form.modelMode === "custom"
    || !model
    || model.provider !== form.provider
    || !!form.apiKey
    || (form.useEnvKey && !!form.apiKeyEnv);
}

/* The test-connection button is disabled only when the request has no honest
 * meaning (no provider/model, or a new endpoint without a base URL). A missing
 * key is not disabled: the API probes without Authorization and classifies a
 * 401, which is more useful than hiding the action. */
function setupTestDisabledReason() {
  const f = state.setup.form;
  const provider = setupProvider();
  const model = selectedSetupModel();
  if (!f.provider) return "Select a provider first.";
  if (!(model?.model_id || f.modelRef)) return "Choose or enter a model id.";
  if (f.useEnvKey && !/^[A-Za-z_][A-Za-z0-9_]*$/.test(f.apiKeyEnv || "")) {
    return "Enter a valid environment variable name, or untick the environment option.";
  }
  if (!model?.endpoint_id && !(f.baseUrl || provider?.base_url)) {
    return "A base URL is required before testing a new endpoint.";
  }
  return "";
}

function setupConnectionPayload() {
  const f = state.setup.form;
  const provider = setupProvider();
  const model = selectedSetupModel();
  const body = {
    provider: f.provider,
    model_id: model?.model_id || f.modelRef,
    timeout_s: 10,
  };
  if (model?.endpoint_id && f.modelMode === "configured") body.endpoint_id = model.endpoint_id;
  if (!body.endpoint_id) body.base_url = f.baseUrl || provider?.base_url || "";
  if (f.useEnvKey) body.api_key_env = f.apiKeyEnv;
  else if (f.apiKey) body.api_key = f.apiKey;
  return body;
}

function setupTestNotice() {
  const test = state.setup.test || {};
  if (test.loading) {
    return `<div class="notice info mt-8" id="setup-test-status" role="status"><div><span class="spinner"></span> Testing the catalog and one minimal chat completion…</div></div>`;
  }
  if (test.error) {
    return `<div class="notice danger mt-8" id="setup-test-status" role="alert"><div><strong>Connection test could not run.</strong><div class="mt-4">${esc(test.error)}</div></div></div>`;
  }
  const r = test.result;
  if (!r) return "";
  const cls = r.ok ? (r.verdict === "warn" ? "warn" : "ok") : "danger";
  const keyLabel = r.key?.present
    ? (r.key.source === "pasted" ? "pasted key used for this test only" : `key source ${r.key.source}`)
    : "no key (unauthenticated probe)";
  return `<div class="notice ${cls} mt-8" id="setup-test-status" role="status">
    <div>
      <strong>${esc(r.title || (r.ok ? "Connection OK" : "Connection failed"))}</strong>
      <div class="mt-4">${esc(r.detail || "")}</div>
      ${r.action ? `<div class="mt-4 small"><strong>Next:</strong> ${esc(r.action)}</div>` : ""}
      <div class="muted tiny mt-4">${esc(r.provider || "")} · ${esc(r.model_id || "")} · ${esc(r.base_url || "")} · ${esc(keyLabel)}${r.http_status ? ` · HTTP ${esc(String(r.http_status))}` : ""}${r.failure_class ? ` · ${esc(r.failure_class)}` : ""}</div>
      ${(r.warnings || []).length ? `<ul class="mt-4 small">${r.warnings.map((warning) => `<li>${esc(warning)}</li>`).join("")}</ul>` : ""}
    </div>
  </div>`;
}

function setupWarnings() {
  const form = state.setup.form;
  const provider = setupProvider();
  const model = selectedSetupModel();
  const assistant = (state.setup.options?.assistant_harnesses || []).find((a) => a.id === form.assistantHarness);
  const warnings = [];
  if (provider && provider.id !== "benchy-fake" && !provider.key_present && !model?.key_present && !form.apiKey && !(form.useEnvKey && form.apiKeyEnv)) {
    warnings.push("No API key is configured for this provider. If the endpoint requires auth, add a key or an environment variable name.");
  }
  if (assistant && (assistant.available === false || !(assistant.available ?? assistant.installed))) warnings.push(`${assistant.unavailable_reason || assistant.label + " is not installed on this host."} Onboarding will record the selection and use the deterministic scanner.`);
  setupSelectedVersions().forEach((version) => {
    if (version.health && version.health !== "healthy") warnings.push(`${version.benchmark_name} @${version.version} is marked ${version.health}; the planner may exclude tasks with evidence.`);
  });
  if (form.modelMode === "custom" || (model && model.provider !== form.provider)) warnings.push("A custom model endpoint is created for this session. If its price is not registered, cost is reported as unknown — never $0.00.");
  if (model && isFixtureModel(model)) warnings.push("The selected fixture model is not a measurement: the run is badged a fixture, and its report says it is not a benchmark measurement.");
  return warnings;
}

function setupErrorNotice() {
  const s = state.setup;
  const error = s.formError || s.startError;
  if (!error) return "";
  const fields = s.errorFields || {};
  const rows = Object.entries(fields).map(([key, value]) => `<div class="flex between gap-8 mt-4"><span class="mono tiny">${esc(key)}</span><span class="small">${esc(String(value))}</span></div>`).join("");
  return `<div class="notice danger mt-16" role="alert"><div><strong>${s.formError ? "Check the form" : "Could not start the evaluation"}</strong><div class="mt-4">${esc(error)}</div>${rows}</div></div>`;
}

async function renderSetup(sessionId = "") {
  const gen = state.generation;
  const s = state.setup;
  if (sessionId && s.sessionId && s.sessionId !== sessionId) {
    s.session = null;
  }
  if (sessionId && !s.session) {
    await renderSetupSession(sessionId, gen);
    return;
  }
  if (!sessionId) {
    if (s.sessionId || s.session) resetSetupState();
    if (!s.options) {
      const app = pageHost(gen);
      if (app) app.innerHTML = `<div class="loading-line"><span class="spinner"></span> loading setup options</div>`;
      try { await loadSetupOptions(); } catch { /* rendered below */ }
      if (!isCurrent(gen) || state.route !== "setup") return;
    }
    ensureSetupDefaults();
  }
  const app = pageHost(gen);
  if (!app) return;
  if (s.optionsError && !s.options) {
    app.innerHTML = `<div class="empty"><div class="icon">!</div><h3>Setup options unavailable</h3><p>${esc(s.optionsError)}</p><button class="btn" id="setup-retry-options">Retry</button><a class="btn" href="#/">Overview</a></div>`;
    $("#setup-retry-options")?.addEventListener("click", async () => {
      try { await loadSetupOptions(true); if (isCurrent(gen)) renderSetup(s.sessionId); }
      catch (err) { toast(err.message, "error"); }
    });
    return;
  }
  if (s.sessionId && ["failed", "cancelled"].includes(s.session?.status) && !s.starting && !s.editMode) {
    await renderSetupSession(s.sessionId, gen);
    return;
  }
  const starting = s.starting || s.creating || s.session?.status === "starting";
  const editing = Boolean(s.editMode && s.sessionId);
  const step = s.step;
  app.innerHTML = `
    <div class="page-head setup-page-head">
      <div><div class="eyebrow">Guided evaluation</div><h1>${editing ? "Edit saved setup" : "Start an evaluation"}</h1><div class="sub">${editing ? "The same saved session is updated in place, revalidated, and audited. Its session id does not change." : "Repository → benchmark → model → assistant → review. Benchy resolves the exact commit, runs deterministic onboarding gates, freezes the harness, and starts a measured run."}</div></div>
      <div class="flex gap-8 wrap"><a class="btn" href="#/runs">Runs</a><a class="btn btn-ghost" href="#/onboard">Manual onboarding</a></div>
    </div>
    <div class="stepper setup-stepper" aria-label="Setup steps">
      ${SETUP_STEP_LABELS.map((label, index) => {
        const number = index + 1;
        const stateClass = starting || number < step ? "done" : number === step ? "active" : "";
        return `<button type="button" class="step ${stateClass}" ${number < step && !starting ? `data-setup-goto="${number}"` : "disabled"} ${number === step ? 'aria-current="step"' : ""}><span class="n">${number < step || starting ? "✓" : number}</span><span>${label}</span></button>`;
      }).join("")}
    </div>
    <div class="setup-layout">
      <div class="setup-main">
        ${starting ? setupStartingView() : setupStepView(step)}
        ${starting ? "" : setupErrorNotice()}
      </div>
      <aside class="setup-aside">
        ${setupAside()}
      </aside>
    </div>
  `;
  if (starting) {
    beginSetupPolling(s.sessionId, gen);
    bindSetupCancel(s.sessionId);
    return;
  }
  bindSetupStep(step);
  if (s.focusStep) {
    s.focusStep = false;
    requestAnimationFrame(() => $("#setup-panel-title")?.focus());
  }
}

function setupStepView(step) {
  if (step === 1) return setupRepoView();
  if (step === 2) return setupBenchmarkView();
  if (step === 3) return setupModelView();
  if (step === 4) return setupAssistantView();
  return setupReviewView();
}

function setupAside() {
  const s = state.setup;
  const est = setupEstimated();
  const options = s.options || {};
  const capacity = options.capacity;
  const concurrency = setupConcurrencyPreview();
  const provider = setupProvider();
  const model = selectedSetupModel();
  return `<div class="card setup-summary">
    <div class="kicker">Selection</div>
    <div class="small mt-8">
      <div class="flex between gap-8"><span class="muted">repository</span><span class="mono tiny truncate">${esc(s.form.repoUrl || "not set")}</span></div>
      <div class="flex between gap-8 mt-4"><span class="muted">benchmarks</span><span class="mono">${est.versions}</span></div>
      <div class="flex between gap-8 mt-4"><span class="muted">task rows</span><span class="mono">${est.tasks}</span></div>
      <div class="flex between gap-8 mt-4"><span class="muted">estimated trials</span><span class="mono">${est.trials}</span></div>
      <div class="flex between gap-8 mt-4"><span class="muted">concurrency</span><span class="mono">${fmtNum(concurrency.value)} · ${esc(concurrency.source)}</span></div>
      <div class="flex between gap-8 mt-4"><span class="muted">model</span><span class="mono tiny truncate">${esc(model?.model_id || s.form.modelRef || "not set")}</span></div>
      <div class="flex between gap-8 mt-4"><span class="muted">key</span><span class="mono">${provider?.id === "benchy-fake" ? "not required" : provider?.key_present || model?.key_present ? "configured" : (s.form.apiKey || (s.form.useEnvKey && s.form.apiKeyEnv) ? "provided for this session" : "not configured")}</span></div>
      <div class="flex between gap-8 mt-4"><span class="muted">assistant</span><span class="mono tiny">${esc(s.form.assistantHarness)}</span></div>
    </div>
    <hr class="sep" />
    <div class="kicker">This machine</div>
    <div class="muted small mt-8">${capacity ? `${esc(capacity.runtime)}${capacity.isolated ? " · isolated" : " · local process"}<br/><strong class="mono">${fmtNum(concurrency.value)}</strong> concurrent trial(s) · ${esc(concurrency.source)}<br/>${capacity.docker_reachable ? "Docker daemon reachable" : "Docker unavailable"}<br/><span class="tiny">${esc(concurrency.reason)}</span>` : "Capacity is read from /setup/options when available."}</div>
    <div class="notice info mt-12"><div><strong>No fake data.</strong> The review uses the selected API records. Keys are write-only and only key presence is ever returned.</div></div>
  </div>`;
}

function setupActions(back, nextLabel = "Continue") {
  return `<div class="wizard-actions">
    ${back ? `<button type="button" class="btn" data-setup-back>Back</button>` : `<a class="btn" href="#/">Cancel</a>`}
    ${state.setup.editMode && nextLabel === "start" ? `<button type="button" class="btn" data-setup-save ${state.setup.starting ? "disabled" : ""}>Save draft</button>` : ""}
    ${nextLabel === "start"
      ? `<button type="button" class="btn btn-primary" data-setup-start ${state.setup.starting ? "disabled" : ""}>${state.setup.editMode ? "Save & start" : "Start evaluation"} →</button>`
      : `<button type="button" class="btn btn-primary" data-setup-next>${esc(nextLabel)} →</button>`}
  </div>`;
}

function setupRepoView() {
  const f = state.setup.form;
  return `<div class="card setup-panel" id="setup-panel">
    <div class="kicker">Step 1 of 5</div>
    <h2 id="setup-panel-title" tabindex="-1">Repository</h2>
    <div class="card-sub mb-16">Public HTTPS URL, <code class="code">file://</code>, or a local path. The exact commit is resolved during start; nothing is written to the repository.</div>
    <div class="field"><label for="setup-repo">Repository URL or local path</label>
      <input id="setup-repo" type="text" autocomplete="off" spellcheck="false" placeholder="https://github.com/org/harness or ./local/repo" value="${esc(f.repoUrl)}" />
      <div class="hint">Fixture: <button type="button" class="link link-button" data-setup-fixture>use fixture://demo-harness</button> · no network required.</div>
    </div>
    <div class="form-row">
      <div class="field"><label for="setup-commit">Commit / branch</label><input id="setup-commit" type="text" autocomplete="off" spellcheck="false" placeholder="40-hex SHA, branch, or empty for HEAD" value="${esc(f.commit)}" /><div class="hint">Resolved at start by onboarding.</div></div>
      <div class="field"><label for="setup-subdir">Subdirectory</label><input id="setup-subdir" type="text" autocomplete="off" spellcheck="false" value="${esc(f.subdir || ".")}" /><div class="hint">Relative path; no <code class="code">..</code>.</div></div>
    </div>
    <div class="field"><label for="setup-family">Benchmark family hint</label>
      <select id="setup-family">${[["terminal-bench", "Terminal-Bench"], ["swe-bench", "SWE-bench"], ["custom", "Custom suite"]].map(([value, label]) => `<option value="${value}" ${f.benchmarkFamily === value ? "selected" : ""}>${label}</option>`).join("")}</select>
      <div class="hint">A hint for the onboarding agent; deterministic gates decide what can run.</div>
    </div>
    <div class="notice info">HTTPS and local paths are supported. <code class="code">http://</code> and <code class="code">git@</code> URLs are rejected by the API. Private repositories need a token-backed mirror in v2.</div>
    ${setupActions(false)}
  </div>`;
}

function setupBenchmarkView() {
  const f = state.setup.form;
  const options = state.setup.options || {};
  const versions = options.benchmark_versions || [];
  const selected = new Set(f.benchmarkIds);
  const tasks = setupVersionTasks();
  const selectedTasks = new Set(f.taskIds);
  const chosen = setupSelectedVersions();
  return `<div class="card setup-panel" id="setup-panel">
    <div class="kicker">Step 2 of 5</div>
    <h2 id="setup-panel-title" tabindex="-1">Benchmark and scope</h2>
    <div class="card-sub mb-16">Choose one or more immutable benchmark versions. Every version shows task count, health, and verifier mode from the API.</div>
    ${versions.length ? `<div class="choice-list">
      ${versions.map((version) => `<label class="choice-card ${selected.has(version.benchmark_version_id) ? "selected" : ""}">
        <input type="checkbox" name="setup-version" value="${esc(version.benchmark_version_id)}" ${selected.has(version.benchmark_version_id) ? "checked" : ""} />
        <span class="choice-body">
          <span class="flex between center gap-8 wrap"><span class="choice-title">${esc(version.benchmark_name)} <span class="faint">@${esc(version.version)}</span></span>${badge(version.health || "unknown")}</span>
          <span class="choice-meta">${version.task_count} tasks · ${esc(version.verifier_mode)} verifier · ${esc(version.license || "license unknown")}</span>
          <span class="choice-meta mono tiny truncate">${esc(version.benchmark_version_id)}</span>
        </span>
      </label>`).join("")}
    </div>` : `<div class="empty"><h3>No benchmark versions</h3><p>Register a suite or use the fixture demo before starting a run.</p><a class="btn" href="#/benchmarks">Open benchmarks</a></div>`}

    <div class="flex between center mt-20 wrap gap-8"><div><div class="kicker">Scope</div><div class="muted small">Full runs every task in the selected versions. A subset is explicit and reproducible.</div></div>
      <div class="seg" role="group" aria-label="Run scope"><button type="button" data-setup-scope="full" class="${f.scope === "full" ? "active" : ""}">Full run</button><button type="button" data-setup-scope="subset" class="${f.scope === "subset" ? "active" : ""}">Subset</button></div>
    </div>

    ${f.scope === "full" ? `<div class="notice info mt-12"><div><strong>${setupEstimated().tasks} task rows</strong> across ${chosen.length} version(s) will run. All tasks are selected by id.</div></div>` : `
      <div class="flex between center mt-16 wrap gap-8"><div class="kicker">Tasks · ${selectedTasks.size} selected</div><div class="flex gap-6"><button type="button" class="btn btn-small" data-setup-tasks-all>Select all</button><button type="button" class="btn btn-small" data-setup-tasks-none>Clear</button></div></div>
      <div class="task-groups mt-8">${chosen.length ? chosen.map((version) => `<div class="task-group">
        <div class="task-group-head"><span>${esc(version.benchmark_name)} <span class="faint">@${esc(version.version)}</span></span>${badge(version.health || "unknown")}</div>
        ${(version.tasks || []).map((task) => `<label class="check mb-6"><input type="checkbox" name="setup-task" value="${esc(task.task_id)}" ${selectedTasks.has(task.task_id) ? "checked" : ""} /><span class="grow"><span class="name">${esc(task.task_id)}</span><span class="meta">${esc(task.verifier_mode || version.verifier_mode)} · ${esc(task.health || version.health || "unknown")}</span></span></label>`).join("")}
      </div>`).join("") : `<div class="muted small">Select at least one benchmark version to load tasks.</div>`}</div>
      ${tasks.length && !selectedTasks.size ? `<div class="notice warn mt-12"><div>A subset needs at least one task.</div></div>` : ""}
    `}
    ${setupActions(true)}
  </div>`;
}

function setupModelView() {
  const f = state.setup.form;
  const provider = setupProvider();
  const providers = state.setup.options?.providers || [];
  const models = provider?.models || [];
  const model = selectedSetupModel();
  const configuredKey = provider?.key_present || model?.key_present;
  const fake = provider?.id === "benchy-fake";
  const usesCustom = f.modelMode === "custom" || !models.length;
  return `<div class="card setup-panel" id="setup-panel">
    <div class="kicker">Step 3 of 5</div>
    <h2 id="setup-panel-title" tabindex="-1">Model and provider</h2>
    <div class="card-sub mb-16">Pick an existing endpoint model or point Benchy at an OpenAI-compatible endpoint. Keys are write-only; the UI only reads key presence.</div>
    <div class="field"><label for="setup-provider">Provider</label>
      <select id="setup-provider">${providers.map((p) => `<option value="${esc(p.id)}" ${f.provider === p.id ? "selected" : ""}>${esc(p.label)} · ${p.model_count} model(s) · ${p.key_present ? "key configured" : "no key"}</option>`).join("")}</select>
      ${provider ? `<div class="hint">${esc(provider.selection_hint)}${provider.base_url ? ` · ${esc(provider.base_url)}` : ""}</div>` : ""}
    </div>
    ${models.length ? `<div class="flex between center wrap gap-8 mt-4"><div class="kicker">Model source</div><div class="seg" role="group" aria-label="Model source"><button type="button" data-setup-model-mode="configured" class="${f.modelMode === "configured" ? "active" : ""}">Configured model</button><button type="button" data-setup-model-mode="custom" class="${f.modelMode === "custom" ? "active" : ""}">Other model id</button></div></div>` : ""}
    ${usesCustom ? `<div class="field mt-12"><label for="setup-model-input">Model id</label><input id="setup-model-input" type="text" autocomplete="off" spellcheck="false" placeholder="vendor/model or fixture-model" value="${esc(f.modelRef)}" /><div class="hint">Sent as <code class="code">model_ref</code>. The provider and base URL are stored with this session.</div></div>` : `<div class="field mt-12"><label for="setup-model-select">Model</label><select id="setup-model-select"><option value="" ${f.modelRef ? "" : "selected"}>Choose a model — the fixture is not a measurement</option>${models.map((m) => `<option value="${esc(m.ref)}" ${f.modelRef === m.ref ? "selected" : ""}>${esc(m.model_label || m.model_id)} · ${esc(m.model_id)} · ${costStatusLabel(m.cost_status ?? (m.price_known ? "KNOWN" : "UNKNOWN"))}${isFixtureModel(m) ? " · fixture (not a measurement)" : ""}</option>`).join("")}</select><div class="hint">${model ? `${esc(model.label || "")} · ${esc(model.base_url || "base URL from endpoint")} · ${costStatusLabel(model.cost_status ?? (model.price_known ? "KNOWN" : "UNKNOWN"))}` : "Configured endpoint model."}</div></div>`}
    ${usesCustom || f.provider === "openai-compatible" || !provider?.base_url ? `<div class="field"><label for="setup-base-url">Base URL ${f.provider === "openai-compatible" || usesCustom ? "" : "(optional)"}</label><input id="setup-base-url" type="url" autocomplete="off" spellcheck="false" placeholder="https://api.example.com/v1" value="${esc(f.baseUrl || provider?.base_url || "")}" /><div class="hint">Required for a new endpoint. Presets can fill this in when left empty.</div></div>` : ""}
    <div class="notice ${fake || configuredKey ? "ok" : "warn"} mt-8"><div><strong>${fake ? "No API key required." : configuredKey ? "A key is already configured for this provider." : "No API key detected for this provider."}</strong> ${fake ? "The fixture provider is deterministic and local." : configuredKey ? "Leave the key field blank to reuse it. Supplying a new key replaces the session-scoped reference." : "Enter a key for this session, or name an environment variable that the API host can read."}</div></div>
    ${isFixtureModel(model) ? `<div class="notice warn mt-8"><div><strong>Fixture model.</strong> The deterministic local model is not a measurement: the run is badged a fixture, and its report header says it is not a benchmark measurement.</div></div>` : ""}
    <label class="check mt-12"><input type="checkbox" id="setup-use-env" ${f.useEnvKey ? "checked" : ""} /><span><span class="name">Use an environment variable instead of a pasted key</span><span class="meta">The API resolves the value at use time; nothing is written to disk.</span></span></label>
    ${f.useEnvKey
      ? `<div class="field mt-12"><label for="setup-api-key-env">API key environment variable</label><input id="setup-api-key-env" type="text" autocomplete="off" spellcheck="false" placeholder="OPENROUTER_API_KEY" value="${esc(f.apiKeyEnv)}" /><div class="hint">Name only — never the secret value.</div></div>`
      : `<div class="field mt-12"><label for="setup-api-key">API key ${configuredKey ? "(leave blank to reuse configured key)" : ""}</label><input id="setup-api-key" type="password" autocomplete="new-password" spellcheck="false" placeholder="${f.apiKey ? "key captured for this session — not displayed" : configuredKey ? "configured — not displayed" : "paste key for this session"}" value="" /><div class="hint">Written to a 0600 secret file when supplied. It is never rendered back, never logged, and never included in the run spec.</div></div>`}
    <div class="flex between center wrap gap-8 mt-12">
      <button type="button" class="btn" data-setup-test ${state.setup.test?.loading ? "disabled" : ""} ${setupTestDisabledReason() ? "disabled" : ""}>${state.setup.test?.loading ? "Testing…" : "Test connection"}</button>
      <span class="muted tiny" id="setup-test-reason">${esc(setupTestDisabledReason() || "Checks GET /models and one minimal chat completion. No run is started and the key is never displayed.")}</span>
    </div>
    ${setupTestNotice()}
    ${model?.endpoint_id ? `<div class="flex between center wrap gap-8 mt-12"><div><div class="kicker">Stored key</div><div class="hint">Replace writes a new value through the 0600 secret layer. Delete clears the reference and the managed file.</div></div><div class="flex gap-6 wrap"><button type="button" class="btn btn-small" data-setup-rotate-key ${f.useEnvKey && !f.apiKeyEnv && !f.apiKey ? "disabled" : ""}>Replace stored key</button><button type="button" class="btn btn-small btn-ghost" data-setup-delete-key ${configuredKey ? "" : "disabled"}>Delete stored key</button></div></div>` : ""}
    ${setupActions(true)}
  </div>`;
}

function setupAssistantView() {
  const f = state.setup.form;
  const assistants = state.setup.options?.assistant_harnesses || [];
  const selected = assistants.find((a) => a.id === f.assistantHarness);
  const selectedAvailable = selected ? (selected.available ?? selected.installed) : false;
  const selectedReason = selected?.unavailable_reason || selected?.selection_hint || "Not installed on the API host.";
  return `<div class="card setup-panel" id="setup-panel">
    <div class="kicker">Step 4 of 5</div>
    <h2 id="setup-panel-title" tabindex="-1">Assistant harness</h2>
    <div class="card-sub mb-16">The assistant explores the repository and helps set up the environment. The repository harness discovered by onboarding remains the executable under measurement.</div>
    <div class="choice-list">
      ${assistants.map((a) => {
        const available = a.available ?? a.installed;
        return `<label class="choice-card ${f.assistantHarness === a.id ? "selected" : ""}">
        <input type="radio" name="setup-assistant" value="${esc(a.id)}" ${f.assistantHarness === a.id ? "checked" : ""} />
        <span class="choice-body">
          <span class="flex between center gap-8 wrap"><span class="choice-title">${esc(a.label)}${a.builtin ? ' <span class="badge plain">built-in</span>' : ""}</span>${badge(available ? (a.status === "builtin" ? "built-in" : "available") : "unavailable")}</span>
          <span class="choice-meta">${available ? `Detected on the API host${a.path ? ` · ${esc(a.path)}` : ""}` : esc(a.unavailable_reason || a.selection_hint || "Not installed on the API host.")}</span>
        </span>
      </label>`;
      }).join("")}
    </div>
    ${selected && !selectedAvailable ? `<div class="notice warn mt-12" role="status"><div><strong>Assistant unavailable — deterministic fallback.</strong> ${esc(selectedReason)} Benchy records the selection and uses the deterministic scanner, then runs the same nine gates. No assistant command runs and no model capability is claimed.${selected.fallback ? ` <span class="mono small">fallback: ${esc(selected.fallback)}</span>` : ""}</div></div>` : ""}
    <div class="notice info mt-12"><div><strong>What the assistant does:</strong> it reads the repository, proposes install/entrypoint/headless details, and helps diagnose the environment. It cannot edit tests, the verifier, or gold outputs. Nine deterministic gates decide whether a manifest can freeze.</div></div>
    ${setupActions(true)}
  </div>`;
}

function setupReviewView() {
  const f = state.setup.form;
  const versions = setupSelectedVersions();
  const provider = setupProvider();
  const model = selectedSetupModel();
  const assistant = (state.setup.options?.assistant_harnesses || []).find((a) => a.id === f.assistantHarness);
  const est = setupEstimated();
  const concurrency = setupConcurrencyPreview();
  const warnings = setupWarnings();
  return `<div class="card setup-panel" id="setup-panel">
    <div class="kicker">Step 5 of 5</div>
    <h2 id="setup-panel-title" tabindex="-1">Review and start</h2>
    <div class="card-sub mb-16">Everything below comes from the selected API records. Starting saves a replayable setup session, then resolves the repo, gates the manifest, plans, and queues the run.</div>
    <div class="review-grid">
      <div class="review-block"><div class="kicker">Repository</div><div class="mono small break">${esc(f.repoUrl)}</div><div class="muted tiny mt-4">${f.commit ? `commit ${esc(f.commit)}` : "HEAD"} · subdir ${esc(f.subdir || ".")} · ${esc(f.benchmarkFamily)}</div></div>
      <div class="review-block"><div class="kicker">Model</div><div class="small">${esc(model?.model_label || f.modelRef)}</div><div class="muted tiny mt-4">${esc(provider?.label || f.provider)} · ${esc(model?.model_id || f.modelRef)} · ${f.useEnvKey ? `env ${esc(f.apiKeyEnv || "not set")}` : provider?.id === "benchy-fake" ? "no key required" : "key " + (provider?.key_present || model?.key_present ? "configured" : f.apiKey ? "provided (write-only)" : "not configured")}</div><div class="muted tiny mt-4">${costStatusOf(model?.cost_status ?? (model?.price_known ? "KNOWN" : "UNKNOWN")) === "UNKNOWN" ? "price unknown — cost will be disclosed as unknown if observed" : costStatusOf(model?.cost_status ?? "KNOWN") === "KNOWN_FREE" ? "known free — $0.00 is the true price" : "price known"}</div></div>
      <div class="review-block"><div class="kicker">Assistant</div><div class="small">${esc(assistant?.label || f.assistantHarness)}</div><div class="muted tiny mt-4">${assistant && (assistant.available ?? assistant.installed) ? (assistant.status === "builtin" ? "built-in · repository harness" : "available on API host") : `unavailable · deterministic scanner fallback`}</div></div>
      <div class="review-block"><div class="kicker">Scope</div><div class="small">${f.scope === "full" ? "Full benchmark" : `${(f.taskIds || []).length} selected task id(s)`}</div><div class="muted tiny mt-4">${versions.length} version(s) · ${est.tasks} task row(s) · ${est.trials} trial(s)</div></div>
    </div>
    <div class="table-wrap mt-16"><table><thead><tr><th>Benchmark version</th><th>Tasks</th><th>Verifier</th><th>Health</th></tr></thead><tbody>${versions.map((v) => `<tr><td><strong>${esc(v.benchmark_name)}</strong> <span class="faint">@${esc(v.version)}</span></td><td class="mono">${v.task_count}</td><td class="mono tiny">${esc(v.verifier_mode)}</td><td>${badge(v.health || "unknown")}</td></tr>`).join("")}</tbody></table></div>
    <div class="form-row-3 mt-16">
      <div class="field"><label for="setup-trials">Trials per task</label><input id="setup-trials" type="number" min="1" max="50" value="${Number(f.trialsPerTask || 1)}" /></div>
      <div class="field"><label for="setup-repeats">Verifier repeats</label><input id="setup-repeats" type="number" min="1" max="10" value="${Number(f.verificationRepeats || 2)}" /></div>
      <div class="field"><label for="setup-max-usd">Budget (USD)</label><input id="setup-max-usd" type="number" min="0" step="0.5" value="${f.maxUsd ?? ""}" /></div>
    </div>
    <div class="form-row">
      <div class="field"><label for="setup-wall-clock">Max wall clock (seconds)</label><input id="setup-wall-clock" type="number" min="1" max="604800" value="${Number(f.maxWallClockS || 3600)}" /></div>
      <div class="field"><span class="kicker">Estimated trials</span><div class="estimate-box"><strong class="mono">${est.trials}</strong><span class="muted small">${est.tasks} task rows × ${Number(f.trialsPerTask || 1)} trial(s) × 1 model</span></div></div>
    </div>
    <div class="form-row mt-16">
      <div class="field"><label for="setup-concurrency">Max concurrency</label><input id="setup-concurrency" type="number" min="1" max="64" placeholder="recommended (${fmtNum(concurrency.recommended || concurrency.value)})" value="${f.concurrency ?? ""}" /><div class="hint">Leave blank to use the <code class="code">/system/capacity</code> recommendation. An explicit value always wins.</div></div>
      <div class="field"><span class="kicker">Concurrency source</span><div class="estimate-box"><strong class="mono">${fmtNum(concurrency.value)} · ${esc(concurrency.source)}</strong><span class="muted small">${esc(concurrency.reason)}</span></div></div>
    </div>
    ${concurrency.source === "default" ? `<div class="notice warn mt-4"><div><strong>Capacity has no usable recommendation right now.</strong> ${esc(concurrency.reason)}</div></div>` : ""}
    <div class="notice info mt-8"><div><strong>Auto-concurrency does not change the worker.</strong> The review uses the capacity recommendation when you leave concurrency blank. Applying the worker limit is a separate, explicitly confirmed action in the system panel; a planned or running run is never rewritten.</div></div>
    ${warnings.length ? `<div class="notice warn mt-4"><div>${warnings.map(esc).join("<br/>")}</div></div>` : ""}
    <div class="notice info mt-12"><div><strong>Start returns immediately.</strong> The API saves a durable setup job, answers <code class="code">202</code>, and the worker resolves, gates, freezes, plans, and queues the run. This page polls the saved session, so it can be closed or reloaded without losing the setup. A start that takes longer than five minutes does not time out the client.</div></div>
    ${setupActions(true, "start")}
  </div>`;
}

function setupStartingView() {
  const s = state.setup;
  const session = s.session || {};
  const job = session.job || {};
  const progress = session.progress || {};
  const startedAtMs = job.started_at ? Number(job.started_at) * 1000 : s.startedAt;
  const elapsed = startedAtMs ? Math.max(0, Math.round((Date.now() - startedAtMs) / 1000)) : 0;
  const percent = Number(progress.percent || 0);
  const phase = String(job.phase || progress.phase || "");
  const phaseIndex = SETUP_PHASE_ORDER.indexOf(phase);
  const activeIndex = phaseIndex < 0 ? 0 : phaseIndex;
  const jobStatus = String(job.status || progress.job_status || "");
  const cancelRequested = Boolean(job.cancel_requested || progress.cancel_requested);
  const active = jobStatus === "queued" || jobStatus === "running" || (!jobStatus && Boolean(s.sessionId));
  const title = jobStatus === "queued"
    ? "Setup queued for the worker"
    : (SETUP_PHASE_LABELS[phase] ? SETUP_PHASE_LABELS[phase] : "Resolving the repository and starting the run");
  return `<div class="card setup-panel setup-starting" id="setup-panel" data-setup-starting>
    <div class="flex between center wrap gap-8"><div><div class="kicker">Setting up · ${esc(jobStatus || "working")}</div><h2 id="setup-panel-title" tabindex="-1">${esc(s.creating ? "Saving the setup session" : title)}</h2></div><span class="spinner"></span></div>
    <div class="card-sub mt-8">${esc(progress.message || (s.creating ? "Validating the selected inputs with the setup API." : "The durable setup job is running through onboarding, gates, freeze, planning, and queue."))}</div>
    <div class="confidence mt-16"><span class="small">${percent}%</span><div class="bar"><i style="width:${percent}%"></i></div><span class="small mono">${elapsed}s elapsed</span></div>
    <div class="setup-timeline mt-20">
      ${SETUP_PHASE_ORDER.map((name, index) => `<div class="setup-stage ${index === activeIndex ? "active" : index < activeIndex ? "done" : ""}"><span class="stage-dot"></span><span>${esc(SETUP_PHASE_LABELS[name])}</span></div>`).join("")}
    </div>
    ${cancelRequested ? `<div class="notice warn mt-16"><div>Cancel requested. The job stops at the next phase boundary; a blocking clone or gate call cannot be interrupted mid-call.</div></div>` : ""}
    <div class="muted small mt-16">Phase is server truth (<code class="code">session.job.phase</code>), not client state. Polling <code class="code">GET /setup/sessions/${esc(s.sessionId || "…")}</code> every 1.5s. Reloading this page resumes from the same job.</div>
    <div class="flex gap-8 mt-16 wrap">
      ${active && !cancelRequested && s.sessionId ? `<button type="button" class="btn btn-small btn-ghost" data-setup-cancel>Cancel setup</button>` : ""}
      <a class="btn btn-small" href="#/runs">Leave and open runs</a>
      ${s.sessionId ? `<a class="btn btn-small btn-ghost" href="#/setup/${encodeURIComponent(s.sessionId)}">Session link</a>` : ""}
    </div>
${s.session?.assistant_availability && s.session.assistant_availability.available === false ? `<div class="notice warn mt-12" role="status"><div><strong>Assistant unavailable — using the deterministic scanner.</strong> ${esc(s.session.assistant_availability.reason || "")} ${esc(s.session.assistant_availability.fallback_note || "")}</div></div>` : ""}
  </div>`;
}

function bindSetupCancel(sessionId) {
  if (!sessionId) return;
  $("[data-setup-cancel]")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    button.textContent = "Cancelling…";
    try {
      const session = await api(`/setup/sessions/${encodeURIComponent(sessionId)}:cancel`, {
        method: "POST",
        body: { reason: "cancelled from the setup page", actor: currentActor() },
      });
      state.setup.session = session;
      state.setup.startError = session.error?.detail || "";
      state.setup.errorFields = session.error?.fields || {};
      if (session.status !== "starting") state.setup.starting = false;
      renderSetup(sessionId);
    } catch (err) {
      button.disabled = false;
      button.textContent = "Cancel setup";
      toast(err.message || String(err), "error");
    }
  });
}

function resetSetupTest() {
  state.setup.test = { loading: false, result: null, error: "" };
}

async function testSetupConnection() {
  const s = state.setup;
  if (s.test?.loading) return;
  captureSetupStep(3);
  const reason = setupTestDisabledReason();
  if (reason) {
    s.test = { loading: false, result: null, error: reason };
    renderSetup(s.sessionId);
    return;
  }
  s.test = { loading: true, result: null, error: "" };
  renderSetup(s.sessionId);
  try {
    const result = await api("/setup/provider:test-connection", {
      method: "POST",
      body: setupConnectionPayload(),
    });
    s.test = { loading: false, result, error: "" };
  } catch (err) {
    s.test = { loading: false, result: null, error: err.message || "Connection test failed." };
  }
  renderSetup(s.sessionId);
}

async function rotateSetupKey() {
  const s = state.setup;
  captureSetupStep(3);
  const endpointId = selectedSetupModel()?.endpoint_id;
  if (!endpointId) {
    s.test = { loading: false, result: null, error: "Select a configured endpoint model first." };
    renderSetup(s.sessionId);
    return;
  }
  const body = { reason: "guided setup key rotation" };
  if (s.form.useEnvKey && s.form.apiKeyEnv) body.api_key_env = s.form.apiKeyEnv;
  else if (s.form.apiKey) body.api_key = s.form.apiKey;
  else {
    s.test = { loading: false, result: null, error: "Enter a new key or environment variable name first." };
    renderSetup(s.sessionId);
    return;
  }
  try {
    const result = await api(`/endpoints/${encodeURIComponent(endpointId)}:rotate-key`, {
      method: "POST",
      body,
      idempotencyKey: uid(),
    });
    s.form.apiKey = "";
    s.form.useEnvKey = false;
    await loadSetupOptions(true);
    s.test = {
      loading: false,
      error: "",
      result: {
        ok: true,
        verdict: result.key_present ? "pass" : "warn",
        title: "Key reference replaced",
        detail: result.key_present ? "The new key reference resolves in this API process." : "The reference was saved but does not resolve yet.",
        action: "Test the connection, then continue to review.",
        provider: setupProvider()?.id || s.form.provider,
        model_id: selectedSetupModel()?.model_id || s.form.modelRef,
        base_url: selectedSetupModel()?.base_url || s.form.baseUrl,
        key: { source: result.key_source, present: Boolean(result.key_present), managed: Boolean(result.managed) },
        warnings: result.warnings || [],
      },
    };
  } catch (err) {
    s.test = { loading: false, result: null, error: err.message || "Key rotation failed." };
  }
  renderSetup(s.sessionId);
}

async function deleteSetupKey() {
  const s = state.setup;
  const endpointId = selectedSetupModel()?.endpoint_id;
  if (!endpointId) return;
  if (!window.confirm("Delete this endpoint's key reference? The managed 0600 file is removed; an external environment variable or secret source is left in place.")) return;
  try {
    const result = await api(`/endpoints/${encodeURIComponent(endpointId)}/key?reason=${encodeURIComponent("guided setup key delete")}`, {
      method: "DELETE",
      idempotencyKey: uid(),
    });
    await loadSetupOptions(true);
    s.test = {
      loading: false,
      error: "",
      result: {
        ok: true,
        verdict: "warn",
        title: result.already_absent ? "No stored key to delete" : "Stored key deleted",
        detail: result.already_absent ? "The endpoint already had no key reference." : "The endpoint no longer carries a key reference.",
        action: "Paste a new key or choose an environment variable before starting a run that needs authentication.",
        provider: setupProvider()?.id || s.form.provider,
        model_id: selectedSetupModel()?.model_id || s.form.modelRef,
        base_url: selectedSetupModel()?.base_url || s.form.baseUrl,
        key: { source: "none", present: false, managed: false },
        warnings: result.warnings || [],
      },
    };
  } catch (err) {
    s.test = { loading: false, result: null, error: err.message || "Key delete failed." };
  }
  renderSetup(s.sessionId);
}

function bindSetupStep(step) {
  const s = state.setup;
  $("[data-setup-fixture]")?.addEventListener("click", () => {
    const el = $("#setup-repo");
    if (el) { el.value = "fixture://demo-harness"; el.focus(); }
  });
  $$("[data-setup-goto]").forEach((button) => button.addEventListener("click", () => {
    if (!captureSetupStep(s.step)) { renderSetup(s.sessionId); return; }
    s.step = Number(button.dataset.setupGoto);
    s.formError = "";
    s.focusStep = true;
    renderSetup(s.sessionId);
  }));
  $("[data-setup-back]")?.addEventListener("click", () => {
    if (!captureSetupStep(s.step)) { renderSetup(s.sessionId); return; }
    s.step = Math.max(1, s.step - 1);
    s.formError = "";
    s.focusStep = true;
    renderSetup(s.sessionId);
  });
  $("[data-setup-next]")?.addEventListener("click", () => {
    if (!captureSetupStep(s.step) || !validateSetupStep(s.step)) { renderSetup(s.sessionId); return; }
    s.step = Math.min(5, s.step + 1);
    s.formError = "";
    s.focusStep = true;
    renderSetup(s.sessionId);
  });
  $("[data-setup-start]")?.addEventListener("click", () => startSetup(state.generation));
  $("[data-setup-save]")?.addEventListener("click", () => saveSetupEdit(state.generation, { startAfter: false }));
  $("[data-setup-test]")?.addEventListener("click", testSetupConnection);
  $("[data-setup-rotate-key]")?.addEventListener("click", rotateSetupKey);
  $("[data-setup-delete-key]")?.addEventListener("click", deleteSetupKey);
  $("#setup-provider")?.addEventListener("change", (event) => {
    captureSetupStep(3);
    s.formError = "";
    resetSetupTest();
    s.form.provider = event.target.value;
    const provider = setupProvider();
    const models = provider?.models || [];
    s.form.baseUrl = provider?.base_url || "";
    s.form.apiKeyEnv = provider?.api_key_env || "";
    s.form.modelRef = models.find((m) => !isFixtureModel(m))?.ref || "";
    s.form.modelMode = models.length ? "configured" : "custom";
    renderSetup(s.sessionId);
  });
  $$("[data-setup-model-mode]").forEach((button) => button.addEventListener("click", () => {
    captureSetupStep(3);
    s.formError = "";
    resetSetupTest();
    s.form.modelMode = button.dataset.setupModelMode;
    if (s.form.modelMode === "configured") {
      // Keep an explicit arm choice; never let the mode toggle auto-pick the
      // fixture just because it is first in the provider's model list.
      const configured = setupProvider()?.models || [];
      if (!configured.some((m) => m.ref === s.form.modelRef)) {
        s.form.modelRef = configured.find((m) => !isFixtureModel(m))?.ref || "";
      }
    }
    renderSetup(s.sessionId);
  }));
  $("#setup-use-env")?.addEventListener("change", (event) => {
    captureSetupStep(3);
    s.formError = "";
    resetSetupTest();
    s.form.useEnvKey = event.target.checked;
    if (s.form.useEnvKey && !s.form.apiKeyEnv) s.form.apiKeyEnv = setupProvider()?.api_key_env || "";
    renderSetup(s.sessionId);
  });
  ["#setup-api-key", "#setup-api-key-env", "#setup-base-url", "#setup-model-input", "#setup-model-select"].forEach((selector) => {
    $(selector)?.addEventListener("input", () => {
      captureSetupStep(3);
      resetSetupTest();
    });
    $(selector)?.addEventListener("change", () => {
      captureSetupStep(3);
      resetSetupTest();
    });
  });
  $$("[data-setup-scope]").forEach((button) => button.addEventListener("click", () => {
    captureSetupStep(2);
    s.formError = "";
    s.form.scope = button.dataset.setupScope;
    if (s.form.scope === "full") s.form.taskIds = [];
    else s.form.taskIds = setupVersionTasks().map((task) => task.task_id);
    renderSetup(s.sessionId);
  }));
  $$("input[name=setup-version]").forEach((input) => input.addEventListener("change", () => {
    const previous = [...s.form.benchmarkIds];
    captureSetupStep(2);
    s.formError = "";
    const next = $$("input[name=setup-version]:checked").map((box) => box.value);
    const added = next.filter((id) => !previous.includes(id));
    s.form.benchmarkIds = next;
    if (s.form.scope === "subset") {
      const available = new Set(setupVersionTasks().map((task) => task.task_id));
      const additions = [];
      if (added.length) {
        added.forEach((id) => {
          const version = (state.setup.options?.benchmark_versions || []).find((v) => v.benchmark_version_id === id);
          (version?.tasks || []).forEach((task) => additions.push(task.task_id));
        });
      }
      s.form.taskIds = Array.from(new Set([...(s.form.taskIds || []).filter((id) => available.has(id)), ...additions]));
    }
    renderSetup(s.sessionId);
  }));
  $$("input[name=setup-task]").forEach((input) => input.addEventListener("change", () => {
    s.form.taskIds = $$("input[name=setup-task]:checked").map((box) => box.value);
  }));
  $("[data-setup-tasks-all]")?.addEventListener("click", () => {
    s.formError = "";
    s.form.taskIds = setupVersionTasks().map((task) => task.task_id);
    renderSetup(s.sessionId);
  });
  $("[data-setup-tasks-none]")?.addEventListener("click", () => {
    s.formError = "";
    s.form.taskIds = [];
    renderSetup(s.sessionId);
  });
  $$("input[name=setup-assistant]").forEach((input) => input.addEventListener("change", () => {
    s.formError = "";
    s.form.assistantHarness = input.value;
    renderSetup(s.sessionId);
  }));
}

function captureSetupStep(step) {
  const s = state.setup;
  const f = s.form;
  if (step === 1) {
    if ($("#setup-repo")) f.repoUrl = $("#setup-repo").value.trim();
    if ($("#setup-commit")) f.commit = $("#setup-commit").value.trim();
    if ($("#setup-subdir")) f.subdir = $("#setup-subdir").value.trim() || ".";
    if ($("#setup-family")) f.benchmarkFamily = $("#setup-family").value;
  } else if (step === 2) {
    if ($("#setup-tasks-all") || $("#setup-tasks-none")) f.taskIds = $$("input[name=setup-task]:checked").map((box) => box.value);
    f.scope = $("[data-setup-scope].active")?.dataset.setupScope || f.scope;
    f.benchmarkIds = $$("input[name=setup-version]:checked").map((box) => box.value);
  } else if (step === 3) {
    if ($("#setup-provider")) f.provider = $("#setup-provider").value;
    if ($("#setup-model-select")) f.modelRef = $("#setup-model-select").value;
    if ($("#setup-model-input")) f.modelRef = $("#setup-model-input").value.trim();
    if ($("#setup-base-url")) f.baseUrl = $("#setup-base-url").value.trim();
    if ($("#setup-api-key")) {
      const typed = $("#setup-api-key").value;
      if (typed) f.apiKey = typed;
    }
    if ($("#setup-api-key-env")) f.apiKeyEnv = $("#setup-api-key-env").value.trim();
    if ($("#setup-use-env")) f.useEnvKey = $("#setup-use-env").checked;
  } else if (step === 5) {
    if ($("#setup-trials")) f.trialsPerTask = Number($("#setup-trials").value || 1);
    if ($("#setup-repeats")) f.verificationRepeats = Number($("#setup-repeats").value || 2);
    if ($("#setup-max-usd")) f.maxUsd = $("#setup-max-usd").value === "" ? null : Number($("#setup-max-usd").value);
    if ($("#setup-wall-clock")) f.maxWallClockS = $("#setup-wall-clock").value === "" ? null : Number($("#setup-wall-clock").value);
    if ($("#setup-concurrency")) f.concurrency = $("#setup-concurrency").value === "" ? null : Number($("#setup-concurrency").value);
  }
  return true;
}

function validateSetupStep(step) {
  const f = state.setup.form;
  let error = "";
  if (step === 1) {
    if (!f.repoUrl) error = "Repository URL or local path is required.";
    else if (f.repoUrl.startsWith("http://")) error = "Only https:// URLs are supported. Use https:// or a local path.";
    else if (f.repoUrl.startsWith("git@")) error = "SSH repository URLs are not supported. Use https:// or a local path.";
    else if (!/^(fixture:\/\/|https:\/\/|file:\/\/|\/|\.\/|\.\.\/|~\/)/.test(f.repoUrl)) error = "Use https://, fixture://, file://, or a local path beginning with /, ./, ../, or ~/.";
    else if (f.repoUrl.startsWith("fixture://") && !f.repoUrl.slice("fixture://".length).trim()) error = "Name the fixture, for example fixture://demo-harness.";
    else if ((f.subdir || "").startsWith("/") || (f.subdir || "").split("/").includes("..")) error = "Subdirectory must be relative and must not contain '..'.";
  } else if (step === 2) {
    if (!f.benchmarkIds.length) error = "Select at least one benchmark version.";
    else if (f.scope === "subset" && !f.taskIds.length) error = "A subset run needs at least one selected task.";
  } else if (step === 3) {
    if (!f.provider) error = "Select a provider.";
    else if (!f.modelRef) error = "A model id is required.";
    else if (f.useEnvKey && !/^[A-Za-z_][A-Za-z0-9_]*$/.test(f.apiKeyEnv || "")) error = "API key environment variable must be a valid name, for example OPENROUTER_API_KEY.";
    else {
      const provider = setupProvider();
      const custom = f.modelMode === "custom" || !provider?.models?.length;
      if (custom && !f.baseUrl && !provider?.base_url) error = `A base URL is required for provider ${f.provider}.`;
      else if (custom && f.baseUrl && !/^(https?:\/\/|fake:\/\/)/.test(f.baseUrl)) error = "Base URL must start with http://, https://, or fake://.";
    }
  } else if (step === 5) {
    if (!(Number(f.trialsPerTask) >= 1 && Number(f.trialsPerTask) <= 50)) error = "Trials per task must be between 1 and 50.";
    else if (!(Number(f.verificationRepeats) >= 1 && Number(f.verificationRepeats) <= 10)) error = "Verifier repeats must be between 1 and 10.";
    else if (f.maxUsd !== null && f.maxUsd !== undefined && !(Number(f.maxUsd) > 0)) error = "Budget must be greater than zero, or left blank.";
    else if (f.maxWallClockS !== null && f.maxWallClockS !== undefined && !(Number(f.maxWallClockS) >= 1 && Number(f.maxWallClockS) <= 604800)) error = "Max wall clock must be between 1 and 604800 seconds.";
    else if (f.concurrency !== null && f.concurrency !== undefined && !(Number(f.concurrency) >= 1 && Number(f.concurrency) <= 64)) error = "Max concurrency must be between 1 and 64, or left blank for the capacity recommendation.";
  }
  state.setup.formError = error;
  return !error;
}

function setupPayload() {
  const f = state.setup.form;
  const provider = setupProvider();
  const model = selectedSetupModel();
  const needsOverrides = setupNeedsOverrides();
  const baseUrl = f.baseUrl || provider?.base_url || "";
  const body = {
    repo_url: f.repoUrl,
    commit: f.commit || "",
    subdir: f.subdir || ".",
    benchmark_version_ids: f.benchmarkIds,
    scope: f.scope,
    task_ids: f.scope === "subset" ? f.taskIds : [],
    model_ref: f.modelRef,
    assistant_harness: f.assistantHarness,
    benchmark_family: f.benchmarkFamily || "terminal-bench",
    trials_per_task: Number(f.trialsPerTask || 1),
    verification_repeats: Number(f.verificationRepeats || 2),
    max_usd: f.maxUsd === null || f.maxUsd === undefined || f.maxUsd === "" ? null : Number(f.maxUsd),
    max_wall_clock_s: f.maxWallClockS === null || f.maxWallClockS === undefined || f.maxWallClockS === "" ? null : Number(f.maxWallClockS),
    concurrency: f.concurrency === null || f.concurrency === undefined || f.concurrency === "" ? null : Number(f.concurrency),
    auto_start: false,
  };
  if (needsOverrides) {
    body.provider = f.provider;
    if (baseUrl) body.base_url = baseUrl;
    if (f.useEnvKey) {
      body.api_key_env = f.apiKeyEnv;
    } else if (f.apiKey) {
      body.api_key = f.apiKey;
    }
  }
  return body;
}

async function saveSetupEdit(gen, { startAfter = false } = {}) {
  const s = state.setup;
  if (!s.sessionId || s.starting || s.creating) return false;
  if (!captureSetupStep(s.step) || !validateSetupStep(s.step)) {
    renderSetup(s.sessionId);
    return false;
  }
  s.formError = "";
  s.startError = "";
  s.errorFields = {};
  let saved;
  try {
    saved = await api(`/setup/sessions/${encodeURIComponent(s.sessionId)}`, {
      method: "PATCH",
      body: { ...setupPayload(), actor: currentActor() },
      idempotencyKey: uid(),
    });
  } catch (err) {
    if (!isCurrent(gen)) return false;
    s.starting = false;
    s.formError = err.message || String(err);
    s.errorFields = err.payload?.fields || {};
    renderSetup(s.sessionId);
    return false;
  }
  if (!isCurrent(gen)) return false;
  s.session = saved;
  s.sessionId = saved.session_id || s.sessionId;
  s.editMode = false;
  s.form.apiKey = "";
  s.startError = saved.error?.detail || "";
  s.errorFields = saved.error?.fields || {};
  if (!startAfter) {
    s.starting = false;
    s.creating = false;
    toast("Draft saved", "ok", 4000);
    renderSetup(s.sessionId);
    return true;
  }
  s.starting = true;
  s.startedAt = Date.now();
  s.creating = false;
  renderSetup(s.sessionId);
  await launchSetupSession(s.sessionId, gen, {
    retry: saved.status === "failed" || saved.status === "cancelled",
  });
  return true;
}

async function startSetup(gen) {
  const s = state.setup;
  if (s.starting || s.creating) return;
  if (!captureSetupStep(s.step) || !validateSetupStep(s.step)) {
    renderSetup(s.sessionId);
    return;
  }
  if (s.editMode && s.sessionId) {
    await saveSetupEdit(gen, { startAfter: true });
    return;
  }
  s.formError = "";
  s.startError = "";
  s.errorFields = {};
  s.starting = true;
  s.startedAt = Date.now();
  if (!s.sessionId) {
    s.creating = true;
    renderSetup(s.sessionId);
    let created;
    try {
      created = await api("/setup/sessions", { method: "POST", body: setupPayload(), idempotencyKey: uid() });
    } catch (err) {
      if (!isCurrent(gen)) return;
      s.creating = false;
      s.starting = false;
      s.startError = err.message || String(err);
      s.errorFields = err.payload?.fields || {};
      renderSetup(s.sessionId);
      return;
    }
    if (!isCurrent(gen)) {
      s.creating = false;
      s.starting = false;
      s.session = created;
      s.sessionId = created.session_id;
      s.form.apiKey = "";
      return;
    }
    s.session = created;
    s.sessionId = created.session_id;
    s.form.apiKey = "";
    s.creating = false;
    history.replaceState(null, "", `#/setup/${encodeURIComponent(created.session_id)}`);
    renderSetup(s.sessionId);
  }
  await launchSetupSession(s.sessionId, gen);
}

async function launchSetupSession(sessionId, gen, options = {}) {
  const s = state.setup;
  const retry = Boolean(options.retry);
  if (!s.starting) {
    s.starting = true;
    s.startedAt = Date.now();
    s.startError = "";
    s.errorFields = {};
  }
  beginSetupPolling(sessionId, gen);
  try {
    const action = retry ? ":retry" : ":start";
    const started = await api(`/setup/sessions/${encodeURIComponent(sessionId)}${action}`, {
      method: "POST",
      body: { reason: retry ? "retry guided setup" : "guided setup", actor: currentActor() },
      idempotencyKey: uid(),
    });
    if (!isCurrent(gen)) {
      state.setup.session = started;
      state.setup.starting = started.status === "starting";
      return;
    }
    s.session = started;
    s.sessionId = started.session_id || sessionId;
    s.startError = started.error?.detail || "";
    s.errorFields = started.error?.fields || {};
    if (started.run_id) {
      s.starting = false;
      s.creating = false;
      s.finished = true;
      stopSetupPoll();
      toast("Evaluation started", "ok", 5000);
      navigate(`runs/${encodeURIComponent(started.run_id)}`);
      return;
    }
    if (started.status === "failed" || started.status === "cancelled") {
      s.starting = false;
      s.creating = false;
      stopSetupPoll();
      renderSetup(sessionId);
      return;
    }
    // 202: the durable job is queued/running. Polling owns the transition to
    // a run (or a failure) from here; no long request is held open.
    s.starting = true;
    s.creating = false;
    renderSetup(sessionId);
  } catch (err) {
    if (!isCurrent(gen)) return;
    s.starting = false;
    s.creating = false;
    s.startError = err.message || String(err);
    s.errorFields = err.payload?.fields || {};
    try {
      const fresh = await api(`/setup/sessions/${encodeURIComponent(sessionId)}`);
      if (isCurrent(gen)) s.session = fresh;
    } catch { /* keep the original error */ }
    stopSetupPoll();
    if (isCurrent(gen)) renderSetup(s.sessionId);
  }
}

function stopSetupPoll() {
  clearTimeout(state.setup.poll);
  state.setup.poll = null;
  state.setup.pollSession = "";
}

function beginSetupPolling(sessionId, gen) {
  if (!sessionId) return;
  if (state.setup.poll && state.setup.pollSession === sessionId) return;
  stopSetupPoll();
  state.setup.pollSession = sessionId;
  const tick = async () => {
    if (!isCurrent(gen) || state.route !== "setup") { stopSetupPoll(); return; }
    try {
      const session = await api(`/setup/sessions/${encodeURIComponent(sessionId)}`);
      if (!isCurrent(gen) || state.route !== "setup") return;
      const s = state.setup;
      if (!s.sessionId || s.sessionId === sessionId) {
        s.sessionId = sessionId;
        s.session = session;
        if (session.job?.started_at && !s.startedAt) s.startedAt = Number(session.job.started_at) * 1000;
      }
      if (session.run_id) {
        s.starting = false;
        s.creating = false;
        s.finished = true;
        stopSetupPoll();
        toast("Evaluation started", "ok", 5000);
        navigate(`runs/${encodeURIComponent(session.run_id)}`);
        return;
      }
      if (session.status === "failed") {
        s.starting = false;
        s.creating = false;
        s.startError = session.error?.detail || s.startError || "Setup failed.";
        s.errorFields = session.error?.fields || s.errorFields || {};
        stopSetupPoll();
        if (state.route === "setup") renderSetup(sessionId);
        return;
      }
      if (session.status === "cancelled") {
        s.starting = false;
        s.creating = false;
        s.startError = session.error?.detail || "Setup was cancelled.";
        s.errorFields = session.error?.fields || {};
        stopSetupPoll();
        if (state.route === "setup") renderSetup(sessionId);
        return;
      }
      if (state.route === "setup") {
        if (s.sessionId === sessionId && (s.starting || s.session?.status === "starting" || document.querySelector("[data-setup-starting]"))) {
          renderSetup(sessionId);
        } else if ($("#setup-panel")) {
          renderSetup(sessionId);
        }
      }
    } catch { /* keep the last honest state; the next poll retries */ }
    if (isCurrent(gen) && state.route === "setup") state.setup.poll = setTimeout(tick, 1500);
  };
  state.setup.poll = setTimeout(tick, 500);
}

async function renderSetupSession(sessionId, gen) {
  const s = state.setup;
  if (s.session?.session_id !== sessionId) {
    s.resumeLoading = true;
    s.resumeError = "";
    const app = pageHost(gen);
    if (app) app.innerHTML = `<div class="loading-line"><span class="spinner"></span> loading setup session</div>`;
    try {
      const session = await api(`/setup/sessions/${encodeURIComponent(sessionId)}`);
      if (!isCurrent(gen) || state.route !== "setup") return;
      s.session = session;
      s.sessionId = sessionId;
      s.starting = session.status === "starting";
      s.startedAt = session.status === "starting" ? Date.now() : 0;
      if (session.request) s.form = { ...s.form, ...session.request };
    } catch (err) {
      if (!isCurrent(gen) || state.route !== "setup") return;
      s.resumeLoading = false;
      s.resumeError = err.message || String(err);
    }
    s.resumeLoading = false;
  }
  const app = pageHost(gen);
  if (!app) return;
  if (s.resumeError) {
    app.innerHTML = `<div class="empty"><div class="icon">!</div><h3>Setup session not found</h3><p>${esc(s.resumeError)}</p><a class="btn btn-primary" href="#/setup">Start a new evaluation</a><a class="btn" href="#/runs">Runs</a></div>`;
    return;
  }
  const session = s.session;
  if (!session) return;
  if (session.status === "starting" || s.starting) {
    app.innerHTML = setupSessionShell(session, setupStartingView());
    beginSetupPolling(sessionId, gen);
    bindSetupCancel(sessionId);
    return;
  }
  app.innerHTML = setupSessionShell(session, setupSessionBody(session));
  $("[data-setup-resume-start]")?.addEventListener("click", async () => {
    s.starting = true;
    s.startedAt = Date.now();
    s.startError = "";
    renderSetup(sessionId);
    await launchSetupSession(sessionId, state.generation, {
      retry: session.status === "failed" || session.status === "cancelled",
    });
  });
  $("[data-setup-edit]")?.addEventListener("click", (event) => {
    if (event.currentTarget.disabled) return;
    s.form = setupFormFromSession(session);
    s.editMode = true;
    s.step = 1;
    s.formError = "";
    s.startError = "";
    s.errorFields = {};
    s.starting = false;
    s.focusStep = true;
    renderSetup(sessionId);
  });
  $("[data-setup-duplicate]")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (button.disabled) return;
    button.disabled = true;
    try {
      const copy = await api(`/setup/sessions/${encodeURIComponent(sessionId)}:duplicate`, {
        method: "POST",
        body: { reason: "duplicated from the setup page", actor: currentActor() },
        idempotencyKey: uid(),
      });
      s.session = copy;
      s.sessionId = copy.session_id;
      s.editMode = false;
      s.form = setupFormFromSession(copy);
      s.starting = false;
      history.replaceState(null, "", `#/setup/${encodeURIComponent(copy.session_id)}`);
      toast(`Duplicated to ${copy.session_id}`, "ok", 5000);
      renderSetup(copy.session_id);
    } catch (err) {
      button.disabled = false;
      toast(err.message || String(err), "error", 7000);
    }
  });
  $("[data-setup-delete]")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (button.disabled) return;
    const confirmed = await modal({
      title: "Delete setup session",
      body: `Delete <code class="code">${esc(sessionId)}</code>? This removes its setup jobs and the session-owned secret reference. The audit trail is kept. Runs are never deleted here, and this cannot be undone.`,
      confirm: "Delete session",
      danger: true,
    });
    if (!confirmed) return;
    button.disabled = true;
    try {
      const result = await api(`/setup/sessions/${encodeURIComponent(sessionId)}?actor=${encodeURIComponent(currentActor())}`, {
        method: "DELETE",
      });
      s.session = null;
      s.sessionId = "";
      s.editMode = false;
      toast(result?.already_deleted ? "Setup session was already deleted" : "Setup session deleted", "ok", 5000);
      if (location.hash && location.hash !== "#/setup") navigate("setup");
      else { resetSetupState(); renderSetup(); }
    } catch (err) {
      button.disabled = false;
      toast(err.message || String(err), "error", 7000);
    }
  });
  $("[data-setup-new]")?.addEventListener("click", (event) => {
    event.preventDefault();
    resetSetupState();
    navigate("setup");
  });
}

function setupSessionShell(session, body) {
  const progress = session.progress || {};
  return `<div class="page-head"><div><div class="eyebrow">Saved setup session</div><h1>${esc(session.session_id)}</h1><div class="sub">${esc(session.repo?.repo_url || "")} · ${esc(session.scope || "full")} · ${dateTime(session.created_at)}</div></div><div class="flex gap-8 wrap">${badge(session.status)}<a class="btn" href="#/runs">Runs</a></div></div>
  <div class="confidence mb-16"><span class="small">${Number(progress.percent || 0)}%</span><div class="bar"><i style="width:${Number(progress.percent || 0)}%"></i></div><span class="small">${esc(progress.message || "")}</span></div>
  ${body}`;
}

function setupSessionBody(session) {
  const progress = session.progress || {};
  const job = session.job || {};
  const model = session.model || {};
  const benchmarks = session.benchmarks || [];
  const error = session.error || job.error;
  const gates = session.gates?.checks || [];
  return `<div class="setup-layout">
    <div class="setup-main">
      <div class="card">
        <div class="flex between center wrap gap-8"><div><div class="kicker">Status</div><div class="card-title">${esc(session.status)}</div></div>${session.run_id ? `<a class="btn btn-primary btn-small" href="#/runs/${encodeURIComponent(session.run_id)}">Open run →</a>` : ""}</div>
        <div class="small mt-12">
          <div class="flex between gap-8"><span class="muted">repo</span><span class="mono tiny truncate">${esc(session.repo?.repo_url || "")}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">commit</span><span class="mono tiny">${esc(session.repo?.resolved_commit || session.repo?.commit || "HEAD")}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">benchmarks</span><span class="mono">${benchmarks.length || session.benchmark_version_ids?.length || 0}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">selected tasks</span><span class="mono">${session.selected_task_ids?.length || 0}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">trials</span><span class="mono">${progress.trials_total ?? "?"}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">concurrency</span><span class="mono">${fmtNum(session.concurrency?.max_trials ?? "?")} · ${esc(session.concurrency?.source || "unknown")}${session.concurrency?.immutable ? " · locked" : ""}</span></div>
          ${session.concurrency?.reason ? `<div class="muted tiny mt-4">${esc(session.concurrency.reason)}</div>` : ""}
          <div class="flex between gap-8 mt-4"><span class="muted">model</span><span class="mono tiny">${esc(model.model_id || model.model_ref || "")} · ${esc(model.provider || "")}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">key</span><span class="mono">${model.key_present ? "configured" : "not configured"}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">assistant</span><span class="mono tiny">${esc(session.assistant_harness?.id || "")}${session.assistant_harness?.installed ? " · installed" : " · not installed"}</span></div>
          ${job.job_id ? `<div class="flex between gap-8 mt-4"><span class="muted">setup job</span><span class="mono tiny">${esc(job.status || "")} · ${esc(job.phase || "")}${job.attempt ? ` · attempt ${Number(job.attempt)}/${Number(job.max_attempts || 1)}` : ""}</span></div>` : ""}
          ${job.cancel_requested ? `<div class="flex between gap-8 mt-4"><span class="muted">cancel</span><span class="small">requested — stops at the next phase boundary</span></div>` : ""}
        </div>
        ${session.warnings?.length ? `<div class="notice warn mt-12"><div>${session.warnings.map(esc).join("<br/>")}</div></div>` : ""}
        ${error ? `<div class="notice danger mt-12" role="alert"><div><strong>${esc(error.title || "Setup failed")}</strong><div class="mt-4">${esc(error.detail || "")}</div>${Object.entries(error.fields || {}).map(([key, value]) => `<div class="flex between gap-8 mt-4"><span class="mono tiny">${esc(key)}</span><span class="small">${esc(String(value))}</span></div>`).join("")}</div></div>` : ""}
        ${gates.length ? `<div class="kicker mt-16">Onboarding gates</div><div class="gate-list mt-8">${gates.map((g) => `<div class="gate-row"><span class="gate-dot ${esc(g.status)}">${g.status === "pass" ? "✓" : g.status === "fail" ? "×" : "·"}</span><div><div class="gate-name">${esc(g.id || g.gate_id)}</div><div class="gate-detail">${esc(g.detail || "")}</div></div></div>`).join("")}</div>` : ""}
        ${setupSessionActions(session)}
      </div>
    </div>
    <aside class="setup-aside"><div class="card"><div class="kicker">Durable session</div><div class="muted small mt-8">The setup session and its job are stored by the API. Reloading this link re-reads the same phase; starting it twice links at most one run. Editing a draft or failed session updates this same id and writes an audit event.</div><div class="notice info mt-12"><div>${session.status === "failed" ? "A failed session can be retried with its saved inputs, edited in place, duplicated, or deleted. Deletion is confirmed and cascades its jobs and session-owned secret reference." : session.status === "cancelled" ? "This setup was cancelled before a run existed. Retry uses the saved inputs; cancelled sessions are kept as history and are not deletable." : session.status === "draft" ? "This draft is validated and saved. It can be edited without a new session id, duplicated, started, or deleted." : session.status === "starting" ? "The setup job runs in the worker independently of this page; closing or reloading it does not cancel the job. Cancel is cooperative at the next phase boundary." : "The run continues in the worker independently of this page. Setup inputs are frozen once a run exists; duplicate the session to change them."}</div></div></aside>
  </div>`;
}

function setupActionAllowed(session, name, fallback) {
  const entry = session?.actions?.[name];
  if (entry && typeof entry.allowed === "boolean") return entry;
  return { allowed: Boolean(fallback), reason: fallback ? "" : "This action is not available for the current session state." };
}

function setupSessionActions(session) {
  const status = session?.status || "draft";
  const canStart = setupActionAllowed(session, "start", !session?.run_id && ["draft", "failed", "cancelled"].includes(status));
  const canRetry = setupActionAllowed(session, "retry", ["failed", "cancelled"].includes(status));
  const canEdit = setupActionAllowed(session, "edit", ["draft", "failed"].includes(status) && !session?.run_id);
  const canDelete = setupActionAllowed(session, "delete", ["draft", "failed"].includes(status) && !session?.run_id);
  const canDuplicate = setupActionAllowed(session, "duplicate", true);
  const startLabel = status === "failed" || status === "cancelled" ? "Retry start" : "Start evaluation";
  const disabled = (entry) => entry.allowed ? "" : `disabled title="${esc(entry.reason)}"`;
  const reasons = [
    ["Edit", canEdit],
    ["Delete", canDelete],
    ["Retry", canRetry],
    ["Start", canStart],
  ].filter(([, entry]) => !entry.allowed).map(([label, entry]) => `<div><strong>${label} unavailable:</strong> ${esc(entry.reason)}</div>`);
  return `<div class="wizard-actions mt-20">
    ${canStart.allowed && !canRetry.allowed ? `<button type="button" class="btn btn-primary" data-setup-resume-start>${startLabel} →</button>` : ""}
    ${canRetry.allowed ? `<button type="button" class="btn btn-primary" data-setup-resume-start>Retry start →</button>` : ""}
    ${!canStart.allowed && !canRetry.allowed ? `<button type="button" class="btn btn-primary" data-setup-resume-start disabled title="${esc(canStart.reason || canRetry.reason)}">${startLabel} →</button>` : ""}
    <button type="button" class="btn" data-setup-edit ${disabled(canEdit)}>Edit inputs</button>
    <button type="button" class="btn" data-setup-duplicate ${disabled(canDuplicate)}>Duplicate</button>
    <button type="button" class="btn btn-ghost" data-setup-delete ${disabled(canDelete)}>Delete session</button>
    ${session?.run_id ? `<a class="btn btn-primary" href="#/runs/${encodeURIComponent(session.run_id)}">Open run →</a>` : ""}
    <a class="btn" href="#/setup" data-setup-new>New evaluation</a>
  </div>
  ${reasons.length ? `<div class="notice info mt-12 muted small" data-setup-action-reasons>${reasons.join("")}</div>` : ""}`;
}

/* ------------------------------------------------------------------ */
/* handoff evaluation                                                 */
/* ------------------------------------------------------------------ */
function handoffDone(run) {
  return ["COMPLETED", "FAILED", "CANCELLED"].includes(run?.status);
}

function handoffProgress(run) {
  const counts = run?.trial_counts || {};
  const total = Object.values(counts).reduce((n, v) => n + Number(v || 0), 0) || run?.totals?.trials || 0;
  const done = (counts.VERDICT || 0) + (counts.DEAD || 0);
  const pct = total ? Math.round(100 * done / total) : 0;
  return { total, done, pct };
}

async function handoffTasksFor(version) {
  if (version?.tasks?.length) return version.tasks;
  if (!version) return [];
  const data = await api(`/benchmarks/${encodeURIComponent(version.benchmark_id)}/versions/${encodeURIComponent(version.version)}`);
  return data.tasks || [];
}

async function renderHandoff() {
  const gen = state.generation;
  const h = state.handoff;
  if (!h.versions?.length || !state.models.length) {
    const [benchData, modelData] = await Promise.all([api("/benchmarks"), api("/models")]);
    if (!isCurrent(gen)) return;
    state.models = modelData.items;
    h.versions = benchData.items.flatMap((b) => b.versions.map((v) => ({
      ...v,
      benchmark: b.benchmark,
      tasks: b.latest?.version?.benchmark_version_id === v.benchmark_version_id ? (b.latest.tasks || []) : [],
    })));
    if (!h.benchmark) h.benchmark = h.versions[0]?.benchmark_version_id || "";
    const selected = h.versions.find((v) => v.benchmark_version_id === h.benchmark) || h.versions[0];
    if (!h.taskOptions) h.taskOptions = selected?.tasks || [];
    if (!h.tasks.length) h.tasks = (h.taskOptions || []).map((t) => t.task_id);
    if (!h.models.length) {
      // Never pre-select the fixture arm: a handoff plan must name a real model
      // or leave the arm empty for an explicit choice (the CLI already refuses
      // to default to fixture-model).
      h.models = defaultModelRefs(state.models);
    }
  }
  const app = pageHost(gen);
  if (!app) return;
  const version = h.versions.find((v) => v.benchmark_version_id === h.benchmark) || h.versions[0];
  if (!h.taskOptions?.length && version?.tasks?.length) h.taskOptions = version.tasks;
  const tasks = h.taskOptions || version?.tasks || [];
  const selectedTasks = new Set(h.tasks);
  const selectedModels = new Set(h.models);
  const running = h.busy;
  const result = h.result;
  const run = h.run || result?.run || null;
  const progress = handoffProgress(run);

  if (running) {
    // Do not re-render the form while polling: it would discard edits. Show a
    // read-only progress view until the handoff finishes.
    app.innerHTML = `
      <div class="page-head"><div><div class="eyebrow">v2 handoff</div><h1>Handoff running</h1><div class="sub">The run continues in the worker if you leave this page. Progress is polled from the run API.</div></div></div>
      <div class="panel panel-body" style="max-width:760px;margin:0 auto">
        <div class="flex between center wrap gap-8"><div><div class="kicker">${esc(h.stage || "working")}</div><div class="card-title">${esc(result?.harness?.name || h.repoUrl || "repository")}</div></div>${run ? badge(run.status) : '<span class="spinner"></span>'}</div>
        ${run ? `<div class="stat-value mono mt-16">${progress.done}<span class="faint">/${progress.total || "?"}</span></div><div class="stat-label">${progress.pct}% terminal · ${esc(run.status)}</div><div class="confidence mt-8"><div class="bar"><i style="width:${progress.pct}%"></i></div></div>` : `<div class="loading-line mt-16"><span class="spinner"></span> cloning the exact commit and running the nine onboarding gates</div>`}
        <div class="flex gap-8 mt-16 wrap">${run ? `<a class="btn btn-small btn-primary" href="#/runs/${encodeURIComponent(run.run_id)}">Open run</a>` : ""}<a class="btn btn-small" href="#/">Overview</a></div>
        ${h.error ? `<div class="notice danger mt-12"><div>${esc(h.error)}</div></div>` : ""}
      </div>`;
    if (run?.run_id && !handoffDone(run) && !h.poll) pollHandoff(run.run_id, gen);
    return;
  }

  app.innerHTML = `
    <div class="page-head">
      <div><div class="eyebrow">v2 handoff</div><h1>Repository in, measured run out</h1><div class="sub">One call clones the exact commit, runs deterministic onboarding gates, freezes a manifest, plans and starts a run, then optionally repairs and verifies. The handoff agent proposes; gates dispose.</div></div>
      <a class="btn" href="#/onboard">Manual onboarding</a>
    </div>

    <div class="split">
      <div>
        <div class="card">
          <div class="kicker">Repository</div>
          <div class="field mt-8"><label for="handoff-repo">Repository URL</label><input id="handoff-repo" type="text" placeholder="https://github.com/org/harness" value="${esc(h.repoUrl || "")}" /><div class="hint">Fixture: <button class="link" style="background:none;border:0;padding:0" id="handoff-fixture">use the demo harness</button> · no network required.</div></div>
          <div class="form-row"><div class="field"><label for="handoff-commit">Commit / branch</label><input id="handoff-commit" type="text" placeholder="empty for HEAD" value="${esc(h.commit || "")}" /></div><div class="field"><label for="handoff-subdir">Subdirectory</label><input id="handoff-subdir" type="text" value="${esc(h.subdir || ".")}" /></div></div>
          <div class="field"><label for="handoff-family">Benchmark family hint</label><select id="handoff-family">${[["terminal-bench", "Terminal-Bench"], ["swe-bench", "SWE-bench"], ["custom", "Custom suite"]].map(([value, label]) => `<option value="${value}" ${h.family === value ? "selected" : ""}>${label}</option>`).join("")}</select><div class="hint">A hint for onboarding; the gates decide what the manifest can run.</div></div>
        </div>

        <div class="card mt-16">
          <div class="kicker">Benchmark and tasks</div>
          <div class="field mt-8"><label for="handoff-benchmark">Benchmark version</label><select id="handoff-benchmark">${h.versions.map((v) => `<option value="${esc(v.benchmark_version_id)}" ${v.benchmark_version_id === (version?.benchmark_version_id || "") ? "selected" : ""}>${esc(v.benchmark.name)} @${esc(v.version)} · ${v.verifier_mode} · ${v.task_count} tasks</option>`).join("")}</select></div>
          <div class="flex between center mt-12"><div class="kicker">Task subset</div><button class="btn btn-small" id="handoff-select-all">Select all</button></div>
          <div id="handoff-task-list" class="mt-8" style="max-height:220px;overflow:auto">${tasks.map((t) => `<label class="check mb-6"><input type="checkbox" name="handoff-task" value="${esc(t.task_id)}" ${selectedTasks.has(t.task_id) ? "checked" : ""} /><span><span class="name">${esc(t.task_id)}</span><span class="meta">${esc(t.verifier_mode)} · ${esc(t.metadata?.difficulty || "")}</span></span></label>`).join("") || '<div class="muted small">Select a benchmark version to load its tasks.</div>'}</div>
        </div>

        <div class="card mt-16">
          <div class="kicker">Model arms</div>
          ${state.models.map((m) => `<label class="check mb-6"><input type="checkbox" name="handoff-model" value="${esc(m.ref)}" ${selectedModels.has(m.ref) ? "checked" : ""} /><span class="grow"><span class="name">${esc(m.model_label || m.model_id)}</span><span class="meta">${esc(m.model_id)} · ${costStatusLabel(m.cost_status ?? (m.price_known ? "KNOWN" : "UNKNOWN"))}</span></span></label>`).join("")}
        </div>

        <div class="card mt-16">
          <div class="kicker">Controls</div>
          <div class="form-row-3 mt-8">
            <div class="field"><label for="handoff-trials">Trials per task</label><input id="handoff-trials" type="number" min="1" value="${Number(h.trials || 1)}" /></div>
            <div class="field"><label for="handoff-repeats">Verifier repeats</label><input id="handoff-repeats" type="number" min="1" value="${Number(h.repeats || 2)}" /></div>
            <div class="field"><label for="handoff-timeout">Timeout (s)</label><input id="handoff-timeout" type="number" min="30" value="${Number(h.timeout || 600)}" /></div>
          </div>
          <label class="check mt-8"><input type="checkbox" id="handoff-auto-repair" ${h.autoRepair ? "checked" : ""} /><span><span class="name">Run guardian repair when the run finishes</span><span class="meta">Executes proposed/approved bounded repair actions. Recipe patches remain review-only.</span></span></label>
          <label class="check mt-6"><input type="checkbox" id="handoff-auto-verify" ${h.autoVerify ? "checked" : ""} /><span><span class="name">Verify the evidence bundle</span><span class="meta">Recomputes the manifest digest and every artifact hash through the API.</span></span></label>
          <button class="btn btn-primary btn-wide mt-16" id="handoff-submit" ${running ? "disabled" : ""}>${running ? '<span class="spinner"></span> handoff running' : "Evaluate repository"}</button>
          ${h.error ? `<div class="notice danger mt-12"><div>${esc(h.error)}</div></div>` : ""}
        </div>
      </div>

      <div>
        ${result ? `<div class="card">
          <div class="flex between center"><div><div class="kicker">Handoff result</div><div class="card-title">${esc(result.harness?.name || "harness")}</div><div class="card-sub mono tiny">${esc(result.harness?.manifest_id || "")} · ${esc(result.harness?.status || "")}</div></div>${badge(run?.status || "unknown")}</div>
          <div class="small mt-12">
            <div class="flex between gap-8"><span class="muted">run</span><a class="link mono tiny" href="#/runs/${encodeURIComponent(run?.run_id || "")}">${esc(run?.run_id || "—")}</a></div>
            <div class="flex between mt-4"><span class="muted">score</span><span class="mono">${run?.totals?.passed ?? 0}/${run?.totals?.scored ?? 0} scored · ${run?.totals?.excluded ?? 0} excluded</span></div>
            <div class="flex between mt-4"><span class="muted">cost</span><span class="mono">${fmtCost(run?.totals?.cost_usd, run?.totals?.cost_status, !(run?.totals?.unknown_price_calls))}</span></div>
            <div class="flex between mt-4"><span class="muted">plan</span><span class="mono">${result.plan?.trials ?? "—"} trials</span></div>
          </div>
          ${result.plan?.warnings?.length ? `<div class="notice warn mt-12"><div>${result.plan.warnings.map(esc).join("<br/>")}</div></div>` : ""}
          <div class="kicker mt-16">Repair</div>
          ${h.repair ? `<div class="small mt-8"><div class="flex between"><span class="muted">executed</span><span class="mono">${h.repair.executed?.length || 0}</span></div><div class="flex between mt-4"><span class="muted">escalated</span><span class="mono">${h.repair.escalated?.length || 0}</span></div></div>` : `<div class="muted small mt-8">${h.autoRepair ? "Repair has not run yet." : "Automatic repair is off. Use the Repair action on the run page."}</div>`}
          <div class="kicker mt-16">Evidence</div>
          ${h.verification ? `<div class="notice ${h.verification.ok ? "ok" : "danger"} mt-8"><div>${h.verification.ok ? `Verified ${h.verification.artifacts_checked} artifacts.` : `Verification failed: ${esc((h.verification.errors || []).join("; "))}`}</div></div>` : `<div class="muted small mt-8">${h.autoVerify ? "Verification has not run yet." : "Automatic verification is off."}</div>`}
          <div class="flex gap-8 mt-16 wrap"><a class="btn btn-small btn-primary" href="#/runs/${encodeURIComponent(run?.run_id || "")}">Open run</a><a class="btn btn-small" href="#/runs/${encodeURIComponent(run?.run_id || "")}/checkpoints">Checkpoints</a><a class="btn btn-small" href="#/runs/${encodeURIComponent(run?.run_id || "")}/report">Report</a><button class="btn btn-small" id="handoff-reset">Run another</button></div>
        </div>` : `<div class="card"><div class="kicker">What the handoff does</div><ol class="muted small" style="padding-left:18px;line-height:1.9"><li>Resolve and clone the exact commit.</li><li>Scan, propose, and run nine deterministic gates.</li><li>Freeze the manifest when gates pass.</li><li>Create → plan → start an immutable run.</li><li>Poll progress, then optionally repair and verify.</li></ol><div class="notice info mt-12"><div>This is the same pipeline as <code class="code">benchy handoff evaluate</code>. Nothing is fabricated: the run id and evidence links come from the API.</div></div></div>`}

        <div class="card mt-16"><div class="kicker">Other v2 surfaces</div><div class="muted small mt-8"><a class="link" href="#/runs">Runs</a> · checkpoints and repair are in each run's Checkpoints tab and Repair action.<br/><a class="link" href="#/agents">Agents</a> · onboarding agent traces and proposal approve/reject.</div></div>
      </div>
    </div>`;

  $("#handoff-fixture")?.addEventListener("click", () => { const el = $("#handoff-repo"); if (el) el.value = "fixture://demo-harness"; });
  $("#handoff-select-all")?.addEventListener("click", () => $$("input[name=handoff-task]").forEach((c) => (c.checked = true)));
  $("#handoff-benchmark")?.addEventListener("change", async () => {
    const selected = h.versions.find((v) => v.benchmark_version_id === $("#handoff-benchmark").value);
    h.benchmark = selected?.benchmark_version_id || "";
    h.taskOptions = [];
    h.tasks = [];
    if (selected) {
      try { h.taskOptions = await handoffTasksFor(selected); } catch (err) { toast(err.message, "error", 7000); }
    }
    if (!isCurrent(gen)) return;
    h.tasks = (h.taskOptions || []).map((t) => t.task_id);
    renderHandoff();
  });
  $("#handoff-submit")?.addEventListener("click", () => submitHandoff(gen));
  $("#handoff-reset")?.addEventListener("click", () => {
    stopHandoffPoll();
    state.handoff = { ...state.handoff, busy: false, stage: "", result: null, run: null, repair: null, verification: null, error: "", poll: null };
    renderHandoff();
  });
  if (running && run?.run_id && !handoffDone(run) && !h.poll) pollHandoff(run.run_id, gen);
}

function stopHandoffPoll() {
  clearTimeout(state.handoff.poll);
  state.handoff.poll = null;
}

async function submitHandoff(gen = state.generation) {
  const h = state.handoff;
  const repo = $("#handoff-repo")?.value.trim() || "";
  if (!repo) { toast("Repository URL is required", "error"); return; }
  h.repoUrl = repo;
  h.commit = $("#handoff-commit")?.value.trim() || "";
  h.subdir = $("#handoff-subdir")?.value.trim() || ".";
  h.family = $("#handoff-family")?.value || "terminal-bench";
  h.benchmark = $("#handoff-benchmark")?.value || h.benchmark;
  h.tasks = $$("input[name=handoff-task]:checked").map((c) => c.value);
  h.models = $$("input[name=handoff-model]:checked").map((c) => c.value);
  h.trials = Number($("#handoff-trials")?.value || 1);
  h.repeats = Number($("#handoff-repeats")?.value || 2);
  h.timeout = Number($("#handoff-timeout")?.value || 600);
  h.autoRepair = !!$("#handoff-auto-repair")?.checked;
  h.autoVerify = !!$("#handoff-auto-verify")?.checked;
  if (!h.tasks.length) { toast("Select at least one task", "error"); return; }
  if (!h.models.length) { toast("Select at least one model", "error"); return; }
  stopHandoffPoll();
  h.busy = true; h.stage = "cloning, scanning, and running gates"; h.error = "";
  h.result = null; h.run = null; h.repair = null; h.verification = null;
  renderHandoff();
  try {
    const result = await api("/handoff/evaluate", {
      method: "POST",
      idempotencyKey: uid(),
      body: {
        repo_url: h.repoUrl, commit: h.commit, subdir: h.subdir,
        benchmark_version_id: h.benchmark, task_ids: h.tasks, model_refs: h.models,
        benchmark_family: h.family, freeze: true, trials_per_task: h.trials,
        verification_repeats: h.repeats, wait: false, timeout_s: h.timeout,
      },
    });
    h.result = result;
    h.run = result.run;
    h.stage = "run started; polling progress";
    if (isCurrent(gen)) {
      renderHandoff();
      if (!state.handoff.poll) pollHandoff(result.run.run_id, gen);
    } else if (state.route === "handoff") {
      renderHandoff();
      if (!state.handoff.poll) pollHandoff(result.run.run_id, state.generation);
    }
  } catch (err) {
    h.busy = false;
    h.error = err.message || String(err);
    if (isCurrent(gen)) renderHandoff();
  }
}

function pollHandoff(runId, gen) {
  stopHandoffPoll();
  const tick = async () => {
    if (!isCurrent(gen) || state.route !== "handoff") { stopHandoffPoll(); return; }
    try {
      const run = await api(`/runs/${encodeURIComponent(runId)}`);
      if (!isCurrent(gen)) return;
      state.handoff.run = run;
      if (handoffDone(run)) {
        stopHandoffPoll();
        state.handoff.stage = "run finished";
        renderHandoff();
        if (state.handoff.autoRepair) {
          state.handoff.stage = "executing guardian repair";
          renderHandoff();
          try {
            state.handoff.repair = await api(`/handoff/runs/${encodeURIComponent(runId)}:repair`, { method: "POST", body: {}, idempotencyKey: uid() });
          } catch (err) { state.handoff.error = `repair: ${err.message}`; }
          if (!isCurrent(gen)) return;
        }
        if (state.handoff.autoVerify) {
          state.handoff.stage = "verifying evidence";
          renderHandoff();
          try {
            state.handoff.verification = await api(`/runs/${encodeURIComponent(runId)}:verify`, { method: "POST", body: {}, idempotencyKey: uid() });
          } catch (err) {
            state.handoff.error = `${state.handoff.error ? state.handoff.error + "; " : ""}verify: ${err.message}`;
            state.handoff.verification = { ok: false, errors: [err.message || String(err)] };
          }
          if (!isCurrent(gen)) return;
        }
        state.handoff.busy = false;
        state.handoff.stage = "complete";
        renderHandoff();
        return;
      }
      state.handoff.stage = `run ${run.status.toLowerCase()}`;
      renderHandoff();
      state.handoff.poll = setTimeout(tick, 1500);
    } catch (err) {
      if (!isCurrent(gen)) return;
      state.handoff.poll = setTimeout(tick, 2500);
    }
  };
  state.handoff.poll = setTimeout(tick, 800);
}

/* ------------------------------------------------------------------ */
/* new run                                                            */
/* ------------------------------------------------------------------ */
async function renderNewRun(query) {
  const gen = state.generation;
  plannedRun = null;
  const [harnesses, benchmarks, models] = await Promise.all([api("/harnesses"), api("/benchmarks"), api("/models")]);
  const app = pageHost(gen);
  if (!app) return;
  // No model is pre-selected on a fresh plan; the only default is the first
  // real endpoint model (never the fixture arm), so a fixture run has to be an
  // explicit choice.
  const defaultModelRef = defaultModelRefs(models.items)[0] || "";
  const frozen = harnesses.items.filter((h) => h.status === "frozen");
  const bmvs = benchmarks.items.flatMap((b) => b.versions.map((v) => ({ ...v, benchmark: b.benchmark, tasks: b.latest?.version?.benchmark_version_id === v.benchmark_version_id ? b.latest.tasks : [] })));
  state.harnesses = frozen; state.benchmarks = benchmarks.items; state.models = models.items;
  const selectedHarness = query.harness || frozen[0]?.manifest_id || "";
  const selectedBmv = query.benchmark || bmvs[0]?.benchmark_version_id || "";
  const chosen = bmvs.find((b) => b.benchmark_version_id === selectedBmv) || bmvs[0];
  const tasks = chosen?.tasks || [];
  app.innerHTML = `
    <div class="page-head"><div><div class="eyebrow">New measurement</div><h1>Plan a run</h1><div class="sub">A run is immutable: harness manifest, benchmark digest, task subset, model arms, budget, retries, and verifier repeats. Change any of them and it is a new run.</div></div><a class="btn" href="#/onboard">Onboard a harness</a></div>
    ${!frozen.length ? `<div class="empty"><div class="icon">◌</div><h3>No frozen harness</h3><p>A run requires a frozen manifest. Onboard a repo and freeze it first, or run the demo which does both.</p><div class="flex gap-8" style="justify-content:center"><a class="btn btn-primary" href="#/onboard">Onboard</a><button class="btn" id="demo-btn">Run demo</button></div></div>` : `
    <div class="split">
      <div>
        <div class="card">
          <div class="kicker">Harness</div>
          <div class="field"><select id="run-harness" aria-label="Harness manifest">${frozen.map((h) => `<option value="${esc(h.manifest_id)}" ${h.manifest_id === selectedHarness ? "selected" : ""}>${esc(h.name)} · ${esc(h.manifest_id)} · ${short(h.content_hash, 10)}</option>`).join("")}</select></div>
          <div class="kicker mt-16">Benchmark version</div>
          <div class="field"><select id="run-benchmark" aria-label="Benchmark version">${bmvs.map((b) => `<option value="${esc(b.benchmark_version_id)}" ${b.benchmark_version_id === selectedBmv ? "selected" : ""}>${esc(b.benchmark.name)} @${esc(b.version)} · ${b.verifier_mode} · ${b.task_count} tasks</option>`).join("")}</select></div>
          <div class="flex between center mt-16"><div class="kicker">Task subset</div><button class="btn btn-small" id="select-all-tasks">Select all</button></div>
          <div id="task-list" class="mt-8" style="max-height:250px;overflow:auto">${tasks.map((t) => `<label class="check mb-6"><input type="checkbox" name="task" value="${esc(t.task_id)}" checked /><span><span class="name">${esc(t.task_id)}</span><span class="meta">${esc(t.verifier_mode)} · ${esc(t.metadata?.difficulty || "")} ${esc((t.metadata?.tags || []).join(", "))}</span></span></label>`).join("") || '<div class="muted small">No tasks loaded for this version.</div>'}</div>
        </div>
        <div class="card mt-16">
          <div class="kicker">Models</div>
          <div class="card-sub mb-12">All model calls go through a per-trial gateway. Unknown price is explicit and token caps still enforce the budget.</div>
          ${models.items.map((m) => `<label class="check mb-6"><input type="checkbox" name="model" value="${esc(m.ref)}" ${m.ref === defaultModelRef ? "checked" : ""} /><span class="grow"><span class="name">${esc(m.model_label || m.model_id)}</span><span class="meta">${esc(m.model_id)} · ${esc(m.provider)} · ${costStatusOf(m.cost_status ?? (m.price_known ? "KNOWN" : "UNKNOWN")) === "UNKNOWN" ? "price unknown" : `${m.pricing?.input_per_1m ?? m.input_per_1m ?? "?"}/${m.pricing?.output_per_1m ?? m.output_per_1m ?? "?"} per 1M`} · ${esc(m.pricing_source)}</span></span>${costBadge(m.cost_status ?? (m.price_known ? "KNOWN" : "UNKNOWN"))}</label>`).join("")}
        </div>
        <div class="card mt-16">
          <div class="kicker">Controls</div>
          <div class="form-row-3 mt-8">
            <div class="field"><label for="run-trials">Trials per task</label><input id="run-trials" type="number" min="1" value="1" /></div>
            <div class="field"><label for="run-repeats">Verifier repeats</label><input id="run-repeats" type="number" min="1" value="2" /></div>
            <div class="field"><label for="run-concurrency">Max concurrency</label><input id="run-concurrency" type="number" min="1" value="2" /></div>
          </div>
          <div class="form-row">
            <div class="field"><label for="run-budget">Budget (USD)</label><input id="run-budget" type="number" min="0" step="0.5" value="5" /></div>
            <div class="field"><label for="run-prompt-cap">Prompt token cap</label><input id="run-prompt-cap" type="number" min="0" value="2000000" /></div>
          </div>
          <details class="mt-8"><summary class="muted small">Advanced metadata / fault injection</summary><div class="field mt-8"><textarea id="run-metadata" aria-label="Advanced metadata and fault injection JSON" placeholder='{"inject": {"oom": {"trial_index": 2}}}'></textarea><div class="hint">Fixture-only fault injection. Planted failures are disclosed in the report.</div></div></details>
        </div>
      </div>
      <div>
        <div class="card" id="plan-card"><div class="kicker">Plan</div><div class="muted small mt-8">Choose a harness, benchmark, tasks, and models, then build the plan. No container is created until you start.</div></div>
        <div class="card mt-16"><div class="kicker">What is frozen</div><div class="muted small mt-8">Harness content hash · benchmark digest · sorted task ids · model ids and prices · budget · retries · verifier repeats · runtime.</div><div class="notice info mt-12"><div>A run id cannot be reused. Completed trials are never re-executed on resume.</div></div></div>
      </div>
    </div>`}
  `;
  $("#demo-btn")?.addEventListener("click", runDemo);
  $("#run-benchmark")?.addEventListener("change", () => { const b = bmvs.find((x) => x.benchmark_version_id === $("#run-benchmark").value); const list = $("#task-list"); if (list && b) list.innerHTML = (b.tasks || []).map((t) => `<label class="check mb-6"><input type="checkbox" name="task" value="${esc(t.task_id)}" checked /><span><span class="name">${esc(t.task_id)}</span><span class="meta">${esc(t.verifier_mode)}</span></span></label>`).join(""); });
  $("#select-all-tasks")?.addEventListener("click", () => $$("input[name=task]").forEach((c) => (c.checked = true)));
  $("#plan-build")?.addEventListener("click", buildPlan);
  // Replace the plan card with the action buttons after render.
  const planCard = $("#plan-card");
  if (planCard && frozen.length) planCard.innerHTML += `<button class="btn btn-primary btn-wide mt-12" id="plan-build">Build plan</button>`;
  $("#plan-build")?.addEventListener("click", buildPlan);
}

function selectedRunValues() {
  return {
    harness: $("#run-harness")?.value || "",
    benchmark: $("#run-benchmark")?.value || "",
    tasks: $$("input[name=task]:checked").map((c) => c.value),
    models: $$("input[name=model]:checked").map((c) => c.value),
    trials: Number($("#run-trials")?.value || 1),
    repeats: Number($("#run-repeats")?.value || 2),
    concurrency: Number($("#run-concurrency")?.value || 2),
    budget: Number($("#run-budget")?.value || 5),
    promptCap: Number($("#run-prompt-cap")?.value || 2000000),
    metadata: $("#run-metadata")?.value?.trim() || "",
  };
}

let plannedRun = null;

async function buildPlan() {
  const gen = state.generation;
  const v = selectedRunValues();
  if (!v.harness) { toast("Select a frozen harness", "error"); return; }
  if (!v.tasks.length) { toast("Select at least one task", "error"); return; }
  if (!v.models.length) { toast("Select at least one model", "error"); return; }
  let metadata = {};
  if (v.metadata) { try { metadata = JSON.parse(v.metadata); } catch { toast("Metadata is not valid JSON", "error"); return; } }
  try {
    const run = await api("/runs", { method: "POST", body: {
      harness_manifest_id: v.harness, benchmark_version_id: v.benchmark,
      arms: [{ benchmark_version_id: v.benchmark, model_ids: v.models }],
      task_ids: v.tasks, trials_per_task: v.trials, budget: { max_usd: v.budget, max_prompt_tokens: v.promptCap, max_completion_tokens: 200000, max_wall_clock_s: 3600 },
      concurrency: { max_trials: v.concurrency, max_per_node: v.concurrency },
      retries: { max_infra: 2, max_verifier: 1 }, verification: { repeats: v.repeats }, metadata,
    }, idempotencyKey: uid() });
    const planned = await api(`/runs/${encodeURIComponent(run.run_id)}:plan`, { method: "POST", body: {} });
    if (!isCurrent(gen)) return;
    plannedRun = planned;
    const plan = planned.plan;
    const card = $("#plan-card");
    if (!card) return;
    card.innerHTML = `<div class="kicker">Plan</div><div class="card-title mt-8">${plan.trials} trials · ${plan.arms} arm(s)</div>
      <div class="small mt-12"><div class="flex between"><span class="muted">tasks</span><span class="mono">${plan.resolved_tasks.length}</span></div><div class="flex between mt-4"><span class="muted">estimated cost</span><span class="mono">${plan.estimated_cost_usd == null ? "unknown" : fmtCost(plan.estimated_cost_usd, plan.cost_status, true)}</span></div><div class="flex between mt-4"><span class="muted">estimated wall clock</span><span class="mono">${fmtDuration(plan.estimated_wall_clock_s)}</span></div><div class="flex between mt-4"><span class="muted">node floor</span><span class="mono">${plan.node_requirements.cpus} cpu / ${plan.node_requirements.memory_mb} MB</span></div><div class="flex between mt-4"><span class="muted">runtime</span><span class="mono">${esc(plan.node_requirements.runtime)}${plan.node_requirements.isolated ? " · isolated" : " · local process"}</span></div></div>
      ${plan.warnings?.length ? `<div class="notice warn mt-12"><div>${plan.warnings.map(esc).join("<br/>")}</div></div>` : ""}
      ${plan.budget_ok ? `<button class="btn btn-primary btn-wide mt-16" id="start-run">Start run</button>` : `<div class="notice danger mt-12"><div>Plan exceeds a hard budget. Adjust the controls and rebuild.</div></div>`}
      <div class="muted tiny mt-8">run ${esc(run.run_id)} · spec ${short(run.spec_hash, 16)}</div>`;
    $("#start-run")?.addEventListener("click", startPlannedRun);
    card.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (err) { toast(err.message, "error", 7000); }
}

async function startPlannedRun() {
  if (!plannedRun) return;
  try {
    const run = plannedRun.run;
    await api(`/runs/${encodeURIComponent(run.run_id)}:start`, { method: "POST", body: { reason: "started from web" }, idempotencyKey: uid() });
    toast("Run started", "ok");
    navigate(`runs/${run.run_id}`);
  } catch (err) { toast(err.message, "error", 7000); }
}

/* ------------------------------------------------------------------ */
/* benchmarks / models / harnesses / agents                          */
/* ------------------------------------------------------------------ */
function failedHealthChecks(checks) {
  return Object.entries(checks || {}).filter(([, check]) => check && check.status !== "pass");
}

function benchmarkHealthDetail(task) {
  const failed = failedHealthChecks(task.health_checks);
  if (!task.health_detail && !failed.length) return "";
  return `<div class="notice ${task.health === "broken" ? "danger" : "warn"} mt-8">
    <div><strong>${esc(task.health || "unknown")}</strong>${task.health_detail ? ` · ${esc(task.health_detail)}` : ""}</div>
    ${failed.length ? `<div class="muted tiny mt-4">failed gates: ${failed.map(([name, check]) => `<span class="mono">${esc(name)}</span>${check.detail ? ` — ${esc(String(check.detail).slice(0, 220))}` : ""}`).join("<br/>")}</div>` : ""}
  </div>`;
}

function benchmarkJobPanel(job) {
  if (!job) return "";
  const progress = job.progress || {};
  const percent = Math.max(0, Math.min(100, Number(progress.percent || 0)));
  const terminal = job.status === "succeeded" || job.status === "failed";
  const result = job.result || null;
  const failed = result && result.tasks ? result.tasks.filter((task) => task.status === "broken") : [];
  return `<div class="card mt-16" id="bench-job-panel">
    <div class="flex between center wrap gap-8">
      <div><div class="kicker">${esc(job.kind || "benchmark job")}</div><div class="card-title">${esc(job.job_id)} ${badge(job.status || "queued")}</div>
        <div class="card-sub">phase ${esc(job.phase || "—")} · ${esc(job.message || "")}</div></div>
      <div class="flex gap-6">${terminal ? "" : '<span class="spinner"></span>'}<button class="btn btn-small" data-job-clear>Dismiss</button></div>
    </div>
    <div class="mt-12" style="height:8px;background:var(--line);border-radius:999px;overflow:hidden" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}" aria-label="Benchmark job progress"><div style="height:100%;width:${percent}%;background:var(--accent);transition:width 200ms"></div></div>
    <div class="flex between muted tiny mt-4"><span>${Number(progress.current || 0)} / ${Number(progress.total || 0)} ${progress.images_total ? `images (${Number(progress.images_done || 0)}/${Number(progress.images_total || 0)})` : "steps"}</span><span class="mono">${percent}%</span></div>
    ${job.error ? `<div class="notice danger mt-12"><div><strong>${esc(job.error.type || "failure")}</strong> during ${esc(job.error.phase || "unknown")}${job.error.task_id ? ` · task ${esc(job.error.task_id)}` : ""}</div><div class="muted small mt-4">${esc(job.error.message || "")}</div></div>` : ""}
    ${result && result.license ? `<div class="notice info mt-12"><div>Registered <strong>${esc(result.benchmark?.name || result.benchmark_id)}</strong> · license ${esc(result.license)} · ${Number(result.task_count || 0)} task(s)</div></div>` : ""}
    ${result && result.health ? `<div class="notice ${result.health === "healthy" ? "ok" : "danger"} mt-12"><div>Health <strong>${esc(result.health)}</strong>${failed.length ? ` · ${failed.length} broken task(s)` : ""}</div>${failed.length ? `<div class="muted tiny mt-4">${failed.map((task) => `${esc(task.task_id)}: ${esc(task.detail || "failed gates")}`).join("<br/>")}</div>` : ""}</div>` : ""}
    ${result && result.tasks ? `<div class="table-wrap mt-12"><table><thead><tr><th>Task</th><th>Gate</th><th>Detail</th></tr></thead><tbody>${result.tasks.map((task) => `<tr><td><strong>${esc(task.task_id)}</strong></td><td>${badge(task.status || "unknown")}</td><td class="small">${esc(task.detail || "")}${failedHealthChecks(task.checks).length ? `<div class="muted tiny mt-4">failed: ${failedHealthChecks(task.checks).map(([name]) => esc(name)).join(", ")}</div>` : ""}</td></tr>`).join("")}</tbody></table></div>` : ""}
  </div>`;
}

async function watchBenchmarkJob(jobId) {
  while (true) {
    let job;
    try {
      job = await api(`/benchmarks/jobs/${encodeURIComponent(jobId)}`);
    } catch (err) {
      toast(err.message, "error", 7000);
      return;
    }
    state.benchmarkJob = job;
    const panel = $("#bench-job-panel");
    if (panel) panel.outerHTML = benchmarkJobPanel(job);
    $("[data-job-clear]")?.addEventListener("click", () => { state.benchmarkJob = null; renderBenchmarks(); });
    if (job.terminal) {
      if (job.status === "succeeded") toast("Benchmark job complete", "ok");
      else toast(job.error?.message || "Benchmark job failed", "error", 7000);
      if (state.route === "benchmarks") await renderBenchmarks();
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
}

async function startBenchmarkJob(path, body, method = "POST") {
  try {
    const payload = await api(path, { method, body, idempotencyKey: uid() });
    state.benchmarkJob = payload.job || payload;
    if (state.route === "benchmarks") await renderBenchmarks();
    watchBenchmarkJob(state.benchmarkJob.job_id);
  } catch (err) { toast(err.message, "error", 7000); }
}

async function registerBenchmarkModal() {
  const result = await modal({
    title: "Register a benchmark",
    body: "Registration runs as a background job. Terminal-Bench images are content-addressed; the default reuses a local image and never pushes.",
    confirm: "Start registration",
    collect: true,
    extra: `<div class="form-row mt-12">
        <div class="field"><label for="bench-kind">Source</label><select id="bench-kind"><option value="terminal-bench">Terminal-Bench task dirs</option><option value="local">Local suite</option></select></div>
        <div class="field"><label for="bench-name">Name</label><input id="bench-name" placeholder="my-suite" /></div>
      </div>
      <div class="field"><label for="bench-source">Suite path (local) or single task dir</label><input id="bench-source" placeholder="/path/to/suite-or-task" /></div>
      <div class="field"><label for="bench-dirs">Terminal-Bench task directories (one per line)</label><textarea id="bench-dirs" placeholder="/path/to/task-a&#10;/path/to/task-b"></textarea></div>
      <div class="form-row"><div class="field"><label for="bench-version">Version</label><input id="bench-version" value="1.0.0" /></div><div class="field"><label for="bench-license">License override (blank = task metadata)</label><input id="bench-license" placeholder="MIT" /></div></div>
      <div class="form-row"><div class="field"><label for="bench-cache">Image cache</label><select id="bench-cache"><option value="">server default (reuse)</option><option value="reuse">reuse local image</option><option value="rebuild">rebuild (no cache)</option></select></div><div class="field"><label for="bench-visibility">Image visibility</label><select id="bench-visibility"><option value="">server default (local)</option><option value="local">local tags</option><option value="private">private local namespace</option></select></div></div>
      <div class="field"><label for="bench-namespace">Private namespace (optional)</label><input id="bench-namespace" placeholder="benchy-private" /></div>`,
  });
  if (!result) return;
  const values = result.values || {};
  const kind = values["bench-kind"] || "terminal-bench";
  const dirs = String(values["bench-dirs"] || "").split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  const body = {
    name: values["bench-name"] || "",
    source: values["bench-source"] || "",
    version: values["bench-version"] || "1.0.0",
    license: values["bench-license"] || "",
    terminal_bench: kind === "terminal-bench",
    task_dirs: dirs,
    build_images: true,
    async_job: true,
  };
  if (values["bench-cache"]) body.image_cache = values["bench-cache"];
  if (values["bench-visibility"]) body.image_visibility = values["bench-visibility"];
  if (values["bench-namespace"]) body.image_namespace = values["bench-namespace"];
  await startBenchmarkJob("/benchmarks:register", body);
}

async function runBenchmarkHealth(benchmarkId, version) {
  await startBenchmarkJob(
    `/benchmarks/${encodeURIComponent(benchmarkId)}/versions/${encodeURIComponent(version)}:health?async=true&repeats=3`,
    {},
  );
}

async function renderBenchmarks() {
  const gen = state.generation;
  const data = await api("/benchmarks");
  const app = pageHost(gen);
  if (!app) return;
  app.innerHTML = `
    <div class="page-head"><div><div class="eyebrow">Catalog</div><h1>Benchmarks</h1><div class="sub">A benchmark is an immutable version, not a name. Runs cite the digest. Registration and health run as jobs with real phases; broken tasks stay visible.</div></div><div class="flex gap-8 wrap"><button class="btn btn-primary" id="register-benchmark">Register benchmark</button><a class="btn" href="#/new-run">Use in run</a></div></div>
    ${benchmarkJobPanel(state.benchmarkJob)}
    ${data.items.length ? `<div class="grid cols-2">${data.items.map((item) => {
      const b = item.benchmark, latest = item.latest, v = item.versions[0];
      const broken = (latest?.tasks || []).filter((t) => t.health === "broken");
      return `<div class="card card-hover">
        <div class="flex between center"><div><div class="kicker">license ${esc(b.license)}</div><div class="card-title">${esc(b.name)} <span class="faint">@${esc(v?.version || "")}</span></div><div class="card-sub">${esc(b.description || "")}</div></div>${badge(latest?.version?.health || "unknown")}</div>
        <div class="flex gap-6 mt-12 wrap"><span class="badge plain">${esc(v?.verifier_mode || "")}</span><span class="badge plain">${v?.task_count || 0} tasks</span><span class="badge plain">${short(latest?.version?.digest, 12)}</span>${broken.length ? `<span class="badge fail">${broken.length} broken</span>` : ""}</div>
        ${broken.length ? `<div class="notice danger mt-12"><div>${broken.length} task(s) failed health gates. They stay excluded from scored runs until fixed.</div></div>` : ""}
        <div class="table-wrap mt-12"><table><thead><tr><th>Task</th><th>Mode</th><th>Health</th><th>Difficulty</th><th></th></tr></thead><tbody>${(latest?.tasks || []).map((t) => `<tr><td><strong>${esc(t.task_id)}</strong><div class="faint tiny">${esc(String(t.instruction || "").slice(0, 90))}</div>${t.health === "broken" ? benchmarkHealthDetail(t) : ""}</td><td class="mono tiny">${esc(t.verifier_mode)}</td><td>${badge(t.health || "unknown")}</td><td>${esc(t.metadata?.difficulty || "—")}</td><td class="right"><a class="btn btn-small" href="#/new-run?benchmark=${encodeURIComponent(latest.version.benchmark_version_id)}">Use</a></td></tr>`).join("")}</tbody></table></div>
        <div class="flex between center gap-8 mt-12 wrap"><div class="muted tiny">source ${esc(b.source)} · version ${esc(v?.version || "")} · ${esc(v?.health || "unknown")}</div><button class="btn btn-small" data-health-benchmark="${esc(b.benchmark_id)}" data-health-version="${esc(v?.version || "")}">Run health gates</button></div>
      </div>`;
    }).join("")}</div>` : `<div class="empty"><h3>No benchmarks registered</h3><p>Register a local suite or register Terminal-Bench task directories.</p></div>`}`;
  $("#register-benchmark")?.addEventListener("click", registerBenchmarkModal);
  $$("[data-health-benchmark]").forEach((button) => button.addEventListener("click", () => runBenchmarkHealth(button.dataset.healthBenchmark, button.dataset.healthVersion)));
  $$("[data-job-clear]").forEach((button) => button.addEventListener("click", () => { state.benchmarkJob = null; renderBenchmarks(); }));
}

async function renderModels() {
  const gen = state.generation;
  const data = await api("/models");
  const endpoints = await api("/endpoints");
  const app = pageHost(gen);
  if (!app) return;
  const byEndpoint = {};
  data.items.forEach((m) => { (byEndpoint[m.endpoint_id] ||= { endpoint: endpoints.items.find((e) => e.endpoint_id === m.endpoint_id), models: [] }).models.push(m); });
  app.innerHTML = `
    <div class="page-head"><div><div class="eyebrow">Inference</div><h1>Models</h1><div class="sub">Model endpoints are separate from compute. Keys are references, never values; the sandbox only ever sees a placeholder.</div></div><button class="btn btn-primary" id="add-endpoint">Add endpoint</button></div>
    <div class="grid cols-2">
      ${Object.entries(byEndpoint).map(([id, group]) => {
        const e = group.endpoint || {};
        return `<div class="card">
          <div class="flex between center"><div><div class="kicker">${esc(e.provider || "")}</div><div class="card-title">${esc(e.label || id)}</div><div class="card-sub mono tiny">${esc(id)}</div></div><div class="flex gap-6">${e.key_present ? '<span class="badge pass">key ref</span>' : '<span class="badge plain">no key</span>'}</div></div>
          <div class="table-wrap mt-12"><table><thead><tr><th>Model</th><th>Context</th><th>Price</th><th>Source</th></tr></thead><tbody>${group.models.map((m) => `<tr><td><strong>${esc(m.model_id)}</strong><div class="faint tiny">${esc(m.model_label)}</div></td><td class="mono tiny">${fmtNum(m.context_length)}</td><td>${costBadge(m.cost_status ?? (m.price_known ? "KNOWN" : "UNKNOWN"))}</td><td class="mono tiny">${esc(m.pricing_source)}</td></tr>`).join("")}</tbody></table></div>
          <div class="flex between center gap-8 mt-12 wrap">
            <div class="muted tiny">${esc(e.base_url || "")}${e.key_source ? ` · key source ${esc(e.key_source)}` : ""}</div>
            <div class="flex gap-6 wrap"><button class="btn btn-small" data-test-endpoint="${esc(id)}">Test connection</button><button class="btn btn-small" data-probe="${esc(id)}">Probe endpoint</button>${group.models.length ? `<button class="btn btn-small btn-ghost" data-delete-key="${esc(id)}" ${e.key_present ? "" : "disabled"}>Delete key</button>` : ""}</div>
          </div>
        </div>`;
      }).join("")}
    </div>
    <div class="card mt-16"><div class="kicker">Credential rule</div><div class="muted small mt-8">Register an endpoint with an environment variable name (for example <code class="code">OPENROUTER_API_KEY</code>). Benchy resolves it at use time and records only the reference. The per-trial gateway holds the real key; the harness receives <code class="code">benchy-gateway</code> as a placeholder.</div></div>
  `;
  $("#add-endpoint")?.addEventListener("click", addEndpointModal);
  $$("[data-probe]").forEach((b) => b.addEventListener("click", async () => { try { const r = await api("/models:probe", { method: "POST", body: { endpoint_id: b.dataset.probe } }); toast(r.ok ? `Probe OK · ${r.models?.length || 0} models` : `Probe failed: ${r.error}`, r.ok ? "ok" : "error", 7000); } catch (err) { toast(err.message, "error"); } }));
  $$("[data-test-endpoint]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    const previous = b.textContent;
    b.textContent = "Testing…";
    try {
      const r = await api("/models:test-connection", { method: "POST", body: { endpoint_id: b.dataset.testEndpoint } });
      toast(`${r.title}: ${r.detail}${r.action ? ` — ${r.action}` : ""}`, r.ok ? (r.verdict === "warn" ? "warn" : "ok") : "error", 9000);
    } catch (err) { toast(err.message, "error", 7000); }
    b.disabled = false;
    b.textContent = previous;
  }));
  $$("[data-delete-key]").forEach((b) => b.addEventListener("click", async () => {
    if (!window.confirm("Delete this endpoint's key reference? The managed 0600 file is removed; an external secret source is left in place.")) return;
    try {
      const r = await api(`/endpoints/${encodeURIComponent(b.dataset.deleteKey)}/key?reason=${encodeURIComponent("models page key delete")}`, { method: "DELETE", idempotencyKey: uid() });
      toast(r.already_absent ? "No stored key to delete" : "Key reference deleted", "ok", 5000);
      renderModels();
    } catch (err) { toast(err.message, "error", 7000); }
  }));
}

async function addEndpointModal() {
  const result = await modal({
    title: "Register a model endpoint",
    body: "The API key is read from the environment variable you name. It never enters the browser, a run spec, an event, a report, or a bundle.",
    confirm: "Register",
    extra: `<div class="form-row mt-12"><div class="field"><label for="ep-provider">Provider</label><select id="ep-provider"><option>openai-compatible</option><option>openrouter</option><option>nvidia-nim</option><option>vllm</option><option>openai</option></select></div><div class="field"><label for="ep-label">Label</label><input id="ep-label" placeholder="openrouter-main" /></div></div>
      <div class="field"><label for="ep-url">Base URL</label><input id="ep-url" placeholder="https://openrouter.ai/api/v1" /></div>
      <div class="form-row"><div class="field"><label for="ep-key">API key env var</label><input id="ep-key" placeholder="OPENROUTER_API_KEY" /></div><div class="field"><label for="ep-model">Model id</label><input id="ep-model" placeholder="vendor/model" /></div></div>
      <div class="field"><label for="ep-price">Pricing JSON</label><textarea id="ep-price" placeholder='{"known":true,"source":"manual","input_per_1m":1.0,"output_per_1m":2.0}'></textarea></div>`,
    collect: true,
  });
  if (!result) return;
  try {
    const values = result.values || {};
    const pricing = values["ep-price"]?.trim() ? JSON.parse(values["ep-price"]) : {};
    await api("/endpoints", { method: "POST", body: { provider: values["ep-provider"], base_url: values["ep-url"], label: values["ep-label"], api_key_env: values["ep-key"], model_id: values["ep-model"], pricing }, idempotencyKey: uid() });
    toast("Endpoint registered", "ok");
    renderModels();
  } catch (err) { toast(err.message, "error", 7000); }
}

async function renderHarnesses() {
  const gen = state.generation;
  const data = await api("/harnesses");
  const app = pageHost(gen);
  if (!app) return;
  state.harnesses = data.items;
  app.innerHTML = `
    <div class="page-head"><div><div class="eyebrow">Frozen execution contracts</div><h1>Harnesses</h1><div class="sub">A manifest describes install, entrypoint, headless behavior, model contract, artifacts, and resources. Only a frozen manifest can be used in a run.</div></div><a class="btn btn-primary" href="#/onboard">Onboard a repo</a></div>
    ${data.items.length ? `<div class="grid cols-2">${data.items.map((h) => `<div class="card card-hover">
      <div class="flex between center"><div><div class="kicker">${esc(h.source?.repo_url || "")}</div><div class="card-title">${esc(h.name)} <span class="faint">${esc(h.version)}</span></div><div class="card-sub mono tiny">${esc(h.manifest_id)} · ${short(h.content_hash, 16)}</div></div>${badge(h.status)}</div>
      <div class="flex gap-6 mt-12 wrap"><span class="badge plain">${esc(h.manifest?.test || h.manifest?.capabilities?.network ? "network" : "no egress")}</span><span class="badge plain">${esc(h.engine || "process")}</span><span class="badge plain">${h.manifest?.capabilities?.timeout_s || "?"}s timeout</span><span class="badge ${h.confidence >= 0.8 ? "pass" : "warn"}">${Math.round((h.confidence || 0) * 100)}% confidence</span></div>
      <div class="gate-list mt-12">${(h.gates || []).slice(0, 9).map((g) => `<div class="gate-row"><span class="gate-dot ${g.status}">${g.status === "pass" ? "✓" : g.status === "fail" ? "×" : "·"}</span><div><span class="gate-name">${esc(g.id)}</span></div></div>`).join("")}</div>
      ${h.unsupported_reason ? `<div class="notice danger mt-12"><div>${esc(h.unsupported_reason)}</div></div>` : ""}
      <div class="flex gap-8 mt-12">${h.status === "frozen" ? `<a class="btn btn-small btn-primary" href="#/new-run?harness=${encodeURIComponent(h.manifest_id)}">Use in run</a>` : ""}<a class="btn btn-small" href="#/onboard">Re-onboard</a><button class="btn btn-small" data-harness="${esc(h.manifest_id)}">View manifest</button></div>
    </div>`).join("")}</div>` : `<div class="empty"><div class="icon">◌</div><h3>No harness manifests</h3><p>Connect a repo. The demo fixture proves the onboarding path without network.</p><a class="btn btn-primary" href="#/onboard">Onboard</a></div>`}`;
  $$("[data-harness]").forEach((b) => b.addEventListener("click", () => showHarness(b.dataset.harness)));
}

async function showHarness(id) {
  try {
    const h = await api(`/harnesses/${encodeURIComponent(id)}`);
    const result = await modal({ title: `${h.name} · ${h.manifest_id}`, body: `<div class="flex gap-6 wrap">${badge(h.status)}<span class="badge plain">${short(h.content_hash, 20)}</span></div><pre class="codeblock mt-12" style="max-height:460px">${esc(JSON.stringify(h.manifest, null, 2))}</pre><div class="mt-12">${mdToHtml(h.report_md || "")}</div>`, confirm: "Close", cancel: "Close" });
  } catch (err) { toast(err.message, "error"); }
}

function proposalCard(p) {
  const pending = p.status === "PROPOSED";
  return `<div class="card">
    <div class="flex between center wrap gap-8"><div><div class="kicker">${esc(p.kind)}</div><div class="card-sub mono tiny">${esc(p.proposal_id)} · agent ${esc(p.agent_run_id)}</div></div><div class="flex gap-6 wrap">${badge(p.status)}<span class="badge plain">${Math.round((p.confidence || 0) * 100)}% confidence</span></div></div>
    ${(p.unresolved || []).length ? `<div class="notice warn mt-12"><div>${p.unresolved.map(esc).join("<br/>")}</div></div>` : ""}
    <details class="mt-12"><summary class="muted small">Proposal payload</summary><pre class="codeblock mt-8" style="max-height:300px">${esc(JSON.stringify(p.payload || {}, null, 2))}</pre></details>
    ${(p.evidence || []).length ? `<div class="muted tiny mt-8">Evidence refs: ${p.evidence.map(esc).join(", ")}</div>` : ""}
    ${pending ? `<div class="flex gap-8 mt-12"><button class="btn btn-small btn-primary" data-proposal-approve="${esc(p.proposal_id)}">Approve</button><button class="btn btn-small" data-proposal-reject="${esc(p.proposal_id)}">Reject</button></div>` : ""}
  </div>`;
}

async function reviewProposal(proposalId, decision) {
  const gen = state.generation;
  const verb = decision === "approve" ? "Approve" : "Reject";
  const detail = decision === "approve"
    ? "Approval records the decision in the audit trail. It does not apply a recipe patch; the API has no apply endpoint in v2."
    : "Rejection is recorded with a reason and the proposal is not applied.";
  const result = await modal({ title: `${verb} proposal`, body: detail, confirm: verb, danger: decision === "reject", requireReason: decision === "reject", reasonLabel: "Rejection reason" });
  if (!result) return;
  try {
    await api(`/agents/proposals/${encodeURIComponent(proposalId)}:${decision}`, {
      method: "POST",
      body: { reason: result.reason || `${decision} from web UI` },
      idempotencyKey: uid(),
    });
    toast(decision === "approve" ? "Proposal approved" : "Proposal rejected", "ok");
    if (isCurrent(gen)) await renderAgents();
  } catch (err) { toast(err.message, "error", 7000); }
}

async function renderAgents() {
  const gen = state.generation;
  const data = await api("/agents/runs");
  const withProposal = data.items.filter((a) => a.proposal_id);
  const details = await Promise.all(withProposal.map((a) => api(`/agents/runs/${encodeURIComponent(a.agent_run_id)}`).catch(() => null)));
  if (!isCurrent(gen)) return;
  const app = pageHost(gen);
  if (!app) return;
  state.agents = data.items;
  const proposals = details.filter((d) => d && d.proposal).map((d) => d.proposal);
  app.innerHTML = `
    <div class="page-head"><div><div class="eyebrow">Bounded automation</div><h1>Agents</h1><div class="sub">Benchy ships one bounded deterministic onboarding agent (kind <code class="code">onboarding</code>). It proposes a harness manifest; nine deterministic gates decide whether it can freeze. Repair in v2 is the deterministic guardian exposed on the run page, and reports are generated from persisted evidence — neither is an LLM agent run.</div></div><a class="btn" href="#/onboard">Onboard a repo</a></div>

    <div class="section-head"><div><h2>Proposals</h2><div class="sub">Human review of agent proposals. Approval records the decision; applying a recipe patch is not implemented in v2.</div></div></div>
    ${proposals.length ? `<div class="grid cols-2">${proposals.map(proposalCard).join("")}</div>` : `<div class="empty"><h3>No proposals yet</h3><p>Onboarding a repo records a HARNESS_MANIFEST proposal. Agent traces and proposals appear here.</p><a class="btn" href="#/onboard">Onboard a repo</a></div>`}

    <div class="section-head"><div><h2>Agent runs</h2><div class="sub">Typed tools, budgets, sandbox, structured output. Click a row for the trace.</div></div></div>
    ${data.items.length ? `<div class="panel flush"><div class="table-wrap"><table><thead><tr><th>Agent run</th><th>Kind</th><th>Status</th><th>Steps</th><th>Tokens</th><th>Cost</th><th>Created</th></tr></thead><tbody>${data.items.map((a) => `<tr data-agent="${esc(a.agent_run_id)}" style="cursor:pointer"><td class="mono tiny">${esc(a.agent_run_id)}</td><td>${esc(a.kind)}</td><td>${badge(a.status)}</td><td class="mono">${a.steps.length}</td><td class="mono">${fmtNum(a.prompt_tokens + a.completion_tokens)}</td><td class="mono">${fmtMoney(a.cost_usd)}</td><td class="mono tiny">${relTime(a.created_at)}</td></tr>`).join("")}</tbody></table></div></div>` : `<div class="empty"><div class="icon">◌</div><h3>No agent runs</h3><p>Agent traces appear when you onboard a harness.</p><a class="btn btn-primary" href="#/onboard">Onboard a repo</a></div>`}`;
  $$("[data-agent]").forEach((row) => row.addEventListener("click", () => showAgent(row.dataset.agent)));
  $$("[data-proposal-approve]").forEach((b) => b.addEventListener("click", () => reviewProposal(b.dataset.proposalApprove, "approve")));
  $$("[data-proposal-reject]").forEach((b) => b.addEventListener("click", () => reviewProposal(b.dataset.proposalReject, "reject")));
}

async function showAgent(id) {
  try {
    const a = await api(`/agents/runs/${encodeURIComponent(id)}`);
    await modal({ title: `Agent ${a.agent_run_id}`, body: `<div class="flex gap-6 wrap">${badge(a.status)}<span class="badge plain">${esc(a.model)}</span>${a.proposal ? badge(a.proposal.status) : ""}</div>${a.error ? `<div class="notice danger mt-12"><div>${esc(a.error)}</div></div>` : ""}<div class="timeline mt-12">${a.steps.map((s) => `<div class="tl-row"><div class="t">${s.index}</div><div class="m"><span class="k">${esc(s.kind)}</span> · ${esc(s.name)} ${s.status !== "ok" ? `<span class="e">(${esc(s.status)})</span>` : ""} · ${fmtDuration(s.duration_s)}</div></div>`).join("")}</div>${a.proposal ? `<div class="kicker mt-16">Proposal · ${esc(a.proposal.status)}</div><pre class="codeblock mt-8" style="max-height:300px">${esc(JSON.stringify(a.proposal.payload, null, 2))}</pre><div class="muted tiny mt-8">Review proposals on the Agents page.</div>` : ""}`, confirm: "Close", cancel: "Close" });
  } catch (err) { toast(err.message, "error"); }
}

/* ------------------------------------------------------------------ */
/* settings                                                           */
/* ------------------------------------------------------------------ */
async function renderSettings() {
  const gen = state.generation;
  const s = await api("/settings");
  const app = pageHost(gen);
  if (!app) return;
  app.innerHTML = `
    <div class="page-head"><div><div class="eyebrow">Local control</div><h1>Settings</h1><div class="sub">Benchy is local-first. State, artifacts, and evidence live on this machine; the API binds loopback by default.</div></div></div>
    <div class="split-even">
      <div class="card">
        <div class="kicker">Runtime</div>
        <div class="small mt-8"><div class="flex between"><span class="muted">execution</span><span class="mono">${esc(s.runtime)}</span></div><div class="flex between mt-4"><span class="muted">isolated</span><span class="mono">${s.isolated ? "yes (docker)" : "no (local process)"}</span></div><div class="flex between mt-4"><span class="muted">worker</span><span class="mono">${s.worker_running ? "running" : "stopped"}</span></div><div class="flex between mt-4"><span class="muted">lease TTL</span><span class="mono">${s.lease_ttl_s}s</span></div><div class="flex between mt-4"><span class="muted">project</span><span class="mono">${esc(s.project_id)}</span></div></div>
        ${!s.isolated ? `<div class="notice warn mt-12"><div>Local process mode is convenient but not a security boundary. Install Docker and set <code class="code">BENCHY_RUNTIME=docker</code> for isolated scored runs.</div></div>` : ""}
      </div>
      <div class="card">
        <div class="kicker">Concurrency</div>
        <div class="field mt-8"><label for="set-workers">Max workers</label><input id="set-workers" type="number" min="1" max="64" value="${s.max_workers}" /></div>
        <div class="field"><label for="set-delay">Simulation step delay (s)</label><input id="set-delay" type="number" min="0" step="0.01" value="0.02" /></div>
        <button class="btn btn-primary" id="save-settings">Save</button>
      </div>
      <div class="card">
        <div class="kicker">Paths</div>
        <div class="small mt-8"><div class="flex between gap-8"><span class="muted">home</span><span class="mono tiny truncate">${esc(s.home)}</span></div><div class="flex between gap-8 mt-4"><span class="muted">database</span><span class="mono tiny truncate">${esc(s.db)}</span></div><div class="flex between gap-8 mt-4"><span class="muted">runs</span><span class="mono tiny truncate">${esc(s.runs_dir)}</span></div></div>
      </div>
      <div class="card">
        <div class="kicker">Interfaces</div>
        <div class="small mt-8"><a class="link" href="/docs" target="_blank" rel="noreferrer">OpenAPI / Swagger UI →</a><div class="muted tiny mt-8">The web app uses only the API. CLI and SDK use the same contract.</div></div>
        <div class="flex gap-8 mt-12"><button class="btn btn-small" data-copy="benchy up">Copy start command</button><button class="btn btn-small" data-copy="benchy demo">Copy demo command</button></div>
      </div>
    </div>`;
  $("#save-settings")?.addEventListener("click", async () => {
    try {
      await api("/settings", { method: "POST", body: { max_workers: Number($("#set-workers").value), sim_delay: Number($("#set-delay").value) } });
      toast("Settings saved", "ok");
    } catch (err) { toast(err.message, "error"); }
  });
  $$("[data-copy]").forEach((b) => b.addEventListener("click", () => copy(b.dataset.copy)));
}

/* ------------------------------------------------------------------ */
/* compare                                                            */
/* ------------------------------------------------------------------ */
async function renderCompare() {
  const gen = state.generation;
  const data = await api("/runs?limit=100");
  const app = pageHost(gen);
  if (!app) return;
  const complete = data.items.filter((r) => r.status === "COMPLETED");
  const leftId = state.compare.left || complete[0]?.run_id || "";
  const rightId = state.compare.right || complete[1]?.run_id || "";
  app.innerHTML = `
    <div class="page-head"><div><div class="eyebrow">Paired comparison</div><h1>Compare runs</h1><div class="sub">Matched task by task. Unpaired tasks are called out, never counted as wins or losses. One trial is a description, not a significance claim.</div></div></div>
    ${complete.length < 2 ? `<div class="empty"><div class="icon">⇄</div><h3>Need two completed runs</h3><p>Run the demo twice, or run a model sweep on the same benchmark version.</p><a class="btn btn-primary" href="#/new-run">New run</a></div>` : `
    <div class="compare-grid">
      <div class="compare-card"><div class="kicker">Run A</div><select id="cmp-left" aria-label="Compare run A">${complete.map((r) => `<option value="${esc(r.run_id)}" ${r.run_id === leftId ? "selected" : ""}>${esc(r.run_id)} · ${esc(r.harness?.name || "")}</option>`).join("")}</select><div id="cmp-left-body" class="mt-12"></div></div>
      <div class="compare-card"><div class="kicker">Run B</div><select id="cmp-right" aria-label="Compare run B">${complete.map((r) => `<option value="${esc(r.run_id)}" ${r.run_id === rightId ? "selected" : ""}>${esc(r.run_id)} · ${esc(r.harness?.name || "")}</option>`).join("")}</select><div id="cmp-right-body" class="mt-12"></div></div>
    </div>
    <div id="cmp-result" class="mt-20"></div>`}`;
  const update = async () => {
    const genNow = state.generation;
    const leftEl = $("#cmp-left"), rightEl = $("#cmp-right"), resultEl = $("#cmp-result");
    if (!leftEl || !rightEl || !resultEl) return;
    const l = leftEl.value, r = rightEl.value;
    state.compare = { left: l, right: r };
    if (l === r) { resultEl.innerHTML = `<div class="notice warn">Pick two different runs.</div>`; return; }
    resultEl.innerHTML = `<div class="loading-line"><span class="spinner"></span> pairing tasks</div>`;
    try {
      const [ra, rb] = await Promise.all([api(`/runs/${encodeURIComponent(l)}/report?format=json`), api(`/runs/${encodeURIComponent(r)}/report?format=json`)]);
      if (!isCurrent(genNow)) return;
      const leftBody = $("#cmp-left-body"), rightBody = $("#cmp-right-body"), currentResult = $("#cmp-result");
      if (!leftBody || !rightBody || !currentResult) return;
      leftBody.innerHTML = compareSummary(ra);
      rightBody.innerHTML = compareSummary(rb);
      const mapB = Object.fromEntries(rb.per_task.map((t) => [t.task_id, t]));
      const mapA = Object.fromEntries(ra.per_task.map((t) => [t.task_id, t]));
      const ids = Array.from(new Set([...Object.keys(mapA), ...Object.keys(mapB)])).sort();
      const rows = ids.map((id) => {
        const a = mapA[id], b = mapB[id];
        if (!a || !b) return `<tr><td><strong>${esc(id)}</strong></td><td>${a ? taskCell(a) : '<span class="badge warn">unpaired</span>'}</td><td>${b ? taskCell(b) : '<span class="badge warn">unpaired</span>'}</td><td class="muted">not compared</td></tr>`;
        const delta = (a.passed - a.failed) - (b.passed - b.failed);
        return `<tr><td><strong>${esc(id)}</strong></td><td>${taskCell(a)}</td><td>${taskCell(b)}</td><td class="${delta > 0 ? "delta-up" : delta < 0 ? "delta-down" : "delta-flat"} mono">${delta > 0 ? "+" : ""}${delta}</td></tr>`;
      });
      const dc = (ra.cost.evaluated_usd ?? 0) - (rb.cost.evaluated_usd ?? 0);
      const costDeltaUnknown = costStatusOf(ra.cost.cost_status) === "UNKNOWN" || costStatusOf(rb.cost.cost_status) === "UNKNOWN";
      currentResult.innerHTML = `<div class="grid cols-4 mb-16">
        <div class="card"><div class="kicker">Delta pass rate</div><div class="stat-value mono">${(ra.denominator.score ?? 0) - (rb.denominator.score ?? 0) >= 0 ? "+" : ""}${(((ra.denominator.score ?? 0) - (rb.denominator.score ?? 0)) * 100).toFixed(1)}pp</div><div class="stat-label">A minus B</div></div>
        <div class="card"><div class="kicker">Delta cost</div><div class="stat-value mono">${costDeltaUnknown ? "unknown" : `${dc >= 0 ? "+" : ""}${fmtMoney(dc)}`}</div><div class="stat-label">${fmtCost(ra.cost.evaluated_usd, ra.cost.cost_status, ra.cost.price_known)} vs ${fmtCost(rb.cost.evaluated_usd, rb.cost.cost_status, rb.cost.price_known)}</div></div>
        <div class="card"><div class="kicker">Unpaired</div><div class="stat-value mono">${ids.filter((id) => !mapA[id] || !mapB[id]).length}</div><div class="stat-label">excluded from win/loss</div></div>
        <div class="card"><div class="kicker">Evidence</div><div class="small mt-8"><a class="link" href="#/runs/${encodeURIComponent(l)}">A report</a><br/><a class="link" href="#/runs/${encodeURIComponent(r)}">B report</a></div></div>
      </div>
      <div class="panel flush"><table><thead><tr><th>Task</th><th>Run A</th><th>Run B</th><th>Delta</th></tr></thead><tbody>${rows.join("")}</tbody></table></div>
      <div class="notice info mt-12"><div>With one trial per task this is a description, not a significance claim. Paired exclusions stay outside the arithmetic.</div></div>`;
    } catch (err) {
      const currentResult = $("#cmp-result");
      if (isCurrent(genNow) && currentResult) currentResult.innerHTML = `<div class="notice danger">${esc(err.message)}</div>`;
    }
  };
  $("#cmp-left")?.addEventListener("change", update);
  $("#cmp-right")?.addEventListener("change", update);
  if (complete.length >= 2) update();
}

function compareSummary(r) {
  return `<div class="small"><div class="flex between"><span class="muted">status</span>${badge(r.run.status)}</div><div class="flex between mt-4"><span class="muted">score</span><span class="mono">${r.denominator.passed}/${r.denominator.scored}</span></div><div class="flex between mt-4"><span class="muted">excluded</span><span class="mono">${r.denominator.excluded}</span></div><div class="flex between mt-4"><span class="muted">cost</span><span class="mono">${fmtCost(r.cost.evaluated_usd, r.cost.cost_status, r.cost.price_known)}</span></div><div class="flex between mt-4"><span class="muted">unknown price</span><span class="mono">${r.cost.unknown_price_calls}</span></div></div>`;
}

function taskCell(t) {
  return `<span class="mono tiny">${t.passed}P / ${t.failed}F / ${t.excluded}E</span>`;
}

/* ------------------------------------------------------------------ */
/* boot                                                               */
/* ------------------------------------------------------------------ */
window.addEventListener("hashchange", route);
$("#menu-btn")?.addEventListener("click", () => {
  const nav = $("#mainnav");
  nav.classList.toggle("open");
  $("#menu-btn").setAttribute("aria-expanded", nav.classList.contains("open") ? "true" : "false");
});
$$(".mainnav a").forEach((link) => link.addEventListener("click", () => {
  const nav = $("#mainnav");
  if (nav) nav.classList.remove("open");
  const more = $("#nav-more");
  if (more) more.removeAttribute("open");
  if ($("#menu-btn")) $("#menu-btn").setAttribute("aria-expanded", "false");
}));
document.addEventListener("click", (event) => {
  const more = $("#nav-more");
  if (more?.open && !more.contains(event.target)) more.removeAttribute("open");
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    closeOverlay();
    const more = $("#nav-more");
    if (more) more.removeAttribute("open");
  }
  if (e.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) { e.preventDefault(); navigate("runs"); }
});
$("[data-skip-link]")?.addEventListener("click", (event) => {
  event.preventDefault();
  $("#app")?.focus();
});
loadHealth();
route();
setInterval(() => {
  loadHealth();
  if (state.route === "home" && state.system.checked) loadSystemSnapshot(true).then(renderHome).catch(() => {});
}, 15000);
