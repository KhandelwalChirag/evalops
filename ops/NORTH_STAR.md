# North star

Six numbers decide priority. Nothing else is a reason to start work.

| Metric | Definition | Latest measurement (date, evidence) | Target |
|---|---|---|---|
| Verified trial | A trial with a bundle that `benchy verify` accepts | demo only (2026-12-02) | every scored trial |
| Real-agent PASS | Scored PASS on a healthy task with a real model | 7 (2026-12-05, `run_ac8f715f738b8e0b`) | 1, then 10 |
| Onboarding success | Unseen repos that reach a frozen manifest without a human fix | unmeasured | >70% |
| Time to first trial | Repo URL → first completed trial | unmeasured | <15 min |
| Exclusion integrity | Exclusions with class + reason + evidence | enforced by tests | 100% |
| External proof | Public repos onboarded / case studies with bundles | 0 (2026-12-02) | 3 / 1 |

The third column used to be frozen at `Baseline 2026-12-02`. It now records the
latest measurement and the date (and run) it came from, so a measured value
replaces a stale baseline without being confused with the target. A row that
still says `unmeasured` has no measurement behind it.

Real-agent PASS is reported at a documented agent budget. The ladder uses the
frozen `harn_ladder_mini-swe-agent-2.4.6` profile (mini-swe-agent 2.4.6,
`max_steps=20`, `timeout_s=900`). Entries measured before 2026-12-05 14:00 used
the matrix smoke cell (`harn_matrix_mini-swe-agent-no-git`, `max_steps=4`); those
PASSes stay valid lower bounds, but a FAIL at 4 steps is not a capability
measurement — mini-swe-agent's own prompt prescribes a six-step workflow.

Secondary: CI green on `master` for 14 consecutive days; cost status known or
explicitly unknown for 100% of calls; zero silent exclusions.

Update this file when a number is measured. Never estimate a metric and present
it as measured.

## Measured 2026-12-04 — first real-agent PASS

`run_a049b1ef3021a426`: task `matrix-opencode-greeting`, harness manifest
`harn_matrix_opencode-npm-pin-model` (`opencode` 1.19.5, content hash
`da50ce43f924d81db02b51969b33eeb3a89ccd86f3f9110dcd6e87a7f710d6fb`,
`model_agnostic: true`, derived from `harn_matrix_opencode-npm-pin`),
model `mep_12a5eb9b944e::nvidia/nemotron-3-ultra-550b-a55b` (provider `nvidia-nim`,
Docker runtime, 1 trial / 1 attempt / 0 retries). `status=COMPLETED`,
`scored=1 passed=1 failed=0 excluded=0 score=1.0`, `exclusions=[]`. Verifier ran
twice with identical `sha256`, gateway statuses `[200,200,200]`. Bundle digest
`349d5d8fae3187e084054ada6360de604a075f17f704291148e608e5253e1ec2`, `benchy verify`
offline: `OK`, 10 artifacts checked. Cost is `UNKNOWN` — the endpoint exposes no
price, and it was not rendered as $0.00.

Harness caveat: that manifest is **not on `master`**. It was registered from a local
fixture copy (`source: local:…/.worktrees/t_89365f0d/benchy/fixtures/harness_matrix`),
because master's frozen `harn_matrix_opencode-npm-pin` (content hash
`232025c78586…`) still hardcodes `"model": "benchy/fixture-model"` in its opencode
config. A real model becomes addressable through the **shipped** matrix harness only
when `t_1dc8d0c3` (dev1) lands; the PASS above is real, but it is not yet reproducible
from `master` alone.

Resolved 2026-12-05: `t_1dc8d0c3` landed as `61464bf`, so the shipped matrix
harness now builds the opencode config from `{model}` (`OPENCODE_CONFIG_CONTENT`,
`model_agnostic: true`). The caveat above still stands for this 2026-12-04
measurement only — its own manifest content hash (`da50ce43…`) came from a local
fixture copy, so that exact bundle is not reproducible from `master` alone; a
fresh trial on the shipped harness would be.

The 2026-12-02 baseline of 0 was correct: the only earlier PASS
(`run_007b49a308eef640`) ran `mep_benchy_fake::fixture-model` (`fake://benchy`), which
is not a real model. Still unmeasured: time to first trial, onboarding success, and
the "every scored trial" verified-bundle target (this is 1 trial, not a rate).

## Measured 2026-12-05 — three more verified PASS (PASS 1 → 4)

All three: Docker runtime, model `mep_12a5eb9b944e::nvidia/nemotron-3-ultra-550b-a55b`
(provider `nvidia-nim`), 1 trial / 1 attempt, verifier repeats 2, `exclusions=[]`,
`silent_exclusions=0`, `cost_status=UNKNOWN` (never rendered as $0.00).

- `run_72513020ba909168`: task `matrix-mini-greeting`, harness `mini-swe-agent`
  2.4.6 (`harn_matrix_mini-swe-agent-no-git`). `attempted=1 scored=1 passed=1
  failed=0 excluded=0 score=1.0`; both verifier repeats `PASS`. Bundle digest
  `683166147a19e8030891266f4b2308810decce75f1fb97e6dcdd97eee786ed79`; `benchy
  verify`: `OK`, 10 artifacts. 4 model calls, 4775 prompt / 317 completion tokens.
- `run_e8281aab029e0416`: task `matrix-aider-greeting`, harness `aider` 0.86.2
  (`harn_matrix_aider-git-tag-install`). `attempted=1 scored=1 passed=1 failed=0
  excluded=0 score=1.0`; both verifier repeats `PASS`. Bundle digest
  `bdb7b0a6325e8021093c206d0346919a44d7f9c97df506c1812c557e070baa9c`; `benchy
  verify`: `OK`, 10 artifacts. 1 model call, 808 prompt / 121 completion tokens.
- `run_81eddbeb267a464f`: task `add-two-numbers` (terminal-bench-lite 2.0.0),
  harness `mini-swe-agent` 2.4.6. `attempted=1 scored=1 passed=1 failed=0
  excluded=0 score=1.0`; both verifier repeats `PASS`. Bundle digest
  `07a585008d2a8ec76ce87fd50c91697548eb1e94559190997b4f8484eec006fd`; `benchy
  verify`: `OK`, 10 artifacts. 4 model calls, 4807 prompt / 308 completion tokens.

Inventory measured the same day: only 7 distinct healthy tasks exist
(harness-matrix 3, terminal-bench-lite 2, swe-lite 2), and 4 of them are now PASS.
**The 10 target is unreachable from this inventory**: 3 more tasks must be
authored. Two `INFRA_ENV` exclusions on 2026-12-05
(`run_bd9a16cadd34455b`, `run_930e3840ee33ac63`) were not model failures: the
live server was running a checkout 115 commits behind `origin/master`, whose
harness-image generator emits a multi-line `RUN` (`dockerfile parse error on
line 5: unknown instruction: sys.path.insert(0,`). The upstream base64 fix on
`origin/master` builds cleanly; these three runs were measured on
`origin/master` (`2b7f5ce`).

## Measured 2026-12-05 — write-greeting (PASS 4 → 5)

`run_20bc7f61b702c5e6`: task `write-greeting` (terminal-bench-lite 2.0.0,
`bmkv_3043d0c8c483`), harness `mini-swe-agent` 2.4.6
(`harn_matrix_mini-swe-agent-no-git`), model
`mep_12a5eb9b944e::nvidia/nemotron-3-ultra-550b-a55b` (provider `nvidia-nim`,
Docker runtime, 1 trial / 1 attempt / 0 retries), measured on `origin/master`
`2b7f5ce`. `status=COMPLETED`, `attempted=1 scored=1 passed=1 failed=0 excluded=0
score=1.0`, `exclusions=[]`, `silent_exclusions=0`. Verifier repeat 1 and repeat 2
both `PASS` (identical log `sha256`
`c26de83abdc9496cd1301470918ec39ecca1cf389ef0ae1c6504da1800d1c431`, gateway
statuses `[200,200,200]`). Bundle digest
`79bb5f97fcca89cc41a71a9e04c04e2519563516c88cb27f51bd90820050f44e`; offline
`benchy verify`: `OK`, 10 artifacts checked. The scored artifact is 14 bytes and
`sha256`-identical to the gold `hello, benchy\n` (`fa2fce95…`), so the PASS does
not rest on a trailing-newline-tolerant verifier. 3 model calls, 3434 prompt /
265 completion tokens, `cost_status=UNKNOWN` (never rendered as `$0.00`).
Guardian raised `UNKNOWN_PRICE` and `LATENCY_DRIFT` (26.0 s trial against an 8 s
plan estimate); both are warnings and neither excluded the trial.

Bundle labelling caveat (open defect `t_83769f57`): `manifest.json` names this
run's blobs under other runs' trial ids (`trial_160d13a4c6bb601a`,
`trial_e160dbec2be6e951`, `trial_5268514a434f8b5a`), while the logged trial is
`trial_4f369928d98b479e`. The blob hashes still verify, so the measurement stands;
only the per-artifact labels are wrong.

With this run `terminal-bench-lite` is fully measured (2/2 tasks PASS) and 5 of
the 7 distinct healthy tasks are PASS. The `10` target needs the two `swe-lite`
tasks now being measured plus the 3 authored tasks carded in `t_aea34410`.

## Measured 2026-12-05 — delete-secret, first patch-mode PASS (PASS 5 → 6)

`run_7c855178b612e97c`: task `delete-secret` (swe-lite 1.0.0,
`bmkv_17cb9480b68a`, verifier mode **patch**), harness `mini-swe-agent` 2.4.6
(`harn_matrix_mini-swe-agent-no-git`), model
`mep_12a5eb9b944e::nvidia/nemotron-3-ultra-550b-a55b` (provider `nvidia-nim`,
endpoint `https://integrate.api.nvidia.com/v1`, Docker runtime, 1 trial / 1
attempt / 0 retries), measured on `origin/master` `2b7f5ce`.
`status=COMPLETED`, `attempted=1 scored=1 passed=1 failed=0 excluded=0 score=1.0`,
`exclusions=[]`, `silent_exclusions=0`. Verifier repeat 1 and repeat 2 both `PASS`
(`mode=patch`, `python verify.py` exit 0, identical log hash
`c26de83abdc9496cd1301470918ec39ecca1cf389ef0ae1c6504da1800d1c431`); gateway
statuses `[200,200,200,200]`. Bundle digest
`4ac3aa8a290794b7697e09764550484ca0eb2ae8a0facd9d2a44364b007069e8`; offline
`benchy verify`: `OK`, 10 artifacts checked.

Patch mode was exercised for real: the agent's `148`-byte diff
(`sha256 5ac1dadc…`) removes `secret token: hunter2` and keeps `public notes`;
the verifier applied it to a fresh baseline workspace
(`git`-enabled derived image `benchy-git-4d48f724288088da`, `exec_user=root`,
`provides=[git]`, `cache_hit=true`) and gold `verify.py` was written only after
the diff. 4 model calls, 4881 prompt / 379 completion tokens,
`cost_status=UNKNOWN` (never rendered as `$0.00`).

Bundle labelling caveat (same open defect as above, `t_83769f57`): this bundle's
two `verifier/run-1.log` manifest entries are both named
`trial/trial_e160dbec2be6e951/...` — a trial of `run_21beea385206a3da` — instead
of this run's `trial_ed69956d4b65ea30` (and `run-2.log` is missing). Blob hashes
verify, so the measurement stands; only the per-artifact labels are wrong.

With this run 6 of the 7 distinct healthy tasks are PASS, and `swe-lite` is 1/2
(`repair-config` still has no PASS). The `10` target needs `repair-config` plus
the 3 authored tasks carded in `t_aea34410`.

## Measured 2026-12-05 — repair-config at the ladder budget (PASS 6 → 7)

`run_ac8f715f738b8e0b`: task `repair-config` (swe-lite 1.0.0,
`bmkv_17cb9480b68a`, verifier mode **patch**), harness
`harn_ladder_mini-swe-agent-2.4.6` (mini-swe-agent 2.4.6, manifest content hash
`5b3236b0aec2ae9c8eeba6e32d6899f4866e024436437d86813377f68ec6289e`,
`max_steps=20`, `timeout_s=900`), model
`mep_12a5eb9b944e::nvidia/nemotron-3-ultra-550b-a55b` (provider `nvidia-nim`,
endpoint `https://integrate.api.nvidia.com/v1`, Docker runtime, 1 trial / 1
attempt / 0 retries), measured on `origin/master` `2b7f5ce`.
`status=COMPLETED`, `attempted=1 scored=1 passed=1 failed=0 excluded=0 score=1.0`,
`exclusions=[]`, `silent_exclusions=0`, `verifier_unstable_trials=0`,
`cost_status=UNKNOWN` (5 unknown-price calls, never rendered as `$0.00`).
Verifier repeat 1 and repeat 2 both `PASS` (`mode=patch`, identical log hash
`c26de83abdc9496cd1301470918ec39ecca1cf389ef0ae1c6504da1800d1c431`); gateway
statuses `[200,200,200,200,200]`. Patch artifact is 170 bytes
(`sha256 f72e6486…`) and contains `-enabled = false` → `+enabled = true`.
Bundle digest `399c3bae9be0ecc423a78f19728e0d0e9d49c142afa5a822ba08d58b999a6b11`;
offline `benchy verify`: `OK`, 10 artifacts checked; `benchy ci`: `ok`.

Why the harness changed: the earlier attempt on this task
(`run_8696d4f318b7e5fa`) reused the matrix **smoke** cell
(`harn_matrix_mini-swe-agent-no-git`, `max_steps=4`) and scored `MODEL_FAIL`
with a 0-byte patch: the agent spent all four steps exploring and hit
`LimitsExceeded` without editing. mini-swe-agent 2.4.6's own `mini.yaml` prompt
(verified inside the trial's harness image) prescribes a six-step workflow, so
a 4-step ceiling is below the prompt's own floor. At `step_limit=20` the same
model finished this task in five steps (`ls`, `cat`, `sed -i`, `cat`, submit).
The ladder profile is frozen by
`python scripts/harness_matrix.py register --home <BENCHY_HOME>`; the smoke
matrix keeps its cheap 4-step cells. Tasks that already PASSED at the tighter
budget keep valid PASSes — a PASS at 4 steps is a lower bound, not a defect.

With this run all 7 distinct healthy tasks are PASS. The `10` target still needs
the 3 authored tasks carded in `t_aea34410`.
