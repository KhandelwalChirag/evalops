# Benchy report — run_b4911f89ee851b69

**Status:** COMPLETED  
**Harness:** `harn_a676d0b8f506`  
**Benchmark:** `bmkv_3043d0c8c483`  
**Runtime:** process (local process)  
**Spec hash:** `32f1a1b0e9308b136caabae923d732bb39d9870bf33ce9b37bd0871ac1eedacb`

## Security posture

- Runtime: **process** (not a security boundary)
- Agent egress: **modeled** — Local process runtime shares the host network and filesystem limits are ulimits only; it is not an egress or isolation boundary. Use Docker mode for untrusted harnesses.
- Verifier network: **host** — Local process runtime shares the host network and filesystem limits are ulimits only; it is not an egress or isolation boundary. Use Docker mode for untrusted harnesses.
- Docker isolation: False; metadata hosts pinned: False

## Score with denominator integrity

| attempted | scored | passed | failed | excluded | score |
|---:|---:|---:|---:|---:|---:|
| 2 | 2 | 2 | 0 | 0 | 100.0% |

## Trial timeouts

- Run wall-clock budget: **900s**; per-run override: none; hard ceiling: 28800s
- Precedence: run override → task-declared agent timeout → harness manifest timeout → default, then clamped by the run budget and ceiling.

| trial | task | effective | source | task | manifest | clamped by |
|---|---|---:|---|---:|---:|---|
| `trial_3def6c92159187c4` | add-two-numbers | 900s | manifest | — | 900 | — |
| `trial_a1f1dfebb4ed8fe3` | write-greeting | 900s | manifest | — | 900 | — |

## Per-task

| task | trials | pass | fail | excluded | attempts | cost |
|---|---:|---:|---:|---:|---:|---:|
| add-two-numbers | 1 | 1 | 0 | 0 | 1 | $0.0001 |
| write-greeting | 1 | 1 | 0 | 0 | 2 | $0.0001 |

## Cost truth

- Evaluated agent: **$0.0002** (2 calls, 131 prompt / 45 completion tokens)
- Benchy internal agents: $0.0000
- Unknown-price calls: 0
- all model calls had a recorded price

### Cost dashboard

- Evaluated vs internal: $0.0002 (100.0%) vs internal $0.0000 (0.0%) = total $0.0002
- Estimate accuracy: **within 2x** (actual $0.0002 vs estimate $0.0090) — estimate $0.0090 vs actual $0.0002, ratio 0.024556, delta -97.54%
- Tokens: 176 total (131 prompt / 45 completion), avg 88.0/trial

| task | trials | cost | cost/trial | tokens/trial | share |
|---|---:|---:|---:|---:|---:|
| add-two-numbers | 1 | $0.0001 | $0.0001 | 85.0 | 48.0% |
| write-greeting | 1 | $0.0001 | $0.0001 | 91.0 | 52.0% |

| trial | cost | prompt | completion | duration |
|---|---:|---:|---:|---:|
| `trial_3def6c92159187c4` | $0.0001 | 64 | 21 | 4.672s |
| `trial_a1f1dfebb4ed8fe3` | $0.0001 | 67 | 24 | 1.59s |

- Budget: spent $0.0002 of $5.0000 (remaining $4.9998)

## Verifier repeatability

- Repeats per scored trial: 2
- Verifier-unstable trials: 0
  - `trial_3def6c92159187c4`: 2/2 PASS (scored)
  - `trial_a1f1dfebb4ed8fe3`: 2/2 PASS (scored)

## Recovery and automation audit

- Retries: 1  Restarts: 1  Escalations: 0  Pauses: 0  Checkpoint rejections: 0
- `RESTART_TRIAL` (guardian): INFRA_SANDBOX: planted OOM killed the agent sandbox; attempt 1 failed, restarting in a fresh sandbox

## Integrity signals

- Silent exclusions: **0**
- Unknown price rendered as known zero: **0**
- Tampered paths: none
- All terminal trials have evidence: **True**

## Reproduce

```bash
benchy verify <bundle-dir>
benchy run start --harness harn_a676d0b8f506 --benchmark bmkv_3043d0c8c483 --tasks add-two-numbers,write-greeting
```

_Reproduction uses the same frozen manifest, benchmark digest, model id, and verifier contract. Model output is not expected to be byte-identical._
