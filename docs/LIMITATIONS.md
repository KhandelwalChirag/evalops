# Known limitations — what this is not

**Status:** current as of 2026-11-16, Benchy 2.1.0.
**Companion:** [`LIMITS.md`](LIMITS.md) is the older measurement-kernel limit list;
this document is the product-level “what this is not”, written for evaluators and
launch readers.

Benchy is local-first evaluation infrastructure for coding agents. The honest
boundaries matter as much as the features, because the product's claim is a
defensible measurement, not a broad capability list. Anything below is a real
limitation in this worktree, not a roadmap promise.

## 1. Not a hosted SaaS

- There is **no hosted execution service, account system, billing, or
  multi-tenancy**. You run one API process, one worker, and the static web
  console on your own machine.
- Authentication is an optional **single shared operator token**
  (`BENCHY_AUTH_TOKEN`). There is no RBAC, OIDC login, per-tenant key isolation,
  or user management.
- Local-open is the default on loopback: no login, one operator. Do not expose it
  to an untrusted network without TLS, a reverse proxy, and a token.
- Postgres, S3, OIDC/GitHub OAuth, and remote compute providers are adapter
  seams. Without the driver/credentials they fail honestly; they are **not live
  cloud claims** in this release.
- There is **no public leaderboard hosting** and no cross-tenant comparison.
  Compare runs locally with paired tasks; no significance claim is made without
  enough trials.

## 2. Not a mid-trial resume system

- **Mid-trial resume is not implemented** (`resume_mode: none`). A crashed,
  preempted, or retried trial restarts from a **clean environment** on its next
  attempt.
- A checkpoint is an `fsdiff/1` evidence artifact with a tree hash, environment
  digest, manifest hash, and transcript offset. It is useful for inspection and
  as a restorable snapshot; it does **not** continue the agent's conversation.
- Preemption from the CLI captures a `MID_TRIAL` checkpoint through a durable
  worker handshake when a live worker owns the trial. If no live worker can
  capture one, the requeue reason says so explicitly.
- Retries are bounded by the frozen `retries.max_infra` (default 2). When the
  budget is spent the trial is excluded (`DEAD`) with a failure class, a reason,
  and evidence — never silently dropped.

## 3. Not native Windows

- Supported hosts are **Linux, WSL2, and macOS**. Native Windows is not
  supported; WSL2 is the Windows path.
- Capacity detection is Linux-shaped: CPU count and `/proc/meminfo`; other
  platforms fall back to a conservative assumption.
- The WSL installer contract is tested in CI on Linux. A genuine WSL kernel
  install remains a manual launch check.

## 4. Not multi-container

- **Single-container tasks only.** `docker-compose` tasks with sidecars or
  services are not supported. A task that declares a compose `service` artifact
  is rejected at registration or triaged out; it is never stringified into a
  path or run under-provisioned.
- `payments-pipeline-fix` is the concrete example: it needs `kafka`,
  `customer`, and `seeder` services and was replaced by `session-window-debug`
  in the 12-task smoke set. See [`BENCHMARK-TRIAGE.md`](BENCHMARK-TRIAGE.md).
- Remote providers (Modal/Nebius/SSH) are behind interfaces but are not part of
  this v1 delivery. Live Modal conformance needs credentials and the SDK.

## 5. Not a security boundary in process mode

- `BENCHY_RUNTIME=process` is a convenience runtime. It shares the host network
  and filesystem limits are `ulimit`s. **It is not an isolation boundary** and
  every report says so.
- Docker mode is the isolated runtime. Verifier containers use
  `--network none` (kernel-enforced). Docker agent containers use the
  `benchy-egress` bridge with metadata pinning and dropped capabilities, but
  **routed destination filtering is modeled and audited, not host
  iptables/NAT-enforced** (`HostNatAdapter` is the seam).
- An agent with a route can still reach an arbitrary routable destination.
  Verifier isolation does not prove a benchmark's verifier is well authored;
  a malicious `test.sh` that writes a reward without grading is a broken
  benchmark, not something Benchy can detect.
- Sandboxes protect the measurement, not the host from a deliberately malicious
  task you chose to run.

## 6. No real agent PASS yet

This is the most important limitation for launch claims.

- The deterministic acceptance demo is a **fixture** run: the built-in
  `terminal-bench-lite` tasks and `fixture-model`, scored **2/2, 0 excluded**,
  bundle verified. It proves plumbing and evidence, not model quality.
- The real-model canary is a **FAIL**: `cargo-flight-dispatch` on NVIDIA NIM
  with mini-swe-agent 2.4.6, **1 attempted / 1 scored / 0 excluded**, 11 of 40
  verifier checks failed, 27 calls, 419 s, cost **unknown**. Its bundle verifies.
  It is published in [`EXAMPLE-REPORT.md`](EXAMPLE-REPORT.md).
- There is **no real coding-agent PASS** on a real benchmark task with zero
  exclusions and a verified bundle. Do not read the fixture demo as one.
- The real full 12-task run has not happened. The 12-task smoke set has been
  triaged to 12 healthy tasks, but the last all-task real run predates the
  fixes and excluded every trial as `INFRA_ENV`. A fresh 12-task run with zero
  infrastructure exclusions is still the next proof.

## 7. Harness portability is bounded

- The harness matrix proves three real headless harnesses on real benchmark
  tasks in derived images, each with a real `PASS` and a verified bundle — but
  with the **deterministic fixture model**, so it proves integration, not model
  quality.
- Proven live: mini-swe-agent `2.4.6`, Aider `0.86.2`, OpenCode `1.19.5`.
- Not attempted: Claude Code and Codex CLI (commercial comparison, out of
  ticket scope). Cline is `unsupported`: GUI-first with no documented headless
  CLI/SDK.
- Aider’s source-tree build path is covered offline by portability tests, not by
  a live matrix cell.
- OpenCode’s npm package does not install cleanly by itself on glibc slim
  images; the matrix pins the explicit `opencode-linux-x64` platform binary.
- The harness is installed into the benchmark’s agent image. A minimal image
  without `git`/Python/Node may still be incompatible with a given harness;
  preflight is not a guarantee.

## 8. Guided setup and assistant edges

- The setup assistant is a **selection and diagnosis** surface. It does not
  synthesize Claude Code/Codex/OpenCode manifests or bypass onboarding. The
  repository harness discovered by gates remains the executable under
  measurement.
- A running setup job cannot be interrupted inside a blocking clone or gate
  process. Cancellation is cooperative at phase boundaries, and the API exposes
  `cancel_requested` instead of pretending the work stopped.
- If the worker dies mid-job, the durable job is requeued while its attempt
  budget remains; after that it is `failed` with `SETUP_JOB_LOST`.
- `GET /setup/options` does not probe provider `/models` endpoints and makes no
  network calls. Only configured endpoints are shown; use `models probe` or
  `models preflight` explicitly for live checks.
- Draft editing is limited: a draft can change concurrency at review time (`PATCH
  /setup/sessions/{id}`); changing other inputs requires a new session.
- Incident approval is restricted to `RESTART_TRIAL` and `QUARANTINE_TASK`,
  the action types the existing run-actions API can execute. `REBUILD_ENV`,
  `RAISE_TIMEOUT`, `ESCALATE`, and `PROPOSE_RECIPE_PATCH` remain advisory. The
  approver name is a self-asserted audit assertion; the local API has no login.
- Live assistant setup on real repositories (OpenCode/Claude Code/Codex) is not
  proven in this worktree. Deterministic and fake-assistant paths are tested.

## 9. Operations and evidence edges

- **One worker per `BENCHY_HOME`** in v1. Two workers on one home are not
  supported. Use `benchy up`, which supervises API and worker.
- Retention is local-filesystem and Docker-only. `benchy clean` does not sweep
  the opt-in S3 artifact store or remote providers. Disk thresholds are
  advisory until the hard stop.
- Spot/VM preemption is handled only through the local node/preempt contract;
  there is no cloud autoscaler in this release.
- HMAC bundle signing is development integrity. Ed25519 needs `cryptography`
  and Sigstore needs `cosign`. Unsigned bundles still verify and are labelled
  unsigned.
- Rate limiting is per API process. Multiple API workers each keep their own
  bucket; enforce a global limit at the proxy.
- OpenTelemetry export is a no-op without a collector. There is no telemetry,
  analytics, or phone-home by default.
- Browser E2E is a CI gate and it also runs natively on this workspace's WSL2
  host since 2026-12-10, when `libatomic1` and Chromium’s system dependencies
  (`playwright install --with-deps chromium`) were installed; when that stack is
  unavailable the arm skips with an install hint and is a recorded gap, never a
  pass. The launch screenshots in this repository were captured with real
  Chromium through Playwright on the Windows host against the WSL server.

## 10. What would change these statements

A real agent PASS with zero exclusions and a verified bundle; a full 12-task run
after the triage fixes; live assistant setup on a real repository; live
Postgres/S3/OTel/Modal conformance; host-level egress enforcement; a native
Windows installer; and a hosted, authenticated multi-tenant service would each
retire a limitation above. Until then, the docs and launch post do not claim
them.
