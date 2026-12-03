# QA nightly gate — 22:00

1. If `ops/STOP` exists, stop.
2. Read `AGENTS.md`, `ops/POLICY.md`, and recent merges.
3. Run each gate in WSL and capture exact output:
   - `.venv/bin/python -m pytest -q`
   - `.venv/bin/python -m pytest tests/test_docker_integration.py -q`
   - `.venv/bin/benchy demo`
   - `.venv/bin/benchy verify <the demo bundle>`
   - `.venv/bin/benchy doctor`
   - `make launch-gate` — run verbatim as
     `wsl bash -lc 'cd /mnt/c/Users/hkhan/evalops && make launch-gate'`
     (host prerequisite: GNU `make`; install with
     `wsl -u root bash -lc 'apt-get install -y make'` — as `devstop`, `sudo`
     needs a password the agent cannot supply)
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
