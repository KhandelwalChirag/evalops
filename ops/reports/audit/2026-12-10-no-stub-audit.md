# No-stub audit — the measurement path

**Date:** 2026-12-10 19:15 IST · **Auditor:** chief · **Tree:** `origin/master` `a6b1e1a`
**Trigger:** human follow-up 2026-12-10 ~19:00 IST, reproduced at the top of card
`t_ec0985d2`: *"we are doing runs with nvidia nim api in real benchmarks with real
models and real environments right? i want no stub implementation at all."*
**Status:** audit complete. Four gaps carded (three disclosure/labelling, one
probe that measures wrong), one record inconsistency routed to an existing card.
No silent stub was found in the **model → sandbox → verifier → evidence** chain;
one live real-model run was executed during the audit to prove it.

This is not a status digest. Every row below was read out of the code on
`origin/master` or out of the live store, and the checks are re-runnable from the
commands quoted.

## Method

- The human checkout is 4 commits behind (`HEAD` `3e46e21`, `origin/master`
  `a6b1e1a`). Every file cited here was compared first —
  `git diff --stat HEAD origin/master -- <paths>` was empty, so line numbers are
  master's, not a stale copy's.
- Store: `/home/devstop/.benchy/benchy.db` (`BENCHY_HOME`), read directly:
  55 runs, 89 trials.
- Evidence re-verified offline, not just observed:
  `benchy verify --home /home/devstop/.benchy /home/devstop/.benchy/runs/run_1f649a948db4d698/bundle`
  → `ok: true`, 18 artifacts, no errors, `signature.status: unsigned` (honest label).
- Container record read from `sandbox_groups`, which stores the per-group
  enforcement string the executor recorded at creation time.

## The chain, end to end

| # | path | verdict | evidence (this audit) | card |
|---|---|---|---|---|
| 1 | Provider → model calls (`benchy/gateway.py`) | **real** | 30 of 55 runs carry provider `nvidia-nim` (`https://integrate.api.nvidia.com/v1`, `env://NVIDIA_NIM_API_KEY`). `run_1f649a948db4d698`: 10 `gateway.call` events (5 per trial × 2 trials), **every status 200**, 12 696 prompt / 927 completion tokens run-wide — the single trial the card cites is 5 calls, 6 455 / 532 — and 10 distinct `chatcmpl-…` ids in the transcript. | — |
| 2 | Agent sandbox (`benchy/execution/factory.py`) | **real** | Docker 29.7.2; trial log installs `mini-swe-agent 2.4.6` from PyPI inside `python:3.12-slim`; `sandbox_groups.purpose=agent`, `driver=docker`, `state=DESTROYED`. | — |
| 3 | Verifier (`--network none`, repeats) | **real** | `network_policy.network_mode()` returns `none` for verifier purposes and `docker_flags()` emits `--network none`; `sandbox_groups` records `purpose=verifier-1/2`, `enforcement=none`; two repeats per trial with `exit_code: 0` and `output: "PASS\n"`; regression `tests/benchy/test_benchy_egress.py` asserts the flag. | — |
| 4 | Evidence bundle + offline verify | **real** | `verification.json` + `manifest.json` in every run dir; offline verify above returns `ok:true` on 18 artifacts; the 2026-12-09 `run_29f0…` bundle digest `9793f342…` also verifies. | — |
| 5 | **Agent egress destination filtering** (`benchy/network_policy.py:640` `HostNatAdapter`) | **modeled — a no-op seam** | `last_apply = {"installed": False, "reason": "no-op seam"}`; agent containers sit on the `benchy-egress` bridge (bridge exists: `docker network ls`) with **no kernel destination filter**. Disclosed in the report `security` block (`agent_egress_kernel_enforced: false`), `SECURITY.md:130-156`, `website/how-it-works.html:217-224`, `website/benchmarks.html:286`. **One surface still overclaims** — see F1. | t_14de6b9b |
| 6 | Storage (`benchy/storage.py`) | sqlite+fs **real**; Postgres/S3 **stubs** | `get_store()` / `get_artifact_store()` return `PostgresStore` / `S3ArtifactStore` **when** `BENCHY_DATABASE_URL`/`BENCHY_ARTIFACT_S3` and the driver are present; the constructors never connect and the classes implement no protocol method, so the first call raises `AttributeError`, not an honest "not implemented". `docs/RUNTIME.md:51-54` says they "raise honestly", which is true only when the driver is absent. Unused by any shipped path (only `benchy/context.py:63-67`). See F2. | t_6f1b9a80 |
| 7 | Auth / quota (`benchy/auth.py:387-415`) | **honest stub** | `QuotaPolicy.to_dict()` self-reports `"enforced": False`; `check_quota()` no-ops except negative cost. Documented out of scope (`SECURITY.md:196-208`, `docs/LIMITATIONS.md:19-23`), scheduled E3. No shipped claim found. | — (E3) |
| 8 | Mid-trial resume (`benchy/recovery.py` + `docs/LIMITS.md:79`) | **not implemented, disclosed** | `recovery.py:8-11` says so in the module docstring; `requeue_reason()` puts "mid-trial resume is not implemented: restarting from a clean environment" into the user-visible reason; `docs/LIMITATIONS.md:30`, `docs/LIMITS.md:79`, `docs/LAUNCH-POST.md:86,124` repeat it. Claim and code agree. | — |
| 9 | Fixture model (`benchy/fake_model.py`, `mep_benchy_fake`, `fake://benchy`) | **real stub, correctly excluded — but not visibly** | 25 of 55 runs are `benchy-fake` provider; 36 fixture PASS trials vs 31 real-model PASS trials, so an unlabelled count inflates ~2×. Excluded by definition in `ops/NORTH_STAR.md:134`; CLI `handoff evaluate` refuses to default to it (`benchy/handoff.py:118`). But the report header (`benchy/report.py:808-815`) prints Status/Harness/Benchmark/Runtime/Spec hash and **never the model or provider**, so a fixture run has no fixture flag at all; `runRow()` (`app.js:821-833`) and the home "what is happening now" card render a fixture run as `2/2 scored`; and the console **pre-selects** it twice — `app.js:3575-3576` (handoff plan defaults to the fixture arm) and `app.js:3827` (`checked` on the fixture-model checkbox). See F3. | t_f93c3d33 |
| 10 | Cost (`benchy/costing.py`) | **honest** | Prices unknown → `cost_status: "UNKNOWN"`, `display: "unknown"`, `usd_is_lower_bound: true`, `pricing_note` explains; `integrity.unknown_prices_are_known_zero: 0`. `run_29f0…` records 18 unknown-price calls as unknown, not $0.00. | — |
| 11 | Signing (`benchy/signing.py`) | **honest** | Unsigned bundles verify and are labelled `unsigned` with a warning; HMAC is documented as dev-integrity only (`SECURITY.md:205`) | — |
| 12 | Run seal / status (`benchy/run_service.py`, PR #167) | **was racy, fixed on master** | `run_29f0d35676127326` rows `FAILED` while its sealed report says `COMPLETED` 3/3 PASS: events `seq 1154 run.finished` with `bundle.verified:false` (missing manifest) → `1155 evidence.manifest` → `1156 evidence.verify ok` → `1157 run.finished verified:true`. Two finalizers, pre-fix. `bf3bd1f` ("Finalize a run once across processes; seal status with the report it seals", PR #167) is on master. The stale row is a record-reconciliation question, already owned by `t_c292b9a9`. | t_c292b9a9 |
| 13 | Runtime selector (`config.runtime`) | **real** | 53 docker / 2 process / **0 simulated** runs in the store; `simulated` is reachable only by explicit config and is used for fault injection, not by any shipped default. | — |
| 14 | Planted-failure probes (`benchy/planted.py`) | **self-test, fixture by default** | `_create_and_drain()` defaults the arm to `["fixture-model"]` (`planted.py:217`); the only caller outside the module is `tests/benchy/test_benchy_planted.py:54`. No shipped path runs a probe against a real model, so no probe can leak into a measurement count. Residual: run metadata is not stamped with a `planted` marker, so a future caller that passes real model ids would produce an unlabelled self-test. Card F3 should add the marker while it is in that file's neighbourhood. | t_f93c3d33 |
| 15 | Model preflight latency probe (`benchy/model_preflight.py`) | **measures wrong on reasoning models** | Live run `run_9803b1c9385b5a3a` emitted `run.preflight` → `"model is below the testable band: 0.00 tok/s < 2.00 tok/s"` and then served 5 × HTTP 200 with 381 completion tokens in 45.2 s. Cause reproduced against NIM directly: the stream carries `delta.reasoning_content` (44 chars) next to `delta.content` (5 chars) and **no `usage` chunk** unless `stream_options.include_usage` is set. `_bounded_payload()` (`model_preflight.py:364-372`) sets `stream: true` without `include_usage`, and `_stream_content_and_usage()` (`309-345`) reads only `delta.content`, so a reasoning model that spends the 128-token cap on reasoning yields `tokens = 0` → `0.00 tok/s`. `benchy/gateway.py:388-398` injects `include_usage` and does not have this defect — which is why the run's own token counts are exact. The preflight verdict is warn-only today, but it will tag **every reasoning arm of DoD-4** as below band. | t_38594047 |

## Verified-real receipts (the numbers in card `t_ec0985d2` hold)

- `run_1f649a948db4d698` — terminal-bench-lite, `nvidia/nemotron-3-ultra-550b-a55b`,
  2 trials both PASS, 6 455 / 6 241 prompt tokens, 45.4 s / 44.5 s, verifier
  repeats 2/2 PASS, bundle verifies offline now (18 artifacts).
- `run_29f0d35676127326` — task-lite, 3 trials PASS, 6 660 / 9 009 / 9 311 prompt
  tokens, 31.9 / 40.2 / 38.7 s, bundle digest `9793f342…` verifies. **Its store
  row says `FAILED`; its sealed report says `COMPLETED`.** Read the report, not the
  row — and do not repeat "3/3 PASS" without that sentence.
- Aggregate, fixture excluded, **at the 19:12 snapshot**: **31 real-model PASS
  trials** (nemotron-3-ultra 21, mistral-large 10) of 89 trials; **30
  real-provider runs** of 55 (25 are fixture). The live check below brings the
  store to 32 / 90 / 31 / 56 at 19:23.

## The finding that matters for the directive

**At the 19:12 snapshot, no real-model run had executed since 2026-12-09 18:31 IST
(24.7 h).** The real-NIM claims are true about the runs that exist; they were not
a description of the preceding day's activity. The live check below ran one
during the audit (19:22), so the snapshot number and the live number must be
quoted with their times. The 5-arm matrix (DoD-4) is what converts this from a
historical record into a live measurement claim, which is exactly why the human's
condition attaches to it.

## Live check — 2026-12-10 19:22–19:23 IST

Shipped CLI, live API (`:8787`, `worker_running: true`), live home
`/home/devstop/.benchy`:

```
benchy run start --harness harn_ladder_mini-swe-agent-2.4.6 \
  --benchmark bmkv_9ceae0fa1788 --tasks sum-two-files \
  --model mep_12a5eb9b944e::nvidia/nemotron-3-ultra-550b-a55b --trials 1
```

Result: `run_9803b1c9385b5a3a` **COMPLETED**, 1/1 trial **PASS**, 6 761 prompt /
381 completion tokens, 45.2 s, provider `nvidia-nim`, 5 gateway calls all HTTP
`200`, bundle verifies offline (`OK … artifacts checked: 10`, manifest digest
`c5b222a674e9bc8c4e9446c393f8bf6bf5c323978c2069798d873452c4709e55`), cost
`unknown` as designed, egress recorded `agent_egress_kernel_enforced: false`.
Store after the check: **56 runs** (31 `nvidia-nim`, 25 `benchy-fake`), 90 trials,
**32 real-model PASS trials** vs 36 fixture, 54 COMPLETED / 2 FAILED.

Two things the live check exposed:

1. **The harness behind the cited 12-09 real runs no longer works.** The reproduce
   line in `run_29f0…` names `harn_d33e3be0393d`, whose status in the live store is
   now `rejected` (`POST` answers 422 "harness_manifest_id must reference a frozen
   manifest"). The live run needed `harn_ladder_mini-swe-agent-2.4.6`. Re-freezing
   the harness is DoD-4 prep, not a one-line re-run.
2. **The preflight latency probe reports 0.00 tok/s on a model that then works**
   (row 15 / F4). It is warn-only today; on DoD-4 it would tag every reasoning arm
   as below the testable band.

## Gap list (each carded; nothing fixed by editing a report)

- **F1 (`t_14de6b9b`) — `website/index.html:214`** puts "✓ Agent egress is deny-by-default and
  routed through a per-trial gateway" in the same tick-list as the verifier's
  kernel-isolation claim. Destination filtering is modeled, not enforced;
  `how-it-works` and `benchmarks.html` already say so. One-line copy fix.
- **F2 (`t_6f1b9a80`) — `benchy/storage.py`** Postgres/S3 must fail closed and name the seam,
  instead of constructing a half-working object that blows up with
  `AttributeError` on first use. `docs/RUNTIME.md:51-54` must then match.
- **F3 (`t_f93c3d33`) — fixture runs must be visibly non-measurements**: `measurement: false` (or
  equivalent provenance flag) in `report.json`/`report.md`, a fixture badge in
  `runRow()` and the home focus card, and **no pre-selected fixture arm** in the
  console (`app.js:3575-3576`, `app.js:3827`). `benchy demo` may stay a fixture
  demo; it may not look like a measurement.
- **F4 (`t_38594047`) — the preflight latency probe must not measure 0 tok/s on a working
  reasoning model**: set `stream_options.include_usage` in `_bounded_payload()`
  and count `delta.reasoning_content` (or state throughput from usage only, and
  then never emit a below-band verdict from a zero-token sample). Reference the
  gateway's correct handling (`gateway.py:388-398`) rather than inventing a second
  SSE parser.

F2 and F3 are small, testable changes, F4 is a contained probe fix, F1 is copy.
None of them is a rewrite of the measurement chain, which is real.

## Fold into DoD-4 / DoD-3

- **DoD-4** (`t_cd49d9ba`): every arm must carry a non-`benchy-fake` provider,
  recorded per run id; the matrix report must state per-arm real PASS counts from
  the store with fixture runs excluded, the age of the newest real-model run, and
  the F1–F4 status. A matrix cell produced by a fixture model or a recorded
  transcript is a failed DoD-4, not a partial pass. Its harness must be re-frozen
  first (see the live check).
- **DoD-3** (`t_b8346527`): `benchy handoff evaluate` with an explicit real model
  ref per repo; assert no run in the batch has provider `benchy-fake`; the
  console handoff default must not point at the fixture (F3).

## Re-running this audit

```bash
# these ran on this host; no sqlite3 CLI here, so use the python that exists
DB=/home/devstop/.benchy/benchy.db
# per model/verdict trial counts — real vs fixture side by side
wsl python3 -c "import sqlite3;c=sqlite3.connect('$DB');[print(r) for r in c.execute('select model_id, verdict, count(*) from trials group by 1,2 order by 1,2')]"
# fixture share of runs (provider recorded on every arm)
wsl python3 -c "import sqlite3,json;c=sqlite3.connect('$DB');[print(r) for r in c.execute(\"select json_extract(value,'\$.provider'), count(*) from runs, json_each(json_extract(report_json,'\$.run.models')) group by 1\")]"
# newest real-model run, its seal time and age
wsl python3 -c "import sqlite3,time;c=sqlite3.connect('$DB');r=c.execute(\"select run_id, finished_at from runs where report_json like '%nvidia-nim%' order by finished_at desc limit 1\").fetchone();print(r, f'{(time.time()-r[1])/3600:.2f} h old')"
# egress enforcement actually recorded for a run's sandbox groups
wsl python3 -c "import sqlite3;c=sqlite3.connect('$DB');[print(r) for r in c.execute('select purpose, json_extract(stats_json, \"\$.enforcement\") from sandbox_groups where run_id=\"run_1f649a948db4d698\"')]"
# bundle integrity, offline
wsl bash -lc 'cd /mnt/c/Users/hkhan/evalops && .venv/bin/benchy verify --home /home/devstop/.benchy --json /home/devstop/.benchy/runs/run_1f649a948db4d698/bundle'
```
