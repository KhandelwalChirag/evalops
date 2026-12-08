# Vision

**Status:** updated 2026-12-08. `vision` updates this weekly; humans hold veto.

## One-liner

Benchy is a **complete hands-off benchmarking suite** for coding agents: point it
at a repository, pick benchmarks and models, and get verified evidence you can
check offline — with no human step in between.

## One product, two parts

Do not confuse these, in docs or in marketing:

- **Benchy is the suite** — the thing a user runs. Onboarding, planning, a durable
  queue, the live console, reports, portable bundles, and the control plane a user
  connects their own installation to.
- **evalops is the measurement kernel inside it** — task/recipe/trial, verifier
  isolation, gateway, taxonomy, content-addressed evidence. It is a component of
  the suite, never a separate product and never the headline of an announcement.

A launch, a post, or a README sentence that leads with "evalops" is wrong even
when the repository is named that.


## Who it is for

Agent and harness teams shipping a coding agent who need private regression
testing before a release, and platform teams who cannot send private repos to a
hosted eval service.

## The moat

Not another leaderboard. The moat is trust plus removal of setup work:

1. verifier isolation and repeatability-aware verdicts;
2. an honest denominator with evidence for every exclusion;
3. cost truth, including explicit unknown;
4. hands-off onboarding of an unfamiliar repo;
5. portable, content-addressed evidence.

## Twelve-month direction

Make "repo URL in, verified evidence out" true for an unseen harness without a
human touching the environment. Every feature either improves that path or
improves the proof that it works.

## Non-goals

- public leaderboard hosting;
- general LLM observability or judging;
- custom sandbox or inference runtime;
- multi-tenant SaaS before single-user trust is proven;
- agent-authored verifiers;
- GUI automation for harnesses without a headless mode.
