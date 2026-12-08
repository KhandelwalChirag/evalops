# Real harness E2E matrix

The portability seam is only proven when a **real harness** runs a **real
benchmark task** in a derived image and produces a **verified evidence bundle**.
This matrix is that proof. It is deliberately small, pinned, and bounded.

It does not measure frontier-model quality: every cell uses the deterministic
fixture model through the per-trial gateway. That keeps the matrix offline from
provider credentials while exercising the real install, real headless harness,
real artifact collection, real verifier, and real bundle.

## Ladder profiles

These cells are integration smoke, not capability measurements. Their
`max_steps=4` is below mini-swe-agent 2.4.6's own six-step prompt workflow, so a
model that follows the instructions cannot finish. Real-model north-star ladder
trials therefore use a separate frozen profile, `ladder_cells()`, with the same
pin, entrypoint and image assertions and a budget the prompt can finish inside
(`harn_ladder_mini-swe-agent-2.4.6`, `max_steps=20`, `timeout_s=900`). Register
it into a state directory before a ladder run:

```bash
python scripts/harness_matrix.py register --home ~/.benchy --json
```

`register` writes the manifest exactly as declared and is idempotent. It refuses
to replace a frozen record whose content hash differs, because a silent rewrite
would re-label every earlier measurement made with it. The smoke cells keep
their cheap budget; nothing here runs at matrix time.

## Reproduce

```bash
# Show the cells, bases, and skip reasons without running anything.
python scripts/harness_matrix.py plan --json

# Run all live cells. A cell is bounded by --cell-timeout and the whole run by
# --max-wall-clock. --require-pass turns "everything skipped" into exit 2.
python scripts/harness_matrix.py run --json --require-pass \
  --home /tmp/benchy-harness-matrix \
  --output /tmp/harness-matrix.json

# One cell only.
python scripts/harness_matrix.py run --cell mini-swe-agent-no-git --json

# The same command through make.
make harness-matrix

# Independently verify each produced bundle.
python -m benchy verify /tmp/benchy-harness-matrix/runs/<run_id>/bundle
```

GitHub Actions runs the full matrix in the nightly `harness-matrix` job. It
asserts the Docker daemon first and invokes `benchy verify` on every bundle, so
an unavailable daemon cannot produce a green job.

## Pass contract

A cell is reported `pass` only when **all** of these hold:

1. the run completed and its one trial was not excluded;
2. the trial verdict is a scored `PASS`;
3. the run recorded an evidence bundle path and `benchy verify` accepts it;
4. a `harness.preinstalled` event names a `benchy-harness-*` image;
5. no `harness.install_fallback` event (no installer ran during the trial);
6. the base-image git expectation for the cell matched;
7. when the cell asserts it, the **derived** image's git presence matched too
   (so a no-git cell cannot silently gain git in the derived layer).

A missing Docker daemon or an unpullable base image is `skipped` with the exact
reason. A failed install, headless run, verifier, or bundle is `fail`. The runner
never turns a skip into a pass and never invents a verdict.

## Compatibility table

Recorded 2026-11-15 on Docker 29.7.2. All three cells produced a real `PASS`
and a verified bundle.

| Harness | Exact pin / install | Base image | Benchmark task | Status | Evidence | Notes |
|---|---|---|---|---|---|---|
| mini-swe-agent | source pin `2.4.6` → exact PyPI `mini-swe-agent==2.4.6` + `mcp` in the derived image | `python:3.12-slim` (no git) | `matrix-mini-greeting` | **PASS** | `run_228c93ee5d3435fc`, bundle `0ff8d634d247ccd642a15fc4db95bcb1c0cd5dcff0cee6f367ad9dccec4176a8` | Derived image `benchy-harness-mini-swe-agent-668f99ab0a5bdccd`; base and derived `command -v git` are both false; no trial-time install. |
| Aider | exact release `aider-chat==0.86.2` from PyPI | `python:3.11` (git present) | `matrix-aider-greeting` | **PASS** | `run_45b5e6b08023cd9f`, bundle `65011a3cf98c7c7d4c503a9b55cb2a06fbbf9bcb3072fcebd441a5e9c925acb9` | Derived image `benchy-harness-aider-7d4eebe5eb7a7aa7`; base and derived images both have git; `--edit-format whole --no-auto-commits`; headless exit. |
| OpenCode | exact npm `opencode-ai@1.19.5` + `opencode-linux-x64@1.19.5` | `node:22-slim` (no git, no python) | `matrix-opencode-greeting` | **PASS** | `run_a1ef115029db4864`, bundle `1a209267536578de8bf9fe2586c024b94bb8fb8b6ac59946e541118921e57a3f` | Derived image `benchy-harness-opencode-06ea46cc619766e6`; base and derived `command -v git` are false; `opencode run --auto`; provider comes from `OPENCODE_CONFIG_CONTENT`. |
| Cline | not attempted | — | — | `unsupported` | — | GUI-first extension; no documented headless CLI/SDK. Do not automate a GUI. |
| Claude Code / Codex CLI | not attempted | — | — | `not run` | — | Commercial comparison; out of this ticket's scope. |

The fixture tasks are in `benchy/fixtures/harness_matrix/`. Each writes
`greeting.txt` and is scored by a POSIX `sh verify.sh`, so a Node-only image
does not need Python in the verifier.

All three greeting tasks hold one contract: `greeting.txt` must contain exactly
`hello, benchy`, optionally followed by one trailing newline (every harness file
writer emits that newline; the fixture model's artefact is 14 bytes,
`sha256 fa2fce95…`). The `BENCHY_TASK_ID=write-greeting` line in the instruction
is a task reference for the deterministic fixture model — the only way the
fixture model can pick its action, because the entrypoint passes just
`{instruction}` to the harness — and it says explicitly that it is not file
content. The earlier instruction asked the agent to append that marker line while
the gold and verifier ignored it, so a literal agent failed and the `$(cat)`
comparison accepted any number of trailing newlines;
`tests/benchy/test_harness_matrix_greeting_contract.py` now holds the three
surfaces together. Changing a fixture's bytes requires bumping `version` in
`suite.json`: the matrix registers that version (and refuses to run when the key
is missing, blank or padded, instead of falling back to a default) and
`register_local_suite` derives the `bmkv_` id from the suite path and version
only, so without a bump the previous benchmark-version row is rewritten in place.

Both the `bmkv_…` id and the digest are **path-bound**: the id hashes the
resolved suite path plus the version, and the digest covers `provenance.source`
= `local:<resolved suite path>`. A gate or matrix run therefore records the id
of the checkout it ran in, and the same version in another checkout (a worktree
vs the main clone) yields a different id and digest with identical task bytes.
That is expected, not a regression: `bmkv_…` ids in gate artefacts and card
evidence identify the checkout that measured them, so quote the task
fingerprints or the artefact digests when comparing across checkouts.

## Known failures and limits (honest gaps)

- **Aider source-tree build was not run live.** The matrix installs the exact
  `aider-chat==0.86.2` release artifact. The source-pinned derived-image path
  (`COPY harness` + `MANIFEST.in` when git is absent) is covered offline by
  `tests/benchy/test_benchy_harness_portability.py`, not by a live cell.
- **OpenCode's npm package does not install cleanly by itself on glibc slim
  images.** `opencode-ai@1.19.5` resolves musl optional dependencies and fails
  with `EBADPLATFORM` on `node:22-slim`. Installing the explicit platform binary
  (`opencode-linux-x64@1.19.5`) is the documented remediation and keeps the
  version pinned. The matrix records this exact command.
- **No provider/model-quality claim.** The fixture model is deterministic and
  local. This matrix proves harness integration and measurement plumbing only.
- **No live source checkout.** Cells use fixed commit placeholders because the
  harness binaries come from exact package releases. The image cache key still
  includes the harness content hash and install plan.
- **Docker is a hard prerequisite for live cells.** Without a daemon the cells
  are `skipped` with a reason; `--require-pass` then exits non-zero.
- **OpenCode writes relative to the workspace.** Its write tool wrote
  `greeting.txt` in `/workspace`, not the absolute path the fake model suggested.
  That is correct harness behaviour; the task scores the workspace path.
- **mini-swe-agent needs its default config and a completion turn.** The
  command includes `-c mini.yaml`; the deterministic upstream must return a bash
  tool call on the turn after the write so the harness exits cleanly. Without
  that turn mini ends with `RepeatedFormatError` even though the artifact is
  present. The fixture model now supplies the documented completion command.

## Machine-readable output

`--json` prints one document:

```json
{
  "schema_version": 1,
  "kind": "benchy.harness-matrix.run",
  "docker": {"available": true, "version": "29.7.2"},
  "cells": [
    {
      "id": "mini-swe-agent-no-git",
      "status": "pass",
      "reason": "real PASS with a verified evidence bundle",
      "run_id": "run_...",
      "bundle": {"path": "...", "digest": "...", "verified": true},
      "harness_image": {"tag": "benchy-harness-...", "cache_hit": true},
      "trial": {"verdict": "PASS", "failure_class": "NONE"}
    }
  ],
  "summary": {"pass": 3, "fail": 0, "skipped": 0, "real_passes": 3}
}
```

Exit codes for `run`: `0` every attempted cell passed, `1` a cell failed,
`2` `--require-pass` found no real pass (including all-skipped).

## Adding a cell

1. Add a task JSON to `benchy/fixtures/harness_matrix/` and list it in
   `suite.json`. Use `sh verify.sh` for images that may not have Python.
2. Add a `Cell` in `scripts/harness_matrix.py` with an exact install pin and an
   explicit `assertions` block (`derived_image`, `base_has_git`).
3. Extend `tests/benchy/test_benchy_harness_matrix.py` if the cell changes the
   pass contract or the expected matrix.
4. Run `make harness-matrix` and record the new compatibility row here.
