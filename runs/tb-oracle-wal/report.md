# Run report — `tb-oracle-wal`

generated: 2026-10-20 05:25:01 UTC

## Score (denominator integrity)

**0.0%** — 0 passed / 1 scored · attempted 1 · excluded 0

A score is only meaningful with its exclusions visible. Every excluded trial is listed below with a reason; infrastructure failures are never counted as model failures.

## Configuration

```json
{
  "budget_usd": 5.0,
  "created_at": 1792473619.473578,
  "harness": "oracle",
  "harness_commit": "unknown",
  "max_infra_retries": 1,
  "model": "unknown",
  "model_base_url": "",
  "provider": "docker",
  "run_id": "tb-oracle-wal",
  "seed": null,
  "tasks": [
    "wal-recovery-ordering"
  ],
  "trials_per_task": 1
}
```

## Per-task

| task | attempted | scored | passed | failed | excluded |
|---|---|---|---|---|---|
| wal-recovery-ordering | 1 | 1 | 0 | 1 | 0 |

## Cost

agent spend **$0.0000** · agent wall-clock 279.6s

## Automation audit

```text
Automation audit (from the event log, not self-report)
  trials:                        1
  infra retry attempts:          0
  trials with retries:           0
  retried then completed:        0
  resumed trials (mid-trial):    0
  quarantined tasks:             none
  escalations:                   0
  budget kills:                  0
  tamper events / paths:         0 / none
  semantic mutations detected:   0  (must be 0)
  excluded trials:               0 (none)
  agent spend:                   $0.0000
  human interventions:           0
```

## Reproducibility

- manifest digest: `ca03fce43094f00fc18746147a99bb92c1b29d5096346fb4229534c321100311`
- environment tree hash: `9b19b1bb94fec11bd58996869a9913302736c57c54a29f621fa1c1674ff23a57`
- evidence bundle verification: OK

This run's claim is **reproducible and auditable**, not infallible: re-run `evalops verify <bundle>` to recompute every hash.
