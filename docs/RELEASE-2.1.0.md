# Benchy 2.1.0 — release notes (draft, not published)

**Date:** 2026-11-16
**Package:** `evalops` 2.1.0 (product: Benchy)
**License:** MIT
**Status:** locally built, installed, and gated; **unsigned and unpublished**

> This is a local release draft. No `v2.1.0` git tag, GitHub release, package
> index upload, or public release-note page exists. Those steps are blocked on
> OSS-008 (public install path and package-name decision) and OSS-009 (public
> repository/site). Treat this document as release evidence, not a published
> announcement.

## What is in 2.1.0

2.1.0 packages the launch-hardening work since 2.0.0: the security baseline
(auth, CSRF, rate limits, secret references, dependency audit), async guided
setup and setup lifecycle, model and cost preflight, the provider/key validation
UX, the assistant incident UI and live setup-assistant hardening,
auto-concurrency with recorded provenance, async benchmark registration/health,
retention and disk safety, recovery fixes (including CLI preemption), the real
harness E2E matrix, Terminal-Bench task triage, and the launch documentation set.
The full list is in [`CHANGELOG.md`](../CHANGELOG.md#210--2026-11-16).

This release does **not** include a real coding-agent PASS. OSS-004 is blocked on
model quality; the five real scored trials on healthy Terminal-Bench tasks were
`MODEL_FAIL`, and the release does not relabel fixture passes as real agent
results. See [`LIMITATIONS.md`](LIMITATIONS.md) and
[`benchmark-runs/terminal-bench-12-smoke-2026-11-16.md`](benchmark-runs/terminal-bench-12-smoke-2026-11-16.md).

## Artifacts

Built with `uv build` from commit `oss/010` (off master `de3e620`) on WSL2,
Python 3.12.15.

| Artifact | Size | SHA-256 |
|---|---:|---|
| `evalops-2.1.0-py3-none-any.whl` | 853,966 B | `76529ebf21e923334e4f5062c99cb7a2ea8365eb4663e46478a386960017a8e0` |
| `evalops-2.1.0.tar.gz` | 835,608 B | `dd6183ca4f473d2fd69eb3de6e6cc819e2d7467ad4ff2d033773d1efd99e0618` |

The canonical checksum file is [`release/2.1.0/SHA256SUMS`](release/2.1.0/SHA256SUMS).
The SBOM is [`release/2.1.0/sbom.cdx.json`](release/2.1.0/sbom.cdx.json)
(CycloneDX 1.5 JSON, 25 locked components with SHA-256 hashes; SHA-256
`6b053de8406ec4b8ad3bd2876e303b4e183ecde22013fc5a1b3fe074f098caed`).

The SBOM is an offline inventory derived from `pyproject.toml` and `uv.lock`. It
does not claim container or registry provenance that was not measured.

Wheel/sdist bytes are not guaranteed to be bit-for-bit reproducible across
rebuilds because the setuptools archive embeds build timestamps. The hashes above
identify the exact artifacts installed and checked here; a rebuild produces new
hashes and must update `SHA256SUMS` and this table.

## Verification

### Checksums

From a checkout after building, or from a directory containing the downloaded
artifacts and `SHA256SUMS`:

```bash
sha256sum -c SHA256SUMS
```

Expected: both artifact lines report `OK`.

### Install the wheel (not the working tree)

```bash
python3.12 -m venv /tmp/benchy-release
/tmp/benchy-release/bin/python -m pip install \
  evalops-2.1.0-py3-none-any.whl
cd /tmp   # keep the checkout off sys.path
/tmp/benchy-release/bin/benchy --version        # benchy 2.1.0
BENCHY_HOME=/tmp/benchy-release-home \
  BENCHY_PORT=8810 /tmp/benchy-release/bin/benchy doctor --json
/tmp/benchy-release/bin/python -c \
  "import benchy, evalops; print(benchy.__version__, evalops.__version__)"
```

Verified in a fresh `uv`-created virtualenv under
`/tmp/opencode/oss-010/release-check/`: `benchy 2.1.0`; `benchy doctor` returned
`"ok": true` (Docker reachable, port 8810 free, models check a non-required
warning on a fresh home); imports resolved from
`.../site-packages/benchy`, not the checkout.

### Install the sdist

The same check was repeated from `evalops-2.1.0.tar.gz` in
`/tmp/opencode/oss-010/sdist-check/`: `benchy 2.1.0`, `doctor` `"ok": true`, and
imports resolved from that virtualenv's `site-packages`.

### Reproduce the artifacts

```bash
PYTHON=.venv/bin/python bash scripts/release/build_release.sh
```

The script checks version consistency (pyproject, both `__version__` values,
`uv.lock`, and OpenAPI), builds with `uv build`, writes `dist/SHA256SUMS`, writes
`docs/release/2.1.0/sbom.cdx.json`, and installs the wheel into a throwaway
virtualenv. It never tags, signs, uploads, or publishes.

## Local release gates

| Gate | Command | Result |
|---|---|---|
| Full suite | `pytest -q` | **858 passed, 2 skipped** in 599.85s |
| Docker integration | `pytest tests/test_docker_integration.py -q` | **8 passed** in 80.84s |
| Launch gates | `pytest tests/launch -q -rs` | **23 passed, 1 skipped** in 14.49s |
| Release metadata | `pytest tests/release -q` | **5 passed** |

The skipped launch test is the real browser E2E:
`browser E2E needs Playwright: pip install -e '.[dev,e2e]' && playwright install chromium`.
It is a recorded gap on this host, not a pass. One earlier full-suite attempt
hit a transient in-container DNS failure resolving `deb.debian.org`; the
isolated Docker suite and the final full run passed with Docker 29.7.2.

GitHub Actions was **not executed from this host**. The workflow is unchanged
and the `security`/`launch` job wiring is covered by `tests/launch/test_ci_contract.py`,
but "local gates green" is not a claim about a GitHub Actions run. Nightly-only
jobs (`provider`, `agent-eval`, `harness-matrix`) were not run here.

## Known limitations

- **No real agent PASS.** OSS-004 remains blocked on model quality. Fixture demo
  passes and real-agent measured FAILs are not a substitute.
- **Unsigned artifacts.** No Sigstore/cosign or Ed25519 signature accompanies
  the wheel, sdist, or checksums. Verify with `SHA256SUMS`; do not present the
  artifacts as signed.
- **Unpublished.** No tag, package index publication, GitHub release, or public
  release-note page. OSS-008/OSS-009 are blocked on the public-repository and
  package-name decision.
- **No public one-liner.** `install.sh` still defaults to a repository URL and
  `master`; the public `curl | bash` path is not available until OSS-008.
- **Host coverage.** Local gates ran on WSL2/Linux only; macOS, native Python
  3.11/3.13 artifact installs, and a genuine WSL-kernel install are CI/manual
  gaps. Browser E2E remains a CI-only gate unless Playwright is installed.
- **Process runtime is not a security boundary.** See `docs/LIMITATIONS.md`.

## Blocked publication checklist (do not fake)

1. Decide the public package name (`evalops` vs a `benchy` meta-package) and
   repository visibility (OSS-008/OSS-009).
2. Publish the artifacts or a public Git install URL, then run the public
   one-liner on clean Ubuntu/WSL/macOS cells.
3. Create and push the `v2.1.0` tag on the final release commit.
4. Publish the release notes and checksums to the public host.
5. Optionally sign the artifacts (`cosign sign-blob` / Sigstore) and record the
   verification command; otherwise repeat that they are unsigned.
