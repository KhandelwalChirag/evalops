# 12 — Web UX

**Status:** T3 implemented (guided setup + command center)
**Owner:** product/design
**Depends on:** [11-api-spec.md](11-api-spec.md), [setup-api.md](setup-api.md), [system-health-api.md](system-health-api.md)

The web app is the live control surface. It should make a long, complex run feel
obvious and trustworthy without hiding failures.

---

## 1. Principles

1. **Show the truth.** Never hide an exclusion, a retry, an unknown price, or a
   failure.
2. **Progressive disclosure.** Summary first; click into trials, logs,
   transcripts, evidence.
3. **Live, not spammy.** Stream state changes; coalesce noisy logs.
4. **Actions are explicit.** Pause/resume/cancel/retry require a reason where
   they change the measurement.
5. **Local-first.** The same UI works at `localhost` with no account.
6. **No dead ends.** Every error has a next action or a copyable diagnosis.

---

## 2. Navigation

```
Home
Projects
  └ Run
      ├ Overview
      ├ Trials
      ├ Live terminal
      ├ Events
      ├ Evidence
      └ Report
Benchmarks
Models
Harnesses
Agents
Settings
```

v1 can collapse Agents into run detail; a separate page is useful for debugging
onboarding.

---

## 3. Onboarding flow

### Step 1 — Connect

Fields:

- GitHub repo URL
- branch/commit (commit recommended)
- subdirectory
- optional benchmark family hint

Actions: `Scan`.

State: clone, inventory, agent exploration, proposal.

### Step 2 — Review manifest

Show:

- detected language/framework
- proposed install command
- entrypoint template
- headless flags
- env contract
- artifact paths
- resources
- confidence + rationale
- unresolved questions

Actions:

- `Run gates`
- `Edit manifest`
- `Use different commit`

### Step 3 — Gates

A checklist with live status:

```
[ok] clone
[ok] install
[ok] build reproducible
[ok] headless boot
[..] one task
[ ] gateway transcript
[ ] clean exit
[ ] no task mutation
[ ] resources declared
```

Clicking a gate opens logs and evidence.

On failure:

- show the failing command and last N lines;
- offer `Retry with agent`;
- offer `Edit and retry`;
- offer `Mark unsupported` (with reason).

### Step 4 — Freeze

Show the final manifest hash and a diff from the draft. `Freeze` enables
benchmark selection.

---

## 4. New run

### Benchmark selection

- catalog cards with version, license, task count, verifier mode
- subset picker (search, tags, explicit ids)
- deterministic subset preview
- health badge (healthy / broken / unknown)
- warning if a task is known flaky

### Model selection

- provider/endpoint
- model catalog with capabilities and price source
- map models to benchmarks (matrix)
- budget and token caps
- price warning when unknown

### Plan

Show:

- task/arm/trial count
- estimated cost and wall clock
- capacity requirements
- warnings
- budget status

Actions: `Start run`, `Save draft`.

---

## 5. Run console

### Header

- run id, status, harness, benchmark, models
- elapsed time, spend, tokens
- pause/resume/cancel
- share/export (later)

### KPI strip

- trials done / total
- passed / scored
- excluded
- infra failures
- retries
- spend
- ETA

### Trial grid

One cell per `(task, model, trial_index)`:

- queued, provisioning, running, verifying, pass, fail, excluded
- hover: duration, attempts, cost
- click: trial detail drawer

Filters: task, model, state, failure class.

### Trial detail

Tabs:

- **Overview** — state timeline, verdict, failure class, evidence links
- **Terminal** — live agent output
- **Transcript** — model calls, tokens, cost, latency (redacted)
- **Verifier** — repeats, output, CTRF, reward, disagreement
- **Files** — patch/diff/artifacts
- **Events** — trial events
- **Recovery** — attempts, actions, checkpoint

### Event timeline

A compact stream:

```
12:01:02  trial t0 provisioned
12:01:15  agent started
12:03:40  gateway call (model, 1.2k tokens)
12:04:10  agent finished
12:04:12  verifier run 1: FAIL
12:04:20  verifier run 2: PASS  ← disagreement
12:04:21  excluded: VERIFIER_UNSTABLE
```

### Live terminal

- xterm.js
- per-service selector (agent, verifier)
- follow tail / pause scroll
- copy/download
- clear search
- no secrets

### Actions

- Pause run
- Resume run
- Cancel run
- Retry trial (reason)
- Quarantine task (reason)
- Approve/reject proposal

Confirmations show the blast radius and whether the measurement changes.

---

## 6. Evidence

- artifact list with name, size, hash, media type
- inline preview for text/JSON/Markdown/log
- download
- copy `benchy verify` command
- manifest digest and bundle status
- verifier repeat summary
- tamper signals

---

## 7. Report

- **Measurement** header line: `yes — every arm is a real model`, or
  `no — <fixture|demo|planted> … not a benchmark measurement, excluded from
  every count`; derived from the recorded arm provider (`report.json`:
  `run.measurement` + `run.provenance.kind`)
- score with denominator integrity
- per-task table
- per-trial states
- exclusions and reasons
- integrity signals
- automation/recovery audit
- cost/tokens (unknown price explicit)
- reproducibility block
- export Markdown/JSON/HTML

---

## 8. Compare

- pick two runs (same benchmark/harness preferably)
- paired task table
- per-test deltas (CTRF)
- unpaired tasks called out
- cost/latency deltas
- no significance claim without enough trials
- link to both evidence bundles

---

## 9. Benchmarks / Models / Harnesses

### Benchmarks

- catalog cards
- version history
- task list
- provenance/license
- health status
- “use in run”

### Models

- endpoint list
- key status (masked)
- live catalog/probe
- price source + unknown warning
- capability tags
- “use in run”

### Harnesses

- frozen manifests
- source commit
- gates
- capabilities
- supported/unsupported
- “use in run”

---

## 10. Empty and error states

- No repo: “Connect a GitHub repository.”
- No headless mode: show why, suggest SDK/CLI, allow manual manifest.
- No API key: link to settings; never block before it is needed.
- Provider down: show fallback/retry.
- Budget exhausted: show exact spend/tokens.
- No evidence: disable export and explain.

Every error includes:

- what failed
- where
- what to do next
- a copyable diagnostic

---

## 11. Accessibility and performance

- Keyboard navigation for the trial grid.
- Screen-reader labels for status and actions.
- Color is not the only status signal.
- Live regions for run state changes, throttled.
- Virtualize long lists.
- Paginate events.
- SSE reconnect.
- Skeleton states, not spinners everywhere.

---

## 12. v1 page checklist

- [ ] Connect repo
- [ ] Harness review + gates
- [ ] Benchmark/model selection
- [ ] Plan
- [ ] Run console (KPIs, grid, timeline)
- [ ] Trial detail (terminal, transcript, verifier, files, recovery)
- [ ] Evidence
- [ ] Report
- [ ] Compare
- [ ] Benchmarks
- [ ] Models
- [ ] Harnesses
- [ ] Settings (keys, local paths)

---

## 13. Acceptance

- A user can go from repo URL to a running trial without CLI.
- A failed gate is understandable and actionable.
- A live run updates within 2 seconds.
- Every exclusion is visible with a reason.
- Unknown price is visible as unknown.
- Evidence can be inspected and verified from the UI.
- The UI works at `localhost` with no login.

---

## 14. Guided setup and live command center (T3)

This is the implemented flow in `benchy/web/`. It uses only the API and adds
no build step, framework, or external dependency.

### 14.1 Navigation

Primary navigation is intentionally short:

```
Overview · Runs · New evaluation · Onboard · More
```

`More` contains Benchmarks, Models, Harnesses, Agents, Compare runs, Handoff
API, Settings, and the API docs link. Every previous route remains reachable;
the old advanced run builder is linked from Runs as **Advanced builder**.
The header **Start evaluation** button and the Overview primary CTA both go to
`#/setup`.

### 14.2 Overview — command center

The landing page reads live state only:

- **API / Worker / Runtime / Capacity** status cards from the T6 system
  observation API (`/api/v1/system/health`, `/api/v1/system/capacity`) with the
  older `/api/v1/health` signal as a fallback.
- **What is happening now** shows the newest meaningful non-log event from the
  most relevant active run (or the newest run when idle). A run that is not a
  measurement — a fixture arm, the demo, or a planted self-test probe — carries
  a `fixture` / `demo` / `planted` badge from `/api/v1/runs`' derived
  `measurement` + `provenance`, and the focus line then reads **no measurement
  yet** instead of citing its score; the same badge marks that run's row in
  **Active and recent runs** and its run page header.
- **Active and recent runs** separates active statuses from terminal runs.
- **System health & issues** uses `/api/v1/system/health` and
  `/api/v1/system/issues?limit=200` when T6 is present. It shows the top-level
  `ok`/`status`, pass/warn/fail summary, every check (failures expanded first),
  issue counts, severity-sorted issues with links to runs, and the live
  capacity recommendation. `POST /system/capacity:apply` is available only as
  an explicit, confirmed user action; the dashboard never auto-applies it.
- When the system observation routes return `404` (an older server), the panel
  says so, falls back to the core `/health` signal and run-level Guardian data,
  and never fabricates a healthy state.
- No static sample terminal or fake metrics are rendered.

The page refreshes its status cards every 15 seconds while it is open. The
system observation snapshot is refreshed on a 30-second TTL and by the panel's
**Refresh** button.

### 14.3 `#/setup` wizard

Five steps with Back/Next and a durable session:

1. **Repository** — HTTPS URL, `file://`, or local path; commit/branch; subdir;
   benchmark-family hint. The fixture shortcut fills
   `fixture://demo-harness`.
2. **Benchmark** — one or more versions from `GET /setup/options` with task
   count, health, verifier mode, license, and digest. Full run or subset with
   explicit task checkboxes. Estimated task rows and trials update from the
   selection.
3. **Model** — provider from `/setup/options`, a configured model or a custom
   model id, base URL when needed, and an API key **password** field or an
   environment-variable name. The UI shows only `key_present` / provider key
   state. The key is cleared from client state after the session is created and
   is never rendered back. No arm is pre-selected: a real endpoint model may be
   offered, but on a fixture-only install the select starts empty and Continue
   asks for an explicit choice (`A model id is required.`), exactly like the CLI.
   The fixture option is labelled `fixture (not a measurement)` and explains that
   the run it starts is not a benchmark measurement.
4. **Assistant harness** — Claude Code / Codex / OpenCode / built-in, with
   honest `installed` status and `selection_hint` from the API. The step
   explains that the assistant explores the repository and helps with the
   environment; the repository harness remains the executable under
   measurement, and deterministic gates decide what can freeze.
5. **Review** — repository, benchmark versions, selected task rows, estimated
   trials, model/key presence, assistant, budget controls, and warnings. Start
   posts `/setup/sessions`, then `/setup/sessions/{id}:start`.

### 14.4 Start behavior and reload

- The API start is asynchronous: `POST ...:start` returns `202` with a durable
  setup job immediately. The wizard renders a **Setting up** state and polls
  `GET /setup/sessions/{id}` every 1.5 seconds. The six stages
  (resolving, cloning, gates, freeze, plan, queued) come from
  `session.job.phase`; stage detail is not invented.
- A created session immediately becomes `#/setup/<session_id>` via
  `history.replaceState`, so reloading resumes the same durable job/phase.
- Polling catches the linked `run_id` and navigates to the live run page.
- While the job is queued/running the page offers **Cancel setup**; a running
  job reports `cancel_requested` until it stops at the next phase boundary.
- On failure, the UI shows the session/job error detail and `fields`, plus the
  gate checklist when present. A failed or cancelled session can be retried
  with its saved inputs; editing requires a new session because the API has no
  draft-update endpoint.
- Draft, failed, and cancelled sessions opened by URL show their summary,
  warnings, gates, job phase, and a real Start/Retry button.

### 14.5 Run page first screen

The first screen answers the five-second questions:

- status and a plain-language status sentence;
- live progress bar and terminal count;
- score `passed/scored`;
- exclusions;
- retries;
- spend and unknown-price disclosure;
- elapsed time and ETA (ETA only while `RUNNING` and only from observed
  progress; otherwise `—`);
- token count;
- Guardian and issue summary: exclusions, retries, verifier-instability,
  unknown-price calls, missing evidence, plan warnings, and Guardian signals
  or proposals;
- a system observation block from `/system/health` and `/system/issues`
  filtered to this run (plus global worker/docker/capacity blockers and
  benchmark issues for the run's versions). When the API is absent it says so
  and keeps the local evidence as the source of truth.

Elapsed/ETA tick every five seconds while the run is active. The existing
detailed tabs (Overview, Trials, Timeline, Live terminal, Evidence,
Checkpoints, Report) remain below unchanged.

### 14.6 Responsive and accessibility rules

- Works at 390 px and 1440 px with no horizontal page overflow. Tables and
  tab strips scroll inside their own containers.
- Mobile hides the header runtime pill and settings icon; both remain in the
  command center and the `More` menu.
- The stepper uses real buttons with `aria-current="step"`; future steps are
  disabled, completed steps navigate back.
- Every field has a label; errors use `role="alert"`; focus moves to the step
  heading after Back/Next.
- API key fields use `type="password"` with `autocomplete="new-password"`, an
  empty `value`, and no secret is ever interpolated into templates.
- SSE and polling are the only live-update mechanisms. There is no fake data.

### 14.7 Verification

- `tests/benchy/test_benchy_web_guided.py` statically checks route/template
  wiring, the `#/setup` route, system-health degradation paths, password-field
  handling, and the absence of a build step.
- Manual: start `benchy up` with a temporary `BENCHY_HOME`, exercise
  `/api/v1/setup/options`, create and start a fixture session with `curl`, then
  open the dashboard at 390 px and 1440 px.

### 14.8 Assistant incidents, approval, and trace

The incident copilot is available without a terminal:

- **Ask assistant** buttons appear on the run header, the run `Assistant` tab,
  the Guardian & issues card, a trial drawer, and every system issue that is
  linked to a run (`data-ask-assistant`, `data-drawer-ask`,
  `data-ask-issue-run`). Asking posts `/api/v1/assistant/incidents` with the
  run, optional trial/task, and the issue text as focus.
- The incident drawer renders the diagnosis, severity, confidence, evidence,
  next checks, filtered recommendations, and assistant metadata. A
  `FALLBACK` result is labelled **Deterministic fallback** and states that the
  live assistant was unavailable or its answer was untrustworthy; it is not
  presented as a model diagnosis.
- **Approve action** is enabled only for `RESTART_TRIAL` and
  `QUARANTINE_TASK`, the recommendations the existing run-actions API executes.
  The confirmation requires a reason and an approver name, then posts
  `/api/v1/runs/{run_id}/actions` with `actor` and `incident_id`. Other
  recommendation types are shown as advisory only.
- `proposal_only` and “no auto-execution” are shown on every incident surface.
  Approvals and rejections are rendered from the action/event audit and include
  who approved or rejected and when.
- The **Trace** tab loads
  `/api/v1/assistant/incidents/{incident_id}/trace` and renders the redacted
  prompt, bounded context, steps/tool calls, budgets (token/cost/wall-clock
  limits), redacted response, and every redaction marker. It builds DOM nodes
  with `textContent` via `domText`/`replaceChildren`; untrusted prompt and
  context JSON is never assigned to `innerHTML`.
- The run `Assistant` tab lists stored incidents with open/trace actions and an
  honest empty state. No incident is executed automatically, and no fake
  diagnosis is rendered when the API is unavailable.
- `tests/benchy/test_benchy_incident_ui.py` covers the API flows (low-confidence
  filtering, approve/reject, audit actor, proposal-only invariant, trace view)
  and static DOM contracts for the controls and safe trace renderer.

### 14.9 Guided-flow capture

The implemented flow was captured on 2026-11-16 from a live `benchy up` on a free
loopback port with a throwaway `BENCHY_HOME`, using real Chromium via Playwright
(Windows host driving the WSL server). The run is the deterministic fixture
(`fixture://demo-harness`, `terminal-bench-lite`, `fixture-model`), not a real
model result.

| Asset | Shows |
|---|---|
| [`images/guided-setup-review.png`](images/guided-setup-review.png) | Step 5 review: repository, benchmark, model, assistant, task rows, budget, and the explicit concurrency provenance (`12 · recommended`). |
| [`images/guided-setup-phases.png`](images/guided-setup-phases.png) | The asynchronous start: server-truth phase list, progress, elapsed time, polling note, and cancel/leave controls. |
| [`images/guided-run.png`](images/guided-run.png) | A completed run: `2/2`, 0 excluded, 0 retries, spend, Guardian “no issues”, system health, and the tab strip. |
| [`images/guided-evidence.png`](images/guided-evidence.png) | The Evidence tab: bundle verified banner, digest, and content-addressed artifact hashes. |
| [`images/guided-setup-flow.gif`](images/guided-setup-flow.gif) | The same sequence as a short walkthrough. |

The capture used `BENCHY_RUNTIME=simulated` and a fresh home so the fixture run
finishes in seconds; the screenshots therefore show `runtime process` while the
report/CLI verification path used Docker separately. Neither the images nor the
run result are retouched, and the docs label the fixture status next to every
image.

