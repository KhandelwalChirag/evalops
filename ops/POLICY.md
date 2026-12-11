# Policy — autonomy and guardrails

## Autonomy

The team is fully autonomous: agents merge green PRs and publish approved
content without human approval. The human is an escalation target, not a
reviewer on the critical path.

## Merge policy

A PR may merge only when all of the following are true:

1. `local-ci` is **success** on the exact head SHA, **and** the hosted `ci`
   workflow is **success** on that same SHA. `local-ci` stays the merge gate: it
   is fast, deterministic and runnable offline. The hosted run is the independent
   second opinion and the only one that covers macOS and the install matrix,
   which the host cannot. (The repo went public on 2026-12-08, and standard
   GitHub-hosted runners are free for public repos, so the 2026-12-02 billing
   block is over — see `ops/BUDGET.md`.)
   - Check the hosted run by SHA, not by the latest run on the branch. Both
     merge paths do this in code — `ops/bin/hosted-ci-gate.sh`, read by
     `local-ci-sweep.sh`'s `merge_pr` and by `lead-sweep --merge`, so the rule
     cannot drift back into prose (t_cb33cb6e: PR #95 merged with `docker` red
     on its head while this rule already said otherwise):

         gh run list --workflow ci --commit <sha> --json status,conclusion,databaseId
         gh run view <run-id> --json jobs      # job names and verdicts come from here

     `run list` has no `jobs` field; a command that asks for one fails with
     "Unknown JSON field" and that failure reads as a broken check, not as a
     gate. A queued or in-progress run means **wait**. A red, cancelled or
     timed-out run blocks the merge exactly as a red `local-ci` does, and so
     does a required job that was skipped — `provider`, `agent-eval` and
     `harness-matrix` are nightly-only and skip on PRs by design, so a skip
     anywhere else is a bug. A run that never arrives on the head SHA is a
     missing check, not a pass.
   - Every merge records **which gate authorised it**: `authorised by local-ci +
     hosted ci` for the ordinary path, or `... + hosted exception ...` while a
     named bootstrap entry below is live. A merge whose log cannot say that did
     not satisfy this rule.
   - Branch protection enforces `local-ci` only, so the hosted gate is the
     merge path's job, not GitHub's; nothing green about `local-ci` stands in
     for it.
   - A green whose base moved while it was measured is never merged, and it is
     not a dead end either. `master` is `strict`, a gate is 15-23 min and master
     moves every ~20-30 min, so the head a gate started on is routinely BEHIND
     when the gate ends. The sweep then re-runs `update-branch` -> gate -> merge
     for that same PR inside the pass that already holds the lock
     (`LOCAL_CI_MAX_ATTEMPTS`, default 2), and the status that authorises the
     merge is always one posted on the head the update produced. Discarding the
     staled green and ending the pass -- the behaviour before t_00d8fef7 -- made
     a nightly report PR wait for a human to run `update-branch` by hand.
2. `lead` reviewed the diff against the card's acceptance criteria.
3. For trust-sensitive paths (verifier, evidence, gateway, auth, cost, sandbox),
   `qa` also reviewed and a test proves the invariant.
4. No `needs-human` label and no open blocking comment.
5. The PR is small enough to review: under ~400 changed lines, one concern.

### Rule 2/3's evidence is a verdict comment, because a formal approval cannot exist here

Every PR in this repo is authored by the one GitHub account the fleet
authenticates as, so GitHub refuses a review verdict from that same account:

```
$ gh pr review 169 --approve
failed to create review: GraphQL: Review Can not approve your own pull request
```

`--request-changes` fails the same way. `reviewDecision` is therefore
permanently `""` and is **never evidence** — no gate, script, prompt or report
may read it, and no reviewer is told to run `--approve`. The earlier records
that said `qa APPROVED #205 / #210` were review *comments*; they are real
reviews, but not formal approvals.

The review of record is a **verdict comment**: a review whose body carries this
line, naming the reviewer role, the verdict and the exact head SHA the reviewer
read.

```
review-verdict: reviewer=qa verdict=approve head=<40-hex>
```

- `verdict` is `approve` or `changes-requested`; `reviewer` is one of `lead`,
  `qa`, `dev1`, `dev2`, `chief`. A marker naming another head reviewed *that*
  revision and authorises nothing here, so a push after the review needs a new
  sign-off.
- The **newest** verdict on a head governs: a `changes-requested` posted after
  an `approve` revokes it, and an `approve` after one is the rework sign-off.
- A card note is not bound to a revision, so it decides only when the head
  carries no verdict comment of its own: a rebased head does not inherit round
  1's "request changes — rebase", which no marker could ever clear.
- Rule 3's trust-sensitive paths need `qa`'s newest verdict on the head, marker
  included: a `lead` marker alone is `missing-qa`, and qa's newest
  `changes-requested` is a refusal whatever anyone else posted.
- `ops/bin/review-sign <pr> --reviewer <role> --verdict <approve|changes-requested>
  --body-file <file>` posts it (`gh pr review --comment`, never `--approve`) and
  refuses a head that moved while posting. `ops/bin/review-evidence.py <head-sha>
  <board-db>` reads the marker (plus an `APPROVED` review, if a separate reviewer
  credential ever exists, and an approving card note) and prints the verdict and
  the reason, so rules 2 and 3 are a machine-checkable record instead of prose an
  auditor has to believe.
- A **dedicated reviewer credential** (a separate bot account, or a fine-grained
  PAT for one) would make a formal `APPROVED` review possible and would be the
  record's long-term shape. It is a credentials decision, which is the human's
  (Escalation), so it is an upgrade to make deliberately — not a precondition
  for rules 2/3, and never a reason to leave a reviewer's instruction
  unsatisfiable in the meantime.

If `local-ci` cannot run because the host is unavailable, the card uses a
`local-only` contract and `lead` must run the equivalent gates locally and
record the commands in the PR. That contract covers the host, not the hosted
run: if Actions itself cannot run, the card records the blocker and `chief`
decides — the hosted gate is never merged around.

Never merge with a red, pending, missing, skipped, or neutral required check.
Never merge a PR that edits its own tests to pass.

### The bootstrap exception, written down

The hosted gate became code on 2026-12-08 while `master` was red on two jobs and
every branch is cut from that master, so a literal both-gates rule could merge
nothing — the 2026-12-02 deadlock the local gate exists to break. That exception
is a file, not a habit: `ops/ci/hosted-gate-exceptions` names each live red, the
exact job name and the card that ends it (`docker` → `t_619c0ca3`, `test (3.13)`
→ `t_8fb73117`), and `hosted-ci-gate.sh` reads it.

- It excuses **only** a job that `master`'s newest completed `ci` run fails too.
  A red the head itself introduced is refused whatever the file says, so the
  file cannot slip a real break past the gate.
- It retires itself: once master's newest completed run is green for a listed
  job, nothing matches and the file has no effect. Deleting the stale lines is
  then tidying, not a gate change.
- Every merge it authorises logs `hosted exception` and names the jobs, so an
  escape is visible in the audit trail instead of invisible.
- An entry is never added to unblock one PR, and this file must be **empty**
  before anyone describes rule 1 as being enforced without exception.

### The refusal carries its own remedy

A hosted red the exception does not cover is not a full stop, because the red
can be older than the fix that cleared it: PR #132's `docker` red came from a
base that was red before that job was fixed on `master`, and a refusal that
implied no next step left the PR sitting for as long as nobody looked at it
(t_828f7c3c).

- The first pass over such a head re-runs **only the failed jobs of that head**
  (`gh run rerun <id> --failed`), once per head, and logs `remedy: re-ran the
  failed hosted jobs (run <id>) on the same head` the way a merge logs which
  gate authorised it. The code under test is unchanged, so a re-run that goes
  green was a flake or an inherited red, and a re-run that stays red is a
  failure this diff or its base really carries.
- The attempt is recorded as a comment carrying a `hosted-ci remedy: rerun
  <sha12>` marker, so the sweep -- which keeps no state between passes -- never
  re-runs the same head on every tick.
- Only a red that survives its one re-run is refused, and that refusal comments
  the job names and what would clear them: push the fix, or `gh pr update-branch`
  onto a `master` that has it. A pass either applied a remedy or named one; no
  gate refuses in silence.
- The remedy never merges and never weakens the gate: it costs one hosted run on
  code that did not change, and the next pass re-decides on the new verdict.

### Merge trains — how a batch lands

The gate is 15–22 minutes and serial under one lock, so gating 32 reviewed PRs
one at a time spends ~10 hours of lock time learning what one gate can prove.
A **merge train** is the sanctioned way to land a batch without weakening
verification (human directive 2026-12-10, `t_034bd3d4`).

- **Members are reviewed before the head is cut.** Every PR in a train carries
  rule 2's review and, where rule 3 applies, qa's sign-off recorded on its card
  *before* the train head exists. A train never gates a member to find out
  whether it is ready; a member that is not ready is not in the train.
- **One branch, one gate.** Cut `train/<date>-<n>` from `master`, merge the
  member heads in dependency order (resolve each conflict once, in the train,
  never on five branches), then run rule 1's gate — `local-ci` **and** hosted
  `ci`, both success — on the train head SHA. That is the only gate the batch
  consumes.
- **Cross-member interaction is re-checked at the head.** Two members that touch
  the same seam (both change run finalization; both rewrite the gate queue) can
  each be green alone and wrong together. `lead` records that check in the
  train's card; where members disagree, the card states whose semantics won and
  the other hunk is dropped, never merged twice.
- **The gated tree is the merged tree.** Merge the train head with `--no-ff`
  immediately after the gate, holding the single-flight lock across
  update → gate → merge. `git diff <train-head> origin/master` must be empty
  afterwards.
- **Each member is closed with the batch evidence.** Close each member PR with a
  comment naming the train head SHA, the `local-ci` and hosted run ids, and the
  merge commit (`merged in <sha>`). Closed, never re-gated: a member that was in
  the gated tree is not gated again, and no member merges twice.
- **Hard limits.** One train in flight (the lock enforces it). At most ~12
  members; a larger batch splits so conflicts stay resolvable. No train merges
  on a red, pending, stale or unreviewed head, and adding a member after the
  gate invalidates the gate — the head is re-cut.

A merge train is not an exception to rule 1. It applies rule 1 to the tree that
actually lands, once, and makes every member's authorisation traceable to that
gate.

## Measurements and the record of record

The board is the working surface; `ops/NORTH_STAR.md` on `master` is what a
reader of the repo sees. A measurement card is not done until
`git show origin/master:ops/NORTH_STAR.md` states the same number as its own
handoff, with that measurement's run id and date next to the number.

- Build the commit in a worktree based on current `origin/master`; never commit a
  measurement in the shared checkout. That tree carries other agents' uncommitted
  work and drifts from `origin/master`, so commits made there accumulate
  unpublished — five measurements sat in it 2026-12-04 → 2026-12-05 while
  `origin/master` still read `1` (`t_bf58a3a9`).
- Land it in the same shift and verify by reading the file back from
  `origin/master`, not from the working tree.
- A docs/control-plane commit may be pushed straight to `master` when the PR
  queue is already stale, because every master move re-arms that queue anyway.
  Such a push bypasses the local `ops/git-hooks/pre-push` guard with
  `--no-verify`, and the card handoff must say so.
- A card that finds this drift already present fixes the file and records what it
  found; it does not re-measure or restate a claim.

## Single flight

One `lead` review sweep runs at a time, enforced by `ops/bin/lead-sweep`. The
wrapper takes an exclusive lock (`<state>/lead-sweep.lock`) before any work and
releases it on exit; the `lead-review` cron job runs the wrapper, not the bare
prompt.

- A sweep that finds the lock held must not merge, comment, review, or
  dispatch. It prints `held by <profile> pid <pid> since <t>` and exits 0.
  Being locked out is a normal outcome, not a failure.
- A lock is abandoned when its owner pid is gone, or when it is older than 45
  minutes: it is broken with a `broke stale lock … (reason=dead-owner pid=<pid>)`
  or `(reason=stale-age)` line and the run proceeds. A live sweep touches its
  lock every 20 seconds and its owner pid is alive, so a live lock passes both
  tests. A sweep killed with SIGKILL cannot run its exit trap, which is why the
  owner-pid check frees its lock on the next window instead of after 45 minutes;
  the age rule remains the fallback for a missing owner file or a stuck pid.
- Never run `ops/prompts/lead-review.md` by hand while a sweep may be running.
  Check with `ops/bin/lead-sweep --probe` first, or just run
  `ops/bin/lead-sweep`, which refuses to overlap.
- Two actors merging on the same PR head is the failure this rule exists to
  prevent: it produces non-squash history, duplicate review comments, and
  "already merged" races. Anything that needs a second actor must wait for the
  lock, not work around it.
- The `local-ci` lock (`/tmp/benchy-local-ci.lock`) is a lock on the **local
  suite**, not on a landing pass. A pass that has to wait for the hosted `ci`
  run — 20–30 minutes on this host — waits **outside** it: hosted green first,
  then take the lock, re-check the head SHA and that master is still an ancestor
  of it (GitHub's `mergeStateStatus` is not `BEHIND`), gate, `merge
  --match-head-commit`, release. A pass that takes the lock before the hosted
  wait starves the 10-minute `local-ci-sweep` cron, the designated gate owner:
  on 2026-12-09, 15 consecutive ticks logged `skipped - already running` against
  a live holder and nothing was gated for four hours (t_94e77611). The order
  lives in `ops/bin/landing-pass.sh`, never in a per-session `pass-*.sh` written
  in an agent scratch dir — only a reviewed file can be audited and enforced.
- Starvation is loud, not silent. `local-ci-sweep.sh` counts consecutive
  `skipped - already running` ticks; three in a row print
  `WARNING: N consecutive gate skips; holder pid=<pid> age=<n>s` and write
  `/tmp/benchy-local-ci.starved`, and the first tick that gets the lock clears
  both. A single skip is still a normal no-op and still exits 0 — the suite is
  15 minutes and the cron is 10 — but a run of skips must never be quiet again.

## Pinned cron tree

The cron executes from a **pinned tree**, and a dirty human checkout is never in
the execution path.

Measured 2026-12-11 (`t_6941e56d`): the entry point
`~/AppData/Local/hermes/scripts/benchy-watchdog.sh` was one line —
`exec bash /c/Users/hkhan/evalops/ops/bin/watchdog.sh` — pointing at the human
checkout, which sat **95 commits behind `origin/master` with 49 dirty paths**
(including `MM ops/bin/watchdog.sh`: another agent's edits on a stale base).
#199 merged at 19:58 and the false "shared .venv is broken" alarm kept firing at
20:01 and 20:16, because the process that runs predated the fix. Every watchdog
improvement of the preceding days — host availability, the delivery audit, the
message fixes — was in the same position: correct on `master`, absent from the
process that runs. The tree was neither pinned nor current, which is worse than
either, and its own record proved it: some new checks did appear, so something
had half-updated that checkout at some point.

- The tree is a dedicated clone (`/c/Users/hkhan/evalops-cron`), refreshed from
  `origin/master` by `ops/bin/cron-tree.sh` on every tick **before** the
  entrypoint is exec'd. A merge is therefore live on the next tick, with no human
  moving a checkout.
- **Cards never edit the pinned tree.** An uncommitted path there is stashed
  (recoverable, never discarded) and reported; if the stash itself fails the run
  is **refused** rather than resetting over the edits, and a commit made in the
  tree is reported and reset (recoverable from the reflog). An edited cron script
  is exactly the trust hole this tree exists to close, and a reset is only honest
  when nothing is lost by it.
- **The tree's origin is pinned too.** `remote.origin.url` must be the canonical
  repository, checked before anything is stashed, fetched or reset; anything else
  is refused with exit 3. A config swap leaves `git status --porcelain` empty, so
  it is the one stealthy way an edit inside the tree could still reach the next
  tick — as a normal-looking `ops @<sha>` pin. Defense in depth, not a closure of
  the threat model: the host wrapper is writable too.
- A refresh that fails runs the last known good commit and **says so once per
  distinct failure, then again when it recovers**. Silence about running old code
  is the bug, not the noise a report costs.
- The human checkout keeps its role: `WATCHDOG_ROOT` (the shared `.venv` and the
  task worktrees) and `HOSTAVAIL_OPS_ROOT` (`ops/reports/daily`) stay there —
  only the code moves. `git reset --hard` on the human checkout is **not** a fix
  for this: it holds other agents' uncommitted work.
- The gate's `evalops-ops-run` checkout is not a valid cron tree either: agents
  check PR heads out in it, so a PR's copy of a script could run from cron.
- Every message the watchdog prints names the code that produced it
  (`(checked HH:MM · ops @<sha7>)`), so "which copy ran" is a fact in the message
  instead of a question for an operator.
- `ops/bin/test-cron-tree` is the acceptance suite — a commit on the origin is
  live on the next run, a dirty human checkout never runs, an edited tree is
  stashed and never executed, a failed refresh is loud once and then quiet — and
  it runs inside the gate as `crontreeselftest`.

## Marketing policy

- Browser only; no paid X API.
- A dedicated account, warmed up before volume posting.
- Max 4 posts/day and 12 substantive replies/day; no mass follows, no
  follow/unfollow loops, no DMs, no engagement bait, no fabricated metrics.
- Every product claim links to a verified run, the repo, or the site.
- No posting while the account shows a challenge, lock, or unusual-activity
  banner. Log the condition and escalate instead.
- Delete-on-error: if a post is wrong, post a correction; never silently delete.

## Shared toolchain

The repo has one shared `.venv` at the repo root, and `benchy demo`, the doctor
and every acceptance run use it. A card must never delete, move, `--clear` or
recreate that directory: install tests use a scratch venv outside the repo. If
the shared venv is found broken, report it and rebuild only from a dedicated
ops task.

## Host availability

This box is a laptop that sleeps, and nothing in the repo can run while it does.
It is also a box whose scheduler only starts at an interactive logon (item 5), so
a reboot costs the schedule exactly as much as a sleep does — and a schedule has
to survive both.
On 2026-12-09 23:28 IST it went down until 2026-12-10 17:36 IST — **18 h 08 m**,
a lid close / hibernate, not power-plan drift (`STANDBYIDLE` is already `0` on AC
and DC, so no setting in this repo could have prevented it). The cost: the 06:00,
09:00 and 12:00 `chief-morning` fires were all booked `missed`, every
`lead-sweep` tick between 22:06 and 17:37 never happened, and `qa-nightly` did
not run. The day before, a shorter sleep (05:42 → 06:29) cost that morning's
brief the same way.

**Decision (2026-12-10): the schedule tolerates the gap, and the gap is
recorded.** The host is expected to sleep and nobody has promised it stays awake,
so no job may assume a fire happened because its schedule said so — and nothing
here pretends to keep the box up. What the schedule owes instead:

1. **Redundancy, not a single attempt.** `catch_up: true` collapses every missed
   occurrence of a job into **one** late fire — the 12-10 ledger shows
   `missed ×2 (collapsed into one catch-up run)` next to the single `completed`
   run that produced that day's brief. So several daily attempts
   (`0 6,9,12`) buy coverage: any attempt the host is awake for runs on time.
   `catch_up: false` means a missed fire is **dropped**, not deferred.
   `chief-evening` is the second worked example (2026-12-10, `t_b04e16d6`): it
   moved from `0 18 * * *` with `catch_up: false` to `0 18,21 * * *` with
   `catch_up: true`, so an evening spent asleep no longer costs the day its
   evening sync — and its output path is idempotent for the same reason
   (`ops/bin/evening-section.sh` replaces the single `## Evening sync <HH:MM>`
   section in place, so two runs leave one section, not two).
2. **Idempotence on the output path.** A job with more than one daily attempt
   must be cheap and harmless when it runs twice: `chief-morning` stops when
   `ops/reports/daily/<day>.md` exists, and the watchdog's dead-man switch reads
   that same file's absence as "no digest today". Nothing may create that file
   except the brief itself.
3. **The gap is measured, never remembered.** `ops/bin/host-availability.sh`
   reads the Power-Troubleshooter sleep/wake events and owns a marker-delimited
   `## Host availability` section in that day's report; the watchdog runs it on
   every tick and `chief-morning` runs it before writing. A blackout is therefore
   named by the next thing that runs, on a day-scale event log, instead of
   depending on somebody reading `wevtutil` by hand.
4. **An unsettled delivery is reported, not cleared.** A `last_delivery_queued`
   marker older than 2 h (or a `pending`/`delivering` row that old) is named by
   the watchdog as a stuck queue. Measured 2026-12-10, such a marker blocks
   nothing — the evening fire ran on time with one set for 23 h — but the job's
   record then no longer says whether its send landed, which is the thing that
   must stay true.
5. **A reboot is not a sleep, and the scheduler's own absence is measured too.**
   Measured 2026-12-11 (`t_33fb43ef`): the box shut down 03:09:42 and booted
   03:11:35 (Kernel-General 13→12; `net statistics workstation` agrees, "since
   03:11:47"), the last execution was 03:05:25 and the next one 11:08:21 — **8 h
   03 m with the OS up** and no Power-Troubleshooter event anywhere, so item 3's
   detector found nothing to name. The ledgers counted the loss: `cron-fire-guard`
   `missed ×96`, `local-ci-sweep` ×48, `benchy-watchdog` ×32, `chief-morning`
   `missed ×1 (collapsed into one catch-up run)` at 11:08, `lead-review` ×1
   collapsed, `lead-shift` ×1 dropped (`catch_up: false`).

   **The start path is a logon item, not a boot task.** The gateway is started by
   `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Hermes_Gateway.vbs`,
   which re-runs `%LOCALAPPDATA%\hermes\gateway-service\Hermes_Gateway.vbs`
   (`python -m hermes_cli.main gateway run`). There is **no** scheduled task
   (`schtasks /query` lists 314, none of them Hermes), **no** `Run` key entry and
   **no** service. Startup-folder items fire at interactive logon, so on 12-11 the
   schedule resumed when a human logged in: `explorer.exe` started 11:06:08 and
   the gateway 11:07:30, **7 h 55 m after the boot**. Every reboot therefore costs
   the schedule the time until somebody logs in, and that is what stranded PR
   #196's `local-ci` gate at 03:23.

   **It cannot be made boot-start from here, and the reason is not a missing
   script.** A boot-time task needs elevation (this agent runs unelevated — the
   Security log answers `Access is denied`), and a stored-credential task or
   `AutoAdminLogon` needs the account password, which is a human credential
   decision. A `SYSTEM` boot task is not an alternative either: the gateway's
   workers shell into WSL, Docker Desktop and `gh`, all of which are per-user and
   per-session, so a session-0 gateway would start and then fail every card —
   worse than absent, because it looks alive. Both routes are the human's call and
   are recorded as such on a `blocked` card; until one is taken, **the gap is
   expected, named and detected**, not pretended away:
   `ops/bin/host-availability.sh` now measures the OS-up window against every
   profile's execution ledger (boot from Kernel-General, minus measured sleeps,
   minus the time the box was off) and names "Scheduler absent …" in the same
   `## Host availability` block; the watchdog reports the same line in the chat
   **once per closed gap** and then stays quiet (a finished outage repeated every
   15 minutes is the noise this detector exists to replace), while a gap that is
   still open is announced on every tick as `absent NOW since <HH:MM>`. A window
   is only named when the boot time is known, so "the scheduler was absent" is
   never claimed for "the box was off", and a sleep that covers the window stays
   item 3's finding.

If the human wants the box to stay awake instead, that is a human decision and it
is written here *before* any job starts relying on it. Until then, a schedule
without redundancy is a schedule that silently loses work.

## Escalation

Only `chief` escalates to the human, and only for:

- credentials, accounts, or 2FA;
- money or contractual commitments;
- legal, licensing, or takedown risk;
- irreversible data loss or a security incident.

Everything else is a technical problem the team solves.

## Kill switch

If `ops/STOP` exists, every agent stops starting new work and `chief` pauses all
cron jobs. Remove the file to resume. The file is checked at the start of every
card and routine.
