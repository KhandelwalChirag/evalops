# Limits — stated plainly

These are the boundaries of v1.0. They are deliberate, not surprises.

## Execution

- **Single-container tasks only.** Multi-container `docker-compose` tasks
  (sidecars, services) are not supported. Terminal-Bench tasks that need them
  will fail at provisioning.
- **Docker is the only real provider.** The provider abstraction is in place;
  Modal/E2B/Daytona adapters are the obvious next step.
- **Patch mode requires git** in the image. If git is absent, patch operations
  fail loudly and the trial is classified as an infrastructure failure; health
  gates still work because they only need the tree hash.
- **Harness installs are image-level, not trial-level.** Docker agent groups use
  a derived image keyed by the base image id and frozen harness content. If the
  base image is missing or the build fails, the trial is an `INFRA_ENV`
  exclusion with the build error; it does not silently run harness-less. The
  process runtime and the no-git mini-swe-agent path keep the exact-PyPI
  fallback. See [`HARNESS-PORTABILITY.md`](HARNESS-PORTABILITY.md).
- **Trial timeouts are task-aware but bounded.** The run override, then the
  task's declared agent timeout, then the manifest timeout; the result is
  clamped by `budget.max_wall_clock_s` and an 8-hour runtime ceiling. The
  manifest's 900 s is not a universal cap.
- **The run budget is not a request size.** The gateway sends
  `max_tokens` per call as the smaller of the remaining run completion budget
  and a 32,768-token per-call ceiling. Sending the whole run budget as one
  completion request is rejected by providers (HTTP 400/402) before the model
  runs; the per-call cap is recorded in the trial transcript.
- **Seeded workspaces are text-only.** `Task.files` / `Recipe.seed_files` carry
  string contents; binary fixtures belong in the image.
- **Agent step bounds are adapter-specific.** mini-swe-agent supports
  `agent.step_limit` (exposed as `--max-steps`); a harness without an equivalent
  knob is bounded only by wall-clock (`--timeout`).
- **Parallel mode schedules per task, not per trial.** With `--workers N > 1`,
  the sentinel, the budget, and the quarantine are evaluated when a task is
  *dispatched*, so they apply to work that has not started. Sequential mode
  (`--workers 1`, the default) keeps the original per-trial scheduling.
- **Parallelism helps only when tasks have comparable duration.** One long
  task dominates the wall clock; the rest overlap with it.
- **The local node is the measurement environment.** A task that declares more
  `cpus`/`memory_mb` than the machine has is **excluded** (with the numbers in
  the reason), never run under-provisioned. Remote providers will change the
  capacity, not the rule.
- **Capacity detection is Linux-shaped.** Host cpu/memory come from
  `os.cpu_count()` and `/proc/meminfo`; elsewhere the platform assumes 4 GB.
  When the enforced sandbox limit differs from `/proc/meminfo` (a container or
  WSL cgroup that accepts a larger limit), `BENCHY_NODE_CPUS` and
  `BENCHY_NODE_MEMORY_MB` declare the capacity explicitly. The declared values
  are used as-is and recorded in the plan; they never lower a task's own floor.
- **Credentials live in the environment, not in manifests.** A suite reads the
  key from the environment or a `.env` file and records only the source label.
- **Gold patches are text-only.** A local task's `gold_patch` is an
  `fsdiff/1` tree diff of text files; binary fixtures belong in the image.
- **Free model tiers are rate-limited by the provider**, not by evalops. A
  429 mid-trial is classified as infrastructure, and evalops will not retry
  until green — add credit or choose a paid endpoint for a clean measurement.
  A zero-credit paid-model account fails at the first call with the provider's
  402 text in the transcript and is excluded as `INFRA_MODEL`; free-tier models
  remain usable only while their daily request allowance lasts.
- **Artifact-mode gold payloads may be binary.** The loader stores binary gold
  fixtures (for example a reference PNG an oracle opens) base64-encoded in the
  secret store and materialises the exact bytes in the gold sandbox. Text and
  binary artifacts are both preserved when they cross the verifier boundary.
- **Harbor artifact mappings are supported; compose-service artifacts are not.**
  `{ source = "...", exclude = [...] }` is honoured (source path preserved,
  excludes applied). `{ source = "...", service = "..." }` needs a multi-container
  runtime, is recorded as an unsupported feature, and is never stringified into
  a path. Tasks that need it must be replaced or run outside Benchy.

## Verification

- **Shared-verifier Terminal-Bench tasks are rejected**, not silently run with
  weaker isolation. Convert them to separate-verifier mode first.
- **Reward files are trusted as the benchmark's contract.** A task whose
  `test.sh` writes a reward without actually grading would be a broken
  benchmark; evalops cannot detect a maliciously authored verifier. This is why
  task health and provenance matter.
- **Mid-trial resume is not implemented.** Retries restart the trial from a
  clean environment (trial-level resume). The manifest records
  `resume_mode: none`. Preempting a live trial still captures a `MID_TRIAL`
  checkpoint (the CLI asks the owning worker to snapshot through a durable
  request), but the requeued trial restarts clean: the checkpoint is evidence
  and a restorable workspace snapshot, not a continuation of the agent's
  session. The requeue reason states whether a checkpoint was captured.
- **Agent-authored verifiers are out of scope by policy**, not just
  unimplemented.

## Supervision

- The **deterministic sentinel** owns safety: budget kills, recurring-infra
  escalation, task quarantine, suspect-task detection, episode records.
- The **LLM supervisor** is implemented as *proposal-only*: it can suggest
  `ESCALATE` and `PROPOSE_RECIPE_PATCH`, never execute them; forbidden verbs are
  dropped before validation. If the model is down, it returns no proposals and
  the run continues under the sentinel. It is never in the safety path.

## Product surface

- The product surface is a **local** API + worker + dependency-free web console
  plus the CLI. There is no hosted service, account system, billing/credits, or
  multi-tenancy; the optional control-plane token is a single shared operator
  secret, not RBAC. See [`LIMITATIONS.md`](LIMITATIONS.md).
- Outputs are optimized for the operator, not for public leaderboard hosting.
- Cost accounting depends on the editable price table in
  `gateway/pricing.py`; unknown models are *flagged*, never silently priced at
  zero. The guided setup and CLI preflight surface the same cost truth.
- **Retention is local-filesystem and Docker-only.** `benchy clean` sweeps the
  local artifact store and `benchy-harness-*` / `benchy-git-*` images /
  `benchy-*` containers. The opt-in S3 artifact adapter and remote providers are
  not swept. See [`RETENTION.md`](RETENTION.md) for the full never-delete
  contract.
- **Disk thresholds are advisory until the hard stop.** A run under the warn
  threshold continues and records `recovery.disk`; only the error threshold
  refuses to start. `BENCHY_DISK_WARN_GB` / `BENCHY_DISK_ERROR_GB` override.

## Security posture

- Sandboxes are fresh per trial and per verifier phase.
- Gold data lives outside the agent sandbox.
- Provider credentials live in the gateway process only; the agent sandbox
  receives a placeholder key even when a real endpoint is used. Scoped,
  short-lived per-run credentials are still a Phase 5 item.
- **Control plane:** loopback by default; local-open without a token. Beyond
  loopback, set `BENCHY_AUTH_TOKEN` and terminate TLS at a reverse proxy. Auth
  is a single shared operator token — there is no RBAC, OIDC login, or
  multi-tenant key isolation. Rate limiting is per API process, so multiple
  workers each keep their own bucket; enforce a global limit at the proxy if
  needed. CSRF signatures and session cookies are not a substitute for TLS.
- **Key storage:** `env://`, `secret-file://` (mode `0600`), or optional
  `keyring://`. A same-user process can read the environment or secret file;
  the OS keyring is only as strong as the unlocked login session.
- **Telemetry:** none by default. OpenTelemetry export is opt-in
  (`BENCHY_OTEL_ENABLED=1`) and stays in memory without a collector.
- **Dependencies:** `uv.lock` is pinned and hashed; offline lockfile audit and
  optional `pip-audit` advisory audit run in CI. See `SECURITY.md`.
- Treat this as a solid engineering foundation, not a hardened multi-tenant
  service.

## Observed in a real 12-task attempt (2026-11-16)

- **A free model can be the binding constraint, not the platform.** The NIM
  free `nemotron-3-ultra-550b-a55b` completed 42–80 model steps per 1,800 s
  trial. All four scored trials were `MODEL_FAIL`; a fifth task did not finish
  inside the bound. This is a model-quality/latency limit, not an exclusion to
  be hidden.
- **The agent step bound is a real cap.** `risk-scorer-replay` used all 80
  steps on black-box probing and had no steps left for the final implementation.
  Raising `max_steps` raises the wall-clock cost; it does not guarantee a
  solution.
- **The same task can fail the same tests twice.** Two independent
  `session-window-debug` samples both failed the same four semantic tests. That
  is a reproducible model failure; it is reported, not averaged away.
- **A derived harness image is portable across the tested benchmark base
  images.** mini-swe-agent 2.4.6 installed from the exact PyPI release plus
  `mcp` into a private prefix on Python 3.11–3.13 images; `mini --help` worked
  while the task's own `numpy`/`scipy` versions were unchanged.
- **A per-trial timeout is a measurement decision.** One photonic attempt was
  still iterating against its local checker at 1,800 s and became an excluded
  trial. A longer bound is honest only if the wall-clock budget and the
  report's `timeouts` block carry it.
