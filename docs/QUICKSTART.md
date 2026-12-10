# Quickstart — install, guided setup, run, verified evidence

**Status:** verified 2026-11-16 on WSL2/Linux, Python 3.12.15, Docker 29.7.2,
Benchy 2.1.0.
**Scope:** the shortest path a newcomer can follow from a checkout to a bundle
that verifies offline. The install, API, guided-setup, run, offline-verify, and
cleanup commands in this page were run with a throwaway `BENCHY_HOME`; the exact
command → result record, including what was covered by tests instead, is
[`DOCS-VERIFICATION.md`](DOCS-VERIFICATION.md).

## 1. Requirements

| Requirement | Notes |
|---|---|
| Linux, WSL2, or macOS | Native Windows is not supported; use WSL2. |
| Python 3.11+ | 3.11, 3.12, and 3.13 are supported in CI. |
| `git` | Required for the installer and harness onboarding. |
| Docker | Optional for the fixture demo, recommended for isolated scored runs. Onboarding gates fail closed without Docker unless you explicitly set `BENCHY_RUNTIME=process`. |
| Network | Needed to clone a remote repository or call a model provider. The fixture demo works offline. |

No database server, hosted account, or API key is required for the fixture demo.

## 2. Install

From a checkout:

```bash
bash install.sh
```

The installer detects Linux/WSL/macOS, uses `uv` when available, then `pipx`, then
a private virtualenv. It never starts a long-running server. It finishes with the
first-run commands and the dashboard URL.

Check the install:

```bash
benchy --version
benchy doctor
```

Expected on a clean, free port:

```text
benchy 2.1.0
... "ok": true ...
```

`benchy doctor` exits `1` when a **required** check fails. When the dashboard
port is busy, it asks the listener which home it serves
(`GET /api/v1/settings`) and sends it no credential:

- a dashboard already running for this home is `[pass] ... already running`;
- a Benchy dashboard serving a *different* home is a `[warn]` naming both homes;
- a Benchy dashboard that cannot confirm its home (an older server, or a
  token-guarded one whose token `doctor` does not carry) is a `[warn]`;
- a port held by anything that is not Benchy is a required `[fail]` (exit `1`).

Both `[warn]` cases are advisory and leave the exit code unchanged. Stop the
other instance or pick another port in any of these cases:

```bash
BENCHY_PORT=8800 benchy doctor
benchy up --port 8800 --open
```

Developer install instead of `install.sh`:

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
uv run benchy --version
uv run benchy doctor
```

## 3. Start the product

```bash
benchy up
```

It prints:

```text
Dashboard: http://127.0.0.1:8787/
Runtime: docker · database: ~/.benchy/benchy.db
```

`benchy dashboard` prints the URL without starting anything;
`benchy dashboard --json` is suitable for scripts. Add `--open` to launch a
browser. Keep the default loopback binding unless you have read
[`../SECURITY.md`](../SECURITY.md) and [`TLS-REVERSE-PROXY.md`](TLS-REVERSE-PROXY.md).

## 4. Guided setup in the browser

Open the dashboard and press **Start evaluation** (or go to `#/setup`). The
wizard has five steps:

1. **Repository** — HTTPS URL, `file://`, or a local path; commit/branch; subdir.
   The fixture shortcut fills `fixture://demo-harness`.
2. **Benchmark and scope** — one or more benchmark versions with task count,
   health, verifier mode, license, and digest. Choose a full run or explicit task
   subset.
3. **Model and provider** — a configured endpoint, or a custom model id, base
   URL, and key. Keys are shown only as present/absent after save; the client
   clears the field and never renders the value back.
4. **Assistant harness** — Claude Code, Codex, OpenCode, or built-in. The UI
   reports whether the CLI is installed on the API host; the repository harness
   found by onboarding remains the executable under measurement.
5. **Review and start** — immutable task rows, trials, verifier repeats, budget,
   and concurrency. Press **Start evaluation**.

![Review step of the guided setup](benchy/images/guided-setup-review.png)

### What happens after Start

Start is asynchronous. The API returns `202` with a durable setup job; the page
polls the server instead of keeping an HTTP request open for minutes:

```text
resolving → cloning → gates → freeze → plan → queued → run
```

- `resolving` resolves the exact commit; `cloning` only runs when a remote
  checkout is actually needed.
- `gates` runs the nine deterministic onboarding gates.
- `freeze` freezes a gated manifest; `plan` creates and plans the run.
- `queued` starts the run and links its dashboard URL.

The phase list, attempt count, and errors are durable. Reloading resumes the same
session. **Cancel setup** is cooperative: a running job reports
`cancel_requested` and stops at the next phase boundary, not mid-clone or
mid-gate. A `failed` or `cancelled` session can be retried with its saved inputs.

![Async setup phases with cancel and retry](benchy/images/guided-setup-phases.png)

### Concurrency provenance

Leave **Max concurrency** blank to use the `/api/v1/system/capacity`
recommendation, or set an explicit value. The review panel always reports the
source:

| Provenance | Meaning |
|---|---|
| `recommended` | blank input; the capacity recommendation was applied |
| `explicit` | you set a value; it wins and is never rewritten |
| `default` | no recommendation fits; a conservative fallback is disclosed |

The reason names the limiting resource (CPU, memory, containers, safe cap,
requested value, insufficient resources, or Docker). The resolution is frozen
into the run spec before start. It never changes the worker setting
`max_workers`; applying it to the worker is a separate confirmed action.

### Assistant incidents and approvals

On a run, trial, Guardian card, or linked system issue, **Ask assistant** creates
a proposal-only incident. The diagnosis shows severity, confidence, evidence,
next checks, and filtered recommendations. If the live assistant is unavailable
or its answer is untrustworthy, the incident is labelled **Deterministic
fallback** — it is not presented as a model diagnosis.

**Approve action** is offered only for `RESTART_TRIAL` and `QUARANTINE_TASK`,
and the confirmation requires a reason and an approver name. The approval calls
the existing run-actions API and records the approver and incident id in the
audit trail. Other recommendation types are advisory only. No incident executes
itself, and the `proposal_only` invariant is displayed on every incident surface.
See [`benchy/assistant-incidents.md`](benchy/assistant-incidents.md).

Fallback proof (deterministic assistant, no model key):

```bash
curl -sS -X POST http://127.0.0.1:8787/api/v1/assistant/incidents \
  -H 'Content-Type: application/json' \
  -d '{"run_id":"<run_id>","assistant_harness":"deterministic","focus":"why did this fail?"}'
```

## 5. Read the run and verify the evidence

The run page answers status, score, exclusions, retries, spend, tokens, elapsed
time, Guardian/issues, and evidence. When the run completes:

- **Report** shows the denominator, per-task rows, verifier repeats, exclusions,
  cost status, recovery audit, and reproducibility block.
- **Evidence** shows the bundle digest, artifact names, and 64-hex hashes; the
  banner reports whether every hash was recomputed.

![Completed guided run](benchy/images/guided-run.png)

Verify without the API or the original database:

```bash
benchy verify "${BENCHY_HOME:-$HOME/.benchy}/runs/<run_id>/bundle"
```

Expected shape:

```json
{
  "ok": true,
  "artifacts_checked": 18,
  "manifest_digest": "...",
  "errors": [],
  "warnings": []
}
```

`benchy run verify <run_id>` asks the API for the linked bundle and runs the same
check. `benchy ci <run_id>` is the strict gate: it exits nonzero on a scored
failure, any exclusion, missing evidence, or an unverifiable bundle.

## 6. What the acceptance demo proves

`benchy demo` executes the same path the console does, with a fixture model, so
an install can be proven without a key or a network:

1. Start locally; a default project and built-in catalog are created.
2. Resolve the fixture harness repo to a 40-hex commit and scan it.
3. A bounded onboarding agent proposes a headless manifest; nine required gates
   run (clone, install, reproducible build, headless boot, one task, gateway
   transcript, clean exit, no task mutation, resources).
4. Freeze the manifest.
5. Plan two Terminal-Bench-style tasks, one model, two verifier repeats.
6. Run each trial in a fresh group, through a per-trial model gateway.
7. A planted OOM kills the first attempt; Guardian classifies `INFRA_SANDBOX`,
   records a `RESTART_TRIAL` action, and retries in a fresh sandbox.
8. Both trials pass reproducibly; cost and tokens are recorded.
9. The run exports a content-addressed bundle with report, events, verification,
   and artifacts.
10. `benchy verify <bundle>` recomputes the manifest digest and every artifact
    hash without the API or the original database.

Each acceptance test in [16-mvp-acceptance.md](benchy/16-mvp-acceptance.md) maps
to an executable test; see [20-implementation.md](benchy/20-implementation.md).

## 7. CLI-only path

If you prefer the terminal, `benchy up` still has to be running for API-backed
commands:

```bash
# discover the ids to use
benchy harness list --json
benchy benchmarks list --json
benchy models list --json

# estimate full vs subset before spending
benchy run preflight --benchmark <benchmark_version_id> --model <model_ref> --json

# start and wait for the terminal state; --verify fails if the bundle is bad
benchy run start \
  --harness <harness_manifest_id> \
  --benchmark <benchmark_version_id> \
  --tasks <task-a>,<task-b> \
  --model <model_ref> \
  --trials 1 --repeats 2 \
  --wait --verify

benchy run report <run_id> --format md
benchy run verify <run_id>
benchy ci <run_id>
```

The full command surface, with every flag, is in [`CLI.md`](CLI.md). Every data
command supports `--json`;
exit codes are stable (`0` success, `1` failed measurement/verification, `2`
usage/API error, `3` infrastructure error, `4` reachable but not healthy —
`benchy health` got an answer that was not `status: "ok"` — or a refused handoff,
where `benchy handoff evaluate` printed a `BLOCKED`/`UNSUPPORTED` verdict).

## 8. Housekeeping

Inspect retention without deleting anything:

```bash
benchy clean --dry-run
benchy clean --runs --artifacts --dry-run --json
```

Delete only stale, Benchy-owned material:

```bash
benchy clean --yes
```

Active runs, runs with an active lease, verified bundles referenced by a report,
baselines of surviving runs, referenced artifact blobs, non-Benchy containers,
and all benchmark base images are never deleted. Read the full contract in
[`RETENTION.md`](RETENTION.md).

If a worker crashes or a node is preempted, restart `benchy up` and read
[`RECOVERY.md`](RECOVERY.md). Recovery is auditable: a requeued or excluded trial
always carries a reason and evidence, and mid-trial resume is not implemented.

## 9. Troubleshooting

| Symptom | Cause / action |
|---|---|
| `benchy doctor` fails on the dashboard port | The port is held by something that is not Benchy. Stop it or use `BENCHY_PORT=8800 benchy up --port 8800`. |
| `benchy doctor` warns on the dashboard port | A dashboard for another home (or one that cannot confirm its home) owns 8787. Stop that instance or use `BENCHY_PORT=8800 benchy up --port 8800`. |
| Onboarding gates fail without Docker | Start Docker, or explicitly set `BENCHY_RUNTIME=process` and accept that it is not an isolation boundary. |
| Setup sits in `gates` | The worker is running the real install/boot gates. Poll the session; cancel stops at a phase boundary. |
| Run page says “evidence not verified” | Run `benchy run verify <run_id>` and inspect `errors`; do not hand-edit the bundle. |
| A model call has no price | Cost is reported as **unknown**, never `$0.00` known. Register pricing or accept the unknown. |
| Trial was requeued after a crash | Expected. It restarts from a clean environment; inspect `recovery.recovery_audit` and the events. |
| Need a different port or home | `--port`, `BENCHY_PORT`, `--home`, or `BENCHY_HOME`. |

## What next

- [`EXAMPLE-REPORT.md`](EXAMPLE-REPORT.md) — a real model run plus the fixture
  acceptance demo, with exact bundle provenance.
- [`LIMITATIONS.md`](LIMITATIONS.md) — what this is not, including no hosted
  SaaS, no mid-trial resume, no native Windows, and no multi-container tasks.
- [`BENCHMARK-TRIAGE.md`](BENCHMARK-TRIAGE.md) and
  [`HARNESS-MATRIX.md`](HARNESS-MATRIX.md) — quantified benchmark and harness
  status, including what is still unproven.
