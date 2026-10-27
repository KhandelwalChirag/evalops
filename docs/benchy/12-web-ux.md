# 12 — Web UX

**Status:** baseline for v1
**Owner:** product/design
**Depends on:** [11-api-spec.md](11-api-spec.md)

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
