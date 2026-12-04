"""The harness-matrix greeting tasks must instruct, gold and score one contract.

Every harness cell runs the *same* artefact task, so the three surfaces have to
agree or the matrix measures instruction-reading instead of harness
integration:

* the instruction asks for exactly one line of file content;
* ``gold_files`` is that same content (at most one trailing newline);
* the verifier accepts the gold and rejects the over-acceptances the old
  ``$(cat)`` comparison had (any number of trailing newlines), plus the
  ``BENCHY_TASK_ID`` reference line that is harness metadata, never file
  content.

The ``BENCHY_TASK_ID`` line stays in the prompt because the deterministic
fixture model selects its action from the prompt text (``benchy/fake_model.py``)
and the entrypoint only passes ``{instruction}`` to the harness. It must be
marked as a task reference so a literal agent does not write it into the file.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_ROOT = REPO_ROOT / "benchy" / "fixtures" / "harness_matrix"
GREETING = "hello, benchy"
DIRECTIVE = f"Create a file named greeting.txt containing exactly: {GREETING}"
# The 14-byte artefact every harness file writer produces (gold + one newline).
# Quoted in docs/HARNESS-MATRIX.md; asserted here so the doc cannot drift.
FOURTEEN_BYTE_DIGEST = (
    "fa2fce952ba1c5a1f9765ab940cfc0684c9d0cded459c96a19fbb2d257b3d1c4"
)
FIXTURE_FILES = (
    "aider-git.json",
    "mini-no-git.json",
    "opencode-node.json",
)


def _load(name: str) -> dict:
    return json.loads((FIXTURE_ROOT / name).read_text(encoding="utf-8"))


@pytest.fixture(params=FIXTURE_FILES)
def task(request: pytest.FixtureRequest) -> dict:
    return _load(request.param)


def _verify(task: dict, workspace: Path) -> subprocess.CompletedProcess[str]:
    (workspace / "verify.sh").write_text(
        task["secrets"]["verifier_files"]["verify.sh"], encoding="utf-8"
    )
    return subprocess.run(
        ["sh", "verify.sh"],
        cwd=workspace,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _script_module():
    path = REPO_ROOT / "scripts" / "harness_matrix.py"
    spec = importlib.util.spec_from_file_location("harness_matrix_contract", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve annotations through sys.modules; register first.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# -- instruction <-> gold ----------------------------------------------------


def test_instruction_asks_only_for_the_greeting_line(task: dict) -> None:
    instruction = task["instruction"]
    lines = [line.strip() for line in instruction.splitlines() if line.strip()]
    assert lines[-1] == DIRECTIVE
    assert instruction.count("greeting.txt") == 1
    assert "do not write" in instruction.lower(), (
        "the BENCHY_TASK_ID line must say it is metadata, not file content"
    )
    marker_lines = [line for line in lines if "BENCHY_TASK_ID" in line]
    assert len(marker_lines) == 1, "exactly one task-reference line"
    assert marker_lines[0] != DIRECTIVE


def test_gold_is_the_content_the_instruction_names(task: dict) -> None:
    instruction = task["instruction"]
    stated = instruction.split("exactly:", 1)[1].strip()
    assert stated == GREETING
    gold = task["secrets"]["gold_files"]["greeting.txt"]
    assert gold.rstrip("\n") == stated
    assert gold.count("\n") <= 1, "gold must not carry extra blank lines"
    assert "\r" not in gold


# -- verifier ----------------------------------------------------------------


def _run(task: dict, tmp_path: Path, content: bytes | None) -> subprocess.CompletedProcess[str]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if content is not None:
        (workspace / "greeting.txt").write_bytes(content)
    return _verify(task, workspace)


def test_gold_passes(task: dict, tmp_path: Path) -> None:
    gold = task["secrets"]["gold_files"]["greeting.txt"].encode()
    result = _run(task, tmp_path, gold)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS" in result.stdout


def test_gold_plus_one_trailing_newline_passes(task: dict, tmp_path: Path) -> None:
    # Harness file writers (OpenCode's write tool, mini-swe-agent's printf) add
    # a trailing newline; the matrix must not turn that into a model failure.
    gold = task["secrets"]["gold_files"]["greeting.txt"].rstrip("\n").encode()
    result = _run(task, tmp_path, gold + b"\n")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"hello, benchy\nBENCHY_TASK_ID=write-greeting\n", id="marker-line"),
        pytest.param(b"hello, benchy\n\n", id="two-trailing-newlines"),
        pytest.param(b"hello, benchy\r\n", id="crlf"),
        pytest.param(b"hello, benchy ", id="trailing-space"),
        pytest.param(b"hello, benchy!", id="wrong-content"),
        pytest.param(b"", id="empty-file"),
    ],
)
def test_verifier_rejects_wrong_artifacts(
    task: dict, tmp_path: Path, content: bytes
) -> None:
    result = _run(task, tmp_path, content)
    assert result.returncode != 0, f"verifier accepted {content!r}"
    assert "FAIL" in result.stdout


def test_missing_file_fails(task: dict, tmp_path: Path) -> None:
    result = _run(task, tmp_path, None)
    assert result.returncode != 0
    assert "FAIL" in result.stdout


def test_documented_fourteen_byte_digest(task: dict) -> None:
    """docs/HARNESS-MATRIX.md quotes this digest; hold the doc to the fixture."""
    gold = task["secrets"]["gold_files"]["greeting.txt"].rstrip("\n").encode()
    digest = hashlib.sha256(gold + b"\n").hexdigest()
    assert digest == FOURTEEN_BYTE_DIGEST
    doc = (REPO_ROOT / "docs" / "HARNESS-MATRIX.md").read_text(encoding="utf-8")
    assert FOURTEEN_BYTE_DIGEST[:8] in doc, "the doc must quote the asserted digest"


# -- benchmark version -------------------------------------------------------


def test_matrix_registers_the_suite_version() -> None:
    """Task bytes changed in this contract fix, so the version must move too.

    ``register_local_suite`` derives the benchmark-version id from the suite
    path and version only, so an unchanged version would rewrite the previous
    ``bmkv_`` row in place instead of adding a new benchmark version.
    """
    module = _script_module()
    suite = json.loads((FIXTURE_ROOT / "suite.json").read_text(encoding="utf-8"))
    assert module.matrix_suite_version() == suite["version"]
    assert suite["version"] != "1.0.0"


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({}, id="missing-key"),
        pytest.param({"version": ""}, id="empty-string"),
        pytest.param({"version": "   "}, id="blank-string"),
        pytest.param({"version": " 1.1.0"}, id="leading-space"),
        pytest.param({"version": "1.1.0 "}, id="trailing-space"),
        pytest.param({"version": 1.1}, id="non-string"),
        pytest.param({"version": None}, id="null"),
    ],
)
def test_matrix_suite_version_refuses_a_missing_version(
    tmp_path: Path, payload: dict
) -> None:
    """No fallback: a default would rewrite the previous ``bmkv_`` row in place."""
    module = _script_module()
    path = tmp_path / "suite.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="version"):
        module.matrix_suite_version(path)


def test_matrix_suite_version_returns_the_declared_version(tmp_path: Path) -> None:
    module = _script_module()
    path = tmp_path / "suite.json"
    path.write_text(json.dumps({"version": "2.4.6"}), encoding="utf-8")
    assert module.matrix_suite_version(path) == "2.4.6"
