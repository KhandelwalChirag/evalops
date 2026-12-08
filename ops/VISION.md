# Vision

**Status:** baseline 2026-12-02. **Revised 2026-12-05** by human directive,
recorded in `ops/reports/vision/2026-W49.md` (Q9/Q10/Q11 accepted); the revision
landed 2026-12-08. `vision` updates this weekly; humans hold veto.

## One-liner

Benchy is hands-off benchmarking and evaluation for coding agents: connect a
repository, declare which benchmarks and models you care about, and get a
reproducible, defensible result with evidence you can verify offline — with no
setup step performed by a human.

## Who it is for

Agent and harness teams shipping a coding agent who need private regression
testing before a release, platform teams who cannot send private repos to a
hosted eval service, and — as of the 2026-12-05 directive — individual
practitioners who install Benchy on their own machine and drive it from a web
console.

## The moat

Not another leaderboard. The moat is trust plus removal of setup work:

1. verifier isolation and repeatability-aware verdicts;
2. an honest denominator with evidence for every exclusion;
3. cost truth, including explicit unknown;
4. hands-off onboarding of an unfamiliar repo;
5. portable, content-addressed evidence.

Autonomy is not a second moat. It is the multiplier that lets the first one be
reached by someone who is not us.

## Twelve-month direction

Make "repo URL in, verified evidence out" true for an unseen harness without a
human touching the environment, and reachable from a web console the user
connects their own machine to. Every feature either improves that path or
improves the proof that it works.

## Execution model

- **Local execution, hosted control plane.** The user's machine runs the
  harness, the sandbox, the verifier, and the store. The control plane holds
  accounts, run metadata, and evidence manifests. Source code and transcripts
  do not need to leave the node.
- **The object under test never moves.** The setup agent may add an overlay,
  a generated Dockerfile, a shim, or launch-only configuration. It may not edit
  the harness's own prompts, agent loop, or tool design. The test is one
  question: *would this fix change the object under test?* If yes, never.
  If no, allowed.
- **A failure is a measurement, not a defect to repair.** If the harness runs,
  is observed, and performs badly, that is a result. The agent fixes setup, not
  outcomes.
- **The budget belongs to the harness, not to us.** A step or turn ceiling below
  what the harness's own workflow requires manufactures a failure; that is a
  setup defect, not a result. Budgets are derived from the harness's own floor,
  generous by default, frozen into the manifest, and part of the comparability
  key — runs with different ceilings are never diffed as a delta.

## Non-goals

- public leaderboard hosting;
- general LLM observability or judging;
- custom sandbox or inference runtime;
- agent-authored verifiers;
- GUI automation for harnesses without a headless mode;
- cloud compute providers (AWS/GCP/Modal/Nebius) until a human approves
  credits — the local path must be true first.

## Override recorded 2026-12-05

The 2026-12-02 baseline listed *"multi-tenant SaaS before single-user trust is
proven"* as a non-goal. The human directive of 2026-12-05 replaces it: a hosted
web control plane with accounts, authentication, and verification is now in
scope, with data storage remaining on the user's system and managed by Benchy.

The trust invariants are unchanged by this override. The metric that governs it
is External proof (public repos onboarded / case studies with bundles), which is
still 0.
