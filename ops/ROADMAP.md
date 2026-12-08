# Roadmap

**Rule:** `vision` proposes, `chief` prioritizes, `lead` decomposes. Only work on
a Kanban card is real.

## Now — make the product produce its own number

**Revised 2026-12-05; measured 2026-12-08 at `0c87074`.** Two of the five items
below have since landed. The rest are open, and the first one is the whole point.

- The zero-touch path (`benchy handoff evaluate` / the API) produces every new
  real-agent PASS. No PASS from a hand-written `benchy run start`.
  **Open:** all 7 PASSes on the north-star record came from a hand-written
  `benchy run start` command; zero came from the zero-touch path.
- Entrypoints carry `benchmark -> [models]` arms, so A x 3 + B x 2 is one run.
  **Landed** in `0c87074` (PR #107): `--arm BENCHMARK_VERSION_ID:model[,model...]`,
  and `fixture-model` is no longer a default.
- The handoff self-verifies its bundle and reports the digest, never a bare
  conflict. **Open.**
- `origin/master` and the local record agree on the north-star number.
  **Agreed** since `0c87074`: both records read Real-agent PASS 7.
- A gate that runs on `master`; good enough, not perfect. Hosted Actions is
  `disabled_manually`, so the local gate (`ops/bin/local-ci.sh`) is the one that
  actually gates — recorded in `ops/reports/daily/2026-12-08.md`.

## Next — additive authority and the bench

- The agent can build an overlay (generated Dockerfile, shim, launch-only
  config) with a harness-tree byte-identical assertion.
- Repair-first with a bounded audited budget, then an honest `UNSUPPORTED`
  verdict carrying a diagnosis.
- A standing bench of 10 unseen public harnesses run through the zero-touch
  path, reported as a success rate — not as anecdotes.
- Time to first trial measured on the bench (<15 min target).

## Later — the console

- Control plane with accounts and device-code node pairing, outbound only.
- Metadata-only sync; evidence manifests in the control plane, blobs on the node.
- 3 external repos onboarded; 1 case study with a verifiable bundle.
- Remote compute providers (Modal/SSH) behind the existing contract, once a
  human approves credits.

## Explicitly not now

Billing, orgs and seat pricing, multi-region control planes, a public
leaderboard, agent-authored verifiers, and new benchmark families until the
zero-touch rate exists.
