"""Local task format (JSON).

One file holds the *public* task definition. Gold data lives in a separate
file that must be installed into the secret store — it never travels with the
task. (Design doc §3 D7: the task record that moves around contains no answer
key.)
"""

from __future__ import annotations

import json
from pathlib import Path

from evalops.core.models import Task
from evalops.core.secretstore import SecretStore


def load_task_file(path: str | Path) -> Task:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if "task" in data and isinstance(data["task"], dict):
        data = data["task"]
    return Task.from_dict(data)


def save_task_file(path: str | Path, task: Task) -> str:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"task": task.to_dict()}, indent=2, sort_keys=True), encoding="utf-8")
    return str(p)


def load_gold_file(path: str | Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if "gold_patch" not in data or "gold_tests" not in data:
        raise ValueError(f"gold file must contain 'gold_patch' and 'gold_tests': {path}")
    if not isinstance(data["gold_tests"], dict):
        raise ValueError(f"'gold_tests' must be a path->content mapping: {path}")
    return {"gold_patch": data["gold_patch"], "gold_tests": data["gold_tests"]}


def save_gold_file(path: str | Path, *, gold_patch: str, gold_tests: dict[str, str]) -> str:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps({"gold_patch": gold_patch, "gold_tests": gold_tests}, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return str(p)


def install_gold(secrets: SecretStore, task_id: str, gold: dict) -> None:
    secrets.put_gold(task_id, gold_patch=gold["gold_patch"], gold_tests=gold["gold_tests"])
