# Lead shift — 06:30 / 12:30 / 16:30

1. If `ops/STOP` exists, stop.
2. Read `AGENTS.md`, `ops/POLICY.md`, `ops/TEAM.md`, and the board.
3. Triage:
   - for each `triage` card, write a spec with a named acceptance test, explicit
     non-goals, and the files likely to change;
   - split anything over ~400 changed lines;
   - assign `dev1` or `dev2`.
4. Review open PRs:
   - the required gate is **`local-ci`**, not GitHub Actions. Actions is
     disabled because of account billing; its red runs are noise.
   - if the head SHA has no `local-ci` status, run
     `wsl bash /mnt/c/Users/hkhan/evalops/ops/bin/local-ci.sh <n>`; it takes
     about 12 minutes and posts the status.
   - if it is already running (`local-ci is already running`, exit 2), another
     run holds the single-flight lock: wait for it and re-check, never `--admin`.
     A `pending` older than ~20 minutes has no live run behind it: treat it as
     absent and run the gate again.
   - `gh pr diff <n>`; review against the card;
   - merge only when `local-ci` is success on the exact head SHA and the
     review checklist in your SOUL passes;
   - otherwise comment a specific change list and leave it open.
5. Run `hermes kanban dispatch` to start ready cards.
6. Reply with: assigned, merged, blocked, and what you need from `chief` or
   `qa`.

Never merge red, pending, missing, skipped, or neutral required checks. Never
edit tests to pass. Never force-push.
