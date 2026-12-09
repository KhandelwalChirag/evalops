# Vision

**Status:** updated 2026-12-08; positioning and this cycle's scope ratified by
`vision` (card `t_1a550eb4`). `vision` updates this weekly; humans hold veto.

## One-liner

Benchy is a **complete hands-off benchmarking suite** for coding agents: point it
at a repository, pick benchmarks and models, and get verified evidence you can
check offline — with no human step in between.

## One product, two parts

Do not confuse these, in docs or in marketing:

- **Benchy is the suite** — the thing a user runs. Onboarding, planning, a durable
  queue, the product's own control plane (the local API and web console), Guardian
  recovery, reports, portable bundles. Today it is local-first: one API, one
  worker, one web console on the user's machine, SQLite and filesystem storage, no
  account, no telemetry (`benchy/__init__.py`, `README.md`).
- **evalops is the measurement kernel inside it** — task/recipe/trial, verifier
  isolation, gateway, taxonomy, content-addressed evidence. It is a component of
  the suite, never a separate product and never the headline of an announcement.

A launch, a post, or a README sentence that leads with "evalops" is wrong even
when the repository is named that.

## What "complete" means this cycle — and what it does not

`complete` is a scope claim about the local suite; it is not a claim that a
measured rate is proven. The cycle is complete when one local command takes a
repository, a harness and the named `local-12` suite and, with no human step,
produces a finished run, a live console, and a bundle `benchy verify` accepts
offline — exiting non-zero when that check fails — with every task either counted
or excluded with class, reason and evidence, and the run resumable after a kill.
That is the line `bash install.sh` → one command → verified bundle, on a clean
checkout with an empty `BENCHY_HOME`.

Outside that boundary, deliberately:

- **The hosted control plane is later, not now.** "The control plane a user
  connects their own installation to" — device-code pairing, a node that dials
  home, metadata-only sync — is E3: the same product's second half, not part of
  this cycle's completeness, and never a second product. The tree has local
  scheduling and SSH node placement (`benchy/nodes.py`) but no pairing or
  dial-home code, so nothing may describe it as shipping. "Control plane" on its
  own is ambiguous here — it already names Benchy's local API/web server — so say
  *hosted* control plane whenever E3 is meant.
- **A measured zero-touch rate is not the claim.** Every real-agent PASS in
  `ops/NORTH_STAR.md` came from a hand-written `benchy run start` command against
  a pre-registered harness (memo `ops/reports/vision/2026-W49.md` §S1), so the
  zero-touch path does not yet produce that number. Until a run on an unseen repo
  returns a verified bundle with nobody at the keyboard, "the measured rate is
  proven" is an overclaim. What may be claimed today is the one-command fixture
  path that ends in an offline-verified bundle.

Additive authority for the setup agent (E2) is outside this cycle's "complete" as
well: it raises onboarding success, but it is not part of what the suite must
contain to be complete.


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
improves the proof that it works. The hosted control plane and dial-home node are
where this direction ends up, not a substitute for proving the local path first.

## Non-goals

- public leaderboard hosting;
- general LLM observability or judging;
- custom sandbox or inference runtime;
- multi-tenant SaaS before single-user trust is proven;
- agent-authored verifiers;
- GUI automation for harnesses without a headless mode.
