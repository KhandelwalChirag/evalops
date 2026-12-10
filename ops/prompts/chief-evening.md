# Chief evening sync — 18:00 and 21:00

This job fires twice: at 18:00 and again at 21:00, with `catch_up: true`. That is
deliberate (POLICY §Host availability item 1): a lid closed at 18:00 used to cost
the day its evening sync outright, and catch-up collapses any missed fires into
one late run when the box wakes. Two runs in one evening are therefore normal, not
a duplicate — the second run updates the same section in place.

0. If `ops/STOP` exists, reply `STOP active` and stop.
1. Read today's `ops/reports/daily/$(date +%F).md` plan and the board.
2. Compare plan to reality:
   - merged PRs since 06:00;
   - cards still running or blocked;
   - PRs open longer than 24h;
   - CI state on `master`.
3. Move the board: close duplicates, archive done, unblock what has new
   information, reassign cards after two failed attempts.
4. Write the evening section — exactly ONE per day, owned mechanically by
   `ops/bin/evening-section.sh`. Put the section BODY (no heading; `###` and
   lower are fine) in a temp file and run:

   ```
   bash ops/bin/evening-section.sh \
     --report ops/reports/daily/$(date +%F).md \
     --time $(date +%H:%M) --body "$tmp"
   ```

   The contract that gives you, and the rules that follow from it:
   - The heading is exactly `## Evening sync <HH:MM>`, where `HH:MM` is this
     run's own clock — the script writes it; you never type a heading.
   - The script **replaces the existing evening section in place** when today's
     report already has one, and appends one only when it has none. Never add a
     second `## Evening sync` heading by hand: two sections in one day are two
     contradictory evenings and the reader cannot tell which one is real.
   - It leaves every other section of the report untouched, and never rewrites
     the machine-owned `## Host availability` block
     (`ops/bin/host-availability.sh`, marker-delimited) — that block is the audit
     trail for a sleep, not part of your digest. A body line starting `## ` or
     carrying that marker is refused by the script, on purpose.
   - It never creates the report. If today's file is missing, do not create it
     either (POLICY §Host availability item 2 — only the brief may create it, and
     a stub would cancel that brief); say `daily report for <day> missing` in
     your reply and leave the file to `chief-morning`.
   - Verify before committing: `grep -c '^## Evening sync' <report>` must print
     `1`. The script refuses to write anything else, but the check is the
     receipt.
5. Commit and push.
6. Reply with a short evening digest: shipped, slipped, blocked, tomorrow's
   first action.

Do not merge code. Do not invent progress: a card is only shipped when the PR is
merged and QA has verified it.
