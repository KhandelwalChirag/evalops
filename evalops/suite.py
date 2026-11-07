"""Suite manifests: one file that describes a whole benchmark run.

A suite is the unit a user actually wants: "these tasks, this model, this
endpoint, this budget, run them all and give me one auditable result". It
references tasks by path and never carries credentials — the key comes from the
environment (or a `.env` file) and is recorded only as a source label.

Task entries may be a plain path or an object:

    {"tasks": ["tasks/a.json", "/path/to/terminal-bench/tasks/b"]}

    {"tasks": [
        {"kind": "local", "path": "tasks/a.json", "gold": "golds/a.gold.json"},
        {"kind": "terminal-bench", "path": "/path/to/terminal-bench/tasks/b"}
    ]}

`kind` is inferred when omitted: a directory with a `task.toml` is
Terminal-Bench, a JSON file with a `task` object is a local task.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

LOCAL = "local"
TERMINAL_BENCH = "terminal-bench"


class SuiteError(ValueError):
    """A suite manifest that cannot be run as written."""


@dataclass
class SuiteTask:
    kind: str
    path: Path
    gold: Optional[Path] = None
    task_id: str = ""

    def describe(self) -> str:
        suffix = f" (gold: {self.gold})" if self.gold else ""
        return f"{self.kind}:{self.task_id}{suffix}"


@dataclass
class Suite:
    name: str
    tasks: list[SuiteTask] = field(default_factory=list)
    description: str = ""
    harness: str = "mini-swe-agent"
    model: str = "unknown"
    models: list[str] = field(default_factory=list)
    base_url: str = ""
    api_key_env: str = "OPENROUTER_API_KEY"
    trials_per_task: int = 1
    max_steps: int = 60
    budget_usd: float = 5.0
    max_workers: int = 1
    retries: int = 1
    timeout: int = 0
    gold_runs: int = 2
    provider: str = "docker"
    source: Optional[Path] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "tasks": [
                {
                    "kind": task.kind,
                    "path": str(task.path),
                    **({"gold": str(task.gold)} if task.gold else {}),
                }
                for task in self.tasks
            ],
            "harness": self.harness,
            "model": self.model,
            "models": list(self.models),
            "base_url": self.base_url,
            "api_key_env": self.api_key_env,
            "trials_per_task": self.trials_per_task,
            "max_steps": self.max_steps,
            "budget_usd": self.budget_usd,
            "max_workers": self.max_workers,
            "retries": self.retries,
            "timeout": self.timeout,
            "provider": self.provider,
        }


def _infer_kind(path: Path) -> str:
    if path.is_dir():
        if (path / "task.toml").exists():
            return TERMINAL_BENCH
        raise SuiteError(f"not a Terminal-Bench task directory (no task.toml): {path}")
    if path.suffix == ".json":
        return LOCAL
    raise SuiteError(f"cannot tell what kind of task this is: {path}")


def _peek_task_id(kind: str, path: Path) -> str:
    """Cheap task-id lookup so `suite validate` can name the tasks."""
    if kind == TERMINAL_BENCH:
        return path.name
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return path.stem
    task = data.get("task") if isinstance(data, dict) else None
    if isinstance(task, dict) and task.get("task_id"):
        return str(task["task_id"])
    if isinstance(data, dict) and data.get("task_id"):
        return str(data["task_id"])
    return path.stem


def _task_entry(entry: Any, base: Path) -> SuiteTask:
    if isinstance(entry, str):
        path = Path(entry)
        gold = None
        kind = None
    elif isinstance(entry, dict):
        raw_path = entry.get("path")
        if not raw_path:
            raise SuiteError(f"task entry needs a 'path': {entry!r}")
        path = Path(raw_path)
        gold = Path(entry["gold"]) if entry.get("gold") else None
        kind = entry.get("kind")
    else:
        raise SuiteError(f"unsupported task entry: {entry!r}")

    if not path.is_absolute():
        path = base / path
    if not path.exists():
        raise SuiteError(f"task path does not exist: {path}")
    if kind is None:
        kind = _infer_kind(path)
    if kind not in (LOCAL, TERMINAL_BENCH):
        raise SuiteError(f"unknown task kind {kind!r} (expected {LOCAL} or {TERMINAL_BENCH})")
    if gold is not None and not gold.is_absolute():
        gold = base / gold
    return SuiteTask(kind=kind, path=path, gold=gold, task_id=_peek_task_id(kind, path))


def load_suite(path: str | Path) -> Suite:
    """Parse and validate a suite manifest."""
    source = Path(path)
    if not source.is_file():
        raise SuiteError(f"no suite manifest at {source}")
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SuiteError(f"suite manifest is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SuiteError("suite manifest must be a JSON object")

    name = data.get("name") or source.stem
    entries = data.get("tasks")
    if not entries:
        raise SuiteError("suite manifest lists no tasks")
    if not isinstance(entries, list):
        raise SuiteError("'tasks' must be a list")

    base = source.parent.resolve()
    tasks = [_task_entry(entry, base) for entry in entries]

    suite = Suite(
        name=str(name),
        tasks=tasks,
        description=str(data.get("description") or ""),
        harness=str(data.get("harness") or "mini-swe-agent"),
        model=str(data.get("model") or "unknown"),
        models=[str(m) for m in (data.get("models") or []) if str(m).strip()],
        base_url=str(data.get("base_url") or ""),
        api_key_env=str(data.get("api_key_env") or "OPENROUTER_API_KEY"),
        trials_per_task=int(data.get("trials_per_task") or 1),
        max_steps=int(data.get("max_steps", 60)),
        budget_usd=float(data.get("budget_usd", 5.0)),
        max_workers=int(data.get("max_workers") or 1),
        retries=int(data.get("retries", 1)),
        timeout=int(data.get("timeout") or 0),
        gold_runs=int(data.get("gold_runs", 2)),
        provider=str(data.get("provider") or "docker"),
        source=source,
    )

    if suite.harness not in ("fake", "mini-swe-agent", "oracle"):
        raise SuiteError(f"unknown harness {suite.harness!r}")
    if suite.harness == "mini-swe-agent" and not suite.base_url:
        raise SuiteError("harness 'mini-swe-agent' needs 'base_url' (an OpenAI-compatible endpoint)")
    if suite.max_workers < 1:
        raise SuiteError("'max_workers' must be at least 1")
    if suite.trials_per_task < 1:
        raise SuiteError("'trials_per_task' must be at least 1")
    return suite


def init_suite_interactively(task_dir: Path, env_file: Path) -> Suite:
    """Build a suite manifest by picking Terminal-Bench tasks and models.

    Scans ``task_dir`` for Terminal-Bench task directories, lets the user
    select which ones to include, queries the provider catalog for models, and
    writes ``suite.json`` next to the tasks.
    """
    task_dir = task_dir.resolve()
    if not task_dir.is_dir():
        raise SuiteError(f"not a directory: {task_dir}")

    # --- discover tasks ------------------------------------------------------
    candidates: list[Path] = []
    for child in sorted(task_dir.iterdir()):
        if child.is_dir() and (child / "task.toml").exists():
            candidates.append(child)
    if not candidates:
        raise SuiteError(f"no Terminal-Bench task directories found in {task_dir}")

    print(f"\nFound {len(candidates)} Terminal-Bench task(s) in {task_dir}")
    selected: list[Path] = []
    for task_dir_entry in candidates:
        try:
            task, _gold = load_terminal_bench(task_dir_entry)
            label = f"{task.task_id} ({task.metadata.get('category') or '—'}, "
            label += f"{task.metadata.get('expert_time_estimate_hours') or '?'}h est.)"
        except Exception:
            label = task_dir_entry.name
        if _yes_no(f"Include {label}?", default=True):
            selected.append(task_dir_entry)
    if not selected:
        raise SuiteError("no tasks selected")

    # --- provider & models ---------------------------------------------------
    from evalops.models import PROVIDERS, agent_ready

    print("\nProviders:")
    names = sorted(PROVIDERS)
    for i, name in enumerate(names, 1):
        preset = PROVIDERS[name]
        print(f"  {i}) {preset['label']} ({name})")
    provider_name = _ask_number("Choose a provider", names)
    preset = PROVIDERS[provider_name]

    keys = load_dotenv_file(env_file)
    key = keys.get(preset["api_key_env"], "")
    base_url = _ask(f"{preset['label']} endpoint", preset["base_url"])
    catalog = fetch_catalog(base_url, key)
    if not catalog:
        print(f"  could not reach {base_url}; proceeding without model validation")
        models: list[str] = []
    else:
        ready = agent_ready(catalog)
        print(f"\n{len(ready)} agent-ready model(s) reachable:")
        for i, model in enumerate(ready, 1):
            tags = ",".join(t for t in model.tags if t != "chat")
            print(f"  {i}) {model.model_id}  ({tags or 'chat'})")
        choice = input(
            "Model numbers to include (comma-separated, or Enter for all): "
        ).strip()
        if choice:
            indices = [int(x.strip()) for x in choice.split(",") if x.strip().isdigit()]
            models = [ready[i - 1].model_id for i in indices if 1 <= i <= len(ready)]
        else:
            models = [m.model_id for m in ready]
        if not models:
            models = [""]  # user will fill in manually

    # --- write suite ---------------------------------------------------------
    suite_path = task_dir / "suite.json"
    suite = Suite(
        name=task_dir.name,
        description=f"Suite for tasks in {task_dir.name}",
        harness="mini-swe-agent",
        model=models[0] if models else "",
        models=models,
        base_url=base_url,
        api_key_env=preset["api_key_env"],
        trials_per_task=1,
        max_steps=60,
        max_workers=max(1, min(len(selected), int(host_capacity().cpus))),
        budget_usd=5.0,
        retries=1,
        timeout=900,
        gold_runs=2,
        provider="docker",
        source=suite_path,
    )
    tasks = []
    for path in selected:
        tasks.append({"kind": TERMINAL_BENCH, "path": str(path.relative_to(task_dir))})
    suite.tasks = [
        SuiteTask(kind=TERMINAL_BENCH, path=path.relative_to(task_dir), task_id=path.name)
        for path in selected
    ]
    suite_path.write_text(json.dumps(suite.to_dict(), indent=2), encoding="utf-8")
    print(f"\nWrote {suite_path}")
    print("  Review it, then: evalops suite validate suite.json && evalops suite run suite.json")
    return suite


def _yes_no(prompt: str, default: bool = True) -> bool:
    suffix = " [Y/n]" if default else " [y/N]"
    answer = input(f"{prompt}{suffix}: ").strip().lower()
    if answer == "":
        return default
    return answer in {"y", "yes"}

