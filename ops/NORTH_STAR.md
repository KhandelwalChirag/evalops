# North star

Seven numbers decide priority. Nothing else is a reason to start work.

**`origin/master` is the record.** A number that exists only in one checkout is
not a measurement. `chief` is the single writer of this file, one commit per
change, and no two cards write the same numbers twice.

| Metric | Definition | Latest measurement (date, evidence) | Target |
|---|---|---|---|
| Verified trial | A trial with a bundle that `benchy verify` accepts | demo only (2026-12-02) | every scored trial |
| Real-agent PASS | Scored PASS on a healthy task with a real model | 10 (handoff: 3 of 10) — 2026-12-09, ledger below (handoff bullets re-cited 2026-12-10, §Record correction) | 1, then 10 |
| Zero-touch PASS | PASSes whose bundle came from `benchy handoff evaluate`, not from a hand-written `benchy run start` | 3 of 3 new PASSes (2026-12-09, `run_7274df5d63d23f47`); 0 of the 7 earlier PASSes backfilled | 100% of new PASSes |
| Onboarding success | Unseen repos that reach a frozen manifest without a human fix | 0 of 10 unseen public repos (2026-12-11, `5c9f2a4`, §Measured 2026-12-11) | >70% |
| Time to first trial | Repo URL → first completed trial | unmeasured for unseen repos (2026-12-11: 0 of 10 reached a run; median `time_to_first_trial_s` is `null`) | <15 min |
| Exclusion integrity | Exclusions with class + reason + evidence | enforced by tests | 100% |
| External proof | Public repos onboarded / case studies with bundles | 0 of 10 attempted; 0 case studies (2026-12-11) | 3 / 1 |

`produced_by: handoff` = verified bundle from `benchy handoff evaluate` with no
human-authored `benchy run start`; `produced_by: manual` = hand-written
`benchy run start`. Every counted PASS carries a trailer line
`produced_by: <handoff|manual> · run_id: run_… · bundle_digest: <64 hex>`, and
the Real-agent PASS row reads `N (handoff: H of N)` where `H` is the literal
count of counted trailer lines whose provenance is `handoff`.

A counted entry is a ledger bullet whose whole line matches
`^- .*produced_by: (handoff|manual) · run_id: run_[0-9a-f]+ · bundle_digest: [0-9a-f]{64}$`.
Only those bullets are counted, so `H` is reproducible from the file alone: `H`
is 3 because three counted bullets name `handoff`, and the repeats and
already-counted re-PASSes listed under the ledger are deliberately not counted
again (the metric counts distinct tasks, not runs).

The third column used to be frozen at `Baseline 2026-12-02`. It now records the
latest measurement and the date (and run) it came from, so a measured value
replaces a stale baseline without being confused with the target. A row that
still says `unmeasured` has no measurement behind it.

Zero-touch PASS counts provenance, not outcomes. The 7 earlier real-agent PASSes
were each produced by a hand-written `benchy run start` command against a
pre-registered harness (the inspected example is `t_557648bf`; no card on the
board contained a `benchy handoff evaluate` invocation), so the honest initial
value was 0. Do not backfill it from those PASSes. It moved on 2026-12-09 to 3 of
3 new PASSes: the three tasks added since 2026-12-05 were all first PASSed by
`benchy handoff evaluate` runs, and no earlier PASS was re-labelled.

Real-agent PASS is reported at a documented agent budget. The ladder uses the
frozen `harn_ladder_mini-swe-agent-2.4.6` profile (mini-swe-agent 2.4.6,
`max_steps=20`, `timeout_s=900`). Entries measured before 2026-12-05 14:00 used
the matrix smoke cell (`harn_matrix_mini-swe-agent-no-git`, `max_steps=4`); those
PASSes stay valid lower bounds, but a FAIL at 4 steps is not a capability
measurement — mini-swe-agent's own prompt prescribes a six-step workflow. A
ceiling below the harness's own floor is a **setup defect** (`SETUP_BUDGET`),
not a `MODEL_FAIL`; reclassifying one is recorded on the card, never as a silent
change to a number in this file.

Secondary: CI green on `master` for 14 consecutive days; cost status known or
explicitly unknown for 100% of calls; zero silent exclusions.

Update this file when a number is measured. Never estimate a metric and present
it as measured.

## Measurement rules (2026-12-05)

1. **No per-trial cards.** A card whose body contains a hand-written
   `benchy run start --tasks <one task>` command is not a measurement card; it
   measures the team's ability to write commands. One card runs N (N ≥ 2) tasks
   or repos through `benchy handoff evaluate` and reports a **rate**
   (`passes / attempted`, exclusions with class + reason + evidence). The one
   card allowed to produce a zero-touch number is E1's proof card, `t_908a9274`;
   its numbers are written here by `t_c6676412`.
2. **A count is not a rate.** `10` PASSes is a count over a fixed inventory. Any
   claim about capability or onboarding is `passes / attempts` with the
   denominator stated.
3. **Provenance comes from the store, not from prose.** For each counted run,
   `events.kind='run.queued'` → `data_json.reason` is `handoff evaluate`
   (zero-touch) or `CLI start` / `harness matrix: …` (manual). The audit command
   is in the ledger below.
4. **Manual PASSes stay as lower bounds.** They are relabelled
   `produced_by: manual`; their numbers are not rewritten and they do not count
   toward Zero-touch PASS.
5. **One writer, one commit.** `chief` writes this file; if two cards would
   write the same numbers, they merge into one commit and the second card closes
   as the superseding clause.

## Real-agent PASS ledger — the 10 tasks and the runs the number counts (updated 2026-12-09)

Read from the live store (`/home/devstop/.benchy/benchy.db`, `BENCHY_HOME`) and
each run's `bundle/manifest.json`. Every counted run below is
`status=COMPLETED` with at least one `verdict=PASS`, `excluded=0` on the passing
trial, and a bundle that `benchy verify` accepts. Provenance was re-read from the
store on 2026-12-09 (`events.kind='run.queued'` → `data_json.reason`): the seven
earlier runs say `CLI start`; the three counted handoff bullets say
`handoff evaluate`. The metric counts **distinct tasks**, so
`matrix-opencode-greeting` contributes one task from its two PASSes
(`run_a049b1ef3021a426` is the one the earlier sections record;
`run_2e65e6ea34f449a9` is a later repeat on the same task and harness manifest
and adds no new task).

This ledger is the counted list: the dated sections further down are the
contemporaneous evidence for these runs (verbatim verifier output, digests,
caveats), but a PASS counts only if it appears here with a trailer.

- `matrix-opencode-greeting` — produced_by: manual · run_id: run_a049b1ef3021a426 · bundle_digest: 349d5d8fae3187e084054ada6360de604a075f17f704291148e608e5253e1ec2
- `matrix-mini-greeting` — produced_by: manual · run_id: run_72513020ba909168 · bundle_digest: 683166147a19e8030891266f4b2308810decce75f1fb97e6dcdd97eee786ed79
- `matrix-aider-greeting` — produced_by: manual · run_id: run_e8281aab029e0416 · bundle_digest: bdb7b0a6325e8021093c206d0346919a44d7f9c97df506c1812c557e070baa9c
- `add-two-numbers` — produced_by: manual · run_id: run_81eddbeb267a464f · bundle_digest: 07a585008d2a8ec76ce87fd50c91697548eb1e94559190997b4f8484eec006fd
- `write-greeting` — produced_by: manual · run_id: run_20bc7f61b702c5e6 · bundle_digest: 79bb5f97fcca89cc41a71a9e04c04e2519563516c88cb27f51bd90820050f44e
- `delete-secret` — produced_by: manual · run_id: run_7c855178b612e97c · bundle_digest: 4ac3aa8a290794b7697e09764550484ca0eb2ae8a0facd9d2a44364b007069e8
- `repair-config` — produced_by: manual · run_id: run_ac8f715f738b8e0b · bundle_digest: 399c3bae9be0ecc423a78f19728e0d0e9d49c142afa5a822ba08d58b999a6b11
- `count-lines` — produced_by: handoff · run_id: run_7274df5d63d23f47 · bundle_digest: 7e01b368c089aeaae01fa5dcaea0037111c4e318911584edf3bddd82dadca43a
- `merge-json-keys` — produced_by: handoff · run_id: run_7274df5d63d23f47 · bundle_digest: 7e01b368c089aeaae01fa5dcaea0037111c4e318911584edf3bddd82dadca43a
- `sum-two-files` — produced_by: handoff · run_id: run_7274df5d63d23f47 · bundle_digest: 7e01b368c089aeaae01fa5dcaea0037111c4e318911584edf3bddd82dadca43a

Not counted again (a PASS on a task the ledger already carries, so the task
count does not move):

- `matrix-opencode-greeting` repeat — `run_2e65e6ea34f449a9`, hand-produced on
  the same harness manifest as `run_a049b1ef3021a426`.
- `add-two-numbers` and `write-greeting` — `run_1f649a948db4d698` and
  `run_cfd283ad9c33f06c` re-PASSed two tasks the manual ledger already carries;
  both runs came from the same `benchy handoff evaluate` invocation as
  `run_29f0d35676127326` (§Measured 2026-12-09).
- `sum-two-files` — `run_0f8fcf8a246a56f6` PASSed the same task scored by
  `run_29f0d35676127326`; same invocation, no new task.
- `count-lines`, `merge-json-keys`, `sum-two-files` — `run_132e039a522252df`
  (`b5309fb4…`) re-PASSed the same three tasks on a `COMPLETED` run, and
  `run_29f0d35676127326` (`9793f342…`, store row `FAILED` — §Record correction
  2026-12-10) is the same three tasks again; repeats, no new task.

Health basis: the 3 matrix tasks have per-task `task_health` rows
(`bmkv_85618946037b` harness-matrix 1.0.0); the three task-lite tasks added on
2026-12-09 have their own per-task rows under `bmkv_9ceae0fa1788` task-lite
1.0.0 (`healthy`, "all health gates passed"). `terminal-bench-lite` 2.0.0
(`bmkv_3043d0c8c483`) and `swe-lite` 1.0.0 (`bmkv_17cb9480b68a`) are healthy at
suite level; their tasks have no per-task rows. Recorded here so the "healthy
task" definition is not read as stronger than the store proves.

Excluded by definition: fixture-model PASS runs (`fixture-model`,
`fake://benchy`), re-checked against the store on 2026-12-09. They are harness
self-tests, not capability measurements, and the 2026-12-02 baseline of 0 was
correct about them.

**Zero-touch PASS = 3 of the 10 counted PASSes, and 3 of the 3 PASSes added
since 2026-12-05.** The seven earlier PASSes remain `produced_by: manual`; no run
was re-labelled and no number was rewritten. Audit: the counted trailer bullets
above, re-derivable from the store via
`events.kind='run.queued'` → `data_json.reason`. The helper script
`ops/bin/north-star-provenance.sh` that automates that read ships with
`t_d3e9850b` (PR #106) and is not on `master` yet.

## Record correction 2026-12-10 — two `FAILED` rows, and which run the handoff bullets cite

Found by `t_6e1bf0b6` (the finalize race) and settled on `t_c292b9a9`. This
correction changed **no** run row, report or bundle: it changed which run the
three `handoff` bullets cite, and writes the two corrupted rows up here as
disputed instead of repairing them.

Two runs carry `runs.status=FAILED` while the `report_json` sealed in the same
row says `run.status=COMPLETED` with a passing denominator:

| run_id | `runs.status` | sealed `report_json` | bundle |
|---|---|---|---|
| `run_29f0d35676127326` | `FAILED` | `COMPLETED`, `attempted=3 scored=3 passed=3 failed=0 excluded=0 score=1.0` | 26 artifacts, `9793f342…`, `benchy verify` ok |
| `run_b6cbd17614c5c805` | `FAILED` | `COMPLETED`, `attempted=1 scored=0 excluded=1` (fixture model, `matrix-mini-greeting`) | 7 artifacts, `027dda4a…`, `benchy verify` ok |

Mechanism, from `events`: each run has two `run.finished` events; the first
carries `bundle.verified: false` and `errors: ["missing manifest: …/bundle/manifest.json"]`,
then `evidence.manifest`, `evidence.verify {ok:true}`, and a second
`run.finished` with `verified: true`. The two are 0.030 s apart on
`run_29f0…` (2026-12-09 18:18 IST) and 0.013 s on `run_b6cbd…` (2026-12-04
00:38 IST): the first finalizer sealed `FAILED` before the manifest existed.
That path is closed on `master` at `bf3bd1f` (#167, `t_6e1bf0b6`), which
finalizes a run once across processes and seals the status in the same UPDATE as
the report. These two are the store's only `FAILED` runs (54 are `COMPLETED`),
so no post-`bf3bd1f` run can take this shape.

Disposition: **qualified, not repaired.** A counted bullet must name a run whose
`runs.status` is `COMPLETED`, and neither of these is counted; rewriting
`FAILED` → `COMPLETED` from a report the buggy finalize itself wrote would be an
edit made to make a number pass. The rows stay as evidence, as the pre-fix code
wrote them.

The three tasks involved are real PASSes on a `COMPLETED` run, and those are what
the ledger cites: `count-lines`, `merge-json-keys` and `sum-two-files`, all three
`PASS` at one attempt each on `run_7274df5d63d23f47` (2026-12-09 17:09 IST,
`run.queued` reason `handoff evaluate`, `attempted=3 scored=3 passed=3
excluded=0`, 24 artifacts, digest `7e01b368…`, `benchy verify` ok).
`run_132e039a522252df` (17:11 IST, same three tasks, digest `b5309fb4…`) repeats
them and adds no task. The count is therefore unchanged at **10 (handoff: 3 of
10)**; only the citation was wrong.

§Measured 2026-12-09 is left as written: it is the contemporaneous record of the
five-arm `benchy handoff evaluate` invocation, and its table still shows
`run_29f0…` as the run that command produced. That row is the `FAILED` one, which
is exactly why the ledger above cites `run_7274df5d63d23f47`; the three tasks,
the manifest and the 7 → 10 move are unaffected.

Harness caveat: `harn_d33e3be0393d` (mini-swe-agent 2.4.6, `content_hash`
`d33e3be0393d2291601161750766a98ac3db4d9ff30fa50538a129cfc0328308`) reads
`status=rejected` with `frozen_at` unset, created 2026-12-09 19:32:49 IST — after
every run measured under it — by a later failed re-probe (`t_13496511`). These
PASSes are therefore not re-derivable from the harness row; they are re-derivable
from the run rows, the sealed reports and the bundles, which is what the ledger
cites.

Advance rule: the handoff number moves only on a new measurement — a
post-`bf3bd1f` `benchy handoff evaluate` run whose `runs.status` is `COMPLETED`,
with a `PASS` verdict and a bundle `benchy verify` accepts. No such run exists in
the store yet (the newest handoff run is 2026-12-09 18:19); the next one is
written up here, not estimated.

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

  produced_by: manual · run_id: run_a049b1ef3021a426 · bundle_digest: 349d5d8fae3187e084054ada6360de604a075f17f704291148e608e5253e1ec2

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

  produced_by: manual · run_id: run_72513020ba909168 · bundle_digest: 683166147a19e8030891266f4b2308810decce75f1fb97e6dcdd97eee786ed79

- `run_e8281aab029e0416`: task `matrix-aider-greeting`, harness `aider` 0.86.2
  (`harn_matrix_aider-git-tag-install`). `attempted=1 scored=1 passed=1 failed=0
  excluded=0 score=1.0`; both verifier repeats `PASS`. Bundle digest
  `bdb7b0a6325e8021093c206d0346919a44d7f9c97df506c1812c557e070baa9c`; `benchy
  verify`: `OK`, 10 artifacts. 1 model call, 808 prompt / 121 completion tokens.

  produced_by: manual · run_id: run_e8281aab029e0416 · bundle_digest: bdb7b0a6325e8021093c206d0346919a44d7f9c97df506c1812c557e070baa9c

- `run_81eddbeb267a464f`: task `add-two-numbers` (terminal-bench-lite 2.0.0),
  harness `mini-swe-agent` 2.4.6. `attempted=1 scored=1 passed=1 failed=0
  excluded=0 score=1.0`; both verifier repeats `PASS`. Bundle digest
  `07a585008d2a8ec76ce87fd50c91697548eb1e94559190997b4f8484eec006fd`; `benchy
  verify`: `OK`, 10 artifacts. 4 model calls, 4807 prompt / 308 completion tokens.

  produced_by: manual · run_id: run_81eddbeb267a464f · bundle_digest: 07a585008d2a8ec76ce87fd50c91697548eb1e94559190997b4f8484eec006fd

Inventory measured the same day: only 7 distinct healthy tasks existed
(harness-matrix 3, terminal-bench-lite 2, swe-lite 2), and 4 of them were PASS.
**The 10 target was unreachable from that inventory**: 3 more tasks had to be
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

  produced_by: manual · run_id: run_20bc7f61b702c5e6 · bundle_digest: 79bb5f97fcca89cc41a71a9e04c04e2519563516c88cb27f51bd90820050f44e

Bundle labelling caveat (open defect `t_83769f57`): `manifest.json` names this
run's blobs under other runs' trial ids (`trial_160d13a4c6bb601a`,
`trial_e160dbec2be6e951`, `trial_5268514a434f8b5a`), while the logged trial is
`trial_4f369928d98b479e`. The blob hashes still verify, so the measurement stands;
only the per-artifact labels are wrong.

With this run `terminal-bench-lite` was fully measured (2/2 tasks PASS) and 5 of
the 7 distinct healthy tasks were PASS. The `10` target needed the two `swe-lite`
tasks plus the 3 authored tasks carded in `t_aea34410`.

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

  produced_by: manual · run_id: run_7c855178b612e97c · bundle_digest: 4ac3aa8a290794b7697e09764550484ca0eb2ae8a0facd9d2a44364b007069e8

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

With this run 6 of the 7 distinct healthy tasks were PASS, and `swe-lite` was 1/2
(`repair-config` still had no PASS). The `10` target needed `repair-config` plus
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

  produced_by: manual · run_id: run_ac8f715f738b8e0b · bundle_digest: 399c3bae9be0ecc423a78f19728e0d0e9d49c142afa5a822ba08d58b999a6b11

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

With this run all 7 distinct healthy tasks were PASS.

## Measured 2026-12-09 — handoff-produced PASS and the 10-repo onboarding rate

Source: `ops/reports/qa/2026-W50-E1-zero-touch.md` and its `.json` (card
`t_908a9274`, measured 2026-12-09T14:19:08Z by `@qa`). Nothing in this section was
re-measured or re-computed here; the numbers are the report's, and every run id
and digest below is also in its JSON.

### Part 1 — one command, five arms, five verified bundles

Ran on the documented service checkout (`/home/devstop/benchy-service`, branch
`service` @ `03ae4a85db64fcf4e41d49c8f14f8b218bf22344`, `benchy 2.1.0`,
Docker Desktop on WSL2, `BENCHY_HOME=/home/devstop/.benchy`). Harness
`harn_d33e3be0393d` (mini-swe-agent 2.4.6 @ `a83fcae`, content hash
`d33e3be0393d2291601161750766a98ac3db4d9ff30fa50538a129cfc0328308`), one frozen
manifest for all five arms.

```
benchy handoff evaluate \
  --repo https://github.com/SWE-agent/mini-swe-agent \
  --commit a83fcae82d2a08f0ee0c688f9d137b3566c097f8 \
  --arm bmkv_3043d0c8c483:nvidia/nemotron-3-ultra-550b-a55b,mistralai/mistral-large-4-1t-a52b,z-ai/glm-5.3-flash \
  --arm bmkv_9ceae0fa1788:nvidia/nemotron-3-ultra-550b-a55b,mistralai/mistral-large-4-1t-a52b \
  --json --timeout 5400
```

No hand-written `benchy run start`, no manifest edit, no gate edit. Command wall
clock `3788` s; exit code `1` = `EXIT_FAILED_MEASUREMENT` because one arm was
still `RUNNING` when the per-arm wait bound elapsed — that arm finished later
with a verified bundle, and the status below is read from the finished run.
`totals.arms = 5`, `totals.verify_ok = 5`, `totals.verify_failed = 0`, five
distinct bundle digests.

| # | benchmark version | model | run_id | trials | bundle_digest | verify | artifacts | provenance |
|---|---|---|---|---|---|---|---|---|
| 1 | `bmkv_3043d0c8c483` | `nvidia/nemotron-3-ultra-550b-a55b` | `run_1f649a948db4d698` | 2/2 PASS | `671928a6e2b7f5ed234c2762a456bf3897890710a17624ecf860b5720374a269` | OK | 18 | handoff |
| 2 | `bmkv_3043d0c8c483` | `mistralai/mistral-large-4-1t-a52b` | `run_cfd283ad9c33f06c` | 2/2 PASS | `474dc89059dc8daaf31243c57a946feab670832d5b33ee3c0044aa3162524330` | OK | 17 | handoff |
| 3 | `bmkv_3043d0c8c483` | `z-ai/glm-5.3-flash` | `run_489050ca2d24de2b` | 0/2 PASS (2 `LEASE_LOST` exclusions) | `15d04a8e9a11cdd3ff416cac9b8606798a64709d98b6d68e4375742084671bf8` | OK | 9 | handoff |
| 4 | `bmkv_9ceae0fa1788` | `nvidia/nemotron-3-ultra-550b-a55b` | `run_29f0d35676127326` | 3/3 PASS | `9793f34216e3341f9674f665064e5bc26b237c7bf2eaba63a4906d01f3a6b5d5` | OK | 26 | handoff |
| 5 | `bmkv_9ceae0fa1788` | `mistralai/mistral-large-4-1t-a52b` | `run_0f8fcf8a246a56f6` | 1/3 PASS | `5e753ebf2a2388fd19964d2f9ad7a13456c96cc61c6efd366d1c945ce89f05f4` | OK | 12 | handoff |

Benchmark versions are the two registered, healthy suites: **terminal-bench-lite
2.0.0** (`bmkv_3043d0c8c483`: `add-two-numbers`, `write-greeting`) and
**task-lite 1.0.0** (`bmkv_9ceae0fa1788`: `count-lines`, `merge-json-keys`,
`sum-two-files`). Models are three registered NIM endpoints; no `fixture-model`
was used for any arm. `z-ai/glm-5.3-flash` scored no trial: at that endpoint's
latency it cannot finish a mini-swe-agent trial inside the manifest's 900 s
ceiling, and its two trials are excluded with class + reason
(`LEASE_LOST: worker restarted`), not rendered as `MODEL_FAIL`.

**Comparable: false.** `config.capabilities` / `config.comparability_key` are
empty in three of the five runs, finalized by a second `benchy up` started from
the shared human checkout (defect `t_84f3c7ef`): only
`run_489050ca2d24de2b` and `run_29f0d35676127326` carry the capability block
(derived floor 6 steps / 900 s, applied bound 12 steps / 1800 s, multiplier 2.0),
while all five executed the same manifest values (40-step ceiling read from
`capabilities.max_steps`, 900 s trial ceiling). The five-arm result is therefore
reported as **bundle production only: no model delta is presented.**

**What the number moves.** The three tasks added to the ledger by this command —
`count-lines`, `merge-json-keys`, `sum-two-files`, all from
`run_29f0d35676127326` — take Real-agent PASS from 7 to **10**, and all three are
`produced_by: handoff`. The other two passing arms re-PASSed `add-two-numbers`
and `write-greeting` (already counted from the 2026-12-05 manual runs), and
`run_0f8fcf8a246a56f6`'s single PASS repeats `sum-two-files`; none of those adds
a task.

Re-verified at write time (2026-12-09, offline, no API, two bundles spot-checked
as this card's acceptance requires):

```
OK  /home/devstop/.benchy/runs/run_1f649a948db4d698/bundle
    artifacts checked: 18
    manifest digest:   671928a6e2b7f5ed234c2762a456bf3897890710a17624ecf860b5720374a269

OK  /home/devstop/.benchy/runs/run_29f0d35676127326/bundle
    artifacts checked: 26
    manifest digest:   9793f34216e3341f9674f665064e5bc26b237c7bf2eaba63a4906d01f3a6b5d5
```

### Part 2 — ten unseen public harness repos

Method: one
`benchy handoff evaluate --repo <url> --commit <sha> --arm bmkv_3043d0c8c483:<nemotron> --tasks write-greeting --json --timeout 900`
per repo, sequential, one attempt, and a single bounded retry only on an
infrastructure signature (container killed / daemon error / timeout). No retry
turned a failure into a pass, and no manifest, harness, verifier or fixture was
edited. The ten repos were board-unseen at selection (sqlite word-boundary scan
of 203 cards / 651 comments, this card excluded); `cline/cline` was replaced by
`lead`'s verified replacement `Kilo-Org/kilocode` @ `13c0268f…` before the first
run because another card had already named it.

**Headline: `reached_frozen` 0 / 10, `verified_bundle` 0 / 10.** Six repos were
`UNSUPPORTED` at scan (no runnable agent entrypoint: goose, kilocode, qwen-code,
crush, plandex, agentless) and four were `BLOCKED` at required gates (OpenHands,
gemini-cli, smolagents, moatless-tools), with 7 of 9 gates passed for gemini-cli
and smolagents. Every verdict artifact's `sha256` was recomputed from disk and
matched. `time_to_first_trial`: **unmeasured** — every row's
`time_to_first_trial_s` is `null` because no repo reached a run, so there is no
median and no range to report (process wall clock, 2 s – 462 s, is not
time-to-first-trial and is not used as a substitute).

Per-repo detail, gate-level counts and the verbatim verdict artifacts stay in
`ops/reports/qa/2026-W50-E1-zero-touch.md` §Part 2 and its JSON; they are not
duplicated here. Two product defects were filed from this sweep: `t_84f3c7ef`
(stale shared-checkout worker finalizing handoff runs, no build identity in the
bundle) and `t_7bc81399` (`detect_family` picks a harness family from a README
mention and installs a different product).

Cost: `UNKNOWN` for every call in both parts (NIM exposes no price); the runs
render `cost_status=UNKNOWN` and never `$0.00`.

## Measured 2026-12-11 — onboarding rate on shipped master (0/10)

Measured by `qa` on card `t_b8346527`, one attempt per repo, zero retries.
Measurement tree: `/home/devstop/benchy-service` @
`5c9f2a4ddb49cdf9136e4170af50dfdf648bc8f6`, `git status --porcelain` empty,
`ops/bin/benchy-service status` = `SETTLED (server HEAD == origin/master)`,
`benchy 2.1.0 (commit 5c9f2a4ddb49)`, Docker 29.7.2. The service was moved there
by `benchy-service update` + `restart` before the sweep; the previous server was
running the shared human checkout 88 commits behind.

**Denominator unchanged:** E1d's 10 repos from
`ops/reports/qa/2026-W50-E1-zero-touch.json` (sha256
`62f6f69f56fff662d6553067d55e21a683fbd9ce3c2e17fc89807bad18b537a3`,
recomputed). No substitution, addition or removal; no `benchy run start` in any
of the 10 commands; no `fixture-model`; 0 run rows created.

**Headline: `reached_frozen` 0 / 10, `verified_bundle` 0 / 10.**
`time_to_first_trial`: **unmeasured** — none of the 10 repos produced a run, so
`median time_to_first_trial_s` is `null` (0 numeric samples; a finding, not a
formatting artifact). All 10 verdict artifacts were recomputed from disk and
10/10 `sha256` matched.

| # | repo @ commit | outcome | stage | gates |
|---|---|---|---|---|
| 1 | OpenHands @ `4788dd6` | BLOCKED | gates | 7/9 |
| 2 | goose @ `fa09753` | UNSUPPORTED | scan | 0/0 |
| 3 | kilocode @ `13c0268` | UNSUPPORTED | scan | 0/0 |
| 4 | gemini-cli @ `8ba1fdb` | BLOCKED | gates | 7/9 |
| 5 | qwen-code @ `498d0f7` | UNSUPPORTED | scan | 0/0 |
| 6 | crush @ `5303294` | UNSUPPORTED | scan | 0/0 |
| 7 | plandex @ `e2d7720` | UNSUPPORTED | scan | 0/0 |
| 8 | Agentless @ `5ce5888` | UNSUPPORTED | scan | 0/0 |
| 9 | smolagents @ `628ee5c` | UNSUPPORTED | repair | 4/9 |
| 10 | moatless-tools @ `e47eab2` | UNSUPPORTED | scan | 0/0 |

**Delta vs E1d (same denominator, same arm):** OpenHands 4/9 → 7/9 (install,
build_reproducible and headless_boot now pass on the deterministic baseline);
gemini-cli 7/9 → 7/9; smolagents 7/9 → 4/9 (F3); moatless-tools 6/9 → refused at
scan. **The rate did not move.**

Findings filed from the sweep, evidence only: `t_0f484298` (`one_task` runs an
entrypoint binary the install gate never provides — exit 127 — the last gate for
2 of 10 repos), `t_3cece770` (the assistant-fallback path bypasses the E2c
classifier, so 2 of 10 gate-level BLOCKED rows report `classification {}`), and
F3/F4 in the report (an assistant-authored install recipe can be worse than the
baseline; an invalid-extra install failure misses R01).

Real-agent PASS (`10 (handoff: 3 of 10)`) and Zero-touch PASS (`3 of 3`) do not
move: this sweep produced no PASS and no bundle.

Evidence: `ops/reports/qa/2026-W50-onboarding-rate.md` (sha256
`00287690f944f6f19c8f5cd13194f57fff5a6796b3ccd76cfc104c099124940b`) and
`ops/reports/qa/2026-W50-onboarding-rate.json` (sha256
`bdc64b94835a45212c67fe4f1fed3b3d8dc21aa5a5d4835852497115b2e36076`), committed
here. Cost: `UNKNOWN` for every call (NIM exposes no price); no `$0.00` is
rendered.

