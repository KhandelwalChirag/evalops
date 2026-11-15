.PHONY: install test acceptance demo up verify lint clean audit

PY := .venv/bin/python
BENCHY := .venv/bin/benchy
PYTEST := .venv/bin/pytest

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

clean:
	rm -rf .pytest_cache **/__pycache__ runs site
