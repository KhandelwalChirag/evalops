# Architecture

```
                       ┌──────────────────────────────────────────────┐
                       │                 CLI (evalops)                │
                       │ demo · health · run · tb-* · verify · report │
                       └──────────────────────┬───────────────────────┘
                                              │
              ┌───────────────────────────────┼───────────────────────────────┐
              │                               │                               │
      ┌───────▼────────┐              ┌───────▼────────┐              ┌───────▼────────┐
      │   Orchestrator │              │  Model gateway │              │  Supervisor    │
      │ run/trial state│              │ proxy, usage,  │              │ sentinel rules │
      │ retries, budget│              │ cost, caps     │              │ digests, audit │
      └───────┬────────┘              └───────┬────────┘              └───────┬────────┘
              │                               │                               │
      ┌───────▼────────┐              ┌───────▼────────┐              ┌───────▼────────┐
      │  Verification  │              │   Adapters     │              │   Evidence     │
      │ patch · artifact│             │ mini-swe-agent │              │ store, manifest│
      │ isolation      │              │ oracle · fake  │              │ hash chain     │
      └───────┬────────┘              └───────┬────────┘              └───────┬────────┘
              │                               │                               │
      ┌───────▼───────────────────────────────▼───────────────────────────────▼────────┐
      │                        Execution providers (Sandbox contract)                   │
      │   fake (in-memory)                                  docker (real containers)   │
      └────────────────────────────────────────────────────────────────────────────────┘
```

## Data flow of a run

1. `RunConfig` names tasks, harness, model endpoint, trials, budget.
2. The orchestrator evaluates the deterministic sentinel between trials.
3. Each trial is an event-sourced state machine:
   `PENDING → PROVISIONING → READY → RUNNING → COLLECTING → VERIFYING → VERDICT`
   with `INFRA_FAILED` (retryable) and `DEAD` (excluded) branches.
4. The agent runs inside a sandbox; all model traffic goes through a per-trial
   gateway proxy (transcript + usage + hard budget stop).
5. Verification branches by mode:
   - **patch** (SWE-bench style): diff the workspace, fresh sandbox, apply the
     patch, restore gold tests, run the test command.
   - **artifact** (Terminal-Bench style): copy declared artifacts from the agent
     sandbox into a fresh verifier image, run `/tests/test.sh`, read
     `/logs/verifier/reward.txt`.
6. Artifacts are content-addressed into the evidence store; the manifest is
   hash-chained; the bundle is exported and verified.
7. Reports (Markdown / JSON / HTML) are projections of the event log.

## Harness runtime images

The benchmark agent image belongs to the task. The harness is installed into a
derived image (`benchy-harness-<name>-<hash>`) keyed by the base image id,
harness name/version, frozen manifest content hash, and install plan. The agent
sandbox uses that image and does not install the harness at trial time. A
missing base image or failed build is an `INFRA_ENV` failure, never a silent
harness-less trial. The exact-PyPI install remains only as the documented
process-runtime / no-git fallback. See
[`HARNESS-PORTABILITY.md`](HARNESS-PORTABILITY.md).

## Two verification modes

| | patch mode | artifact mode |
|---|---|---|
| Typical benchmark | SWE-bench | Terminal-Bench / Harbor |
| Agent env | base image + setup | `environment/Dockerfile` |
| What crosses the boundary | a patch string | declared artifact paths |
| Verifier env | fresh copy of the agent env | `tests/Dockerfile` |
| Verdict source | test command exit code | `reward.txt` (fallback: exit code) |
| Gold for health | patch + protected test files | `solution/` script |
| Tamper signal | protected file modified/deleted | artifact path contents (Harbor smaller surface) |

## Key modules

| Path | Responsibility |
|---|---|
| `core/models.py` | Task, RunConfig, TrialResult, state machine, failure taxonomy enums |
| `core/events.py` | append-only JSONL event log, trial-state projection |
| `core/hashing.py` | canonical JSON + canonical file-tree fingerprints |
| `core/evidence.py` | artifact store, run manifest, hash chain, bundle export/verify |
| `core/secretstore.py` | gold patch/tests or gold script, never shipped to the agent |
| `core/taxonomy.py` | rules-first failure classification |
| `exec/base.py` | Sandbox + ExecutionProvider contracts |
| `exec/fake.py` | in-memory provider used by tests and the demo |
| `exec/local_docker.py` | Docker provider: builds, baselines, copies, patches |
| `adapters/` | harness contract; mini-swe-agent, oracle (validation), fake |
| `gateway/` | OpenAI-compatible logging proxy + cost accounting |
| `health/gates.py` | pre-flight task health for both modes |
| `orchestrator/verify.py` | patch-mode isolation |
| `orchestrator/artifact_verify.py` | artifact-mode isolation |
| `orchestrator/trial.py` | trial state machine, retries, evidence |
| `orchestrator/run.py` | scheduling, sentinel actions, finalization |
| `supervisor/` | capability lattice, digest, sentinel, episodes, LLM seam |
| `report/` | summary, exclusions, audit, Markdown/JSON/HTML |
| `site/` | static dashboard generator + local server |
| `tasks/` | local JSON tasks, demo fixture, Terminal-Bench loader |

## Dashboard

`evalops site --runs runs --out site` renders every run into a static,
dependency-free website: aggregate KPIs, per-run reports with denominator
integrity, trials and verdicts, exclusions, integrity signals, automation audit,
the full event log, and every evidence artifact (rendered and downloadable).
`evalops serve` builds it and serves it locally. See `evalops/site.py`.

## Design lineage

This implementation follows `../benchmark-product-doc/` (sections 01–07):
domain research, product definition, architecture decisions (D1–D9), the
agentic automation layer, supervision, status, and the Spike D spec. Where
implementation reality diverged, the docs carry a build-status note.

## Benchy product modules (as shipped)

The diagram above is the evalops kernel. The product adds `benchy/` on top of
it; `benchy/` imports `evalops/`, never the reverse.

```text
benchy/
  api.py            FastAPI control plane, SSE, problem+json, static web
  domain.py         projects, sources, benchmarks, tasks, runs, trials, actions, agents
  states.py         one validated state machine per entity
  store.py          SQLite (WAL) repositories, event store, queue, leases, idempotency
  planner.py        deterministic task subset, cost/time/capacity plan
  run_service.py    create → plan → start → pause/resume/cancel/retry → finalize
  worker.py         durable claim/heartbeat/lease/fencing loop and startup recovery
  executor.py       one trial: fresh group → gateway → collect → verifier repeats
  guardian.py       deterministic signals, recovery audit, proposal-only diagnosis hook
  health.py         reproducible env, gold passes repeatedly, untouched env fails
  verification.py   isolated verifier, repeats, disagreement exclusion
  gateway.py        per-trial OpenAI-compatible proxy, transcripts, cost, token caps
  onboarding/       scanner, typed-tool agent, nine deterministic gates, freeze
  benchmarks.py     Terminal-Bench-style, patch-mode, custom suite loaders
  report.py         projections, Markdown/JSON/HTML, portable bundle + offline verify
  cli.py            product CLI
  web/              dependency-free SPA (no build step)
  fixtures/         demo harness (a real subprocess agent) and fixture material
```

The `evalops/` package underneath supplies the hardened primitives: canonical
hashing, sandbox contracts, the existing Docker provider, pricing helpers, and
the original benchmark harness adapters.
