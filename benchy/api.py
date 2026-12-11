"""FastAPI control plane + SSE + static web.

Rules enforced here: one schema source (Pydantic/OpenAPI), problem+json errors,
idempotency on mutations, pagination on lists, and SSE backed by the event store.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask

from benchy import __version__, build_info
from benchy.assistant_ops import incident_trace_view
from benchy.benchmarks import register_local_suite, register_terminal_bench
from benchy.config import Settings
from benchy.context import AppContext
from benchy.costing import (
    CostStatus,
    combine_statuses,
    display_cost,
    resolve_pricing,
)
from benchy.demo import ensure_demo_harness, start_demo_run
from benchy.domain import Action, Budget, ModelRef, Run, run_provenance
from benchy.errors import BenchyError, Conflict, NotFound, ValidationError
from benchy.hashing import canonical_json, sha256_json
from benchy.http_security import (
    HttpSecurityConfig,
    RequestRateLimiter,
    check_csrf,
    client_key,
    is_rate_limit_exempt,
    rate_limited_error,
    security_headers,
)
from benchy.ids import new_id
from benchy.onboarding.assistant import redact_secrets
from benchy.preflight import preflight
from benchy.states import ActionStatus, ActionType, ManifestStatus, RunStatus, TrialState
from benchy.store import Store
from benchy.system_health import SystemHealthService

API = "/api/v1"
WEB_ROOT = Path(__file__).parent / "web"


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectIn(Strict):
    name: str = "default"


class SourceIn(Strict):
    project_id: Optional[str] = None
    repo_url: str
    commit: str = ""
    subdir: str = "."


class ScanIn(Strict):
    source_id: str
    benchmark_family: str = "terminal-bench"
    hints: dict[str, Any] = Field(default_factory=dict)


class FreezeIn(Strict):
    reason: str = "all required gates passed"


class RetryGatesIn(Strict):
    reason: str = "manual manifest edit"
    manifest: Optional[dict[str, Any]] = None


class ArmIn(Strict):
    benchmark_version_id: Optional[str] = None
    model_ids: list[str] = Field(default_factory=list)
    model_id: Optional[str] = None


class RunIn(Strict):
    project_id: Optional[str] = None
    harness_manifest_id: str
    benchmark_version_id: str
    arms: list[ArmIn] = Field(default_factory=list)
    task_ids: list[str]
    trials_per_task: int = 1
    budget: dict[str, Any] = Field(default_factory=dict)
    concurrency: dict[str, Any] = Field(default_factory=dict)
    retries: dict[str, Any] = Field(default_factory=dict)
    verification: dict[str, Any] = Field(default_factory=dict)
    baseline_run_id: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ReasonIn(Strict):
    reason: str = "user action"


class PreflightIn(Strict):
    project_id: Optional[str] = None
    benchmark_version_id: str
    arms: list[ArmIn] = Field(default_factory=list)
    task_ids: list[str] = Field(default_factory=list)
    trials_per_task: int = 1
    budget: dict[str, Any] = Field(default_factory=dict)


class RetryTrialIn(Strict):
    trial_id: str
    reason: str = "manual retry"


class RerunVerifyIn(Strict):
    repeats: int = 2


class ActionIn(Strict):
    type: str
    trial_id: Optional[str] = None
    task_id: Optional[str] = None
    reason: str
    payload: dict[str, Any] = Field(default_factory=dict)
    # Local-first identity: the API has no login, so the approver name is
    # asserted by the caller and recorded verbatim (redacted and bounded) in
    # the action actor. It is never used for authorization.
    actor: Optional[str] = Field(default=None, max_length=120)
    # Optional link to the assistant incident whose recommendation this action
    # approves. It is recorded on the action for audit and validated against
    # the run; the incident itself is never mutated.
    incident_id: Optional[str] = Field(default=None, max_length=100)


class EndpointIn(Strict):
    project_id: Optional[str] = None
    provider: str = "openai-compatible"
    base_url: str = ""
    label: str = ""
    api_key_env: str = ""
    api_key_ref: str = ""
    models: list[dict[str, Any]] = Field(default_factory=list)
    model_id: str = ""
    pricing: dict[str, Any] = Field(default_factory=dict)


class RotateKeyIn(Strict):
    api_key: str = Field(default="", repr=False)
    api_key_env: str = ""
    api_key_ref: str = ""
    reason: str = "rotate endpoint key"


class ProviderTestIn(Strict):
    """Test-connection inputs. ``api_key`` is a value for this probe only."""

    endpoint_id: str = ""
    provider: str = ""
    model_id: str = ""
    model_ref: str = ""
    base_url: str = ""
    api_key: str = Field(default="", repr=False)
    api_key_env: str = ""
    timeout_s: float = Field(10.0, ge=1.0, le=60.0)


class ModelPreflightIn(Strict):
    model_ref: str = Field(min_length=1, max_length=500)
    task_count: int = Field(0, ge=0, le=100_000)
    full_run: Optional[bool] = None


class RegisterBenchmarkIn(Strict):
    name: str
    source: str = ""
    # Empty means "derive from task.toml metadata" for Terminal-Bench and
    # "internal" for a local suite. It is never a placeholder license.
    license: str = ""
    verifier_mode: str = "patch"
    version: str = "1.0.0"
    terminal_bench: bool = False
    task_dirs: list[str] = Field(default_factory=list)
    description: str = ""
    build_images: bool = True
    # Async jobs are the UI default; the synchronous path remains for scripts.
    async_job: bool = False
    image_cache: Optional[Literal["reuse", "rebuild"]] = None
    image_visibility: Optional[Literal["local", "private"]] = None
    image_namespace: str = ""


class HandoffIn(Strict):
    repo_url: str
    commit: str = ""
    subdir: str = "."
    benchmark_version_id: str = ""
    task_ids: list[str] = Field(default_factory=list)
    model_refs: list[str] = Field(default_factory=list)
    arms: list[ArmIn] = Field(default_factory=list)
    benchmark_family: str = "terminal-bench"
    freeze: bool = True
    trials_per_task: int = 1
    verification_repeats: int = 2
    metadata: dict[str, Any] = Field(default_factory=dict)
    wait: bool = True
    timeout_s: float = 600.0


class SetupSessionIn(Strict):
    project_id: Optional[str] = None
    repo_url: str
    commit: str = ""
    subdir: str = "."
    benchmark_version_ids: list[str] = Field(min_length=1)
    scope: Literal["full", "subset"] = "full"
    task_ids: list[str] = Field(default_factory=list)
    model_ref: str
    provider: str = ""
    base_url: str = ""
    api_key: str = Field(default="", repr=False)
    api_key_env: str = ""
    assistant_harness: Literal["claude-code", "codex", "opencode", "builtin"] = "builtin"
    benchmark_family: str = "terminal-bench"
    trials_per_task: int = Field(1, ge=1, le=50)
    verification_repeats: int = Field(2, ge=1, le=10)
    max_usd: Optional[float] = Field(None, gt=0)
    max_wall_clock_s: Optional[int] = Field(None, ge=1, le=7 * 24 * 3600)
    # Auto-concurrency: omit to use the /system/capacity recommendation.
    concurrency: Optional[int] = Field(None, ge=1, le=64)
    auto_start: bool = False


class SetupStartIn(Strict):
    reason: str = "guided setup"
    actor: Optional[str] = Field(default=None, max_length=120)


class SetupCancelIn(Strict):
    reason: str = "cancelled by user"
    actor: Optional[str] = Field(default=None, max_length=120)


class SetupDuplicateIn(Strict):
    reason: str = "duplicate setup session"
    actor: Optional[str] = Field(default=None, max_length=120)


class SetupSessionPatchIn(Strict):
    """Editable setup inputs. Omitted fields keep their saved value."""

    repo_url: Optional[str] = None
    commit: Optional[str] = None
    subdir: Optional[str] = None
    benchmark_version_ids: Optional[list[str]] = None
    scope: Optional[Literal["full", "subset"]] = None
    task_ids: Optional[list[str]] = None
    model_ref: Optional[str] = None
    provider: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = Field(default=None, repr=False)
    api_key_env: Optional[str] = None
    assistant_harness: Optional[
        Literal["claude-code", "codex", "opencode", "builtin"]
    ] = None
    benchmark_family: Optional[str] = None
    trials_per_task: Optional[int] = Field(None, ge=1, le=50)
    verification_repeats: Optional[int] = Field(None, ge=1, le=10)
    max_usd: Optional[float] = Field(None, gt=0)
    max_wall_clock_s: Optional[int] = Field(None, ge=1, le=7 * 24 * 3600)
    concurrency: Optional[int] = Field(None, ge=1, le=64)
    use_recommendation: bool = False
    actor: Optional[str] = Field(default=None, max_length=120)


class SetupConcurrencyIn(Strict):
    concurrency: Optional[int] = Field(None, ge=1, le=64)
    use_recommendation: bool = False


class ProposalActionIn(Strict):
    reason: str = "human review"


class IncidentDecisionIn(Strict):
    reason: str = "human review"
    actor: Optional[str] = Field(default=None, max_length=120)


class IncidentIn(Strict):
    run_id: str = Field(min_length=1, max_length=200)
    trial_id: Optional[str] = Field(default=None, max_length=200)
    task_id: Optional[str] = Field(default=None, max_length=300)
    assistant_harness: Optional[
        Literal["claude-code", "codex", "opencode", "builtin", "deterministic"]
    ] = None
    model: Optional[str] = Field(default=None, max_length=300)
    base_url: Optional[str] = Field(default=None, max_length=1500)
    focus: Optional[str] = Field(default=None, max_length=1000)


class SettingsIn(Strict):
    max_workers: Optional[int] = None
    sim_delay: Optional[float] = None
    demo_mode: Optional[bool] = None


class CapacityApplyIn(Strict):
    max_workers: Optional[int] = Field(default=None, ge=1, le=64)
    # Dashboard-friendly alias for max_workers; max_workers wins if both are set.
    concurrency: Optional[int] = Field(default=None, ge=1, le=64)
    # Applying a recommendation (no explicit value) requires confirmation.
    confirm: bool = False
    reason: str = "apply recommended local concurrency"


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def _clean_actor(value: Optional[str]) -> str:
    """Normalize a self-asserted local approver name for audit storage."""
    text = " ".join(redact_secrets(str(value or "")).split())
    return text[:120] or "local"


def _recommended_action(
    incident: Any,
    action_type: str,
    trial_id: Optional[str],
    task_id: Optional[str],
) -> dict[str, Any]:
    """Return the incident recommendation an approval is allowed to execute.

    Approving an incident is not a free-form run action: the action type and
    target must match a stored recommendation. Unknown types and mismatched
    targets are refused instead of being silently executed.
    """
    recommended = [
        dict(item)
        for item in ((incident.diagnosis or {}).get("recommended_actions") or [])
        if isinstance(item, dict)
    ]
    normalized = "RESTART_TRIAL" if action_type == "RETRY_TRIAL" else action_type
    for item in recommended:
        item_type = str(item.get("type") or "").upper()
        item_type = "RESTART_TRIAL" if item_type == "RETRY_TRIAL" else item_type
        if item_type != normalized:
            continue
        if trial_id and item.get("trial_id") and item["trial_id"] != trial_id:
            continue
        if task_id and item.get("task_id") and item["task_id"] != task_id:
            continue
        return item
    raise ValidationError(
        f"action {action_type} is not recommended by incident {incident.incident_id}",
        fields={"incident_id": incident.incident_id, "type": action_type},
    )


def _run_public(context: AppContext, run: Run) -> dict[str, Any]:
    data = run.to_dict()
    # The console badges a run as a fixture/demo/planted probe from this one
    # derived flag, so the badge cannot drift from the report header.
    provenance = run_provenance(run)
    data["measurement"] = provenance["measurement"]
    data["provenance"] = provenance
    trials = context.store.list_trials(run.run_id)
    counts: dict[str, int] = {}
    for trial in trials:
        counts[trial.state.value] = counts.get(trial.state.value, 0) + 1
    passed = sum(1 for t in trials if t.verdict and t.verdict.value == "PASS" and not t.excluded)
    failed = sum(1 for t in trials if t.verdict and t.verdict.value == "FAIL" and not t.excluded)
    excluded = sum(1 for t in trials if t.excluded)
    data["trial_counts"] = counts
    unknown_price_calls = sum(
        int((t.verification or {}).get("gateway", {}).get("unknown_price_calls", 0))
        for t in trials
    )
    unknown_usage_calls = sum(
        int((t.verification or {}).get("gateway", {}).get("unknown_usage_calls", 0))
        for t in trials
    )
    gateway_calls = sum(
        int((t.verification or {}).get("gateway", {}).get("calls", 0)) for t in trials
    )
    called_trials = [
        t
        for t in trials
        if int((t.verification or {}).get("gateway", {}).get("calls", 0)) > 0
    ]
    cost_status = (
        combine_statuses([t.cost_status for t in called_trials])
        if called_trials
        else combine_statuses([arm.model.cost_status for arm in run.spec.arms])
    )
    if unknown_price_calls or unknown_usage_calls:
        cost_status = CostStatus.UNKNOWN.value
    observed_cost = round(sum(t.cost_usd for t in trials), 6)
    prompt_tokens = sum(t.prompt_tokens for t in trials)
    completion_tokens = sum(t.completion_tokens for t in trials)
    budget = run.spec.budget
    data["totals"] = {
        "trials": len(trials),
        "passed": passed,
        "failed": failed,
        "excluded": excluded,
        "scored": passed + failed,
        "cost_usd": observed_cost,
        "cost_status": cost_status,
        "cost_display": display_cost(observed_cost, cost_status),
        "usd_is_lower_bound": cost_status == CostStatus.UNKNOWN.value,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "calls": gateway_calls,
        "unknown_price_calls": unknown_price_calls,
        "unknown_usage_calls": unknown_usage_calls,
        "usage_known": unknown_usage_calls == 0,
        "budget": {
            "max_usd": budget.max_usd,
            "spent_usd": observed_cost,
            "remaining_usd": (
                round(max(0.0, float(budget.max_usd) - observed_cost), 6)
                if budget.max_usd is not None
                else None
            ),
            "usd_cap_enforceable": cost_status != CostStatus.UNKNOWN.value,
            "max_prompt_tokens": budget.max_prompt_tokens,
            "prompt_tokens": prompt_tokens,
            "remaining_prompt_tokens": max(0, int(budget.max_prompt_tokens) - prompt_tokens),
            "max_completion_tokens": budget.max_completion_tokens,
            "completion_tokens": completion_tokens,
            "remaining_completion_tokens": max(
                0, int(budget.max_completion_tokens) - completion_tokens
            ),
            "token_caps_are_hard_limit": cost_status == CostStatus.UNKNOWN.value,
        },
    }
    guardian_proposal = (run.recovery or {}).get("guardian_proposal")
    data["proposals"] = [guardian_proposal] if isinstance(guardian_proposal, dict) else []
    try:
        harness = context.store.get_harness(run.spec.harness_manifest_id)
        data["harness"] = {
            "manifest_id": harness.manifest_id,
            "name": harness.name,
            "version": harness.version,
            "content_hash": harness.content_hash,
            "status": harness.status.value,
        }
    except BenchyError:
        data["harness"] = None
    try:
        bmv = context.store.get_benchmark_version(
            run.spec.arms[0].benchmark_version_id if run.spec.arms else ""
        )
        data["benchmark"] = {
            "benchmark_version_id": bmv.benchmark_version_id,
            "benchmark_id": bmv.benchmark_id,
            "version": bmv.version,
            "digest": bmv.digest,
            "verifier_mode": bmv.verifier_mode,
            "task_count": len(bmv.tasks),
            "license": bmv.provenance.get("license", ""),
        }
        data["benchmarks"] = []
        for bmv_id in dict.fromkeys(arm.benchmark_version_id for arm in run.spec.arms):
            item = context.store.get_benchmark_version(bmv_id)
            data["benchmarks"].append(
                {
                    "benchmark_version_id": item.benchmark_version_id,
                    "benchmark_id": item.benchmark_id,
                    "version": item.version,
                    "digest": item.digest,
                    "verifier_mode": item.verifier_mode,
                    "task_count": len(item.tasks),
                    "license": item.provenance.get("license", ""),
                }
            )
    except BenchyError:
        data["benchmark"] = None
        data["benchmarks"] = []
    data["models"] = [arm.model.to_dict() for arm in run.spec.arms]
    data["report_ready"] = bool(context.store.get_report(run.run_id)["md"])
    data["bundle"] = (run.recovery or {}).get("bundle")
    data["disk"] = (run.recovery or {}).get("disk")
    return data


def _attempt_summary(attempt: dict[str, Any]) -> dict[str, Any]:
    """The list projection of a gate attempt: no report body.

    The attempt log is append-only, so a list route that served every report
    grew without bound (45,643 bytes for a single harness with 22 attempts).
    """
    return {
        "attempt_id": attempt["attempt_id"],
        "status": attempt["status"],
        "verdict": attempt["verdict"],
        "failure_class": attempt["failure_class"],
        "attempted_at": attempt["attempted_at"],
    }


def _harness_public(
    context: AppContext, harness: Any, *, attempt_reports: bool = True
) -> dict[str, Any]:
    data = harness.to_dict()
    try:
        source = context.store.get_source(harness.source_id)
        data["source"] = source.to_dict()
    except BenchyError:
        data["source"] = None
    data["gates"] = (harness.gate_report or {}).get("checks", [])
    # The gate attempt log: the row above is the record of record, this is every
    # probe that ever ran against the same manifest content, re-probes included.
    # Only the single-harness routes carry the reports; the list route carries
    # summaries so its payload stays flat as attempts accumulate.
    attempts = context.store.list_harness_gate_attempts(harness.manifest_id)
    data["gate_attempts"] = attempts if attempt_reports else [
        _attempt_summary(attempt) for attempt in attempts
    ]
    return data


def _benchmark_public(context: AppContext, bmv: Any) -> dict[str, Any]:
    benchmark = context.store.get_benchmark(bmv.benchmark_id)
    health = context.store.task_health(bmv.benchmark_version_id)
    return {
        "benchmark": benchmark.to_dict(),
        "version": bmv.to_dict(include_tasks=False),
        "health": bmv.health,
        "task_health": health,
        "tasks": [
            {
                "task_id": task.task_id,
                "instruction": task.instruction,
                "verifier_mode": task.verifier_mode,
                "resources": task.resources,
                "metadata": {k: v for k, v in task.metadata.items() if not k.startswith("_")},
                "fingerprint": task.fingerprint,
                "health": health.get(task.task_id, {}).get("status", bmv.health),
                "health_detail": health.get(task.task_id, {}).get("detail", ""),
                "health_checks": health.get(task.task_id, {}).get("report", {}).get("checks", {}),
                "health_checked_at": health.get(task.task_id, {}).get("checked_at"),
            }
            for task in bmv.tasks
        ],
    }


def _trial_public(context: AppContext, trial: Any) -> dict[str, Any]:
    data = trial.to_dict()
    data["attempts_detail"] = [a.to_dict() for a in context.store.list_attempts(trial.trial_id)]
    data["actions"] = [
        a.to_dict() for a in context.store.list_actions(trial.run_id) if a.trial_id == trial.trial_id
    ]
    checkpoint = context.store.latest_checkpoint(trial.trial_id)
    data["checkpoint"] = checkpoint.to_dict() if checkpoint else None
    data["events"] = [
        e.to_dict()
        for e in context.store.list_events(trial.run_id, trial_id=trial.trial_id, limit=2000)
    ]
    data["artifact_index"] = [
        a
        for a in context.store.list_artifacts(trial.run_id)
        if trial.trial_id in a["name"]
    ]
    data["groups"] = [
        g.to_dict() for g in context.store.list_groups(trial.run_id) if g.trial_id == trial.trial_id
    ]
    return data


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app(
    settings: Optional[Settings] = None,
    *,
    context: Optional[AppContext] = None,
    start_worker: Optional[bool] = None,
    system_health_service: Optional[SystemHealthService] = None,
    build_identity: Optional[dict[str, Any]] = None,
) -> FastAPI:
    settings = settings or Settings.load()
    ctx = context or AppContext.create(settings, start_worker=False)
    if start_worker is None:
        start_worker = settings.auto_worker and not settings.demo_mode
    system = system_health_service or SystemHealthService(
        settings=ctx.settings,
        store=ctx.store,
        worker=ctx.worker,
        groups=ctx.groups,
        project_id=ctx.project.project_id,
    )
    # Pinned once when the app is built: /health must never shell out per
    # request, and a stale checkout is a fact about this process, not the caller.
    # `executing_identity` adds the pid, version and import time: an operator
    # must be able to tell two servers on one home apart (t_84f3c7ef).
    build = (
        build_identity
        if build_identity is not None
        else build_info.executing_identity()
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_worker and not ctx.worker.running:
            ctx.worker.start()
        try:
            yield
        finally:
            if context is None:
                ctx.close()

    app = FastAPI(
        title="Benchy API",
        version=__version__,
        description="Hands-off benchmarking and evaluation for coding agents.",
        lifespan=lifespan,
    )
    app.state.context = ctx
    app.state.system_health = system
    app.state.build_identity = build
    http_security = HttpSecurityConfig.from_settings(settings)
    rate_limiter = RequestRateLimiter(
        http_security.rate_limit_per_min, http_security.rate_limit_burst
    )
    app.state.http_security = http_security
    app.state.rate_limiter = rate_limiter

    def problem_response(request: Request, exc: BenchyError, **headers: str) -> JSONResponse:
        payload = {
            "type": f"https://benchy.dev/errors/{exc.code.lower()}",
            "title": exc.title,
            "status": exc.status,
            "detail": exc.detail,
            "instance": request.url.path,
            "code": exc.code,
            "fields": exc.fields,
        }
        verdict = getattr(exc, "verdict", None)
        if verdict:
            payload["verdict"] = verdict
        return JSONResponse(
            status_code=exc.status,
            media_type="application/problem+json",
            content=payload,
            headers=headers or None,
        )

    @app.middleware("http")
    async def request_headers(request: Request, call_next):
        path = request.url.path or "/"
        # Per-client rate limit (fail closed before auth work is done). Health
        # checks and static assets are exempt; an untrusted reverse proxy
        # header is ignored unless BENCHY_TRUST_PROXY_HEADERS is set.
        if (
            http_security.rate_limit_enabled
            and path.startswith(API)
            and not is_rate_limit_exempt(path)
        ):
            peer = getattr(getattr(request, "client", None), "host", "") or ""
            key = client_key(
                dict(request.headers),
                peer,
                trust_proxy_headers=http_security.trust_proxy_headers,
            )
            allowed, retry_after = rate_limiter.acquire(key)
            if not allowed:
                exc = rate_limited_error(retry_after)
                return problem_response(
                    request, exc, **{"Retry-After": str(int(retry_after))}
                )
        # CSRF: cross-site unsafe requests and cookie-authenticated mutations
        # need the signed double-submit pair. Header-token API clients are not
        # cookie-authenticated and are unaffected.
        try:
            check_csrf(
                method=request.method,
                headers=dict(request.headers),
                config=http_security,
            )
        except BenchyError as exc:
            return problem_response(request, exc)
        # Opt-in auth (BENCHY_AUTH_TOKEN): local-open default means no
        # enforcement unless the operator configured a token. Exempt paths
        # (health/docs) never require a token.
        try:
            from benchy.auth import AuthConfig, require_auth

            auth_config = AuthConfig.from_env()
            if auth_config.enforcement_on:
                require_auth(request, auth_config)
        except Exception as exc:  # noqa: BLE001 - auth failures are 401s
            from benchy.errors import BenchyError as _BE

            if isinstance(exc, _BE):
                return problem_response(request, exc)
            raise
        response = await call_next(request)
        response.headers.setdefault(
            "X-Request-Id", request.headers.get("X-Request-Id") or new_id("evt")
        )
        for name, value in security_headers(html=not path.startswith(API)).items():
            response.headers.setdefault(name, value)
        return response

    @app.exception_handler(BenchyError)
    async def benchy_error(request: Request, exc: BenchyError):
        payload = {
            "type": f"https://benchy.dev/errors/{exc.code.lower()}",
            "title": exc.title,
            "status": exc.status,
            "detail": exc.detail,
            "instance": request.url.path,
            "code": exc.code,
            "fields": exc.fields,
        }
        verdict = getattr(exc, "verdict", None)
        if verdict:
            payload["verdict"] = verdict
        return JSONResponse(
            status_code=exc.status,
            media_type="application/problem+json",
            content=payload,
        )

    @app.exception_handler(ValueError)
    async def value_error(request: Request, exc: ValueError):
        return JSONResponse(
            status_code=422,
            media_type="application/problem+json",
            content={
                "type": "https://benchy.dev/errors/validation",
                "title": "Validation failed",
                "status": 422,
                "detail": str(exc),
                "instance": request.url.path,
                "code": "VALIDATION_FAILED",
                "fields": {},
            },
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_error(request: Request, exc: RequestValidationError):
        fields = {}
        for error in exc.errors():
            location = ".".join(str(part) for part in error.get("loc", []) if part != "body")
            fields[location or "body"] = error.get("msg", "invalid")
        return JSONResponse(
            status_code=422,
            media_type="application/problem+json",
            content={
                "type": "https://benchy.dev/errors/validation",
                "title": "Validation failed",
                "status": 422,
                "detail": "; ".join(f"{key}: {value}" for key, value in fields.items())
                or "request body is invalid",
                "instance": request.url.path,
                "code": "VALIDATION_FAILED",
                "fields": fields,
            },
        )

    # -- middleware-ish helpers -----------------------------------------

    def idempotent(request: Request, scope: str, body: Any, action, *, status_code: int = 200):
        key = request.headers.get("Idempotency-Key") or request.headers.get("idempotency-key")
        if not key:
            return action()
        request_hash = sha256_json(body)
        existing = ctx.store.get_idempotent(key, scope, request_hash)
        if existing:
            return JSONResponse(status_code=existing["status_code"], content=existing["body"])
        result = action()
        if isinstance(result, JSONResponse):
            try:
                payload = json.loads(result.body.decode("utf-8"))
            except Exception:
                payload = {"ok": True}
            ctx.store.save_idempotent(key, scope, request_hash, payload, status_code=result.status_code)
            return result
        ctx.store.save_idempotent(key, scope, request_hash, result, status_code=status_code)
        return result

    def project_id_or_default(value: Optional[str]) -> str:
        if value:
            ctx.store.get_project(value)
            return value
        return ctx.project.project_id

    # -- health / projects / stats --------------------------------------

    @app.get(f"{API}/health")
    def health():
        backend = dict(ctx.storage_backend or {})
        return {
            "status": "ok",
            "product": "benchy",
            "version": __version__,
            "storage": backend.get("database", "sqlite"),
            "artifacts": backend.get("artifacts", "fs"),
            "storage_backend": backend,
            "runtime": ctx.groups.driver,
            "isolated": ctx.groups.isolated,
            "worker": {
                "running": ctx.worker.running,
                "holder_id": ctx.worker.holder_id,
                "node_id": ctx.worker.node_id,
                "executed": ctx.worker.executed,
            },
            "project_id": ctx.project.project_id,
            # Identity of the code this process imported. Drift is reported as
            # fields only: status stays "ok" because the watchdog restarts on a
            # non-ok health, which would loop a stale-but-healthy server.
            "build": dict(build),
            "time": time.time(),
        }

    @app.get(f"{API}/stats")
    def stats():
        runs = ctx.store.list_runs(limit=1000)
        trials = [t for run in runs for t in ctx.store.list_trials(run.run_id)]
        unknown_calls = sum(
            int((t.verification or {}).get("gateway", {}).get("unknown_price_calls", 0))
            for t in trials
        )
        unknown_usage_calls = sum(
            int((t.verification or {}).get("gateway", {}).get("unknown_usage_calls", 0))
            for t in trials
        )
        called = [
            t
            for t in trials
            if int((t.verification or {}).get("gateway", {}).get("calls", 0)) > 0
        ]
        statuses = [t.cost_status for t in called]
        for run in runs:
            statuses.extend(arm.model.cost_status for arm in run.spec.arms)
        cost_status = combine_statuses(statuses)
        if unknown_calls or unknown_usage_calls:
            cost_status = CostStatus.UNKNOWN.value
        observed_cost = round(sum(t.cost_usd for t in trials), 6)
        return {
            "runs": len(runs),
            "active_runs": sum(
                1 for run in runs if run.status in {RunStatus.RUNNING, RunStatus.QUEUED}
            ),
            "trials": len(trials),
            "passed": sum(1 for t in trials if t.verdict and t.verdict.value == "PASS"),
            "failed": sum(1 for t in trials if t.verdict and t.verdict.value == "FAIL"),
            "excluded": sum(1 for t in trials if t.excluded),
            "cost_usd": observed_cost,
            "cost_status": cost_status,
            "cost_display": display_cost(observed_cost, cost_status),
            "unknown_price_calls": unknown_calls,
            "unknown_usage_calls": unknown_usage_calls,
        }

    # -- system observation (T6; additive, read-only except capacity:apply) --

    @app.get(f"{API}/system/health")
    def system_health(project_id: Optional[str] = None):
        return system.health(project_id_or_default(project_id))

    @app.get(f"{API}/system/issues")
    def system_issues(
        project_id: Optional[str] = None,
        severity: Optional[str] = Query(
            None,
            description="critical, warning, info (comma-separated allowed)",
        ),
        limit: int = Query(100, ge=1, le=1000),
    ):
        return system.issues(
            project_id_or_default(project_id), severity=severity, limit=limit
        )

    @app.get(f"{API}/system/capacity")
    def system_capacity(
        project_id: Optional[str] = None,
        run_id: Optional[str] = None,
        per_task_cpus: Optional[float] = Query(None, gt=0),
        per_task_memory_mb: Optional[int] = Query(None, ge=1),
        requested: Optional[int] = Query(None, ge=1),
    ):
        return system.capacity(
            project_id_or_default(project_id),
            run_id=run_id,
            per_task_cpus=per_task_cpus,
            per_task_memory_mb=per_task_memory_mb,
            requested=requested,
        )

    @app.post(f"{API}/system/capacity:apply")
    def system_capacity_apply(
        request: Request,
        body: CapacityApplyIn | None = None,
        project_id: Optional[str] = None,
        run_id: Optional[str] = None,
        per_task_cpus: Optional[float] = Query(None, gt=0),
        per_task_memory_mb: Optional[int] = Query(None, ge=1),
    ):
        body = body or CapacityApplyIn()
        pid = project_id_or_default(project_id)

        def action():
            snapshot = system.capacity(
                pid,
                run_id=run_id,
                per_task_cpus=per_task_cpus,
                per_task_memory_mb=per_task_memory_mb,
            )
            requested_value = (
                body.max_workers
                if body.max_workers is not None
                else body.concurrency
            )
            if requested_value is None and not body.confirm:
                raise ValidationError(
                    "applying the recommended worker concurrency requires explicit confirmation",
                    fields={
                        "confirm": (
                            "pass confirm=true to apply the recommendation, or set an "
                            "explicit max_workers/concurrency value"
                        ),
                        "recommendation": snapshot["recommendation"]["reason"],
                    },
                )
            target = (
                int(requested_value)
                if requested_value is not None
                else int(snapshot["recommendation"]["concurrency"])
            )
            applied_from = "explicit" if requested_value is not None else "recommendation"
            if target < 1:
                raise ValidationError(
                    "no local concurrency can be applied while capacity is exhausted",
                    fields={
                        "recommendation": snapshot["recommendation"]["reason"],
                    },
                )
            target = max(1, min(64, target))
            previous = int(ctx.settings.max_workers)
            ctx.settings.max_workers = target
            ctx.store.set_setting("max_workers", target)
            applied = system.capacity(
                pid,
                run_id=run_id,
                per_task_cpus=per_task_cpus,
                per_task_memory_mb=per_task_memory_mb,
            )
            return {
                "ok": True,
                "project_id": pid,
                "previous_max_workers": previous,
                "max_workers": target,
                "requested_max_workers": requested_value,
                "applied_from": applied_from,
                "confirmed": True,
                "reason": body.reason,
                "applied_to": "settings.max_workers",
                "running_plans_unchanged": True,
                "note": (
                    "Only the worker concurrency setting changed. Immutable run "
                    "specs and already-planned trials keep their explicit values."
                ),
                "capacity": applied,
            }

        return idempotent(
            request,
            f"system:capacity:apply:{pid}",
            {
                **body.model_dump(),
                "project_id": pid,
                "run_id": run_id,
                "per_task_cpus": per_task_cpus,
                "per_task_memory_mb": per_task_memory_mb,
            },
            action,
        )

    @app.get(f"{API}/projects")
    def list_projects():
        return {"items": [p.to_dict() for p in ctx.store.list_projects()], "next_cursor": None}

    @app.post(f"{API}/projects", status_code=201)
    def create_project(body: ProjectIn, request: Request):
        return idempotent(
            request,
            "projects",
            body.model_dump(),
            lambda: ctx.store.create_project(body.name).to_dict(),
            status_code=201,
        )

    @app.get(f"{API}/sources")
    def list_sources(project_id: Optional[str] = None):
        pid = project_id_or_default(project_id)
        return {"items": [s.to_dict() for s in ctx.store.list_sources(pid)], "next_cursor": None}

    @app.post(f"{API}/sources", status_code=201)
    def create_source(body: SourceIn, request: Request):
        pid = project_id_or_default(body.project_id)

        def action():
            source = ctx.onboarding.resolve_source(
                project_id=pid,
                repo_url=body.repo_url,
                commit=body.commit,
                subdir=body.subdir,
            )
            return source.to_dict()

        return idempotent(request, "sources", body.model_dump(), action, status_code=201)

    @app.post(f"{API}/harnesses:scan", status_code=201)
    def scan(body: ScanIn, request: Request):
        def action():
            agent, record = ctx.onboarding.start_scan(
                source_id=body.source_id,
                benchmark_family=body.benchmark_family,
                hints=body.hints,
            )
            return {
                "agent_run_id": agent.agent_run_id,
                "harness_id": record.manifest_id,
                "status": record.status.value,
                "confidence": record.confidence,
                "gates_passed": bool((record.gate_report or {}).get("verdict") == "pass"),
                "unresolved": record.unresolved,
                "error": agent.error,
            }

        return idempotent(request, "harnesses-scan", body.model_dump(), action, status_code=201)

    @app.get(f"{API}/harnesses")
    def list_harnesses(project_id: Optional[str] = None):
        pid = project_id_or_default(project_id)
        return {
            "items": [
                _harness_public(ctx, h, attempt_reports=False)
                for h in ctx.store.list_harnesses(pid)
            ],
            "next_cursor": None,
        }

    @app.get(f"{API}/harnesses/{{harness_id}}")
    def get_harness(harness_id: str):
        return _harness_public(ctx, ctx.store.get_harness(harness_id))

    @app.get(f"{API}/harnesses/{{harness_id}}/gates")
    def get_gates(harness_id: str):
        harness = ctx.store.get_harness(harness_id)
        return {
            "harness_id": harness_id,
            "status": harness.status.value,
            "verdict": (harness.gate_report or {}).get("verdict"),
            "checks": (harness.gate_report or {}).get("checks", []),
            "attempts": ctx.store.list_harness_gate_attempts(harness_id),
            "report_md": harness.report_md,
        }

    @app.get(f"{API}/harnesses/{{harness_id}}/gates/{{gate_id}}")
    def get_gate_log(harness_id: str, gate_id: str):
        harness = ctx.store.get_harness(harness_id)
        check = next(
            (item for item in (harness.gate_report or {}).get("checks", []) if item.get("id") == gate_id),
            None,
        )
        if check is None:
            raise NotFound(f"gate not found: {gate_id}")
        sha = check.get("evidence", "")
        if not sha or not ctx.artifacts.has(sha):
            return PlainTextResponse(check.get("detail", "no gate log recorded"), media_type="text/plain")
        return PlainTextResponse(ctx.artifacts.get_text(sha), media_type="text/plain")

    @app.post(f"{API}/harnesses/{{harness_id}}:freeze")
    def freeze(harness_id: str, request: Request, body: FreezeIn | None = None):
        return idempotent(
            request,
            f"freeze:{harness_id}",
            body.model_dump() if body else {},
            lambda: _harness_public(ctx, ctx.onboarding.freeze(harness_id)),
        )

    @app.post(f"{API}/harnesses/{{harness_id}}:retry-gates")
    def retry_gates(harness_id: str, request: Request, body: RetryGatesIn | None = None):
        payload = body.model_dump() if body else {"reason": "manual manifest edit", "manifest": None}
        return idempotent(
            request,
            f"retry-gates:{harness_id}",
            payload,
            lambda: _harness_public(
                ctx,
                ctx.onboarding.retry_gates(
                    harness_id, manifest_override=(body.manifest if body else None)
                ),
            ),
        )

    # -- benchmarks ------------------------------------------------------

    @app.get(f"{API}/benchmarks")
    def list_benchmarks(project_id: Optional[str] = None):
        items = []
        for benchmark in ctx.store.list_benchmarks(project_id):
            versions = ctx.store.list_benchmark_versions(benchmark.benchmark_id)
            items.append(
                {
                    "benchmark": benchmark.to_dict(),
                    "versions": [v.to_dict(include_tasks=False) for v in versions],
                    "latest": _benchmark_public(ctx, versions[0]) if versions else None,
                }
            )
        return {"items": items, "next_cursor": None}

    @app.get(f"{API}/benchmarks/{{benchmark_id}}/versions/{{version}}")
    def get_benchmark_version(benchmark_id: str, version: str):
        benchmark = ctx.store.get_benchmark(benchmark_id)
        versions = ctx.store.list_benchmark_versions(benchmark.benchmark_id)
        for bmv in versions:
            if version in {bmv.version, bmv.benchmark_version_id, bmv.digest}:
                return _benchmark_public(ctx, bmv)
        raise NotFound(f"benchmark version not found: {benchmark_id}@{version}")

    @app.post(f"{API}/benchmarks:register", status_code=201)
    def register_benchmark(body: RegisterBenchmarkIn, request: Request):
        pid = ctx.project.project_id

        def action():
            if body.async_job:
                job = ctx.benchmark_jobs.start_registration(
                    project_id=pid,
                    name=body.name,
                    source=body.source,
                    license=body.license,
                    version=body.version,
                    terminal_bench=body.terminal_bench,
                    task_dirs=body.task_dirs,
                    build_images=body.build_images,
                    image_cache=body.image_cache,
                    image_visibility=body.image_visibility,
                    image_namespace=body.image_namespace,
                )
                return JSONResponse(
                    status_code=202,
                    content={"job": job, "job_id": job["job_id"]},
                )
            if body.terminal_bench:
                dirs = body.task_dirs or [body.source]
                bmv = register_terminal_bench(
                    ctx.store,
                    pid,
                    dirs,
                    name=body.name,
                    version=body.version,
                    build_images=body.build_images,
                    license=body.license,
                    image_cache=body.image_cache or ctx.settings.image_cache_policy,
                    image_visibility=body.image_visibility or ctx.settings.image_visibility,
                    image_namespace=body.image_namespace or ctx.settings.image_namespace,
                    image_build_timeout_s=ctx.settings.image_build_timeout_s,
                )
            else:
                bmv = register_local_suite(
                    ctx.store,
                    pid,
                    body.source,
                    name=body.name,
                    license=body.license or "internal",
                    verifier_mode=body.verifier_mode,
                    version=body.version,
                )
            return _benchmark_public(ctx, bmv)

        return idempotent(
            request,
            "benchmarks-register",
            body.model_dump(),
            action,
            status_code=202 if body.async_job else 201,
        )

    @app.get(f"{API}/benchmarks/jobs")
    def list_benchmark_jobs(
        project_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = Query(50, ge=1, le=500),
    ):
        pid = project_id_or_default(project_id)
        return {
            "items": ctx.benchmark_jobs.list(pid, status=status, limit=limit),
            "next_cursor": None,
        }

    @app.get(f"{API}/benchmarks/jobs/{{job_id}}")
    def get_benchmark_job(job_id: str):
        return ctx.benchmark_jobs.get(job_id)

    @app.get(f"{API}/benchmarks/jobs/{{job_id}}/events")
    def list_benchmark_job_events(
        job_id: str,
        after_seq: int = 0,
        limit: int = Query(500, ge=1, le=2000),
    ):
        return ctx.benchmark_jobs.events(job_id, after_seq=after_seq, limit=limit)

    @app.get(f"{API}/benchmarks/jobs/{{job_id}}/stream")
    async def stream_benchmark_job(
        job_id: str,
        request: Request,
        last_event_id: Optional[str] = Header(None, alias="Last-Event-ID"),
        after: int = Query(0, alias="after"),
    ):
        ctx.store.get_benchmark_job(job_id)
        start = int(last_event_id or after or 0)

        async def event_generator():
            seq = start
            idle = 0.0
            yield "retry: 1500\n\n"
            while True:
                if await request.is_disconnected():
                    break
                events = await asyncio.to_thread(
                    ctx.store.list_events, job_id, after_seq=seq, limit=1000
                )
                if events:
                    idle = 0.0
                    for event in events:
                        seq = event.seq
                        payload = json.dumps(event.to_dict(), separators=(",", ":"))
                        yield f"id: {event.seq}\nevent: {event.kind}\ndata: {payload}\n\n"
                else:
                    idle += 0.4
                    if idle >= 15:
                        idle = 0.0
                        yield ": heartbeat\n\n"
                    job = await asyncio.to_thread(ctx.store.get_benchmark_job, job_id)
                    if job.get("status") in {"succeeded", "failed"}:
                        last_seq = await asyncio.to_thread(ctx.store.event_seq, job_id)
                        if seq >= last_seq:
                            yield f"event: stream.end\ndata: {{\"seq\":{seq}}}\n\n"
                            break
                await asyncio.sleep(0.4)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    @app.post(f"{API}/benchmarks/{{benchmark_id}}/versions/{{version}}:health")
    def benchmark_health(
        benchmark_id: str,
        version: str,
        request: Request,
        repeats: int = 3,
        async_job: bool = Query(False, alias="async"),
    ):
        from benchy.health import HealthService

        benchmark = ctx.store.get_benchmark(benchmark_id)
        versions = ctx.store.list_benchmark_versions(benchmark.benchmark_id)
        bmv = next(
            (item for item in versions if version in {item.version, item.benchmark_version_id, item.digest}),
            None,
        )
        if bmv is None:
            raise NotFound(f"benchmark version not found: {benchmark_id}@{version}")
        bounded_repeats = max(1, min(10, repeats))

        def action():
            if async_job:
                job = ctx.benchmark_jobs.start_health(
                    project_id=ctx.project.project_id,
                    benchmark_version_id=bmv.benchmark_version_id,
                    repeats=bounded_repeats,
                )
                return JSONResponse(
                    status_code=202,
                    content={"job": job, "job_id": job["job_id"]},
                )
            return HealthService(
                settings=ctx.settings, store=ctx.store, groups=ctx.groups, verifier=ctx.verifier
            ).check_benchmark(bmv, repeats=bounded_repeats)

        return idempotent(
            request,
            f"health:{bmv.benchmark_version_id}",
            {"repeats": bounded_repeats, "async": async_job},
            action,
            status_code=202 if async_job else 200,
        )

    @app.get(f"{API}/benchmarks/{{benchmark_id}}/versions/{{version}}/health")
    def get_benchmark_health(benchmark_id: str, version: str):
        benchmark = ctx.store.get_benchmark(benchmark_id)
        versions = ctx.store.list_benchmark_versions(benchmark.benchmark_id)
        bmv = next(
            (item for item in versions if version in {item.version, item.benchmark_version_id, item.digest}),
            None,
        )
        if bmv is None:
            raise NotFound(f"benchmark version not found: {benchmark_id}@{version}")
        tasks = ctx.store.task_health(bmv.benchmark_version_id)
        return {
            "benchmark_version_id": bmv.benchmark_version_id,
            "health": bmv.health,
            "broken": [
                task_id
                for task_id, item in sorted(tasks.items())
                if item.get("status") == "broken"
            ],
            "tasks": tasks,
        }

    # -- models / endpoints ---------------------------------------------

    @app.get(f"{API}/models")
    def list_models(provider: Optional[str] = None):
        items = []
        for endpoint in ctx.store.list_endpoints():
            if provider and endpoint.provider != provider:
                continue
            for model in endpoint.models:
                pricing = dict(endpoint.pricing)
                pricing.update(model.pricing or {})
                known, input_rate, output_rate, cost_status = resolve_pricing(pricing)
                items.append(
                    {
                        "endpoint_id": endpoint.endpoint_id,
                        "provider": endpoint.provider,
                        "label": endpoint.label,
                        "base_url": endpoint.base_url,
                        "key_present": bool(ctx.settings.api_key_for(endpoint.api_key_ref)),
                        "model_id": model.model_id,
                        "model_label": model.label,
                        "context_length": model.context_length,
                        "tools": model.tools,
                        "reasoning": model.reasoning,
                        "tags": model.tags,
                        "pricing": pricing,
                        "price_known": known,
                        "cost_status": cost_status,
                        "input_per_1m": input_rate,
                        "output_per_1m": output_rate,
                        "pricing_source": pricing.get("source", "unknown"),
                        "ref": f"{endpoint.endpoint_id}::{model.model_id}",
                    }
                )
        return {"items": items, "next_cursor": None}

    @app.get(f"{API}/endpoints")
    def list_endpoints():
        from benchy.secrets import describe_secret_ref

        items = []
        for endpoint in ctx.store.list_endpoints():
            payload = endpoint.to_dict()
            ref = endpoint.api_key_ref
            payload["key_present"] = bool(ctx.settings.api_key_for(ref)) if ref else False
            kind = str(describe_secret_ref(ref).get("kind") or "none")
            payload["key_source"] = "env" if kind == "secret" else kind
            payload["key_required"] = endpoint.provider != "benchy-fake"
            items.append(payload)
        return {"items": items, "next_cursor": None}

    @app.post(f"{API}/endpoints", status_code=201)
    def create_endpoint(body: EndpointIn, request: Request):
        from benchy.domain import ModelEndpoint, ModelInfo

        pid = project_id_or_default(body.project_id)

        def action():
            from benchy.secrets import describe_secret_ref, validate_secret_ref

            key_ref = validate_secret_ref(body.api_key_ref)
            if not key_ref and body.api_key_env:
                key_ref = validate_secret_ref(f"env://{body.api_key_env}")
            models = [ModelInfo.from_dict(m) for m in body.models]
            if not models and body.model_id:
                models = [ModelInfo(model_id=body.model_id, label=body.model_id)]
            if not models:
                raise ValidationError("at least one model is required")
            endpoint = ModelEndpoint(
                endpoint_id=new_id("mep"),
                project_id=pid,
                provider=body.provider,
                base_url=body.base_url,
                api_key_ref=key_ref,
                label=body.label or body.provider,
                models=models,
                pricing=body.pricing,
            )
            ctx.store.save_endpoint(endpoint)
            payload = endpoint.to_dict()
            payload["key_present"] = bool(ctx.settings.api_key_for(key_ref))
            kind = str(describe_secret_ref(key_ref).get("kind") or "none")
            payload["key_source"] = "env" if kind == "secret" else kind
            payload["key_required"] = endpoint.provider != "benchy-fake"
            return payload

        return idempotent(request, "endpoints", body.model_dump(), action, status_code=201)

    @app.post(f"{API}/endpoints/{{endpoint_id}}:rotate-key")
    def rotate_endpoint_key(endpoint_id: str, body: RotateKeyIn, request: Request):
        """Rotate/replace a key without ever rendering the value back.

        A pasted ``api_key`` is written through the OSS-011 secret layer as an
        atomic ``0600`` file; ``api_key_env``/``api_key_ref`` store a reference.
        Repeating the same change is a no-op (``changed: false``), and an
        ``Idempotency-Key`` replays the original response.
        """

        def action():
            return ctx.provider_check().rotate_key(
                endpoint_id,
                api_key=body.api_key,
                api_key_env=body.api_key_env,
                api_key_ref=body.api_key_ref,
                reason=body.reason,
            )

        return idempotent(
            request,
            f"endpoint-key-rotate:{endpoint_id}",
            {
                "api_key_env": body.api_key_env,
                "api_key_ref": body.api_key_ref,
                "reason": body.reason,
                # Never use the pasted value as an idempotency fingerprint.
                "pasted": bool(body.api_key),
            },
            action,
        )

    @app.get(f"{API}/endpoints/{{endpoint_id}}/key")
    def get_endpoint_key(endpoint_id: str):
        """Safe key status: presence, source kind, and reference only."""
        return ctx.provider_check().key_status(endpoint_id)

    @app.delete(f"{API}/endpoints/{{endpoint_id}}/key")
    def delete_endpoint_key(
        endpoint_id: str, request: Request, reason: str = Query("delete endpoint key")
    ):
        """Delete the key reference and any Benchy-managed ``0600`` file.

        Idempotent: deleting an endpoint with no key returns
        ``already_absent: true`` instead of failing.
        """

        def action():
            return ctx.provider_check().delete_key(endpoint_id, reason=reason)

        return idempotent(
            request,
            f"endpoint-key-delete:{endpoint_id}",
            {"reason": reason},
            action,
        )

    @app.post(f"{API}/models:test-connection")
    def test_model_connection(body: ProviderTestIn):
        """Shape validation + catalog + minimal chat; no persistence.

        The pasted key (if any) is used in memory for this request only.  A
        transient provider/base URL works without creating an endpoint.
        """
        return ctx.provider_check().test_connection(body.model_dump())

    @app.post(f"{API}/setup/provider:test-connection")
    def test_setup_provider_connection(body: ProviderTestIn):
        """Guided-setup alias for ``POST /models:test-connection``."""
        return ctx.provider_check().test_connection(body.model_dump())

    @app.post(f"{API}/models:probe")
    def probe_models(body: dict[str, Any]):
        import urllib.request

        endpoint_id = str(body.get("endpoint_id") or "")
        endpoint = ctx.store.get_endpoint(endpoint_id)
        if endpoint.provider == "benchy-fake":
            return {"endpoint_id": endpoint_id, "ok": True, "models": [m.model_id for m in endpoint.models]}
        key = ctx.settings.api_key_for(endpoint.api_key_ref)
        url = endpoint.base_url.rstrip("/") + "/models"
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"} if key else {})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8"))
            models = [item.get("id") for item in payload.get("data", []) if isinstance(item, dict)]
            return {"endpoint_id": endpoint_id, "ok": True, "models": models}
        except Exception as exc:  # noqa: BLE001
            return {"endpoint_id": endpoint_id, "ok": False, "error": str(exc)[:500]}

    @app.post(f"{API}/models:preflight")
    def preflight_model(body: ModelPreflightIn):
        """Entitlement + latency preflight for one model (no run required)."""
        pid = project_id_or_default(None)
        result = ctx.preflight.probe(
            body.model_ref,
            project_id=pid,
            task_count=body.task_count,
            full_run=body.full_run,
        )
        return result.to_dict()

    # -- runs ------------------------------------------------------------

    @app.post(f"{API}/runs", status_code=201)
    def create_run(body: RunIn, request: Request):
        pid = project_id_or_default(body.project_id)
        arms = [a.model_dump() for a in body.arms]

        def action():
            run = ctx.runs.create(
                project_id=pid,
                harness_manifest_id=body.harness_manifest_id,
                arms=arms,
                benchmark_version_id=body.benchmark_version_id,
                task_ids=body.task_ids,
                trials_per_task=body.trials_per_task,
                budget=body.budget,
                concurrency=body.concurrency,
                retries=body.retries,
                verification=body.verification,
                baseline_run_id=body.baseline_run_id,
                idempotency_key=request.headers.get("Idempotency-Key", ""),
                metadata=body.metadata,
            )
            return _run_public(ctx, run)

        return idempotent(request, "runs", body.model_dump(), action, status_code=201)

    @app.post(f"{API}/runs:preflight")
    def preflight_run(body: PreflightIn):
        pid = project_id_or_default(body.project_id)
        bmv = ctx.store.get_benchmark_version(body.benchmark_version_id)
        models: list[ModelRef] = []
        seen: set[str] = set()
        for raw in body.arms:
            arm_bmv = str(raw.benchmark_version_id or bmv.benchmark_version_id)
            if arm_bmv != bmv.benchmark_version_id:
                raise ValidationError(
                    "preflight arms must reference the requested benchmark version",
                    fields={"arms": f"expected {bmv.benchmark_version_id}"},
                )
            model_ids = list(raw.model_ids) or ([raw.model_id] if raw.model_id else [])
            if not model_ids:
                raise ValidationError("preflight arm must name at least one model")
            for ref in model_ids:
                model = ctx.store.resolve_model(str(ref), pid)
                key = f"{model.endpoint_id}::{model.model_id}"
                if key not in seen:
                    seen.add(key)
                    models.append(model)
        if not models:
            raise ValidationError("preflight requires at least one model arm")
        return preflight(
            ctx.store,
            benchmark_version=bmv,
            models=models,
            task_ids=body.task_ids,
            trials_per_task=body.trials_per_task,
            budget=Budget.from_dict(body.budget),
        )

    @app.get(f"{API}/runs/{{run_id}}/preflight")
    def get_run_preflight(run_id: str):
        run = ctx.store.get_run(run_id)
        if not run.spec.arms:
            raise ValidationError("run has no model arms")
        bmv = ctx.store.get_benchmark_version(run.spec.arms[0].benchmark_version_id)
        models: list[ModelRef] = []
        seen: set[str] = set()
        for arm in run.spec.arms:
            key = f"{arm.model.endpoint_id}::{arm.model.model_id}"
            if key not in seen:
                seen.add(key)
                models.append(arm.model)
        return preflight(
            ctx.store,
            benchmark_version=bmv,
            models=models,
            task_ids=run.spec.task_ids,
            trials_per_task=run.spec.trials_per_task,
            budget=run.spec.budget,
        )

    @app.post(f"{API}/runs/{{run_id}}:plan")
    def plan_run(run_id: str, request: Request):
        def action():
            plan = ctx.runs.plan(run_id)
            return {"run": _run_public(ctx, ctx.store.get_run(run_id)), "plan": plan.to_dict()}

        return idempotent(request, f"plan:{run_id}", {}, action)

    @app.post(f"{API}/runs/{{run_id}}:start")
    def start_run(run_id: str, request: Request, body: ReasonIn | None = None):
        reason = body.reason if body else "user requested start"

        def action():
            ctx.runs.start(run_id, reason=reason)
            return _run_public(ctx, ctx.store.get_run(run_id))

        return idempotent(request, f"start:{run_id}", body.model_dump() if body else {}, action)

    @app.post(f"{API}/runs/{{run_id}}:pause")
    def pause_run(run_id: str, request: Request, body: ReasonIn | None = None):
        reason = body.reason if body else "paused"
        return idempotent(
            request,
            f"pause:{run_id}",
            body.model_dump() if body else {},
            lambda: _run_public(ctx, ctx.runs.pause(run_id, reason=reason)),
        )

    @app.post(f"{API}/runs/{{run_id}}:resume")
    def resume_run(run_id: str, request: Request, body: ReasonIn | None = None):
        reason = body.reason if body else "resumed"
        return idempotent(
            request,
            f"resume:{run_id}",
            body.model_dump() if body else {},
            lambda: _run_public(ctx, ctx.runs.resume(run_id, reason=reason)),
        )

    @app.post(f"{API}/runs/{{run_id}}:cancel")
    def cancel_run(run_id: str, request: Request, body: ReasonIn | None = None):
        reason = body.reason if body else "cancelled"
        return idempotent(
            request,
            f"cancel:{run_id}",
            body.model_dump() if body else {},
            lambda: _run_public(ctx, ctx.runs.cancel(run_id, reason=reason)),
        )

    @app.post(f"{API}/runs/{{run_id}}:retry-trial")
    def retry_trial(run_id: str, body: RetryTrialIn, request: Request):
        def action():
            ctx.runs.retry_trial(run_id, body.trial_id, reason=body.reason)
            return _run_public(ctx, ctx.store.get_run(run_id))

        return idempotent(request, f"retry-trial:{run_id}:{body.trial_id}", body.model_dump(), action)

    @app.get(f"{API}/runs")
    def list_runs(
        project_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = Query(50, ge=1, le=200),
        cursor: Optional[str] = None,
    ):
        runs = ctx.store.list_runs(
            project_id=project_id,
            status=status.upper() if status else None,
            limit=limit,
            cursor=cursor,
        )
        next_cursor = str(runs[-1].created_at) if len(runs) == limit else None
        return {"items": [_run_public(ctx, run) for run in runs], "next_cursor": next_cursor}

    @app.get(f"{API}/runs/{{run_id}}")
    def get_run(run_id: str):
        return _run_public(ctx, ctx.store.get_run(run_id))

    @app.get(f"{API}/runs/{{run_id}}/plan")
    def get_plan(run_id: str):
        run = ctx.store.get_run(run_id)
        if run.plan is None:
            raise NotFound("run has not been planned")
        return run.plan.to_dict()

    @app.get(f"{API}/runs/{{run_id}}/trials")
    def list_trials(
        run_id: str,
        state: Optional[str] = None,
        model_id: Optional[str] = None,
        task_id: Optional[str] = None,
        limit: int = Query(500, ge=1, le=2000),
        offset: int = 0,
    ):
        trials = ctx.store.list_trials(
            run_id, state=state, model_id=model_id, task_id=task_id, limit=limit, offset=offset
        )
        return {
            "items": [_trial_public(ctx, trial) for trial in trials],
            "next_cursor": str(offset + limit) if len(trials) == limit else None,
        }

    @app.get(f"{API}/runs/{{run_id}}/trials/{{trial_id}}")
    def get_trial(run_id: str, trial_id: str):
        trial = ctx.store.get_trial(trial_id)
        if trial.run_id != run_id:
            raise NotFound("trial does not belong to this run")
        return _trial_public(ctx, trial)

    @app.post(f"{API}/runs/{{run_id}}/trials/{{trial_id}}:verify")
    def rerun_verifier(
        run_id: str, trial_id: str, body: RerunVerifyIn, request: Request
    ):
        trial = ctx.store.get_trial(trial_id)
        if trial.run_id != run_id:
            raise NotFound("trial does not belong to this run")
        bmv = ctx.store.get_benchmark_version(trial.benchmark_version_id)
        task = next((task for task in bmv.tasks if task.task_id == trial.task_id), None)
        if task is None:
            raise NotFound("task not found in the frozen benchmark version")
        secrets = ctx.store.task_secrets(trial.benchmark_version_id, trial.task_id)
        patch = ""
        if trial.evidence.get("patch"):
            patch = ctx.artifacts.get_text(trial.evidence["patch"])
        artifacts_map = {}
        for key, sha in trial.evidence.items():
            if key.startswith("artifact:") and ctx.artifacts.has(sha):
                artifacts_map[key.split(":", 1)[1]] = ctx.artifacts.get_bytes(sha)

        def action():
            outcome = ctx.verifier.run(
                run_id=run_id,
                trial_id=trial_id,
                task=task,
                secrets=secrets,
                patch=patch,
                artifacts=artifacts_map,
                repeats=max(1, min(10, body.repeats)),
                manifest_hash=trial.manifest_hash,
            )
            payload = outcome.to_dict()
            artifact = ctx.artifacts.put_run_json(
                ctx.store,
                run_id,
                payload,
                f"trial/{trial_id}/verification-rerun-{int(time.time())}.json",
                kind="verification",
            )
            ctx.store.append_event(
                run_id,
                "verifier.result",
                {"rerun": True, "verdict": payload.get("verdict"),
                 "confidence": payload.get("confidence"), "evidence": artifact.sha256},
                trial_id=trial_id,
            )
            payload["evidence"] = artifact.sha256
            payload["trial_id"] = trial_id
            payload["note"] = (
                "Re-run on stored artifacts; the original run's score is immutable."
            )
            return payload

        return idempotent(request, f"rerun-verify:{trial_id}", body.model_dump(), action)

    @app.get(f"{API}/runs/{{run_id}}/events")
    def list_events(
        run_id: str,
        after_seq: int = 0,
        limit: int = Query(500, ge=1, le=2000),
        kind: Optional[str] = None,
        trial_id: Optional[str] = None,
    ):
        events = ctx.store.list_events(
            run_id, after_seq=after_seq, limit=limit, kind=kind, trial_id=trial_id
        )
        return {
            "items": [event.to_dict() for event in events],
            "next_cursor": str(events[-1].seq) if events else None,
            "last_seq": ctx.store.event_seq(run_id),
        }

    @app.get(f"{API}/runs/{{run_id}}/stream")
    async def stream_run(
        run_id: str,
        request: Request,
        last_event_id: Optional[str] = Header(None, alias="Last-Event-ID"),
        after: int = Query(0, alias="after"),
    ):
        ctx.store.get_run_row(run_id)
        start = int(last_event_id or after or 0)

        async def event_generator():
            seq = start
            idle = 0.0
            yield "retry: 1500\n\n"
            while True:
                if await request.is_disconnected():
                    break
                events = await asyncio.to_thread(
                    ctx.store.list_events, run_id, after_seq=seq, limit=1000
                )
                if events:
                    idle = 0.0
                    for event in events:
                        seq = event.seq
                        payload = json.dumps(event.to_dict(), separators=(",", ":"))
                        yield f"id: {event.seq}\nevent: {event.kind}\ndata: {payload}\n\n"
                else:
                    idle += 0.4
                    if idle >= 15:
                        idle = 0.0
                        yield ": heartbeat\n\n"
                    run = await asyncio.to_thread(ctx.store.get_run, run_id)
                    if run.status.value in {"COMPLETED", "FAILED", "CANCELLED"}:
                        last_seq = await asyncio.to_thread(ctx.store.event_seq, run_id)
                        if seq >= last_seq:
                            yield f"event: stream.end\ndata: {{\"seq\":{seq}}}\n\n"
                            break
                await asyncio.sleep(0.4)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    @app.get(f"{API}/runs/{{run_id}}/terminal")
    def terminal(run_id: str, trial_id: Optional[str] = None):
        events = ctx.store.list_events(run_id, limit=100000, kind="sandbox.log", trial_id=trial_id)
        return {"items": [event.to_dict() for event in events], "text": "".join(
            str(event.data.get("chunk", "")) for event in events
        )}

    @app.get(f"{API}/runs/{{run_id}}/transcript")
    def transcript(run_id: str, trial_id: str):
        trial = ctx.store.get_trial(trial_id)
        if trial.run_id != run_id:
            raise NotFound("trial does not belong to this run")
        sha = trial.evidence.get("transcript", "")
        if not sha:
            raise NotFound("no transcript has been recorded for this trial")
        text = ctx.artifacts.get_text(sha)
        return PlainTextResponse(text, media_type="application/x-ndjson")

    @app.get(f"{API}/runs/{{run_id}}/report")
    def report(run_id: str, format: str = "md"):
        report_data = ctx.store.get_report(run_id)
        if not report_data["json"]:
            raise Conflict("the report is not ready; the run is not finished")
        if format == "json":
            return JSONResponse(report_data["json"])
        if format == "html":
            return HTMLResponse(report_data["html"])
        return PlainTextResponse(report_data["md"], media_type="text/markdown")

    @app.get(f"{API}/runs/{{run_id}}/evidence")
    def evidence(run_id: str):
        run = ctx.store.get_run(run_id)
        return {
            "run_id": run_id,
            "artifacts": ctx.store.list_artifacts(run_id),
            "bundle": (run.recovery or {}).get("bundle"),
            "verify_command": f"benchy verify {ctx.settings.run_bundle_dir(run_id)}",
        }

    @app.get(f"{API}/runs/{{run_id}}/evidence/{{sha256}}")
    def evidence_blob(run_id: str, sha256: str):
        artifact = ctx.store.get_artifact(run_id, sha256)
        data = ctx.artifacts.get_bytes(sha256)
        filename = artifact["name"].replace("/", "_")
        return StreamingResponse(
            iter([data]),
            media_type=artifact.get("media_type") or "application/octet-stream",
            headers={"Content-Disposition": f'inline; filename="{filename}"'},
        )

    @app.post(f"{API}/runs/{{run_id}}:verify")
    def verify_run(run_id: str, request: Request):
        def action():
            run = ctx.store.get_run(run_id)
            recovery = dict(run.recovery or {})
            bundle_info = recovery.get("bundle") or {}
            bundle_path = Path(bundle_info.get("path") or ctx.settings.run_bundle_dir(run_id))
            if not (bundle_path / "manifest.json").exists():
                if not ctx.store.run_terminal(run_id):
                    raise Conflict("the run is not finished and has no bundle to verify")
                ctx.runs.finalize(run_id)
                run = ctx.store.get_run(run_id)
                bundle_info = (run.recovery or {}).get("bundle") or {}
                bundle_path = Path(bundle_info.get("path") or ctx.settings.run_bundle_dir(run_id))
            result = ctx.evidence.verify_bundle(bundle_path, check_secrets=True)
            ctx.store.append_event(
                run_id, "evidence.verify", {"ok": result.ok, "errors": result.errors}
            )
            return {
                "run_id": run_id,
                "path": str(bundle_path),
                "ok": result.ok,
                "errors": result.errors,
                "warnings": result.warnings,
                "artifacts_checked": result.artifacts_checked,
                "manifest_digest": (result.manifest or {}).get("digest", ""),
            }

        return idempotent(request, f"verify:{run_id}", {}, action)

    @app.post(f"{API}/runs/{{run_id}}/actions")
    def run_action(run_id: str, body: ActionIn, request: Request):
        action_type = body.type.upper()
        if action_type == "RETRY_TRIAL":
            action_type = "RESTART_TRIAL"
        actor_id = _clean_actor(body.actor)
        incident = None
        recommendation: dict[str, Any] = {}
        if body.incident_id:
            incident = ctx.store.get_assistant_incident(body.incident_id)
            if incident.run_id != run_id:
                raise NotFound("incident does not belong to this run")
            recommendation = _recommended_action(
                incident, action_type, body.trial_id, body.task_id
            )
        trial_id = body.trial_id or recommendation.get("trial_id")
        task_id = body.task_id or recommendation.get("task_id")
        audit_payload = dict(body.payload)
        audit_payload.update(
            {
                "source": "incident_approval" if incident else "run_actions",
                "approved_incident_id": incident.incident_id if incident else "",
            }
        )
        before_action_ids = {
            recorded.action_id
            for recorded in ctx.store.list_actions(run_id)
        } if action_type in {"RESTART_TRIAL", "QUARANTINE_TASK"} else set()

        def action():
            if action_type == "PAUSE":
                ctx.runs.pause(run_id, reason=body.reason)
            elif action_type == "RESUME":
                ctx.runs.resume(run_id, reason=body.reason)
            elif action_type == "CANCEL":
                ctx.runs.cancel(run_id, reason=body.reason)
            elif action_type == "RESTART_TRIAL":
                if not trial_id:
                    raise ValidationError("trial_id is required for a trial retry")
                ctx.runs.retry_trial(
                    run_id,
                    trial_id,
                    reason=body.reason,
                    actor_id=actor_id,
                    payload=audit_payload,
                )
            elif action_type == "QUARANTINE_TASK":
                if not task_id:
                    raise ValidationError("task_id is required for a quarantine")
                ctx.runs.quarantine_task(
                    run_id,
                    task_id,
                    reason=body.reason,
                    actor_id=actor_id,
                    payload=audit_payload,
                )
            else:
                raise ValidationError(f"unsupported human action: {body.type}")
            payload = _run_public(ctx, ctx.store.get_run(run_id))
            if action_type in {"RESTART_TRIAL", "QUARANTINE_TASK"}:
                recorded = [
                    action
                    for action in ctx.store.list_actions(run_id)
                    if action.action_id not in before_action_ids
                ]
                if recorded:
                    payload["last_action"] = recorded[-1].to_dict()
            return payload

        return idempotent(request, f"action:{run_id}", body.model_dump(), action)

    @app.get(f"{API}/runs/{{run_id}}/actions")
    def list_run_actions(run_id: str):
        ctx.store.get_run(run_id)
        return {"items": [action.to_dict() for action in ctx.store.list_actions(run_id)], "next_cursor": None}

    @app.get(f"{API}/runs/{{run_id}}/proposals")
    def list_run_proposals(run_id: str):
        run = ctx.store.get_run(run_id)
        proposal = (run.recovery or {}).get("guardian_proposal")
        items = [proposal] if isinstance(proposal, dict) else []
        return {"items": items, "next_cursor": None, "tier_c_mode": "deterministic"}

    # -- assistant incident copilot ---------------------------------------

    @app.post(f"{API}/assistant/incidents", status_code=201)
    def create_assistant_incident(body: IncidentIn, request: Request):
        def action():
            return ctx.assistant_ops().diagnose(
                run_id=body.run_id,
                trial_id=body.trial_id or "",
                task_id=body.task_id or "",
                assistant_harness=body.assistant_harness or "",
                model=body.model or "",
                base_url=body.base_url or "",
                focus=body.focus or "",
            ).to_dict()

        return idempotent(
            request,
            f"assistant-incident:{body.run_id}",
            body.model_dump(),
            action,
            status_code=201,
        )

    @app.get(f"{API}/assistant/incidents")
    def list_assistant_incidents(
        run_id: Optional[str] = None,
        project_id: Optional[str] = None,
        limit: int = Query(20, ge=1, le=100),
        cursor: Optional[str] = None,
    ):
        if run_id:
            run = ctx.store.get_run(run_id)
            pid = run.project_id
        else:
            pid = project_id_or_default(project_id)
        items = ctx.store.list_assistant_incidents(
            project_id=pid,
            run_id=run_id,
            limit=limit + 1,
            cursor=cursor,
        )
        has_more = len(items) > limit
        items = items[:limit]
        return {
            "items": [item.summary_dict() for item in items],
            "next_cursor": str(items[-1].created_at) if has_more and items else None,
        }

    @app.get(f"{API}/assistant/incidents/{{incident_id}}")
    def get_assistant_incident(incident_id: str):
        incident = ctx.store.get_assistant_incident(incident_id)
        payload = incident.to_dict()
        approvals = []
        for recorded in ctx.store.list_actions(incident.run_id):
            data = recorded.payload or {}
            if data.get("approved_incident_id") != incident.incident_id:
                continue
            approvals.append(
                {
                    "action_id": recorded.action_id,
                    "type": recorded.type.value,
                    "status": recorded.status.value,
                    "actor": dict(recorded.actor),
                    "reason": recorded.reason,
                    "trial_id": recorded.trial_id,
                    "task_id": recorded.task_id,
                    "created_at": recorded.created_at,
                }
            )
        rejections = []
        for event in ctx.store.list_events(
            incident.run_id, kind="assistant.incident.rejected", limit=100_000
        ):
            data = dict(event.data or {})
            if data.get("incident_id") != incident.incident_id:
                continue
            rejections.append(
                {
                    "event_id": event.event_id,
                    "actor": dict(event.actor or {}),
                    "reason": str(data.get("reason") or ""),
                    "created_at": event.ts,
                }
            )
        payload["approvals"] = approvals
        payload["rejections"] = rejections
        payload["proposal_only"] = True
        payload["executed_actions"] = []
        return payload

    @app.post(f"{API}/assistant/incidents/{{incident_id}}:reject")
    def reject_assistant_incident(
        incident_id: str, body: IncidentDecisionIn, request: Request
    ):
        actor_id = _clean_actor(body.actor)

        def action():
            incident = ctx.store.get_assistant_incident(incident_id)
            actor = {"type": "human", "id": actor_id}
            ctx.store.append_event(
                incident.run_id,
                "assistant.incident.rejected",
                {
                    "incident_id": incident.incident_id,
                    "reason": body.reason,
                    "proposal_only": True,
                    "executed_actions": [],
                },
                actor=actor,
            )
            return {
                "incident_id": incident.incident_id,
                "run_id": incident.run_id,
                "decision": "REJECTED",
                "actor": actor,
                "reason": body.reason,
                "proposal_only": True,
                "executed_actions": [],
            }

        return idempotent(
            request,
            f"assistant-incident-reject:{incident_id}",
            body.model_dump(),
            action,
        )

    @app.get(f"{API}/assistant/incidents/{{incident_id}}/trace")
    def get_assistant_incident_trace(incident_id: str):
        incident = ctx.store.get_assistant_incident(incident_id)
        if not incident.trace_sha or not ctx.artifacts.has(incident.trace_sha):
            raise NotFound("no trace artifact recorded for this incident")
        trace = json.loads(ctx.artifacts.get_text(incident.trace_sha) or "{}")
        steps = []
        if incident.agent_run_id:
            try:
                steps = [
                    step.to_dict()
                    for step in ctx.store.get_agent_run(incident.agent_run_id).steps
                ]
            except BenchyError:
                steps = []
        return incident_trace_view(incident, trace, steps=steps)

    # -- agents ----------------------------------------------------------

    @app.get(f"{API}/agents/runs")
    def list_agent_runs(project_id: Optional[str] = None):
        pid = project_id_or_default(project_id)
        return {"items": [a.to_dict() for a in ctx.store.list_agent_runs(pid)], "next_cursor": None}

    @app.get(f"{API}/agents/runs/{{agent_run_id}}")
    def get_agent_run(agent_run_id: str):
        agent = ctx.store.get_agent_run(agent_run_id)
        payload = agent.to_dict()
        if agent.proposal_id:
            payload["proposal"] = ctx.store.get_proposal(agent.proposal_id).to_dict()
        return payload

    @app.get(f"{API}/agents/runs/{{agent_run_id}}/trace")
    def get_agent_trace(agent_run_id: str):
        agent = ctx.store.get_agent_run(agent_run_id)
        if not agent.trace_sha or not ctx.artifacts.has(agent.trace_sha):
            raise NotFound("no trace artifact recorded for this agent run")
        return PlainTextResponse(
            ctx.artifacts.get_text(agent.trace_sha), media_type="application/json"
        )

    @app.get(f"{API}/agents/proposals/{{proposal_id}}")
    def get_proposal(proposal_id: str):
        return ctx.store.get_proposal(proposal_id).to_dict()

    @app.post(f"{API}/agents/proposals/{{proposal_id}}:approve")
    def approve_proposal(proposal_id: str, body: ProposalActionIn, request: Request):
        proposal = ctx.store.get_proposal(proposal_id)
        ctx.store.set_proposal_status(proposal_id, "APPROVED")
        return {"proposal_id": proposal_id, "status": "APPROVED", "reason": body.reason}

    @app.post(f"{API}/agents/proposals/{{proposal_id}}:reject")
    def reject_proposal(proposal_id: str, body: ProposalActionIn, request: Request):
        proposal = ctx.store.get_proposal(proposal_id)
        ctx.store.set_proposal_status(proposal_id, "REJECTED")
        return {"proposal_id": proposal_id, "status": "REJECTED", "reason": body.reason}

    # -- demo / settings -------------------------------------------------

    @app.post(f"{API}/demo/onboard")
    def demo_onboard(request: Request):
        return idempotent(
            request,
            "demo-onboard",
            {},
            lambda: _harness_public(ctx, ensure_demo_harness(ctx)),
        )

    @app.post(f"{API}/demo/run", status_code=201)
    def demo_run(request: Request, inject_oom: bool = True):
        def action():
            run = start_demo_run(ctx, inject_oom=inject_oom)
            return _run_public(ctx, run)

        return idempotent(request, "demo-run", {"inject_oom": inject_oom}, action, status_code=201)

    # -- handoff evaluation -------------------------------------------------

    @app.post(f"{API}/handoff/evaluate", status_code=201)
    def handoff_evaluate(body: HandoffIn, request: Request):
        def action():
            return ctx.handoff().evaluate(
                repo_url=body.repo_url,
                commit=body.commit,
                subdir=body.subdir,
                benchmark_version_id=body.benchmark_version_id,
                task_ids=body.task_ids,
                model_refs=body.model_refs,
                arms=body.arms,
                benchmark_family=body.benchmark_family,
                freeze=body.freeze,
                trials_per_task=body.trials_per_task,
                verification_repeats=body.verification_repeats,
                metadata=body.metadata,
                wait=body.wait,
                timeout_s=body.timeout_s,
            )

        return idempotent(request, "handoff-evaluate", body.model_dump(), action, status_code=201)

    @app.get(f"{API}/handoff/runs/{{run_id}}/checkpoints")
    def handoff_checkpoints(run_id: str):
        return ctx.handoff().checkpoints_for_run(run_id)

    @app.get(
        f"{API}/handoff/runs/{{run_id}}/checkpoints/{{trial_id}}/restore"
    )
    def handoff_restore(run_id: str, trial_id: str):
        return ctx.handoff().restore_preview(run_id, trial_id)

    @app.post(f"{API}/handoff/runs/{{run_id}}:repair")
    def handoff_repair(run_id: str, request: Request):
        def action():
            return ctx.handoff().repair_run(run_id, auto=True)

        return idempotent(request, f"repair:{run_id}", {}, action)

    # -- guided setup -----------------------------------------------------

    @app.get(f"{API}/setup/options")
    def setup_options(project_id: Optional[str] = None):
        return ctx.setup().options(project_id_or_default(project_id))

    @app.get(f"{API}/setup/sessions")
    def list_setup_sessions(
        project_id: Optional[str] = None,
        limit: int = Query(50, ge=1, le=200),
        cursor: Optional[str] = None,
    ):
        pid = project_id_or_default(project_id)
        return ctx.setup().list_sessions(project_id=pid, limit=limit, cursor=cursor)

    @app.post(f"{API}/setup/sessions", status_code=201)
    def create_setup_session(body: SetupSessionIn, request: Request):
        pid = project_id_or_default(body.project_id)

        def action():
            return ctx.setup().create_session(body.model_dump(), project_id=pid)

        return idempotent(request, "setup-sessions", body.model_dump(), action, status_code=201)

    @app.get(f"{API}/setup/sessions/{{session_id}}")
    def get_setup_session(session_id: str):
        return ctx.setup().get_session(session_id)

    @app.patch(f"{API}/setup/sessions/{{session_id}}")
    def edit_setup_session(
        session_id: str, body: SetupSessionPatchIn, request: Request
    ):
        """Edit a draft/failed session in place; the session id never changes.

        Concurrency edits are applied through the auto-concurrency path so an
        explicit value still wins and ``use_recommendation`` resets the choice.
        """
        payload = body.model_dump(exclude_unset=True)
        actor = _clean_actor(payload.pop("actor", None))
        concurrency_payload = {
            key: payload.pop(key)
            for key in ("concurrency", "use_recommendation")
            if key in payload
        }

        def action():
            result = None
            if payload:
                result = ctx.setup().edit_session(session_id, payload, actor=actor)
            if concurrency_payload:
                result = ctx.setup().update_concurrency(
                    session_id, concurrency_payload
                )
            return result or ctx.setup().get_session(session_id)

        return idempotent(
            request,
            f"setup-edit:{session_id}",
            body.model_dump(exclude_unset=True),
            action,
            status_code=200,
        )

    @app.post(f"{API}/setup/sessions/{{session_id}}:duplicate", status_code=201)
    def duplicate_setup_session(
        session_id: str, request: Request, body: SetupDuplicateIn | None = None
    ):
        reason = body.reason if body else "duplicate setup session"
        actor = _clean_actor(body.actor if body else None)
        payload = body.model_dump() if body else {}

        def action():
            return ctx.setup().duplicate_session(
                session_id, actor=actor, reason=reason
            )

        return idempotent(
            request,
            f"setup-duplicate:{session_id}",
            payload,
            action,
            status_code=201,
        )

    @app.delete(f"{API}/setup/sessions/{{session_id}}")
    def delete_setup_session(session_id: str, actor: Optional[str] = None):
        """Delete a draft/failed session. Repeated DELETE is idempotent."""
        return ctx.setup().delete_session(session_id, actor=_clean_actor(actor))

    @app.get(f"{API}/setup/sessions/{{session_id}}/events")
    def list_setup_session_events(
        session_id: str, limit: int = Query(200, ge=1, le=1000)
    ):
        """Durable audit trail for this setup session (oldest first)."""
        return ctx.setup().session_events(session_id, limit=limit)

    @app.post(f"{API}/setup/sessions/{{session_id}}:start", status_code=202)
    def start_setup_session(
        session_id: str, request: Request, body: SetupStartIn | None = None
    ):
        """Enqueue setup in the worker and return 202 immediately.

        Onboarding can take minutes; the client polls the durable session/job
        instead of holding a request open.
        """
        reason = body.reason if body else "guided setup"
        actor = _clean_actor(body.actor if body else None)
        payload = body.model_dump() if body else {}
        idempotency_key = request.headers.get("Idempotency-Key", "")

        def action():
            return ctx.setup().start_session(
                session_id,
                reason=reason,
                idempotency_key=idempotency_key,
                actor=actor,
            )

        return idempotent(
            request,
            f"setup-start:{session_id}",
            payload,
            action,
            status_code=202,
        )

    @app.post(f"{API}/setup/sessions/{{session_id}}:retry", status_code=202)
    def retry_setup_session(
        session_id: str, request: Request, body: SetupStartIn | None = None
    ):
        reason = body.reason if body else "retry guided setup"
        actor = _clean_actor(body.actor if body else None)
        payload = body.model_dump() if body else {}
        idempotency_key = request.headers.get("Idempotency-Key", "")

        def action():
            return ctx.setup().retry_session(
                session_id,
                reason=reason,
                idempotency_key=idempotency_key,
                actor=actor,
            )

        return idempotent(
            request,
            f"setup-retry:{session_id}",
            payload,
            action,
            status_code=202,
        )

    @app.post(f"{API}/setup/sessions/{{session_id}}:cancel")
    def cancel_setup_session(
        session_id: str, body: SetupCancelIn | None = None
    ):
        return ctx.setup().cancel_session(
            session_id,
            reason=(body.reason if body else "cancelled by user"),
            actor=_clean_actor(body.actor if body else None),
        )

    @app.get(f"{API}/setup/sessions/{{session_id}}/job")
    def get_setup_job(session_id: str):
        """Lightweight poll target: the durable job and its phase history."""
        session = ctx.setup().get_session(session_id)
        return {
            "session_id": session["session_id"],
            "status": session["status"],
            "progress": session["progress"],
            "job": session["job"],
        }

    @app.get(f"{API}/settings")
    def get_settings():
        from benchy.observability import ObservabilityConfig
        from benchy.secrets import describe_keyring

        telemetry = ObservabilityConfig.from_env()
        return {
            "runtime": ctx.groups.driver,
            "runtime_setting": ctx.settings.runtime,
            "isolated": ctx.groups.isolated,
            "max_workers": ctx.settings.max_workers,
            "lease_ttl_s": ctx.settings.lease_ttl_s,
            "worker_poll_s": ctx.settings.worker_poll_s,
            "home": str(ctx.settings.home),
            "db": str(ctx.settings.db_path),
            "runs_dir": str(ctx.settings.runs_dir),
            "project_id": ctx.project.project_id,
            "demo_mode": ctx.settings.demo_mode,
            "image_cache_policy": ctx.settings.image_cache_policy,
            "image_visibility": ctx.settings.image_visibility,
            "image_namespace": ctx.settings.image_namespace,
            "worker_running": ctx.worker.running,
            "http_security": http_security.to_dict(),
            "key_store": describe_keyring(),
            "telemetry": {
                "enabled": telemetry.enabled,
                "exporter": telemetry.exporter if telemetry.enabled else "none",
                "note": "Telemetry and OTel export are off unless BENCHY_OTEL_ENABLED=1.",
            },
        }

    @app.post(f"{API}/settings")
    def update_settings(body: SettingsIn):
        if body.max_workers is not None:
            ctx.settings.max_workers = max(1, min(64, int(body.max_workers)))
            ctx.store.set_setting("max_workers", ctx.settings.max_workers)
        if body.sim_delay is not None:
            ctx.settings.sim_delay = max(0.0, float(body.sim_delay))
        if body.demo_mode is not None:
            ctx.settings.demo_mode = bool(body.demo_mode)
        return get_settings()

    # -- static web ------------------------------------------------------

    if (WEB_ROOT / "assets").exists():
        app.mount("/assets", StaticFiles(directory=WEB_ROOT / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    def index():
        path = WEB_ROOT / "index.html"
        if not path.exists():
            return HTMLResponse("<h1>Benchy API is running</h1><p>The web build is missing.</p>")
        return FileResponse(path)

    @app.get("/app", include_in_schema=False)
    @app.get("/app/", include_in_schema=False)
    @app.get("/app/{path:path}", include_in_schema=False)
    def spa(path: str = ""):
        index_path = WEB_ROOT / "index.html"
        if not index_path.exists():
            return HTMLResponse("<h1>Benchy API is running</h1>")
        return FileResponse(index_path)

    return app


app = create_app() if os.environ.get("BENCHY_EAGER_APP", "0") == "1" else None
