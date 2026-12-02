.PHONY: install test acceptance demo up verify lint clean audit audit-live security-test \
	launch-gate launch-gate-all test-docker test-e2e test-upgrade test-perf \
	test-a11y test-install-matrix install-matrix harness-matrix harness-matrix-plan \
	release-build

# `PY` is overridable so a tree without its own virtualenv (a `git worktree`
# checkout) can borrow the main one and still test its own code:
#   make launch-gate PY=/mnt/c/Users/hkhan/evalops/.venv/bin/python
PY ?= .venv/bin/python
BENCHY ?= $(dir $(PY))benchy
# `$(PY) -m pytest`, never the `.venv/bin/pytest` console script: the console
# script leaves the editable-install finder in charge, so from a worktree
# `benchy` resolves to the MAIN repo and a green run can describe the wrong
# tree (proved: probe test imported /mnt/c/Users/hkhan/evalops/benchy under the
# console script, the worktree copy under `-m pytest`). `-m pytest` puts the
# cwd -- the tree under test -- first on sys.path.
PYTEST := $(PY) -m pytest

install:
	uv venv --python 3.12
	uv pip install --python $(PY) -e ".[dev]"

test:
	$(PYTEST) -q

acceptance:
	$(PYTEST) tests/benchy -q

demo:
	$(BENCHY) demo

audit:
	$(PY) scripts/security_audit.py

audit-live:
	$(PY) scripts/security_audit.py --live

security-test:
	$(PYTEST) tests/benchy/test_benchy_auth.py tests/benchy/test_benchy_security.py \
		tests/benchy/test_benchy_egress.py tests/benchy/test_benchy_dependencies.py -q

up:
	$(BENCHY) up

verify:
	@test -n "$(BUNDLE)" || (echo "usage: make verify BUNDLE=path/to/bundle" && exit 2)
	$(BENCHY) verify "$(BUNDLE)"

lint:
	$(PY) -m compileall -q benchy

# --- launch test gate (OSS-012) -------------------------------------------
# Fast gates: no browser and no Docker daemon required.
launch-gate:
		$(PYTEST) tests/launch/test_install_matrix.py \
		tests/launch/test_ci_contract.py \
		tests/launch/test_upgrade_v2_state.py \
		tests/launch/test_performance_smoke.py \
		tests/launch/test_accessibility_smoke.py -q

# Everything available on this host. Browser and Docker tests skip with a
# printed reason when their prerequisite is missing.
launch-gate-all: launch-gate test-docker test-e2e

test-install-matrix install-matrix:
	$(PY) scripts/launch/install_matrix.py --check --json

test-docker:
	$(PYTEST) tests/test_docker_integration.py -q

# Real harness E2E matrix (Docker + network required for the derived images).
# Cells that cannot run print an explicit skip reason; --require-pass prevents
# an all-skipped matrix from looking green.
BENCHY_MATRIX_HOME ?= $(HOME)/.benchy/harness-matrix
harness-matrix:
	$(PY) scripts/harness_matrix.py run --json --require-pass \
		--home "$(BENCHY_MATRIX_HOME)" --output "$(BENCHY_MATRIX_HOME)/matrix-result.json"

harness-matrix-plan:
	$(PY) scripts/harness_matrix.py plan --json --home "$(BENCHY_MATRIX_HOME)"

test-e2e:
	$(PYTEST) tests/launch/test_browser_e2e.py -q -rs

test-upgrade:
	$(PYTEST) tests/launch/test_upgrade_v2_state.py -q

test-perf:
	$(PYTEST) tests/launch/test_performance_smoke.py -q -s

test-a11y:
	$(PYTEST) tests/launch/test_accessibility_smoke.py -q

# Build wheel/sdist, checksums, and the offline SBOM, then install the wheel in
# a throwaway virtualenv. Never tags, signs, uploads, or publishes.
release-build:
	PYTHON=$(PY) bash scripts/release/build_release.sh

clean:
	rm -rf .pytest_cache **/__pycache__ runs site
