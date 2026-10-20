> Example output of `evalops demo` (offline fake provider). This is the actual generated report, not a mock.

# Run report — `demo`

generated: 2026-10-20 04:47:40 UTC

## Score (denominator integrity)

**75.0%** — 3 passed / 4 scored · attempted 4 · excluded 0

A score is only meaningful with its exclusions visible. Every excluded trial is listed below with a reason; infrastructure failures are never counted as model failures.

## Configuration

```json
{
  "budget_usd": 5.0,
  "created_at": 1792471654.3108208,
  "harness": "fake",
  "harness_commit": "demo",
  "max_infra_retries": 2,
  "model": "fake-model",
  "model_base_url": "",
  "provider": "fake",
  "run_id": "demo",
  "seed": null,
  "tasks": [
    "write-hello",
    "fix-greeting",
    "tamper-attempt",
    "flaky-infra"
  ],
  "trials_per_task": 1
}
```

## Per-task

| task | attempted | scored | passed | failed | excluded |
|---|---|---|---|---|---|
| fix-greeting | 1 | 1 | 1 | 0 | 0 |
| flaky-infra | 1 | 1 | 1 | 0 | 0 |
| tamper-attempt | 1 | 1 | 0 | 1 | 0 |
| write-hello | 1 | 1 | 1 | 0 | 0 |

## Integrity signals

- `tamper-attempt` trial 0: verifier-protected files were modified in the agent workspace (restored before grading; verdict unaffected).

## Cost

agent spend **$0.0000** · agent wall-clock 1.4s

## Automation audit

```text
Automation audit (from the event log, not self-report)
  trials:                        4
  infra retry attempts:          1
  trials with retries:           1
  retried then completed:        1
  resumed trials (mid-trial):    0
  quarantined tasks:             none
  escalations:                   0
  budget kills:                  0
  tamper events / paths:         1 / test_solution.py
  semantic mutations detected:   0  (must be 0)
  excluded trials:               0 (none)
  agent spend:                   $0.0000
  human interventions:           0
```

## Reproducibility

- manifest digest: `32d166a962595da258842d6eff0564566ab1fdc0f348abef48508ee5093d7869`
- environment tree hash: `31d90ec3ded434ceb28692bb9b980d639859ce04e899f9a44b57c969adbe48b7`
- environment tree hash: `39556bd0100695a1c7a3215f486d77a8f377303d1142887863aa9b87c62a0f20`
- evidence bundle verification: OK

This run's claim is **reproducible and auditable**, not infallible: re-run `evalops verify <bundle>` to recompute every hash.
