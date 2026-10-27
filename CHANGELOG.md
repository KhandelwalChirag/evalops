# Changelog

All notable changes to this project are documented here.

## Unreleased

Real-harness readiness: a free OpenRouter model completed the full pipeline and
produced the first **scored** Terminal-Bench trial (FAIL, 7/11 tests, no
exclusions). Eight defects that only real containers and a real agent could
expose were found and fixed.

### Fixed
- **Model ids were rejected by litellm.** litellm reads the first path segment
  as a provider name, so `nvidia/nemotron-3-ultra-550b-a55b` failed with
  "LLM Provider NOT provided" on an OpenAI-compatible endpoint. The adapter now
  routes ids through litellm's `openai` provider (which also keeps every call
  on the evalops gateway) and users write plain model ids.
- **The models leaderboard could mis-count.** A cell that reads "8/11" is a
  failure, not a pass; counts now come from the verdict, and the newest run
  per (suite, model) wins instead of whichever run was read last.
- **A test failure could be classified as infrastructure.** The verifier rule
  `no such file or directory → retryable verifier fault` matched a test body
  raising `FileNotFoundError` — inverting a real loss into an exclusion. The
  rules now prefer "tests ran and failed" over any infrastructure-looking
  pattern, and `[Errno 2]` is a model failure.
- **Local gold patches only applied on the fake provider.** The `fsdiff/1`
  format is now applied by the Docker provider too (no git required), so one
  gold file works on every provider.
- **Nested artifact paths were staged by basename**, so Terminal-Bench tasks
  declaring `/app/app` or `/app/drift_monitor` reported "no declared artifacts"
  even after a correct gold solution. Staging now mirrors the declared path;
  Docker and the fake provider share one contract.
- **Gateway relayed the harness placeholder key** instead of the real upstream
  credential, so every real-provider call would 401. The gateway now owns
  upstream credentials and never forwards the sandbox's `Authorization` header.
- **Gateway crashed on gzip responses** (`UnicodeDecodeError` in the relay
  thread, which reset the harness connection mid-trial). Bodies are decompressed
  for usage capture; the relayed bytes are unchanged, and logging can never
  raise into the request path.
- **Agent commits vanished from the patch.** Diff/`has_changes` compared against
  `HEAD`, so a harness that commits its own work (mini-swe-agent v2 does)
  produced an empty patch and an `INFRA_SANDBOX`/`HARNESS_CRASH`. Both now diff
  against the baseline commit recorded at provisioning.
- **The real API key was exported into the agent sandbox.** Now the sandbox only
  ever receives a placeholder; the gateway holds the credential.
- **Artifact-mode bundles reported cost without the transcript.** Cost and its
  receipts are now recorded once, before either verification branch, so every
  bundle can be audited.
- **Harness install assumed `python` and a writable system env.** Ubuntu
  Terminal-Bench images ship `python3` and are PEP 668 externally managed; the
  install now handles both.
- **A perfect two-task subset run exited 1.** The success check still hardcoded
  `passed == 1` from the single-task days.

### Added
- **Live model catalog** — `evalops models list --provider <name>` reads
  `GET /v1/models` from the provider (NVIDIA NIM, OpenRouter) and classifies
  what comes back: chat, coder, reasoning, fast. Non-chat models (guards,
  embeddings, parsers, reward models) are filtered out by default, and
  `--probe` sends one tiny request per model to see whether it still answers.
- **Multi-model suite sweeps** — a suite may name several models; each gets
  its own run over the same tasks and verifier, and the CLI prints the
  `evalops compare` command to pair them.
- **Per-test comparisons** — `evalops compare` now reads the verifier's own
  report (CTRF) out of the evidence bundle, so two models that both failed a
  task are compared test by test ("B improves", "both failed") instead of two
  identical FAILs. The models leaderboard shows the same detail.
- **Landing page + docs page in the generated site** — the site now ships a
  self-hosted, offline-capable front door (no video, no CDN, no external
  requests), the run dashboard behind it, and the project's own documentation
  rendered to HTML.
- **Provider conformance contract** — `evalops provider check` (and
  `evalops.provider_contract.run_contract`) verifies an execution provider
  before it is allowed near a scored run: fresh sandboxes, parent-directory
  writes, content-addressed tree hashes, path-preserving copy-out, idempotent
  destroy, and honest "missing means missing". Both shipped providers pass
  7/7; a deliberately leaky provider fails.
- **SSH execution provider** (`evalops/exec/ssh.py`) — run benchmark tasks on a
  remote machine over SSH. Reads `EVALOPS_SSH_HOST`, `EVALOPS_SSH_USER`,
  `EVALOPS_SSH_PORT`, `EVALOPS_SSH_KEY_FILE`, `EVALOPS_SSH_WORKDIR` from the
  environment. Each trial gets its own isolated directory on the remote host;
  resources (cpus/memory_mb) are recorded but not enforced (SSH has no cgroup
  interface). Registered as `--provider ssh` in the CLI.
- **Suite manifests** — `evalops suite validate|run SUITE.json`: tasks (local
  JSON and Terminal-Bench), harness, model, endpoint, budget, workers, and
  step bounds in one file. `validate` shows the plan and the credential source
  without spending anything; `run` health-gates every task, then runs it.
- **Bring your own key, safely** — the credential is read from the environment
  or a `.env` file (stdlib parser, no new dependency) and recorded only as a
  source label (`env:OPENROUTER_API_KEY`); it never reaches a manifest, report,
  or bundle.
- **Local multi-node** — `--workers N` (and `max_workers` in a suite) runs
  independent tasks in parallel. Trials of one task stay sequential, and the
  scheduler, sentinel, and budget stay on the main thread, so the semantics
  are unchanged. The event log is now thread-safe.
- **Capacity-aware admission** — a task is admitted only when the local node
  still has room for the `cpus`/`memory_mb` it declares; a task that asks for
  more than the machine has is excluded with the numbers in the reason, never
  run under-provisioned. The node plan is recorded in the run manifest.
- **`evalops compare RUN_A RUN_B`** — paired comparison with exclusions kept
  out of the win/loss arithmetic (`--json`, `--out`).
- **Bounded agent steps** — `--max-steps` (default 60) sent to mini-swe-agent as
  `agent.step_limit` and recorded in `RunConfig.harness_config`.
- **Patch-mode workspace seeding** — `Task.files` becomes `Recipe.seed_files`,
  materialized before setup and before the baseline commit, and part of the
  recipe identity.
- **`--timeout`** cap for agent wall-clock (Terminal-Bench tasks may declare 8 h).
- `tb-run` / `tb-health` accept repeated `--task-dir` plus `--limit N` to run a
  deterministic **subset** instead of a whole benchmark, with per-task health
  reports and a single aggregate verdict.
- Oracle adapter accepts per-task gold so one subset run can validate several
  tasks.
- mini-swe-agent v2 support: `MSWEA_CONFIGURED` (skips the interactive setup
  wizard that aborts without a TTY), `--exit-immediately` (v2 waits for another
  task after finishing), `mcp` install (litellm import), and a bounded harness
  retry (`MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT`).
- Tests: adapter invocation contract, credential boundary, gzip relay, subset
  selection, comparison pairing, workspace seeding, and a Docker regression test
  proving committed work stays in the patch.

### Site
- **The landing page now shows the product running.** A replayable live console
  moves through provision → health gate → agent → verifier → sealed bundle with
  real event-log language, a score ring, and a manifest digest. It is an honest
  replay of the `tb-nim` run (8/11 tests, FAIL), not a fabricated success.
- **The generated site is a product surface, not a table dump.** Dashboard KPIs,
  score trend, animated score bars, filterable runs/models/events, a run score
  ring, copyable digests, expandable audits, and a consistent type system.
- **Nested pages link correctly.** Run/event/artifact pages now resolve Models
  and Docs from `../../`, and the active nav state is explicit.
- **Still zero-network and dependency-free.** One inline script per page, no
  CDN, no video/WebGL, self-hosted fonts, reduced-motion respected.
- **Readability pass.** Body copy is 15.5–17px with capped line lengths, stronger
  contrast for secondary text, and fewer micro-labels. Footnote-style captions
  were removed or promoted into normal body text on every page.
- **Diagrams carry the mechanism, not decoration.** The run pipeline,
  four-plane architecture, and isolation boundary are HTML diagrams with
  legends, readable labels, and mobile stacking instead of scaled-down SVG text.
  The landing page's three mini-illustrations now show a real denominator,
  a restored-gold verifier boundary, and a manifest digest chain.

## 1.1.0 — 2026-10-20

Dashboard, real-task fidelity, and the first Terminal-Bench validation.

### Dashboard
- `evalops site` — dependency-free static dashboard generated from runs:
  aggregate KPIs, filterable run table, per-run score with denominator
  integrity, trial/verdict detail, exclusions, integrity signals, automation
  audit, full event log, and every evidence artifact (rendered + raw download).
- `evalops serve` — builds and serves the dashboard locally.
- `evalops demo` now generates the dashboard automatically.

### Real-task fidelity
- Declared `cpus` / `memory_mb` from Terminal-Bench `[environment]` are applied
  to agent and verifier containers.
- Gold solutions use Harbor's `/solution` mount convention (outside artifact
  trees); regression test added.
- `tb-health` samples gold twice by default to surface flaky tasks early.
- `docs/FINDINGS.md` — six findings from the first real benchmark run.

### Documentation
- `progress.md` — central project status.
- README/architecture/limits updated; version 1.1.0.

### Tests
- 85 offline tests plus 3 Docker integration tests.

## 1.0.0 — 2026-10-20

First complete release: a trustworthy benchmark-ops engine for coding agents.

### Trust core
- Verifier isolation for patch-mode tasks: fresh sandbox, agent patch applied,
  gold test files restored *after* the patch, verdict computed there.
- Tamper forensics: modified **or deleted** protected files are detected and
  reported; the verdict is unaffected because restore happens regardless.
- Task health gates before any agent tokens are spent: reproducible
  environment (canonical tree hash), deterministic baseline, gold passes
  (flakiness sampled), untouched environment fails.
- Content-addressed evidence store with hash-chained run manifests and signed,
  portable bundles (`evalops verify` recomputes everything).

### Execution
- Execution-provider abstraction with two implementations:
  - `fake` — in-memory, faithful pipeline double for tests and the demo.
  - `docker` — real containers, git baseline, image builds from Dockerfiles,
    artifact copy-out/in, best-effort git with loud failures.
- Artifact verification mode for Terminal-Bench/Harbor tasks (separate
  verifier): declared artifacts copied into a fresh verifier image, `test.sh`
  run, `/logs/verifier/reward.txt` parsed.
- Terminal-Bench 2.x loader: `task.toml`, `environment/`, `tests/`, `solution/`;
  content-addressed image tags; shared-verifier tasks rejected explicitly.

### Orchestration
- Event-sourced trial state machine with legal-transition enforcement.
- Bounded, disclosed retries; rules-first failure taxonomy; exclusions always
  reported with a reason (denominator integrity).
- Budget kill-switch, task quarantine, and deterministic supervision with a
  typed capability lattice (no verb exists for mutating tasks or verifiers).
- Heartbeat digests and episode records; automation audit generated from the
  event log, not agent self-report.
- Proposal-only LLM supervisor: diagnosis suggestions (`ESCALATE`,
  `PROPOSE_RECIPE_PATCH`) validated against the capability lattice; forbidden
  verbs dropped; fails safe to no proposals when the model is unavailable.

### Surfaces
- CLI: `demo`, `health`, `run`, `tb-health`, `tb-run`, `verify`, `report`.
- Markdown, JSON, and self-contained HTML reports.
- OpenAI-compatible logging gateway (transcripts, usage, cost attribution,
  unknown-price flagging) for real harness runs.

### Packaging
- Python 3.11+ (3.12 recommended), zero runtime dependencies, uv-managed env.
- 80 offline tests plus 3 Docker integration tests (skipped without a daemon).
- Real Terminal-Bench task validated (`wal-recovery-ordering` v2.0.3): health
  gates + gold artifact verification (`reward=1`, 97/97 tests). Verifier
  flakiness in the task was surfaced, not retried away.

## 0.1.0 — 2026-10-16

- Phase 1–4 core: execution abstraction, verifier isolation, health gates,
  evidence store, gateway, orchestration, supervisor, CLI, 59 tests.
