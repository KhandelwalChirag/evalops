# Terminal-Bench task triage (OSS-005)

This document records the six broken tasks from the `terminal-bench-12-smoke`
subset, the evidence for each classification, and the action taken. Health
results are real Docker runs at 3/3 gold repeats unless a row says otherwise.

## Sources and provenance

- **Task sources:** `/tmp/opencode/benchy-qa/terminal-bench/tasks`
  (repo `https://github.com/harbor-framework/terminal-bench`,
  commit `ab712b716363de62ecc0f9e2efa5c8cd11ea47b6`).
- **Registration provenance:** `/tmp/opencode/benchy-real-20261114/benchmark-register.json`
  (benchmark `terminal-bench-12-smoke`, version `2026.11.14`,
  `bmkv_3f95ce4ee42b`).
- **Health provenance snapshot:** `/tmp/opencode/bench.json` (the post-health
  run export that first reported 6 healthy / 6 broken).
- **State that owns the benchmark rows:** `/tmp/opencode/benchy-real-20261114/benchy.db`
  (`benchmarks`, `benchmark_versions`, `task_health`, `task_secrets`).
- **Current triage evidence:** `/tmp/opencode/oss-005/health-<task>.json`.

No fixture result is used in this table. Every `healthy` row below is a
`HealthService.check_task(..., repeats=3)` result with three real verifier
passes, a reproducible environment, and an untouched-environment failure.
Fresh 3/3 evidence: `layout` 57 s, `risk` 68 s, `session` 70 s, `pretrain`
319 s, `vpp` 679 s, `vf2` 1044 s. `vf2` measured 16661x / 18592x / 19138x
geomean speedups across the three repeats (threshold 5000x).

## Triage table

| Task | Classification | Evidence | Action |
|---|---|---|---|
| `layout-config-recreation2` | binary artifact (gold) | Gold failed with `FileNotFoundError: /solution/fixtures/target_render.png`; the PNG was skipped by the text-only loader. | Fixed loader to base64 binary gold and decode at the sandbox seam. Health **3/3 PASS**. |
| `payments-pipeline-fix` | unsupported feature (multi-container) | `task.toml` declares `{source="/tmp/kafka-snapshot.tgz", service="kafka"}`; gold fails on `kafka:9092` DNS inside a single container, and the verifier needs compose services (`kafka`, `customer`, `seeder`). | Not fixable in the single-container runtime. Refused at registration with the service name; replaced by `session-window-debug`. |
| `pretrain-shard-corruption` | binary artifact (checkpoint/shards) | Earlier health replaced binary artifacts with placeholders; the oracle itself trains to val loss 6.4070 and writes a real checkpoint. | Re-ran on the byte-preserving artifact path. Health **3/3 PASS** (`reward: 1.0` each). |
| `risk-scorer-replay` | image (non-root user) / gold staging | Gold failed with `mkdir /solution: Permission denied`; the image ends `USER nobody` and the harness staged gold at `/solution`. | Added root fallback for harness-owned parent creation and chmod. Health **3/3 PASS**. |
| `vf2-speedup-networkx` | binary artifact (compiled extension) | Earlier health reported 60 runtime errors from a missing/corrupt `_native` extension; the oracle builds `fast_networkx/_native*.so`, a binary artifact. | Re-ran on the byte-preserving path. Health **3/3 PASS**; verifier measured 18160x geomean speedup (threshold 5000x). |
| `vpp-loss-divergence` | task contract (Harbor artifact mapping) | Health tried to copy `/workspace/{'source': '/usr/local/...', 'exclude': [...]}`; `artifacts` is a list of `{source, exclude}` mappings, not strings. | Parsed artifact mappings in the loader, excluded globs in one shared collector used by health and scored runs. Health **3/3 PASS**. |

## Replacement

`payments-pipeline-fix` is the only task that cannot run in the current
single-container runtime. Its replacement is:

- `session-window-debug` — separate verifier, CPU-only, artifact
  `/app/app/`, no auxiliary services. Health **3/3 PASS**.

Replacement criteria used: separate `tests/Dockerfile`, no `service` artifact,
no `docker-compose` dependency, CPU/GPU fit for the local node, and a real 3/3
gold health result under the same loader and verifier path.

## Resulting 12-task set

| # | Task | Health |
|---:|---|---|
| 1 | `cargo-flight-dispatch` | healthy (3/3, prior provenance) |
| 2 | `embedding-drift-monitor` | healthy (3/3, prior provenance) |
| 3 | `interleaved-vigenere` | healthy (3/3, prior provenance) |
| 4 | `music-harmony` | healthy (3/3, prior provenance) |
| 5 | `photonic-waveguide-routing` | healthy (3/3, prior provenance) |
| 6 | `production-planning` | healthy (3/3, prior provenance) |
| 7 | `layout-config-recreation2` | healthy (3/3, this triage) |
| 8 | `pretrain-shard-corruption` | healthy (3/3, this triage) |
| 9 | `risk-scorer-replay` | healthy (3/3, this triage) |
| 10 | `vf2-speedup-networkx` | healthy (3/3, this triage) |
| 11 | `vpp-loss-divergence` | healthy (3/3, this triage) |
| 12 | `session-window-debug` | healthy (3/3, replacement) |

`payments-pipeline-fix` is explicitly excluded. It is not counted as a healthy
task and is not renamed or replaced by a fixture.

## Reproduction

```bash
# task source root
cd /tmp/opencode/benchy-qa/terminal-bench/tasks

# one task, three real gold repeats (Docker)
/mnt/c/Users/hkhan/evalops/.venv/bin/python \
  /tmp/opencode/oss-005/health_one.py \
  /tmp/opencode/benchy-qa/terminal-bench/tasks/<task> <slug> 3
```

The machine-readable snapshot committed with this document is
[`docs/benchmark-provenance/terminal-bench-12-smoke.json`](benchmark-provenance/terminal-bench-12-smoke.json).
