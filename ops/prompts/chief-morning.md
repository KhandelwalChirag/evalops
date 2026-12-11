# Chief morning brief — 06:00

0. If `ops/reports/daily/$(date +%F).md` already exists, reply
   `digest for today already written` with its first heading and stop. This job
   runs at 06:00 and again at 09:00 so a sleeping host does not cost the day its
   brief; the second run must be a cheap no-op, not a second report.
1. If `ops/STOP` exists, reply `STOP active` and stop.
2. Run `bash ops/bin/status.sh`.
3. Read `ops/POLICY.md`, `ops/BUDGET.md`, `ops/NORTH_STAR.md`, and the last
   daily report.
4. Inspect the board:
   - `hermes kanban list --json`
   - red CI, open PRs older than 24h, cards running older than 4h, blocked cards,
     ready cards without an assignee, empty queue.
5. Fix process problems, not code:
   - run `hermes kanban dispatch`;
   - assign or return unassigned cards to `lead`;
   - comment exact next action on stuck cards;
   - create at most 3 cards for missing work.
6. Pick today's top three outcomes and make sure each has a card.
7. Name the host's blackout if there was one: run
   `bash ops/bin/host-availability.sh --print $(date +%F)`. If it prints a line,
   quote it as the first item under **Red** and in your reply: a sleep — or a
   reboot nobody logged into, which is the same loss by another route — that
   swallowed the schedule is a fact about the day, and this is how it reaches the
   record without anyone reading the event log. Do not delete the
   `## Host availability` section the watchdog keeps in the report — it is
   machine-written and is the audit trail for that line.
8. Write `ops/reports/daily/$(date +%F).md` with sections: Top 3, Shipped, Red,
   Blocked, Queue, Quota. Commit and push if it changed.
9. Reply with a digest of at most 12 lines: date, top 3, what is red, what is
   blocked, what is queued. No invented metrics; write `unknown` when unknown.

Never merge code. Never approve a PR. Escalate only credentials, money, legal,
or irreversible data loss.
