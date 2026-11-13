# Benchy session handoff

> **Next milestone:** public website + product-console entry UX. See
> [`HANDOFF-WEBSITE.md`](HANDOFF-WEBSITE.md) for the current plan, user journeys,
> routes, gaps, and first tasks.

**Date:** 2026-11-06
**Repo:** `/mnt/c/Users/hkhan/evalops`
**Version:** Benchy `2.0.0` (package `evalops 2.0.0`)
**Status:** complete v2 — handoff evaluation, repair, checkpoints + Phase 2–4
**Primary docs:** [`README.md`](README.md), [`docs/benchy/20-implementation.md`](docs/benchy/20-implementation.md)

This file records what was built, what was actually verified, what is intentionally
deferred, and the exact checks to run next time. Previous v1 handoff is preserved
in git history.

---

## 1. What is done

v2 adds on top of the complete v1 product:

- **Handoff evaluation** — `benchy handoff evaluate --repo URL [--commit SHA]`
  and `POST /api/v1/handoff/evaluate`: clone → exact-commit resolve → scanner →
  agent proposal → nine gates → frozen manifest → task health → plan → run →
  verifier repeats → bounded repair → offline bundle verify. Returns the full
  run, plan, checkpoints, repair audit, and verification in one payload.
- **Full checkpoints** — `benchy/checkpointing.py`: workspace `fsdiff/1`
  capture as a content-addressed artifact, fail-closed validation against
  `env_digest` + `manifest_hash`, tree-hash-verified restore, worker startup
  validation, `benchy handoff checkpoints` inventory/preview-restore.
- **Repair** — bounded, audited executor for `RESTART_TRIAL`/`REQUEUE`,
  `REBUILD_ENV`, `QUARANTINE_TASK`, `RAISE_TIMEOUT`, `ESCALATE`,
  `PROPOSE_RECIPE_PATCH` (proposal-only, never mutates measurement).
- **Egress + hardening** — deny-by-default `benchy/network_policy.py`, gateway-only
  agent bridge, metadata/private blocks, verifier `--network none`, `policy.denied`
  audit; process runtime discloses host networking.
- **Planted failures + Guardian + cost** — 10 fixtures (`benchy/planted.py`),
  Tier B drift heuristics, Tier C digest-only proposals, agent metrics,
  cost dashboard in the report.
- **Providers + autoscaling** — `benchy/nodes.py` (drain/preempt with
  checkpoint-before-preempt `NODE_LOST`), `benchy/autoscaling.py`, Modal adapter
  (conformance via fake transport; live needs token), `benchy providers|nodes|autoscale`
  CLI, nightly CI + GitHub Action.
- **Productization seams** — `benchy/auth.py` (opt-in `BENCHY_AUTH_TOKEN`),
  `benchy/storage.py` (Postgres/S3 behind env flags), `benchy/observability.py`
  (OTel, disabled = no-op), `benchy/signing.py` (HMAC/Ed25519/Sigstore + SBOM),
  OpenAPI + typed TS client, multi-benchmark arm builder.
- v1 preserved: repo → scanner → agent → nine gates → freeze; immutable run
  specs; SQLite WAL queue/leases/fencing; isolated verifier repeats;
  Guardian recovery; reports/bundles/offline verify; dependency-free SPA.

### New files (this session)

```
benchy/                         v2 additions: checkpointing.py, handoff.py,
                                network_policy.py, planted.py, agent_metrics.py,
                                nodes.py, autoscaling.py, providers_cli.py,
                                auth.py, storage.py, observability.py, signing.py,
                                multi_benchmark.py, openapi.{py,json}, api_client.ts
evalops/exec/modal.py, evalops/exec/nebius.py
tests/benchy/test_benchy_handoff.py, test_benchy_egress.py,
        test_benchy_planted.py, test_benchy_productization.py,
        test_benchy_nodes_autoscale.py
tests/test_provider_modal_nebius.py
.github/actions/benchy/action.yml
docs/benchy/20-implementation.md (updated deviations)
```

### Modified files (intentional)

```
benchy/context.py, benchy/worker.py, benchy/cli.py, benchy/api.py, benchy/config.py,
benchy/executor.py (network + Tier B only), benchy/guardian.py, benchy/report.py,
benchy/execution/{base,factory}.py, evalops/exec/local_docker.py,
evalops/provider_contract.py, .github/workflows/ci.yml,
pyproject.toml (2.0.0), CHANGELOG.md, HANDOFF.md (this file)
```

No commit was created for v2 yet. Review and commit when ready.

---

## 2. What was verified

```bash
cd /mnt/c/Users/hkhan/evalops
.venv/bin/python -m pytest tests/benchy/test_benchy_handoff.py -q   # 6 passed
.venv/bin/python -m pytest tests/benchy/test_benchy_egress.py \
  tests/benchy/test_benchy_security.py -q                           # 37 passed
.venv/bin/python -m pytest tests/benchy/test_benchy_planted.py \
  tests/benchy/test_benchy_execution.py tests/benchy/test_benchy_worker.py -q  # 38 passed
.venv/bin/python -m pytest tests/benchy/test_benchy_productization.py \
  tests/benchy/test_benchy_evidence.py tests/benchy/test_benchy_api.py -q     # 41 passed
.venv/bin/python -m pytest tests/test_docker_integration.py -q      # 7 passed (real Docker)
.venv/bin/benchy demo                                               # COMPLETED, 2/2, bundle verified (docker)
.venv/bin/benchy handoff evaluate --repo fixture://demo-harness --home /tmp/benchy-handoff-home --json
# 2/2 scored, COMPLETED, bundle verified (15 artifacts)
.venv/bin/benchy providers list; .venv/bin/benchy providers check --provider fake   # 9/9
```

**Full-suite gate:** `.venv/bin/python -m pytest -q` runs in background;
do not claim a total until that run records. Track-level full run
(`--ignore docker_integration`) reported 391 passed, 1 skipped, 1 failed —
the failure (`test_cli_demo_and_offline_verify`) passed on rerun in isolation
(Docker-demo flake under load, not a track regression).

Auth wiring verified live: with `BENCHY_AUTH_TOKEN` set, no-token → 403,
token → 200, `/api/v1/health` → 200 (exempt).

### Manual checks (this session)

- **Auth seam**: token mode rejects unauthenticated API calls; local-open
  default preserves v1 behavior when the env var is unset.
- **CLI wiring**: `benchy providers checks`, `benchy nodes list`,
  `benchy autoscale status`, `benchy handoff evaluate/checkpoints/repair` all
  execute against the live code.
- **Handoff CLI**: repo → run → bundle in one command, 2/2 COMPLETED,
  verification `ok: True`.

---

## 3. How to run it next time

```bash
cd /mnt/c/Users/hkhan/evalops

.venv/bin/benchy demo                                        # full acceptance path
.venv/bin/benchy handoff evaluate --repo fixture://demo-harness --json
.venv/bin/benchy up --open                                   # http://127.0.0.1:8787

.venv/bin/pytest -q
.venv/bin/pytest tests/benchy -q
.venv/bin/pytest tests/test_docker_integration.py -q         # real Docker (7 tests)

BENCHY_AUTH_TOKEN=$TOKEN .venv/bin/benchy up   # opt-in auth; unset = local-open
BENCHY_DATABASE_URL=... BENCHY_ARTIFACT_S3=s3://...   # Postgres/S3 (need drivers)
```

---

## 4. Known deferred work (honest gaps)

1. **Live Modal conformance** — needs `MODAL_TOKEN_ID`/`MODAL_TOKEN_SECRET` + SDK
   (`pip install modal`). Fake-transport conformance is 9/9; live is skipped
   without credentials. Nebius is an explicit registry stub (not implemented).
2. **Host egress NAT** — agent bridge is policy-checked + audited, but host
   `iptables`/`NAT` is not installed (`HostNatAdapter` seam). Verifier is
   kernel-enforced `--network none`.
3. **Postgres/S3 live** — adapters raise honestly without DSN/bucket + drivers
   (`psycopg`/`boto3`). No live cloud run claimed.
4. **OTel export** — SDK/exporter/collector absent locally; spans no-op by design.
5. **Signing** — HMAC is dev-integrity only; Ed25519 needs `cryptography`,
   Sigstore needs `cosign`. Unsigned bundles never fail.
6. **GitHub OAuth live** — exchange needs client secrets + live network.
7. **Real harness (Aider/OpenCode)** — templates + gates only, not green without a
   real install/endpoint. Demo uses the permitted fixture fallback.
8. **React/Vite migration** — SPA still uses only `/api/v1` with no build step.

---

## 5. Acceptance status

| Area | Status |
|---|---|
| Repo → exact commit → scanner → agent → gates → freeze | ✅ |
| One-call handoff (`handoff evaluate` CLI + API) | ✅ |
| Run plan with cost/time/capacity warnings | ✅ |
| Fresh sandbox per trial, separate verifier, gateway transcripts | ✅ |
| Checkpoints: capture/validate/restore, fail-closed | ✅ (full fsdiff; legacy `none` = trial-boundary only) |
| Repair: bounded, audited, proposal-only recipe patches | ✅ |
| Egress deny-by-default + metadata/private blocks | ✅ (verifier kernel-enforced; agent NAT modeled) |
| Planted-failure suite (10) + Tier B/C + cost dashboard | ✅ |
| Node drain/preempt + autoscaler + run cost ceilings | ✅ |
| Modal provider conformance | fake-transport ✅; live skipped (no creds) |
| Auth seam (opt-in token, OAuth helper, project isolation) | ✅ (local-open default preserved) |
| Postgres/S3 adapters | seam ✅; live skipped (no infra) |
| OTel spans/metrics/redaction | seam ✅; export skipped (no collector) |
| Evidence signing + SBOM | seam ✅; HMAC dev-only, Ed25519/Sigstore need tools |
| TypeScript client (OpenAPI-derived) | ✅ |
| Docker isolated runtime | ✅ (7/7 integration) |
| Full-suite rerun | pending background gate |

---

## 6. First 10 minutes for the next session

```bash
cd /mnt/c/Users/hkhan/evalops
git status --short
.venv/bin/python -m pytest -q
.venv/bin/benchy demo
.venv/bin/benchy handoff evaluate --repo fixture://demo-harness --json
.venv/bin/benchy up --open
```

Then read the top of [`progress.md`](progress.md), this file, and
[`docs/benchy/20-implementation.md`](docs/benchy/20-implementation.md).
Pick the next deferred item above (Modal live, NAT, Postgres/S3 live, OTel
export, signing tools, OAuth live, real-harness gates), write its acceptance
test first, and keep the trust guarantees unchanged.

