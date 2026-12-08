"""How the runner must resolve the product package.

The hosted `docker` job runs ``uv run pytest tests/test_docker_integration.py``,
which is the pytest *console script*: ``sys.path[0]`` is the venv's ``bin/``, so
the project root is NOT on ``sys.path``. pytest's prepend import mode then adds
only the test file's basedir (``tests/``) — and ``tests/benchy/`` is a directory
without ``__init__.py``, i.e. an importable PEP 420 *namespace* package.

``import benchy`` therefore resolved to the test tree, and
``from benchy import SCHEMA_VERSION`` in ``benchy/domain.py`` failed with
``ImportError: cannot import name 'SCHEMA_VERSION' from 'benchy' (unknown
location)`` (hosted run 48019653368). Under ``python -m pytest`` the cwd masks
the defect, and with no explicit path argument (``pytest -q``) pytest inserts the
invocation directory, so only the ``pytest <file>`` form was red.

The fix is configuration, not accident: the project root is on ``sys.path`` for
every pytest invocation. This test runs the console script against a probe in a
disposable tree that reproduces the layout (``tests/`` on the path, an
``__init__.py``-less ``tests/benchy`` shadowing the real package).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def test_console_script_pytest_resolves_the_real_benchy_package(tmp_path):
    root = Path(__file__).resolve().parents[1]
    assert (root / "benchy" / "__init__.py").is_file()

    tests_dir = tmp_path / "tests"
    probe = tests_dir / "test_probe.py"
    probe.parent.mkdir()
    # The shadow: a top-level-importable directory named like the product
    # package with no __init__.py, exactly like tests/benchy.
    (tests_dir / "benchy").mkdir()
    probe.write_text(
        "import benchy\n"
        "\n"
        "def test_real_package():\n"
        "    assert benchy.__file__ is not None, 'benchy resolved as a namespace package'\n"
        "    assert benchy.SCHEMA_VERSION == 1\n",
        encoding="utf-8",
    )

    console_script = Path(sys.executable).with_name("pytest")
    assert console_script.is_file(), f"no pytest console script next to {sys.executable}"
    proc = subprocess.run(
        [
            str(console_script),
            str(probe),
            "-q",
            "-p",
            "no:cacheprovider",
            "-c",
            str(root / "pyproject.toml"),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
