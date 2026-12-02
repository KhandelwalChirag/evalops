# Lead review sweep — every 2 hours

> Runs under `ops/bin/lead-sweep`, which holds the single-flight lock
> (`ops/POLICY.md` → Single flight). If you are started outside the wrapper,
> run `ops/bin/lead-sweep --probe` first and stop on `held by`.

1. If `ops/STOP` exists, stop.
2. `gh pr list --state open --limit 20`.
3. For each PR:
   - read the linked card and the diff (`gh pr diff`);
   - `gh pr checks <n>`; wait only if a check is genuinely in progress;
   - if all required checks are green on the exact head SHA and the review
     checklist passes, merge with `gh pr merge <n> --squash --delete-branch`;
   - otherwise comment a specific change list and leave it open.
4. Run `hermes kanban dispatch` once.
5. Reply with: merged PRs, PRs waiting on CI, PRs sent back for changes.

Do not create new cards in this sweep. Do not merge red or pending checks.
