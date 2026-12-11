# Launch test gate

**Status:** implemented
**Ticket:** OSS-012
**Code:** `tests/launch/`, `scripts/launch/`, `.github/workflows/ci.yml`

This is the repeatable gate that must be green before a public release. It is
deliberately a set of small, named gates, not one monolithic "launch" checkbox:
each gate can be run alone, says whether it is automated or manual, and skips
with an explicit reason instead of passing silently when a prerequisite is
missing.

A gate is only green when it actually ran. A skipped browser or Docker job is a
recorded gap, not a pass.

---

## 1. Gate summary

| Gate | Command | Automated where | Fails on |
|---|---|---|---|
| Full suite | `pytest -q` | CI `test` job (Python 3.11/3.12/3.13) | any test failure |
| Docker integration | `pytest tests/test_docker_integration.py -q` | CI `docker` job on the runner daemon | daemon/container/verifier failure |
| Browser E2E | `pytest tests/launch/test_browser_e2e.py -q` | CI `browser-e2e` job (Playwright + Chromium), and the `local-ci` pytest step on a gate host with the browser stack | guided setup → run → evidence regression |
| Install matrix | `bash scripts/launch/install_matrix.sh` | CI `install-matrix` job (Linux + macOS × 3.11/3.12/3.13) | install/entry-point/doctor failure |
| WSL parity | `python scripts/launch/install_matrix.py --check --platform wsl --json` | CI `install-wsl-parity` job | installer WSL contract drift |
| Upgrade/migration | `pytest tests/launch/test_upgrade_v2_state.py -q` | CI `launch-gate` job | v2.0.0 state no longer opens/reports/verifies |
| Performance smoke | `pytest tests/launch/test_performance_smoke.py -q` | CI `launch-gate` job | dashboard/API exceeds the budget |
| Accessibility smoke | `pytest tests/launch/test_accessibility_smoke.py -q` | CI `launch-gate` job + browser job | label/focus/keyboard/reduced-motion regression |
| Release artifacts | `bash scripts/release/build_release.sh` | CI `release-artifacts` job | version drift, checksum/SBOM mismatch, or wheel install/doctor failure |

Run the fast local subset:

```bash
make launch-gate
```

Run everything that is available on this host:

```bash
make launch-gate-all
```

`launch-gate-all` still skips the browser test when Playwright or Chromium is
not installed; the skip reason names the install command.

---

## 2. Full suite

```bash
.venv/bin/python -m pytest -q
```

CI runs the same command for Python 3.11, 3.12, and 3.13. The suite is the
product gate; the launch-specific tests are additional, not a replacement.

The browser test is part of `pytest tests` and therefore appears as a skip in
the full suite when the optional `e2e` extra is not installed. CI runs it for
real in the dedicated browser job.

---

## 3. Docker integration

```bash
.venv/bin/python -m pytest tests/test_docker_integration.py -q
```

Requires a reachable Docker daemon. The suite skips itself with
`docker daemon not available` when there is none; CI cannot silently pass
because the job first runs `docker version` and then the suite.

The integration suite covers real containers, image provisioning, git patches,
tree-hash reproducibility, copy-out, and destroy idempotency.

---

## 4. Browser E2E: guided setup → run → evidence

Prerequisites:

```bash
.venv/bin/pip install -e ".[dev,e2e]"
.venv/bin/playwright install --with-deps chromium
```

`--with-deps` is not optional on a bare Ubuntu: the bundled driver `node` links
`libatomic.so.1` and Chromium needs `libnspr4`/`libnss3`, so a `playwright
install chromium` alone leaves a browser that cannot start.

Run:

```bash
.venv/bin/python -m pytest tests/launch/test_browser_e2e.py -q
```

The test starts `benchy up` on a free loopback port with a throwaway
`BENCHY_HOME` and `BENCHY_RUNTIME=simulated`, then drives the real SPA in
Chromium:

1. open `#/setup`, choose the fixture repository;
2. step through benchmark, model, assistant, and review;
3. start the evaluation and wait for `#/runs/<run_id>`;
4. assert `COMPLETED`, `2/2`, and the `[data-run-verified]` badge reading
   `evidence verified` (the badge is waited on as its own element, because the
   page re-renders after the run goes terminal);
5. open the Evidence tab, assert the verified bundle notice, content-addressed
   artifact names, and 64-hex hashes;
6. open the Report tab, then cross-check the same run through
   `GET /api/v1/runs/<run_id>/report?format=json`.

Two additional browser checks cover Tab → skip link → main focus, Escape closing
the navigation disclosure, and `prefers-reduced-motion: reduce` reducing
animation duration.

When Playwright is missing the module skips with:

```text
browser E2E needs Playwright: pip install -e '.[dev,e2e]' && playwright install chromium
```

When Playwright is installed but Chromium, or the driver itself, cannot start,
the fixture skips with the same install hint and the underlying error:

```text
browser E2E needs a launchable Playwright browser: pip install -e '.[dev,e2e]' && playwright install --with-deps chromium (browser could not start: Connection closed while reading from the driver)
```

A driver that cannot start is an unavailable browser, so it is a skip. Before
2026-12-10 it was an **error** (`libatomic.so.1` missing on the WSL host), which
made the nightly gate red for three tests that never ran (`t_f356483c`). These
skips are gaps and are listed in section 10.

The merge-authorising `local-ci` gate installs `".[dev,e2e]"`, so it executes
this arm instead of skipping it. Playwright and Chromium stay host prerequisites
(the two commands above): the gate never downloads them. A gate host without the
stack records the named skip in the gate log, which is a recorded gap rather than
a pass. If the arm starts skipping after a Playwright bump, the repair is
`playwright install --with-deps chromium` on the gate host — host state, never a
repo change.

---

## 5. Install matrix

Cheap contract check (no network, runs anywhere):

```bash
.venv/bin/python scripts/launch/install_matrix.py --check --json
```

Expensive install (fresh virtualenv, editable install, installed entry point):

```bash
bash scripts/launch/install_matrix.sh
```

The CI matrix is:

| OS | Python |
|---|---|
| Linux (ubuntu-latest) | 3.11, 3.12, 3.13 |
| macOS (macos-latest) | 3.11, 3.12, 3.13 |

For each cell the script:

- creates a clean virtualenv with that interpreter;
- installs the checkout (`pip install -e .`);
- runs `benchy --version`, `benchy dashboard --json`, and `benchy doctor --json`
  with a throwaway home and free port;
- runs `install.sh` in `BENCHY_INSTALL_DRY_RUN=1` mode and asserts it selected
  the checkout, printed the `benchy doctor`/`benchy up --open` hand-off, and
  wrote nothing.

`install.sh` prints `Platform: linux|wsl|macos`, `System Python: ...`, and the
interpreter the chosen install path will actually use, before doing any work.
That last line is a gate, not a caption: `uv` provisions its own 3.11+, while
the `pipx` and private-virtualenv paths refuse a host or pipx interpreter below
3.11 before cloning or installing anything. WSL is detected from the Microsoft
kernel marker in `/proc/version`.

### WSL

A genuine WSL kernel cannot be provisioned reliably on hosted CI runners. CI
runs the WSL contract on Linux:

```bash
BENCHY_PORT=0 BENCHY_HOME=$(mktemp -d) \
  bash scripts/launch/install_matrix.sh
python scripts/launch/install_matrix.py --check --platform wsl --json
```

The second command exercises the WSL branch and asserts the installer contains
the WSL detection and PATH fallback. A real WSL install is on the manual launch
checklist (section 7). This is recorded as a gap, not claimed as automated WSL
execution.

---

## 6. Upgrade/migration

```bash
.venv/bin/python -m pytest tests/launch/test_upgrade_v2_state.py -q
```

Fixture: `tests/fixtures/upgrade/v2.0.0/` — a real `benchy demo` home from
`evalops 2.0.0`, frozen as a portable SQLite dump plus its self-contained
evidence bundle. The test:

1. restores the dump into a fresh home and copies the bundle into the run dir;
2. opens it with the current `AppContext`;
3. asserts the run is `COMPLETED`, both trials are `VERDICT`/`PASS`/not
   excluded, and every evidence reference survives;
4. asserts the stored report still has the honest denominator (2/2, 0 excluded)
   and verifier repeats (2);
5. verifies the bundle offline with the current `EvidenceService`;
6. runs a new guided setup + run into the same home and confirms the old run and
   bundle remain intact;
7. runs `PRAGMA integrity_check` and asserts the current table set exists.

Refresh the fixture only when intentionally re-baselining:

```bash
.venv/bin/python scripts/launch/refresh_upgrade_fixture.py \
  --out tests/fixtures/upgrade/v2.0.0 --force
```

The generator records the package version, source commit, UTC timestamp, run
id, and demo score in the fixture README. Do not hand-edit the fixture.

---

## 7. Performance smoke

```bash
.venv/bin/python -m pytest tests/launch/test_performance_smoke.py -q
```

The test seeds **55 runs / 110 trials** (above the 50+ requirement) with the
deterministic fixture harness and simulated runtime, then measures the API calls
the console makes on first paint. Seven samples after two warmups; the gate uses
p95.

| Endpoint | Budget (p95) |
|---|---|
| `GET /` (dashboard HTML) | 300 ms |
| `GET /api/v1/runs?limit=50` | 1500 ms |
| `GET /api/v1/runs/<id>` | 600 ms |
| `GET /api/v1/runs/<id>/trials?limit=2000` | 700 ms |
| `GET /api/v1/stats` | 600 ms |
| `GET /api/v1/system/health` | 900 ms |

Budgets are generous for shared CI runners but would fail a pathological N+1 or
a full-table scan. The test prints the measured median/p95/max on success and on
failure. It also checks cursor pagination (`limit=25` + `next_cursor`) under the
same list budget.

This is a smoke, not a load test. Queue throughput and provider latency are out
of scope here.

---

## 8. Accessibility smoke

```bash
.venv/bin/python -m pytest tests/launch/test_accessibility_smoke.py -q
```

Static DOM/CSS assertions (no browser required) cover:

- **labels** — every rendered `input`/`select`/`textarea` has an explicit
  `aria-label`/`aria-labelledby` or a `<label for=...>`; no bare labels remain;
- **keyboard** — navigation is real links, controls are native buttons/inputs,
  no inline `onclick=`, a skip link is the first focusable element, `Escape`
  closes overlays, `/` never steals typing from a form field;
- **focus** — `:focus-visible` outlines exist for controls and links, route
  changes focus the main landmark, modals and setup steps focus the first useful
  control/heading, the drawer close button is named;
- **reduced motion** — the `prefers-reduced-motion: reduce` block zeroes
  animation/transition durations and disables smooth scrolling; programmatic
  scrolls are `behavior: "instant"`;
- **semantics/live regions** — `lang`, landmarks, `aria-live="polite"` toasts,
  dialog/tab roles, `aria-current="step"`, and text labels alongside colour.

The Playwright job repeats the keyboard/focus and reduced-motion checks in a
real browser.

Manual checklist before launch (not automated):

- screen-reader pass on the home, run, and evidence pages (NVDA or VoiceOver);
- 390 px and 1440 px layouts with keyboard only;
- 200% zoom and forced-colors mode;
- verify the run status is understandable without colour.

---

## 9. CI wiring

`.github/workflows/ci.yml` jobs:

| Job | Trigger | What it runs |
|---|---|---|
| `test` | master push/PR/nightly | full pytest suite on Python 3.11, 3.12, 3.13 |
| `docker` | master push/PR/nightly | real Docker integration suite |
| `browser-e2e` | master push/PR/nightly | Playwright + Chromium E2E |
| `install-matrix` | master push/PR/nightly | Linux/macOS × Python matrix |
| `install-wsl-parity` | master push/PR/nightly | WSL contract on Linux |
| `launch-gate` | master push/PR/nightly | upgrade, performance, accessibility, installer contracts |
| `security` | master push/PR/nightly | `uv lock --check`, offline `scripts/security_audit.py`, baseline auth/security/egress/dependency tests, live `pip-audit` |
| `release-artifacts` | master push/PR/nightly | wheel/sdist + checksums + SBOM, then clean wheel install and `benchy doctor` |
| `provider` | nightly | provider conformance; live Modal only with secrets |
| `agent-eval` | nightly | deterministic demo/agent path with the fake model |
| `harness-matrix` | nightly | real harness E2E matrix; every evidence bundle verified |

`push` is limited to `master`; every PR branch is covered once by
`pull_request`, so a head SHA never starts two identical suites in parallel.
A branch push with no open pull request therefore produces **no** CI run — open
the PR (or run `workflow_dispatch`) to get a suite before merging.
`workflow_dispatch` runs the full set, including the nightly-only jobs. The
trigger contract is pinned by `tests/launch/test_ci_contract.py`.

PR runs stay bounded by per-job timeouts. Docker and Playwright are heavier, but
they are the launch claims that previously had no automated gate.

---

## 10. Honest gaps

1. **Browser E2E is skippable on a gate host without the browser stack.** This
   host has had Playwright and Chromium since 2026-12-10 and `local-ci` installs
   `".[dev,e2e]"`, so the merge-authorising gate runs the arm. The residual gap is
   the host that lacks them: it records the named skip in the gate log while the
   `local-ci` success description does not count skips, so the log's pytest
   summary (e.g. `4 skipped`: the arm's three browser-driven tests plus the
   by-design live-Modal case) is where a skip is visible.
2. **WSL is a parity contract in CI, not a real WSL kernel.** A genuine WSL
   install remains a manual launch check.
3. **macOS is tested in CI, not in this workspace.** The local environment is
   WSL/Linux with Python 3.12 only; 3.11/3.13 cells run in CI.
4. **Performance is a smoke, not a load test.** It bounds dashboard/API latency
   on a seeded database; it does not model concurrent workers or provider
   latency.
5. **Accessibility automation is structural.** It catches missing labels, focus
   regressions, keyboard traps, and reduced-motion drift; it cannot replace a
   screen-reader/zoom pass.
6. **Docker integration needs a daemon.** The suite skips without one; CI fails
   the job if the daemon is missing because the job first asserts `docker
   version`.

---

## 11. Running the whole gate

```bash
# fast, no browser or Docker requirement
make launch-gate

# everything available on this host
make launch-gate-all

# individual gates
make test
make test-docker
make test-e2e
make install-matrix
make test-upgrade
make test-perf
make test-a11y
make release-build
```

---

## 12. Release artifacts

```bash
make release-build
# or
PYTHON=.venv/bin/python bash scripts/release/build_release.sh
```

This gate checks that `pyproject.toml`, `benchy.__version__`,
`evalops.__version__`, `uv.lock`, and the exported OpenAPI `info.version` agree;
builds `dist/evalops-<version>-py3-none-any.whl` and `.tar.gz` with `uv build`;
writes `SHA256SUMS`; generates the CycloneDX SBOM under
`docs/release/<version>/`; and installs the wheel into a throwaway virtualenv,
where it runs `benchy --version`, `benchy doctor`, and an import check from a
neutral directory (so the checkout cannot satisfy the import).

It never tags, signs, uploads, or publishes. Artifact publication and the
`v2.1.0` tag remain blocked on OSS-008/OSS-009.
