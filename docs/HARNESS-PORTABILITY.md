# Harness portability and trial timeouts

A benchmark environment and a harness runtime are different artifacts. The
benchmark owns the agent image (Terminal-Bench builds it from
`environment/Dockerfile`); the harness is the coding agent under test. Mixing
them at trial time made every trial depend on tools the task image never
promised (git, a compiler, PyPI egress) and pushed install failures into the
measurement.

Benchy therefore prepares one **derived harness image** per benchmark agent
image and reuses it.

## Harness image model

```
benchmark agent image (task-owned)
        │
        │  FROM <agent image>
        │  RUN <exact harness install>
        │  RUN command -v <harness binary>
        ▼
benchy-harness-<name>-<content hash>
        │
        └─ used by the agent sandbox group for every trial
```

The executor passes the derived image to the agent group and **skips the
trial-time install**. The harness source checkout is still copied to
`/opt/benchy-harness` because some entrypoints use files from their checkout,
but no package manager runs during the trial.

### Cache key

The image tag is content-addressed by:

- the **base image id** (`docker image inspect --format '{{.Id}}'`, not the
  mutable tag),
- the harness **name** and **version**,
- the frozen manifest **content hash**, and
- the resolved **install plan** (kind, package, version, command).

The same key is reused across trials, runs, and concurrent workers. Builds are
serialised per tag, so a cache miss is built once. Changing any input produces
a new tag; no stale harness is silently reused.

### Install policy

| Harness | Derived-image install |
|---|---|
| `mini-swe-agent` source pin | Exact `mini-swe-agent==<manifest version>` from PyPI plus `mcp`. This is the same release the pin declares and needs no git or compiler in the benchmark image. |
| Aider source pin | Built from the copied source tree; when the base image lacks git, `MANIFEST.in` keeps `aider/resources/*` in the wheel. Aider still invokes git at runtime, so its benchmark image must provide it; the seam does not silently add tools the task did not declare. |
| Exact-package pin (`pin.kind = exact-package`) | `pip install <package>==<version>` or the npm equivalent. |
| `install.kind = none` | No derived image; the base image is used unchanged. |

The install uses `python` or `python3` (PEP 668 `--break-system-packages`) and
attempts `ensurepip` when pip is missing. There is no mutable `latest`
install anywhere.

### Failure semantics

If the base image is unavailable, or `docker build` fails, the trial stops with
`INFRA_ENV` and an actionable message naming the base image, harness, and build
error. It never continues without its harness. The failed group is recorded and
the trial is excluded, not scored.

The trial-time installer is retained **only as a last resort**:

- the process runtime (no Docker image layering), or
- an operator disabling `BENCHY_HARNESS_IMAGE_PREPARE`,
- and the existing no-git path: a source-pinned mini-swe-agent install falls
  back to the exact PyPI release (never `latest`).

That fallback is disclosed in a `harness.install_fallback` event.

Environment controls:

| Variable | Default | Meaning |
|---|---|---|
| `BENCHY_HARNESS_IMAGE_PREPARE` | `1` | `0` disables derived images and uses the trial-time installer. |
| `BENCHY_HARNESS_IMAGE_BUILD_TIMEOUT_S` | `1800` | Per-image build timeout. |

Events `sandbox.created` and `harness.preinstalled` carry the image tag, base
image, and cache-hit flag. Group statistics also record the derived image.

## Trial timeout precedence

The manifest's `capabilities.timeout_s` is a **fallback**, not a hard cap.

| Priority | Source | Field |
|---:|---|---|
| 1 | Per-run override | `budget.trial_timeout_s` (`benchy run start --trial-timeout N`) |
| 2 | Task-declared agent timeout | `task.toml [agent] timeout_sec` → `task.resources.timeout_s`; also accepts `verification.agent.timeout_seconds` |
| 3 | Harness manifest | `capabilities.timeout_s` or `entrypoint.timeout_s` |
| 4 | Default | `900s` |

The requested value is then clamped by:

- the run's `budget.max_wall_clock_s`, and
- the runtime ceiling `BENCHY_MAX_TRIAL_TIMEOUT_S` (default `28800s`, 8 hours).

The override can raise a trial above the task/manifest value, but not above the
run budget or the hard ceiling. A malformed `task.toml` cannot start an
unbounded sandbox.

### Disclosure

Every attempt emits `trial.timeout` with `effective_s`, `source`,
`requested_s`, `task_s`, `manifest_s`, `override_s`, `run_budget_s`,
`ceiling_s`, and `clamped_by`. The same block is persisted in
`trial.verification["timeout"]`, included in `trial.result` and
`agent.started`, and projected into the JSON report under
`timeouts` / `cost_dashboard.per_trial`. The Markdown report has a
**Trial timeouts** table.

`budget.trial_timeout_s` is part of the sealed run spec, so an override changes
the spec hash and is visible in evidence bundles. When unset it is omitted from
the budget payload, preserving existing spec digests.

## Testing status

The tag/cache contract, install-plan selection, no-git fallback, timeout
precedence, and the binary/permission path are covered offline in
`tests/benchy/test_benchy_harness_portability.py` (Docker calls are injected).

The real `docker build` path is **not** covered by the offline suite. It was
smoke-tested manually against an existing no-git Terminal-Bench agent image
(`evalops-tb-a31c25334532037f`, Python 3.12 + pip, no git):

- first call built `benchy-harness-mini-swe-agent-7d48e39887c5f1d5` in ~64 s;
- `docker run <tag> mini --help` succeeded;
- a second call returned `cache_hit: true` in ~0.05 s;
- `command -v git` inside the derived image still reported no git, proving the
  harness install does not depend on it.

The repeatable integration check is: build a derived image for a minimal base
(for example `python:3.12-slim` without git), run mini-swe-agent against the
gateway, and assert the trial emits `harness.preinstalled` and no
`pip install`. That check is Docker/network-dependent, so it is not part of the
offline suite.

That check now lives in `scripts/harness_matrix.py` and runs nightly in the
`harness-matrix` CI job. The matrix also covers Aider and OpenCode with exact
pins, requires a scored `PASS`, and verifies every evidence bundle. See
[HARNESS-MATRIX.md](HARNESS-MATRIX.md) for the compatibility table and the
honest gaps.
