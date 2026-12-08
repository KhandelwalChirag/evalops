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
is listening, and `5` when the server is running stale code or from a dirty
tree. A stale verdict is printed as `STALE CHECKOUT: …`, never left to be
discovered as an `INFRA_ENV` exclusion mid-run.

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
