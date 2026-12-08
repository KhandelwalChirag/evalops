# Policy — autonomy and guardrails

## Autonomy

The team is fully autonomous: agents merge green PRs and publish approved
content without human approval. The human is an escalation target, not a
reviewer on the critical path.

## Merge policy

A PR may merge only when all of the following are true:

1. `local-ci` is **success** on the exact head SHA — measured there, or (only for
   a prose diff, see the last bullet) carried from the gated head that the same
   branch update was built on — **and** the hosted `ci` workflow is **success**
   on that same SHA. `local-ci` stays the merge gate: it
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
   - **A green on a moved base** (`LOCAL_CI_STALE_RULE`, t_3df12f39). Protection
     also requires the branch to be up to date, so a green measured before
     `master` advanced cannot merge as it stands. The sweep does not re-run the
     suite for that: it updates the branch, proves the new head is the gated head
     plus exactly that one base merge, and records the *same* measurement against
     it. The status description names the SHA that was actually measured, so a
     reader of the new head can tell a carried green from a suite that ran
     there. The carry is limited to a PR whose own diff is prose — `docs/**`,
     root `*.md`, `ops/*.md`, `ops/reports/**`, `ops/marketing/**`. Everything
     that can change a measurement or a gate (`evalops/`, `benchy/`, `tests/`,
     `scripts/`, `ops/bin/`, `ops/git-hooks/`, `ops/prompts/`, `.github/`) is
     re-gated: a docs PR has not become unsafe because a POLICY file merged, a
     verifier PR has. The hosted `ci` run on the new head is required exactly as
     for any other merge, so a carried `local-ci` green never merges alone.
     `LOCAL_CI_STALE_RULE=strict` restores the old always-re-gate behaviour and
     is the switch to reach for if the scoped rule is ever in doubt; `batch`
     carries any diff and is only defensible while the queue is prose.
2. `lead` reviewed the diff against the card's acceptance criteria.
3. For trust-sensitive paths (verifier, evidence, gateway, auth, cost, sandbox),
   `qa` also reviewed and a test proves the invariant.
4. No `needs-human` label and no open blocking comment.
5. The PR is small enough to review: under ~400 changed lines, one concern.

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
