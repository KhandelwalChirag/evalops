# Vision

**Status:** baseline 2026-12-02. `vision` updates this weekly; humans hold veto.

## One-liner

Benchy is hands-off benchmarking and evaluation for coding agents: connect a
repository, pick benchmarks and models, and get a reproducible, defensible
result with evidence you can verify offline.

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
