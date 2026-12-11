# Lead review sweep — every 2 hours

> Runs under `ops/bin/lead-sweep`, which holds the single-flight lock
> (`ops/POLICY.md` → Single flight). Run `ops/bin/lead-sweep --probe` first and
> decide ownership from its output plus `LEAD_SWEEP_WRAPPER_PID`, never from
> `held by` alone: an agent the wrapper started stands **inside its own
> parent's** lock, and standing down for it loses the whole pass (t_2fddb1f3).
>
> - `own wrapper lock: pid=<pid> …` — the wrapper that started you owns the
>   lock (`LEAD_SWEEP_WRAPPER_PID` is that pid). The lock is yours: proceed
>   with step 1.
> - `held by <profile> pid <pid> …` plus
>   `(foreign to LEAD_SWEEP_WRAPPER_PID=<other>)` — a **different** pid owns
>   the lock. Stop.
> - `held by …` with `LEAD_SWEEP_WRAPPER_PID` unset — you were started outside
>   the wrapper and a foreign sweep owns the lock. Stop.
> - `free` — no sweep holds the lock. Proceed with step 1.

1. If `ops/STOP` exists, stop.
2. Run `ops/bin/lead-sweep --plan`. It is read-only: it reads the `local-ci`
   status the 10-minute gate sweep posted and prints at most **3** PRs to
   review. PRs waiting on the gate cost nothing to report, so they do not
   spend the budget; everything past it prints as `deferred`.
3. For each `merge-eligible` PR:
   - read the linked card and the diff (`gh pr diff <n>`);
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
killed before it reports. A head with no live `local-ci` status is a `waiting
on the gate` line, not work for this sweep: a shift pass lands it with
`ops/bin/landing-pass.sh <n>`, which waits for the hosted run outside the lock
(`ops/POLICY.md` → Single flight). If a head ever genuinely needs a by-hand gate
outside that loop, the only correct copy is the ops-run checkout,
`/mnt/c/Users/hkhan/evalops-ops-run` — never the shared
`/mnt/c/Users/hkhan/evalops` checkout, whose copy of the gate predates the
stale-head guard, the timeout bound, and the SIGKILL backstop.
