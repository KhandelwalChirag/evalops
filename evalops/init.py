"""Guided onboarding: one command to go from nothing to a validated run.

`evalops init` checks the environment, stores API keys, validates that a
provider actually serves models, scaffolds an example suite, and runs a first
health gate — printing the exact next command at the end. Everything is
optional and idempotent: run it again to change keys or add another provider.
"""

from __future__ import annotations

import getpass
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from evalops.core.env import candidate_env_files, load_dotenv_file, mask, resolve_secret, set_secret
from evalops.core.resources import host_capacity
from evalops.exec.base import ExecutionProvider
from evalops.exec.fake import FakeProvider
from evalops.exec.local_docker import DockerProvider
from evalops.models import fetch_catalog, provider_preset
from evalops.suite import TERMINAL_BENCH, LOCAL, SuiteError, load_suite
from evalops.tasks.terminal_bench import load_terminal_bench


def _header(text: str) -> None:
    print(f"\n{text}")
    print("=" * min(len(text), 78))


def _step(n: int, text: str) -> None:
    print(f"\n[{n}] {text}")


def _check_command(name: str) -> tuple[bool, str]:
    path = shutil.which(name)
    if path is None:
        return False, "not on PATH"
    try:
        result = subprocess.run(
            [name, "--version"], capture_output=True, text=True, timeout=15
        )
        version = (result.stdout or result.stderr or "").strip().splitlines()[0]
        return True, f"{path} — {version}"
    except Exception:
        return True, path


def _check_docker() -> tuple[bool, str]:
    ok, info = _check_command("docker")
    if not ok:
        return False, "Docker not installed"
    try:
        result = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            return True, "installed, but the daemon is not reachable (start Docker Desktop)"
        return True, f"daemon {result.stdout.strip()}"
    except Exception as exc:
        return True, f"installed, but daemon check failed ({exc})"


def _check_uv() -> tuple[bool, str]:
    return _check_command("uv")


def _ask(prompt: str, default: Optional[str] = None) -> str:
    suffix = f" [{default}]" if default else ""
    answer = input(f"{prompt}{suffix}: ").strip()
    return answer or default or ""


def _ask_number(prompt: str, choices: list[str]) -> str:
    while True:
        answer = input(f"{prompt} (1-{len(choices)}): ").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(choices):
            return choices[int(answer) - 1]
        print("  pick a number from the list")


def _yes_no(prompt: str, default: bool = True) -> bool:
    suffix = " [Y/n]" if default else " [y/N]"
    answer = input(f"{prompt}{suffix}: ").strip().lower()
    if answer == "":
        return default
    return answer in {"y", "yes"}


def _masked(value: str) -> str:
    return value[:4] + "…" + value[-2:] + f" ({len(value)} chars)"


def _load_keys(env_file: Path) -> dict[str, str]:
    return load_dotenv_file(env_file)


def _store_key(env_file: Path, name: str) -> None:
    value = getpass.getpass(f"{name} (input hidden): ").strip()
    if not value:
        print("  empty — skipped")
        return
    set_secret(name, value, env_file)
    print(f"  stored {name} in {env_file}  ({mask(value)})")


def _validate_provider(name: str, env_file: Path) -> Optional[list]:
    preset = provider_preset(name)
    keys = _load_keys(env_file)
    key = keys.get(preset["api_key_env"], "")
    base_url = _ask(f"{preset['label']} endpoint", preset["base_url"])
    catalog = fetch_catalog(base_url, key)
    if not catalog:
        print(f"  could not reach {base_url} (credential: {'present' if key else 'missing'})")
        return None
    ready = [m for m in catalog if m.agent_ready]
    print(f"  {len(ready)} agent-ready model(s) reachable")
    for model in ready[:8]:
        tags = ",".join(t for t in model.tags if t != "chat")
        print(f"    - {model.model_id}  ({tags or 'chat'})")
    if len(ready) > 8:
        print(f"    …and {len(ready) - 8} more")
    return ready


def _create_example_suite(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    tasks_dir = directory / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)

    task_path = tasks_dir / "write-hello.json"
    task_path.write_text(
        json.dumps(
            {
                "task": {
                    "task_id": "write-hello",
                    "benchmark": "local",
                    "instruction": "Create a file named solution.txt containing exactly the word hello.",
                    "base_image": "python:3.11",
                    "setup": ["pip install --quiet pytest"],
                    "test_command": "python -m pytest -q",
                    "workdir": "/workspace",
                    "files": {
                        "test_solution.py": "def test_solution():\n    assert open('solution.txt').read().strip() == 'hello'\n"
                    },
                    "network": True,
                    "timeout_seconds": 600,
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    gold_path = tasks_dir / "write-hello.gold.json"
    gold_path.write_text(
        json.dumps(
            {
                "task_id": "write-hello",
                "gold_patch": '{"changes": {"solution.txt": "hello"}, "format": "fsdiff/1"}',
                "gold_tests": {
                    "test_solution.py": "def test_solution():\n    assert open('solution.txt').read().strip() == 'hello'\n"
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    suite_path = directory / "suite.json"
    suite_path.write_text(
        json.dumps(
            {
                "name": "example",
                "description": "One command, one task — validates your setup end to end.",
                "harness": "fake",
                "provider": "docker",
                "max_workers": 1,
                "gold_runs": 1,
                "budget_usd": 1.0,
                "tasks": [
                    {"kind": "local", "path": "tasks/write-hello.json", "gold": "tasks/write-hello.gold.json"}
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return suite_path


def cmd_init(args) -> int:
    env_file = Path(args.env_file or ".env").resolve()
    _header("evalops init — guided setup")
    print(f"Working directory: {Path.cwd()}")
    print(f"Secret file: {env_file}")

    # --- 1: environment ------------------------------------------------------
    _step(1, "Environment check")
    python_ok, python_info = _check_command("python3") or _check_command("python")
    uv_ok, uv_info = _check_uv()
    docker_ok, docker_info = _check_docker()
    for label, ok, info in (("Python", python_ok, python_info), ("uv", uv_ok, uv_info), ("Docker", docker_ok, docker_info)):
        mark = "✓" if ok else "✗"
        print(f"  {mark} {label}: {info}")

    if not python_ok:
        print("  Python is required. Install it and re-run init.")
        return 2
    if not uv_ok:
        print("  uv is strongly recommended (faster installs). Get it: https://astral.sh/uv")

    # --- 2: install ----------------------------------------------------------
    _step(2, "Install evalops")
    if _yes_no("Install evalops into the current environment?", default=True):
        try:
            result = subprocess.run(
                ["uv", "pip", "install", "-e", ".[dev]"], capture_output=True, text=True, timeout=600
            )
            if result.returncode != 0:
                print(f"  install failed:\n{result.stderr[-1500:]}")
                return 2
            print("  installed evalops (editable)")
        except Exception as exc:
            print(f"  install failed: {exc}")
            return 2

    # --- 3: keys -------------------------------------------------------------
    _step(3, "API keys (stored in .env, never in a report or bundle)")
    env_file.parent.mkdir(parents=True, exist_ok=True)
    for name in ("OPENROUTER_API_KEY", "NVIDIA_NIM_API_KEY"):
        current = load_dotenv_file(env_file).get(name, "")
        if current:
            print(f"  {name}: already set ({mask(current)}) — leave blank to keep")
        _store_key(env_file, name)

    # --- 4: providers --------------------------------------------------------
    _step(4, "Provider check")
    ready_openrouter = _validate_provider("openrouter", env_file)
    ready_nim = _validate_provider("nvidia-nim", env_file)

    # --- 5: example suite ----------------------------------------------------
    _step(5, "Example suite")
    suite_path = _create_example_suite(Path.cwd())
    print(f"  created {suite_path}")

    # --- 6: health gate ------------------------------------------------------
    _step(6, "First health gate")
    if _yes_no("Run the example task's health gate now?", default=True):
        try:
            task, gold = load_terminal_bench(Path.cwd() / "tasks" / "write-hello")
        except FileNotFoundError:
            task, gold = None, None
        if task is None:
            print("  (example task is local-JSON; health gates apply to Terminal-Bench tasks)")
        else:
            secrets_dir = Path.cwd() / ".evalops" / "secrets"
            from evalops.core.secretstore import SecretStore
            secrets = SecretStore(secrets_dir)
            secrets.put_gold_script(task.task_id, files=gold["gold_files"], command=gold["gold_command"])
            from evalops.orchestrator.artifact_verify import agent_recipe_for
            from evalops.health.gates import run_task_health
            provider = DockerProvider() if docker_ok else FakeProvider()
            recipe = agent_recipe_for(task, adapter="oracle")
            report = run_task_health(provider, task, recipe, secrets, gold_runs=1)
            print(report.render())
            ok = report.ok
        if docker_ok and task is not None and not ok:
            print("  health gate failed — fix the task before running agents")

    # --- 7: next steps -------------------------------------------------------
    _header("You're set up")
    print("\nNext commands:")
    print("  evalops suite validate suite.json")
    print("  evalops suite run suite.json")
    print("  evalops site          # build the dashboard + landing page")
    print("  evalops models list --provider nvidia-nim --probe")
    return 0
