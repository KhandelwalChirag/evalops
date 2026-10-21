"""Oracle adapter — VALIDATION ONLY.

Runs a benchmark's own gold solution inside the agent environment. This exists
to validate the pipeline (task health, artifact verification, evidence) without
requiring a model API key. It must never be used in a scored or published run:
it is not an agent under test.
"""

from __future__ import annotations

import time

from typing import Optional

from evalops.adapters.base import AdapterCapabilities, AgentResult, HarnessAdapter
from evalops.core.models import Task
from evalops.exec.base import Sandbox


class OracleAdapter(HarnessAdapter):
    name = "oracle"

    def __init__(
        self,
        gold_files: Optional[dict[str, str]] = None,
        gold_command: str = "",
        *,
        gold_by_task: Optional[dict[str, tuple[dict[str, str], str]]] = None,
    ):
        self.gold_files = dict(gold_files or {})
        self.gold_command = gold_command
        # A subset run scores more than one task through one adapter instance.
        self.gold_by_task = dict(gold_by_task or {})

    def _gold_for(self, task: Task) -> tuple[dict[str, str], str]:
        return self.gold_by_task.get(task.task_id, (self.gold_files, self.gold_command))

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            name=self.name,
            version="gold",
            resume_mode="none",
            needs_network=False,
        )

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
        started = time.time()
        gold_files, gold_command = self._gold_for(task)
        if not gold_command:
            return AgentResult(
                exit_code=2,
                duration_s=time.time() - started,
                stderr="oracle adapter: task has no gold solution command",
            )
        for path, content in gold_files.items():
            sandbox.put_text(path, content)
        result = sandbox.exec(gold_command, timeout=timeout)
        return AgentResult(
            exit_code=result.exit_code,
            duration_s=time.time() - started,
            stdout=result.stdout[-20000:],
            stderr=result.stderr[-20000:],
            timed_out=result.timed_out,
        )
