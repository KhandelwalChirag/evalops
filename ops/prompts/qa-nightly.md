# QA nightly gate — 22:00

A verdict is only worth the tree it names. Every gate below runs in a worktree
pinned at `origin/master`, never in the shared checkout
`/mnt/c/Users/hkhan/evalops`: that tree carries other agents' uncommitted work and
drifts from `origin/master` by design (POLICY, Measurements). On 2026-12-10 it was
**38 commits behind**, so the first unit run of that fire measured the 12-09 tree
until it was killed as off-target (`t_cfe023ec`). If no pinned worktree can be cut,
stop and file an infra card — a green from the shared checkout is not a gate.

0. Evidence first, before any gate runs:
   `mkdir -p ops/reports/qa/raw/$(date +%F)` and append one line —
   `<ISO ts> fire start` — to `ops/reports/qa/raw/$(date +%F)/progress.log`.
   That file is the only trace a hung or capped fire leaves: `ops/bin/cron-fire-guard.sh`
   stops any fire that outlives its wall-clock cap and quotes this file in the cron
   output record, so it must be written as the gates run, never at the end. Both paths
   are in the **shared checkout** `/mnt/c/Users/hkhan/evalops`, because that is where the
   guard reads them from: write the file there, never commit it.
1. If `ops/STOP` exists, stop. If `ops/reports/qa/raw/$(date +%F)/guard.log` exists, the
   previous fire was capped — start the report with that line.
2. Read `AGENTS.md`, `ops/POLICY.md`, and recent merges. Then pin the tree — everything
   after this depends on `PIN`:

   ```
   wsl bash -lc 'cd /mnt/c/Users/hkhan/evalops && git fetch -q origin && WT=/home/devstop/qa-nightly-$(date +%F) && (git worktree remove --force "$WT" 2>/dev/null || true) && git worktree add --detach "$WT" origin/master >/dev/null && git -C "$WT" rev-parse HEAD'
   ```

   A second fire on the same day replaces that worktree (`remove --force` above); a path
   that exists but is not a registered worktree makes `add` refuse — cut the pin somewhere
   else, print the new path, and say so in the report. Either way the printed SHA is
   `PIN`: never fall back to the shared checkout to keep a fire moving.

   Keep the 40-character output as `PIN` and its first 7 as `pin12`, and append
   `<ISO ts> pin=<PIN> worktree=<WT> origin/master` to `progress.log` before the first
   gate. The worktree is WSL-native on purpose: `install.sh` fixtures checked out on the
   Windows side come back CRLF, and a Windows-created worktree is not usable by WSL git.
   The pin is fixed for the fire even when `origin/master` moves mid-run: the report names
   the pin as the tree tested and says what master moved to.
3. Run each gate with `cwd` = the pinned worktree and
   `PY=/mnt/c/Users/hkhan/evalops/.venv/bin/python` (the one shared venv — POLICY forbids
   copying or rebuilding it for a card):
   - `$PY -m pytest -q`
   - `$PY -m pytest tests/test_docker_integration.py -q`
   - `DEMO_HOME=$(mktemp -d /tmp/benchy-gate-demo.XXXXXX); $PY -m benchy demo --home "$DEMO_HOME"`
     — the demo gets **its own home on purpose**. The default `~/.benchy` is owned by
     the live service's worker, and one home admits exactly one worker (`t_84f3c7ef`),
     so a demo on the default home is refused (`CONFLICT`) by design. Keep
     `$DEMO_HOME` for the next step; never point the gate at the default home.
   - `$PY -m benchy verify "$DEMO_HOME"/runs/run_*/bundle` — or the bundle path
     `benchy demo` printed, which is under `$DEMO_HOME/runs/<run_id>/bundle`
   - `$PY -m benchy doctor` — read-only, and the one gate that reads the **default**
     home on purpose: that is where the running dashboard and its port live
   - `make launch-gate PY=/mnt/c/Users/hkhan/evalops/.venv/bin/python` — run as
     `wsl bash -lc 'cd <WT> && make launch-gate PY=<venv>'`
     (host prerequisite: GNU `make`; install with
     `wsl -u root bash -lc 'apt-get install -y make'` — as `devstop`, `sudo`
     needs a password the agent cannot supply)

   Three harness facts, each measured on the 2026-12-10 fire, so none is recorded as a
   gate failure:

   - `$PY -m benchy`, never `.venv/bin/benchy`: the console script's `sys.path[0]` is
     `.venv/bin`, so from a worktree its editable finder runs the **shared checkout's**
     `benchy` and the gate reports on a tree it did not choose. `-m` puts the worktree
     cwd first (`Makefile` lines 11–17 prove it).
   - `make launch-gate` without `PY=` exits 2 —
     `make: .venv/bin/python: No such file or directory` — because a worktree has no
     `.venv` of its own. That is the Makefile's default resolving, not a red gate: rerun
     with `PY=` and record the rerun.
   - record `git -C <WT> status --porcelain | wc -l` before the gates start. A pinned
     worktree must be clean; a non-zero count means something wrote into the tree being
     measured, and the verdict is already suspect.

   After EACH gate returns — pass, fail or timeout — append one line to
   `ops/reports/qa/raw/$(date +%F)/progress.log` before starting the next one:
   `<ISO ts> gate=<name> rc=<exit> secs=<elapsed> tree=<pin12> | <one line of result>`.
   Never batch these lines at the end: a fire that hangs or is capped must still show the
   gates it finished.
4. For every failure, create a card assigned to `lead` with: command, full
   error, expected vs actual, the pinned SHA, smallest reproduction, and the run or
   bundle path. Link the failing CI run. Say which tree it reproduced in — a failure that
   only reproduces in the shared checkout is a harness finding, not a product one.
5. Verify the last day's merged PRs on the pin. Their merge commits are ancestors of
   `origin/master`, so the pinned worktree already contains them; re-run the tests they
   claimed to run with the same `cwd` and `PY=`. If a merge commit is not an ancestor of
   the pin (it landed after the fetch), cut a second detached worktree at that commit and
   say so — never fall back to the shared checkout.
6. Write `ops/reports/qa/$(date +%F).md` with pass/fail counts, skips, and new cards. It
   opens with the tree, because a result without one is unattributable:

   | What | Value |
   |---|---|
   | Tree gated | `<full PIN>` — *<subject>* |
   | Worktree | `<WT>` (WSL-native, clean, `import benchy` → worktree) |
   | Venv | `/mnt/c/Users/hkhan/evalops/.venv/bin/python` (`-m`, `cwd` = worktree) |
   | Master during the fire | `<sha>` → `<sha>` (moved N times) |

   Commit it in a worktree based on current `origin/master`, never in the shared
   checkout (POLICY, Measurements), and push. The raw logs stay where the guard reads
   them; the report is the only file that gets committed, and never from that tree.
7. Reply with: gate results, the pinned SHA, new cards, and whether the release is blocked.

Never fix the bug you found. A skipped test is not a pass. If Docker or WSL is
broken, file an infra card and tell `chief`.
