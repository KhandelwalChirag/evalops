# Policy — autonomy and guardrails

## Autonomy

The team is fully autonomous: agents merge green PRs and publish approved
content without human approval. The human is an escalation target, not a
reviewer on the critical path.

## Merge policy

A PR may merge only when all of the following are true:

1. Every required CI check is green on the exact head SHA.
2. `lead` reviewed the diff against the card's acceptance criteria.
3. For trust-sensitive paths (verifier, evidence, gateway, auth, cost, sandbox),
   `qa` also reviewed and a test proves the invariant.
4. No `needs-human` label and no open blocking comment.
5. The PR is small enough to review: under ~400 changed lines, one concern.

If required checks are unavailable, the card uses a `local-only` contract and
`lead` must run the equivalent gates locally and record the commands in the PR.

Never merge with a red, pending, missing, skipped, or neutral required check.
Never merge a PR that edits its own tests to pass.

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
