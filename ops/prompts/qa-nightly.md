# QA nightly gate — 22:00

A verdict is only worth the tree it names. Every gate below runs in a worktree
pinned at `origin/master`, never in the shared checkout
`/mnt/c/Users/hkhan/evalops`: that tree carries other agents' uncommitted work and
drifts from `origin/master` by design (POLICY, Measurements). On 2026-12-10 it was
**38 commits behind**, so the first unit run of that fire measured the 12-09 tree
until it was killed as off-target (`t_cfe023ec`). If no pinned worktree can be cut,
stop and file an infra card — a green from the shared checkout is not a gate.

**Every `wsl` line in this prompt is `wsl -e bash -lc '…'`, never `wsl bash -lc '…'`.**
Plain `wsl bash -lc` is re-parsed by WSL's *default* shell before `bash` ever sees it,
so every `$WT`, `$PY`, `$DEMO_HOME` and every `$(…)` inside the string is expanded
there — against a shell that has none of those variables. Measured on this host on
2026-12-10: the step-2 pin under `wsl bash -lc` aborted `rc=134`
(`BUG: builtin/worktree.c:275: How come '' becomes empty after sanitization?`,
`git worktree add --detach ""`), and every gate line exited `127`
(`bash: line 1: -m: command not found`), while the same text under `wsl -e` printed the
SHA and `pytest 9.2.0` respectively. `-e` hands argv straight to `bash`. The one line
that keeps `wsl bash` is `wsl -u root bash -lc 'apt-get …'` below, which names no
variable and must stay root.

0. Evidence first, before any gate runs. Both paths are in the **shared checkout**
   `/mnt/c/Users/hkhan/evalops`, because `ops/bin/cron-fire-guard.sh` reads them from
   there — spell that path out instead of inheriting the job's `workdir`:

   ```
   wsl -e bash -lc 'cd /mnt/c/Users/hkhan/evalops && mkdir -p ops/reports/qa/raw/$(date +%F) && printf "%s fire start\n" "$(date -Iseconds)" >> ops/reports/qa/raw/$(date +%F)/progress.log'
   ```

   That file is the only trace a hung or capped fire leaves: the guard stops any fire
   that outlives its wall-clock cap and quotes this file in the cron output record, so it
   must be written as the gates run, never at the end. Write it there, never commit it.
1. If `ops/STOP` exists, stop. If `ops/reports/qa/raw/$(date +%F)/guard.log` exists, the
   previous fire was capped — start the report with that line.
2. Read `AGENTS.md`, `ops/POLICY.md`, and recent merges. Then pin the tree — everything
   after this depends on `PIN`:

   ```
   wsl -e bash -lc 'cd /mnt/c/Users/hkhan/evalops && git fetch -q origin && WT=/home/devstop/qa-nightly-$(date +%F) && (git worktree remove --force "$WT" 2>/dev/null || true) && git worktree add --detach --quiet "$WT" origin/master 2>/dev/null && git -C "$WT" rev-parse HEAD'
   ```

   That block must print **exactly one line: the 40-hex SHA**. `--quiet` drops
   `Preparing worktree …` / `HEAD is now at …` from stdout and `2>/dev/null` drops git's
   `Updating files: N%` progress from stderr — with only `>/dev/null` on `add` the
   captured output is 500+ lines of progress around the SHA, which is not a pin.

   A second fire on the same day replaces that worktree (`remove --force` above); a path
   that exists but is not a registered worktree makes `add` refuse — cut the pin somewhere
   else, print the new path, and say so in the report. Either way the printed SHA is
   `PIN`: never fall back to the shared checkout to keep a fire moving.

   Keep the whole 40-character output as `PIN` and its **first 12 characters** as
   `pin12` (the name is literal — 12, not 7), and append
   `<ISO ts> pin=<PIN> worktree=<WT> origin/master` to `progress.log` before the first
   gate. The worktree is WSL-native on purpose: `install.sh` fixtures checked out on the
   Windows side come back CRLF, and a Windows-created worktree is not usable by WSL git.
   The pin is fixed for the fire even when `origin/master` moves mid-run: the report names
   the pin as the tree tested and says what master moved to.
3. Run each gate inside WSL, with `cwd` = the pinned worktree and the one shared venv as
   `PY` (POLICY forbids copying or rebuilding it for a card). Every gate is one
   `wsl -e bash -lc` command of the shape
   `wsl -e bash -lc 'cd <WT> && PY=/mnt/c/Users/hkhan/evalops/.venv/bin/python && <gate>'`,
   so `$PY` is set in the same shell that uses it:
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
     `wsl -e bash -lc 'cd <WT> && make launch-gate PY=/mnt/c/Users/hkhan/evalops/.venv/bin/python'`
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
   claimed to run with the same `cwd`, the same `PY=` and the same `wsl -e bash -lc`
   form. If a merge commit is not an ancestor of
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
