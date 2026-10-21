"""Paired comparison of two runs.

evalops' public claim is "reproducible and statistically paired", never "ground
truth". This module implements the second half: given two runs over the same
tasks, pair them task-by-task and report wins/losses/ties **without letting an
unmeasured task silently become a loss**.

Rules:
- A task is `PASS` only if it was scored and every scored trial passed.
- A task is `FAIL` if it was scored and any scored trial failed.
- A task is `EXCLUDED` if it has trials but none were scored, or `MISSING` if
  the run never selected it. Both are *unpaired*: they are shown, counted, and
  kept out of the win/loss arithmetic.
- No significance claim is made at small n. With one trial per task the output
  says so explicitly.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

PASS = "PASS"
FAIL = "FAIL"
EXCLUDED = "EXCLUDED"
MISSING = "MISSING"

_UNPAIRED = {EXCLUDED, MISSING}


@dataclass
class TaskOutcome:
    task_id: str
    a: str
    b: str
    a_reason: str = ""
    b_reason: str = ""

    @property
    def paired(self) -> bool:
        return self.a not in _UNPAIRED and self.b not in _UNPAIRED

    @property
    def winner(self) -> str:
        if not self.paired:
            return "unpaired"
        if self.a == PASS and self.b != PASS:
            return "A"
        if self.b == PASS and self.a != PASS:
            return "B"
        return "tie"


@dataclass
class RunSide:
    run_id: str
    harness: str = "unknown"
    model: str = "unknown"
    bundle_ok: Optional[bool] = None
    cost_usd: float = 0.0
    tasks: dict[str, TaskOutcome] = field(default_factory=dict)


@dataclass
class Comparison:
    a: RunSide
    b: RunSide
    rows: list[TaskOutcome] = field(default_factory=list)

    @property
    def paired(self) -> list[TaskOutcome]:
        return [r for r in self.rows if r.paired]

    @property
    def unpaired(self) -> list[TaskOutcome]:
        return [r for r in self.rows if not r.paired]

    @property
    def wins(self) -> dict[str, int]:
        counts = {"A": 0, "B": 0, "tie": 0}
        for row in self.paired:
            counts[row.winner] += 1
        return counts


def load_run_side(run_dir: str | Path) -> RunSide:
    """Read the report a run already wrote; no re-computation, no Docker."""
    directory = Path(run_dir)
    report_path = directory / "report.json"
    if not report_path.exists():
        raise FileNotFoundError(f"no report.json in {directory} (is this a run directory?)")
    data = json.loads(report_path.read_text(encoding="utf-8"))

    config = _config_of(data)
    if not config:
        config = _config_from_events(directory)
    side = RunSide(
        run_id=data.get("run_id") or directory.name,
        harness=config.get("harness", "unknown"),
        model=config.get("model", "unknown"),
        bundle_ok=data.get("bundle_ok"),
        cost_usd=float((data.get("summary") or {}).get("cost_usd") or 0.0),
    )
    side.tasks = _task_statuses(data.get("results") or [])
    return side


def _config_of(data: dict[str, Any]) -> dict[str, Any]:
    """Runs written before `config` was added to report.json degrade to unknown."""
    config = data.get("config")
    return config if isinstance(config, dict) else {}


def _config_from_events(directory: Path) -> dict[str, Any]:
    """Older runs still carry their config in the event log's run.started."""
    events = directory / "events.jsonl"
    if not events.exists():
        return {}
    try:
        for line in events.read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            if entry.get("kind") == "run.started":
                config = (entry.get("data") or {}).get("config")
                return config if isinstance(config, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}
    return {}


def _task_statuses(results: list[dict[str, Any]]) -> dict[str, TaskOutcome]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for result in results:
        task_id = result.get("task_id")
        if task_id:
            grouped.setdefault(task_id, []).append(result)

    statuses: dict[str, TaskOutcome] = {}
    for task_id, trials in grouped.items():
        scored = [t for t in trials if not t.get("excluded")]
        if not scored:
            reason = next((t.get("exclude_reason") or "" for t in trials), "")
            statuses[task_id] = TaskOutcome(task_id, EXCLUDED, EXCLUDED, reason, reason)
        elif all(str(t.get("verdict")) == PASS for t in scored):
            statuses[task_id] = TaskOutcome(task_id, PASS, PASS)
        else:
            statuses[task_id] = TaskOutcome(task_id, FAIL, FAIL)
    return statuses


def compare_runs(a_dir: str | Path, b_dir: str | Path) -> Comparison:
    a = load_run_side(a_dir)
    b = load_run_side(b_dir)

    rows: list[TaskOutcome] = []
    for task_id in sorted(set(a.tasks) | set(b.tasks)):
        left = a.tasks.get(task_id)
        right = b.tasks.get(task_id)
        rows.append(
            TaskOutcome(
                task_id=task_id,
                a=left.a if left else MISSING,
                b=right.b if right else MISSING,
                a_reason=left.a_reason if left else "not selected in this run",
                b_reason=right.b_reason if right else "not selected in this run",
            )
        )
    return Comparison(a=a, b=b, rows=rows)


def render_markdown(comparison: Comparison) -> str:
    a, b = comparison.a, comparison.b
    wins = comparison.wins
    paired = comparison.paired
    lines = [
        "# Run comparison",
        "",
        f"- **A** `{a.run_id}` · {a.harness} · {a.model} · bundle "
        f"{'OK' if a.bundle_ok else 'FAILED' if a.bundle_ok is False else 'unknown'} · ${a.cost_usd:.4f}",
        f"- **B** `{b.run_id}` · {b.harness} · {b.model} · bundle "
        f"{'OK' if b.bundle_ok else 'FAILED' if b.bundle_ok is False else 'unknown'} · ${b.cost_usd:.4f}",
        "",
        "## Summary",
        "",
        f"paired tasks: **{len(paired)}** — A wins {wins['A']} · B wins {wins['B']} · ties {wins['tie']}",
    ]
    if comparison.unpaired:
        lines.append(f"unpaired (not evidence): {len(comparison.unpaired)} — excluded or not selected")
    if len(paired) <= 1:
        lines.append("")
        lines.append("> Paired n ≤ 1: this is a description, not a significance claim.")
    lines += ["", "## Per task", "", "| task | A | B | winner |", "|---|---|---|---|"]
    for row in comparison.rows:
        lines.append(f"| {row.task_id} | {row.a} | {row.b} | {row.winner} |")

    unpaired = comparison.unpaired
    if unpaired:
        lines += ["", "## Unpaired (shown, not counted)", ""]
        for row in unpaired:
            detail = []
            if row.a in _UNPAIRED:
                detail.append(f"A {row.a}" + (f": {row.a_reason}" if row.a_reason else ""))
            if row.b in _UNPAIRED:
                detail.append(f"B {row.b}" + (f": {row.b_reason}" if row.b_reason else ""))
            lines.append(f"- `{row.task_id}` — " + "; ".join(detail))
    return "\n".join(lines) + "\n"


def to_dict(comparison: Comparison) -> dict[str, Any]:
    wins = comparison.wins
    return {
        "a": {
            "run_id": comparison.a.run_id,
            "harness": comparison.a.harness,
            "model": comparison.a.model,
            "bundle_ok": comparison.a.bundle_ok,
            "cost_usd": comparison.a.cost_usd,
        },
        "b": {
            "run_id": comparison.b.run_id,
            "harness": comparison.b.harness,
            "model": comparison.b.model,
            "bundle_ok": comparison.b.bundle_ok,
            "cost_usd": comparison.b.cost_usd,
        },
        "paired": len(comparison.paired),
        "wins": wins,
        "tasks": [
            {"task_id": r.task_id, "a": r.a, "b": r.b, "winner": r.winner,
             "a_reason": r.a_reason, "b_reason": r.b_reason}
            for r in comparison.rows
        ],
    }
