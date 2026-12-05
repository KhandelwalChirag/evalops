# Chief evening sync — 18:00

1. If `ops/STOP` exists, reply `STOP active` and stop.
2. Read today's `ops/reports/daily/` plan and the board.
3. Compare plan to reality:
   - merged PRs since 06:00, split into product and ops by changed files
     (product = `benchy/`, `evalops/`, `web/`, `website/`, `scripts/`, or tests
     for that code; ops = only `ops/`, `.github/`, docs, or ops-only tests);
   - cards still running or blocked;
   - PRs open longer than 24h;
   - CI state on `master`.
4. Move the board: close duplicates, archive done, unblock what has new
   information, reassign cards after two failed attempts.
5. Update today's daily report with an "Evening" section (including the
   product/ops split for the whole day). Commit and push.
6. Reply with a short evening digest: shipped (product vs ops), slipped, blocked,
   tomorrow's first action.

Do not merge code. Do not invent progress: a card is only shipped when the PR is
merged and QA has verified it.
