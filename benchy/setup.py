"""Guided evaluation setup: compose existing services into one stable API.

A setup session is the durable record behind the web wizard:

    repository -> benchmarks -> model/provider/key -> scope -> assistant -> run

This module deliberately does not re-implement onboarding, planning, execution,
or verification. It validates the wizard's inputs, stores a replayable session,
and then calls ``OnboardingService`` and ``RunService`` in the same order the
existing handoff path does.

Secrets: only a reference is persisted. A supplied ``api_key`` is written to a
0600 file under ``BENCHY_HOME`` (``secret-file://...``); ``api_key_env`` wins
when both are supplied. The value is resolved at use time by
``Settings.api_key_for`` and never appears in a session record or response.
"""

from __future__ import annotations

import os
import re
import shutil
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Optional

from benchy.concurrency import (
    CapacityEvaluation,
    ConcurrencyResolution,
    evaluate_capacity,
    resolve_concurrency,
)
from benchy.costing import resolve_pricing
from benchy.domain import Budget, ModelEndpoint, ModelInfo, ModelRef
from benchy.errors import BenchyError, Conflict, NotFound, ValidationError
from benchy.hashing import now, now_at_least
from benchy.ids import new_id
from benchy.states import (
    TERMINAL_RUN_STATES,
    TERMINAL_TRIAL_STATES,
    ManifestStatus,
    RunStatus,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids an import cycle
    from benchy.context import AppContext


SCHEMA_VERSION = 1

# Honest setup phases, in order. The worker appends a durable transition for
# each one; the UI renders the server's phase, never a client-side guess.
SETUP_PHASES: tuple[str, ...] = (
    "resolving",
    "cloning",
    "gates",
    "freeze",
    "plan",
    "queued",
)
SETUP_PHASE_PERCENT = {
    "queued": 0,
    "resolving": 5,
    "cloning": 15,
    "gates": 35,
    "freeze": 75,
    "plan": 85,
    "started": 100,
}
SETUP_PHASE_MESSAGE = {
    "resolving": "resolving the repository and exact commit",
    "cloning": "cloning or checking out the resolved commit",
    "gates": "scanning the repository and running required onboarding gates",
    "freeze": "freezing the gated harness manifest",
    "plan": "planning the run matrix, cost, and capacity",
    "queued": "run queued for the worker",
}

# Legal lifecycle transitions for OSS-002. A session is only editable or
# deletable while it is a draft or a failed start (no run was created). A run
# is never destructively edited or deleted through the setup API; cancel the
# run instead. A cancelled session is retained as history and can only be
# retried.
EDITABLE_STATUSES = frozenset({"draft", "failed"})
DELETABLE_STATUSES = frozenset({"draft", "failed"})
RETRYABLE_STATUSES = frozenset({"failed", "cancelled"})
STARTABLE_STATUSES = frozenset({"draft", "failed", "cancelled"})
MODEL_INPUT_FIELDS: tuple[str, ...] = (
    "model_ref",
    "provider",
    "base_url",
    "api_key",
    "api_key_env",
)


class _SetupCancelled(Exception):
    """The user cancelled the setup job; stop at a phase boundary."""


class _SetupJobLost(Exception):
    """This worker no longer owns the job (requeued or cancelled elsewhere)."""

PROVIDER_PRESETS: dict[str, dict[str, str]] = {
    "nvidia-nim": {
        "label": "NVIDIA NIM",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "api_key_env": "NVIDIA_NIM_API_KEY",
        "selection_hint": "OpenAI-compatible NVIDIA NIM endpoint.",
    },
    "openrouter": {
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_env": "OPENROUTER_API_KEY",
        "selection_hint": "OpenAI-compatible OpenRouter endpoint.",
    },
    "openai-compatible": {
        "label": "OpenAI-compatible",
        "base_url": "",
        "api_key_env": "OPENAI_API_KEY",
        "selection_hint": "Any OpenAI-compatible server; base_url is required.",
    },
    "benchy-fake": {
        "label": "Benchy fixture models",
        "base_url": "fake://benchy",
        "api_key_env": "",
        "selection_hint": "Deterministic local fixture provider used by the demo.",
    },
}

ASSISTANT_HARNESSES: tuple[dict[str, Any], ...] = (
    {
        "id": "claude-code",
        "label": "Claude Code",
        "executables": ("claude", "claude-code"),
        "selection_hint": "Install Claude Code and put `claude` on PATH.",
        "builtin": False,
    },
    {
        "id": "codex",
        "label": "Codex",
        "executables": ("codex",),
        "selection_hint": "Install Codex CLI and put `codex` on PATH.",
        "builtin": False,
    },
    {
        "id": "opencode",
        "label": "OpenCode",
        "executables": ("opencode",),
        "selection_hint": "Install OpenCode and put `opencode` on PATH.",
        "builtin": False,
    },
    {
        "id": "builtin",
        "label": "Benchy built-in harness",
        "executables": (),
        "selection_hint": (
            "Use the harness discovered by onboarding and run it inside Benchy's "
            "sandbox; no host CLI is required."
        ),
        "builtin": True,
    },
)

_SCOPE_VALUES = frozenset({"full", "subset"})
_HARNESS_IDS = frozenset(item["id"] for item in ASSISTANT_HARNESSES)
_API_KEY_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LOCAL_PREFIXES = ("/", "./", "../", "~/")
# One start lock per process. API requests build a fresh SetupService, so an
# instance lock would not serialize two concurrent starts of the same session.
_START_LOCK = threading.RLock()


def _stamp_updated_at(
    record: dict[str, Any], *, previous: Optional[float] = None
) -> None:
    """Stamp a setup session clock without ever moving it backwards.

    ``previous`` overrides the floor carried by ``record``. Callers that stamp a
    freshly composed record (whose ``updated_at`` is the session's
    ``created_at``) must pass the *stored* record's ``updated_at`` so a second
    edit can never move the audit clock below the value already persisted.
    """
    if previous is None:
        previous = float(record.get("updated_at") or record.get("created_at") or 0.0)
    record["updated_at"] = now_at_least(float(previous))


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def assistant_harness_options() -> list[dict[str, Any]]:
    """Probe host PATH honestly for the selectable assistant harnesses.

    ``available`` is the safe UX signal: when a selected CLI is unavailable the
    setup flow records the selection and onboarding falls back to the
    deterministic scanner. It never pretends the CLI ran.
    """
    items: list[dict[str, Any]] = []
    for spec in ASSISTANT_HARNESSES:
        path = ""
        executable = ""
        for candidate in spec["executables"]:
            found = shutil.which(candidate)
            if found:
                path = found
                executable = candidate
                break
        if spec["builtin"]:
            installed = True
        else:
            installed = bool(path)
        availability = _assistant_availability_fields(spec, installed=installed)
        items.append(
            {
                "id": spec["id"],
                "label": spec["label"],
                "installed": installed,
                "executable": executable or (spec["executables"][0] if spec["executables"] else "benchy"),
                "path": path or None,
                "builtin": bool(spec["builtin"]),
                "selection_hint": spec["selection_hint"],
                **availability,
            }
        )
    return items


def _assistant_availability_fields(
    spec: Mapping[str, Any], *, installed: bool
) -> dict[str, Any]:
    if spec.get("builtin"):
        return {
            "available": True,
            "status": "builtin",
            "unavailable_reason": "",
            "fallback": "repository harness",
            "fallback_note": (
                "No host CLI is required; onboarding discovers and installs the "
                "repository harness inside the sandbox."
            ),
        }
    if installed:
        return {
            "available": True,
            "status": "available",
            "unavailable_reason": "",
            "fallback": "",
            "fallback_note": "",
        }
    label = str(spec.get("label") or spec.get("id") or "assistant")
    executable = (spec.get("executables") or ("",))[0]
    return {
        "available": False,
        "status": "unavailable",
        "unavailable_reason": (
            f"{label} CLI is not installed on the API host"
            + (f" ({executable!r})" if executable else "")
        ),
        "fallback": "deterministic scanner",
        "fallback_note": (
            "Benchy records the selection and uses the deterministic scanner. "
            "No assistant command runs and no capabilities are claimed."
        ),
    }


def _public_availability(
    assistant: Optional[Mapping[str, Any]], assistant_id: str
) -> dict[str, Any]:
    if assistant:
        return {
            "id": assistant["id"],
            "label": assistant["label"],
            "available": bool(assistant["available"]),
            "installed": bool(assistant["installed"]),
            "status": assistant["status"],
            "reason": assistant["unavailable_reason"],
            "fallback": assistant["fallback"],
            "fallback_note": assistant["fallback_note"],
            "executable": assistant["executable"],
            "path": assistant["path"],
            "builtin": assistant["builtin"],
        }
    return {
        "id": assistant_id,
        "label": assistant_id,
        "available": False,
        "installed": False,
        "status": "unknown",
        "reason": "assistant harness metadata is unavailable",
        "fallback": "deterministic scanner",
        "fallback_note": "Benchy will use the deterministic scanner.",
        "executable": "",
        "path": None,
        "builtin": False,
    }


class SetupService:
    def __init__(
        self,
        context: "AppContext",
        *,
        capacity_probe=None,
        docker_probe=None,
        runtime: str | None = None,
    ):
        self.context = context
        self.store = context.store
        self.settings = context.settings
        # Injectable probes keep no-Docker / low-memory / one-CPU review paths
        # deterministic in tests. Production leaves them as None.
        self._capacity_probe = capacity_probe
        self._docker_probe = docker_probe
        self._runtime = runtime

    # -- capacity ---------------------------------------------------------

    def _evaluate_capacity(
        self, *, requested: int | None = None
    ) -> CapacityEvaluation:
        runtime = str(
            self._runtime or self.context.groups.driver or self.settings.runtime or ""
        )
        return evaluate_capacity(
            capacity_probe=self._capacity_probe,
            docker_probe=self._docker_probe,
            runtime=runtime,
            requested=requested,
        )

    @staticmethod
    def _explicit_concurrency(payload: dict[str, Any]) -> Optional[int]:
        value = payload.get("concurrency")
        if value is None or value == "":
            return None
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "concurrency must be an integer",
                fields={"concurrency": "invalid"},
            ) from exc
        if parsed < 1 or parsed > 64:
            raise ValidationError(
                "concurrency must be between 1 and 64",
                fields={"concurrency": str(parsed)},
            )
        return parsed

    @staticmethod
    def _resolution_payload(
        resolution: ConcurrencyResolution, *, resolved_at: float
    ) -> dict[str, Any]:
        data = resolution.to_dict()
        data.update(
            {
                "resolved_at": resolved_at,
                "immutable": False,
                "immutable_reason": (
                    "concurrency is fixed when the run is created; review can "
                    "change it before start"
                ),
            }
        )
        return data

    # -- options ----------------------------------------------------------

    def options(self, project_id: Optional[str] = None) -> dict[str, Any]:
        pid = project_id or self.context.project.project_id
        self.store.get_project(pid)

        endpoints = self.store.list_endpoints()
        endpoint_items: list[dict[str, Any]] = []
        model_items: list[dict[str, Any]] = []
        models_by_provider: dict[str, list[dict[str, Any]]] = {}
        keys_by_provider: dict[str, bool] = {}
        key_sources_by_provider: dict[str, str] = {}
        for endpoint in endpoints:
            endpoint_items.append(self._endpoint_public(endpoint))
            endpoint_key_source = self._key_source(endpoint.api_key_ref)
            for model in endpoint.models:
                item = self._model_public(endpoint, model)
                model_items.append(item)
                models_by_provider.setdefault(endpoint.provider, []).append(item)
                key_sources_by_provider.setdefault(
                    endpoint.provider, endpoint_key_source
                )
                if item["key_present"]:
                    keys_by_provider[endpoint.provider] = True

        provider_ids = list(PROVIDER_PRESETS)
        for provider_id in sorted({endpoint.provider for endpoint in endpoints}):
            if provider_id not in provider_ids:
                provider_ids.append(provider_id)
        providers: list[dict[str, Any]] = []
        for provider_id in provider_ids:
            preset = PROVIDER_PRESETS.get(provider_id, {})
            env_name = preset.get("api_key_env", "")
            env_value = bool(os.environ.get(env_name, "").strip()) if env_name else False
            key_present = env_value or bool(keys_by_provider.get(provider_id))
            key_source = "env" if env_value else (
                key_sources_by_provider.get(provider_id, "none")
            )
            fixture_provider = provider_id == "benchy-fake"
            if fixture_provider and key_source == "none":
                key_source = "fixture"
            provider_models = models_by_provider.get(provider_id, [])
            providers.append(
                {
                    "id": provider_id,
                    "label": preset.get("label", provider_id),
                    "base_url": preset.get("base_url", ""),
                    "api_key_env": env_name,
                    "api_key_present": key_present,
                    "key_present": key_present,
                    "key_source": key_source,
                    "key_required": not fixture_provider,
                    "configured": bool(provider_models),
                    "model_count": len(provider_models),
                    "models": provider_models,
                    "selection_hint": preset.get(
                        "selection_hint",
                        "Configured through an existing model endpoint.",
                    ),
                }
            )

        benchmark_versions: list[dict[str, Any]] = []
        for benchmark in self.store.list_benchmarks():
            if not self._benchmark_visible(benchmark, pid):
                continue
            for bmv in self.store.list_benchmark_versions(benchmark.benchmark_id):
                health = self.store.task_health(bmv.benchmark_version_id)
                benchmark_versions.append(
                    {
                        "benchmark_version_id": bmv.benchmark_version_id,
                        "benchmark_id": bmv.benchmark_id,
                        "benchmark_name": benchmark.name,
                        "version": bmv.version,
                        "digest": bmv.digest,
                        "verifier_mode": bmv.verifier_mode,
                        "task_count": len(bmv.tasks),
                        "health": bmv.health,
                        "task_ids": list(bmv.task_ids),
                        "tasks": [
                            {
                                "task_id": task.task_id,
                                "verifier_mode": task.verifier_mode,
                                "health": health.get(task.task_id, {}).get(
                                    "status", bmv.health
                                ),
                            }
                            for task in bmv.tasks
                        ],
                        "license": str(bmv.provenance.get("license", "")),
                        "source": benchmark.source,
                        "requirements": dict(bmv.requirements),
                    }
                )
        benchmark_versions.sort(key=lambda item: (item["benchmark_name"], item["version"]))

        evaluation = self._evaluate_capacity()
        resolution = resolve_concurrency(capacity=evaluation)
        capacity_payload = {
            **evaluation.facts.to_dict(),
            "suggested_concurrency": resolution.concurrency,
            "suggested_concurrency_reason": resolution.reason,
            "recommendation": evaluation.recommendation.to_dict(),
            "concurrency": resolution.to_dict(),
        }

        return {
            "schema_version": SCHEMA_VERSION,
            "generated_at": now(),
            "project_id": pid,
            "assistant_harnesses": assistant_harness_options(),
            "providers": providers,
            "provider_keys": {
                provider["id"]: bool(provider["api_key_present"]) for provider in providers
            },
            "models": model_items,
            "endpoints": endpoint_items,
            "benchmark_versions": benchmark_versions,
            "capacity": capacity_payload,
        }

    # -- create / read ----------------------------------------------------

    def create_session(
        self,
        payload: dict[str, Any],
        *,
        project_id: str,
        actor: str = "local",
        event_kind: str = "setup.session.created",
        event_detail: str = "setup session created",
        event_data: Optional[dict[str, Any]] = None,
        created_at_floor: Optional[float] = None,
    ) -> dict[str, Any]:
        self.store.get_project(project_id)
        session_id = new_id("setup")
        created = now()
        if created_at_floor is not None:
            # A copy must never predate the session it was copied from: the host
            # clock can step backwards (measured on WSL2 under load), so a fresh
            # read is only an upper bound, not a guarantee of ordering.
            created = max(created, float(created_at_floor))

        created_secrets: list[Path] = []
        try:
            record = self._compose_record(
                payload,
                project_id=project_id,
                session_id=session_id,
                created_at=created,
                created_secrets=created_secrets,
            )
            self.store.save_setup_session(record)
        except Exception:
            for path in created_secrets:
                try:
                    path.unlink()
                except OSError:
                    pass
            raise

        self._audit_session(
            record,
            event_kind,
            actor=actor,
            detail=event_detail,
            data={
                "status": record["status"],
                "repo_url": record["request"]["repo_url"],
                "benchmark_version_ids": list(
                    record["request"]["benchmark_version_ids"]
                ),
                "scope": record["request"]["scope"],
                **(event_data or {}),
            },
        )
        if record["request"]["auto_start"]:
            return self.start_session(
                session_id, reason="guided setup auto_start", actor=actor
            )
        return self.get_session(session_id)

    def _compose_record(
        self,
        payload: dict[str, Any],
        *,
        project_id: str,
        session_id: str,
        created_at: float,
        created_secrets: list[Path],
        repo: Optional[dict[str, Any]] = None,
        benchmarks: Optional[list[tuple[dict[str, Any], list[dict[str, Any]]]]] = None,
        selected_tasks: Optional[list[dict[str, Any]]] = None,
        assistant: Optional[dict[str, Any]] = None,
        model: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Validate inputs and build a session record.

        Shared by create, edit, and duplicate so every path enforces the same
        repository/benchmark/task/model rules. Callers persist the result.
        """
        if repo is None:
            repo = self._validate_repo(payload)
        if benchmarks is None or selected_tasks is None:
            benchmarks, selected_tasks = self._select_benchmarks(payload, project_id)
        if assistant is None:
            assistant = self._validate_assistant(
                str(payload.get("assistant_harness") or "builtin")
            )
        overrides = bool(
            payload.get("provider")
            or payload.get("base_url")
            or payload.get("api_key")
            or payload.get("api_key_env")
        )
        if model is None:
            model = self._resolve_model(
                payload,
                project_id=project_id,
                session_id=session_id,
                created_secrets=created_secrets,
            )
        model = dict(model)
        # Ownership is not exposed publicly; it tells edit/delete whether the
        # endpoint row was created for this session and may be swept.
        model["owned"] = bool(model.get("owned", overrides))

        selected_version_ids = [item["benchmark_version_id"] for item, _ in benchmarks]
        task_ids = _dedupe([row["task_id"] for row in selected_tasks])
        budget_body: dict[str, Any] = {}
        if payload.get("max_usd") is not None:
            budget_body["max_usd"] = float(payload["max_usd"])
        if payload.get("max_wall_clock_s") is not None:
            budget_body["max_wall_clock_s"] = int(payload["max_wall_clock_s"])
        budget = Budget.from_dict(budget_body).to_dict()
        explicit_concurrency = self._explicit_concurrency(payload)
        resolution = resolve_concurrency(
            explicit=explicit_concurrency, capacity=self._evaluate_capacity()
        )
        concurrency_value = int(resolution.concurrency)

        request = {
            "repo_url": repo["repo_url"],
            "commit": repo["commit"],
            "subdir": repo["subdir"],
            "benchmark_version_ids": selected_version_ids,
            "scope": repo["scope"],
            "task_ids": list(repo["requested_task_ids"]),
            "model_ref": str(payload.get("model_ref") or ""),
            "provider": str(payload.get("provider") or model["provider"]),
            "base_url": str(payload.get("base_url") or model["base_url"]),
            "api_key_env": str(payload.get("api_key_env") or ""),
            "model_overrides": overrides,
            "api_key_provided": bool(payload.get("api_key")),
            "api_key_stored": bool(
                payload.get("api_key") and not payload.get("api_key_env")
            ),
            "assistant_harness": assistant["id"],
            "benchmark_family": str(
                payload.get("benchmark_family") or "terminal-bench"
            ),
            "trials_per_task": int(payload.get("trials_per_task") or 1),
            "verification_repeats": int(payload.get("verification_repeats") or 2),
            "max_usd": budget["max_usd"],
            "max_wall_clock_s": budget["max_wall_clock_s"],
            "auto_start": bool(payload.get("auto_start")),
            "concurrency": explicit_concurrency,
            "warnings": list(resolution.warnings),
        }
        selection = {
            "benchmarks": [item for item, _ in benchmarks],
            "selected_tasks": selected_tasks,
            "task_ids": task_ids,
            "model": model,
            "budget": budget,
            "concurrency": {
                "max_trials": concurrency_value,
                "max_per_node": concurrency_value,
            },
            "concurrency_resolution": self._resolution_payload(
                resolution, resolved_at=created_at
            ),
            "assistant_harness": assistant["id"],
            "gates": None,
        }
        return {
            "schema_version": SCHEMA_VERSION,
            "session_id": session_id,
            "project_id": project_id,
            "status": "draft",
            "created_at": created_at,
            "updated_at": created_at,
            "request": request,
            "selection": selection,
            "result": {},
            "error": {},
            "source_id": "",
            "harness_manifest_id": "",
            "agent_run_id": "",
            "run_id": "",
            "start_key": "",
        }

    def _request_payload(self, record: dict[str, Any]) -> dict[str, Any]:
        """Reconstruct a create payload from saved inputs (no secret value)."""
        request = dict(record.get("request") or {})
        selection = dict(record.get("selection") or {})
        version_ids = [
            str(item.get("benchmark_version_id"))
            for item in (selection.get("benchmarks") or [])
            if item.get("benchmark_version_id")
        ] or list(request.get("benchmark_version_ids") or [])
        return {
            "repo_url": request.get("repo_url", ""),
            "commit": request.get("commit", ""),
            "subdir": request.get("subdir", "."),
            "benchmark_version_ids": version_ids,
            "scope": request.get("scope", "full"),
            "task_ids": list(request.get("task_ids") or []),
            "model_ref": request.get("model_ref", ""),
            "provider": request.get("provider", ""),
            "base_url": request.get("base_url", ""),
            "api_key_env": request.get("api_key_env", ""),
            "assistant_harness": request.get("assistant_harness", "builtin"),
            "benchmark_family": request.get("benchmark_family", "terminal-bench"),
            "trials_per_task": request.get("trials_per_task", 1),
            "verification_repeats": request.get("verification_repeats", 2),
            "max_usd": request.get("max_usd"),
            "max_wall_clock_s": request.get("max_wall_clock_s"),
            "auto_start": False,
        }

    def list_sessions(
        self,
        *,
        project_id: Optional[str] = None,
        limit: int = 50,
        cursor: Optional[str] = None,
    ) -> dict[str, Any]:
        records = self.store.list_setup_sessions(
            project_id, limit=max(1, min(200, int(limit))), cursor=cursor
        )
        items = [self._public_summary(record) for record in records]
        next_cursor = str(records[-1]["created_at"]) if len(records) == limit else None
        return {"items": items, "next_cursor": next_cursor}

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self._public_session(self.store.get_setup_session(session_id))

    def update_concurrency(
        self, session_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Change a draft session's concurrency; immutable once started.

        ``use_recommendation`` resets the choice so the next review uses the
        current ``/system/capacity`` recommendation. An explicit value always
        wins and is never rewritten by a later recommendation. This method never
        touches ``settings.max_workers``.
        """
        record = self.store.get_setup_session(session_id)
        status = str(record.get("status") or "draft")
        if record.get("run_id"):
            raise Conflict(
                "concurrency is immutable once the run is planned or running",
                fields={
                    "run_id": str(record.get("run_id")),
                    "concurrency": str(
                        ((record.get("selection") or {}).get("concurrency") or {}).get(
                            "max_trials"
                        )
                    ),
                },
            )
        if status != "draft":
            raise Conflict(
                f"setup session is {status}; concurrency can only change before start",
                fields={"status": status},
            )

        if payload.get("use_recommendation"):
            explicit = None
        else:
            explicit = self._explicit_concurrency(payload)
            if explicit is None:
                raise ValidationError(
                    "pass concurrency or use_recommendation=true",
                    fields={"concurrency": "empty"},
                )
        resolution = resolve_concurrency(
            explicit=explicit, capacity=self._evaluate_capacity()
        )
        value = int(resolution.concurrency)
        selection = dict(record.get("selection") or {})
        selection["concurrency"] = {
            "max_trials": value,
            "max_per_node": value,
        }
        selection["concurrency_resolution"] = self._resolution_payload(
            resolution, resolved_at=now()
        )
        record["selection"] = selection
        request = dict(record.get("request") or {})
        request["concurrency"] = explicit
        request["warnings"] = list(resolution.warnings)
        record["request"] = request
        _stamp_updated_at(record)
        self.store.save_setup_session(record)
        return self._public_session(record)
    def session_events(self, session_id: str, *, limit: int = 200) -> dict[str, Any]:
        """Durable audit trail for one setup session, oldest first."""
        self.store.get_setup_session(session_id)
        events = self.store.list_events(
            f"setup-{session_id}", limit=max(1, min(1000, int(limit)))
        )
        items = [event.to_dict() for event in events]
        return {
            "session_id": session_id,
            "items": items,
            "next_seq": (items[-1]["seq"] if items else 0),
        }

    # -- edit / duplicate / delete ---------------------------------------

    def edit_session(
        self,
        session_id: str,
        patch: dict[str, Any],
        *,
        actor: str = "local",
    ) -> dict[str, Any]:
        """Edit saved inputs in place without creating a new session id.

        Only a draft or a failed start (no run) is editable. The updated inputs
        are revalidated with the same rules as create, the failure is cleared,
        and a durable audit event records the actor and changed fields.
        """
        with _START_LOCK:
            record = self.store.get_setup_session(session_id)
            if record["run_id"]:
                raise Conflict(
                    "setup already produced a run; create a new session instead of editing it",
                    fields={"run_id": record["run_id"]},
                )
            if record["status"] not in EDITABLE_STATUSES:
                raise Conflict(
                    f"setup session is {record['status']}; only draft or failed sessions are editable",
                    fields={"status": record["status"]},
                )
            if self.store.get_setup_job_for_session(session_id, active_only=True):
                raise Conflict("setup session has an active setup job; cancel it before editing")

            before_status = record["status"]
            old_request = dict(record.get("request") or {})
            old_model = dict((record.get("selection") or {}).get("model") or {})
            patch = {
                key: value
                for key, value in patch.items()
                if key not in {"project_id", "auto_start"}
            }
            changed = sorted(patch.keys())
            merged = self._request_payload(record)
            merged.update(patch)
            if patch.get("scope") == "full" and "task_ids" not in patch:
                # A full run has no task subset; clearing the old subset avoids a
                # surprising validation error when only the scope changes.
                merged["task_ids"] = []
            merged["auto_start"] = False
            model_changed = any(field in patch for field in MODEL_INPUT_FIELDS)

            repo = self._validate_repo(merged)
            benchmarks, selected_tasks = self._select_benchmarks(
                merged, record["project_id"]
            )
            assistant = self._validate_assistant(
                str(merged.get("assistant_harness") or "builtin")
            )

            created_secrets: list[Path] = []
            try:
                model: Optional[dict[str, Any]] = None
                if not model_changed:
                    model = old_model
                else:
                    model = self._resolve_model(
                        merged,
                        project_id=record["project_id"],
                        session_id=session_id,
                        created_secrets=created_secrets,
                    )
                    model = self._preserve_model_key(
                        model,
                        old_model,
                        project_id=record["project_id"],
                        patch=patch,
                        api_key_env=str(merged.get("api_key_env") or ""),
                    )
                updated = self._compose_record(
                    merged,
                    project_id=record["project_id"],
                    session_id=session_id,
                    created_at=record["created_at"],
                    created_secrets=created_secrets,
                    repo=repo,
                    benchmarks=benchmarks,
                    selected_tasks=selected_tasks,
                    assistant=assistant,
                    model=model,
                )
                if not model_changed:
                    # A reused model keeps its ownership flag and flags even
                    # though the merged payload always carries provider/url.
                    updated["selection"]["model"]["owned"] = bool(
                        old_model.get("owned", old_request.get("model_overrides"))
                    )
                    updated["request"]["model_overrides"] = bool(
                        old_request.get("model_overrides")
                    )
                if "api_key" not in patch:
                    updated["request"]["api_key_provided"] = bool(
                        old_request.get("api_key_provided")
                    )
                    updated["request"]["api_key_stored"] = bool(
                        old_request.get("api_key_stored")
                    ) and not updated["request"]["api_key_env"]
                _stamp_updated_at(
                    updated,
                    previous=float(
                        record.get("updated_at") or record.get("created_at") or 0.0
                    ),
                )
                self.store.save_setup_session(updated)
            except Exception:
                for path in created_secrets:
                    try:
                        path.unlink()
                    except OSError:
                        pass
                raise

            swept = self._sweep_owned_endpoint(
                record,
                keep_endpoint_id=str(
                    (updated.get("selection") or {}).get("model", {}).get("endpoint_id")
                    or ""
                ),
            )
            self._audit_session(
                updated,
                "setup.session.edited",
                actor=actor,
                detail="setup session inputs edited in place",
                data={
                    "changed_fields": changed,
                    "status_before": before_status,
                    "status_after": updated["status"],
                    **swept,
                },
            )
            return self._public_session(self.store.get_setup_session(session_id))

    def duplicate_session(
        self,
        session_id: str,
        *,
        actor: str = "local",
        reason: str = "duplicate setup session",
    ) -> dict[str, Any]:
        """Create a fresh draft copy of a session's inputs.

        Jobs, run links, resolved source/harness artifacts, failures, and the
        raw secret value are never copied. An environment-variable key name is
        copied because it is not a secret; a stored key file is shared by
        reference through the resolved endpoint, never re-materialized.
        """
        with _START_LOCK:
            source = self.store.get_setup_session(session_id)
            payload = self._request_payload(source)
            request = dict(source.get("request") or {})
            if not request.get("model_overrides"):
                # The saved request always carries the resolved provider/base
                # URL. Dropping them replays the original "no override" form
                # instead of creating an unnecessary endpoint.
                payload.pop("provider", None)
                payload.pop("base_url", None)
            payload["auto_start"] = False
            created = self.create_session(
                payload,
                project_id=source["project_id"],
                actor=actor,
                event_kind="setup.session.duplicated",
                event_detail=reason,
                event_data={"source_session_id": session_id},
                created_at_floor=float(source["created_at"]),
            )
            new_session_id = created["session_id"]
            record = self.store.get_setup_session(new_session_id)
            source_model = dict((source.get("selection") or {}).get("model") or {})
            source_endpoint = str(source_model.get("endpoint_id") or "")
            if source_endpoint:
                # Reuse the source's resolved endpoint/key reference instead of
                # creating a second endpoint. The value is never re-materialized
                # or returned; deletion is reference-counted.
                new_model = dict((record.get("selection") or {}).get("model") or {})
                new_endpoint = str(new_model.get("endpoint_id") or "")
                if (
                    new_endpoint
                    and new_endpoint != source_endpoint
                    and new_model.get("owned")
                    and not self.store.setup_sessions_using_endpoint(
                        new_endpoint, exclude_session=new_session_id
                    )
                ):
                    self.store.delete_endpoint(new_endpoint)
                shared = dict(source_model)
                shared["owned"] = bool(source_model.get("owned"))
                shared["key_present"] = bool(
                    self.settings.api_key_for(str(shared.get("api_key_ref") or ""))
                )
                record["selection"]["model"] = shared
                record["request"]["model_ref"] = str(
                    (source.get("request") or {}).get("model_ref") or ""
                )
                record["request"]["model_overrides"] = bool(
                    (source.get("request") or {}).get("model_overrides")
                )
            warnings: list[str] = []
            if source.get("run_id"):
                warnings.append(
                    "the duplicated session has no run; starting it creates a new measured run"
                )
            if warnings:
                record["request"]["warnings"] = warnings
            if source_endpoint or warnings:
                _stamp_updated_at(record)
                self.store.save_setup_session(record)
                created = self.get_session(new_session_id)
            return created

    def delete_session(
        self, session_id: str, *, actor: str = "local"
    ) -> dict[str, Any]:
        """Delete a draft/failed session and everything owned by it.

        Idempotent: a second DELETE returns the same tombstone instead of a
        404. Only jobs, a session-owned endpoint, and this session's own secret
        file are removed; shared endpoints/secrets, sources, harnesses, and
        audit events are retained.
        """
        with _START_LOCK:
            tombstone = self.store.get_setup_session_deletion(session_id)
            try:
                record = self.store.get_setup_session(session_id)
            except NotFound:
                if tombstone is None:
                    raise
                return {
                    "session_id": session_id,
                    "deleted": True,
                    "already_deleted": True,
                    "deleted_at": tombstone["deleted_at"],
                    "jobs_deleted": 0,
                    "endpoint_deleted": False,
                    "secret_deleted": False,
                    "audit_event_id": "",
                }

            if record["run_id"]:
                raise Conflict(
                    "setup already produced a run; delete the run instead of the setup session",
                    fields={"run_id": record["run_id"]},
                )
            if record["status"] not in DELETABLE_STATUSES:
                raise Conflict(
                    f"setup session is {record['status']}; only draft or failed sessions are deletable",
                    fields={"status": record["status"]},
                )
            if self.store.get_setup_job_for_session(session_id, active_only=True):
                raise Conflict("setup session has an active setup job; cancel it first")

            model = dict((record.get("selection") or {}).get("model") or {})
            endpoint_id = str(model.get("endpoint_id") or "")
            key_ref = str(model.get("api_key_ref") or "")
            owned = bool(model.get("owned", (record.get("request") or {}).get("model_overrides")))

            jobs_deleted = self.store.delete_setup_jobs(session_id)
            endpoint_deleted = False
            if owned and endpoint_id:
                if not self.store.setup_sessions_using_endpoint(
                    endpoint_id, exclude_session=session_id
                ):
                    endpoint_deleted = self.store.delete_endpoint(endpoint_id)
            self.store.delete_setup_session(session_id)
            secret_deleted = self._delete_secret_if_unreferenced(session_id, key_ref)
            deleted_at = now()
            self.store.record_setup_session_deletion(
                session_id,
                project_id=record["project_id"],
                actor={"type": "user", "id": actor},
                deleted_at=deleted_at,
            )
            event = self._audit_session(
                record,
                "setup.session.deleted",
                actor=actor,
                detail="setup session deleted",
                data={
                    "previous_status": record["status"],
                    "jobs_deleted": jobs_deleted,
                    "endpoint_deleted": endpoint_deleted,
                    "secret_deleted": secret_deleted,
                },
            )
            return {
                "session_id": session_id,
                "deleted": True,
                "already_deleted": False,
                "deleted_at": deleted_at,
                "previous_status": record["status"],
                "jobs_deleted": jobs_deleted,
                "endpoint_deleted": endpoint_deleted,
                "secret_deleted": secret_deleted,
                "audit_event_id": event.event_id,
            }

    # -- start ------------------------------------------------------------

    def start_session(
        self,
        session_id: str,
        *,
        reason: str = "guided setup",
        idempotency_key: str = "",
        actor: str = "local",
        event_kind: str = "setup.session.started",
    ) -> dict[str, Any]:
        """Enqueue a durable setup job and return the session immediately.

        The HTTP layer answers 202. Onboarding, gates, freeze, planning, and
        queueing run in the worker; the session and job rows are the truth the
        client polls, so a reload or an API restart resumes from the same
        phase. A second start for an active or already-started session returns
        the existing state without creating a second job or run.
        """
        with _START_LOCK:
            record = self.store.get_setup_session(session_id)
            if record["run_id"]:
                return self._public_session(record)
            active = self.store.get_setup_job_for_session(session_id, active_only=True)
            if active is not None:
                if record["status"] != "starting":
                    record["status"] = "starting"
                    _stamp_updated_at(record)
                    self.store.save_setup_session(record)
                return self._public_session(self.store.get_setup_session(session_id))
            if record["status"] not in STARTABLE_STATUSES:
                raise Conflict(
                    f"setup session is {record['status']}; it cannot be started",
                    fields={"status": record["status"]},
                )

            created = now()
            job, is_new = self.store.create_setup_job(
                {
                    "job_id": new_id("setup"),
                    "session_id": session_id,
                    "project_id": record["project_id"],
                    "status": "queued",
                    "phase": "queued",
                    "phase_detail": reason,
                    "reason": reason,
                    "max_attempts": 2,
                    "created_at": created,
                    "updated_at": created,
                    "phases": [],
                }
            )
            if is_new:
                record = self.store.get_setup_session(session_id)
                record["status"] = "starting"
                record["error"] = {}
                record["updated_at"] = max(
                    float(created),
                    float(record.get("updated_at") or record.get("created_at") or 0.0),
                )
                if idempotency_key:
                    record["start_key"] = idempotency_key
                self.store.save_setup_session(record)
                self._audit_session(
                    record,
                    event_kind,
                    actor=actor,
                    detail=reason,
                    data={
                        "job_id": job["job_id"],
                        "attempt": job["attempt"],
                        "max_attempts": job["max_attempts"],
                        "reason": reason,
                    },
                )
            else:
                # Another process won the insert race; make the session flag
                # agree with the active job instead of leaving a stale draft.
                record = self.store.get_setup_session(session_id)
                if record["status"] != "starting":
                    record["status"] = "starting"
                    _stamp_updated_at(record)
                    self.store.save_setup_session(record)
            return self._public_session(self.store.get_setup_session(session_id))

    def retry_session(
        self,
        session_id: str,
        *,
        reason: str = "retry guided setup",
        idempotency_key: str = "",
        actor: str = "local",
    ) -> dict[str, Any]:
        """Retry a failed/cancelled session with its saved inputs.

        Idempotent: an active job or an existing run is returned unchanged.
        A draft is started with ``:start``; retrying it is a conflict because
        retry means replaying a start that already failed or was cancelled.
        """
        with _START_LOCK:
            record = self.store.get_setup_session(session_id)
            active = self.store.get_setup_job_for_session(session_id, active_only=True)
            if record["run_id"] or active is not None:
                return self.start_session(
                    session_id,
                    reason=reason,
                    idempotency_key=idempotency_key,
                    actor=actor,
                    event_kind="setup.session.retried",
                )
            if record["status"] not in RETRYABLE_STATUSES:
                raise Conflict(
                    f"setup session is {record['status']}; only failed or cancelled sessions can be retried",
                    fields={"status": record["status"]},
                )
            return self.start_session(
                session_id,
                reason=reason,
                idempotency_key=idempotency_key,
                actor=actor,
                event_kind="setup.session.retried",
            )

    def cancel_session(
        self,
        session_id: str,
        *,
        reason: str = "cancelled by user",
        actor: str = "local",
    ) -> dict[str, Any]:
        """Cancel a queued setup immediately, or ask a running one to stop.

        A running job stops at the next phase boundary; it cannot interrupt a
        blocking git clone or gate process mid-call. The response says exactly
        which of those happened.
        """
        with _START_LOCK:
            record = self.store.get_setup_session(session_id)
            if record["run_id"]:
                raise Conflict(
                    "setup already produced a run; cancel the run instead",
                    fields={"run_id": record["run_id"]},
                )
            job = self.store.request_setup_cancel(session_id, reason=reason)
            if job is None:
                if record["status"] in {"failed", "cancelled"}:
                    return self._public_session(record)
                raise Conflict(
                    f"setup session is {record['status']} and has no active setup job",
                    fields={"status": record["status"]},
                )
            immediate = job["status"] == "cancelled"
            if immediate:
                record["status"] = "cancelled"
                record["error"] = dict(job.get("error") or {})
            else:
                # Still running: the phase view stays honest until the worker
                # observes cancel_requested at the next boundary.
                record["status"] = "starting"
            _stamp_updated_at(record)
            self.store.save_setup_session(record)
            self._audit_session(
                record,
                "setup.session.cancelled" if immediate else "setup.session.cancel_requested",
                actor=actor,
                detail=reason,
                data={
                    "job_id": job["job_id"],
                    "immediate": immediate,
                    "job_status": job["status"],
                    "reason": reason,
                },
            )
            return self._public_session(self.store.get_setup_session(session_id))

    def run_job(self, job_id: str) -> dict[str, Any]:
        """Execute one claimed setup job (called by the worker)."""
        job = self.store.get_setup_job(job_id)
        record = self.store.get_setup_session(job["session_id"])
        if job["status"] != "running":
            return self._public_session(record)
        holder = job["holder_id"]
        try:
            return self._execute_job(job, record, holder)
        except _SetupJobLost:
            # The lease was reclaimed (worker restart) or the job was
            # cancelled/queued by another process; never overwrite it.
            return self._public_session(self.store.get_setup_session(job["session_id"]))
        except _SetupCancelled as exc:
            return self._finish_failed(job, record, exc, cancelled=True)
        except BenchyError as exc:
            return self._finish_failed(job, record, exc)
        except Exception as exc:  # noqa: BLE001 - surface, never swallow
            return self._finish_failed(job, record, exc)

    def _execute_job(
        self, job: dict[str, Any], record: dict[str, Any], holder: str
    ) -> dict[str, Any]:
        job_id = job["job_id"]
        session_id = job["session_id"]
        reason = str(job.get("reason") or "guided setup")

        def advance(phase: str, detail: str) -> None:
            nonlocal job
            updated = self.store.set_setup_job_phase(
                job_id, phase, detail, holder_id=holder
            )
            if updated is None:
                raise _SetupJobLost()
            job = updated
            if job["cancel_requested"]:
                raise _SetupCancelled(job.get("cancel_reason") or "cancelled by user")
            _stamp_updated_at(record)
            self.store.save_setup_session(record)

        advance("resolving", "resolving the repository and exact commit")
        source = self._source_for(record, on_phase=advance)
        record["source_id"] = source.source_id
        _stamp_updated_at(record)
        self.store.save_setup_session(record)

        advance("gates", "scanning the repository and running required onboarding gates")
        harness, agent_run_id, gates = self._harness_for(record, source)
        record["harness_manifest_id"] = harness.manifest_id
        record["agent_run_id"] = agent_run_id
        record["selection"]["gates"] = gates
        _stamp_updated_at(record)
        self.store.save_setup_session(record)

        if harness.status not in {ManifestStatus.GATED, ManifestStatus.FROZEN}:
            raise self._gate_conflict(harness)
        if harness.status is ManifestStatus.GATED:
            advance("freeze", f"freezing manifest {harness.manifest_id}")
            harness = self.context.onboarding.freeze(harness.manifest_id)
            record["harness_manifest_id"] = harness.manifest_id
            record["selection"]["gates"] = gates
            _stamp_updated_at(record)
            self.store.save_setup_session(record)
        if harness.status is not ManifestStatus.FROZEN:
            raise self._gate_conflict(harness)
        advance("freeze", f"manifest {harness.manifest_id} is frozen")

        selection = record["selection"]
        benchmark_ids = [
            str(item["benchmark_version_id"]) for item in selection["benchmarks"]
        ]
        if not benchmark_ids:
            raise ValidationError(
                "setup session has no selected benchmark versions",
                fields={"benchmark_version_ids": "empty"},
            )
        model_ref = str((selection.get("model") or {}).get("ref") or "")
        task_ids = list(selection.get("task_ids") or [])
        if not task_ids:
            raise ValidationError(
                "setup session has no selected tasks",
                fields={"task_ids": "empty"},
            )
        request = record["request"]
        advance("plan", "planning the run matrix, cost, and capacity")
        run = self.context.runs.create(
            project_id=record["project_id"],
            harness_manifest_id=harness.manifest_id,
            arms=[
                {"benchmark_version_id": benchmark_id, "model_ids": [model_ref]}
                for benchmark_id in benchmark_ids
            ],
            benchmark_version_id=benchmark_ids[0],
            task_ids=task_ids,
            trials_per_task=int(request.get("trials_per_task") or 1),
            budget=dict(selection.get("budget") or {}),
            concurrency=dict(selection.get("concurrency") or {}),
            verification={"repeats": int(request.get("verification_repeats") or 2)},
            metadata={
                "setup_session_id": session_id,
                "assistant_harness": request.get("assistant_harness"),
                "benchmark_family": request.get("benchmark_family"),
                "source_id": source.source_id,
                "scope": request.get("scope"),
            },
            idempotency_key=f"setup:{session_id}",
        )
        plan = self.context.runs.plan(run.run_id)
        resolution = dict(selection.get("concurrency_resolution") or {})
        applied_concurrency = {
            **resolution,
            "concurrency": int(run.spec.concurrency.max_trials),
            "max_trials": int(run.spec.concurrency.max_trials),
            "max_per_node": int(run.spec.concurrency.max_per_node),
            "run_id": run.run_id,
            "applied_at": now(),
            "immutable": True,
            "immutable_reason": (
                "the run spec is sealed and the plan is frozen; concurrency "
                "cannot change for a planned or running run"
            ),
        }
        if not applied_concurrency.get("source"):
            applied_concurrency["source"] = "explicit"
            applied_concurrency["provenance"] = "explicit"
            applied_concurrency["reason"] = (
                "legacy setup session with an explicit concurrency choice"
            )
        selection["concurrency_resolution"] = applied_concurrency
        _stamp_updated_at(record)
        self.store.save_setup_session(record)
        self.store.append_event(
            run.run_id,
            "run.concurrency_resolved",
            {
                "source": applied_concurrency.get("source"),
                "provenance": applied_concurrency.get("provenance"),
                "max_trials": applied_concurrency["max_trials"],
                "recommended": applied_concurrency.get("recommended"),
                "reason": applied_concurrency.get("reason"),
                "immutable": True,
                "worker_concurrency_changed": False,
            },
        )
        self._check_cancel(job, holder)
        started = self.context.runs.start(run.run_id, reason=reason)
        self.store.set_setup_job_phase(
            job_id,
            "queued",
            f"run {started.run_id} queued for the worker",
            holder_id=holder,
        )
        record["run_id"] = started.run_id
        record["status"] = "started"
        record["result"] = {
            "plan": plan.to_dict(),
            "concurrency": applied_concurrency,
            "run_status": started.status.value,
            "started_at": now(),
        }
        record["error"] = {}
        _stamp_updated_at(record)
        self.store.save_setup_session(record)
        self.store.finish_setup_job(
            job_id,
            "succeeded",
            phase="queued",
            detail=f"run {started.run_id} queued for the worker",
            result={"run_id": started.run_id, "run_status": started.status.value},
            holder_id=holder,
        )
        self._audit_session(
            record,
            "setup.session.completed",
            actor=holder or "setup-worker",
            actor_type="system",
            detail=f"run {started.run_id} queued for the worker",
            data={"job_id": job_id, "run_id": started.run_id, "phase": "queued"},
        )
        return self._public_session(self.store.get_setup_session(session_id))

    def _check_cancel(self, job: dict[str, Any], holder: str) -> None:
        fresh = self.store.get_setup_job(job["job_id"])
        if fresh["status"] != "running" or fresh["holder_id"] != holder:
            raise _SetupJobLost()
        if fresh["cancel_requested"]:
            raise _SetupCancelled(fresh.get("cancel_reason") or "cancelled by user")

    def _finish_failed(
        self,
        job: dict[str, Any],
        record: dict[str, Any],
        exc: Exception,
        *,
        cancelled: bool = False,
    ) -> dict[str, Any]:
        job_id = job["job_id"]
        session_id = job["session_id"]
        if cancelled:
            status = "cancelled"
            error = {
                "code": "SETUP_CANCELLED",
                "title": "Setup cancelled",
                "status": 409,
                "detail": str(exc) or "cancelled by user",
                "fields": {},
                "at": now(),
            }
        elif isinstance(exc, BenchyError):
            status = "failed"
            error = {
                "code": exc.code,
                "title": exc.title,
                "status": exc.status,
                "detail": exc.detail,
                "fields": dict(exc.fields),
                "at": now(),
            }
        else:
            status = "failed"
            error = {
                "code": "SETUP_START_FAILED",
                "title": "Setup start failed",
                "status": 500,
                "detail": f"{type(exc).__name__}: {exc}",
                "fields": {},
                "at": now(),
            }
        self.store.finish_setup_job(
            job_id,
            status,
            phase=status,
            detail=error["detail"],
            error=error,
            holder_id=job.get("holder_id") or "",
        )
        record["status"] = status
        record["error"] = error
        _stamp_updated_at(record)
        self.store.save_setup_session(record)
        self._audit_session(
            record,
            "setup.session.cancelled" if cancelled else "setup.session.failed",
            actor=job.get("holder_id") or "setup-worker",
            actor_type="system",
            detail=error["detail"],
            data={
                "job_id": job_id,
                "code": error["code"],
                "phase": status,
                "fields": dict(error.get("fields") or {}),
            },
        )
        return self._public_session(self.store.get_setup_session(session_id))

    # -- validation -------------------------------------------------------

    def _validate_repo(self, payload: dict[str, Any]) -> dict[str, Any]:
        repo_url = str(payload.get("repo_url") or "").strip()
        if not repo_url:
            raise ValidationError("repo_url is required", fields={"repo_url": "empty"})
        if repo_url.startswith("http://"):
            raise ValidationError(
                "only HTTPS repository URLs are supported; use https:// or a local path",
                fields={"repo_url": "http:// is not allowed"},
            )
        if repo_url.startswith("git@"):
            raise ValidationError(
                "SSH repository URLs are not supported; use https:// or a local path",
                fields={"repo_url": "ssh is not allowed"},
            )
        if not (
            repo_url.startswith("fixture://")
            or repo_url.startswith("https://")
            or repo_url.startswith("file://")
            or repo_url.startswith(_LOCAL_PREFIXES)
        ):
            raise ValidationError(
                "repo_url must be https://, fixture://, file://, or an absolute/relative local path",
                fields={"repo_url": "unsupported source form"},
            )
        if repo_url.startswith("fixture://") and not repo_url[len("fixture://") :].strip():
            raise ValidationError(
                "fixture repo_url must name a fixture, e.g. fixture://demo-harness",
                fields={"repo_url": "missing fixture name"},
            )
        if repo_url.startswith("file://"):
            path = Path(repo_url[len("file://") :]).expanduser()
            if not path.exists():
                raise ValidationError(
                    f"local repository does not exist: {path}",
                    fields={"repo_url": "not found"},
                )
        elif repo_url.startswith(_LOCAL_PREFIXES):
            path = Path(repo_url).expanduser()
            if not path.exists():
                raise ValidationError(
                    f"local repository does not exist: {path}",
                    fields={"repo_url": "not found"},
                )

        subdir = str(payload.get("subdir") or ".").strip() or "."
        sub = Path(subdir)
        if sub.is_absolute() or ".." in sub.parts:
            raise ValidationError(
                "subdir must be a relative path inside the repository",
                fields={"subdir": "must not be absolute or contain '..'"},
            )

        scope = str(payload.get("scope") or "full").strip().lower()
        if scope not in _SCOPE_VALUES:
            raise ValidationError(
                f"scope must be one of {sorted(_SCOPE_VALUES)}",
                fields={"scope": scope or "empty"},
            )
        requested_task_ids = _dedupe(
            [str(task_id).strip() for task_id in (payload.get("task_ids") or []) if str(task_id).strip()]
        )
        if scope == "full" and requested_task_ids:
            raise ValidationError(
                "task_ids must be empty when scope is 'full'; use scope 'subset'",
                fields={"task_ids": "not allowed for a full benchmark"},
            )
        if scope == "subset" and not requested_task_ids:
            raise ValidationError(
                "task_ids is required when scope is 'subset'",
                fields={"task_ids": "empty"},
            )
        return {
            "repo_url": repo_url,
            "commit": str(payload.get("commit") or "").strip(),
            "subdir": subdir,
            "scope": scope,
            "requested_task_ids": requested_task_ids,
        }

    def _select_benchmarks(
        self, payload: dict[str, Any], project_id: str
    ) -> tuple[list[tuple[dict[str, Any], list[dict[str, Any]]]], list[dict[str, Any]]]:
        version_ids = _dedupe(
            [
                str(item).strip()
                for item in (payload.get("benchmark_version_ids") or [])
                if str(item).strip()
            ]
        )
        if not version_ids:
            raise ValidationError(
                "at least one benchmark_version_id is required",
                fields={"benchmark_version_ids": "empty"},
            )
        scope = str(payload.get("scope") or "full").strip().lower()
        requested_task_ids = _dedupe(
            [str(task_id).strip() for task_id in (payload.get("task_ids") or []) if str(task_id).strip()]
        )

        selected: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        found_task_ids: set[str] = set()
        for version_id in version_ids:
            try:
                bmv = self.store.get_benchmark_version(version_id)
            except NotFound as exc:
                raise ValidationError(
                    f"benchmark version not found: {version_id}",
                    fields={"benchmark_version_ids": f"unknown: {version_id}"},
                ) from exc
            benchmark = self.store.get_benchmark(bmv.benchmark_id)
            if not self._benchmark_visible(benchmark, project_id):
                raise ValidationError(
                    f"benchmark does not belong to this project: {benchmark.benchmark_id}",
                    fields={"benchmark_version_ids": version_id},
                )
            health = self.store.task_health(bmv.benchmark_version_id)
            by_id = {task.task_id: task for task in bmv.tasks}
            wanted = (
                list(bmv.task_ids)
                if scope == "full"
                else [task_id for task_id in requested_task_ids if task_id in by_id]
            )
            rows: list[dict[str, Any]] = []
            for task_id in wanted:
                task = by_id[task_id]
                found_task_ids.add(task_id)
                rows.append(
                    {
                        "task_id": task_id,
                        "benchmark_version_id": bmv.benchmark_version_id,
                        "benchmark_id": bmv.benchmark_id,
                        "verifier_mode": task.verifier_mode,
                        "health": health.get(task_id, {}).get("status", bmv.health),
                    }
                )
            snapshot = {
                "benchmark_version_id": bmv.benchmark_version_id,
                "benchmark_id": bmv.benchmark_id,
                "benchmark_name": benchmark.name,
                "version": bmv.version,
                "digest": bmv.digest,
                "verifier_mode": bmv.verifier_mode,
                "task_count": len(bmv.tasks),
                "health": bmv.health,
                "license": str(bmv.provenance.get("license", "")),
                "task_ids": list(bmv.task_ids),
            }
            selected.append((snapshot, rows))

        if scope == "subset":
            unknown = [task_id for task_id in requested_task_ids if task_id not in found_task_ids]
            if unknown:
                raise ValidationError(
                    "tasks are not part of the selected benchmark versions: "
                    + ", ".join(unknown),
                    fields={"task_ids": f"unknown: {', '.join(unknown)}"},
                )
        selected_tasks = [row for _, rows in selected for row in rows]
        if not selected_tasks:
            raise ValidationError(
                "the selected benchmark versions contain no tasks",
                fields={"benchmark_version_ids": "no tasks"},
            )
        return selected, selected_tasks

    def _validate_assistant(self, harness_id: str) -> dict[str, Any]:
        normalized = harness_id.strip().lower() or "builtin"
        if normalized not in _HARNESS_IDS:
            raise ValidationError(
                f"unsupported assistant_harness: {harness_id}",
                fields={
                    "assistant_harness": (
                        f"expected one of {', '.join(sorted(_HARNESS_IDS))}"
                    )
                },
            )
        for item in assistant_harness_options():
            if item["id"] == normalized:
                return item
        raise ValidationError(  # pragma: no cover - defensive
            f"unsupported assistant_harness: {harness_id}",
            fields={"assistant_harness": "unknown"},
        )

    def _resolve_model(
        self,
        payload: dict[str, Any],
        *,
        project_id: str,
        session_id: str,
        created_secrets: list[Path],
    ) -> dict[str, Any]:
        model_ref = str(payload.get("model_ref") or "").strip()
        if not model_ref:
            raise ValidationError("model_ref is required", fields={"model_ref": "empty"})
        provider = str(payload.get("provider") or "").strip()
        base_url = str(payload.get("base_url") or "").strip()
        api_key = str(payload.get("api_key") or "")
        api_key_env = str(payload.get("api_key_env") or "").strip()
        if api_key_env and not _API_KEY_ENV_RE.match(api_key_env):
            raise ValidationError(
                "api_key_env must be a valid environment variable name",
                fields={"api_key_env": "invalid"},
            )

        try:
            existing: Optional[ModelRef] = self.store.resolve_model(model_ref, project_id)
        except NotFound:
            existing = None

        overrides = bool(provider or base_url or api_key or api_key_env)
        if not overrides:
            if existing is None:
                raise ValidationError(
                    f"model_ref was not found: {model_ref}",
                    fields={
                        "model_ref": (
                            "not registered; pass provider/base_url or register an endpoint"
                        )
                    },
                )
            return self._selection_model(
                existing,
                request_model_ref=model_ref,
                api_key_env=api_key_env,
            )

        known_providers = set(PROVIDER_PRESETS)
        known_providers.update(endpoint.provider for endpoint in self.store.list_endpoints())
        if provider and provider not in known_providers:
            raise ValidationError(
                f"unsupported provider: {provider}",
                fields={"provider": f"expected one of {', '.join(sorted(known_providers))}"},
            )

        model_id = existing.model_id if existing is not None else model_ref
        if "::" in model_id:
            model_id = model_id.split("::", 1)[1]
        provider = provider or (existing.provider if existing is not None else "openai-compatible")
        preset = PROVIDER_PRESETS.get(provider, {})
        if not base_url and existing is not None and existing.provider == provider:
            base_url = existing.base_url
        base_url = base_url or preset.get("base_url", "")
        if provider == "benchy-fake":
            base_url = base_url or "fake://benchy"
        if not base_url:
            raise ValidationError(
                f"base_url is required for provider {provider!r}",
                fields={"base_url": "empty"},
            )
        if not re.match(r"^(https?://|fake://)", base_url):
            raise ValidationError(
                "base_url must start with http://, https://, or fake://",
                fields={"base_url": "unsupported scheme"},
            )
        from benchy.provider_check import validate_base_url, validate_model_id, validate_raw_key

        try:
            base_url = validate_base_url(base_url, provider=provider)
            model_id = validate_model_id(model_id)
            if api_key:
                validate_raw_key(api_key)
        except ValidationError as exc:
            raise ValidationError(exc.detail, fields=exc.fields) from exc

        key_ref = ""
        if existing is not None and existing.provider == provider:
            key_ref = existing.api_key_ref
        if api_key_env:
            key_ref = f"env://{api_key_env}"
        elif api_key:
            key_ref, secret_path = self._write_secret(session_id, api_key)
            created_secrets.append(secret_path)
        elif not key_ref:
            key_ref = ""

        endpoint_pricing: dict[str, Any] = {}
        model_pricing: dict[str, Any] = {}
        if existing is not None and existing.provider == provider:
            try:
                endpoint_obj = self.store.get_endpoint(existing.endpoint_id)
                endpoint_pricing = dict(endpoint_obj.pricing)
                for item in endpoint_obj.models:
                    if item.model_id == existing.model_id:
                        model_pricing = dict(item.pricing)
                        break
            except NotFound:
                pass
        model_info = ModelInfo(
            model_id=model_id,
            label=(existing.label if existing is not None else model_id) or model_id,
            pricing=model_pricing,
        )
        endpoint = ModelEndpoint(
            endpoint_id=new_id("mep"),
            project_id=project_id,
            provider=provider,
            base_url=base_url,
            api_key_ref=key_ref,
            label=str(payload.get("provider") or preset.get("label") or provider),
            models=[model_info],
            pricing=endpoint_pricing,
        )
        self.store.save_endpoint(endpoint)
        resolved = self.store.resolve_model(
            f"{endpoint.endpoint_id}::{model_id}", project_id
        )
        return self._selection_model(
            resolved,
            request_model_ref=model_ref,
            api_key_env=api_key_env,
        )

    def _selection_model(
        self, model: ModelRef, *, request_model_ref: str, api_key_env: str = ""
    ) -> dict[str, Any]:
        env_name = ""
        if model.api_key_ref.startswith("env://"):
            env_name = model.api_key_ref[len("env://") :]
        elif api_key_env:
            env_name = api_key_env
        return {
            "ref": f"{model.endpoint_id}::{model.model_id}",
            "request_model_ref": request_model_ref,
            "endpoint_id": model.endpoint_id,
            "model_id": model.model_id,
            "label": model.label or model.model_id,
            "provider": model.provider,
            "base_url": model.base_url,
            "price_known": model.price_known,
            "cost_status": model.cost_status,
            "input_per_1m": model.input_per_1m,
            "output_per_1m": model.output_per_1m,
            "pricing_source": model.pricing_source,
            "api_key_ref": model.api_key_ref,
            "api_key_env": env_name,
            "key_present": bool(self.settings.api_key_for(model.api_key_ref)),
        }

    # -- start helpers ----------------------------------------------------

    def _source_for(self, record: dict[str, Any], *, on_phase=None):
        source = None
        if record.get("source_id"):
            try:
                source = self.store.get_source(record["source_id"])
            except NotFound:
                source = None
            if source is not None and source.local_path:
                if not Path(source.local_path).exists():
                    source = None
        if source is not None:
            if on_phase is not None:
                try:
                    on_phase("resolving", f"using cached source {source.source_id}")
                except Exception:
                    pass
            return source
        request = record["request"]
        return self.context.onboarding.resolve_source(
            project_id=record["project_id"],
            repo_url=request["repo_url"],
            commit=request.get("commit", ""),
            subdir=request.get("subdir", "."),
            on_phase=on_phase,
        )

    def _harness_for(self, record: dict[str, Any], source):
        harness = None
        if record.get("harness_manifest_id"):
            try:
                candidate = self.store.get_harness(record["harness_manifest_id"])
            except NotFound:
                candidate = None
            if candidate is not None and candidate.status in {
                ManifestStatus.GATED,
                ManifestStatus.FROZEN,
            }:
                harness = candidate
        if harness is None:
            request = record["request"]
            agent_run, harness = self.context.onboarding.start_scan(
                source_id=source.source_id,
                benchmark_family=str(request.get("benchmark_family") or "terminal-bench"),
                assistant=str(request.get("assistant_harness") or "builtin"),
            )
            return harness, agent_run.agent_run_id, self._gates(harness)
        return harness, record.get("agent_run_id", ""), self._gates(harness)

    def _gates(self, harness: Any) -> Optional[dict[str, Any]]:
        report = getattr(harness, "gate_report", None)
        if not report:
            return None
        return {
            "verdict": report.get("verdict"),
            "checks": list(report.get("checks") or []),
        }

    def _gate_conflict(self, harness: Any) -> Conflict:
        checks = list((getattr(harness, "gate_report", None) or {}).get("checks") or [])
        fields: dict[str, str] = {
            "harness_manifest_id": harness.manifest_id,
            "harness_status": harness.status.value,
        }
        failing = [check for check in checks if check.get("status") != "pass"]
        for check in failing:
            gate_id = str(check.get("id") or "unknown")
            fields[f"gate:{gate_id}"] = f"{check.get('status')}: {check.get('detail', '')}"[:500]
        if failing:
            detail = "onboarding gates did not pass: " + "; ".join(
                f"{check.get('id')}={check.get('status')} ({check.get('detail', '')})"
                for check in failing
            )
        else:
            reason = (
                getattr(harness, "unsupported_reason", "")
                or "; ".join(getattr(harness, "unresolved", []) or [])
                or "no gate report was produced"
            )
            fields["reason"] = str(reason)[:500]
            detail = f"harness is {harness.status.value}: {reason}"
        return Conflict(detail, fields=fields)

    # -- lifecycle helpers ------------------------------------------------

    def _audit_session(
        self,
        record: dict[str, Any],
        kind: str,
        *,
        actor: str = "local",
        actor_type: str = "user",
        detail: str = "",
        data: Optional[dict[str, Any]] = None,
    ) -> Any:
        """Append one durable audit event under the session's event stream.

        The setup session shares the existing event store/JSONL mirror used by
        the worker (``setup-<session_id>``). It is not a run, so retention
        never treats the stream as run evidence.
        """
        payload = {
            "session_id": record["session_id"],
            "project_id": record["project_id"],
            "detail": detail,
            **dict(data or {}),
        }
        return self.store.append_event(
            f"setup-{record['session_id']}",
            kind,
            payload,
            actor={"type": actor_type or "user", "id": actor or "local"},
        )

    def _preserve_model_key(
        self,
        model: dict[str, Any],
        old_model: dict[str, Any],
        *,
        project_id: str,
        patch: dict[str, Any],
        api_key_env: str,
    ) -> dict[str, Any]:
        """Carry a stored key reference onto a changed model selection.

        Editing a model id must not silently drop a key the session already
        owns (or a shared provider secret). Only reuse it when the provider and
        base URL are unchanged and the user did not supply a new key or env
        name; credentials are never copied into the session record.
        """
        ref = str(old_model.get("api_key_ref") or "")
        if not ref:
            return model
        if "api_key" in patch or "api_key_env" in patch:
            return model
        if str(model.get("endpoint_id") or "") == str(old_model.get("endpoint_id") or ""):
            return model
        if str(model.get("provider") or "") != str(old_model.get("provider") or ""):
            return model
        if str(model.get("base_url") or "") != str(old_model.get("base_url") or ""):
            return model
        try:
            endpoint = self.store.get_endpoint(str(model["endpoint_id"]))
        except NotFound:
            return model
        if endpoint.api_key_ref == ref:
            return model
        endpoint.api_key_ref = ref
        self.store.save_endpoint(endpoint)
        refreshed = self.store.resolve_model(str(model["ref"]), project_id)
        return self._selection_model(
            refreshed,
            request_model_ref=str(model.get("request_model_ref") or ""),
            api_key_env=api_key_env,
        )

    def _sweep_owned_endpoint(
        self, record: dict[str, Any], *, keep_endpoint_id: str = ""
    ) -> dict[str, bool]:
        """Remove a session-owned endpoint replaced by an edit, when unshared."""
        request = dict(record.get("request") or {})
        model = dict((record.get("selection") or {}).get("model") or {})
        endpoint_id = str(model.get("endpoint_id") or "")
        key_ref = str(model.get("api_key_ref") or "")
        owned = bool(model.get("owned", request.get("model_overrides")))
        endpoint_deleted = False
        if (
            owned
            and endpoint_id
            and endpoint_id != keep_endpoint_id
            and not self.store.setup_sessions_using_endpoint(
                endpoint_id, exclude_session=record["session_id"]
            )
        ):
            endpoint_deleted = self.store.delete_endpoint(endpoint_id)
        secret_deleted = self._delete_secret_if_unreferenced(
            record["session_id"], key_ref
        )
        return {
            "endpoint_deleted": endpoint_deleted,
            "secret_deleted": secret_deleted,
        }

    def _delete_secret_if_unreferenced(self, session_id: str, key_ref: str) -> bool:
        """Remove a session-scoped secret file only when nothing else uses it.

        Files under ``secrets/setup/*.key`` are written for one owning session,
        but a duplicate may reference the same path through its resolved
        endpoint instead of copying the value. The file is therefore deleted
        only after the endpoint and every session reference are gone; shared
        provider secrets (``env://``, another safe ref) are never touched.
        """
        prefix = "secret-file://secrets/setup/"
        if not key_ref.startswith(prefix):
            return False
        name = key_ref[len(prefix) :]
        if not re.fullmatch(r"[A-Za-z0-9_-]+\.key", name):
            return False
        if self.store.endpoints_using_key_ref(key_ref):
            return False
        if self.store.setup_sessions_using_key_ref(
            key_ref, exclude_session=session_id
        ):
            return False
        path = self.settings.home / "secrets" / "setup" / name
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return False

    # -- secret files -----------------------------------------------------

    def _write_secret(self, session_id: str, value: str) -> tuple[str, Path]:
        from benchy.errors import SecretError
        from benchy.secrets import write_secret_file

        relative = Path("secrets") / "setup" / f"{session_id}.key"
        try:
            path = write_secret_file(str(relative), value, home=self.settings.home)
        except SecretError as exc:
            raise ValidationError(str(exc)) from exc
        return f"secret-file://secrets/setup/{session_id}.key", path

    # -- public serialization --------------------------------------------

    def _benchmark_visible(self, benchmark: Any, project_id: str) -> bool:
        return (
            benchmark.project_id == project_id
            or benchmark.source.startswith("benchy://")
            or benchmark.project_id == "benchy:builtin"
        )

    def _endpoint_public(self, endpoint: ModelEndpoint) -> dict[str, Any]:
        ref = endpoint.api_key_ref
        env_name = ref[len("env://") :] if ref.startswith("env://") else ""
        key_present = bool(self.settings.api_key_for(ref))
        return {
            "endpoint_id": endpoint.endpoint_id,
            "provider": endpoint.provider,
            "label": endpoint.label,
            "base_url": endpoint.base_url,
            "key_present": key_present,
            "key_source": self._key_source(ref),
            "key_required": endpoint.provider != "benchy-fake",
            "api_key_env": env_name,
            "models": [
                {
                    "model_id": model.model_id,
                    "label": model.label,
                    "context_length": model.context_length,
                    "tools": model.tools,
                    "reasoning": model.reasoning,
                    "tags": list(model.tags),
                    "pricing": dict(model.pricing),
                }
                for model in endpoint.models
            ],
        }

    @staticmethod
    def _key_source(ref: str) -> str:
        from benchy.secrets import describe_secret_ref

        kind = str(describe_secret_ref(ref).get("kind") or "none")
        return "env" if kind == "secret" else kind

    def _model_public(self, endpoint: ModelEndpoint, model: ModelInfo) -> dict[str, Any]:
        pricing = dict(endpoint.pricing)
        pricing.update(model.pricing or {})
        price_known, input_rate, output_rate, cost_status = resolve_pricing(pricing)
        key_present = bool(self.settings.api_key_for(endpoint.api_key_ref))
        return {
            "ref": f"{endpoint.endpoint_id}::{model.model_id}",
            "endpoint_id": endpoint.endpoint_id,
            "provider": endpoint.provider,
            "label": endpoint.label,
            "base_url": endpoint.base_url,
            "model_id": model.model_id,
            "model_label": model.label,
            "context_length": model.context_length,
            "tools": model.tools,
            "reasoning": model.reasoning,
            "tags": list(model.tags),
            "pricing": pricing,
            "price_known": price_known,
            "cost_status": cost_status,
            "input_per_1m": input_rate,
            "output_per_1m": output_rate,
            "pricing_source": str(pricing.get("source", "unknown")),
            "key_present": key_present,
            "key_source": self._key_source(endpoint.api_key_ref),
        }

    def _public_session(self, record: dict[str, Any]) -> dict[str, Any]:
        request = dict(record.get("request") or {})
        selection = dict(record.get("selection") or {})
        model_sel = dict(selection.get("model") or {})
        key_ref = str(model_sel.pop("api_key_ref", "") or "")
        key_present = bool(self.settings.api_key_for(key_ref)) if key_ref else bool(
            model_sel.get("key_present")
        )
        model = {
            "model_ref": model_sel.get("request_model_ref", request.get("model_ref", "")),
            "endpoint_id": model_sel.get("endpoint_id", ""),
            "provider": model_sel.get("provider", request.get("provider", "")),
            "model_id": model_sel.get("model_id", ""),
            "label": model_sel.get("label", ""),
            "base_url": model_sel.get("base_url", request.get("base_url", "")),
            "price_known": bool(model_sel.get("price_known", False)),
            "cost_status": model_sel.get("cost_status", "UNKNOWN"),
            "input_per_1m": model_sel.get("input_per_1m", 0.0),
            "output_per_1m": model_sel.get("output_per_1m", 0.0),
            "pricing_source": model_sel.get("pricing_source", "unknown"),
            "api_key_env": model_sel.get("api_key_env", ""),
            "key_present": key_present,
        }
        assistant = next(
            (
                item
                for item in assistant_harness_options()
                if item["id"] == request.get("assistant_harness")
            ),
            None,
        )
        assistant_availability = _public_availability(
            assistant, str(request.get("assistant_harness", "builtin"))
        )
        source = None
        if record.get("source_id"):
            try:
                source = self.store.get_source(record["source_id"]).to_dict()
            except NotFound:
                source = None
        harness = None
        if record.get("harness_manifest_id"):
            try:
                harness_obj = self.store.get_harness(record["harness_manifest_id"])
                harness = {
                    "manifest_id": harness_obj.manifest_id,
                    "name": harness_obj.name,
                    "version": harness_obj.version,
                    "status": harness_obj.status.value,
                    "content_hash": harness_obj.content_hash,
                    "engine": harness_obj.engine,
                    "confidence": harness_obj.confidence,
                    "unresolved": list(harness_obj.unresolved),
                }
            except NotFound:
                harness = None
        gates = selection.get("gates")
        if gates is None and harness is not None:
            try:
                report = self.store.get_harness(harness["manifest_id"]).gate_report
                if report:
                    gates = {
                        "verdict": report.get("verdict"),
                        "checks": list(report.get("checks") or []),
                    }
            except NotFound:
                gates = None
        run = None
        if record.get("run_id"):
            try:
                run = self._run_public(self.store.get_run(record["run_id"]))
            except NotFound:
                run = None
        run_id = record.get("run_id") or None
        dashboard_url = f"/#/runs/{run_id}" if run_id else None
        job = self.store.get_setup_job_for_session(record["session_id"])
        job_public = self._job_public(job) if job is not None else None
        benchmark_version_ids = [
            str(item.get("benchmark_version_id"))
            for item in (selection.get("benchmarks") or [])
            if item.get("benchmark_version_id")
        ]
        resolution = dict(selection.get("concurrency_resolution") or {})
        concurrency_values = dict(selection.get("concurrency") or {})
        max_trials = int(
            concurrency_values.get("max_trials")
            or resolution.get("concurrency")
            or request.get("concurrency")
            or 0
        )
        max_per_node = int(concurrency_values.get("max_per_node") or max_trials or 0)
        if not resolution:
            resolution = {
                "source": "explicit" if max_trials else "default",
                "provenance": "explicit" if max_trials else "default",
                "reason": "concurrency was recorded before provenance tracking",
                "recommended": None,
                "recommendation_reason": "",
                "capped_by": "",
                "explicit": max_trials or None,
                "requested": max_trials or None,
                "default": max_trials or 0,
                "blocked": False,
                "warnings": [],
                "capacity": {},
            }
        immutable = bool(run_id) or str(record.get("status")) in {"starting", "started"}
        concurrency_payload = {
            **resolution,
            "concurrency": max_trials,
            "max_trials": max_trials,
            "max_per_node": max_per_node,
            "run_id": run_id,
            "immutable": immutable,
            "applied_to": "run.spec.concurrency",
            "worker_concurrency_changed": False,
        }
        if immutable:
            concurrency_payload["immutable_reason"] = (
                "the run is planned or running; its sealed spec keeps this value"
            )
        warnings: list[str] = list(request.get("warnings") or [])
        if assistant and not assistant["builtin"] and not assistant["installed"]:
            warnings.append(
                f"{assistant['label']} is not installed on this host; onboarding "
                "will record the selection and use the deterministic scanner "
                "(no assistant command runs)."
            )
        if request.get("api_key_env") and request.get("api_key_provided"):
            warnings.append(
                "api_key_env takes precedence; the supplied api_key was not stored"
            )
        if model.get("price_known") is False:
            warnings.append(
                "model price is unknown; cost is reported as unknown and token caps "
                "enforce the budget"
            )
        if (
            request.get("api_key_env")
            and not os.environ.get(str(request["api_key_env"]), "").strip()
            and not key_present
        ):
            warnings.append(
                f"api_key_env {request['api_key_env']} is not set in the server environment"
            )
        warnings = list(dict.fromkeys(warnings))
        return {
            "schema_version": SCHEMA_VERSION,
            "session_id": record["session_id"],
            "project_id": record["project_id"],
            "status": record["status"],
            "created_at": record["created_at"],
            "updated_at": record["updated_at"],
            "repo": {
                "repo_url": request.get("repo_url", ""),
                "commit": request.get("commit", ""),
                "subdir": request.get("subdir", "."),
                "resolved_commit": (source or {}).get("commit", ""),
                "source_id": record.get("source_id") or None,
            },
            "benchmark_version_ids": benchmark_version_ids,
            "benchmarks": list(selection.get("benchmarks") or []),
            "scope": request.get("scope", "full"),
            "requested_task_ids": list(request.get("task_ids") or []),
            "selected_tasks": list(selection.get("selected_tasks") or []),
            "selected_task_ids": _dedupe(
                [
                    str(row.get("task_id"))
                    for row in (selection.get("selected_tasks") or [])
                    if row.get("task_id")
                ]
            ),
            "trials_per_task": int(request.get("trials_per_task") or 1),
            "verification_repeats": int(request.get("verification_repeats") or 2),
            "budget": {
                "max_usd": request.get("max_usd"),
                "max_wall_clock_s": request.get("max_wall_clock_s"),
            },
            "concurrency": concurrency_payload,
            "model": model,
            "assistant_harness": assistant
            or {
                "id": request.get("assistant_harness", "builtin"),
                "label": request.get("assistant_harness", "builtin"),
                "installed": False,
                "executable": "",
                "path": None,
                "builtin": request.get("assistant_harness") == "builtin",
                "selection_hint": "",
            },
            "assistant_availability": assistant_availability,
            "warnings": warnings,
            "progress": self._progress(record, run, job),
            "job": job_public,
            "actions": self._actions(record, job),
            "linked": {
                "source_id": record.get("source_id") or None,
                "harness_manifest_id": record.get("harness_manifest_id") or None,
                "agent_run_id": record.get("agent_run_id") or None,
                "run_id": run_id,
                "dashboard_url": dashboard_url,
            },
            "run_id": run_id,
            "dashboard_url": dashboard_url,
            "started": bool(run_id),
            "source_id": record.get("source_id") or None,
            "harness_manifest_id": record.get("harness_manifest_id") or None,
            "agent_run_id": record.get("agent_run_id") or None,
            "source": source,
            "harness": harness,
            "gates": gates,
            "run": run,
            "error": record.get("error") or None,
        }

    def _public_summary(self, record: dict[str, Any]) -> dict[str, Any]:
        data = self._public_session(record)
        return {
            "schema_version": SCHEMA_VERSION,
            "session_id": data["session_id"],
            "project_id": data["project_id"],
            "status": data["status"],
            "created_at": data["created_at"],
            "updated_at": data["updated_at"],
            "repo": data["repo"],
            "benchmark_version_ids": data["benchmark_version_ids"],
            "scope": data["scope"],
            "assistant_harness": data["assistant_harness"],
            "assistant_availability": data["assistant_availability"],
            "model": {
                key: data["model"].get(key)
                for key in (
                    "model_ref",
                    "endpoint_id",
                    "provider",
                    "model_id",
                    "base_url",
                    "key_present",
                )
            },
            "trials_per_task": data["trials_per_task"],
            "verification_repeats": data["verification_repeats"],
            "concurrency": {
                key: data["concurrency"].get(key)
                for key in (
                    "max_trials",
                    "max_per_node",
                    "source",
                    "provenance",
                    "reason",
                    "recommended",
                    "explicit",
                    "immutable",
                )
            },
            "run_id": data["run_id"],
            "dashboard_url": data["dashboard_url"],
            "started": data["started"],
            "source_id": data["source_id"],
            "harness_manifest_id": data["harness_manifest_id"],
            "agent_run_id": data["agent_run_id"],
            "progress": data["progress"],
            "job": data["job"],
            "actions": data["actions"],
            "linked": data["linked"],
            "error": data["error"],
        }

    def _actions(
        self, record: dict[str, Any], job: Optional[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Server-owned edit/duplicate/delete/retry/cancel affordances.

        The UI renders these reasons instead of guessing; the API enforces the
        same rules, so a stale page cannot perform an illegal transition.
        """
        status = str(record.get("status") or "")
        run_id = str(record.get("run_id") or "")
        active = bool(job and job.get("status") in {"queued", "running"})

        def item(allowed: bool, reason: str = "") -> dict[str, Any]:
            return {"allowed": bool(allowed), "reason": "" if allowed else reason}

        edit_reason = (
            "setup already produced a run; create a new session to change inputs"
            if run_id
            else f"only draft or failed sessions are editable (this is {status})"
        )
        delete_reason = (
            "setup already produced a run; delete the run instead"
            if run_id
            else f"only draft or failed sessions are deletable (this is {status})"
        )
        retry_reason = (
            "retry is available only for a failed or cancelled start"
            if status not in RETRYABLE_STATUSES
            else ""
        )
        cancel_reason = (
            "the setup already produced a run; cancel the run instead"
            if run_id
            else "there is no queued or running setup job to cancel"
        )
        return {
            "edit": item(status in EDITABLE_STATUSES and not run_id and not active, edit_reason),
            "duplicate": item(True),
            "delete": item(
                status in DELETABLE_STATUSES and not run_id and not active, delete_reason
            ),
            "retry": item(
                status in RETRYABLE_STATUSES and not run_id and not active, retry_reason
            ),
            "start": item(
                not run_id and not active and status in STARTABLE_STATUSES,
                "the session already has a run or an active setup job",
            ),
            "cancel": item(active, cancel_reason),
        }

    def _job_public(self, job: dict[str, Any]) -> dict[str, Any]:
        """Public job shape: durable phase, timestamps, and error detail."""
        return {
            "job_id": job["job_id"],
            "session_id": job["session_id"],
            "status": job["status"],
            "phase": job["phase"],
            "phase_detail": job["phase_detail"],
            "attempt": job["attempt"],
            "max_attempts": job["max_attempts"],
            "cancel_requested": bool(job["cancel_requested"]),
            "cancel_reason": job["cancel_reason"],
            "created_at": job["created_at"],
            "updated_at": job["updated_at"],
            "started_at": job["started_at"],
            "finished_at": job["finished_at"],
            "error": job["error"] or None,
            "result": dict(job["result"] or {}),
            "phases": list(job["phases"] or []),
        }

    def _progress(
        self,
        record: dict[str, Any],
        run: Optional[dict[str, Any]],
        job: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        request = record.get("request") or {}
        selection = record.get("selection") or {}
        selected_tasks = list(selection.get("selected_tasks") or [])
        trials_per_task = max(1, int(request.get("trials_per_task") or 1))
        total_trials = len(selected_tasks) * trials_per_task
        counts: dict[str, int] = {}
        finished = 0
        totals = {
            "trials": 0,
            "passed": 0,
            "failed": 0,
            "excluded": 0,
            "scored": 0,
            "cost_usd": 0.0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "unknown_price_calls": 0,
        }
        if run is not None:
            plan = run.get("plan") or {}
            if plan.get("trials"):
                total_trials = int(plan["trials"])
            run_id = run.get("run_id")
            if run_id:
                for trial in self.store.list_trials(run_id):
                    counts[trial.state.value] = counts.get(trial.state.value, 0) + 1
                    if trial.state in TERMINAL_TRIAL_STATES:
                        finished += 1
                    if trial.excluded:
                        totals["excluded"] += 1
                    elif trial.verdict is not None:
                        totals["scored"] += 1
                        if trial.verdict.value == "PASS":
                            totals["passed"] += 1
                        elif trial.verdict.value == "FAIL":
                            totals["failed"] += 1
            totals.update(run.get("totals") or {})

        status = str(record.get("status") or "draft")
        error = record.get("error") or {}
        job = job or {}
        job_status = job.get("status")
        cancel_requested = bool(job.get("cancel_requested"))
        if run is not None:
            run_status = str(run.get("status") or "")
            phase = {
                RunStatus.DRAFT.value: "run_created",
                RunStatus.PLANNED.value: "run_planned",
                RunStatus.QUEUED.value: "queued",
                RunStatus.RUNNING.value: "running",
                RunStatus.PAUSED.value: "paused",
                RunStatus.COMPLETED.value: "completed",
                RunStatus.FAILED.value: "failed",
                RunStatus.CANCELLED.value: "cancelled",
            }.get(run_status, "started")
            terminal_run = run_status in {item.value for item in TERMINAL_RUN_STATES}
            percent = 100 if terminal_run else int(
                round(100 * finished / max(1, total_trials))
            )
            message = {
                "run_created": "run record created; planning is pending",
                "run_planned": "run is planned and ready to start",
                "queued": "run is queued for the worker",
                "running": "run is executing trials",
                "paused": "run is paused",
                "completed": "run completed",
                "failed": "run failed",
                "cancelled": "run was cancelled",
            }.get(phase, "run started")
        elif job_status in {"queued", "running"}:
            phase = str(job.get("phase") or "queued")
            percent = SETUP_PHASE_PERCENT.get(phase, 0)
            run_status = None
            message = str(
                job.get("phase_detail")
                or SETUP_PHASE_MESSAGE.get(phase, "setup job is queued")
            )
            if cancel_requested:
                message = (
                    f"cancel requested; {message}. The job stops at the next "
                    "phase boundary."
                )
        elif job_status == "cancelled" or status == "cancelled":
            phase = "cancelled"
            percent = 0
            run_status = None
            message = str(error.get("detail") or "setup was cancelled")
        elif status == "failed" or job_status == "failed":
            phase = "failed"
            percent = 0
            run_status = None
            message = str(
                (job.get("error") or error).get("detail") or "setup start failed"
            )
        elif status == "starting":
            # A start flag without a job row is a crash between the two writes;
            # report it as a queued job rather than an invented phase.
            phase = "queued"
            percent = 0
            run_status = None
            message = "setup job is queued"
        else:
            phase = "draft"
            percent = 0
            run_status = None
            message = "setup session is ready to start"

        return {
            "phase": phase,
            "percent": max(0, min(100, percent)),
            "message": message,
            "run_status": run_status,
            "job_status": job_status,
            "cancel_requested": cancel_requested,
            "trials_total": total_trials,
            "trials_finished": finished,
            "trial_counts": counts,
            "totals": totals,
        }

    def _run_public(self, run: Any) -> dict[str, Any]:
        from benchy.api import _run_public

        return _run_public(self.context, run)
