# Benchy is now open source: hands-off evaluation for coding agents, with evidence

**Published:** 2026-11-16 · **Version:** 2.0.0 · **License:** MIT
**Repository:** https://github.com/KhandelwalChirag/evalops

Benchy is local-first benchmarking and evaluation for coding agents. Connect a
repository, choose benchmarks and models, and get a reproducible result — with
the denominator, the failures, the cost truth, and a bundle you can verify
offline.

It is not a leaderboard and not a hosted service. It is private regression
infrastructure you run on your own machine.

---

## Install in one command

From a checkout:

```bash
git clone https://github.com/KhandelwalChirag/evalops.git
cd evalops
bash install.sh
benchy doctor
benchy up --open
```

The installer supports Linux, WSL2, and macOS. It uses `uv`, `pipx`, or a private
virtualenv, and it never starts a long-running server for you. Python 3.11+ and
`git` are required; Docker is optional for the fixture demo and recommended for
isolated scored runs. No account, hosted API, or database server is involved.

If port 8787 is busy, `benchy up --port 8800 --open`.

---

## What ships today

### A guided setup that survives a long onboarding

The web console's **Start evaluation** flow is five steps: repository,
benchmark/scope, model/provider, assistant harness, review. Starting is
asynchronous: the API returns `202` with a durable job, and the page follows
server phases (`resolving → cloning → gates → freeze → plan → queued → run`)
instead of holding an HTTP request open. Phase history survives a restart, a
reload resumes the same session, cancellation is cooperative at phase
boundaries, and a failed or cancelled setup can be retried with its saved inputs.

![Guided setup review](benchy/images/guided-setup-review.png)

### A run console that shows the denominator

The first screen answers: did it finish, what is the score, what was excluded,
how many retries, what did it cost, how long did it take, and what does Guardian
see? The Report and Evidence tabs show verifier repeats, cost status (`KNOWN`,
`KNOWN_FREE`, `UNKNOWN`), recovery audit, bundle digest, and artifact hashes.
Unknown price is rendered as **unknown**, never `$0.00` known.

![Completed guided run](benchy/images/guided-run.png)

### Concurrency with provenance

Concurrency is recommended from live capacity or set explicitly. The resolution
is labelled `recommended`, `explicit`, or `default`, names the limiting resource,
is frozen into the run spec before start, and never silently rewrites the
worker's `max_workers`.

### Assistant incidents, proposal-only

**Ask assistant** creates a durable incident on a run, trial, Guardian card, or
linked system issue. It shows the diagnosis, severity, confidence, evidence,
next checks, and filtered recommendations. If the live assistant is unavailable
or untrustworthy, the result is explicitly labelled **Deterministic fallback**.
A human can approve `RESTART_TRIAL` or `QUARANTINE_TASK` with a reason and an
approver name; the approval goes through the existing run-actions API and is
recorded in the audit trail. The copilot never executes anything itself.

### Cleanup and recovery that do not hide failures

- `benchy clean --dry-run` prints the exact plan before anything is deleted.
  Verified bundles, active runs, active leases, baselines, referenced blobs,
  non-Benchy Docker objects, and benchmark base images are protected.
- Worker crashes, lease expiry, and node preemption are recovered with audit
  events. Every requeued or excluded trial carries a reason and evidence, and
  `benchy ci` fails on any exclusion.
- Mid-trial resume is **not** implemented. A retried trial restarts from a clean
  environment; a checkpoint is evidence and a restorable snapshot, not a
  continuation of the agent's session.

---

## Verified receipts

These are the claims this launch can support today. Each has a command or a
committed artifact behind it.

| Receipt | Result |
|---|---|
| Clean install + `benchy doctor` + `benchy up` | Verified 2026-11-16 on WSL2/Linux, Python 3.12.15, Docker 29.7.2; commands and outputs recorded in [`DOCS-VERIFICATION.md`](DOCS-VERIFICATION.md). |
| Deterministic acceptance demo | `benchy demo` → COMPLETED, **2/2 scored, 0 excluded**, Docker isolated, planted OOM recovered, **18 artifacts verified**. |
| Guided setup in a real browser | Five wizard steps, asynchronous phases, cancel/retry controls, completed run page, and verified evidence captured from real Chromium; see the [screenshots and GIF](#screenshots) and `docs/benchy/images/`. |
| Real-model canary | `cargo-flight-dispatch` on NVIDIA NIM with mini-swe-agent 2.4.6: **1 attempted, 1 scored, 0 excluded, 1 FAIL (`MODEL_FAIL`)**; 0/2 verifier repeats; 27 calls; 419 s; cost **unknown**; **14 artifacts verified**. See [`EXAMPLE-REPORT.md`](EXAMPLE-REPORT.md). |
| Real harness matrix | Three real headless harnesses on real benchmark tasks in derived images, each a real `PASS` with a verified bundle: mini-swe-agent `2.4.6`, Aider `0.86.2`, OpenCode `1.19.5`. Every cell uses the deterministic fixture model, so this proves integration, not model quality. See [`HARNESS-MATRIX.md`](HARNESS-MATRIX.md). |
| Benchmark triage | The 12-task smoke set's six broken tasks were diagnosed and fixed or replaced; `payments-pipeline-fix` is explicitly excluded because it requires multi-container services. See [`BENCHMARK-TRIAGE.md`](BENCHMARK-TRIAGE.md). |
| Retention and recovery | Dry-run plans, never-delete rules, auditable requeues/exclusions, and a runbook are documented and tested; see [`RETENTION.md`](RETENTION.md) and [`RECOVERY.md`](RECOVERY.md). |

### What we are not claiming

- **No real agent PASS yet.** The fixture demo is 2/2, and the harness matrix
  passes with the fixture model, but the first real coding-agent PASS on a real
  benchmark task has not happened. The real canary is a FAIL with a clean
  denominator and a verified bundle.
- **No full 12-task real run yet.** The last all-task real run predates the
  triage fixes and excluded every trial as `INFRA_ENV`. Re-running the 12 healthy
  tasks with zero infrastructure exclusions is the next proof.
- **No hosted SaaS, accounts, billing, or multi-tenancy.** One local API, one
  worker, one operator token when enabled.
- **No native Windows.** Use WSL2. The `process` runtime is not a security
  boundary.
- **No multi-container tasks.** Sidecars and `docker-compose` services are out of
  scope.
- **No live Postgres/S3/OTel/Modal/OIDC claims.** Those are adapter seams; they
  fail honestly without drivers and credentials.
- **No mid-trial resume.** Retries restart clean.
- **No leaderboard.** Comparisons are local and paired; no significance claim is
  made without enough trials.

The full list is in [`LIMITATIONS.md`](LIMITATIONS.md).

---

## Screenshots

The guided-flow assets in [`benchy/images`](benchy/images/) were captured on
2026-11-16 from a live `benchy up` on a free loopback port with a throwaway
`BENCHY_HOME`, using real Chromium via Playwright (Windows host driving the WSL
server). The run is the deterministic fixture (`2/2`, 0 excluded) and the images
are not retouched. The animated walkthrough is
[`guided-setup-flow.gif`](benchy/images/guided-setup-flow.gif).

---

## Try it, then try to break it

```bash
bash install.sh
benchy demo                       # deterministic proof that the install works
benchy up --open                  # guided setup at http://127.0.0.1:8787/
benchy verify <bundle>            # recompute every hash offline
```

If a result looks wrong, the evidence is designed to let you show exactly why:
exact commit, frozen manifest, environment digest, per-trial transcript, verifier
repeats, exclusion reason, and content-addressed artifacts. A failure with zero
exclusions and a verified bundle is a measurement. An exclusion is labelled, not
hidden.

Issues and security reports: see [`SECURITY.md`](../SECURITY.md).
