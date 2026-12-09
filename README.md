# Benchy

**A complete hands-off benchmarking suite for coding agents.** Point it at a
repository, pick benchmarks and models, and get a reproducible, defensible result
with evidence you can verify offline — without building the environment by hand.

Local-first by default: one API, one worker, and a web console on your machine,
SQLite and filesystem storage, no account, no hosted service, no telemetry. The
measurement kernel inside the suite — task/recipe/trial, verifier isolation,
gateway, taxonomy, content-addressed evidence — is the `evalops` package that
ships with it; it is one component, not a separate product to adopt.

![Benchy run console](docs/benchy/images/run-console.png)

## Why

Agent teams change prompts, models, tools, and scaffolding every week. They need
to know whether the change made the agent better, whether the environment or
verifier changed the answer, whether a failure was real, and whether they can
prove it to someone who does not trust them.

Benchy is not a leaderboard. It is private regression infrastructure built around
four non-negotiables:

1. **The verifier is isolated.** A fresh sandbox, the agent's patch or declared
   artifacts, gold restored afterwards — an agent cannot edit its way to a pass.
2. **The denominator is honest.** Every exclusion has a class, a reason, and
   evidence; infrastructure failures are never counted as model losses.
3. **A failure is a measurement only when it is reproducible.** Verifier repeats
   run on identical artifacts; disagreement is `VERIFIER_UNSTABLE` and excluded.
4. **Cost is a measurement.** `KNOWN`, `KNOWN_FREE`, or `UNKNOWN` — unknown is
   shown as unknown, never `$0.00`, and token caps enforce the budget.

Agents propose. Deterministic gates, the scheduler, and typed recovery actions
dispose.

## Install

Requires Python 3.11+, `git`, and a POSIX shell. Docker is recommended for
isolated scored runs; Linux, WSL2, and macOS are supported (native Windows is not
— use WSL2). No database server, account, or API key is needed for the demo.

```bash
bash install.sh          # uses uv, then pipx, then a private venv
benchy doctor            # Python, Docker, port, home, and model checks
benchy up --open         # API + worker + web at http://127.0.0.1:8787/
```

`install.sh` never starts a long-running server; `benchy up` prints the dashboard
URL before it serves. If port 8787 is busy, use `benchy up --port 8800 --open`.

## One run to a verified bundle

```bash
benchy demo
```

A fixture repository goes through onboarding gates, two tasks with two verifier
repeats each, a planted OOM that Guardian recovers, a report, and a portable
evidence bundle; the command exits `0` only if the bundle verifies. No key and no
network are needed. Docker is used when it is reachable; onboarding gates fail
closed without it, so on a Docker-less machine set `BENCHY_RUNTIME=process`
explicitly to run the fixture on the host.

Then prove the same bundle offline, without the API or its database:

```bash
benchy verify "${BENCHY_HOME:-$HOME/.benchy}/runs/<run_id>/bundle"
benchy verify docs/example-run/cargo-flight-dispatch-canary --json   # committed real example
```

In the browser, **Start evaluation** (`#/setup`) runs the same path against your
own repository, with model and provider selection before anything is spent.

![Guided setup: review, async onboarding phases, completed run, verified evidence](docs/benchy/images/guided-setup-flow.gif)

A step-by-step walkthrough, including the CLI-only path and troubleshooting, is
in [`docs/QUICKSTART.md`](docs/QUICKSTART.md).

## Documentation

| Document | Answers |
|---|---|
| [`docs/QUICKSTART.md`](docs/QUICKSTART.md) | How do I go from checkout to a verified bundle? |
| [`docs/CLI.md`](docs/CLI.md) | What does every command and flag do? |
| [`docs/RUNTIME.md`](docs/RUNTIME.md) | Runtime modes, egress, credentials, storage, signing, deployment. |
| [`docs/CONSOLE.md`](docs/CONSOLE.md) | What does the web console look like, screen by screen? |
| [`docs/TRUST.md`](docs/TRUST.md) | What is guaranteed, how is it enforced, and which test proves it? |
| [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md) | What is this not, and which live gaps remain? |
| [`docs/EXAMPLE-REPORT.md`](docs/EXAMPLE-REPORT.md) | What does a real report and bundle look like? |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | How is the system shaped, and which modules exist? |
| [`docs/RETENTION.md`](docs/RETENTION.md) | What does `benchy clean` never delete? |
| [`docs/RECOVERY.md`](docs/RECOVERY.md) | What happens after a crash, lease expiry, or preemption? |
| [`SECURITY.md`](SECURITY.md) | How do I report a vulnerability or harden a deployment? |
| [`docs/LAUNCH-TEST-GATE.md`](docs/LAUNCH-TEST-GATE.md) | What is the release gate, and how do I run it? |
| [`docs/benchy/README.md`](docs/benchy/README.md) | Product brief, PRD, contracts, decisions, acceptance map. |
| [`docs/DOCS-VERIFICATION.md`](docs/DOCS-VERIFICATION.md) | Which documented commands were actually run, and with what result? |
| [`CHANGELOG.md`](CHANGELOG.md) | What changed, release by release? |

The command surface is `benchy --help` and `benchy <command> --help`; the API is
documented in [`docs/benchy/11-api-spec.md`](docs/benchy/11-api-spec.md) and the
guided-setup contract in [`docs/benchy/setup-api.md`](docs/benchy/setup-api.md).

## Product and kernel

Benchy is the product. **evalops**, in `evalops/`, is the measurement kernel
underneath it: task/recipe/trial, verifier isolation, the model gateway, the
failure taxonomy, and evidence hashes. The product adds onboarding, planning, a
durable queue, Guardian recovery, the API and web console, reports, and portable
bundles. [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) shows the split.

## Repository layout

| Path | What it is |
|---|---|
| `benchy/` | The product: API, durable queue, planner, Guardian, verifier, gateway, CLI, and the web console. |
| `evalops/` | The measurement kernel: tasks, recipes, trials, verifier isolation, and evidence hashes. |
| `docs/` | Product and operator documentation — the table above is the map; [`docs/QUICKSTART.md`](docs/QUICKSTART.md) is the walkthrough. |
| `examples/` | Example benchmark suites and task fixtures for `benchy run` and the suite loaders. |
| `scripts/` | Developer, launch, and release utilities, including the offline security audit. |
| `tests/` | The `benchy` acceptance suite and the release-gate tests. |
| `website/` | The static marketing site, including a committed real run bundle at `website/demo/bundle` that `benchy verify` checks offline. Not part of the installed package. |
| `ops/` | Maintainers' agent control plane: team roles, policy, budget, the north star, dated reports, and the scripts that run local CI and the merge gate. Not part of the installed package or the runtime. |

`install.sh`, `pyproject.toml`, `uv.lock`, and the `Makefile` are the install and
build entry points; `.github/` holds the CI workflow, and `AGENTS.md` holds the
operating rules for AI coding agents working in this repository.

## Known boundaries

Short version: not a hosted SaaS, not a mid-trial resume system, not
multi-container, not a native Windows app, not a leaderboard, and not yet proof
of model quality — there is no real agent PASS yet. The full list, with evidence
and the live gaps, is [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md).

## Testing

```bash
uv run pytest -q      # offline suite
make launch-gate      # fast local release gate
```

CI runs the suite on Python 3.11, 3.12, and 3.13; the full release gate is in
[`docs/LAUNCH-TEST-GATE.md`](docs/LAUNCH-TEST-GATE.md). The Benchy acceptance
suite is [`tests/benchy`](tests/benchy).

## License

MIT.
