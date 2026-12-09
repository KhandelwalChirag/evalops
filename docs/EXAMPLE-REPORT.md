# Real example report, and how to check it

**Status:** published 2026-11-16. Two examples, clearly separated:

1. a **real-model run that failed honestly** (committed bundle in this repository);
2. the **deterministic fixture acceptance demo** (committed website bundle).

Neither is a scored benchmark leaderboard entry, and neither is presented as a
real coding-agent PASS.

---

## 1. Real-model canary — FAIL, 0 excluded, bundle verified

This is the real-model canary published with this release. It is included
because a truthful failure with an intact denominator is the product working.

| Field | Value |
|---|---|
| Run | `run_f76354d9ed14a6e5` |
| Date | 2026-11-14 |
| Runtime | Docker 29.7.2, isolated |
| Harness | `harn_cce1deee8652` — mini-swe-agent 2.4.6 (commit `a83fcae`) |
| Benchmark | `bmkv_3f95ce4ee42b` — `terminal-bench-12-smoke` `2026.11.14` |
| Task | `cargo-flight-dispatch` |
| Model | NVIDIA NIM `nvidia/nemotron-3-ultra-550b-a55b` (free developer endpoint) |
| Result | **COMPLETED · 1 attempted · 1 scored · 0 excluded · 0 passed · 1 failed (`MODEL_FAIL`)** |
| Verifier | 2 repeats, **0/2 PASS**, 11 of 40 pytest checks failed, no verifier instability |
| Cost | **unknown** — 27 calls, 548,581 prompt / 21,300 completion tokens; 27 unknown-price calls |
| Duration | 419.3 s |
| Bundle | 14 artifacts, verified offline |

### Verify it yourself

```bash
benchy verify docs/example-run/cargo-flight-dispatch-canary --json
```

Observed output on 2026-12-04:

```json
{
  "ok": true,
  "artifacts_checked": 14,
  "manifest_digest": "113f341be295d7e801aec213f946156f7ecfb278a7912795216a4aa607067fad",
  "errors": [],
  "warnings": [],
  "signature": {"ok": false, "status": "unsigned"}
}
```

On 2026-12-04 the reproduce line was updated inside the committed renders
(`report.md`, `report.html`) and in `reproduce.txt` so it carries the replayable
`--model` / `--trials` command; no other rendered content changed.
`report.json`, `events.jsonl` and every non-report artifact blob in `artifacts/`
are byte-for-byte identical to the previous bundle; the two `kind: "report"`
blobs (`report.md`, `report.html`) were replaced because the reproduce line is
rendered into them, and the manifest was re-sealed (the pre-refresh digest was
`1d173d81…`). Earlier verification output is recorded in
[`DOCS-VERIFICATION.md`](DOCS-VERIFICATION.md).

The bundle is unsigned, which is the default for v1 bundles; verification still
recomputes every artifact hash. The complete generated report is
[`example-run/cargo-flight-dispatch-canary/report.md`](example-run/cargo-flight-dispatch-canary/report.md);
the JSON projection is `report.json` in the same directory.

### Report excerpts (verbatim)

```text
## Score with denominator integrity

| attempted | scored | passed | failed | excluded | score |
|---:|---:|---:|---:|---:|---:|
| 1 | 1 | 0 | 1 | 0 | 0.0% |

## Per-task

| task | trials | pass | fail | excluded | attempts | cost |
|---|---:|---:|---:|---:|---:|---:|
| cargo-flight-dispatch | 1 | 0 | 1 | 0 | 1 | $0.0000 |

## Cost truth

- Evaluated agent: **unknown** (27 calls, 548581 prompt / 21300 completion tokens)
- Unknown-price calls: 27
- at least one model call had no known price; cost is reported as unknown, not $0.00

## Verifier repeatability

- Repeats per scored trial: 2
- Verifier-unstable trials: 0
  - `trial_35853471496bf137`: 0/2 PASS (scored)

## Integrity signals

- Silent exclusions: **0**
- Unknown price rendered as known zero: **0**
- Tampered paths: none
- All terminal trials have evidence: **True**
```

Guardian recorded three warnings in this run: `TASK_ALL_FAIL`,
`UNKNOWN_PRICE`, and `LATENCY_DRIFT` (mean trial latency 419.3 s vs a 10 s plan
estimate). The per-task cost column shows `$0.0000` because the provider's price
is unknown; the authoritative line is the cost-truth block, which says
**unknown**, not a known zero.

### What this proves, and what it does not

- Proves: a real provider, real harness install, real Docker sandbox, real
  verifier repeats, a real failure classification, a visible denominator, and an
  offline-verifiable bundle.
- Does not prove: a model PASS, model quality, a 12-task result, or that every
  Terminal-Bench task can run in a single container.

Provenance: generated on the host home
`/tmp/opencode/benchy-real-20261114`; the full run remains in that home.
`report.json`, `events.jsonl` and every non-report artifact blob are copied
byte-for-byte; on 2026-12-04 the reproduce line was updated inside the committed
`report.md`/`report.html` (the two `kind: "report"` blobs were replaced for that
reason) and in `reproduce.txt` so the documented command carries the required
`--model` and `--trials` flags, and the manifest was re-sealed. The original run
summary is in that home's `RUN-REPORT.md`.

---

## 2. Fixture acceptance demo — PASS, but not a model result

The deterministic demo is the install smoke test. It runs the built-in
`terminal-bench-lite 2.0.0` tasks with `fixture-model`, a planted OOM, Guardian
recovery, verifier repeats, and a portable bundle.

The committed website copy is `website/demo/bundle` (generated 2026-11-13). It is
**2/2 scored, 0 excluded, 100%**, and verifies with 18 artifacts:

```bash
benchy verify website/demo/bundle --json
# ok: true, artifacts_checked: 18, manifest_digest 562463ff...
```

The command-verification run for this document also produced a fresh demo:

| Field | Value |
|---|---|
| Run | `run_bfdb43cb0840a901` |
| Runtime | Docker, isolated |
| Score | 2/2 scored, 0 excluded |
| Cost | `$0.0002`, 0 unknown-price calls |
| Recovery | `RESTART_TRIAL` (`INFRA_SANDBOX`, planted OOM) retried successfully |
| Bundle | 18 artifacts, verified |
| Digest | `9537bc68ba97aa836da4db8b8bf9f2e687a9806ce593503af80f12e1f34f8bca` |

This proves the install, gates, scheduler, recovery, verifier, report, and bundle
path. It does **not** prove that a coding agent can solve a benchmark task. See
[`LIMITATIONS.md`](LIMITATIONS.md) for the distinction.

---

## 3. Reproduce the demo

```bash
bash install.sh
benchy demo
```

The demo exits `0` only when the bundle verifies. To inspect the committed copy
without installing:

```bash
benchy verify website/demo/bundle --json
```

The website demo is real output from this product and is labelled as a fixture
everywhere it appears.
