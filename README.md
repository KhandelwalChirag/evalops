# evalops

**Trustworthy benchmark ops for coding agents.** Not another benchmark — the infrastructure that makes a benchmark run *reproducible, auditable, and statistically honest*.

Design docs live in `../benchmark-product-doc/` (sections 01–07). This repo implements them.

## Status

- **Phase 1 (trust core): implemented** — recipes, canonical env hashing, task health gates, verifier isolation, evidence store + hash-chained manifests, signed bundle export/verify.
- **Phase 2 (control plane): core implemented** — event-sourced trial state machine, bounded retries with rules-first failure classification, budget enforcement, run orchestration, reports, automation audit.
- **Phase 2.5 (gateway): implemented** — OpenAI-compatible logging proxy with usage capture + cost accounting (stdlib only).
- **Phase 3 (surfaces): CLI implemented**; Docker execution provider implemented (needs Docker); mini-swe-agent adapter scaffolded.
- **Phase 4 (agentic supervision): deterministic sentinel + digests + episodes implemented**; LLM supervisor is a documented seam, not yet wired.

Zero runtime dependencies. Python 3.10+. Uses only the standard library. Tests use `unittest`.

## Quickstart (no Docker, no API keys)

```bash
cd evalops
uv venv                       # first time only
uv pip install -e ".[dev]"    # first time only
uv run python -m evalops demo
```

This runs the full pipeline against a faithful in-memory fake provider: task health gate → run (pass/fail/flaky/tamper cases) → verifier isolation → evidence bundle → report → bundle verification. Everything lands in `./runs-demo/`.

## CLI

```
uv run python -m evalops demo                      # full offline demonstration
uv run python -m evalops health --task TASK.json   # task health gate (provider: fake|docker)
uv run python -m evalops run    --task TASK.json   # run a benchmark (docker provider)
uv run python -m evalops verify BUNDLE_DIR         # verify an evidence bundle
uv run python -m evalops report --run RUN_DIR      # print a run report
```

## Tests

```bash
uv run pytest -v
```

## Architecture (maps to the design docs)

```
core/        models, events, hashing, recipes, evidence, secrets, taxonomy   (§3)
exec/        execution provider abstraction; fake (in-memory) + docker       (§3 D2, §7)
adapters/    harness adapter contract; mini-swe-agent, fake                  (§3 D7)
gateway/     OpenAI-compatible proxy: transcripts, usage, cost, budget       (§3 D3)
health/      task health gates: gold passes, empty fails, flakiness          (§3, §7 S1)
orchestrator/trial state machine, bounded retries, verifier isolation        (§3 D1/D2/D9)
supervisor/  deterministic sentinel, heartbeat digests, episodes, audit      (§4, §5)
report/      run report + automation audit                                   (§3, §5)
tasks/       task loaders (local JSON format; terminal-bench scaffold)       (§7)
```

## The trust claims this code makes

1. **Verifier isolation** — verdicts are computed in a fresh sandbox with tests restored from the secret store; the agent's workspace cannot influence them. (Tested: `test_health_and_verify.py::TamperTest`.)
2. **Denominator integrity** — every excluded trial is reported with a reason and counts. Nothing is silently dropped.
3. **Reproducibility** — environments are fingerprinted (canonical tree hash); repeated builds must match (§7 S2).
4. **Bounded retries, disclosed** — retries are capped, classified, and recorded; retry-until-green is structurally impossible.
5. **Tamper-evident evidence** — manifests are hash-chained; bundles verify or fail loudly.

## Limits (honest)

- Mid-trial resume is not implemented; trial-level restart only (see doc §3 D4).
- The fake provider is for testing the pipeline, not for measuring agents.
- The Docker provider assumes a git workspace for diff/apply.
- The terminal-bench loader is a scaffold (needs PyYAML or the Harbor format mapping — planned for Phase 1.5).
- The LLM supervisor is a seam (`supervisor.llm_stub`), intentionally empty until Phase 4.
