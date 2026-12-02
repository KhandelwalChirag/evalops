# Benchy — agent operating rules

Benchy is a local-first benchmarking and evaluation platform for coding agents.
`benchy/` is the product. `evalops/` is the measurement kernel. The docs corpus
is `docs/benchy/`. Read `ops/TEAM.md` and `ops/POLICY.md` before acting.

## Trust invariants — never weaken

1. The verifier runs isolated; the agent cannot edit its way to a pass.
2. The denominator is honest: every exclusion has a class, reason, and evidence.
3. A failure is a measurement only when it is reproducible; disagreement is
   `VERIFIER_UNSTABLE`, never a scored loss.
4. Cost is `KNOWN`, `KNOWN_FREE`, or `UNKNOWN`; unknown is never shown as $0.00.
5. Secrets never enter a sandbox, event, report, or evidence bundle.
6. Evidence is content-addressed and verifiable offline.

Any change touching verifier isolation, denominator integrity, cost truth,
evidence verification, or secret handling must include a test that proves the
invariant still holds. If it cannot, block the card instead of shipping.

## Runtime

The host is Windows; the real toolchain is WSL2 Ubuntu.

- Run repo commands as:
  `wsl bash -lc 'cd /mnt/c/Users/hkhan/evalops && .venv/bin/<command>'`
- Do not run `python`, `pytest`, or `benchy` from Windows against this repo.
- Docker Desktop must be running. `benchy demo` is the acceptance path.
- The dashboard is `wsl bash -lc 'cd /mnt/c/Users/hkhan/evalops && .venv/bin/benchy up'`.

## Work protocol

- Every change starts as a Kanban card on board `benchy`. No card, no work.
- Branch from `origin/master` in an isolated worktree; never commit to `master`.
- One card = one concern. Keep diffs under ~400 changed lines. Tests first.
- PR title: `[<card-id>] <summary>`. Body: what changed, how it was verified,
  and the card id.
- Required before merge: relevant pytest, `make launch-gate`, and Docker
  integration when execution changed. The lead merges only on green checks.
- QA verifies after merge. A failure becomes a new linked card; it is never
  silently dropped.

## Board hygiene

- One failure, one card. Before creating a card, run `hermes kanban list` and
  `hermes kanban list --status running` and search the board for the same
  symptom; comment on the existing card instead of creating a second one.
  Duplicate cards buy two branches for one fix and burn the quota cap.
- Respect the caps in `ops/BUDGET.md`: max 5 cards in `running`, max 3 workers.
  If the board is at the cap, comment on the responsible card instead of
  creating a new runnable one.
- `ops/` is the control plane: reports, prompts, and ops scripts may be
  committed to `master` by `chief`. Product code (`benchy/`, `evalops/`,
  `tests/`, `scripts/`) never is.

## Forbidden

- Editing verifier, gold, or protected test fixtures to make a test pass.
- Weakening exclusions, retries, or cost status to get a green run.
- Adding dependencies without a card and lead approval.
- Secrets in code, logs, prompts, fixtures, issues, or PR bodies.
- Force-push, history rewriting, or deleting evidence.
- Product or marketing claims not backed by a verified run or citation.

## Team

See `ops/TEAM.md`. Work routing is Kanban assignees and comments. GitHub uses a
shared identity, so prefix GitHub comments with `[bot:<name>]`; do not rely on
`@mentions` to wake another agent.
