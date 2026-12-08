# Roadmap

**Rule:** `vision` proposes, `chief` prioritizes, `lead` decomposes. Only work on
a Kanban card is real.

## Now — make the product produce its own number

- The zero-touch path (`benchy handoff evaluate` / the API) produces every new
  real-agent PASS. No PASS from a hand-written `benchy run start`.
- Entrypoints carry `benchmark -> [models]` arms, so A x 3 + B x 2 is one run.
- The handoff self-verifies its bundle and reports the digest, never a bare
  conflict.
- `origin/master` and the local record agree on the north-star number.
- CI green on `master`; the gate stays good enough, not perfect.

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
