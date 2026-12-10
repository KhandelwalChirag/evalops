# QA nightly gate — 22:00

0. Evidence first, before any gate runs:
   `mkdir -p ops/reports/qa/raw/$(date +%F)` and append one line —
   `<ISO ts> fire start` — to `ops/reports/qa/raw/$(date +%F)/progress.log`.
   That file is the only trace a hung or capped fire leaves: `ops/bin/cron-fire-guard.sh`
   stops any fire that outlives its wall-clock cap and quotes this file in the cron
   output record, so it must be written as the gates run, never at the end.
1. If `ops/STOP` exists, stop. If `ops/reports/qa/raw/$(date +%F)/guard.log` exists, the
   previous fire was capped — start the report with that line.
2. Read `AGENTS.md`, `ops/POLICY.md`, and recent merges.
3. Run each gate in WSL and capture exact output:
   - `.venv/bin/python -m pytest -q`
   - `.venv/bin/python -m pytest tests/test_docker_integration.py -q`
   - `DEMO_HOME=$(mktemp -d /tmp/benchy-gate-demo.XXXXXX); .venv/bin/benchy demo --home "$DEMO_HOME"`
     — the demo gets **its own home on purpose**. The default `~/.benchy` is owned by
     the live service's worker, and one home admits exactly one worker (`t_84f3c7ef`),
     so a demo on the default home is refused (`CONFLICT`) by design. Keep
     `$DEMO_HOME` for the next step; never point the gate at the default home.
   - `.venv/bin/benchy verify "$DEMO_HOME"/runs/run_*/bundle` — or the bundle path
     `benchy demo` printed, which is under `$DEMO_HOME/runs/<run_id>/bundle`
   - `.venv/bin/benchy doctor`
   - `make launch-gate` — run verbatim as
     `wsl bash -lc 'cd /mnt/c/Users/hkhan/evalops && make launch-gate'`
     (host prerequisite: GNU `make`; install with
     `wsl -u root bash -lc 'apt-get install -y make'` — as `devstop`, `sudo`
     needs a password the agent cannot supply)
   After EACH gate returns — pass, fail or timeout — append one line to
   `ops/reports/qa/raw/$(date +%F)/progress.log` before starting the next one:
   `<ISO ts> gate=<name> rc=<exit> secs=<elapsed> | <one line of result>`.
   Never batch these lines at the end: a fire that hangs or is capped must still show the
   gates it finished.
4. For every failure, create a card assigned to `lead` with: command, full
   error, expected vs actual, commit SHA, smallest reproduction, and the run or
   bundle path. Link the failing CI run.
5. Verify the last day's merged PRs on the merge commit. Re-run the tests they
   claimed to run. In a worktree with no `.venv`, add
   `PY=/mnt/c/Users/hkhan/evalops/.venv/bin/python` so the gate tests the merge
   commit rather than the main repo.
6. Write `ops/reports/qa/$(date +%F).md` with pass/fail counts, skips, and new
   cards. Commit and push.
7. Reply with: gate results, new cards, and whether the release is blocked.

Never fix the bug you found. A skipped test is not a pass. If Docker or WSL is
broken, file an infra card and tell `chief`.
