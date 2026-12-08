"""The test tree must never shadow the product package.

``tests/benchy/`` is a plain directory (no ``__init__.py``) named exactly like
the package under test. Under pytest's prepend import mode the tests directory
goes on ``sys.path`` *ahead* of the installed distribution, so ``import benchy``
resolved to ``tests/benchy`` — an empty namespace package — whenever no earlier
step had imported the real package. That is why
``tests/test_docker_integration.py`` failed in CI with::

    ImportError: cannot import name 'SCHEMA_VERSION' from 'benchy'
    (unknown location)

while the same tests passed on a host whose cwd was on ``sys.path``.
"""

from __future__ import annotations

from pathlib import Path


def test_benchy_resolves_to_the_product_package_not_the_test_tree() -> None:
    import benchy

    assert benchy.__file__ is not None, (
        "benchy resolved to a namespace package; something on sys.path shadows "
        f"the product package (__path__={list(benchy.__path__)})"
    )
    resolved = Path(benchy.__file__).resolve()
    assert "tests" not in resolved.parts, resolved
    assert resolved.name == "__init__.py", resolved
    assert benchy.SCHEMA_VERSION == 1


def test_benchy_domain_imports_through_the_package_root() -> None:
    from benchy.domain import SandboxGroupRecord

    assert SandboxGroupRecord.__module__ == "benchy.domain"
