# Lead review sweep — every 2 hours

> Runs under `ops/bin/lead-sweep`, which holds the single-flight lock
> (`ops/POLICY.md` → Single flight). If you are started outside the wrapper,
> run `ops/bin/lead-sweep --probe` first and stop on `held by`.

1. If `ops/STOP` exists, stop.
2. Run `ops/bin/lead-sweep --plan`. It is read-only: it reads the `local-ci`
   status the 10-minute gate sweep posted and prints at most **3** PRs to
   review. PRs waiting on the gate cost nothing to report, so they do not
   spend the budget; everything past it prints as `deferred`.
3. For each `merge-eligible` PR:
   - read the linked card and the diff (`gh pr diff <n>`);
   - record the review on the card: one comment that names you as the reviewer,
     gives the verdict, and says the acceptance criteria were checked. The
     10-minute `local-ci-sweep` merges green heads on its own and now refuses
     one with no review on record (`review missing: PR #<n> green at <sha>`);
     a card note plus a green head is the normal merge path. The newest
     review verdict governs, so a send-back comment revokes an earlier
     approval and the rework head needs a fresh approval; put the verdict in
     the heading or a `Verdict:` line, because a handoff that merely mentions
     the review is not evidence. Trust-sensitive paths
     (verifier, evidence, gateway, auth, cost, sandbox, and the merger's own
     scripts) also need the `qa` sign-off;
   - if the review checklist passes on the exact head SHA, run
     `ops/bin/lead-sweep --merge <n>`. It re-reads `local-ci` on the head it is
     about to squash and refuses a red, stale, behind, draft, or conflicting
     head. Never `--admin` past it;
   - otherwise comment a specific change list and leave it open.
4. For each `gate failed` PR, comment the failing gate from
   `ops/reports/ci/pr-<n>-<sha>.log` and leave it open.
5. `waiting on the gate` needs no action: the 10-minute `local-ci-sweep` cron
   gates one head per tick. A PR the plan reports as `behind` needs one
   `gh pr update-branch <n>` — the new head is then gated by that cron, so
   report it as waiting and move on.
6. Run `hermes kanban dispatch` once.
7. Reply with merged PRs, PRs waiting on the gate, gate failures, deferred
   PRs, and PRs sent back for changes. Post that report and stop. A pass
   covers at most three reviewed PRs: the report is the deliverable, draining
   the queue is not.

Do not create new cards in this sweep. Do not merge red, pending, or
success-on-a-stale-head work.

**Never gate from this sweep.** The 10-minute `local-ci-sweep` cron owns the
gate, and running it here serialises against that cron's lock: the pass then
spends its whole budget waiting on a gate that was already running, and gets
killed before it reports. If a head ever genuinely needs a by-hand gate outside
this loop, the only correct copy is the ops-run checkout,
`/mnt/c/Users/hkhan/evalops-ops-run` — never the shared
`/mnt/c/Users/hkhan/evalops` checkout, whose copy of the gate predates the
stale-head guard, the timeout bound, and the SIGKILL backstop.
