# Limits — stated plainly

These are the boundaries of v1.0. They are deliberate, not surprises.

## Execution

- **Single-container tasks only.** Multi-container `docker-compose` tasks
  (sidecars, services) are not supported. Terminal-Bench tasks that need them
  will fail at provisioning.
- **Docker is the only real provider.** The provider abstraction is in place;
  Modal/E2B/Daytona adapters are the obvious next step.
- **Patch mode requires git** in the image. If git is absent, patch operations
  fail loudly and the trial is classified as an infrastructure failure; health
  gates still work because they only need the tree hash.
- **Seeded workspaces are text-only.** `Task.files` / `Recipe.seed_files` carry
  string contents; binary fixtures belong in the image.
- **Agent step bounds are adapter-specific.** mini-swe-agent supports
  `agent.step_limit` (exposed as `--max-steps`); a harness without an equivalent
  knob is bounded only by wall-clock (`--timeout`).
- **Free model tiers are rate-limited by the provider**, not by evalops. A
  429 mid-trial is classified as infrastructure, and evalops will not retry
  until green — add credit or choose a paid endpoint for a clean measurement.
- **Artifact-mode gold payloads are text-only.** Binary solution files are
  skipped by the loader.

## Verification

- **Shared-verifier Terminal-Bench tasks are rejected**, not silently run with
  weaker isolation. Convert them to separate-verifier mode first.
- **Reward files are trusted as the benchmark's contract.** A task whose
  `test.sh` writes a reward without actually grading would be a broken
  benchmark; evalops cannot detect a maliciously authored verifier. This is why
  task health and provenance matter.
- **Mid-trial resume is not implemented.** Retries restart the trial from a
  clean environment (trial-level resume). The manifest records
  `resume_mode: none`.
- **Agent-authored verifiers are out of scope by policy**, not just
  unimplemented.

## Supervision

- The **deterministic sentinel** owns safety: budget kills, recurring-infra
  escalation, task quarantine, suspect-task detection, episode records.
- The **LLM supervisor** is implemented as *proposal-only*: it can suggest
  `ESCALATE` and `PROPOSE_RECIPE_PATCH`, never execute them; forbidden verbs are
  dropped before validation. If the model is down, it returns no proposals and
  the run continues under the sentinel. It is never in the safety path.

## Product surface

- No web UI, no multi-tenancy, no auth, no billing/credits. v1.0 is a CLI and
  an evidence format. (See the product doc for why: portfolio scope, CLI-first.)
- Outputs are optimized for the operator, not for public leaderboard hosting.
- Cost accounting depends on the editable price table in
  `gateway/pricing.py`; unknown models are *flagged*, never silently priced at
  zero.

## Security posture

- Sandboxes are fresh per trial and per verifier phase.
- Gold data lives outside the agent sandbox.
- Provider credentials live in the gateway process only; the agent sandbox
  receives a placeholder key even when a real endpoint is used. Scoped,
  short-lived per-run credentials are still a Phase 5 item.
- Treat this as a solid engineering foundation, not a hardened multi-tenant
  service.
