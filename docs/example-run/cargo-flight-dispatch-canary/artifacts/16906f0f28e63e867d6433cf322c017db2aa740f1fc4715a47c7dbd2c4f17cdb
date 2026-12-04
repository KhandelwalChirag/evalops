# Benchy report — run_f76354d9ed14a6e5

**Status:** COMPLETED  
**Harness:** `harn_cce1deee8652`  
**Benchmark:** `bmkv_3f95ce4ee42b`  
**Runtime:** docker (isolated)  
**Spec hash:** `556471585e01db962c539fc78b956cdfaeeb9c5ba37f1254b3f6a72c143f3e8c`

## Security posture

- Runtime: **docker** (isolated Docker boundary)
- Agent egress: **docker-bridge** — enforcement=docker-bridge (custom bridge + controlled DNS + metadata pinned to loopback). Destination filtering is modeled by the policy checker and audited as policy.denied; host iptables/NAT kernel enforcement is not installed on this box (see HostNatAdapter seam).
- Verifier network: **none** — kernel-isolated (no interface/route)
- Docker isolation: True; metadata hosts pinned: True

## Score with denominator integrity

| attempted | scored | passed | failed | excluded | score |
|---:|---:|---:|---:|---:|---:|
| 1 | 1 | 0 | 1 | 0 | 0.0% |

## Per-task

| task | trials | pass | fail | excluded | attempts | cost |
|---|---:|---:|---:|---:|---:|---:|
| cargo-flight-dispatch | 1 | 0 | 1 | 0 | 1 | $0.0000 |

## Cost truth

- Evaluated agent: **unknown** (27 calls, 548581 prompt / 21300 completion tokens)
- Benchy internal agents: $0.0000
- Unknown-price calls: 27
- at least one model call had no known price; cost is reported as unknown, not $0.00

### Cost dashboard

- Evaluated vs internal: $0.0000 (0.0%) vs internal $0.0000 (0.0%) = total $0.0000
- Estimate accuracy: **unknown** (plan had no cost estimate (unknown price or no estimate); actual is reported as observed) — estimate unknown vs actual $0.0000
- Tokens: 569881 total (548581 prompt / 21300 completion), avg 569881.0/trial
- Unknown-price spend: 27 calls — at least one call had no known price; evaluated_usd is observed spend only, not the true total

| task | trials | cost | cost/trial | tokens/trial | share |
|---|---:|---:|---:|---:|---:|
| cargo-flight-dispatch | 1 | $0.0000 | $0.0000 | 569881.0 | 0.0% |

| trial | cost | prompt | completion | duration |
|---|---:|---:|---:|---:|
| `trial_35853471496bf137` | $0.0000 | 548581 | 21300 | 419.311s |

- Budget: spent $0.0000 of $10.0000 (remaining $10.0000)

## Verifier repeatability

- Repeats per scored trial: 2
- Verifier-unstable trials: 0
  - `trial_35853471496bf137`: 0/2 PASS (scored)

## Recovery and automation audit

- Retries: 0  Restarts: 0  Escalations: 0  Pauses: 0  Checkpoint rejections: 0

## Integrity signals

- Silent exclusions: **0**
- Unknown price rendered as known zero: **0**
- Tampered paths: none
- All terminal trials have evidence: **True**

## Reproduce

```bash
benchy verify <bundle-dir>
benchy run start --harness harn_cce1deee8652 --benchmark bmkv_3f95ce4ee42b --tasks cargo-flight-dispatch --model mep_7b4352756bf2::nvidia/nemotron-3-ultra-550b-a55b --trials 1
```

_Reproduction uses the same frozen manifest, benchmark digest, model id, and verifier contract. Model output is not expected to be byte-identical._
