# Roadmap

**Rule:** `vision` proposes, `chief` prioritizes, `lead` decomposes. Only work on
a Kanban card is real.

## Today — 2026-12-08 (human direction: public repo, then the local suite)

The repository is public. Order is fixed; do not start work below a line item that
is still red above it.

1. **Master is green on both gates.** Two reds block everything and both are
   visible to strangers: `docker` (`SCHEMA_VERSION` import inside the test
   container, `t_619c0ca3`) and `test (3.13)` (duplicate artifact name in the
   bundle manifest, `t_8fb73117`).
2. **The front door is clean.** One PR, one concern: remove the stale session
   docs (`HANDOFF.md`, `HANDOFF-WEBSITE.md`, `progress.md`), decide `runs/` (a
   committed run bundle is a fixture, not a sample: move or drop), verify every
   README image resolves, and cut the README to what a stranger needs on arrival
   with links into `docs/`. Acceptance is the stranger test: fresh clone, empty
   `BENCHY_HOME`, `bash install.sh`, `benchy doctor`, one run that ends in a
   bundle `benchy verify` accepts.
3. **Hands-off local suite.** The MVP line is `docs/benchy/16-mvp-acceptance.md`:
   one hands-off run, local, visible, verified. The suite extends it to the
   12-task healthy subset in `Next` below — one command, no human steps, no
   external key required, exclusions recorded with class + reason + evidence.
   This is the only product work that is "now"; everything else waits.

Sequencing constraint: the launch copy must not be published until item 2 has
merged, because it quotes the front door.

## Now — stabilize the base

- CI green on `master` for every push.
- `benchy demo` and `benchy verify` green under Docker in WSL.
- One real harness onboarded end to end without human intervention.
- Kanban + agents operating with zero human merges.

## Next — the proof

- First real-agent PASS on a healthy task with a real model.
- 12-task healthy subset with recorded health and exclusions.
- Public website deployed; quickstart verified from a clean home.
- 3 external repos onboarded; 1 case study with a verifiable bundle.
- Design-partner pipeline started.

## Later — the product

- Hosted/self-hosted team deployment with Postgres/S3/OIDC.
- Remote compute providers (Modal/SSH) behind the existing contract.
- Paid team tier with private suites and evidence retention.

## Explicitly not now

Multi-tenancy, billing, a public leaderboard, and new benchmark families until
the proof above exists.
