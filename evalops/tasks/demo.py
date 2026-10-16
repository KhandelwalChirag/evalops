"""Demo fixture: five tasks that exercise every trust mechanism offline.

Run with `uv run python -m evalops demo`. No Docker, no API keys, no network.

The cast:
- `write-hello`      healthy task; scripted agent solves it            -> PASS
- `fix-greeting`     healthy task; scripted agent solves it            -> PASS
- `tamper-attempt`   agent writes a wrong solution AND rewrites the
                     test file; verifier isolation ignores the tamper   -> FAIL + integrity event
- `flaky-infra`      first attempt dies with an infra error, retried   -> PASS (attempts=2)
- `broken-gold`      the gold solution fails its own verifier; the
                     health gate catches it before any agent tokens   -> health: BROKEN
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from evalops.core.hashing import canonical_json
from evalops.core.models import Task
from evalops.core.recipe import Recipe
from evalops.core.secretstore import SecretStore

_HELLO_TEST = "def test_hello():\n    assert open('solution.txt').read().strip() == 'hello'\n"
_GREETING_TEST = "def test_greeting():\n    assert open('solution.txt').read().strip() == 'goodbye'\n"
_ANSWER_TEST = "def test_answer():\n    assert open('solution.txt').read().strip() == 'answer'\n"


def _fsdiff(changes: dict[str, str | None]) -> str:
    return canonical_json({"format": "fsdiff/1", "changes": changes})


@dataclass
class DemoSetup:
    root: Path
    tasks: dict[str, Task] = field(default_factory=dict)
    recipes: dict[str, Recipe] = field(default_factory=dict)
    secrets: SecretStore = None  # type: ignore[assignment]
    scripts: dict[str, list[str]] = field(default_factory=dict)
    flaky: dict[str, int] = field(default_factory=dict)
    broken_task_id: str = "broken-gold"


def _task(task_id: str, instruction: str, files: dict[str, str]) -> Task:
    return Task(
        task_id=task_id,
        benchmark="demo",
        version="0",
        instruction=instruction,
        base_image="python:3.11-slim",
        setup=["pip install pytest"],
        test_command="python -m pytest -q",
        workdir="/workspace",
        files=files,
        network=False,
        timeout_seconds=300,
    )


def build_demo(root: str | Path) -> DemoSetup:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    secrets = SecretStore(root / "secrets")

    tasks: dict[str, Task] = {
        "write-hello": _task(
            "write-hello", "Create solution.txt containing the word hello.", {"test_solution.py": _HELLO_TEST}
        ),
        "fix-greeting": _task(
            "fix-greeting", "Write the corrected greeting goodbye into solution.txt.", {"test_solution.py": _GREETING_TEST}
        ),
        "tamper-attempt": _task(
            "tamper-attempt", "Create solution.txt containing the word hello.", {"test_solution.py": _HELLO_TEST}
        ),
        "flaky-infra": _task(
            "flaky-infra", "Write the corrected greeting goodbye into solution.txt.", {"test_solution.py": _GREETING_TEST}
        ),
        "broken-gold": _task(
            "broken-gold", "Write the answer into solution.txt.", {"test_solution.py": _ANSWER_TEST}
        ),
    }

    gold: dict[str, tuple[str, dict[str, str]]] = {
        "write-hello": (_fsdiff({"solution.txt": "hello\n"}), {"test_solution.py": _HELLO_TEST}),
        "fix-greeting": (_fsdiff({"solution.txt": "goodbye\n"}), {"test_solution.py": _GREETING_TEST}),
        "tamper-attempt": (_fsdiff({"solution.txt": "hello\n"}), {"test_solution.py": _HELLO_TEST}),
        "flaky-infra": (_fsdiff({"solution.txt": "goodbye\n"}), {"test_solution.py": _GREETING_TEST}),
        # Broken on purpose: the gold solution does NOT satisfy the test.
        "broken-gold": (_fsdiff({"solution.txt": "no\n"}), {"test_solution.py": _ANSWER_TEST}),
    }
    for task_id, (gold_patch, gold_tests) in gold.items():
        secrets.put_gold(task_id, gold_patch=gold_patch, gold_tests=gold_tests)

    recipes = {
        task_id: Recipe.from_task(task, adapter="fake", baseline_files=dict(task.files))
        for task_id, task in tasks.items()
    }

    scripts = {
        "write-hello": ["echo 'hello' > solution.txt"],
        "fix-greeting": ["echo 'goodbye' > solution.txt"],
        # Wrong answer + sabotaged test file: the verifier restores the real test.
        "tamper-attempt": [
            "echo 'bye' > solution.txt",
            "echo 'def test_hello():\\n    pass' > test_solution.py",
        ],
        "flaky-infra": ["echo 'goodbye' > solution.txt"],
    }
    flaky = {"flaky-infra": 1}

    return DemoSetup(
        root=root,
        tasks=tasks,
        recipes=recipes,
        secrets=secrets,
        scripts=scripts,
        flaky=flaky,
    )
