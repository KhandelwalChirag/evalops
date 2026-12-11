# Lead shift — 06:30 / 12:30 / 16:30

1. If `ops/STOP` exists, stop.
2. Read `AGENTS.md`, `ops/POLICY.md`, `ops/TEAM.md`, and the board.
3. Triage:
   - for each `triage` card, write a spec with a named acceptance test, explicit
     non-goals, and the files likely to change;
   - split anything over ~400 changed lines;
   - assign `dev1` or `dev2`.
4. Review open PRs:
   - two required gates on the exact head SHA: **`local-ci`** (fast, offline,
     the merge gate) and the hosted **`ci`** workflow (independent second
     opinion, and the only one that covers macOS).
   - `gh run list --workflow ci --commit <sha>` says where the hosted run
     stands: queued or in progress means wait; red, cancelled, neutral, a skip
     outside the nightly-only cells (`provider`, `agent-eval`, `harness-matrix`),
     or no run at all means blocked. Branch protection enforces `local-ci` only,
     so this check is yours to make.
   - if the head SHA has no `local-ci` status, run
     `ops/bin/landing-pass.sh <n>`. It waits for the hosted `ci` run **outside**
     the single-flight lock, then takes the lock, re-checks the head and
     ancestry, gates, `merge --match-head-commit`, and releases. Never hand-roll
     that order in a `pass-*.sh`: a pass that takes the lock before the hosted
     wait starves the 10-minute gate cron (t_94e77611 — 15 skipped ticks, four
     hours with nothing gated). If the head already carries a green `local-ci`,
     `ops/bin/lead-sweep --merge <n>` is the shorter path.
   - if it is already running (`local-ci is already running`, exit 2), another
     run holds the single-flight lock: wait for it and re-check, never `--admin`.
     A `pending` older than ~20 minutes has no live run behind it: treat it as
     absent and run the gate again.
   - `gh pr diff <n>`; review against the card;
   - merge only when `local-ci` **and** the hosted `ci` run are both success on
     the exact head SHA and the review checklist in your SOUL passes;
   - otherwise comment a specific change list and leave it open.
5. Run `hermes kanban dispatch` to start ready cards.
6. Reply with: assigned, merged, blocked, and what you need from `chief` or
   `qa`.

Never merge red, pending, missing, skipped, or neutral required checks. Never
edit tests to pass. Never force-push.
