# DoD-3 — measured onboarding rate on shipped master (`5c9f2a4`)

Card `t_b8346527` (72h directive `t_034bd3d4`, DoD #3). **Measurement only** — no
product, test, fixture or ops-script change was made by this run. Machine-readable
twin: `ops/reports/qa/2026-W50-onboarding-rate.json` (one object per repo).

- **Measurement tree:** `/home/devstop/benchy-service` @
  `5c9f2a4ddb49cdf9136e4170af50dfdf648bc8f6` = `origin/master`
  (`git rev-parse HEAD`; `git status --porcelain` empty; live
  `git ls-remote origin refs/heads/master` also `5c9f2a4ddb49`).
- **Service:** `ops/bin/benchy-service status` → *SETTLED (server HEAD ==
  origin/master)*, rc 0, server cwd `/home/devstop/benchy-service`,
  `benchy 2.1.0 (commit 5c9f2a4ddb49)`. Docker 29.7.2 (WSL2).
- **Denominator:** the frozen 10 from E1d, `ops/reports/qa/2026-W50-E1-zero-touch.json`
  sha256 `62f6f69f56fff662d6553067d55e21a683fbd9ce3c2e17fc89807bad18b537a3`
  (recomputed with `sha256sum` in this run). 10 in, 10 measured: **no substitution,
  no addition, no removal**.
- **Run configuration (identical to E1d):** one arm
  `bmkv_3043d0c8c483:nvidia/nemotron-3-ultra-550b-a55b` (terminal-bench-lite 2.0.0,
  task `write-greeting`), `--json --timeout 900`, one attempt per repo, sequential.

## 0. Headline

**`0/10`.** No repo produced a run, so the median `time_to_first_trial_s` is
`null` and the cause is stated in §3 — not omitted.

| number | value |
|---|---|
| passes / attempts | **0 / 10** |
| verified bundles | 0 |
| runs created during the sweep | 0 (`runs` table's newest row is 2026-12-10 21:50; no `benchy run start` in any of the 10 commands) |
| median `time_to_first_trial_s` | **null** (0 numeric samples — §3) |
| verdict artifacts whose sha256 was recomputed from disk and matched | **10 / 10** |
| outcomes | `BLOCKED` 2, `UNSUPPORTED` 8 |
| refusal stage | scan 7, gates 2, repair-exhausted 1 |
| classifier block present (`bucket`/`rule_id`/`reason_code`) | **1 / 10** |
| total wall clock | 1210.0 s (20 min 10 s) |

## 1. What changed since E1d (`03ae4a8`, 2026-12-09)

Same denominator, same arm, same task — only the measured tree changed. The gate
*reach* improved on OpenHands and the classifier fired on one repo; the rate did not
move.

| repo | E1d outcome | E1d failing gates | E1d wall | now outcome | now checks | now wall |
|---|---|---|---|---|---|---|
| OpenHands | BLOCKED | install, build_reproducible, headless_boot, one_task, gateway_transcript (4/9) | 101 s | **BLOCKED** | **7/9** (one_task, gateway_transcript) | 207.9 s |
| gemini-cli | BLOCKED | one_task, gateway_transcript (7/9) | 275 s | **BLOCKED** | 7/9 (one_task, gateway_transcript) | 348.5 s |
| smolagents | BLOCKED | one_task, gateway_transcript (7/9) | 53 s | **UNSUPPORTED** | **4/9** (install … — regression, F3) | 215.4 s |
| moatless-tools | BLOCKED | headless_boot, one_task, gateway_transcript (6/9) | 462 s | **UNSUPPORTED** | 0/0 (refused at scan) | 27.7 s |
| goose, kilocode, qwen-code, crush, plandex, Agentless | UNSUPPORTED | none recorded (scan) | 2–268 s | **UNSUPPORTED** | 0/0 (scan) | 16.2–201.8 s |

OpenHands' install, build_reproducible and headless_boot now pass on the
deterministic baseline manifest (its assistant fell back — the proposal was
*identical* to the baseline, so no overlay is involved): the shipped gate code
builds and boots this repo where E1d's tree did not.

## 2. Per-repo result (10 rows, 10 denominators)

`art` = the persisted verdict artifact; every sha256 below was recomputed from the
blob on disk and matched the declared value (10/10).

| # | repo @ commit | outcome | stage | gates | classification | wall | art sha256 |
|---|---|---|---|---|---|---|---|
| 1 | `OpenHands/OpenHands` @ `4788dd6fe6d5` | BLOCKED | gates | 7/9 | `{}` (F2) | 207.9 s | `51ee5df24c9d…` |
| 2 | `block/goose` @ `fa09753f35bf` | UNSUPPORTED | scan | 0/0 | `{}` | 102.3 s | `5deed76e8ff9…` |
| 3 | `Kilo-Org/kilocode` @ `13c0268f2685` | UNSUPPORTED | scan | 0/0 | `{}` | 201.8 s | `62862b7e8b1b…` |
| 4 | `google-gemini/gemini-cli` @ `8ba1fdb293b6` | BLOCKED | gates | 7/9 | `{}` (F2) | 348.5 s | `5b1053ebdebf…` |
| 5 | `QwenLM/qwen-code` @ `498d0f7f2a54` | UNSUPPORTED | scan | 0/0 | `{}` | 36.8 s | `a1e4b6988996…` |
| 6 | `charmbracelet/crush` @ `53032942c48d` | UNSUPPORTED | scan | 0/0 | `{}` | 16.2 s | `4791af766184…` |
| 7 | `plandex-ai/plandex` @ `e2d772072efa` | UNSUPPORTED | scan | 0/0 | `{}` | 29.7 s | `20f113741ea9…` |
| 8 | `OpenAutoCoder/Agentless` @ `5ce5888b9f14` | UNSUPPORTED | scan | 0/0 | `{}` | 23.7 s | `1feac40e3405…` |
| 9 | `huggingface/smolagents` @ `628ee5c0cba8` | UNSUPPORTED | repair | 4/9 | **SETUP_FIXABLE / R03 / REPAIR_EXHAUSTED** | 215.4 s | `c2490e914d53…` |
| 10 | `aorwall/moatless-tools` @ `e47eab26fb86` | UNSUPPORTED | scan | 0/0 | `{}` | 27.7 s | `445f99a73e00…` |

**`0/10`** is stated once here and it is the same number as §0: a pass is a repo that
reached a **frozen** manifest *and* produced a bundle `benchy verify` accepts. No
repo reached `frozen` (`harnesses.status` is `unsupported` ×7, `rejected` ×3), so
there is no bundle to verify and `verified bundles = 0/10`.

## 3. Time to first trial — the arithmetic

Definition (E1d's, unchanged): first terminal trial event − `run.created`, both read
from `events.jsonl` (`trial.result` is the terminal trial event; verified against a
completed run: `run_d2b3d487b5b20623`, `run.created ts 1796919647.782`,
first `trial.result` ts 1796919738.903 → 91.120 s).

Rows: 10. Values with a run: 0.

```
samples  = []                      # every repo refused before a run was created
n        = 0
median   = undefined (no sample)   # statistics.median([]) would raise; reported as null
```

`null` on all ten is the finding: **the product never got as far as creating a run
for any of the 10 unseen repos**, so there is no trial event to subtract from. The
process wall clock (16.2 s – 348.5 s, mean 121.0 s) is the handoff command's
duration and is *not* time-to-first-trial; it is not used as a substitute.

## 4. Classification per repo

`benchy handoff evaluate` on `5c9f2a4` records a classification **only** when the
repair loop reaches `decide()` after a gate run. One of ten rows reached it:

| repo | bucket | rule_id | reason_code | evidence |
|---|---|---|---|---|
| smolagents | `SETUP_FIXABLE` | `R03` | `REPAIR_EXHAUSTED` | `gate=headless_boot`, `match="not found"`, `detail="headless boot exited 127: bash: line 1: smolagent: command not found"`, `last_failing_gates=[install, build_reproducible, headless_boot, one_task, gateway_transcript]` (full block in the JSON) |

The other nine carry `classification: {}`. That is not a formatting artifact and not
a fabricated bucket — it is the assistant-fallback/scan path recording no decision.
Per repo, the harness record's own `report_md` names why the loop never classified:

| repo | why `classification` is `{}` (verbatim from the harness `report_md`) |
|---|---|
| OpenHands | `Assistant fallback: assistant proposed a denied probe command: shell metacharacters and command chaining are denied in the probe` — proposal vs deterministic baseline: **identical**; gates then ran once, outside the classifier (F2) |
| gemini-cli | `Assistant fallback: assistant unavailable: AssistantUnavailable: assistant endpoint unreachable … The read operation timed out`; gates ran once, outside the classifier (F2) |
| goose | `Assistant fallback: assistant manifest failed schema/policy validation after repairs: install.kind: expected one of ['binary','none','npm','pip','script']`; unresolved: *no headless entrypoint was found…* |
| kilocode | same schema-validation fallback; unresolved reason: `opencode: refusing to pin opencode-ai@7.8.43 — this repository declares version 7.8.43 for @kilocode/kilo` |
| qwen-code, crush, moatless-tools | `assistant proposed a denied probe command: shell metacharacters…`; unresolved: *no headless entrypoint was found…* |
| plandex | `assistant requested more than one command round`; unresolved: *no headless entrypoint…* |
| Agentless | no fallback recorded; the assistant itself answered *No headless CLI entrypoint documented. Repository is a Python library (Agentless)…* |

Scanner/agent-level `UNSUPPORTED` therefore has **no classifier surface at all**
(`verdict_status` takes the scanner's own verdict). That gap is filed as a finding
(F2) because the card asks for `bucket`+`rule_id`+`reason_code`+`evidence` per repo
and 9 of 10 cannot supply one.

## 5. Refusals: class, reason, evidence (no silent exclusions)

Every row is a recorded handoff refusal with a content-addressed verdict artifact;
nothing is dropped from the denominator and no cost is invented (`cost_status` is not
reported for a handoff that never created a run; no `$0.00` is claimed anywhere).

| class | repos | reason (evidence) |
|---|---|---|
| `UNSUPPORTED` at scan — no headless entrypoint (`agent_run` BLOCKED, 1–2 assistant calls, 0 gate runs) | goose, kilocode, qwen-code, crush, plandex, Agentless, moatless-tools (7) | `harnesses.unsupported_reason`, quoted per repo in §4; verdict artifact per row in §2 |
| `BLOCKED` at gates — `one_task`+`gateway_transcript` fail with no model call | OpenHands, gemini-cli (2) | one_task detail: `command: agent-canvas 'Create response.txt …'` / `command: gemini '…'` → `exit: 127`, `model calls: 0`, `gateway: calls=0` (F1) |
| `UNSUPPORTED` after repair exhaustion | smolagents (1) | classifier block above + `install failed: exit 1: … ERROR: Directory '.[toolkit]' is not installable` (F3) |

Artifact paths + full sha256 for all 10 are in the JSON
(`per_repo[].verdict_artifact`), e.g. OpenHands
`/home/devstop/.benchy/artifacts/blobs/51/51ee5df2…` `51ee5df24c9d49304a2b345b4458ce8e6c63c43b735b5d631f33b40541dbefa7`
(recomputed = declared).

`fixture-model` was never passed and `benchy-fake` was never resolved: the arm
resolves to `mep_12a5eb9b944e` (provider `nvidia-nim`,
`https://integrate.api.nvidia.com/v1`, preflight `pass`, TTFT 970.3 ms / 11.402 tok/s),
and the setup assistant made **real** completion calls to that endpoint (e.g. goose's
onboarding trace: 39 626 prompt / 3 864 completion tokens; OpenHands: 16 463 / 1 351;
assistant call logs record `key_present: true`). No run was created, so no
`report.json run.models[]` exists to inspect for this sweep — that field only exists
on a run, and the whole finding is that none was created.

## 6. Findings (not fixed here — bugs are filed, not repaired)

- **F1 — `one_task` executes an entrypoint binary the install gate never provides.**
  OpenHands: `agent-canvas …` exit 127; gemini-cli: `gemini …` exit 127. install,
  build_reproducible and headless_boot pass (7/9); the smoke task then fails on a
  binary neither repo's install puts on `PATH`. This is the last gate between 2 of 10
  repos and a frozen manifest. Card **`t_0f484298`** filed for `lead`.
- **F2 — the assistant-fallback path bypasses the E2c classifier.** When the
  assistant is denied (probe command with shell metacharacters), unavailable (endpoint
  read timeout) or returns an invalid manifest, the agent falls back to the
  deterministic baseline proposal, the service runs the gates **once** afterwards, and
  no `decide()` call ever happens — so a gate-level refusal reports
  `classification: {}`. 2 of 10 rows (OpenHands, gemini-cli) are in exactly this
  state, and the gate evidence is real (7/9). Card **`t_3cece770`** filed for `lead`.
- **F3 — the assistant-authored install recipe can be worse than the baseline.**
  smolagents: `pip install .[toolkit]` → `Directory '.[toolkit]' is not installable`;
  3 gate attempts, no overlay written, `REPAIR_EXHAUSTED`. E1d's deterministic scan
  installed this repo successfully (7/9). Turning the assistant on to obtain a
  classification is what moved this repo from 7/9 to 4/9.
- **F4 — classifier precision:** an invalid-extra install failure matches no R01
  pattern (`ModuleNotFoundError|No module named|command not found|…`) and is
  classified through R03 (`headless_boot`), so `rule_id` names the second failing
  gate rather than the first cause. Recorded, not blocking.

## 7. `ops/NORTH_STAR.md` lines for `chief` (single writer — quoted, not edited)

Current lines 12–17, verbatim:

```
| Real-agent PASS | Scored PASS on a healthy task with a real model | 10 (handoff: 3 of 10) — 2026-12-09, ledger below | 1, then 10 |
| Zero-touch PASS | PASSes whose bundle came from `benchy handoff evaluate`, not from a hand-written `benchy run start` | 3 of 3 new PASSes (2026-12-09); 0 of the 7 earlier PASSes backfilled | 100% of new PASSes |
| Onboarding success | Unseen repos that reach a frozen manifest without a human fix | 0 of 10 unseen public repos (2026-12-09, §Measured 2026-12-09) | >70% |
| Time to first trial | Repo URL → first completed trial | unmeasured for unseen repos (2026-12-09: 0 of 10 reached a run; every `time_to_first_trial_s` is `null`) | <15 min |
| Exclusion integrity | Exclusions with class + reason + evidence | enforced by tests | 100% |
| External proof | Public repos onboarded / case studies with bundles | 0 of 10 attempted; 0 case studies (2026-12-09) | 3 / 1 |
```

Proposed replacement for three of those rows (Real-agent PASS and Zero-touch PASS do
not move: this sweep produced no PASS and no bundle):

```
| Onboarding success | Unseen repos that reach a frozen manifest without a human fix | 0 of 10 unseen public repos (2026-12-11, `5c9f2a4`, §Measured 2026-12-11) | >70% |
| Time to first trial | Repo URL → first completed trial | unmeasured for unseen repos (2026-12-11: 0 of 10 reached a run; median `time_to_first_trial_s` is `null`) | <15 min |
| External proof | Public repos onboarded / case studies with bundles | 0 of 10 attempted; 0 case studies (2026-12-11) | 3 / 1 |
```

If `chief` prefers an explicit shape for a null median, the second row can read
`… ; median `time_to_first_trial_s` is `null` (0 numeric samples)`.

## 8. Commands used

```bash
# 1. measurement tree = origin/master, from the documented service checkout
wsl -e bash -lc 'cd /mnt/c/Users/hkhan/evalops && ops/bin/benchy-service update'    # 4000a85 -> 5c9f2a4
wsl -e bash -lc 'cd /mnt/c/Users/hkhan/evalops && ops/bin/benchy-service restart'   # cwd /home/devstop/benchy-service, HEAD 5c9f2a4ddb49
wsl -e bash -lc 'cd /mnt/c/Users/hkhan/evalops && ops/bin/benchy-service status'    # SETTLED, rc=0
wsl -e bash -lc 'cd /home/devstop/benchy-service && git rev-parse HEAD'             # 5c9f2a4ddb49cdf9136e4170af50dfdf648bc8f6
wsl -e bash -lc 'cd /home/devstop/benchy-service && /mnt/c/Users/hkhan/evalops/.venv/bin/python -m benchy.cli --version'
#   -> benchy 2.1.0 (commit 5c9f2a4ddb49)

# 2. one handoff per repo (x10), no run start anywhere
cd /home/devstop/benchy-service && /mnt/c/Users/hkhan/evalops/.venv/bin/python -m benchy.cli \
  handoff evaluate --repo <url> --commit <sha> \
  --arm bmkv_3043d0c8c483:nvidia/nemotron-3-ultra-550b-a55b \
  --tasks write-greeting --json --timeout 900
#   env: BENCHY_SETUP_ASSISTANT=builtin, BENCHY_SETUP_BASE_URL/MODEL/API_KEY_REF
#        = mep_12a5eb9b944e (nvidia-nim), BENCHY_HOME=/home/devstop/.benchy

# 3. derive the measured fields (t2ft from events.jsonl, verify, classification, overlay, artifact sha256)
python3 dod3_driver.py collect      # -> measured.json
```

Driver and per-repo raw stdout/stderr are kept in the card workspace
(`dod3_driver.py`, `results/<slug>.json`, `logs/<slug>.stdout.json|stderr.log`) and
under `/home/devstop/dod3/` on the host.

## 9. Limitations (stated, not smoothed)

- **`time_to_first_trial_s` is `null` for all ten** — the product never created a run.
  Reporting a median would require inventing a sample.
- The **assistant had to be enabled** (`BENCHY_SETUP_ASSISTANT=builtin`) to obtain the
  classification surface the card asks for; E1d ran the deterministic scanner. The
  comparison in §1 is therefore *tree + assistant-path* together, and F3 shows one
  repo where that difference is load-bearing. The arm, task, timeout, ordering and
  denominator are unchanged.
- Three assistant calls hit infrastructure-level failures on the real endpoint
  (gemini-cli read timeout; goose/kilocode invalid `install.kind`), which are recorded
  as fallbacks, not as model failures and not as exclusions from the denominator.
- `cost_status` is unreported because no run/trial exists; nothing was priced at
  `$0.00`.
- The measurement is on `/mnt/c` product code executed from a WSL-native checkout with
  the shared venv; `benchy.cli --version` reports the measured commit, and the server
  that would have executed a run was SETTLED on the same SHA.

## 10. Acceptance checklist

- [x] 10 rows, 10 denominators, `K/10` stated once (`0/10`) and matching the table.
- [x] Median `time_to_first_trial_s` computed from the rows — 0 numeric samples, so
      explicitly `null` with its cause (§3); not silently omitted.
- [x] Every refusal carries class + reason + evidence (verdict artifact path +
      sha256, recomputed 10/10; store `unsupported_reason`; harness `report_md`).
- [x] Measurement tree quoted by SHA (`5c9f2a4ddb49cdf9136e4170af50dfdf648bc8f6`,
      service SETTLED, dirty count 0).
- [x] No hand-written `benchy run start` (all 10 commands are `handoff evaluate`; 0
      run rows created), no `fixture-model`, one attempt per repo, zero retries
      (no infrastructure signature).
