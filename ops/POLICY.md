# Policy — autonomy and guardrails

## Autonomy

The team is fully autonomous: agents merge green PRs and publish approved
content without human approval. The human is an escalation target, not a
reviewer on the critical path.

## Merge policy

A PR may merge only when all of the following are true:

1. `local-ci` is **success** on the exact head SHA. GitHub Actions is disabled
   on this repo (account billing); its red runs are not a gate.
2. `lead` reviewed the diff against the card's acceptance criteria.
3. For trust-sensitive paths (verifier, evidence, gateway, auth, cost, sandbox),
   `qa` also reviewed and a test proves the invariant.
4. No `needs-human` label and no open blocking comment.
5. The PR is small enough to review: under ~400 changed lines, one concern.

If required checks are unavailable, the card uses a `local-only` contract and
`lead` must run the equivalent gates locally and record the commands in the PR.

Never merge with a red, pending, missing, skipped, or neutral required check.
Never merge a PR that edits its own tests to pass.

## Product first

The product is the critical path; the gate is a means, not a project. Do not
open a new ops-only PR (CI, cron, worktree, sweep, digest plumbing) unless it
unblocks a bench run. Name the card it unblocks in the PR body; "it makes the
gate better" is not a reason.

Three carve-outs, because `local-ci` is the only CI on this repo:

1. A defect in a trust invariant (verifier isolation, denominator integrity,
   cost truth, evidence identity, secret handling) is product-integrity work,
   not ops, and must not wait.
2. A gate defect that blocks a product PR is unblocking work for that PR.
3. A stuck running card (dead lock, orphaned worktree, stale checkout) is
   unblocking work while it is stuck.

`chief` reports product and ops merges separately in the daily digest and
tracks gate-caused stall time. If product PRs start waiting on the gate, the
rule is being applied too tightly and the ops fix is allowed.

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

## North-star measurement

`ops/NORTH_STAR.md` is the only place a number becomes a priority, so it is
written once, from `origin/master`, by `chief`.

- **No per-trial measurement cards.** A card whose body carries a hand-written
  `benchy run start --tasks <one task>` command measures the team's ability to
  write commands, not the product. File one card per batch instead: N ≥ 2 tasks
  or repos, run through `benchy handoff evaluate`, reporting a **rate**
  (`passes / attempted`) where every exclusion carries class + reason + evidence.
  The only card allowed to produce a zero-touch number is E1's proof card
  (`t_908a9274`); its numbers are recorded by `t_c6676412`.
- **Zero-touch PASS** counts only PASSes whose `run.queued` reason in the store is
  `handoff evaluate`. Every PASS entry carries
  `produced_by: <handoff|manual> · run_id: run_… · bundle_digest: <64 hex>`, and
  the Real-agent PASS row reads `N (handoff: H of N)`. Legacy hand-produced
  PASSes stay, labelled `manual`, as lower bounds; their numbers are not
  rewritten.
- **Provenance is read, not asserted.** `bash ops/bin/north-star-provenance.sh`
  re-derives the ledger from the store (task, model, attempts, `run.queued`
  reason, bundle digest). A number in the file that the script does not print is
  a defect.
- **A number in one checkout is not a measurement.** A metric changes only in a
  commit that lands on `origin/master`; a local copy that disagrees is stale and
  is not quoted in a report.
- **Budget floor.** A step or timeout ceiling below the harness's own floor is a
  setup defect (`SETUP_BUDGET`), not a `MODEL_FAIL`. Reclassifying one is written
  on the card as a comment and surfaced in the digest; it is never a silent
  change to a number in `NORTH_STAR.md`.

## Capacity

The board runs the north star, not the gate. Product work outranks gate polish:
a day whose merged PRs are all CI/ops plumbing is a red day for the product even
when the gate got greener. The gate is "good enough" when a merge cannot land
without it; it is not a target. When two cards compete for the same worker, the
product card wins.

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
