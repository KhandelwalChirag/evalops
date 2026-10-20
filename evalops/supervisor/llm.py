"""LLM supervisor — proposal-only diagnosis (Phase 4).

The deterministic sentinel owns safety (budget kills, quarantine). This agent
adds *diagnosis*: given a compact heartbeat digest, it may propose only actions
that cannot mutate the measurement:

- ESCALATE            (surface a diagnosis to a human)
- PROPOSE_RECIPE_PATCH (a suggestion; never auto-applied)

Any other action type is dropped. If the model is unavailable, returns 500, or
emits malformed output, `propose()` returns [] — the run continues under the
deterministic sentinel. The LLM is never in the safety path.

Transport: any OpenAI-compatible `/chat/completions` endpoint (stdlib urllib,
no SDK dependency).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass

from evalops.supervisor.actions import Action, ActionType, validate
from evalops.supervisor.digest import HeartbeatDigest

PROPOSAL_TYPES = frozenset({ActionType.ESCALATE, ActionType.PROPOSE_RECIPE_PATCH})

_SYSTEM_PROMPT = """You supervise a benchmark run for coding-agent evaluation.
You receive a compact heartbeat digest. You may propose ONLY these actions:
- ESCALATE: flag a diagnosis for a human (reason required)
- PROPOSE_RECIPE_PATCH: suggest an environment-recipe repair (reason required)

You must never propose modifying tasks, tests, verifiers, or scoring, and never
propose retrying a trial until it passes. A task that passes only after a
semantic change is invalid, not fixed.

Respond with strict JSON:
{"actions": [{"action": "ESCALATE" | "PROPOSE_RECIPE_PATCH", "reason": "...", "task_id": "..."}]}
Return {"actions": []} if nothing is anomalous."""


@dataclass
class LlmSupervisorConfig:
    base_url: str
    model: str
    api_key: str = ""
    timeout_s: float = 60.0
    max_proposals: int = 3


class LlmSupervisor:
    name = "llm-supervisor"

    def __init__(self, config: LlmSupervisorConfig):
        self.config = config
        self.last_error = ""

    def _endpoint(self) -> str:
        base = self.config.base_url.rstrip("/")
        return base + "/chat/completions" if base.endswith("/v1") else base + "/v1/chat/completions"

    def propose(self, digest: HeartbeatDigest) -> list[Action]:
        """Return validated proposals. Never raises."""
        try:
            payload = {
                "model": self.config.model,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": digest.render()},
                ],
            }
            request = urllib.request.Request(
                self._endpoint(),
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            if self.config.api_key:
                request.add_header("Authorization", f"Bearer {self.config.api_key}")
            with urllib.request.urlopen(request, timeout=self.config.timeout_s) as response:
                body = json.loads(response.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"]
            data = json.loads(content)
            raw_actions = data.get("actions", [])
            if not isinstance(raw_actions, list):
                raise ValueError("actions must be a list")
        except (urllib.error.URLError, urllib.error.HTTPError, KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"[:300]
            return []

        proposals: list[Action] = []
        for item in raw_actions:
            if not isinstance(item, dict):
                continue
            try:
                action_type = ActionType(str(item.get("action", "")))
            except ValueError:
                continue
            if action_type not in PROPOSAL_TYPES:
                continue  # forbidden verb: structurally dropped
            reason = str(item.get("reason", "")).strip()
            if not reason:
                continue
            action = Action(
                type=action_type,
                reason=reason[:500],
                task_id=(str(item["task_id"])[:200] if item.get("task_id") else None),
            )
            try:
                validate(action)
            except ValueError:
                continue
            proposals.append(action)
            if len(proposals) >= self.config.max_proposals:
                break
        return proposals


class LlmSupervisorStub:
    """No-op supervisor (kept for explicit offline/CI wiring)."""

    def propose(self, digest: HeartbeatDigest) -> list[Action]:
        return []
