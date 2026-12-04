# Lead review sweep — every 2 hours

> Runs under `ops/bin/lead-sweep`, which holds the single-flight lock
> (`ops/POLICY.md` → Single flight). If you are started outside the wrapper,
> run `ops/bin/lead-sweep --probe` first and stop on `held by`.

1. If `ops/STOP` exists, stop.
2. `gh pr list --state open --limit 20`.
3. For each PR:
   - the required gate is **`local-ci`**, not GitHub Actions. Actions is
     disabled on this repo because of account billing; its red runs are noise.
   - read the linked card and the diff (`gh pr diff`);
   - if the head SHA has no `local-ci` status, run
     `wsl bash /mnt/c/Users/hkhan/evalops/ops/bin/local-ci.sh <n>` and wait for
     it to finish (about 12 minutes). It posts `local-ci` success/failure.
   - if `local-ci` is pending, **wait**: the gate is single-flight, so a busy
     lock means another run is in progress, not a missing gate. Never `--admin`
     past it. A `pending` older than ~20 minutes has no live run behind it:
     treat it as absent and run `ops/bin/local-ci.sh <n>` again.
   - if `local-ci` is failure, comment the failing gate from
     `ops/reports/ci/pr-<n>-<sha>.log`.
   - merge only a green on the **exact head SHA you just read**, and only while
     that head is not `BEHIND`. `master` requires an up-to-date branch, so a
     green on a BEHIND head is already dead — run `gh pr update-branch` and let
     the sweep gate the new head instead of merging;
   - the local-ci sweep (`ops/bin/local-ci-sweep.sh`) serializes
     gate-then-merge and discards a green that fell BEHIND mid-gate; a
     `stale-green discarded <sha>` line is not "waiting on CI";
   - a green head is only merged with a review on record: an approving PR
     review on that exact head, or a card comment that approves and states the
     acceptance criteria were checked. The newest review-shaped card comment
     governs, so a send-back note revokes an earlier approval and the rework
     head needs a fresh one. The sweep logs
     `review missing: PR #<n> green at <sha>` and leaves the PR open when there
     is none, and trust-sensitive paths (verifier, evidence, gateway, auth,
     cost, sandbox, and the merger's own scripts) also need the `qa` sign-off;
   - otherwise comment a specific change list and leave it open.
4. Run `hermes kanban dispatch` once.
5. Reply with: merged PRs, PRs with a gate running, PRs sent back for changes,
   and PRs whose green was discarded as stale.

Do not create new cards in this sweep. Do not merge red or pending checks.
