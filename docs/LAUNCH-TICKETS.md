# Benchy launch tickets

Target: **local-first guided evaluation product**. Hosted SaaS, billing, and
multi-tenancy remain out of scope.

## North-star flow

1. Install Benchy with one command.
2. Start it and get a live dashboard URL.
3. Enter a repo URL, benchmark(s), model/provider/API key, and full-vs-subset.
4. Choose an assistant harness: Claude Code, Codex, OpenCode, or built-in.
5. Start the evaluation and watch a digestible live dashboard.
6. Get a reproducible, verifiable result with issues, retries, and evidence.

## Tickets

### T1 — Install, launch, and dashboard access
Status: **merged** (`aed699f`)
Branch: `t1-launch-ux`

- `benchy dashboard [--open] [--json]`
- `benchy up` prints the live dashboard URL and supports `--open`
- `benchy doctor` checks Python, Docker, port, home dir, model setup
- Tests for URL/doctor/up wiring

### T2 — Guided evaluation backend
Status: **merged** (`503c055`)
Branch: `t2-guided-backend`

- `GET /api/v1/setup/options`
- `POST /api/v1/setup/sessions`
- `GET /api/v1/setup/sessions/{id}`, `POST ...:start`
- Repo, benchmarks, full/subset, model/provider/API key, assistant harness
- Secrets never returned; local 0600 storage
- Schema doc for the UI

### T3 — Guided setup UI and live dashboard
Status: **merged** (`3d1d347`)
Branch: `t3-guided-ui` (after T2)

- One guided flow from repo to start
- Assistant harness selection
- Full vs subset
- Live, digestible dashboard: status, progress, trials, cost, exclusions,
  reliability/Guardian, system health, report/evidence links
- Responsive and no dead buttons

### T4 — Dynamic environment setup agent
Status: **merged** (`T4 merge`)
Branch: `t4-setup-agent`

- Repo exploration + benchmark rules + harness rules
- Assistant adapters for Claude Code / Codex / OpenCode / built-in
- Bounded typed tools, no repo/task/verifier writes, no secrets
- Manifest proposal → nine gates → bounded repair → freeze
- Trace and evidence for every step

### T5 — Harness portability and timeouts
Status: **merged** (`T5 merge`)
Branch: `t5-harness-portability`

- Harness overlay/derived image or equivalent cached harness layer
- No trial-time harness dependencies inside task images
- Task-aware trial timeout bounded by run budget, disclosed in events/report
- Regression tests for no-git images, binary artifacts, verifier permissions

### T6 — Monitoring, issues, and resource-aware autoscaling
Status: **merged** (`e7ab2be`)
Branch: `t6-monitoring-autoscale`

- System health: API, worker, Docker, capacity, model endpoints
- Issue center: Guardian signals, retries, exclusions, latency/cost warnings
- Local concurrency from available CPUs/RAM/containers
- Auto-scaling status and controls surfaced in the dashboard

### T7 — Assistant incident copilot
Status: **merged** (`T7 merge`)
Branch: `t7-assistant-copilot`

- Proposal-only diagnosis for a run/trial
- Selected Claude Code / Codex / OpenCode / built-in assistant
- Redacted bounded evidence, allowed repair recommendations
- No automatic execution; human approval through run actions
