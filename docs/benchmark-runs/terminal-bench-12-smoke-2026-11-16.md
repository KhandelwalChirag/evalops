# Real Terminal-Bench run — `terminal-bench-12-smoke` (OSS-004)

**Date:** 2026-11-16 · **Branch:** `oss/004` (base `6a397c0`) · **Runtime:** Docker
29.7.2 · **Harness:** mini-swe-agent 2.4.6 · **Model:** NVIDIA NIM
`nvidia/nemotron-3-ultra-550b-a55b` · **Per-trial bound:** 1,800 s · **Run
wall-clock bound:** 2,400 s · **Concurrency:** 1 · **Retries:** 1 infra
(retries disabled for verifier) · **Verifier repeats:** 2.

This is a real-agent run, not a fixture. Every reported trial called the model
through the per-trial gateway, ran the task's own verifier in a separate
container, and produced an evidence bundle that `benchy verify` accepts.

## What was measured

- **Benchmark:** `terminal-bench-12-smoke`, version `2026.11.15-oss-005`,
  `bmkv_2550c63a5402`, digest
  `d718e09a6c590fd0271e91468900d3c74080e5beac6d3b785d8503c3bf9ee370`.
  The 12 tasks are the OSS-005 healthy set: the six original healthy tasks plus
  the five triaged fixes and `session-window-debug` as the replacement for
  `payments-pipeline-fix`. Health provenance:
  [`docs/benchmark-provenance/terminal-bench-12-smoke.json`](../benchmark-provenance/terminal-bench-12-smoke.json).
- **Harness:** mini-swe-agent `2.4.6`, source pin
  `a83fcae82d2a08f0ee0c688f9d137b3566c097f8`, installed from the exact PyPI
  release plus `mcp` in a derived image. The manifest reuses the OSS-006 live
  matrix cell `mini-swe-agent-no-git` (run `run_228c93ee5d3435fc`, verified
  bundle `0ff8d634…`), with `max_steps = 80` and a 900 s manifest timeout. The
  run override supplied the 1,800 s trial bound.
- **Model:** `nvidia/nemotron-3-ultra-550b-a55b` on the NVIDIA NIM free
  developer endpoint. The endpoint is recorded as known free ($0.00 per 1M
  input/output tokens); every measured call is `KNOWN_FREE`, not an unknown
  price rendered as zero.
- **Images:** one derived harness image per benchmark base image; the executor
  records the `benchy-harness-*` tag and `harness.preinstalled` event for each
  trial. The agent images are the task's own Terminal-Bench images.

## Cells attempted

The ticket allows bounded batches when the full set would exceed the wall-clock
budget. Each row is one run; the per-run bounds are listed above.

| # | task | run | outcome | verifier | calls | prompt / completion tokens | agent+verifier time | bundle |
|---:|---|---|---|---|---:|---:|---:|---|
| 1 | `session-window-debug` | `run_b98f38a3a709c1f8` | **FAIL** (`MODEL_FAIL`) | 0/2 repeats, 5/9 tests | 42 | 1,311,326 / 46,742 | 1,005 s | `377a8a6e…` |
| 2 | `embedding-drift-monitor` | `run_d0ddffb2d1030554` | **FAIL** (`MODEL_FAIL`) | 0/2 repeats, reward 0.0 | 50 | 1,200,718 / 21,839 | 885 s | `7aee463d…` |
| 3 | `session-window-debug` (second sample) | `run_198dc4d9da52d8ea` | **FAIL** (`MODEL_FAIL`) | 0/2 repeats, 5/9 tests | 50 | 1,731,443 / 51,344 | 947 s | `70d53dbc…` |
| 4 | `risk-scorer-replay` | `run_fe02d10351d0051c` | **FAIL** (`MODEL_FAIL`) | 0/2 repeats, 2/5 criteria | 80 | 947,582 / 20,949 | 640 s | `c1038c77…` |
| 5 | `cargo-flight-dispatch` | `run_99c79854852c41e1` | **FAIL** (`MODEL_FAIL`) | 0/2 repeats, 26/40 tests | 23 | 457,357 / 24,220 | 1,154 s | `5fa9a14b…` |
| — | `photonic-waveguide-routing` | `run_4c4f024265f3bb0f` | **not scored** | attempt 1 timed out at 1,800 s; attempt 2 cancelled by the 2,400 s guard | 17 | 0 / 0 (excluded) | 2,050 s | `f7ba162f…` (verified) |

The two `session-window-debug` rows are two independent trials of the same task,
not a retry of a failed trial. Both were scored; neither is excluded. Both fail
the same four verifier tests (`test_unfired_session_not_reclaimed`,
`test_merge_retracts_fired_session`, `test_merged_session_not_force_gc`,
`test_idle_source_does_not_block_watermark`). The other five tests pass in both.
That is a real, reproducible model failure, not a harness or verifier fault.

`embedding-drift-monitor`'s verifier reports only `reward: 0.0`; the task does
not expose per-test results. The run is still scored (0/2 verifier repeats,
`MODEL_FAIL`, not excluded).

### Coverage against the 12-task set

| task | this run | note |
|---|---|---|
| `cargo-flight-dispatch` | scored FAIL | 26/40 tests |
| `embedding-drift-monitor` | scored FAIL | reward 0.0 |
| `risk-scorer-replay` | scored FAIL | 2/5 criteria, 80/80 steps |
| `session-window-debug` | scored FAIL ×2 | 5/9 tests in both samples |
| `photonic-waveguide-routing` | attempted, not scored | 1,800 s agent timeout; local checker was still failing |
| `interleaved-vigenere` | not run | remaining cells not attempted after the model-quality blocker |
| `music-harmony` | not run | same |
| `production-planning` | not run | same |
| `layout-config-recreation2` | not run | same |
| `pretrain-shard-corruption` | not run | same |
| `vf2-speedup-networkx` | not run | same |
| `vpp-loss-divergence` | not run | same |

The 12-task set was not completed. Each batch was bounded at 2,400 s wall clock
and 1,800 s per trial. Four distinct tasks produced five scored trials; one was
attempted and timed out. The rest were stopped rather than relabeled: with a 0%
pass rate and ~15–20 minutes per free-model trial, the remaining cells could
not be measured inside a defensible wall-clock budget.

## Exclusions, retries, and development failures

The five **scored** rows above have **0 infrastructure exclusions**. Earlier
attempts during implementation were excluded for the reasons below; they are
kept here because they are part of the honest record. Every bundle that was
produced verifies.

| run / attempt | status | reason | disposition |
|---|---|---|---|
| `run_b6f8ec6aa5db7156` | `INFRA_MODEL` excluded | OpenRouter `anthropic/claude-sonnet-5.5` returned 402: the account has `total_credits: 0`; the request asked for 2,000,000 output tokens. 0 model calls completed. | Development canary; not counted. Led to finding 21 (run budget as request size) and finding 23 (credits vs entitlement). |
| `run_071a26f92c572085` | `INFRA_MODEL` excluded | After the endpoint moved to NIM, the gateway still sent `max_tokens: 2000000`; NIM answered 400 on all four calls. | Development canary; not counted. |
| `run_fc087fee580a87b9` | `POLICY_BLOCKED` excluded | First attempt hit the 900 s trial timeout after 27 calls; attempt 2 was cancelled deliberately when the 1,200 s run guard left too little time to finish. Bundle `1590e862…` verifies. | Development canary; not counted. The per-trial bound was raised to 1,800 s for the measured rows. |
| `run_60a71d48d378f280` | `INFRA_ENV` excluded | Derived image build failed: `Cannot uninstall numpy 1.26.4, RECORD file not found` (Debian-managed numpy). | Fixed by installing the harness into `/opt/benchy-harness` and launching through a `PYTHONPATH`-free wrapper; finding 22. |
| `run_1590f05d7a3b5b64` | `INFRA_ENV` excluded | The first prefix-isolation install command used a multi-line heredoc; the generated Dockerfile was invalid (`unknown instruction: );`). | Fixed by making the install command single-line; portability tests updated. |
| `run_14b41060145831aa` | cancelled | OpenRouter free `cohere/north-mini-code:free` returned HTTP 200 with empty bodies and 0 completion tokens; the harness repeated tool calls. | Abandoned before a verdict; not counted. |
| `run_4c4f024265f3bb0f` | `POLICY_BLOCKED` excluded | `photonic-waveguide-routing` attempt 1 hit the 1,800 s agent timeout after 17 calls; attempt 2 was cancelled because the 2,400 s run guard could not complete it. Bundle `f7ba162f…` verifies. | Development attempt; not counted. The task exposes a local checker and was still iterating, but the free model's latency made the bound too short. |
| `run_60a7…`, `run_1590…`, `run_b6f8…`, `run_071a…`, `run_fc08…` | — | All excluded runs had a `retries.max_infra` of 0 or 1 and are listed here with their reason; no exclusion was silently retried until green. | — |

The 1,800 s bound is the *agent* budget; the verifier keeps its own task
timeout. The planner's wall-clock and per-trial bounds are recorded in each
report's `timeouts` block.

## Cost and tokens

All measured calls used the NIM free tier (`KNOWN_FREE`), so the evaluated
agent cost is **$0.00 (known free)**. Token counts are real and are recorded per
trial and in the bundle transcript. No paid API call is included in the
measurements. The OpenRouter probes used to select a model were sub-cent and
are not part of any run's ledger.

## Evidence

Every measured bundle was independently verified with the offline verifier:

```bash
python -m benchy verify /tmp/opencode/oss-004/batch-canary/runs/run_b98f38a3a709c1f8/bundle
# OK … artifacts checked: 24
python -m benchy verify /tmp/opencode/oss-004/batch-b1-embedding-r3/runs/run_d0ddffb2d1030554/bundle
# OK … artifacts checked: 32
python -m benchy verify /tmp/opencode/oss-004/batch-b3-session-retry/runs/run_198dc4d9da52d8ea/bundle
# OK … artifacts checked: 15
python -m benchy verify /tmp/opencode/oss-004/batch-b5-risk/runs/run_fe02d10351d0051c/bundle
# OK … artifacts checked: 26
python -m benchy verify /tmp/opencode/oss-004/batch-b6-cargo/runs/run_99c79854852c41e1/bundle
# OK … artifacts checked: 14
```

Each bundle contains the run report, the per-trial gateway transcript, the
agent log, the collected artifacts, and the verifier output. The report's
`evidence.verify` event is `{"ok": true}`; `benchy verify` re-checks the
manifest digest and every artifact hash.

## Tests

- Focused slice: `tests/benchy/test_benchy_gateway.py`,
  `test_benchy_planner.py`, `test_benchy_cost.py`,
  `test_benchy_harness_portability.py`, `test_benchy_harness_matrix.py`,
  `test_benchy_execution.py` → **63 passed**.
- Broader slice (e2e, evidence, worker): **20 passed**.
- Full suite excluding `test_benchy_dependencies.py`: **758 passed, 2 skipped,
  1 failed**. The one failure is
  `test_benchy_recovery.py::test_cli_preempt_with_live_worker_checkpoints_and_requeues`,
  which passed on rerun and is a pre-existing timing race.
- `test_benchy_dependencies.py` fails on the base commit as well:
  `playwright` is a direct dependency but is absent from `uv.lock`. It is an
  environment/lockfile finding, not a change in this ticket.

## Result and blocker

The model produced real, scored failures, not exclusions. The measured rows
have a 0% pass rate; the remaining cells were not run in the time budget.
The blocker is model quality on the free NIM endpoint. `session-window-debug`
fails the same four semantic tests in two independent samples; `risk-scorer-replay`
passes 2/5 verifier criteria after 80 model steps; `embedding-drift-monitor`
scores reward 0.0; `cargo-flight-dispatch` passes 26/40 tests.
`photonic-waveguide-routing` did not finish within its 1,800 s agent bound and
is not counted as a scored trial. The harness, gateway,
derived image, verifier, and evidence path are working; these are model
failures (and one latency bound), and they are reported as such.

This report does **not** claim a real PASS. If no PASS is achieved, the ticket's
acceptance criterion is unmet and the reason is the measured model failure
above, not a relabelled fixture. See
[`docs/FINDINGS.md`](../FINDINGS.md) findings 21–24 for the integration bugs
found while getting the run this far.

## Re-run

```bash
# State (benchmark rows + health + harness + endpoint)
export BENCHY_HOME=/tmp/opencode/oss-004
# .env supplies NVIDIA_NIM_API_KEY / NVIDIA_NIM_BASE_URL without printing it.

# One bounded real trial (the exact shape used above)
python /tmp/opencode/oss-004/run_batch.py b3-session-retry session-window-debug \
  --max-wall 2400 --trial-timeout 1800

# Verify the bundle
python -m benchy verify \
  /tmp/opencode/oss-004/batch-b3-session-retry/runs/run_198dc4d9da52d8ea/bundle
```
