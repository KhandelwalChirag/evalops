# Lead review sweep — every 2 hours

> Runs under `ops/bin/lead-sweep`, which holds the single-flight lock
> (`ops/POLICY.md` → Single flight). If you are started outside the wrapper,
> run `ops/bin/lead-sweep --probe` first and stop on `held by`.

1. If `ops/STOP` exists, stop.
2. `gh pr list --state open --limit 20`.
3. For each PR:
   - the required gate is **`local-ci`**, not GitHub Actions. Actions is
     disabled on this repo because of account billing; its red runs are noise.
   - if the head SHA has no `local-ci` status, run
     `wsl bash /mnt/c/Users/hkhan/evalops/ops/bin/local-ci.sh <n>` and wait for
     it to finish (about 12 minutes). It posts `local-ci` success/failure.
   - if `local-ci` is pending, **wait**: the gate is single-flight, so a busy
     lock means another run is in progress, not a missing gate. Never `--admin`
     past it. A `pending` older than ~20 minutes has no live run behind it:
     treat it as absent and run `ops/bin/local-ci.sh <n>` again.
   - if `local-ci` is failure, comment the failing gate from
     `ops/reports/ci/pr-<n>-<sha>.log`.
   - merge only when `local-ci` is **success** on the exact head SHA and the
     review checklist passes.
4. Run `hermes kanban dispatch` once.
5. Reply with: merged PRs, PRs waiting on CI, PRs sent back for changes.

Do not create new cards in this sweep. Do not merge red or pending checks.
