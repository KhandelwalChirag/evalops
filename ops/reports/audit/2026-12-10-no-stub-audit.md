# No-stub audit — the measurement path

**Date:** 2026-12-10 19:15 IST · **Auditor:** chief · **Tree:** `origin/master` `a6b1e1a`
**Trigger:** human follow-up 2026-12-10 ~19:00 IST, reproduced at the top of card
`t_ec0985d2`: *"we are doing runs with nvidia nim api in real benchmarks with real
models and real environments right? i want no stub implementation at all."*
**Status:** audit complete. Three product-surface gaps carded, one doc claim
carded, one record inconsistency routed to an existing card. No silent stub was
found in the **model → sandbox → verifier → evidence** chain.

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
| 1 | Provider → model calls (`benchy/gateway.py`) | **real** | 30 of 55 runs carry provider `nvidia-nim` (`https://integrate.api.nvidia.com/v1`, `env://NVIDIA_NIM_API_KEY`). `run_1f649a948db4d698`: 10 distinct `chatcmpl-…` ids, 50 × `"status":200`, 6 455 prompt / 532 completion tokens. | — |
| 2 | Agent sandbox (`benchy/execution/factory.py`) | **real** | Docker 29.7.2; trial log installs `mini-swe-agent 2.4.6` from PyPI inside `python:3.12-slim`; `sandbox_groups.purpose=agent`, `driver=docker`, `state=DESTROYED`. | — |
| 3 | Verifier (`--network none`, repeats) | **real** | `network_policy.network_mode()` returns `none` for verifier purposes and `docker_flags()` emits `--network none`; `sandbox_groups` records `purpose=verifier-1/2`, `enforcement=none`; two repeats per trial with `exit_code: 0` and `output: "PASS\n"`; regression `tests/benchy/test_benchy_egress.py` asserts the flag. | — |
| 4 | Evidence bundle + offline verify | **real** | `verification.json` + `manifest.json` in every run dir; offline verify above returns `ok:true` on 18 artifacts; the 2026-12-09 `run_29f0…` bundle digest `9793f342…` also verifies. | — |
| 5 | **Agent egress destination filtering** (`benchy/network_policy.py:640` `HostNatAdapter`) | **modeled — a no-op seam** | `last_apply = {"installed": False, "reason": "no-op seam"}`; agent containers sit on the `benchy-egress` bridge (bridge exists: `docker network ls`) with **no kernel destination filter**. Disclosed in the report `security` block (`agent_egress_kernel_enforced: false`), `SECURITY.md:130-156`, `website/how-it-works.html:217-224`, `website/benchmarks.html:286`. **One surface still overclaims** — see F1. | F1 |
| 6 | Storage (`benchy/storage.py`) | sqlite+fs **real**; Postgres/S3 **stubs** | `get_store()` / `get_artifact_store()` return `PostgresStore` / `S3ArtifactStore` **when** `BENCHY_DATABASE_URL`/`BENCHY_ARTIFACT_S3` and the driver are present; the constructors never connect and the classes implement no protocol method, so the first call raises `AttributeError`, not an honest "not implemented". `docs/RUNTIME.md:51-54` says they "raise honestly", which is true only when the driver is absent. Unused by any shipped path (only `benchy/context.py:63-67`). See F2. | F2 |
| 7 | Auth / quota (`benchy/auth.py:387-415`) | **honest stub** | `QuotaPolicy.to_dict()` self-reports `"enforced": False`; `check_quota()` no-ops except negative cost. Documented out of scope (`SECURITY.md:196-208`, `docs/LIMITATIONS.md:19-23`), scheduled E3. No shipped claim found. | — (E3) |
| 8 | Mid-trial resume (`benchy/recovery.py` + `docs/LIMITS.md:79`) | **not implemented, disclosed** | `recovery.py:8-11` says so in the module docstring; `requeue_reason()` puts "mid-trial resume is not implemented: restarting from a clean environment" into the user-visible reason; `docs/LIMITATIONS.md:30`, `docs/LIMITS.md:79`, `docs/LAUNCH-POST.md:86,124` repeat it. Claim and code agree. | — |
| 9 | Fixture model (`benchy/fake_model.py`, `mep_benchy_fake`, `fake://benchy`) | **real stub, correctly excluded — but not visibly** | 25 of 55 runs are `benchy-fake` provider; 36 fixture PASS trials vs 31 real-model PASS trials, so an unlabelled count inflates ~2×. Excluded by definition in `ops/NORTH_STAR.md:134`; CLI `handoff evaluate` refuses to default to it (`benchy/handoff.py:118`). But the report header (`benchy/report.py:808-815`) prints Status/Harness/Benchmark/Runtime/Spec hash and **never the model or provider**, so a fixture run has no fixture flag at all; `runRow()` (`app.js:821-833`) and the home "what is happening now" card render a fixture run as `2/2 scored`; and the console **pre-selects** it twice — `app.js:3575-3576` (handoff plan defaults to the fixture arm) and `app.js:3827` (`checked` on the fixture-model checkbox). See F3. | F3 |
| 10 | Cost (`benchy/costing.py`) | **honest** | Prices unknown → `cost_status: "UNKNOWN"`, `display: "unknown"`, `usd_is_lower_bound: true`, `pricing_note` explains; `integrity.unknown_prices_are_known_zero: 0`. `run_29f0…` records 18 unknown-price calls as unknown, not $0.00. | — |
| 11 | Signing (`benchy/signing.py`) | **honest** | Unsigned bundles verify and are labelled `unsigned` with a warning; HMAC is documented as dev-integrity only (`SECURITY.md:205`) | — |
| 12 | Run seal / status (`benchy/run_service.py`, PR #167) | **was racy, fixed on master** | `run_29f0d35676127326` rows `FAILED` while its sealed report says `COMPLETED` 3/3 PASS: events `seq 1154 run.finished` with `bundle.verified:false` (missing manifest) → `1155 evidence.manifest` → `1156 evidence.verify ok` → `1157 run.finished verified:true`. Two finalizers, pre-fix. `bf3bd1f` ("Finalize a run once across processes; seal status with the report it seals", PR #167) is on master. The stale row is a record-reconciliation question, already owned by `t_c292b9a9`. | t_c292b9a9 |
| 13 | Runtime selector (`config.runtime`) | **real** | 53 docker / 2 process / **0 simulated** runs in the store; `simulated` is reachable only by explicit config and is used for fault injection, not by any shipped default. | — |
| 14 | Planted-failure probes (`benchy/planted.py`) | **self-test, fixture by default** | `_create_and_drain()` defaults the arm to `["fixture-model"]` (`planted.py:217`); the only caller outside the module is `tests/benchy/test_benchy_planted.py:54`. No shipped path runs a probe against a real model, so no probe can leak into a measurement count. Residual: run metadata is not stamped with a `planted` marker, so a future caller that passes real model ids would produce an unlabelled self-test. Card F3 should add the marker while it is in that file's neighbourhood. | F3 |

## Verified-real receipts (the numbers in card `t_ec0985d2` hold)

- `run_1f649a948db4d698` — terminal-bench-lite, `nvidia/nemotron-3-ultra-550b-a55b`,
  2 trials both PASS, 6 455 / 6 241 prompt tokens, 45.4 s / 44.5 s, verifier
  repeats 2/2 PASS, bundle verifies offline now (18 artifacts).
- `run_29f0d35676127326` — task-lite, 3 trials PASS, 6 660 / 9 009 / 9 311 prompt
  tokens, 31.9 / 40.2 / 38.7 s, bundle digest `9793f342…` verifies. **Its store
  row says `FAILED`; its sealed report says `COMPLETED`.** Read the report, not the
  row — and do not repeat "3/3 PASS" without that sentence.
- Aggregate, fixture excluded: **31 real-model PASS trials**
  (nemotron-3-ultra 21, mistral-large 10) of 89 trials; **30 real-provider runs**
  of 55 (25 are fixture).

## The finding that matters for the directive

**No real-model run has executed since 2026-12-09 18:31 IST — 24.7 h before this
audit (2026-12-10 19:12 IST).** The real-NIM claims are true about the runs that
exist; they are not a description of this week's activity. The 5-arm matrix
(DoD-4) is what converts this from a historical record into a live measurement
claim, which is exactly why the human's condition attaches to it.

## Gap list (each carded; nothing fixed by editing a report)

- **F1 — `website/index.html:214`** puts "✓ Agent egress is deny-by-default and
  routed through a per-trial gateway" in the same tick-list as the verifier's
  kernel-isolation claim. Destination filtering is modeled, not enforced;
  `how-it-works` and `benchmarks.html` already say so. One-line copy fix.
- **F2 — `benchy/storage.py`** Postgres/S3 must fail closed and name the seam,
  instead of constructing a half-working object that blows up with
  `AttributeError` on first use. `docs/RUNTIME.md:51-54` must then match.
- **F3 — fixture runs must be visibly non-measurements**: `measurement: false` (or
  equivalent provenance flag) in `report.json`/`report.md`, a fixture badge in
  `runRow()` and the home focus card, and **no pre-selected fixture arm** in the
  console (`app.js:3575-3576`, `app.js:3827`). `benchy demo` may stay a fixture
  demo; it may not look like a measurement.

F2 and F3 are small, testable changes; F1 is copy. None of them is a rewrite of
the measurement chain, which is real.

## Fold into DoD-4 / DoD-3

- **DoD-4** (`t_cd49d9ba`): every arm must carry a non-`benchy-fake` provider,
  recorded per run id; the matrix report must state per-arm real PASS counts from
  the store with fixture runs excluded, the age of the newest real-model run, and
  the F1–F3 status. A matrix cell produced by a fixture model or a recorded
  transcript is a failed DoD-4, not a partial pass.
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
