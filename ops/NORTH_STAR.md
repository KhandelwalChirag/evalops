# North star

Six numbers decide priority. Nothing else is a reason to start work.

| Metric | Definition | Baseline 2026-12-02 | Target |
|---|---|---|---|
| Verified trial | A trial with a bundle that `benchy verify` accepts | demo only | every scored trial |
| Real-agent PASS | Scored PASS on a healthy task with a real model | 0 | 4 (2026-12-05) → 10 |
| Onboarding success | Unseen repos that reach a frozen manifest without a human fix | unmeasured | >70% |
| Time to first trial | Repo URL → first completed trial | unmeasured | <15 min |
| Exclusion integrity | Exclusions with class + reason + evidence | enforced by tests | 100% |
| External proof | Public repos onboarded / case studies with bundles | 0 | 3 / 1 |

Secondary: CI green on `master` for 14 consecutive days; cost status known or
explicitly unknown for 100% of calls; zero silent exclusions.

Update this file when a number is measured. Never estimate a metric and present
it as measured.

## Measured 2026-12-04 — first real-agent PASS

`run_a049b1ef3021a426`: task `matrix-opencode-greeting`, harness `opencode` 1.19.5,
model `mep_12a5eb9b944e::nvidia/nemotron-3-ultra-550b-a55b` (provider `nvidia-nim`,
Docker runtime, 1 trial / 1 attempt / 0 retries). `status=COMPLETED`,
`scored=1 passed=1 failed=0 excluded=0 score=1.0`, `exclusions=[]`. Verifier ran
twice with identical `sha256`, gateway statuses `[200,200,200]`. Bundle digest
`349d5d8fae3187e084054ada6360de604a075f17f704291148e608e5253e1ec2`, `benchy verify`
offline: `OK`, 10 artifacts checked. Cost is `UNKNOWN` — the endpoint exposes no
price, and it was not rendered as $0.00.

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
