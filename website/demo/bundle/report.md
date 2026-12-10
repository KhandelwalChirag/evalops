# Benchy report — run_23fe005c6ed29ce3

**Status:** COMPLETED  
**Harness:** `harn_a676d0b8f506`  
**Benchmark:** `bmkv_3043d0c8c483`  
**Runtime:** docker (isolated)  
**Spec hash:** `f94344dabdd8f3ce6386f3e94b60a3634c361f5396c9b702b16eebf3e8cd5198`

## Security posture

- Runtime: **docker** (isolated Docker boundary)
- Agent egress: **docker-bridge** — enforcement=docker-bridge (custom bridge + controlled DNS + metadata pinned to loopback). Destination filtering is modeled by the policy checker and audited as policy.denied; host iptables/NAT kernel enforcement is not installed on this box (see HostNatAdapter seam).
- Verifier network: **none** — kernel-isolated (no interface/route)
- Docker isolation: True; metadata hosts pinned: True

## Score with denominator integrity

| attempted | scored | passed | failed | excluded | score |
|---:|---:|---:|---:|---:|---:|
| 2 | 2 | 2 | 0 | 0 | 100.0% |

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
| `trial_139552d9886f70b6` | $0.0001 | 64 | 21 | 5.534s |
| `trial_aabe43ad77dda66f` | $0.0001 | 67 | 24 | 5.522s |

- Budget: spent $0.0002 of $5.0000 (remaining $4.9998)

## Verifier repeatability

- Repeats per scored trial: 2
- Verifier-unstable trials: 0
  - `trial_139552d9886f70b6`: 2/2 PASS (scored)
  - `trial_aabe43ad77dda66f`: 2/2 PASS (scored)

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
benchy run start --harness harn_a676d0b8f506 --benchmark bmkv_3043d0c8c483 --tasks add-two-numbers,write-greeting --model mep_benchy_fake::fixture-model --trials 1
```

_Reproduction uses the same frozen manifest, benchmark digest, model id, and verifier contract. Model output is not expected to be byte-identical._
