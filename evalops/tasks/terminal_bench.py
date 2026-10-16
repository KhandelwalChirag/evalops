"""Terminal-Bench task loader — SCAFFOLD (Phase 1.5).

This is deliberately incomplete and honest about it. Mapping Terminal-Bench /
Harbor task directories to evalops recipes requires the Harbor format in front
of you (design doc §7 D0: the spike starts by reading one task end to end and
writing down every undocumented step).

Today this loader:
- reads `instruction.md` or the `instruction` key from `task.yaml` (PyYAML)
- takes the test command from `task.yaml` / `tests` if present
- refuses loudly rather than guessing at container/compose wiring

Install the optional parser with `uv pip install pyyaml` when you're ready to
do the real mapping work.
"""

from __future__ import annotations

import json
from pathlib import Path

from evalops.core.models import Task


def load_terminal_bench_task(task_dir: str | Path) -> Task:
    directory = Path(task_dir)
    if not directory.is_dir():
        raise NotADirectoryError(f"not a task directory: {directory}")

    try:
        import yaml  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Terminal-Bench loading needs PyYAML: `uv pip install pyyaml`. "
            "This loader is a scaffold — see the module docstring for the plan."
        ) from exc

    task_yaml = directory / "task.yaml"
    metadata: dict = {}
    instruction = ""
    test_command = "python -m pytest -q"

    if task_yaml.exists():
        metadata = yaml.safe_load(task_yaml.read_text(encoding="utf-8")) or {}
        instruction = str(metadata.get("instruction", "") or "")
        if not instruction and (directory / "instruction.md").exists():
            instruction = (directory / "instruction.md").read_text(encoding="utf-8")
        test_command = str(metadata.get("test_command") or metadata.get("tests") or test_command)
    elif (directory / "instruction.md").exists():
        instruction = (directory / "instruction.md").read_text(encoding="utf-8")

    if not instruction.strip():
        raise ValueError(f"no instruction found in {directory}")

    return Task(
        task_id=directory.name,
        benchmark="terminal-bench",
        version=str(metadata.get("version", "unknown")),
        instruction=instruction,
        base_image=str(metadata.get("base_image", "python:3.11-slim")),
        setup=list(metadata.get("setup", []) or []),
        test_command=test_command,
        workdir=str(metadata.get("workdir", "/workspace")),
        files={},
        network=bool(metadata.get("network", False)),
        timeout_seconds=int(metadata.get("timeout_seconds", 900)),
        metadata={
            "source": "terminal-bench-scaffold",
            "task_dir": str(directory),
            "raw_keys": sorted(metadata.keys()),
        },
    )
