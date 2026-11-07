.PHONY: install test demo up verify lint clean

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

up:
	$(BENCHY) up

verify:
	@test -n "$(BUNDLE)" || (echo "usage: make verify BUNDLE=path/to/bundle" && exit 2)
	$(BENCHY) verify "$(BUNDLE)"

lint:
	$(PY) -m compileall -q benchy

clean:
	rm -rf .pytest_cache **/__pycache__ runs site
