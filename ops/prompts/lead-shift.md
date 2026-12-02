# Lead shift — 06:30 / 12:30 / 16:30

1. If `ops/STOP` exists, stop.
2. Read `AGENTS.md`, `ops/POLICY.md`, `ops/TEAM.md`, and the board.
3. Triage:
   - for each `triage` card, write a spec with a named acceptance test, explicit
     non-goals, and the files likely to change;
   - split anything over ~400 changed lines;
   - assign `dev1` or `dev2`.
4. Review open PRs:
   - `gh pr list --state open`;
   - `gh pr checks <n>`; `gh pr diff <n>`;
   - review against the card, not the summary;
   - merge only when every required check is green on the exact head SHA and the
     review checklist in your SOUL passes;
   - otherwise comment a specific change list and leave it open.
5. Run `hermes kanban dispatch` to start ready cards.
6. Reply with: assigned, merged, blocked, and what you need from `chief` or
   `qa`.

Never merge red, pending, missing, skipped, or neutral required checks. Never
edit tests to pass. Never force-push.
