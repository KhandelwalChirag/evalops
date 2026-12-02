# North star

Six numbers decide priority. Nothing else is a reason to start work.

| Metric | Definition | Baseline 2026-12-02 | Target |
|---|---|---|---|
| Verified trial | A trial with a bundle that `benchy verify` accepts | demo only | every scored trial |
| Real-agent PASS | Scored PASS on a healthy task with a real model | 0 | 1, then 10 |
| Onboarding success | Unseen repos that reach a frozen manifest without a human fix | unmeasured | >70% |
| Time to first trial | Repo URL → first completed trial | unmeasured | <15 min |
| Exclusion integrity | Exclusions with class + reason + evidence | enforced by tests | 100% |
| External proof | Public repos onboarded / case studies with bundles | 0 | 3 / 1 |

Secondary: CI green on `master` for 14 consecutive days; cost status known or
explicitly unknown for 100% of calls; zero silent exclusions.

Update this file when a number is measured. Never estimate a metric and present
it as measured.
