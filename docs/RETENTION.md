# Retention, cleanup, and disk safety

Benchy writes runs, event mirrors, evidence bundles, content-addressed
artifacts, and (on Docker) derived harness and patch-mode git images.
`benchy clean` removes old material **only** when it can prove the material is
stale and owned by Benchy. When a rule is ambiguous, nothing is deleted.

## Commands

```bash
# Inspect first. Dry-run is explicit and never changes state.
benchy clean --dry-run

# Real cleanup of everything older than 30 days, keeping the newest 10 runs.
benchy clean --yes

# Only one scope, with a tighter age window and no keep-last floor.
benchy clean --runs --older-than 7d --keep-last 0 --dry-run
benchy clean --artifacts --older-than 2d --yes
benchy clean --images --containers --older-than 30d --yes

# Machine-readable plan / result (safe for scripts).
benchy clean --runs --artifacts --dry-run --json
```

| Flag | Meaning |
|---|---|
| `--dry-run` | Print the plan and make **no** database, filesystem, or Docker changes. |
| `--runs` | Sweep terminal runs and their run directories. |
| `--artifacts` | Sweep content-addressed blobs that no surviving run references, plus stale `artifacts/tmp` partial writes. |
| `--images` | Remove stale `benchy-harness-*` and `benchy-git-*` images. |
| `--containers` | Remove stopped containers labelled `benchy.managed=true` and named `benchy-*`. |
| `--older-than DUR` | Age window: `45s`, `30m`, `12h`, `7d`, `2w`, or plain seconds. Default `30d`. |
| `--keep-last N` | Always keep the newest `N` runs/containers/images. Default `10`; `0` disables the floor. |
| `--yes` | Delete without a prompt. Without it, an interactive terminal is asked and a non-interactive shell is refused (exit `2`). |
| `--json` | One JSON document: policy, disk status, candidates, kept items, deletions, skips, errors, and `never_deleted`. |

When no scope flag is given, all four scopes are considered. Run `--dry-run`
before the first real sweep; the plan is deterministic and shows the exact run
ids, blob hashes, container ids, and image tags.

## What is never deleted

These rules are enforced in `benchy/retention.py` and are part of the JSON
payload under `never_deleted`:

1. **Active or unfinished runs** — `DRAFT`, `PLANNED`, `QUEUED`, `RUNNING`, and
   `PAUSED` runs are never candidates.
2. **Runs holding an `ACTIVE` lease** — a worker still owns a sandbox; the lease
   wins even when the status row looks terminal.
3. **Verified evidence referenced by a report** — a run whose
   `recovery.bundle.verified` is true and whose bundle path is present is kept at
   any age. Reports and bundles of every retained run stay intact.
4. **Baselines referenced by a surviving run** — if a retained run names a
   `baseline_run_id`, that run is retained too.
5. **The Benchy home** — `BENCHY_HOME`, the SQLite database, the `repos/`
   directory, configuration files, the `runs/` and `artifacts/` roots, and the
   internal audit event streams `run_onboarding` / `run_worker` are never
   removed. Only children that match a planned item are touched. Path
   resolution refuses anything that escapes `runs_dir`.
6. **Artifact blobs referenced by any surviving run** — artifacts are
   content-addressed and may be shared across runs, so reference counting is the
   only deletion rule.
7. **Docker containers not owned by Benchy** — ownership requires **both**
   `benchy.managed=true` and a name beginning with `benchy-`. Running, paused,
   restarting, and unknown-state containers are never removed.
8. **Docker images not owned by Benchy** — every real tag must begin with a
   managed prefix, `benchy-harness-` or `benchy-git-`. If an image also carries
   a foreign tag, it is retained because removing by id would remove shared
   content. Benchmark base images are never candidates. A `benchy-git-*` image
   is a per-base-image-id cache, so sweeping one only costs a rebuild on the
   next patch-mode trial that uses that base image.
9. **Docker images used by any container** — even a stale-looking harness image
   is retained while a container references it.
10. **The `benchy-egress` network**, volumes, and every other Docker object —
    `benchy clean` only removes containers and images.

Deletion is re-checked at apply time: a run that was resumed or acquired a lease,
an artifact blob that became referenced, a container that started between
planning and deletion, an image that gained a container, or a filesystem path
that no longer matches the planned item is skipped and reported under
`skipped`.

Because `benchy clean --containers` only ever removes **stopped** containers, a
container left running by a killed gate has no owner: the local gate runs the
suite under `timeout -k`, so a suite that is SIGTERMed and then SIGKILLed can
leave its sandboxes `Up` with no Python teardown able to run. `ops/bin/container-reap.sh`
fills exactly that gap from the ops plane, not from retention: it selects a
container only when its name starts with `benchy-`, it carries
`benchy.managed=true`, `benchy.run` is present and is not `none`, it is running,
and it is at least `--older-than` old (default `60m`). The window has to clear
the gate's own worst case, or the reaper could take a sandbox a live gate still
owns: `local-ci.sh` bounds only its pytest step, at `PYTEST_TIMEOUT` +
`PYTEST_KILL_AFTER` = 2700 s + 30 s = 45.5 minutes, and its preamble suites are
not bounded at all, so the floor is a whole hour. `ops/bin/test-container-reap`
reads both constants back out of `local-ci.sh` and fails if the floor ever drops
below their sum.
`--run run_<id> --yes` is the explicit operator override for a named dead run.
It plans by default and removes only with `--yes`, it never touches
`benchy.run=none` containers or anything unmanaged, and it is separate from
`benchy clean` so the "retention never deletes a running container" invariant
stays literally true while a killed gate's orphans still get reaped. The gate
calls it once, best effort, after the verdict is posted.

## Disk preflight

Every `benchy run start` and `benchy demo` performs a `statvfs` check on the
filesystem that holds `BENCHY_HOME`, before any trial is queued:

| Level | Default threshold | Behavior |
|---|---|---|
| `warn` | under **10 GB free** or **10%** free | The run continues; the warning is written to `recovery.disk`, emitted as a `run.disk_warning` event, and printed by the CLI. |
| `error` | under **2 GB free** or **2%** free | The run is refused with a `VALIDATION_FAILED` error telling the operator to free space. A `run.disk_blocked` event is recorded. |

Thresholds are absolute bytes (the ratio is an additional guard on small
filesystems). Configure them with:

```bash
BENCHY_DISK_WARN_GB=25     # 0 disables the warning level
BENCHY_DISK_ERROR_GB=5     # 0 disables the hard stop
```

A filesystem that cannot be measured is reported as `unknown` and does not
block a run. The most recent result is in the JSON output of `benchy clean` and
in the run's `recovery.disk` object.

## Safety notes

- Stop `benchy up` before a **real** sweep if the worker might be finishing a
  run. Active runs are protected by status and leases, but a paused server can
  hold a lease that only expires by TTL.
- `--runs` removes database rows and the matching `runs/<run_id>` directory.
  Run `--artifacts` afterwards (or in the same invocation) to reclaim blobs that
  became unreferenced.
- `--artifacts` only understands the local filesystem artifact store. The
  opt-in S3 adapter is not swept by this command.
- Exit codes: `0` success (including dry-run and "nothing to do"), `2` usage or
  unconfirmed deletion, `3` an apply error was recorded.
- A Docker daemon that is absent or unreachable skips the image/container
  scopes with an explanation; it is not an error and never blocks a run.
