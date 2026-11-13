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

const state = {
  health: null,
  route: "",
  generation: 0,
  drawerGeneration: 0,
  runs: [],
  benchmarks: [],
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
  selectedTrial: null,
  filter: "all",
  tab: "overview",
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
          ${requireReason ? `<div class="field mt-16"><label>${esc(reasonLabel)}</label><textarea id="modal-reason" placeholder="Why? This is recorded in the audit."></textarea></div>` : ""}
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
  ["", "home"], ["runs", "runs"], ["onboard", "onboard"], ["handoff", "handoff"],
  ["benchmarks", "benchmarks"], ["models", "models"], ["harnesses", "harnesses"],
  ["agents", "agents"], ["settings", "settings"],
];

function setActiveNav(section) {
  $$(".mainnav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === section));
}

function parseRoute() {
  const hash = location.hash.replace(/^#\/?/, "");
  const parts = hash.split("/").filter(Boolean);
  if (!parts.length) return { page: "home", parts: [] };
  if (parts[0] === "runs" && parts[1]) {
    if (parts[2] === "trials" && parts[3]) return { page: "trial", parts, runId: parts[1], trialId: parts[3] };
    return { page: "run", parts, runId: parts[1], tab: parts[2] || "overview" };
  }
  return { page: parts[0], parts };
}

async function route() {
  const generation = ++state.generation;
  stopHandoffPoll();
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
    app.innerHTML = `<div class="empty"><div class="icon">!</div><h3>Something went wrong</h3><p>${esc(err.message || String(err))}</p><button class="btn" onclick="location.reload()">Reload</button></div>`;
  }
  window.scrollTo({ top: 0, behavior: "instant" });
}

function parseQuery() {
  const raw = (location.hash.split("?")[1] || "");
  return Object.fromEntries(new URLSearchParams(raw));
}

function navigate(path) { location.hash = "#/" + path.replace(/^#?\//, ""); }

/* ------------------------------------------------------------------ */
/* health pill                                                        */
/* ------------------------------------------------------------------ */
async function loadHealth() {
  try {
    state.health = await api("/health");
    const pill = $("#runtime-pill");
    pill.classList.add("ok");
    $("#runtime-label").textContent = `${state.health.runtime}${state.health.isolated ? " · isolated" : " · local"}`;
    pill.title = `Worker ${state.health.worker.running ? "running" : "not running"} · ${state.health.storage}`;
    $("#footer-version").textContent = "v" + state.health.version;
  } catch {
    $("#runtime-pill").classList.add("bad");
    $("#runtime-label").textContent = "API offline";
  }
}

/* ------------------------------------------------------------------ */
/* home                                                               */
/* ------------------------------------------------------------------ */
async function renderHome() {
  const gen = state.generation;
  const [stats, runsData, harnesses, benchmarks] = await Promise.all([
    api("/stats"), api("/runs?limit=8"), api("/harnesses"), api("/benchmarks"),
  ]);
  const app = pageHost(gen);
  if (!app) return;
  state.runs = runsData.items; state.harnesses = harnesses.items; state.benchmarks = benchmarks.items;
  const frozen = harnesses.items.filter((h) => h.status === "frozen");
  const latest = runsData.items[0];
  const hasRun = !!latest;
  const demoBusy = state.wizard.busy;
  app.innerHTML = `
    <section class="hero">
      <div>
        <div class="eyebrow">Benchmark ops for coding agents</div>
        <h1>Repo in.<br/><em>Defensible verdict</em> out.</h1>
        <p>Benchy connects a harness repo, discovers how to run it headlessly, gates the manifest, then runs your benchmarks with an isolated verifier, a model gateway, crash-safe retries, and portable evidence. No adapter code.</p>
        <div class="hero-actions">
          <button class="btn btn-primary" id="demo-btn" ${demoBusy ? "disabled" : ""}>${demoBusy ? '<span class="spinner"></span> running demo' : "Run the 2-task demo"}</button>
          <a class="btn" href="#/onboard">Connect a repository</a>
          ${hasRun ? `<a class="btn btn-ghost" href="#/runs/${encodeURIComponent(latest.run_id)}">Open latest run →</a>` : ""}
        </div>
        <div class="hero-note">
          <span>${fmtNum(stats.runs)} runs</span>
          <span>${fmtNum(stats.trials)} trials</span>
          <span>${stats.excluded} exclusions disclosed</span>
          <span>${stats.unknown_price_calls} unknown-price calls</span>
        </div>
      </div>
      <div class="hero-side">
        <div class="terminal-card">
          <div class="terminal-head"><span class="lights"><i></i><i></i><i></i></span> run · verifier isolation</div>
          <div class="terminal-body">
            <span class="ln dim">$ benchy run start --harness harn_82ced7…</span>
            <span class="ln"><span class="accent">▸</span> plan: 2 tasks × 1 model × 1 trial</span>
            <span class="ln"><span class="ok">✓</span> sandbox provisioned · fresh group</span>
            <span class="ln"><span class="ok">✓</span> gateway call · fixture-model · 131 tok</span>
            <span class="ln"><span class="ok">✓</span> patch collected · sha256:9f2c…</span>
            <span class="ln"><span class="ok">✓</span> verifier 1/2: PASS</span>
            <span class="ln"><span class="ok">✓</span> verifier 2/2: PASS</span>
            <span class="ln warn">! injected OOM on attempt 1 → retried fresh</span>
            <span class="ln accent">✓ evidence bundle verified · 15 artifacts</span>
            <span class="ln dim">$ benchy verify runs/run_…/bundle</span>
            <span class="ln"><span class="ok">OK</span> manifest + every artifact recomputed</span>
            <span class="cursor"></span>
          </div>
        </div>
      </div>
    </section>

    <div class="trust-strip">
      <div class="item"><strong>Verifier isolation</strong><span>Fresh sandbox. Gold restored after patch.</span></div>
      <div class="item"><strong>Denominator integrity</strong><span>Every exclusion has a reason and evidence.</span></div>
      <div class="item"><strong>Cost truth</strong><span>Unknown price is explicit — never $0.00 known.</span></div>
      <div class="item"><strong>Content-addressed</strong><span>Hash-chain a bundle, verify it anywhere.</span></div>
    </div>

    <div class="section-head">
      <div><h2>Recent runs</h2><div class="sub">${hasRun ? "Live state, denominator integrity, and evidence at a glance." : "Start with the demo or connect a harness."}</div></div>
      <a class="link small" href="#/runs">All runs →</a>
    </div>
    ${hasRun ? `<div class="panel flush"><div class="run-list">${runsData.items.map(runRow).join("")}</div></div>` : `
      <div class="empty">
        <div class="icon">◎</div>
        <h3>No measurements yet</h3>
        <p>A run needs a frozen harness manifest, a benchmark version, and one model. The demo creates all three and injects an OOM so you can watch recovery.</p>
        <button class="btn btn-primary" id="demo-btn-2">Run the acceptance demo</button>
      </div>`}

    <div class="split-even mt-24">
      <div class="card">
        <div class="flex between center"><div><div class="kicker">Harness manifests</div><div class="stat-value">${frozen.length}</div></div><a class="link small" href="#/harnesses">View</a></div>
        <div class="muted small mt-8">${frozen.length ? frozen.slice(0, 3).map((h) => `<div class="flex between gap-8 mt-8"><span class="mono tiny">${esc(h.manifest_id)}</span><span class="badge pass">frozen</span></div>`).join("") : "No frozen manifests yet. Onboard a repo to create one."}</div>
      </div>
      <div class="card">
        <div class="flex between center"><div><div class="kicker">Benchmark versions</div><div class="stat-value">${benchmarks.items.reduce((n, b) => n + b.versions.length, 0)}</div></div><a class="link small" href="#/benchmarks">View</a></div>
        <div class="muted small mt-8">${benchmarks.items.slice(0, 3).map((b) => `<div class="flex between gap-8 mt-8"><span>${esc(b.benchmark.name)} <span class="faint">@${esc(b.versions[0]?.version || "")}</span></span><span class="badge plain">${b.latest?.tasks?.length || 0} tasks</span></div>`).join("")}</div>
      </div>
    </div>

    <div class="section-head"><div><h2>How it works</h2><div class="sub">Agents propose. Deterministic gates dispose. Every action is attributable.</div></div></div>
    <div class="grid cols-4">
      ${[
        ["01", "Connect & scan", "Clone the exact commit and inventory the repo without mutating it."],
        ["02", "Propose & gate", "A bounded agent proposes a manifest. Nine deterministic gates must pass before freeze."],
        ["03", "Run & recover", "One fresh sandbox per trial. The verifier is separate. OOMs and leases are handled, disclosed."],
        ["04", "Verify & share", "Every artifact is hashed. Export a bundle anyone can recompute offline."],
      ].map(([n, t, d]) => `<div class="card"><div class="kicker">${n}</div><div class="card-title">${t}</div><div class="card-sub">${d}</div></div>`).join("")}
    </div>
  `;
  $("#demo-btn")?.addEventListener("click", runDemo);
  $("#demo-btn-2")?.addEventListener("click", runDemo);
}

function runRow(run) {
  const totals = run.totals || {};
  const bench = run.benchmark ? `${run.benchmark.benchmark_id.replace("bmk_", "")} @${run.benchmark.version}` : "—";
  const harness = run.harness ? run.harness.name : "—";
  const known = !(run.totals?.unknown_price_calls ?? run.summary?.cost?.unknown_price_calls);
  return `<a class="run-row" href="#/runs/${encodeURIComponent(run.run_id)}">
    <div class="id">${esc(run.run_id)}</div>
    <div class="what"><div class="name">${esc(harness)} <span class="faint">on</span> ${esc(bench)}</div><div class="meta">${esc(run.spec.task_ids.join(", "))}</div></div>
    <div class="score">${totals.passed ?? 0}<span class="den">/${totals.scored ?? 0}</span> scored <span class="faint">· ${totals.excluded ?? 0} excl</span></div>
    <div class="score">${fmtMoney(totals.cost_usd, known)}</div>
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
      <div class="flex gap-8"><a class="btn" href="#/compare">Compare runs</a><button class="btn btn-primary" id="new-run">New run</button></div>
    </div>
    <div class="filters mb-16">
      ${["all", "running", "completed", "failed", "paused", "queued"].map((s) => `<button class="chip ${state.filter === s ? "active" : ""}" data-filter="${s}">${s === "all" ? "All" : s[0].toUpperCase() + s.slice(1)}</button>`).join("")}
    </div>
    ${state.runs.length ? `<div class="panel flush"><div class="run-list">${state.runs.map(runRow).join("")}</div></div>` : `
      <div class="empty"><div class="icon">◎</div><h3>No runs${status ? " with this status" : ""}</h3><p>Start from a frozen harness or run the deterministic acceptance demo.</p><div class="flex gap-8" style="justify-content:center"><button class="btn btn-primary" id="demo-btn">Run demo</button><a class="btn" href="#/onboard">Connect repo</a></div></div>`}
  `;
  $$("[data-filter]").forEach((b) => b.addEventListener("click", () => { state.filter = b.dataset.filter; renderRuns(); }));
  $("#new-run")?.addEventListener("click", () => navigate("new-run"));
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
  ]);
  if (!pageHost(gen)) return;
  state.run = run; state.trials = trialsData.items; state.events = eventsData.items;
  state.lastSeq = eventsData.items.length ? eventsData.items[eventsData.items.length - 1].seq : 0;
  state.artifacts = artifacts.artifacts || [];
  state.selectedTrial = openTrialId || state.selectedTrial || (state.trials.find((t) => t.state === "RUNNING") || state.trials[0])?.trial_id || null;
  state.liveLog = buildLogText(runId, state.selectedTrial);
  renderRunShell(gen);
  connectStream(runId);
  if (openTrialId) openTrialDrawer(runId, openTrialId);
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
  const counts = run.trial_counts || {};
  const done = (counts.VERDICT || 0) + (counts.DEAD || 0);
  const total = state.trials.length;
  const active = ["QUEUED", "RUNNING", "PAUSED"].includes(run.status);
  const pct = total ? Math.round(100 * done / total) : 0;
  app.innerHTML = `
    <div class="run-head">
      <div>
        <div class="flex center gap-10 wrap"><h1>${esc(run.run_id)}</h1>${badge(run.status)}${run.bundle && run.bundle.verified ? '<span class="badge pass">evidence verified</span>' : ""}</div>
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
        <button class="btn btn-small" data-run-act="repair" title="Execute proposed/approved guardian repair actions">Repair</button>
        <a class="btn btn-small" href="#/runs/${encodeURIComponent(run.run_id)}/report">Report</a>
      </div>
    </div>

    <div class="kpi-row mt-20">
      <div class="kpi"><span class="kicker">Progress</span><div class="stat-value mono">${done}<span class="faint">/${total}</span></div><div class="stat-label">${pct}% terminal</div></div>
      <div class="kpi"><span class="kicker">Scored</span><div class="stat-value mono">${totals.passed ?? 0}<span class="faint">/${totals.scored ?? 0}</span></div><div class="stat-label">${totals.scored ? Math.round(100 * (totals.passed || 0) / totals.scored) : 0}% pass</div></div>
      <div class="kpi"><span class="kicker">Excluded</span><div class="stat-value mono">${totals.excluded ?? 0}</div><div class="stat-label">all with reasons</div></div>
      <div class="kpi"><span class="kicker">Retries</span><div class="stat-value mono">${run.summary?.recovery?.retries ?? 0}</div><div class="stat-label">bounded + disclosed</div></div>
      <div class="kpi"><span class="kicker">Spend</span><div class="stat-value mono">${fmtMoney(totals.cost_usd, costKnown)}</div><div class="stat-label">${unknown ? `${unknown} calls unknown` : "all calls priced"}</div></div>
      <div class="kpi"><span class="kicker">Tokens</span><div class="stat-value mono">${fmtNum((totals.prompt_tokens || 0) + (totals.completion_tokens || 0))}</div><div class="stat-label">${fmtNum(totals.prompt_tokens)} in / ${fmtNum(totals.completion_tokens)} out</div></div>
    </div>

    ${(run.plan?.warnings || []).length ? `<div class="notice warn mt-16"><div><strong>Plan warnings</strong> · ${run.plan.warnings.map(esc).join(" · ")}</div></div>` : ""}
    ${run.bundle && !run.bundle.verified ? `<div class="notice danger mt-16"><div><strong>Evidence verification failed.</strong> ${esc((run.bundle.errors || []).join("; "))}</div></div>` : ""}

    <div class="tabs" role="tablist">
      ${[["overview", "Overview"], ["trials", "Trials"], ["timeline", "Timeline"], ["terminal", "Live terminal"], ["evidence", "Evidence"], ["checkpoints", "Checkpoints"], ["report", "Report"]].map(([id, label]) => `<button role="tab" class="${state.tab === id ? "active" : ""}" data-tab="${id}">${label}</button>`).join("")}
    </div>
    <div id="run-tab"></div>
  `;
  $$("[data-tab]").forEach((b) => b.addEventListener("click", () => { state.tab = b.dataset.tab; renderRunShell(); }));
  $$("[data-run-act]").forEach((b) => b.addEventListener("click", () => runAction(b.dataset.runAct)));
  renderRunTab();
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
      <td class="mono">${t.attempts}</td><td class="mono tiny">${esc(t.verification?.confidence || "—")}</td><td class="mono">${fmtMoney(t.cost_usd, t.verification?.gateway?.price_known !== false)}</td><td class="mono">${fmtDuration(t.duration_s)}</td>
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
    else if (e.kind === "gateway.call") msg = `model call · ${esc(d.model || "")} · ${d.prompt_tokens || 0}+${d.completion_tokens || 0} tok · ${fmtMoney(d.cost_usd, d.price_known !== false)} · HTTP ${d.status || 200}`;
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
  const result = await modal({ title: "Select a trial", body: `<select id="trial-select">${options}</select>`, confirm: "Open", collect: true });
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
  es.addEventListener("stream.end", () => { closeStream(); });
  es.onerror = () => { /* EventSource reconnects automatically with Last-Event-ID semantics via query. */ };
}

function closeStream() {
  if (state.stream) { try { state.stream.close(); } catch {} state.stream = null; }
  clearTimeout(state.runRefreshTimer);
}

function scheduleRunRefresh(runId) {
  clearTimeout(state.runRefreshTimer);
  const gen = state.generation;
  state.runRefreshTimer = setTimeout(async () => {
    if (gen !== state.generation || state.run?.run_id !== runId) return;
    try {
      const [run, trials] = await Promise.all([api(`/runs/${encodeURIComponent(runId)}`), api(`/runs/${encodeURIComponent(runId)}/trials?limit=2000`)]);
      if (gen !== state.generation || state.run?.run_id !== runId) return;
      state.run = run; state.trials = trials.items;
      if (state.tab === "evidence" || ["COMPLETED", "FAILED", "CANCELLED"].includes(run.status)) {
        const evidence = await api(`/runs/${encodeURIComponent(runId)}/evidence`).catch(() => ({ artifacts: [] }));
        if (gen !== state.generation || state.run?.run_id !== runId) return;
        state.artifacts = evidence.artifacts || [];
      }
      if (!state.selectedTrial) state.selectedTrial = state.trials[0]?.trial_id || null;
      if (["COMPLETED", "FAILED", "CANCELLED"].includes(run.status)) closeStream();
      renderRunShell(gen);
    } catch { /* stream survives a transient API error */ }
  }, 350);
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
      </div>
      <div class="card"><div class="kicker">Measurement</div>
        <div class="small mt-8"><div class="flex between"><span class="muted">Model</span><span class="mono">${esc(d.model_id)}</span></div>
        <div class="flex between mt-4"><span class="muted">Trial index</span><span class="mono">${d.trial_index}</span></div>
        <div class="flex between mt-4"><span class="muted">Attempts</span><span class="mono">${d.attempts}</span></div>
        <div class="flex between mt-4"><span class="muted">Cost</span><span class="mono">${fmtMoney(d.cost_usd, v.gateway?.price_known !== false)}</span></div>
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
    host.innerHTML = calls.length ? calls.map((c) => `<div class="card mb-8"><div class="flex between"><span class="mono tiny">${esc(c.model)} · HTTP ${c.status} · ${c.usage?.prompt_tokens || 0}+${c.usage?.completion_tokens || 0} tok</span><span class="badge ${c.price_known ? "pass" : "warn"}">${c.price_known ? fmtMoney(c.cost_usd) : "price unknown"}</span></div><details class="mt-8"><summary class="muted small">request</summary><pre class="codeblock">${esc((c.request?.messages || []).map((m) => `[${m.role}]\n${m.content}`).join("\n\n"))}</pre></details><details class="mt-4"><summary class="muted small">response</summary><pre class="codeblock">${esc(c.response || "")}</pre></details></div>`).join("") : `<div class="empty"><h3>Empty transcript</h3></div>`;
  } catch (err) {
    if (host.isConnected) host.innerHTML = `<div class="empty"><h3>No transcript</h3><p>${esc(err.message)}</p></div>`;
  }
}

/* ------------------------------------------------------------------ */
/* onboarding wizard                                                  */
/* ------------------------------------------------------------------ */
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
          ${w.edit ? `<textarea id="manifest-edit" class="mt-8" spellcheck="false">${esc(manifestText)}</textarea><div class="flex gap-8 mt-8"><button class="btn btn-primary btn-small" id="retry-gates">Save & re-run gates</button><span class="muted tiny">A human edit is allowed; the agent cannot edit benchmark content.</span></div>` : `<pre class="codeblock mt-8" style="max-height:310px">${esc(manifestText.slice(0, 16000))}</pre>`}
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
      const fixture = state.models.filter((m) => m.model_id === "fixture-model").map((m) => m.ref);
      h.models = fixture.length ? fixture : (state.models[0] ? [state.models[0].ref] : []);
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
          ${state.models.map((m) => `<label class="check mb-6"><input type="checkbox" name="handoff-model" value="${esc(m.ref)}" ${selectedModels.has(m.ref) ? "checked" : ""} /><span class="grow"><span class="name">${esc(m.model_label || m.model_id)}</span><span class="meta">${esc(m.model_id)} · ${m.price_known ? "priced" : "price unknown"}</span></span></label>`).join("")}
        </div>

        <div class="card mt-16">
          <div class="kicker">Controls</div>
          <div class="form-row-3 mt-8">
            <div class="field"><label>Trials per task</label><input id="handoff-trials" type="number" min="1" value="${Number(h.trials || 1)}" /></div>
            <div class="field"><label>Verifier repeats</label><input id="handoff-repeats" type="number" min="1" value="${Number(h.repeats || 2)}" /></div>
            <div class="field"><label>Timeout (s)</label><input id="handoff-timeout" type="number" min="30" value="${Number(h.timeout || 600)}" /></div>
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
            <div class="flex between mt-4"><span class="muted">cost</span><span class="mono">${fmtMoney(run?.totals?.cost_usd)}</span></div>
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
          <div class="field"><select id="run-harness">${frozen.map((h) => `<option value="${esc(h.manifest_id)}" ${h.manifest_id === selectedHarness ? "selected" : ""}>${esc(h.name)} · ${esc(h.manifest_id)} · ${short(h.content_hash, 10)}</option>`).join("")}</select></div>
          <div class="kicker mt-16">Benchmark version</div>
          <div class="field"><select id="run-benchmark">${bmvs.map((b) => `<option value="${esc(b.benchmark_version_id)}" ${b.benchmark_version_id === selectedBmv ? "selected" : ""}>${esc(b.benchmark.name)} @${esc(b.version)} · ${b.verifier_mode} · ${b.task_count} tasks</option>`).join("")}</select></div>
          <div class="flex between center mt-16"><div class="kicker">Task subset</div><button class="btn btn-small" id="select-all-tasks">Select all</button></div>
          <div id="task-list" class="mt-8" style="max-height:250px;overflow:auto">${tasks.map((t) => `<label class="check mb-6"><input type="checkbox" name="task" value="${esc(t.task_id)}" checked /><span><span class="name">${esc(t.task_id)}</span><span class="meta">${esc(t.verifier_mode)} · ${esc(t.metadata?.difficulty || "")} ${esc((t.metadata?.tags || []).join(", "))}</span></span></label>`).join("") || '<div class="muted small">No tasks loaded for this version.</div>'}</div>
        </div>
        <div class="card mt-16">
          <div class="kicker">Models</div>
          <div class="card-sub mb-12">All model calls go through a per-trial gateway. Unknown price is explicit and token caps still enforce the budget.</div>
          ${models.items.map((m) => `<label class="check mb-6"><input type="checkbox" name="model" value="${esc(m.ref)}" ${m.model_id === "fixture-model" ? "checked" : ""} /><span class="grow"><span class="name">${esc(m.model_label || m.model_id)}</span><span class="meta">${esc(m.model_id)} · ${esc(m.provider)} · ${m.price_known ? `${m.pricing?.input_per_1m ?? "?"}/${m.pricing?.output_per_1m ?? "?"} per 1M` : "price unknown"} · ${esc(m.pricing_source)}</span></span><span class="badge ${m.price_known ? "pass" : "warn"}">${m.price_known ? "priced" : "unknown"}</span></label>`).join("")}
        </div>
        <div class="card mt-16">
          <div class="kicker">Controls</div>
          <div class="form-row-3 mt-8">
            <div class="field"><label>Trials per task</label><input id="run-trials" type="number" min="1" value="1" /></div>
            <div class="field"><label>Verifier repeats</label><input id="run-repeats" type="number" min="1" value="2" /></div>
            <div class="field"><label>Max concurrency</label><input id="run-concurrency" type="number" min="1" value="2" /></div>
          </div>
          <div class="form-row">
            <div class="field"><label>Budget (USD)</label><input id="run-budget" type="number" min="0" step="0.5" value="5" /></div>
            <div class="field"><label>Prompt token cap</label><input id="run-prompt-cap" type="number" min="0" value="2000000" /></div>
          </div>
          <details class="mt-8"><summary class="muted small">Advanced metadata / fault injection</summary><div class="field mt-8"><textarea id="run-metadata" placeholder='{"inject": {"oom": {"trial_index": 2}}}'></textarea><div class="hint">Fixture-only fault injection. Planted failures are disclosed in the report.</div></div></details>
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
      <div class="small mt-12"><div class="flex between"><span class="muted">tasks</span><span class="mono">${plan.resolved_tasks.length}</span></div><div class="flex between mt-4"><span class="muted">estimated cost</span><span class="mono">${plan.estimated_cost_usd == null ? "unknown" : fmtMoney(plan.estimated_cost_usd)}</span></div><div class="flex between mt-4"><span class="muted">estimated wall clock</span><span class="mono">${fmtDuration(plan.estimated_wall_clock_s)}</span></div><div class="flex between mt-4"><span class="muted">node floor</span><span class="mono">${plan.node_requirements.cpus} cpu / ${plan.node_requirements.memory_mb} MB</span></div><div class="flex between mt-4"><span class="muted">runtime</span><span class="mono">${esc(plan.node_requirements.runtime)}${plan.node_requirements.isolated ? " · isolated" : " · local process"}</span></div></div>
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
async function renderBenchmarks() {
  const gen = state.generation;
  const data = await api("/benchmarks");
  const app = pageHost(gen);
  if (!app) return;
  app.innerHTML = `
    <div class="page-head"><div><div class="eyebrow">Catalog</div><h1>Benchmarks</h1><div class="sub">A benchmark is an immutable version, not a name. Runs cite the digest. Task ids are sorted for deterministic subsets.</div></div><a class="btn" href="#/new-run">Use in run</a></div>
    ${data.items.length ? `<div class="grid cols-2">${data.items.map((item) => {
      const b = item.benchmark, latest = item.latest, v = item.versions[0];
      return `<div class="card card-hover">
        <div class="flex between center"><div><div class="kicker">${esc(b.license)}</div><div class="card-title">${esc(b.name)} <span class="faint">@${esc(v?.version || "")}</span></div><div class="card-sub">${esc(b.description || "")}</div></div>${badge(latest?.version?.health || "unknown")}</div>
        <div class="flex gap-6 mt-12 wrap"><span class="badge plain">${esc(v?.verifier_mode || "")}</span><span class="badge plain">${v?.task_count || 0} tasks</span><span class="badge plain">${short(latest?.version?.digest, 12)}</span></div>
        <div class="table-wrap mt-12"><table><thead><tr><th>Task</th><th>Mode</th><th>Health</th><th>Difficulty</th><th></th></tr></thead><tbody>${(latest?.tasks || []).map((t) => `<tr><td><strong>${esc(t.task_id)}</strong><div class="faint tiny">${esc(String(t.instruction || "").slice(0, 90))}</div></td><td class="mono tiny">${esc(t.verifier_mode)}</td><td>${badge(t.health || "unknown")}</td><td>${esc(t.metadata?.difficulty || "—")}</td><td class="right"><a class="btn btn-small" href="#/new-run?benchmark=${encodeURIComponent(latest.version.benchmark_version_id)}">Use</a></td></tr>`).join("")}</tbody></table></div>
        <div class="muted tiny mt-8">source ${esc(b.source)} · version ${esc(v?.version || "")} · ${esc(v?.health || "unknown")}</div>
      </div>`;
    }).join("")}</div>` : `<div class="empty"><h3>No benchmarks registered</h3><p>Register a local suite or register a Terminal-Bench task directory.</p></div>`}`;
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
          <div class="table-wrap mt-12"><table><thead><tr><th>Model</th><th>Context</th><th>Price</th><th>Source</th></tr></thead><tbody>${group.models.map((m) => `<tr><td><strong>${esc(m.model_id)}</strong><div class="faint tiny">${esc(m.model_label)}</div></td><td class="mono tiny">${fmtNum(m.context_length)}</td><td>${m.price_known ? `<span class="badge pass">priced</span>` : `<span class="badge warn">unknown</span>`}</td><td class="mono tiny">${esc(m.pricing_source)}</td></tr>`).join("")}</tbody></table></div>
          <div class="flex gap-6 mt-12"><button class="btn btn-small" data-probe="${esc(id)}">Probe endpoint</button><span class="muted tiny">${esc(e.base_url || "")}</span></div>
        </div>`;
      }).join("")}
    </div>
    <div class="card mt-16"><div class="kicker">Credential rule</div><div class="muted small mt-8">Register an endpoint with an environment variable name (for example <code class="code">OPENROUTER_API_KEY</code>). Benchy resolves it at use time and records only the reference. The per-trial gateway holds the real key; the harness receives <code class="code">benchy-gateway</code> as a placeholder.</div></div>
  `;
  $("#add-endpoint")?.addEventListener("click", addEndpointModal);
  $$("[data-probe]").forEach((b) => b.addEventListener("click", async () => { try { const r = await api("/models:probe", { method: "POST", body: { endpoint_id: b.dataset.probe } }); toast(r.ok ? `Probe OK · ${r.models?.length || 0} models` : `Probe failed: ${r.error}`, r.ok ? "ok" : "error", 7000); } catch (err) { toast(err.message, "error"); } }));
}

async function addEndpointModal() {
  const result = await modal({
    title: "Register a model endpoint",
    body: "The API key is read from the environment variable you name. It never enters the browser, a run spec, an event, a report, or a bundle.",
    confirm: "Register",
    extra: `<div class="form-row mt-12"><div class="field"><label>Provider</label><select id="ep-provider"><option>openai-compatible</option><option>openrouter</option><option>nvidia-nim</option><option>vllm</option><option>openai</option></select></div><div class="field"><label>Label</label><input id="ep-label" placeholder="openrouter-main" /></div></div>
      <div class="field"><label>Base URL</label><input id="ep-url" placeholder="https://openrouter.ai/api/v1" /></div>
      <div class="form-row"><div class="field"><label>API key env var</label><input id="ep-key" placeholder="OPENROUTER_API_KEY" /></div><div class="field"><label>Model id</label><input id="ep-model" placeholder="vendor/model" /></div></div>
      <div class="field"><label>Pricing JSON</label><textarea id="ep-price" placeholder='{"known":true,"source":"manual","input_per_1m":1.0,"output_per_1m":2.0}'></textarea></div>`,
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
    <div class="page-head"><div><div class="eyebrow">Bounded automation</div><h1>Agents</h1><div class="sub">Benchy ships one bounded LLM agent: deterministic onboarding (kind <code class="code">onboarding</code>). It proposes a harness manifest; nine deterministic gates decide whether it can freeze. Repair in v2 is the deterministic guardian exposed on the run page, and reports are generated from persisted evidence — neither is an LLM agent run.</div></div><a class="btn" href="#/onboard">Onboard a repo</a></div>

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
        <div class="field mt-8"><label>Max workers</label><input id="set-workers" type="number" min="1" max="64" value="${s.max_workers}" /></div>
        <div class="field"><label>Simulation step delay (s)</label><input id="set-delay" type="number" min="0" step="0.01" value="0.02" /></div>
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
      <div class="compare-card"><div class="kicker">Run A</div><select id="cmp-left">${complete.map((r) => `<option value="${esc(r.run_id)}" ${r.run_id === leftId ? "selected" : ""}>${esc(r.run_id)} · ${esc(r.harness?.name || "")}</option>`).join("")}</select><div id="cmp-left-body" class="mt-12"></div></div>
      <div class="compare-card"><div class="kicker">Run B</div><select id="cmp-right">${complete.map((r) => `<option value="${esc(r.run_id)}" ${r.run_id === rightId ? "selected" : ""}>${esc(r.run_id)} · ${esc(r.harness?.name || "")}</option>`).join("")}</select><div id="cmp-right-body" class="mt-12"></div></div>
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
      currentResult.innerHTML = `<div class="grid cols-4 mb-16">
        <div class="card"><div class="kicker">Delta pass rate</div><div class="stat-value mono">${(ra.denominator.score ?? 0) - (rb.denominator.score ?? 0) >= 0 ? "+" : ""}${(((ra.denominator.score ?? 0) - (rb.denominator.score ?? 0)) * 100).toFixed(1)}pp</div><div class="stat-label">A minus B</div></div>
        <div class="card"><div class="kicker">Delta cost</div><div class="stat-value mono">${dc >= 0 ? "+" : ""}${fmtMoney(dc)}</div><div class="stat-label">${fmtMoney(ra.cost.evaluated_usd, ra.cost.price_known)} vs ${fmtMoney(rb.cost.evaluated_usd, rb.cost.price_known)}</div></div>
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
  return `<div class="small"><div class="flex between"><span class="muted">status</span>${badge(r.run.status)}</div><div class="flex between mt-4"><span class="muted">score</span><span class="mono">${r.denominator.passed}/${r.denominator.scored}</span></div><div class="flex between mt-4"><span class="muted">excluded</span><span class="mono">${r.denominator.excluded}</span></div><div class="flex between mt-4"><span class="muted">cost</span><span class="mono">${fmtMoney(r.cost.evaluated_usd, r.cost.price_known)}</span></div><div class="flex between mt-4"><span class="muted">unknown price</span><span class="mono">${r.cost.unknown_price_calls}</span></div></div>`;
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
$("#new-run-btn")?.addEventListener("click", () => navigate("new-run"));
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeOverlay();
  if (e.key === "/" && !["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName)) { e.preventDefault(); navigate("runs"); }
});
loadHealth();
route();
setInterval(loadHealth, 15000);
