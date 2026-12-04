# Documentation command verification

**Date:** 2026-11-16
**Base commit:** `6a397c0` (branch `oss/019`)
**Host:** WSL2 (`5.15.167.4-microsoft-standard-WSL2`), Python 3.12.15, Docker
29.7.2, Benchy 2.0.0
**Method:** every command below was run in this worktree with a throwaway
`BENCHY_HOME` under `/tmp/opencode/oss-019/`, a free loopback port, and no
changes to the default home. Logs are retained under `/tmp/opencode/oss-019/`.

The goal is not “the command exits 0 somewhere”. Each row records what was
executed and the observed result, including an environmental failure that was
then corrected.

## 1. Install and first run

| Command | Result | Evidence |
|---|---|---|
| `BENCHY_INSTALL_DRY_RUN=1 bash install.sh` | Exit `0`; detected `Platform: wsl`; selected this checkout; printed `Would run: uv tool install …`, `benchy doctor`, `benchy dashboard`, `benchy up --open`; wrote nothing. | `verify-install-real.log` (dry-run section) |
| Real `bash install.sh` with `HOME`, `UV_TOOL_DIR`, `UV_CACHE_DIR`, `BENCHY_INSTALL_DIR` under `/tmp` | Exit `0`; installed `evalops==2.0.0` and executables `benchy`, `evalops`; printed the doctor/up hand-off. | `verify-install-real.log` |
| Installed entry point `…/.local/bin/benchy --version` | `benchy 2.0.0` | command output |
| `benchy doctor --home <tmp> --json` | Exit `1`: all checks passed except `dashboard_port`, which correctly reported 127.0.0.1:8787 in use by another process. Re-run with `BENCHY_PORT=8800` → exit `0`, `"ok": true`. | `verify-core.log`, `verify-doctor-8800.log` |
| `benchy dashboard --home <tmp> --json` | Exit `0`; `{"url":"http://127.0.0.1:8787/","source":"bind","public_url":false}`. | `verify-core.log` |
| `benchy init --home <tmp> --json` | Exit `0`; created SQLite state, fixture endpoint, two benchmark versions. | `verify-core.log` |
| `benchy up --home <tmp> --port 8800` | Served `/api/v1/health` with HTTP `200`; runtime `docker`, dashboard URL printed before serving. | `up-8800.log` |
| `benchy health --url http://127.0.0.1:8800 --json` | Exit `0`; `"status": "ok"`, `"runtime": "docker"`, worker running. | `verify-api-cli.log` |
| `benchy settings --url … --json` | Exit `0`; home/db/runtime/key-store/security/retention settings returned. | `verify-api-cli.log` |

The port failure is not a documentation error: `doctor` is supposed to fail on a
busy required port, and the docs tell the reader to choose another port.

## 2. Acceptance demo and offline verification

| Command | Result | Evidence |
|---|---|---|
| `benchy demo --home <tmp>` | Exit `0`; `COMPLETED`; runtime `docker`; **2/2 scored, 0 excluded**; cost `$0.0002`, 0 unknown-price; planted OOM recorded as `RESTART_TRIAL` and retried successfully; bundle path printed. | `verify-demo.log` |
| `benchy verify <demo bundle> --json` | Exit `0`; `"ok": true`, `artifacts_checked: 18`, no errors. | `verify-verify-clean.log` |
| `benchy verify website/demo/bundle --json` | Exit `0`; `"ok": true`, `artifacts_checked: 18`, digest `ce56a532…`; unsigned bundle warning only. | command output |
| `benchy verify docs/example-run/cargo-flight-dispatch-canary --json` | Exit `0`; `"ok": true`, `artifacts_checked: 14`, digest `1d173d81…`; unsigned warning only. | command output |

> **2026-12-04 refresh.** The reproduce line was updated inside the committed
> bundles' renders (`report.md`, `report.html`) and in `reproduce.txt` to carry
> the replayable `--model` / `--trials` command (the generator emits it since the
> reproduce-command fix). In both bundles `report.json`, `events.jsonl` and every
> non-report artifact blob are byte-identical to the previous revision; the two
> `kind: "report"` blobs were replaced because the reproduce line is rendered
> into them, and the manifests were re-sealed. `verification.json.verified_at`
> still records each bundle's original creation time; only `bundle_digest` was
> refreshed. Re-verified on 2026-12-04: both bundles `ok: true` with 18 / 14
> artifacts and digests `562463ff…` / `113f341b…`. The digests in the table above
> are the 2026-11-16 values.

## 3. Guided setup API (asynchronous)

Run against a live API with a temp home. The HTTP status is part of the result.

| Command | Result | Evidence |
|---|---|---|
| `GET /api/v1/setup/options` | `200`; capacity reported Docker reachable, recommendation 12, provenance `recommended`; assistant ids `claude-code`, `codex`, `opencode`, `builtin`; both fixture benchmark versions listed. | `verify-setup-api.log` |
| `POST /api/v1/setup/sessions` with `concurrency: 2` | `201`; session `draft`; concurrency resolved as `explicit`, warning that 2 is below the local recommendation 12; selected tasks `add-two-numbers`, `write-greeting`. | `verify-setup-api.log` |
| `POST /api/v1/setup/sessions/<id>:start` | `202`; `status: starting`; durable job `queued`, attempts `0/2`, `phases: []`. | `verify-setup-api.log` |
| `GET /api/v1/setup/sessions/<id>` poll | Phase advanced `gates` (1–6 polls) → `started` with `run_id` on poll 7. No HTTP timeout; phase is server truth. | `verify-setup-api.log` |
| `POST /api/v1/assistant/incidents` with `assistant_harness: deterministic` | `201`; `status: FALLBACK`, `proposal_only: true`, `executed_actions: []`; diagnosis labelled deterministic fallback; recommendation `ESCALATE`. | `verify-incident.log` |
| `POST /api/v1/assistant/incidents/<id>:reject` | `200`; `decision: REJECTED`, `proposal_only: true`, `executed_actions: []`; actor and reason recorded. | `verify-incident.log` |
| `GET /api/v1/assistant/incidents/<id>` | `200`; rejection present under `rejections`; incident unchanged. | `verify-incident.log` |
| `GET /api/v1/assistant/incidents/<id>/trace` | `200`; redacted trace with redaction markers and budget metadata. | `verify-incident.log` |

`PATCH /setup/sessions/{id}` (review-time concurrency) and `:cancel` / `:retry`
are covered by `tests/benchy/test_benchy_setup_async.py` and the setup API
contract tests; they were not replayed by hand in this run. The UI cancel/retry
controls were exercised visually in the browser capture.

## 4. Run commands and strict gate

| Command | Result | Evidence |
|---|---|---|
| `benchy run preflight --benchmark bmkv_… --model fixture-model --json` | Exit `0`; full/subset estimates, budget fit, confidence, and disclaimer returned. | `verify-preflight.json` |
| `benchy run start --harness harn_… --benchmark bmkv_… --tasks add-two-numbers --model fixture-model --trials 1 --repeats 2 --wait --verify --json` | Exit `0`; trial reached `VERDICT`, `verdict=PASS class=NONE`; run `COMPLETED`; embedded `verify.ok: true`, 10 artifacts. | `verify-run-start.json` |
| `benchy run list --url … --json` | Exit `0`; run items include status, benchmark, bundle digest. | `verify-api-cli.log` |
| `benchy run show <run_id> --url … --json` | Exit `0`; full run projection. | `verify-api-cli.log` |
| `benchy run report <run_id> --format md --url …` | Exit `0`; Markdown report with score, security posture, cost, repeats. | `verify-api-cli.log` |
| `benchy run watch <run_id> --url …` | Exit `0`; printed the persisted report for the completed run and exited without hanging. | command output |
| `benchy run verify <run_id> --url … --json` | Exit `0`; `ok: true`, 18 artifacts for the demo run. | `verify-api-cli.log` |
| `benchy ci <run_id> --url … --json` | Exit `0`; `"ok": true` for the clean demo run. | `verify-api-cli.log` |
| `benchy harness list --url … --json` | Exit `0`; frozen fixture manifest with gate report. | `verify-api-cli.log` |
| `benchy benchmarks list --url … --json` | Exit `0`; `swe-lite` and `terminal-bench-lite` versions. | `verify-api-cli.log` |
| `benchy models list --url … --json` | Exit `0`; fixture endpoint/model with `cost_status: KNOWN`. | `verify-api-cli.log` |
| `benchy agents list --url … --json` | Exit `0`; onboarding agent run with `SUCCEEDED`. | `verify-api-cli.log` |

## 5. Cleanup

| Command | Result | Evidence |
|---|---|---|
| `benchy clean --dry-run --home <demo home> --json` | Exit `0`; plan returned; running containers kept; verified bundle kept; `would_delete: 0`. | `verify-verify-clean.log` |
| `benchy clean --runs --older-than 7d --keep-last 0 --dry-run --home <demo home>` | Exit `0`; `runs 0 would delete, 0 B`; verified bundle protected; never-delete list printed. | command output |
| `benchy clean --yes --home <empty home>` | Exit `0`; nothing to delete; never-delete contract printed. | command output |

A destructive sweep of a home containing a verified run was intentionally not
performed: the contract says it is retained, and the dry-run proves the plan.

## 6. Browser capture of the guided flow

The captured images are real Chromium screenshots, not mockups:

- Server: `benchy up` on `127.0.0.1:8799`, temp `BENCHY_HOME`, fixture repo,
  deterministic fixture model, process/simulated runtime.
- Browser: **Chrome for Testing 159.0.8154.6** driven by **Playwright 1.65.1**
  on the Windows host against the WSL server.
- Flow: `#/setup` → repository → benchmark → model → assistant → review →
  Start → async “Setting up” phases → completed run → Evidence.
- Page errors: `[]`. Run: `run_48f4f02790ef6175`, `COMPLETED`, `2/2`, 0
  excluded, `evidence verified`, 15-artifact bundle.
- Artifacts: `docs/benchy/images/guided-setup-review.png`,
  `guided-setup-phases.png`, `guided-run.png`, `guided-evidence.png`, and
  `guided-setup-flow.gif`.

Linux-native Playwright could not launch in this workspace: its bundled Node
driver needs `libatomic.so.1`, which is absent. The Windows Chromium capture is
the workaround and is labelled as such; the CI browser gate remains the
authoritative Linux Playwright run.

## 7. Documentation and repository checks

| Check | Result |
|---|---|
| Relative Markdown links in the new docs | Resolved (checked by `tests/benchy/test_oss_docs_contract.py`). |
| Image references in README/QUICKSTART/12-web-ux | Files exist (same test). |
| Documented `benchy <subcommand>` names | Match the CLI dispatcher (same test). |
| Example bundle verification | `ok: true`, 14 artifacts (same test). |
| Website internal links | No new broken links; `website/404.html` uses root-absolute routes by design. |
| `tests/benchy/test_oss_docs_contract.py` | Passing; see the OSS-019 report for the full-suite result. |

## 8. Honest gaps in this verification

1. **macOS was not run here.** CI’s install matrix covers macOS × 3.11/3.12/3.13;
   this record is WSL2/Linux only.
2. **Linux-native Playwright/browser E2E was not run** because of the missing
   `libatomic.so.1`; a real Chromium capture was performed via the Windows host.
3. **Real-provider commands were not re-run.** The real canary bundle is
   verified offline; no new provider spend occurred for OSS-019.
4. **Assistant approval execution was not replayed by hand.** Incident creation,
   rejection, and trace were exercised; the approval path is covered by
   `tests/benchy/test_benchy_incident_ui.py`.
5. **Recovery was not crash-tested by hand in this run.** The runbook and
   recovery tests are the evidence; no new crash was injected for docs.
6. **A full 12-task real run was not performed.** The documented status is the
   triage result plus the single-task canary, not a new 12-task claim.
7. **`install.sh` was verified with `uv` only.** `pipx` and the private-venv
   fallback are exercised by tests/dry runs, not by installing three separate
   toolchains here.
8. **The verification table covers the newcomer path and the commands the docs
   changed.** Pause/resume/cancel/retry, live model probes, benchmark
   registration/health jobs, `handoff`, provider/node/autoscale commands, and
   destructive recovery paths were not replayed by hand; they are covered by
   the existing suites (`test_benchy_cli.py`, `test_benchy_recovery.py`,
   `test_benchy_benchmark_jobs.py`, `test_benchy_handoff.py`). The docs-contract
   test only proves the subcommands exist, not that every pre-existing command
   was executed here.
