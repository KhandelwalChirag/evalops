# Changelog

All notable changes to this project are documented here.

## 1.1.0 — 2026-10-20

Dashboard, real-task fidelity, and the first Terminal-Bench validation.

### Dashboard
- `evalops site` — dependency-free static dashboard generated from runs:
  aggregate KPIs, filterable run table, per-run score with denominator
  integrity, trial/verdict detail, exclusions, integrity signals, automation
  audit, full event log, and every evidence artifact (rendered + raw download).
- `evalops serve` — builds and serves the dashboard locally.
- `evalops demo` now generates the dashboard automatically.

### Real-task fidelity
- Declared `cpus` / `memory_mb` from Terminal-Bench `[environment]` are applied
  to agent and verifier containers.
- Gold solutions use Harbor's `/solution` mount convention (outside artifact
  trees); regression test added.
- `tb-health` samples gold twice by default to surface flaky tasks early.
- `docs/FINDINGS.md` — six findings from the first real benchmark run.

### Documentation
- `progress.md` — central project status.
- README/architecture/limits updated; version 1.1.0.

### Tests
- 85 offline tests plus 3 Docker integration tests.

## 1.0.0 — 2026-10-20

First complete release: a trustworthy benchmark-ops engine for coding agents.

### Trust core
- Verifier isolation for patch-mode tasks: fresh sandbox, agent patch applied,
  gold test files restored *after* the patch, verdict computed there.
- Tamper forensics: modified **or deleted** protected files are detected and
  reported; the verdict is unaffected because restore happens regardless.
- Task health gates before any agent tokens are spent: reproducible
  environment (canonical tree hash), deterministic baseline, gold passes
  (flakiness sampled), untouched environment fails.
- Content-addressed evidence store with hash-chained run manifests and signed,
  portable bundles (`evalops verify` recomputes everything).

### Execution
- Execution-provider abstraction with two implementations:
  - `fake` — in-memory, faithful pipeline double for tests and the demo.
  - `docker` — real containers, git baseline, image builds from Dockerfiles,
    artifact copy-out/in, best-effort git with loud failures.
- Artifact verification mode for Terminal-Bench/Harbor tasks (separate
  verifier): declared artifacts copied into a fresh verifier image, `test.sh`
  run, `/logs/verifier/reward.txt` parsed.
- Terminal-Bench 2.x loader: `task.toml`, `environment/`, `tests/`, `solution/`;
  content-addressed image tags; shared-verifier tasks rejected explicitly.

### Orchestration
- Event-sourced trial state machine with legal-transition enforcement.
- Bounded, disclosed retries; rules-first failure taxonomy; exclusions always
  reported with a reason (denominator integrity).
- Budget kill-switch, task quarantine, and deterministic supervision with a
  typed capability lattice (no verb exists for mutating tasks or verifiers).
- Heartbeat digests and episode records; automation audit generated from the
  event log, not agent self-report.
- Proposal-only LLM supervisor: diagnosis suggestions (`ESCALATE`,
  `PROPOSE_RECIPE_PATCH`) validated against the capability lattice; forbidden
  verbs dropped; fails safe to no proposals when the model is unavailable.

### Surfaces
- CLI: `demo`, `health`, `run`, `tb-health`, `tb-run`, `verify`, `report`.
- Markdown, JSON, and self-contained HTML reports.
- OpenAI-compatible logging gateway (transcripts, usage, cost attribution,
  unknown-price flagging) for real harness runs.

### Packaging
- Python 3.11+ (3.12 recommended), zero runtime dependencies, uv-managed env.
- 80 offline tests plus 3 Docker integration tests (skipped without a daemon).
- Real Terminal-Bench task validated (`wal-recovery-ordering` v2.0.3): health
  gates + gold artifact verification (`reward=1`, 97/97 tests). Verifier
  flakiness in the task was surfaced, not retried away.

## 0.1.0 — 2026-10-16

- Phase 1–4 core: execution abstraction, verifier isolation, health gates,
  evidence store, gateway, orchestration, supervisor, CLI, 59 tests.
