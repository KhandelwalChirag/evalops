# North star

Six numbers decide priority. Nothing else is a reason to start work.

| Metric | Definition | Latest measurement (date, evidence) | Target |
|---|---|---|---|
| Verified trial | A trial with a bundle that `benchy verify` accepts | demo only (2026-12-02) | every scored trial |
| Real-agent PASS | Scored PASS on a healthy task with a real model | 1 (2026-12-04, `run_a049b1ef3021a426`) | 1, then 10 |
| Onboarding success | Unseen repos that reach a frozen manifest without a human fix | unmeasured | >70% |
| Time to first trial | Repo URL → first completed trial | unmeasured | <15 min |
| Exclusion integrity | Exclusions with class + reason + evidence | enforced by tests | 100% |
| External proof | Public repos onboarded / case studies with bundles | 0 (2026-12-02) | 3 / 1 |

The third column used to be frozen at `Baseline 2026-12-02`. It now records the
latest measurement and the date (and run) it came from, so a measured value
replaces a stale baseline without being confused with the target. A row that
still says `unmeasured` has no measurement behind it.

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

The 2026-12-02 baseline of 0 was correct: the only earlier PASS
(`run_007b49a308eef640`) ran `mep_benchy_fake::fixture-model` (`fake://benchy`), which
is not a real model. Still unmeasured: time to first trial, onboarding success, and
the "every scored trial" verified-bundle target (this is 1 trial, not a rate).
