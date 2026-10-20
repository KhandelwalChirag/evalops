# evalops — Progress

**Last updated:** 2026-10-20
**Version:** 1.1.0
**Status:** v1 complete for its stated scope. Real Terminal-Bench task validated
end to end. Dashboard added.

---

## 1. What this is

**Trustworthy benchmark ops for coding agents.** evalops is not a benchmark and
not a leaderboard: it is the infrastructure that makes a benchmark run
*reproducible, auditable, and statistically honest*. A customer brings a harness
and a model endpoint; evalops provisions environments, validates the task
before spending tokens, runs trials with bounded retries, verifies in isolation,
and returns a signed evidence bundle plus a report whose exclusions are visible.

Design corpus: [`../benchmark-product-doc/`](../benchmark-product-doc/)
(sections 01–07).

---

## 2. Where we are

| Milestone | State |
|---|---|
| **M0** Product definition (docs 01–07) | ✅ done |
| **M1** Reproducible task | ✅ done — Docker integration + real Terminal-Bench env hashes |
| **M2** Trustworthy run + evidence bundle | ✅ done — bundle verifies; denominator integrity |
| **M3** External paying customer | ⏸ not started (portfolio scope) |
| **M4** Supervised runs + automation audit | ✅ deterministic sentinel + proposal-only LLM; audit from event log |
| **M5** Unit economics | ⏸ not applicable yet (portfolio scope) |
| **M6** v2 (private suites, BYOC, multi-tenant) | ⏸ out of scope for v1 |

**One-line state:** the engine, the trust core, two verification modes, the
dashboard, and the packaging are complete; real-task validation works; the next
engineering step is running a real agent (needs a model API key), not more
scaffolding.

---

## 3. Real Terminal-Bench validation

Task: `wal-recovery-ordering` v2.0.3 (Terminal-Bench 2.x, separate verifier),
cloned from `harbor-framework/terminal-bench`.

**Health gates — all pass:**

```
task health: wal-recovery-ordering — OK
  [ok] reproducible_env: identical tree hashes
  [ok] deterministic_baseline: baseline verdicts: ['FAIL', 'FAIL']
  [ok] gold_passes: 1 run(s), verdicts: ['PASS']
  [ok] empty_fails: untouched environment fails as expected
```

**Oracle run (gold solution through the full artifact pipeline):**

- Gold → verifier → `reward.txt = 1`, structural + performance gates pass,
  **97/97 tests**, 10× determinism.
- A later oracle attempt hit the task's own verifier flake on determinism run
  8/10 (`privilege-dropped worker did not report success`). The platform
  reported `FAIL` with full evidence and **did not retry until it passed**.
  This is documented in [`docs/FINDINGS.md`](../evalops/docs/FINDINGS.md) — it
  is a task-level race in the benchmark's `conftest.py`, not an agent failure.
- A re-run with declared resources (2 CPU / 4 GB) and Harbor's `/solution`
  convention is the current canonical attempt (see "Open items").

**What this proves:** the artifact-mode path works on a real benchmark task:
Dockerfile builds → agent env → gold application → artifact copy-out → fresh
verifier image → reward parsing → evidence bundle. It also proves the platform
refuses to launder flaky measurements.

---

## 4. What is built

| Area | Status | Evidence |
|---|---|---|
| **Verifier isolation (patch mode)** | ✅ | `test_trust.py::test_tampered_tests_are_neutralized_by_isolation` |
| **Artifact isolation (Terminal-Bench)** | ✅ | `test_artifact_mode.py` + real task |
| **Tamper forensics** (modify or delete) | ✅ | `test_trust.py::test_deleted_test_file_counts_as_tampering` |
| **Task health gates** (both modes) | ✅ | `test_trust.py`, `test_artifact_mode.py` |
| **Event-sourced trial state machine** | ✅ | `test_core.py::test_state_machine_transitions` |
| **Bounded retries + taxonomy** | ✅ | `test_run_and_supervisor.py::test_retry_is_bounded_and_disclosed` |
| **Denominator integrity** | ✅ | `test_run_and_supervisor.py::test_task_failing_every_attempt_is_excluded_not_scored` |
| **Evidence store + hash-chained manifests** | ✅ | `test_core.py::test_bundle_detects_manifest_tampering` |
| **Model gateway** (transcripts, cost, caps) | ✅ | `test_gateway.py` |
| **Deterministic sentinel + episodes** | ✅ | `test_run_and_supervisor.py` |
| **Proposal-only LLM supervisor** | ✅ | `test_llm_supervisor.py` |
| **Terminal-Bench 2.x loader** | ✅ | `test_tb_loader.py` + real task |
| **Patch + artifact verification modes** | ✅ | both test suites |
| **Reports: Markdown / JSON / HTML** | ✅ | `test_report.py` |
| **Dashboard: static site + local server** | ✅ | `test_site.py` |
| **CLI** | ✅ | `demo, health, run, tb-health, tb-run, site, serve, verify, report` |
| **Packaging** | ✅ | v1.1.0, MIT, changelog, docs, CI |

---

## 5. Trust guarantees (each has a failing test if broken)

1. The agent workspace cannot influence a patch-mode verdict.
2. Modified **or deleted** protected files are detected; the verdict is unaffected.
3. Artifact-mode verdicts are computed in a fresh verifier image; only declared
   paths cross the boundary.
4. Broken tasks are caught before tokens are spent.
5. Infrastructure failures are never counted as model failures.
6. Retries are bounded, classified, and disclosed.
7. Evidence is tamper-evident (content hashes + manifest digest).
8. The supervisor has no verb that can mutate tasks, tests, or verifiers.
9. Run identities are immutable (duplicate `run_id` refused).
10. Environment fingerprints are canonical (content hashes, not image IDs).

Full mapping: [`docs/TRUST.md`](../evalops/docs/TRUST.md).

---

## 6. Dashboard — view everything

The dashboard is generated from runs and served locally. Zero dependencies.

```bash
# Build a static site from all runs
uv run python -m evalops site --runs runs --out site

# Build and serve it (opens the browser)
uv run python -m evalops serve --runs runs --port 8000 --open
```

Pages:

- `site/index.html` — aggregate KPIs + filterable run table.
- `site/runs/<run>/index.html` — score, per-task table, trials with verdicts and
  evidence links, exclusions with reasons, integrity signals, automation audit,
  reproducibility block, artifact explorer, configuration.
- `site/runs/<run>/events.html` — the full event log (source of truth).
- `site/runs/<run>/artifact-<sha>.html` — rendered evidence (patch, verifier
  output, CTRF logs, tamper list), escaped and downloadable via `raw/`.
- `site/runs/<run>/report.md`, `manifest.json`, `source-report.html` — originals.
- `site/site.json` — machine-readable index.

`evalops demo` now generates the dashboard automatically at
`runs-demo/site/index.html`.

---

## 7. Commands

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"

uv run python -m evalops demo                       # offline full pipeline + dashboard
uv run python -m evalops site --runs runs --out site
uv run python -m evalops serve --runs runs --port 8000 --open
uv run python -m evalops health --task TASK.json --gold GOLD.json
uv run python -m evalops run --task TASK.json --provider docker --model MODEL --base-url URL
uv run python -m evalops tb-health --task-dir DIR   # Terminal-Bench health gates
uv run python -m evalops tb-run --task-dir DIR --harness oracle
uv run python -m evalops verify BUNDLE_DIR
uv run python -m evalops report --run RUN_DIR
uv run pytest -q
```

---

## 8. Tests

- **85 offline tests** (+ **3 Docker integration tests**, auto-skipped without a
  daemon).
- Real Docker validation: basic ops, tree-hash reproducibility, git
  diff/apply roundtrip in a fresh container, garbage-patch rejection.
- Real Terminal-Bench validation: health gates + artifact verification.

Latest run: `85 passed` offline; Docker suite passed in the previous session
(3/3) and is re-run when Docker is available.

---

## 9. Repository map

```
evalops/
  evalops/
    core/        models · events · hashing · recipes · evidence · secrets · taxonomy
    exec/        sandbox/provider contracts · fake (in-memory) · docker
    adapters/    harness contract · mini-swe-agent · oracle (validation) · fake
    gateway/     OpenAI-compatible logging proxy · pricing · usage
    health/      task health gates (patch + artifact modes)
    orchestrator/trial state machine · patch verifier · artifact verifier · run
    supervisor/  capability lattice · digest · sentinel · episodes · LLM (proposal-only)
    report/      summary · audit · markdown/json/html
    site/        static dashboard generator + server
    tasks/       local JSON · demo fixture · Terminal-Bench loader
    cli.py
  tests/         85 offline + 3 Docker
  docs/          TRUST.md · ARCHITECTURE.md · LIMITS.md · FINDINGS.md
  README.md · CHANGELOG.md · LICENSE · progress.md
```

Design docs live in `../benchmark-product-doc/`.

---

## 10. Decisions locked (condensed)

- Public benchmarks first; private suites later.
- Customer-hosted OpenAI-compatible endpoints; no GPU capex.
- Prepaid credits are the billing model (not implemented; portfolio scope).
- Execution via rented provider sandboxes behind an abstraction.
- Public claims: **reproducible + statistically paired**, never "ground truth."
- Gold never ships to the agent; it lives at `/solution` (Harbor convention) or
  in the secret store (patch mode).
- Agents propose; deterministic gates dispose; no verb can mutate measurement.
- Task health is sampled before runs; retry-until-green is forbidden.
- CLI-first; dashboard is static-first; no web app/multi-tenancy in v1.

---

## 11. Open items / next steps

1. **Re-run the canonical oracle run** with resources + `/solution`
   (`tb-oracle-wal-2`) once the current background pass completes; update this
   file with the result.
2. **Real agent run**: `tb-run --harness mini-swe-agent --base-url ... --model
   ...` needs an API key. This is the remaining unvalidated adapter.
3. **Second benchmark task** to prove the loader generalizes (candidates:
   `html-js-filter`, `session-window-debug`).
4. **Private suites**: local JSON tasks already work; a suite manifest and
   multi-tenant secret isolation are the next product layer.
5. **Provider adapters**: Modal/E2B/Daytona behind the existing contract.
6. **Dashboard polish**: optional GitHub Pages publishing of a demo site.
7. **Known limits**: single-container tasks only; shared-verifier TB tasks
   rejected; mid-trial resume absent. See `docs/LIMITS.md`.

---

## 12. Timeline

| Date | Milestone |
|---|---|
| 2026-10-10 | Domain research; competitor overview |
| 2026-10-11 | Product definition; architecture (D1–D9); supervision design; Spike D spec |
| 2026-10-16 | Phase 1–4 core implemented; 56 tests; Docker provider validated |
| 2026-10-20 | Artifact verification + Terminal-Bench loader; real task validated; HTML reports; LLM supervisor; dashboard; v1.1.0 |

---

## 13. How to resume

1. Start Docker Desktop and enable WSL integration.
2. `cd evalops && uv run pytest -q` (expect 85 offline + 3 Docker).
3. `uv run python -m evalops demo` then
   `uv run python -m evalops serve --runs runs-demo/runs --open`.
4. For a real benchmark:
   `uv run python -m evalops tb-health --task-dir /path/to/terminal-bench/tasks/<task>`
   then `tb-run --harness oracle` (validation) or `--harness mini-swe-agent`
   with a model endpoint.
5. Read `docs/LIMITS.md` before making claims; read `docs/TRUST.md` for what is
   actually enforced.
