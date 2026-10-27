# evalops

**Trustworthy benchmark ops for coding agents.** Not another benchmark — the
infrastructure that makes a benchmark run *reproducible, auditable, and
statistically honest*.

Most harness runners sell runs. evalops sells **numbers you can defend**: an
evidence bundle you can hand to someone who doesn't trust you, and a report
that shows exactly what was attempted, what was excluded and why, what an
agent tampered with, and what it all cost.

> **Benchy** is the end-to-end product built around evalops. Start with
> [`docs/benchy/README.md`](docs/benchy/README.md). evalops remains the
> measurement kernel; Benchy adds onboarding, scheduling, recovery, the live
> control plane, and the web experience.

Design corpus: [`../benchmark-product-doc/`](../benchmark-product-doc/)
(product definition, domain research, architecture, supervision, spike spec).

---

## What it does

```
Bring:   a harness (repo/SDK) or a model endpoint
Pick:    a benchmark (public or your own suite)
Get:     environment provisioning → task health gates → paired sweeps with
         checkpoints and bounded retries → isolated verification → evidence
         bundle → report
```

**Two verification modes, both isolated:**

| Mode | Benchmark family | How it grades |
|---|---|---|
| `patch` | SWE-bench style | Agent patch extracted, applied in a **fresh** sandbox, gold tests restored *after* the patch, test command run |
| `artifact` | Terminal-Bench / Harbor | Declared artifacts copied into a fresh verifier image built from `tests/Dockerfile`, `test.sh` run, `reward.txt` read |

The verifier never grades inside the agent's workspace. That one decision is
the product.

## Trust guarantees (each enforced by a test — see [docs/TRUST.md](docs/TRUST.md))

- **Verifier isolation** — tampered test files cannot change a verdict. Proven
  by a test where sabotage would pass a naive runner and fails here.
- **Tamper forensics** — modified *or deleted* protected files are detected,
  reported, and cannot influence grading.
- **Task health gates** — reproducible tree hash, deterministic baseline, gold
  passes, untouched env fails. Broken tasks are caught before spending tokens.
- **Denominator integrity** — every exclusion is reported with a reason;
  infrastructure failures are never counted as model failures.
- **Bounded, disclosed retries** — retry-until-green is structurally impossible.
- **Tamper-evident evidence** — content-addressed artifacts, hash-chained
  manifests, portable bundles verified by recomputation.
- **Typed supervision** — the supervisor's action enum has no verb for editing
  tasks, tests, or verifiers. Automation is auditable from the event log.

## Quickstart (offline; no Docker, no API keys)

```bash
cd evalops
uv venv --python 3.12
uv pip install -e ".[dev]"
uv run python -m evalops init          # guided setup: keys, provider check, example suite
uv run python -m evalops suite run examples/suite.json
```

The demo runs the entire pipeline against a faithful in-memory provider:
health gates (including a deliberately broken task), a pass, a failure, a
tamper attempt that isolation defeats, a flake that is retried and disclosed,
an evidence bundle, and a verified HTML/Markdown report **plus a local
dashboard** at `runs-demo/site/index.html`.

```bash
uv run pytest -q          # 181 offline tests (+ 7 Docker integration when available)
```

## View everything

```bash
uv run python -m evalops site --runs runs --out site     # static dashboard
uv run python -m evalops serve --runs runs --port 8000 --open
```

The dashboard is dependency-free and generated from run artifacts: aggregate
KPIs, filterable run table, per-run score with denominator integrity, every
trial and verdict, exclusions with reasons, integrity/tamper signals, the
automation audit, the full event log, and every evidence artifact rendered and
downloadable. See [progress.md](progress.md) for current state.

## Suites: one command, many tasks

A suite manifest describes a whole benchmark run: the tasks, the harness, the
model, the endpoint, the budget, and how many workers to use. Credentials never
live in the manifest — the key is read from the environment or from a `.env`
file next to it, and the run records only *where* the key came from.

```json
{
  "name": "example-suite",
  "harness": "mini-swe-agent",
  "model": "openai/cohere/north-mini-code:free",
  "base_url": "https://openrouter.ai/api/v1",
  "api_key_env": "OPENROUTER_API_KEY",
  "max_steps": 40,
  "max_workers": 4,
  "tasks": [
    {"kind": "local", "path": "tasks/write-hello.json", "gold": "tasks/write-hello.gold.json"},
    {"kind": "terminal-bench", "path": "/path/to/terminal-bench/tasks/session-window-debug"}
  ]
}
```

```bash
evalops suite validate examples/suite.json    # what would run, and is the key there?
evalops suite run examples/suite.json         # health-gate, run, bundle, report
```

`validate` prints the plan and the credential source without spending anything.
`run` health-gates every task (in parallel when `max_workers > 1`), refuses to
score a broken task unless `--force`, and writes one auditable run.

## Local multi-node

Independent tasks can run in parallel on the local machine: `--workers N` on
`run`/`tb-run`, or `max_workers` in a suite. Trials of the same task stay
sequential, so retries, quarantine, and the event log keep their semantics; the
scheduler, the sentinel, and the budget stay on the main thread.

The node is capacity-aware: a task is admitted only when the machine still has
room for the `cpus`/`memory_mb` it declares, and a task that asks for more than
the box has is **excluded** with the numbers in the reason — never run
under-provisioned. The node plan is recorded in the run manifest. The execution
provider is an interface (`docker` today), so a remote provider slots into the
same contract later.

## Adding an execution provider later

`ExecutionProvider` is the whole surface: create a sandbox, exec, read and
write files, copy out and in, hash the tree, destroy. A remote provider
(Modal, E2B, a rented node) implements it — and must first pass the
conformance contract, which is about observable behaviour rather than
implementation:

```bash
evalops provider check --provider docker
```

```
provider: docker
  [ok] startup_check_reports_readiness: provider reachable
  [ok] sandbox_is_fresh_per_trial: sandboxes are isolated
  [ok] writes_create_parent_directories: nested writes work
  [ok] tree_hash_is_content_addressed: hashes reflect content, not identity
  [ok] copy_out_preserves_the_declared_path: copy-out mirrors the declared path
  [ok] destroy_is_idempotent_and_final: a destroyed sandbox stays destroyed
  [ok] missing_paths_fail_loudly: absence is reported as absence
  7/7 checks passed
```

A provider that cannot prove isolation, content-addressed hashing, and honest
failures should not be trusted to produce a score.

## Models: ask the provider, don't remember

Every OpenAI-compatible provider exposes `GET /v1/models`. evalops asks it, so
a benchmark never names a model from memory:

```bash
evalops models list --provider nvidia-nim        # what NIM serves right now
evalops models list --provider nvidia-nim --probe  # ...and does each one answer?
evalops models list --provider openrouter --json
```

Models are classified (chat / coder / reasoning / fast), and non-chat models —
guards, embeddings, parsers, reward models — are filtered out by default: they
accept a chat request and then produce nothing an agent can act on.

## Comparing models on the same task

A suite can name several models. The same tasks, the same verifier, one run
per model — which is what makes `evalops compare` a real comparison:

```json
{
  "name": "nim-sweep",
  "harness": "mini-swe-agent",
  "base_url": "https://integrate.api.nvidia.com/v1",
  "api_key_env": "NVIDIA_NIM_API_KEY",
  "models": ["nvidia/nemotron-3-super-120b-a12b", "openai/gpt-oss-20b"],
  "tasks": [{"kind": "local", "path": "tasks/write-hello.json", "gold": "tasks/write-hello.gold.json"}]
}
```

```bash
evalops suite run examples/suite-sweep.json
evalops compare runs/suite-nim-sweep-<model-a>-<ts> runs/suite-nim-sweep-<model-b>-<ts>
```

## Comparing two runs

`compare` pairs two runs task by task and refuses to count unmeasured work as a
loss: a task that was excluded (infra failure, quota) or simply not selected in
a subset run is reported as **unpaired**, outside the win/loss arithmetic.

```bash
uv run python -m evalops compare runs/model-a-1 runs/model-b-1
uv run python -m evalops compare runs/model-a-1 runs/model-b-1 --json --out cmp.json
```

With one trial per task the output states plainly that it is a description, not
a significance claim.

## Real Terminal-Bench task

```bash
uv run python -m evalops tb-health \
    --task-dir /path/to/terminal-bench/tasks/wal-recovery-ordering

uv run python -m evalops tb-run \
    --task-dir /path/to/terminal-bench/tasks/wal-recovery-ordering \
    --harness oracle            # validation only: replays the task's gold solution
```

`tb-run` with `--harness mini-swe-agent --base-url <OpenAI-compatible endpoint>
--model <id>` runs a real agent through the evalops gateway (transcripts, usage,
cost, budget kill-switch). Model ids carry litellm's provider prefix, e.g.
`openai/vendor/model:free` — `openai/` keeps traffic on the gateway; an
`openrouter/` prefix would bypass it.

### Subsets

A whole benchmark is the wrong unit for iteration: each task's health gates
sample gold twice before any agent token is spent. Repeat `--task-dir` (and
optionally `--limit N`) to run a deterministic subset; tasks are sorted by id,
so the same command selects the same subset every time.

```bash
uv run python -m evalops tb-health \
    --task-dir .../tasks/session-window-debug \
    --task-dir .../tasks/embedding-drift-monitor

uv run python -m evalops tb-run \
    --task-dir .../tasks/session-window-debug \
    --task-dir .../tasks/embedding-drift-monitor \
    --harness mini-swe-agent --base-url "$OPENROUTER_BASE_URL" \
    --model openai/cohere/north-mini-code:free --api-key "$OPENROUTER_API_KEY"
```

## CLI

```
evalops demo                      # full offline demonstration (+ dashboard)
evalops site    --runs runs       # build the static dashboard
evalops serve   --runs runs       # build + serve the dashboard locally
evalops health  --task TASK.json  # health gates for a local task
evalops run     --task TASK.json  # benchmark run (docker + adapter)
evalops tb-health --task-dir DIR [--task-dir DIR2 ...] [--limit N]
evalops tb-run    --task-dir DIR [--task-dir DIR2 ...] [--limit N]
evalops verify  BUNDLE_DIR        # recompute every hash in an evidence bundle
evalops report  --run RUN_DIR     # print the Markdown report
evalops compare RUN_A RUN_B       # paired comparison (exclusions stay unpaired)
evalops suite   validate SUITE    # check a suite manifest and the credential
evalops suite   run SUITE         # run every task in the suite
evalops provider check            # conformance contract for the execution provider
```

## What a report contains

- Score with **denominator integrity**: attempted / scored / passed / failed /
  excluded, with every exclusion and its reason.
- Per-task table and per-trial states.
- Integrity signals (protected-file tampering, restored before grading).
- **Automation audit**: retries, quarantines, escalations, budget kills,
  tamper events, `semantic mutations detected (must be 0)`, agent spend.
- Reproducibility block: manifest digest, environment tree hashes, bundle
  verification status.
- Self-contained **HTML** for human review, **JSON** for machines, **evidence
  bundle** for auditors.

## Architecture in one screen

```
core/        models · events · hashing · recipes · evidence · secrets · taxonomy
exec/        Sandbox + provider contracts · fake (in-memory) · docker
adapters/    harness contract · mini-swe-agent · oracle (validation) · fake
gateway/     OpenAI-compatible logging proxy · usage · cost · budget stop
health/      task health gates (patch and artifact modes)
orchestrator/trial state machine · patch verifier · artifact verifier · run
supervisor/  capability lattice · digest · deterministic sentinel · episodes
report/      summary · exclusions · automation audit · md/json/html
tasks/       local JSON tasks · demo fixture · Terminal-Bench 2.x loader
```

Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). The control-plane
contracts (harness manifest, environment recipe, run spec, sandbox group, lease
and checkpoint, action and event) are specified in
[docs/CONTRACTS.md](docs/CONTRACTS.md). Real-task engineering log:
[docs/FINDINGS.md](docs/FINDINGS.md) — including a genuine verifier flake the
platform surfaced rather than retried away.

## Status: v1.1.0

Complete for its stated scope: a CLI engine for trustworthy coding-agent
benchmark runs, two verification modes, reproducible evidence, deterministic
supervision, a proposal-only LLM diagnosis layer, and a zero-dependency
dashboard. Deliberately **not** included: web app, multi-tenancy, billing,
BYOC, mid-trial resume. See [progress.md](progress.md) for the live status and
[docs/LIMITS.md](docs/LIMITS.md) before trusting any claim.

## License

MIT. See [LICENSE](LICENSE).
