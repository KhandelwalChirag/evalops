# The live benchy service

The dashboard/API on `127.0.0.1:8787` (what agents and the human call) runs from
**one** checkout, and only one:

```
/home/devstop/benchy-service          # service checkout, branch `service`, == origin/master
/home/devstop/benchy-service-up.log   # its stdout
```

`ops/bin/benchy-service` owns it:

```bash
ops/bin/benchy-service status     # pid, checkout, server HEAD, drift -> named warning
ops/bin/benchy-service update     # fetch + ff-only to origin/master (refuses a dirty tree)
ops/bin/benchy-service restart    # stop, then start from the service checkout
ops/bin/benchy-service logs
```

`status` exits `0` when the server HEAD equals `origin/master`, `3` when nothing
is listening, and `5` when the server is running stale code, from a dirty tree,
or **from a checkout that is not the service location** (`FOREIGN CHECKOUT:`).
A stale verdict is printed as `STALE CHECKOUT: …` and a wrong location as
`FOREIGN CHECKOUT: …`, never left to be discovered as an `INFRA_ENV` exclusion
mid-run. The location matters even when the foreign tree's HEAD happens to equal
`origin/master`: its worker owns the home and executes every run there.

## One worker, one build per home

A `~/.benchy` home has exactly one worker process and one executing build
(`t_84f3c7ef`). A second `benchy up` against the same home is refused at startup
with the live worker's pid and build (`benchy/worker.py`); on 2026-12-09 a
second server from the shared checkout started against the service's home,
revoked its live leases as "worker restarted" (`LEASE_LOST`) and finalised three
of five arms with pre-`#110` code.

- `benchy handoff evaluate` (and any run start) refuses when the live worker's
  build differs from the caller's, naming both builds; nothing is enqueued.
- Every bundle records the submitting and executing build in
  `report.json` (`run.build`, `config.build`) and `manifest.json`; `compare`
  refuses bundles from different builds, and refuses a bundle whose own
  `build.consistent` is `false`.
- Recover from a refusal by `ops/bin/benchy-service restart` (same checkout as
  the caller) or by running the measurement from the service checkout.
- The nightly gate (`ops/prompts/qa-nightly.md`) runs `benchy demo` in a fresh
  `mktemp -d` home and verifies the bundle it printed. The default `~/.benchy`
  belongs to the service's worker; a demo there is refused by design, not raced.
- A worker started by **old** code writes no heartbeat row, so no new guard sees
  it, and a run it finalises carries no `build` block — it reads as "legacy" to
  `compare`. Only stopping that process closes the window; `benchy-service
  status`'s exit 5 (`FOREIGN CHECKOUT:`) is how you find it.

## Why not the shared checkout

`/mnt/c/Users/hkhan/evalops` is the human/agent checkout: it is shared by every
session, routinely 100+ commits behind `origin/master`, and usually carries
uncommitted control-plane edits from another actor. On 2026-12-05 a `benchy up`
server started there executed a checkout 115 commits behind and every harness
that installs from PyPI failed at image build (`dockerfile parse error` on the
multi-line `RUN` launcher in the old `benchy/execution/harness_image.py`), so
the trials were excluded as `INFRA_ENV` (card `t_aaf8c3e9`). Never start the
service from the shared checkout, and do not "fix" it with `git pull` while
other sessions are writing to it.

## Boot recovery

After a reboot, the API is not supervised by cron or a systemd unit; bring it
back with:

```bash
ops/bin/benchy-service update
ops/bin/benchy-service start
ops/bin/benchy-service status
```

The service checkout is a clone of the GitHub repo with its own `.env`, so it
survives reboots, `git worktree prune`, and the watchdog's orphan-worktree
sweep — none of which can move it.
