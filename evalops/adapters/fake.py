"""Fake adapter — scripted shell commands per task, for pipeline tests.

Scripts are exactly what they look like: a list of shell commands executed in
the sandbox. A "successful" script writes the expected solution; a "tampering"
script also mutates test files. The adapter never grades — that is the
verifier's job, in an isolated sandbox.
"""

from __future__ import annotations

import time
from typing import Optional

from evalops.adapters.base import AdapterCapabilities, AgentResult, HarnessAdapter
from evalops.core.models import Task
from evalops.exec.base import Sandbox


class FakeAdapter(HarnessAdapter):
    name = "fake"

    def __init__(
        self,
        scripts: Optional[dict[str, list[str]]] = None,
        default_script: Optional[list[str]] = None,
        fail_tasks: Optional[set[str]] = None,
        flaky: Optional[dict[str, int]] = None,
    ):
        self.scripts = dict(scripts or {})
        self.default_script = list(default_script) if default_script is not None else None
        self.fail_tasks = set(fail_tasks or set())
        self.flaky = dict(flaky or {})
        self._flaky_remaining = dict(self.flaky)
        self.calls: list[str] = []

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(name=self.name, version="0", resume_mode="none")

    def install(self, sandbox: Sandbox) -> None:
        return None

    def run(
        self,
        sandbox: Sandbox,
        task: Task,
        *,
        model: str,
        model_base_url: str,
        api_key: str = "",
        timeout: int = 900,
    ) -> AgentResult:
        self.calls.append(task.task_id)
        started = time.time()
        if self._flaky_remaining.get(task.task_id, 0) > 0:
            self._flaky_remaining[task.task_id] -= 1
            return AgentResult(
                exit_code=1,
                duration_s=time.time() - started,
                stderr="connection refused: model endpoint unavailable (scripted flake)",
            )
        script = self.scripts.get(task.task_id, self.default_script)
        if task.task_id in self.fail_tasks:
            return AgentResult(exit_code=1, duration_s=time.time() - started, stderr="scripted harness failure")
        if script is None:
            return AgentResult(
                exit_code=2,
                duration_s=time.time() - started,
                stderr=f"fake adapter: no script for task {task.task_id!r}",
            )
        for step in script:
            result = sandbox.exec(step, timeout=timeout)
            if not result.ok:
                return AgentResult(
                    exit_code=result.exit_code,
                    duration_s=time.time() - started,
                    stdout=result.stdout,
                    stderr=f"script step failed: {step}\n{result.stderr}",
                    timed_out=result.timed_out,
                )
        return AgentResult(exit_code=0, duration_s=time.time() - started, stdout="ok")
