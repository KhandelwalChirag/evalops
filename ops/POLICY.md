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
3. For trust-sensitive paths (verifier, evidence, gateway, auth, cost, sandbox,
   and the merger's own scripts), `qa` also reviewed and a test proves the
   invariant.
4. No `needs-human` label and no open blocking comment.
5. The PR is small enough to review: under ~400 changed lines, one concern.

If required checks are unavailable, the card uses a `local-only` contract and
`lead` must run the equivalent gates locally and record the commands in the PR.

The `local-ci` sweep enforces items 2 and 3 mechanically: a green head with no
review on record is not merged (`review missing: PR #<n> green at <sha>, no
review on record`), and trust-sensitive paths additionally need the `qa`
sign-off. Accepted evidence is an approving PR review on that exact head, or a
card comment by `lead`/`qa`/`dev1`/`dev2`/`chief` that approves the change and
states the acceptance criteria were checked (`ops/bin/review-evidence.py`,
which exits non-zero when the record is missing). The newest review verdict on
the card governs: a later request-changes note revokes an earlier approval, so
re-approve the head you actually reviewed. A verdict is stated: an approval in
a heading or a `Verdict:`/`Sign-off:` line, or a sentence saying the change was
reviewed and approved. Use the verb (`APPROVED`, "I approve this change"): a
note *about* the rule ("the gate requires an approval") approves nothing, and a
comment that disclaims being a review is never evidence. A handoff that only
mentions review or acceptance criteria is neither evidence nor a veto. The
merger's own files
(`ops/bin/review-evidence.py`, `ops/bin/local-ci-sweep.sh`,
`ops/bin/local-ci-lock.sh`, `ops/bin/test-local-ci-sweep`, `ops/POLICY.md`) are
trust-sensitive too, so a lead-only note cannot authorise deleting the gate.
Record the review on the card before the head goes green; the sweep does not
infer it from a green check.

Never merge with a red, pending, missing, skipped, or neutral required check.
Never merge a PR that edits its own tests to pass.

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
