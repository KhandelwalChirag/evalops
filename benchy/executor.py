"""Trial executor: one trial, one fresh sandbox group, one isolated verifier.

The executor is deliberately procedural and explicit. It owns the transition
through the trial state machine, streams observable progress, routes every model
call through the gateway, persists artifacts, runs verifier repeats, and hands
recoverable failures to the Guardian. It never writes a score for an
unreproducible verdict.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from benchy.artifacts import ArtifactStore, trial_artifact_name
from benchy.checkpointing import CheckpointManager
from benchy.config import Settings
from benchy.costing import CostStatus, observed_cost_status, price_status
from benchy.domain import (
    Action,
    Artifact,
    Attempt,
    BenchmarkVersion,
    Checkpoint,
    HarnessRecord,
    ModelRef,
    Run,
    RunSpec,
    SandboxGroupRecord,
    TaskDef,
    Trial,
)
from benchy.errors import BenchyError
from benchy.execution.base import (
    HARNESS_TREE_PATH,
    ExecResult,
    LocalGroup,
    SandboxError,
    SandboxOOM,
    SandboxTimeout,
    build_fsdiff,
    harness_tree_hash,
    harness_tree_snapshot,
    safe_relative,
    snapshot_tree,
)
from benchy.execution.factory import GroupManager
from benchy.execution.harness_image import HarnessImageError
from benchy.fake_model import FakeModel
from benchy.gateway import Gateway, GatewayConfig
from benchy.harness_budget import bound_for_manifest, setup_budget_evidence
from benchy.hashing import canonical_json, sha256_json, sha256_text
from benchy.observability import (
    SPAN_GATEWAY,
    SPAN_SANDBOX_CREATE,
    SPAN_SANDBOX_DESTROY,
    SPAN_SANDBOX_EXEC,
    SPAN_TRIAL,
    SPAN_VERIFIER,
    benchy_attributes,
    get_metrics,
    get_tracer,
)
from benchy.states import (
    ActionStatus,
    ActionType,
    FailureClass,
    RunStatus,
    TrialState,
    Verdict,
    ensure_trial,
)
from benchy.store import Claim, Store
from benchy.timeouts import TrialTimeout, resolve_trial_timeout
from benchy.verification import (
    VerificationOutcome,
    VerificationService,
    collect_task_artifacts,
)


class StaleWorker(RuntimeError):
    """The lease fence no longer belongs to this execution attempt."""


class BudgetStop(RuntimeError):
    pass


def _overlay_digest(manifest: HarnessRecord) -> str:
    """The overlay digest declared in ``metadata.overlay.digest``, or ``""``."""
    metadata = (manifest.manifest or {}).get("metadata") or {}
    overlay = metadata.get("overlay") if isinstance(metadata, dict) else None
    return str(overlay.get("digest") or "") if isinstance(overlay, dict) else ""


@dataclass
class InfraFailure(Exception):
    failure_class: FailureClass
    reason: str
    retryable: bool = True
    evidence: dict[str, str] | None = None

    def __str__(self) -> str:  # pragma: no cover - display only
        return f"{self.failure_class.value}: {self.reason}"


def _substitute(template: str, values: dict[str, str]) -> str:
    result = template
    for key, value in values.items():
        result = result.replace("{" + key + "}", value)
    return result


_GATEWAY_ROUTE_ERROR = re.compile(
    r"(connection refused|connection reset|network is unreachable|no route to host|"
    r"host is unreachable|temporary failure in name resolution|name or service not known|"
    r"could not resolve|errno 101|errno 111|connection timed out|timed out connecting)",
    re.IGNORECASE,
)


def gateway_route_error(text: str) -> bool:
    """True when a harness failure is the per-trial gateway route, not the code.

    Docker host-route failures surface as ``[Errno 101] Network is
    unreachable`` or ``Connection refused`` before any model call is made, so
    they must be retried as infrastructure rather than excluded as a harness
    crash.
    """
    return bool(_GATEWAY_ROUTE_ERROR.search(text or ""))


class TrialExecutor:
    def __init__(
        self,
        *,
        settings: Settings,
        store: Store,
        artifacts: ArtifactStore,
        groups: GroupManager,
        verifier: VerificationService,
        fake_model: Optional[FakeModel] = None,
    ):
        self.settings = settings
        self.store = store
        self.artifacts = artifacts
        self.groups = groups
        self.verifier = verifier
        self.fake_model = fake_model
        self.checkpoints = CheckpointManager(store, artifacts)
        self._fences: dict[Any, int] = {}
        self._trace_ids: dict[str, str] = {}
        self._active_groups: dict[str, Any] = {}
        self._active_claims: dict[str, Claim] = {}

    # -- public -----------------------------------------------------------

    def execute(self, claim: Claim) -> Optional[Trial]:
        trial = claim.trial
        lease = claim.lease
        run = self.store.get_run(trial.run_id)
        if run.status is RunStatus.PAUSED:
            self._release(claim)
            return None
        if run.status is RunStatus.CANCELLED:
            self._finish_cancelled(claim, "run was cancelled")
            return self.store.get_trial(trial.trial_id)
        # Fence per (trial, attempt): a preempted attempt unwinds while the
        # requeued attempt runs. A trial-id-only fence would let the stale
        # attempt write with the new attempt's fence.
        self._fences[(trial.trial_id, int(trial.attempts or 0))] = lease.fence
        self._fences[trial.trial_id] = lease.fence
        started = time.time()
        attrs = benchy_attributes(
            run_id=trial.run_id,
            trial_id=trial.trial_id,
            task_id=trial.task_id,
            model_id=trial.model_id,
            node_id=lease.node_id,
            attempt=lease.attempt,
        )
        result: Optional[Trial] = None
        with get_tracer().span(SPAN_TRIAL, attrs) as span:
            try:
                span_context = span.get_span_context()
                trace_id = getattr(span_context, "trace_id", 0)
                if trace_id:
                    self._trace_ids[trial.trial_id] = f"{trace_id:032x}"
            except Exception:
                pass
            try:
                result = self._execute(claim, run)
                return result
            except StaleWorker:
                try:
                    span.set_attribute("benchy.failure_class", FailureClass.LEASE_LOST.value)
                except Exception:
                    pass
                self._safe_destroy(claim)
                return None
            except Exception as exc:  # noqa: BLE001 - a trial must not kill the worker
                result = self._handle_unexpected(claim, run, exc)
                try:
                    span.set_attribute("benchy.failure_class", FailureClass.INFRA_SANDBOX.value)
                except Exception:
                    pass
                return result
            finally:
                elapsed = max(0.0, time.time() - started)
                try:
                    current = self.store.get_trial(trial.trial_id)
                    span.set_attribute("benchy.failure_class", current.failure_class.value)
                    span.set_attribute("benchy.duration_s", round(elapsed, 4))
                except Exception:
                    pass
                try:
                    get_metrics().trial_latency(
                        elapsed, trial_id=trial.trial_id, model_id=trial.model_id
                    )
                except Exception:
                    pass
                self._trace_ids.pop(trial.trial_id, None)

    # -- run context ------------------------------------------------------

    def checkpoint_trial(self, trial_id: str) -> bool:
        """Capture an in-flight trial's workspace before preemption.

        Callers (node preempt) must checkpoint before requeueing. Returns
        ``False`` when the trial has no live sandbox in this process, in which
        case the caller must still requeue it clean and disclose the failure.
        """
        return self.checkpoint_trial_detail(trial_id)[0]

    def checkpoint_trial_detail(self, trial_id: str) -> tuple[bool, str, str]:
        """Checkpoint a live trial and describe the outcome.

        Returns ``(ok, checkpoint_id, reason)``. ``reason`` is empty on success
        and an explicit, user-visible explanation otherwise. This is the hook a
        worker exposes to a cross-process preempt request (issue #24).
        """
        group = self._active_groups.get(trial_id)
        claim = self._active_claims.get(trial_id)
        if group is None or claim is None:
            return False, "", "trial has no live sandbox in this worker process"
        trial = self.store.get_trial(trial_id)
        checkpoint = self._capture_checkpoint(
            claim,
            trial,
            group,
            phase="MID_TRIAL",
            resume_mode="checkpoint_only",
        )
        if checkpoint is None:
            return (
                False,
                "",
                "checkpoint capture failed; see the checkpoint.capture_failed event",
            )
        return True, checkpoint.checkpoint_id, ""

    def live_trials(self) -> set[str]:
        """Trial ids with an active sandbox in this executor process."""
        return set(self._active_groups) & set(self._active_claims)

    def _manifest(self, run: Run) -> HarnessRecord:
        return self.store.get_harness(run.spec.harness_manifest_id)

    def _benchmark(self, trial: Trial) -> BenchmarkVersion:
        return self.store.get_benchmark_version(trial.benchmark_version_id)

    def _task(self, trial: Trial) -> TaskDef:
        bmv = self._benchmark(trial)
        for task in bmv.tasks:
            if task.task_id == trial.task_id:
                return task
        raise BenchyError(f"task {trial.task_id} not found in {bmv.benchmark_version_id}")

    def _model(self, run: Run, trial: Trial) -> ModelRef:
        for arm in run.spec.arms:
            if arm.model.model_id == trial.model_id:
                return arm.model
        raise BenchyError(f"model {trial.model_id} is not an arm of this run")

    def _remaining_budget(self, run: Run, exclude_trial: str | None = None) -> dict[str, Any]:
        trials = self.store.list_trials(run.run_id)
        spent = sum(t.cost_usd for t in trials if t.trial_id != exclude_trial)
        prompt = sum(t.prompt_tokens for t in trials if t.trial_id != exclude_trial)
        completion = sum(t.completion_tokens for t in trials if t.trial_id != exclude_trial)
        budget = run.spec.budget
        return {
            "max_usd": None if budget.max_usd is None else max(0.0, budget.max_usd - spent),
            "max_prompt_tokens": max(0, budget.max_prompt_tokens - prompt),
            "max_completion_tokens": max(0, budget.max_completion_tokens - completion),
            "spent_usd": spent,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
        }

    def _trial_timeout(
        self, run: Run, task: TaskDef, manifest: HarnessRecord
    ) -> TrialTimeout:
        return resolve_trial_timeout(
            task=task,
            manifest=dict(manifest.manifest or {}),
            run_budget_s=run.spec.budget.max_wall_clock_s,
            override_s=run.spec.budget.trial_timeout_s,
            ceiling_s=self.settings.max_trial_timeout_s,
        )

    # -- main pipeline ----------------------------------------------------

    def _execute(self, claim: Claim, run: Run) -> Trial:
        trial = claim.trial
        lease = claim.lease
        attempt = claim.attempt
        manifest = self._manifest(run)
        task = self._task(trial)
        model = self._model(run, trial)
        secrets = self.store.task_secrets(trial.benchmark_version_id, trial.task_id)
        source = self.store.get_source(manifest.source_id) if manifest.source_id else None
        timeout = self._trial_timeout(run, task, manifest)
        timeout_payload = timeout.to_dict()
        verification = dict(trial.verification or {})
        verification["timeout"] = timeout_payload
        trial.verification = verification
        quarantined = set((run.recovery or {}).get("quarantined_tasks") or [])
        if trial.task_id in quarantined:
            return self._dead(claim, FailureClass.POLICY_BLOCKED, "task is quarantined", retry=False)

        self._event(trial, "trial.state", {
            "from": TrialState.PENDING.value,
            "to": TrialState.PROVISIONING.value,
            "attempt": attempt.attempt,
        })
        self._event(trial, "trial.attempt", {"attempt": attempt.attempt, "state": "RUNNING"})
        self._event(trial, "attempt.started", {"attempt": attempt.attempt})
        # Disclose every input to the timeout decision, not just the number.
        self._event(trial, "trial.timeout", timeout_payload)

        # Checkpoint validity: fail closed, disclose, and restart clean.
        checkpoint = self.store.latest_checkpoint(trial.trial_id)
        if checkpoint is not None:
            validation = self.checkpoints.validate(
                checkpoint, trial.env_digest, manifest.content_hash
            )
            if not validation.ok:
                self._event(
                    trial,
                    "checkpoint.rejected",
                    {"checkpoint_id": checkpoint.checkpoint_id, "reason": validation.reason},
                )
            else:
                self._event(
                    trial,
                    "checkpoint.accepted",
                    {"checkpoint_id": checkpoint.checkpoint_id, "kind": checkpoint.kind},
                )

        agent_group = None
        gateway = None
        staging = self.settings.run_dir(trial.run_id) / "staging" / trial.trial_id / "agent"
        staging.mkdir(parents=True, exist_ok=True)
        started = time.time()
        try:
            resources = dict(task.resources)
            resources["timeout_s"] = timeout.effective_s
            recipe_id = sha256_json(
                {
                    "task": task.fingerprint,
                    "manifest": manifest.content_hash,
                    "runtime": self.groups.driver,
                }
            )[:16]
            create_attrs = self._span_attributes(trial, model_id=model.model_id)
            with get_tracer().span(SPAN_SANDBOX_CREATE, create_attrs) as create_span:
                try:
                    create_span.set_attribute("benchy.sandbox.purpose", "agent")
                    create_span.set_attribute("benchy.sandbox.driver", self.groups.driver)
                    agent_group = self.groups.create(
                        run_id=trial.run_id,
                        trial_id=trial.trial_id,
                        purpose="agent",
                        recipe_id=f"rec_{recipe_id}",
                        environment=task.environment,
                        resources=resources,
                        seed_files={str(k): str(v) for k, v in (task.environment.get("files") or {}).items()},
                        task_metadata=dict(getattr(task, "metadata", {}) or {}),
                        harness_manifest=dict(manifest.manifest or {}),
                        harness_content_hash=manifest.content_hash,
                        harness_source_path=(source.local_path if source is not None else None),
                        harness_source_subdir=str(
                            (manifest.manifest.get("source") or {}).get("subdir") or "."
                        ),
                        # Patch mode collects a git diff from this group; the
                        # image must ship git or the trial dies at COLLECTING.
                        requires_patch=task.verifier_mode == "patch",
                    )
                    create_span.set_attribute("benchy.sandbox.group_id", agent_group.group_id)
                except Exception as exc:
                    create_span.set_attribute("benchy.failure_class", FailureClass.INFRA_SANDBOX.value)
                    create_span.set_attribute("benchy.error", f"{type(exc).__name__}: {exc}"[:500])
                    raise
            self._active_groups[trial.trial_id] = agent_group
            self._active_claims[trial.trial_id] = claim
            harness_image_info = {
                "tag": getattr(agent_group, "harness_image", ""),
                "base_image": getattr(agent_group, "harness_image_base", ""),
                "preinstalled": bool(getattr(agent_group, "harness_preinstalled", False)),
                "cache_hit": bool(getattr(agent_group, "harness_image_cache_hit", False)),
            }
            git_image_info = dict(getattr(agent_group, "git_image", {}) or {})
            if git_image_info:
                harness_image_info["git_image"] = git_image_info
            verification = dict(trial.verification or {})
            verification["harness_image"] = harness_image_info
            trial.verification = verification
            self._event(trial, "sandbox.created", {
                "group_id": agent_group.group_id,
                "purpose": "agent",
                "driver": self.groups.driver,
                "isolated": self.groups.isolated,
                "timeout_s": timeout.effective_s,
                "harness_image": dict(harness_image_info),
                "network_policy": (
                    getattr(agent_group, "network_policy", None).to_dict()
                    if getattr(agent_group, "network_policy", None) is not None
                    else {}
                ),
                "network_enforcement": (
                    getattr(agent_group, "network_policy", None).disclosure(self.groups.driver)
                    if getattr(agent_group, "network_policy", None) is not None
                    else ("modeled (host networking)" if self.groups.driver == "process" else "docker-bridge")
                ),
            })
            if source is not None and source.local_path:
                agent_group.copy_harness(source.local_path, manifest.manifest.get("source", {}).get("subdir", "."))
            if hasattr(agent_group, "take_baseline"):
                agent_group.take_baseline()
            self._install(agent_group, manifest, task, trial, model.model_id)
            env_digest = agent_group.tree_hash()
            trial.env_digest = env_digest
            trial.manifest_hash = manifest.content_hash
            # §1.4 surface 1: the bracket starts *after* the harness image is
            # built/installed (the build is setup, not a mutation). The
            # ``after`` capture happens at the transition into COLLECTING.
            overlay_digest = _overlay_digest(manifest)
            harness_tree_before, harness_tree_before_files, capture_error = (
                self._harness_tree_state(agent_group)
            )
            if capture_error:
                raise InfraFailure(
                    FailureClass.INFRA_ENV,
                    f"cannot capture the harness tree at READY: {capture_error}",
                    retryable=False,
                )
            verification = dict(trial.verification or {})
            verification["harness_tree"] = {
                "surface": "harness",
                "leg": "tree",
                "harness_tree_before": harness_tree_before,
                "overlay_digest": overlay_digest,
            }
            trial.verification = verification
            self._set(trial, TrialState.READY, "sandbox.ready", {
                "group_id": agent_group.group_id,
                "env_digest": env_digest,
                "tree_hash": env_digest,
                "harness_tree_before": harness_tree_before,
                "harness_dir": str(agent_group.map_path(HARNESS_TREE_PATH)),
            })

            gateway = self._start_gateway(run, trial, model, manifest)
            self._wait_for_gateway(agent_group, gateway, trial)
            self._set(trial, TrialState.RUNNING, "trial.state", {
                "from": TrialState.READY.value,
                "to": TrialState.RUNNING.value,
            })
            self._event(trial, "agent.started", {
                "harness": manifest.name,
                "harness_hash": manifest.content_hash,
                "harness_image": getattr(agent_group, "harness_image", ""),
                "model": model.model_id,
                "runtime": self.groups.driver,
                "timeout_s": timeout.effective_s,
                "timeout_source": timeout.source,
            })

            if self._inject_oom(run, trial, attempt.attempt):
                for line in ("provisioned sandbox", "agent started", "allocating memory for task"):
                    self._log(trial, line)
                self._event(trial, "sandbox.oom", {
                    "group_id": agent_group.group_id,
                    "planted": True,
                    "reason": "injected OOM in the first attempt",
                })
                raise SandboxOOM("planted OOM killed the agent sandbox")

            if self.groups.driver == "process" and self.settings.runtime in {"simulated", "auto", "process"}:
                # The fixture runtime is explicitly deterministic; real harness
                # runs use the process/docker path below.
                if self._is_simulated(task, run):
                    self._run_simulated_agent(agent_group, gateway, task, trial, run, model, attempt)
                else:
                    self._run_process_agent(
                        agent_group, gateway, manifest, task, trial, run, model,
                        timeout_s=timeout.effective_s,
                    )
            else:
                self._run_process_agent(
                    agent_group, gateway, manifest, task, trial, run, model,
                    timeout_s=timeout.effective_s,
                )

            gateway.stop()
            gateway = None
            stats = self._gateway_stats(trial)
            # §1.4 surface 1: the ``after`` capture at the transition into
            # COLLECTING, before verification. A moved tree voids the
            # measurement: excluded, ERROR, never MODEL_FAIL, never scored.
            harness_assertion = self._assert_harness_tree(
                agent_group,
                trial,
                before=harness_tree_before,
                before_files=harness_tree_before_files,
                overlay_digest=overlay_digest,
            )
            if not harness_assertion["identical"]:
                return self._exclude_harness_mutation(claim, run, trial, harness_assertion)
            self._set(trial, TrialState.COLLECTING, "trial.state", {
                "from": TrialState.RUNNING.value,
                "to": TrialState.COLLECTING.value,
            })
            patch, artifacts_map, missing = self._collect(
                agent_group, task, trial, staging, attempt.attempt
            )
            if missing:
                raise InfraFailure(
                    FailureClass.HARNESS_CRASH,
                    f"declared artifact missing: {', '.join(missing)}",
                    retryable=True,
                )
            if stats["calls"] == 0 and not task.metadata.get("allow_no_model_calls"):
                raise InfraFailure(
                    FailureClass.HARNESS_CRASH,
                    "the harness completed without a model call; the gateway transcript is empty",
                    retryable=True,
                )

            self._set(trial, TrialState.VERIFYING, "trial.state", {
                "from": TrialState.COLLECTING.value,
                "to": TrialState.VERIFYING.value,
                "verifier_repeats": run.spec.verification.repeats,
            })
            self._event(trial, "verifier.started", {
                "repeats": run.spec.verification.repeats,
                "mode": task.verifier_mode,
            })
            flaky = self._flaky_sequence(run, task, secrets)
            with get_tracer().span(
                SPAN_VERIFIER, self._span_attributes(trial, model_id=model.model_id)
            ) as verifier_span:
                verifier_span.set_attribute("benchy.verifier.mode", task.verifier_mode)
                verifier_span.set_attribute(
                    "benchy.verifier.repeats", run.spec.verification.repeats
                )
                outcome = self.verifier.run(
                    run_id=trial.run_id,
                    trial_id=trial.trial_id,
                    task=task,
                    secrets=secrets,
                    patch=patch,
                    artifacts=artifacts_map,
                    repeats=run.spec.verification.repeats,
                    manifest_hash=manifest.content_hash,
                    flaky_sequence=flaky,
                    timeout_s=int(task.verification.get("timeout_s") or 300),
                )
                verifier_span.set_attribute(
                    "benchy.verifier.verdict",
                    outcome.verdict.value if outcome.verdict else "",
                )
                if outcome.failure_class is not FailureClass.NONE:
                    verifier_span.set_attribute(
                        "benchy.failure_class", outcome.failure_class.value
                    )
            for repeat in outcome.repeats:
                self._event(trial, "verifier.repeat", {
                    "repeat": repeat.repeat,
                    "verdict": repeat.verdict.value,
                    "exit_code": repeat.exit_code,
                    "duration_s": repeat.duration_s,
                })
            if outcome.failure_class is FailureClass.VERIFIER_UNSTABLE:
                self._event(trial, "verifier.unstable", {
                    "confidence": outcome.confidence,
                    "verdicts": [r.verdict.value for r in outcome.repeats],
                    "reason": outcome.detail,
                })
                try:
                    get_metrics().verifier_disagreement(trial_id=trial.trial_id)
                except Exception:
                    pass
            return self._finish_verdict(
                claim, run, task, outcome, patch, stats, started, agent_group
            )

        except BudgetStop as exc:
            return self._handle_budget(claim, run, str(exc))
        except SandboxOOM as exc:
            return self._handle_infra(
                claim, run, FailureClass.INFRA_SANDBOX, str(exc),
                retryable=True, group=agent_group,
            )
        except SandboxTimeout as exc:
            return self._handle_infra(
                claim, run, FailureClass.INFRA_SANDBOX, str(exc),
                retryable=True, group=agent_group,
            )
        except InfraFailure as exc:
            return self._handle_infra(
                claim, run, exc.failure_class, exc.reason,
                retryable=exc.retryable, group=agent_group, evidence=exc.evidence,
            )
        except HarnessImageError as exc:
            # Derived harness image preparation is environment infrastructure,
            # never a model or task failure. The message is actionable.
            return self._handle_infra(
                claim, run, FailureClass.INFRA_ENV, str(exc),
                retryable=False, group=agent_group,
                evidence={"base_image": exc.base_image, "harness_image": exc.tag},
            )
        except SandboxError as exc:
            return self._handle_infra(
                claim, run, FailureClass.INFRA_SANDBOX, str(exc),
                retryable=True, group=agent_group,
            )
        finally:
            if gateway is not None:
                gateway.stop()
            # A preempted trial can be re-claimed by a second attempt while the
            # fenced-out first attempt is still unwinding. Only clear the live
            # registration when it still belongs to this attempt; otherwise the
            # new attempt would lose its checkpoint hook.
            if self._active_groups.get(trial.trial_id) is agent_group:
                self._active_groups.pop(trial.trial_id, None)
            if self._active_claims.get(trial.trial_id) is claim:
                self._active_claims.pop(trial.trial_id, None)
            if agent_group is not None:
                self._safe_destroy(claim, agent_group)

    # -- agent paths ------------------------------------------------------

    def _is_simulated(self, task: TaskDef, run: Run) -> bool:
        if self.settings.runtime == "simulated":
            return True
        if self.settings.runtime in {"process", "local", "docker"}:
            return False
        # auto: use real subprocess execution for the fixture harness. The
        # simulation is opt-in for deterministic fault-injection tests.
        return False

    def _install(
        self,
        group: Any,
        manifest: HarnessRecord,
        task: TaskDef,
        trial: Trial | None = None,
        model_id: str = "",
    ) -> None:
        install = manifest.manifest.get("install") or {}
        kind = str(install.get("kind") or "none")
        command = str(install.get("command") or "")
        if kind == "none" or not command:
            return
        if bool(getattr(group, "harness_preinstalled", False)):
            # The derived harness image already contains the exact install.
            # Never re-run an installer at trial time (that is the non-portable
            # path this seam replaces).
            if trial is not None:
                self._event(trial, "harness.preinstalled", {
                    "image": getattr(group, "harness_image", ""),
                    "base_image": getattr(group, "harness_image_base", ""),
                    "cache_hit": bool(getattr(group, "harness_image_cache_hit", False)),
                    "install": dict(getattr(group, "harness_install", {}) or {}),
                })
            return
        workdir = install.get("workdir") or "/workspace"
        timeout = int(install.get("timeout_s") or 900)
        if isinstance(group, LocalGroup):
            cwd = group.map_path(workdir)
        else:
            cwd = workdir
        attrs = (
            self._span_attributes(trial, model_id=model_id)
            if trial is not None
            else benchy_attributes()
        )
        metadata = manifest.manifest.get("metadata") or {}
        pin = metadata.get("install_pin") or {}
        if kind == "pip" and pin.get("kind") == "source-commit":
            # Aider's setuptools-scm file list is derived from git. The harness
            # copy deliberately excludes .git; create a local commit so package
            # data (aider/resources/*.yml) is included in the installed wheel
            # or editable install, exactly as the onboarding gate does.
            has_git = group.exec("command -v git", cwd=cwd, timeout=30, env={}).ok
            family = str(metadata.get("harness_family") or "")
            if not has_git:
                from benchy.execution.harness_image import exact_pypi_fallback

                fallback = exact_pypi_fallback(manifest.manifest)
                if fallback is not None:
                    # Benchmark images are usually minimal and often omit git.
                    # The exact package release is the same code the source
                    # commit declares; install that instead of failing the
                    # whole trial on a tool the harness does not need at run
                    # time. Keep the exact version, never "latest".
                    command = fallback.command
                    if trial is not None:
                        self._event(trial, "harness.install_fallback", {
                            "reason": "git is absent from the agent image",
                            "package": fallback.package,
                            "version": fallback.version,
                            "base_image": task.environment.get("base_image") or "",
                        })
                elif family != "aider":
                    raise InfraFailure(
                        FailureClass.INFRA_ENV,
                        "source-pinned harness install requires git in the agent image "
                        f"({task.environment.get('base_image') or 'unknown'}); no exact "
                        "PyPI fallback is available. Build a derived harness image "
                        "(keep BENCHY_HARNESS_IMAGE_PREPARE=1) or install git in the image.",
                        retryable=False,
                    )
                else:
                    manifest = group.exec(
                        "printf 'recursive-include aider/resources *\\n' > MANIFEST.in",
                        cwd=cwd,
                        timeout=30,
                        env={},
                    )
                    if not manifest.ok:
                        raise InfraFailure(
                            FailureClass.INFRA_ENV,
                            f"could not write MANIFEST.in for Aider install: {manifest.combined()[:500]}",
                            retryable=False,
                        )
            else:
                prepared = group.exec(
                    f"git config --global --add safe.directory {shlex.quote(str(cwd))} "
                    ">/dev/null 2>&1 || true; "
                    "git init -q . && git add -A && "
                    "git -c user.email=benchy@local -c user.name=benchy "
                    "commit -q -m benchy-source-pin",
                    cwd=cwd,
                    timeout=120,
                    env={},
                )
                if not prepared.ok:
                    raise InfraFailure(
                        FailureClass.INFRA_ENV,
                        "could not prepare source-pinned harness install: "
                        f"{prepared.combined()[:800]}",
                        retryable=False,
                    )
        with get_tracer().span(SPAN_SANDBOX_EXEC, attrs) as span:
            span.set_attribute("benchy.sandbox.operation", "install")
            result = group.exec(command, cwd=cwd, timeout=timeout, env={})
            span.set_attribute("benchy.sandbox.exit_code", result.exit_code)
        if not result.ok:
            raise InfraFailure(
                FailureClass.INFRA_ENV,
                f"install command failed ({result.exit_code}): {result.combined()[:800]}",
                retryable=True,
            )

    def _run_process_agent(
        self,
        group: Any,
        gateway: Gateway,
        manifest: HarnessRecord,
        task: TaskDef,
        trial: Trial,
        run: Run,
        model: ModelRef,
        *,
        timeout_s: int | None = None,
    ) -> None:
        if timeout_s is None:
            timeout_s = int(
                (manifest.manifest.get("capabilities") or {}).get("timeout_s")
                or (manifest.manifest.get("entrypoint") or {}).get("timeout_s")
                or 900
            )
        entry = manifest.manifest.get("entrypoint") or {}
        template = str(entry.get("command_template") or "")
        if not template:
            raise InfraFailure(FailureClass.INFRA_ENV, "manifest has no entrypoint command", retryable=False)
        if isinstance(group, LocalGroup):
            workdir = str(group.workspace)
            harness_dir = str(group.harness_dir)
        else:
            # Real benchmarks declare their own workdir (Terminal-Bench uses
            # /app); do not force the demo harness /workspace.
            workdir = str(
                task.environment.get("workdir")
                or getattr(group, "workspace", "")
                or "/workspace"
            )
            harness_dir = "/opt/benchy-harness"
        values = {
            "instruction": task.instruction,
            "model": model.model_id,
            "base_url": gateway.base_url,
            "api_key": "benchy-gateway",
            "max_steps": str(bound_for_manifest(manifest.manifest)[0]),
            "workdir": workdir,
            "task_dir": workdir,
            "harness_dir": harness_dir,
        }
        quoted = {key: shlex.quote(value) for key, value in values.items()}
        command = _substitute(template, quoted)
        env = {
            "BENCHY_TASK_ID": task.task_id,
            "BENCHY_MODEL": model.model_id,
            "BENCHY_MAX_STEPS": values["max_steps"],
            "BENCHY_BASE_URL": gateway.base_url,
            "OPENAI_API_BASE": gateway.base_url,
            "OPENAI_API_KEY": "benchy-gateway",
        }
        for key, value in (entry.get("env") or {}).items():
            env[str(key)] = _substitute(str(value), values)
        # §1.5: the overlay's launch config arrives read-only at a fixed path;
        # the entrypoint learns about it by env var, never by an edited template.
        overlay_dir = str(getattr(group, "overlay_dir", "") or "")
        if overlay_dir:
            env["BENCHY_OVERLAY_DIR"] = overlay_dir
        entry_workdir = entry.get("workdir") or harness_dir
        if entry_workdir in {"/workspace", "workspace"} and task.environment.get("workdir"):
            entry_workdir = str(task.environment["workdir"])
        cwd = group.map_path(entry_workdir) if isinstance(group, LocalGroup) else entry_workdir
        oom_after = None
        inject = (run.spec.metadata or {}).get("inject") or {}
        if inject.get("oom_harness") and trial.attempts <= 1:
            oom_after = 0.05

        def on_line(line: str) -> None:
            self._log(trial, line)

        try:
            exec_attrs = self._span_attributes(trial, model_id=model.model_id)
            with get_tracer().span(SPAN_SANDBOX_EXEC, exec_attrs) as span:
                span.set_attribute("benchy.sandbox.operation", "agent")
                span.set_attribute("benchy.sandbox.gateway_host", gateway.base_url)
                result = group.exec(
                    command,
                    cwd=cwd,
                    env=env,
                    timeout=timeout_s,
                    on_line=on_line,
                    oom_after_s=oom_after,
                )
                span.set_attribute("benchy.sandbox.exit_code", result.exit_code)
        except SandboxOOM:
            raise
        except SandboxTimeout as exc:
            raise InfraFailure(FailureClass.INFRA_SANDBOX, str(exc), retryable=True) from exc

        if not result.ok:
            text = result.combined()
            lowered = text.lower()
            stats = self._gateway_stats(trial)
            if stats.get("statuses") and any(code in {429, 500, 502, 503, 504} for code in stats["statuses"]):
                raise InfraFailure(
                    FailureClass.INFRA_MODEL,
                    f"model endpoint returned {stats['statuses']}: {text[:500]}",
                    retryable=True,
                )
            if gateway_route_error(text):
                raise InfraFailure(
                    FailureClass.INFRA_MODEL,
                    "gateway route unreachable at "
                    f"{gateway.base_url}: {text[:600]}",
                    retryable=True,
                    evidence={"route": gateway.base_url},
                )
            if "rate limit" in lowered or "429" in lowered or "502" in lowered or "503" in lowered:
                raise InfraFailure(FailureClass.INFRA_MODEL, f"model endpoint failure: {text[:500]}", retryable=True)
            raise InfraFailure(
                FailureClass.HARNESS_CRASH,
                f"harness exited {result.exit_code}: {text[:800]}",
                retryable=True,
            )

    # -- harness-tree assertion (§1.4 surface 1) ---------------------------

    @staticmethod
    def _harness_tree_state(group: Any) -> tuple[str, dict[str, str], str]:
        """``(digest, per-file map, error)`` for the harness tree.

        An error is returned rather than raised so the caller can distinguish
        "the tree cannot be read at READY" (infra) from "the tree disappeared
        during the trial" (a mutation, and therefore an exclusion).
        """
        try:
            return (
                harness_tree_hash(group),
                harness_tree_snapshot(group),
                "",
            )
        except (SandboxError, OSError) as exc:  # FileNotFoundError is an OSError
            return "", {}, f"{type(exc).__name__}: {exc}"[:300]

    def _assert_harness_tree(
        self,
        group: Any,
        trial: Trial,
        *,
        before: str,
        before_files: dict[str, str],
        overlay_digest: str,
    ) -> dict[str, Any]:
        """Capture ``harness_tree_after`` and record the assertion + event."""
        after, after_files, capture_error = self._harness_tree_state(group)
        assertion: dict[str, Any] = {
            "surface": "harness",
            "leg": "tree",
            "harness_tree_before": before,
            "harness_tree_after": after,
            "identical": bool(after) and after == before,
            "overlay_digest": overlay_digest,
            "harness_dir": str(group.map_path(HARNESS_TREE_PATH)),
        }
        if not assertion["identical"]:
            if capture_error:
                assertion["error"] = capture_error
                changed: list[str] = []
            else:
                diff = json.loads(build_fsdiff(before_files, after_files))
                changed = sorted((diff.get("changes") or {}).keys())
            assertion["changed_paths"] = changed[:50]
        verification = dict(trial.verification or {})
        verification["harness_tree"] = assertion
        trial.verification = verification
        self._event(trial, "overlay.tree_asserted", dict(assertion))
        return assertion

    def _exclude_harness_mutation(
        self, claim: Claim, run: Run, trial: Trial, assertion: dict[str, Any]
    ) -> Trial:
        """A moved harness tree: exclude, verdict ERROR, name the evidence.

        Never ``MODEL_FAIL`` and never scored — the object under test moved, so
        the trial is not a measurement of the model.
        """
        failure = FailureClass.HARNESS_TREE_MUTATED
        changed = [str(path) for path in assertion.get("changed_paths") or []]
        reason = (
            f"{failure.value}: the harness tree moved during the trial "
            f"({len(changed)} changed path(s)"
            + (f"; first: {changed[0]}" if changed else "; tree unreadable")
            + ")"
        )
        trial.failure_class = failure
        trial.excluded = True
        trial.verdict = Verdict.ERROR
        trial.exclude_reason = reason
        evidence = {
            key: assertion[key]
            for key in (
                "surface",
                "leg",
                "harness_tree_before",
                "harness_tree_after",
                "overlay_digest",
                "harness_dir",
                "changed_paths",
            )
            if key in assertion
        }
        self._record_exclusion(trial, reason, failure, evidence=evidence)
        self._set(
            trial,
            TrialState.DEAD,
            "trial.excluded",
            {
                "reason": reason,
                "failure_class": failure.value,
                "attempts": trial.attempts,
                "evidence": evidence,
            },
        )
        self.store.finish_attempt(
            trial.trial_id,
            claim.attempt.attempt,
            state="FAILED",
            failure_class=failure.value,
            reason=reason,
        )
        self._action(
            trial,
            ActionType.ESCALATE,
            "the harness tree moved under a running trial; the measurement is voided",
            payload={"failure_class": failure.value, "changed_paths": changed},
            status=ActionStatus.SUCCEEDED,
        )
        self._release(claim)
        self.store.append_event(
            trial.run_id,
            "trial.result",
            {
                "state": trial.state.value,
                "verdict": trial.verdict.value,
                "failure_class": failure.value,
                "excluded": True,
                "reason": reason,
            },
            trial_id=trial.trial_id,
        )
        self._tier_b_early_check(run, trial)
        return trial

    def _run_simulated_agent(
        self,
        group: LocalGroup,
        gateway: Gateway,
        task: TaskDef,
        trial: Trial,
        run: Run,
        model: ModelRef,
        attempt: Attempt,
    ) -> None:
        simulate = task.metadata.get("simulate") or {}
        if simulate.get("crash"):
            self._log(trial, "agent crashed before producing a plan")
            raise InfraFailure(FailureClass.HARNESS_CRASH, "simulated harness crash", retryable=True)
        calls = int(simulate.get("calls") or 2)
        delay = float(simulate.get("delay_s") or self.settings.sim_delay)
        plan_files: dict[str, str] = {}
        for index in range(1, calls + 1):
            self._log(trial, f"agent step {index}/{calls}: calling {model.model_id}")
            prompt = (
                f"BENCHY_TASK_ID={task.task_id}\n{task.instruction}\n"
                "Return the fixture file plan."
            )
            if (run.spec.metadata or {}).get("inject", {}).get("token_cap"):
                prompt = prompt + (" x" * 300_000)
            try:
                payload = self._chat(gateway, model, prompt)
            except BudgetStop:
                raise
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    if gateway.stats.budget_exceeded:
                        raise BudgetStop(gateway.stats.budget_reason) from exc
                    raise InfraFailure(FailureClass.INFRA_MODEL, f"model rate limit: {exc.code}", retryable=True) from exc
                if exc.code >= 500:
                    raise InfraFailure(FailureClass.INFRA_MODEL, f"model endpoint error: {exc.code}", retryable=True) from exc
                raise InfraFailure(FailureClass.INFRA_MODEL, f"model call failed: {exc.code}", retryable=True) from exc
            except urllib.error.URLError as exc:
                raise InfraFailure(
                    FailureClass.INFRA_MODEL,
                    f"gateway route unreachable at {gateway.base_url}: {exc.reason}",
                    retryable=True,
                    evidence={"route": gateway.base_url},
                ) from exc
            except (TimeoutError, ConnectionError, OSError) as exc:
                raise InfraFailure(
                    FailureClass.INFRA_MODEL,
                    f"gateway route unreachable at {gateway.base_url}: {exc}",
                    retryable=True,
                    evidence={"route": gateway.base_url},
                ) from exc
            content = ""
            try:
                content = payload["choices"][0]["message"]["content"]
                plan = json.loads(content)
                plan_files.update({str(k): str(v) for k, v in (plan.get("files") or {}).items()})
            except Exception:
                pass
            self._log(trial, f"agent step {index}/{calls}: model responded")
            if delay:
                time.sleep(delay)
        if simulate.get("agent") == "fail":
            for path in list(plan_files):
                plan_files[path] = "wrong\n"
            if not plan_files:
                plan_files["wrong.txt"] = "wrong\n"
        if not plan_files:
            raise InfraFailure(FailureClass.HARNESS_CRASH, "simulated agent produced no files", retryable=True)
        for relative, content in plan_files.items():
            safe = safe_relative(relative)
            group.put_text(safe, content)
            self._log(trial, f"wrote {safe} ({len(content)} bytes)")

    def _chat(self, gateway: Gateway, model: ModelRef, prompt: str) -> dict[str, Any]:
        body = {
            "model": model.model_id,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": "You are a coding agent. Return JSON."},
                {"role": "user", "content": prompt},
            ],
        }
        request = urllib.request.Request(
            gateway.base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer benchy-gateway"},
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))

    # -- gateway ----------------------------------------------------------

    def _wait_for_gateway(self, group: Any, gateway: Gateway, trial: Trial) -> None:
        """Best-effort TCP preflight for the per-trial gateway route.

        Docker Desktop can briefly reject the host-gateway route while the
        bridge/port proxy is being wired. The harness still retries and the
        failure is classified as INFRA_MODEL, but waiting here avoids burning
        an attempt on a route that is about to become reachable.
        """
        try:
            parsed = urlparse(gateway.base_url)
            host = parsed.hostname or ""
            port = parsed.port
        except Exception:
            host, port = "", None
        if not host or not port:
            return
        command = (
            "for i in 1 2 3 4 5 6 7 8; do "
            f"(exec 3<>/dev/tcp/{host}/{port}) 2>/dev/null && exit 0; "
            "sleep 0.5; done; exit 1"
        )
        try:
            probe = group.exec(
                command, cwd=None, timeout=15, env={}, stdin_closed=True
            )
        except Exception as exc:  # noqa: BLE001 - best effort only
            self._event(
                trial,
                "gateway.route_preflight_error",
                {"host": host, "port": port, "error": f"{type(exc).__name__}: {exc}"[:300]},
            )
            return
        if not probe.ok:
            self._event(
                trial,
                "gateway.route_unreachable",
                {"host": host, "port": port, "route": gateway.base_url},
            )
        else:
            self._event(
                trial,
                "gateway.route_ready",
                {"host": host, "port": port},
            )

    def _start_gateway(
        self, run: Run, trial: Trial, model: ModelRef, manifest: HarnessRecord
    ) -> Gateway:
        if model.provider == "benchy-fake":
            if self.fake_model is None:
                raise InfraFailure(FailureClass.INFRA_MODEL, "fixture model server is not running", retryable=True)
            upstream = self.fake_model.base_url
            key = ""
        else:
            upstream = model.base_url
            key = self.settings.api_key_for(model.api_key_ref)
            if not upstream:
                raise InfraFailure(FailureClass.INFRA_MODEL, f"model {model.model_id} has no base URL", retryable=False)
        log_dir = self.settings.run_dir(trial.run_id) / "trials" / trial.trial_id
        log_dir.mkdir(parents=True, exist_ok=True)
        remaining = self._remaining_budget(run, exclude_trial=trial.trial_id)
        if trial.prompt_tokens or trial.completion_tokens:
            remaining["max_prompt_tokens"] = max(
                0, run.spec.budget.max_prompt_tokens - trial.prompt_tokens
            )
            remaining["max_completion_tokens"] = max(
                0, run.spec.budget.max_completion_tokens - trial.completion_tokens
            )
        bind, advertise = self.groups.gateway_bind()
        gateway = Gateway(
            GatewayConfig(
                run_id=trial.run_id,
                trial_id=trial.trial_id,
                model=model,
                upstream_base_url=upstream,
                upstream_api_key=key,
                log_path=log_dir / "gateway.jsonl",
                transcript_path=log_dir / "transcript.jsonl",
                max_prompt_tokens=int(remaining["max_prompt_tokens"]),
                max_completion_tokens=int(remaining["max_completion_tokens"]),
                max_usd=remaining["max_usd"],
                advertise_host=advertise,
                bind_host=bind,
                on_call=lambda call: self._on_gateway_call(run, trial, call),
            )
        )
        gateway.start()
        self._event(trial, "gateway.started", {
            "model": model.model_id,
            "price_known": model.price_known,
            "cost_status": price_status(
                model.price_known, model.input_per_1m, model.output_per_1m
            ),
            "pricing_source": model.pricing_source,
            "max_prompt_tokens": remaining["max_prompt_tokens"],
            "max_completion_tokens": remaining["max_completion_tokens"],
            "max_tokens_per_call": gateway.config.max_tokens_per_call,
            "max_usd": remaining["max_usd"],
            "base_url": gateway.base_url,
            "bind_host": bind,
            "advertise_host": advertise,
            "route": f"{advertise}:{gateway.port}",
        })
        return gateway

    def _on_gateway_call(self, run: Run, trial: Trial, call: dict[str, Any]) -> None:
        status = int(call.get("status") or 200)
        attrs = self._span_attributes(
            trial, model_id=str(call.get("model") or trial.model_id)
        )
        attrs["benchy.gateway.status"] = status
        attrs["benchy.gateway.duration_s"] = float(call.get("duration_s") or 0.0)
        attrs["benchy.gateway.cost_usd"] = float(call.get("cost_usd") or 0.0)
        attrs["benchy.gateway.cost_status"] = str(
            call.get("cost_status") or CostStatus.UNKNOWN.value
        )
        attrs["benchy.gateway.prompt_tokens"] = int(call.get("prompt_tokens") or 0)
        attrs["benchy.gateway.completion_tokens"] = int(call.get("completion_tokens") or 0)
        if status >= 400:
            attrs["benchy.failure_class"] = FailureClass.INFRA_MODEL.value
        with get_tracer().span(SPAN_GATEWAY, attrs):
            self._event(
                trial,
                "gateway.call",
                {
                    "model": call.get("model"),
                    "prompt_tokens": call.get("prompt_tokens", 0),
                    "completion_tokens": call.get("completion_tokens", 0),
                    "cost_usd": call.get("cost_usd", 0.0),
                    "price_known": call.get("price_known", True),
                    "usage_known": call.get("usage_known", True),
                    "cost_status": call.get("cost_status", CostStatus.UNKNOWN.value),
                    "status": status,
                    "duration_s": call.get("duration_s", 0.0),
                    "request_sha": call.get("request_sha", ""),
                },
            )
            self._account_gateway_call(trial, call)
            self._event(
                trial,
                "budget.update",
                {
                    "spent_usd": call.get("cost_usd", 0.0),
                    "prompt_tokens": call.get("prompt_tokens", 0),
                    "completion_tokens": call.get("completion_tokens", 0),
                    "price_known": call.get("price_known", True),
                    "usage_known": call.get("usage_known", True),
                    "cost_status": call.get("cost_status", CostStatus.UNKNOWN.value),
                    "usd_cap_enforceable": bool(
                        call.get("price_known", True) and call.get("usage_known", True)
                    ),
                },
            )

    def _account_gateway_call(self, trial: Trial, call: dict[str, Any]) -> None:
        try:
            current = self.store.get_trial(trial.trial_id)
            prompt = current.prompt_tokens + int(call.get("prompt_tokens") or 0)
            completion = current.completion_tokens + int(call.get("completion_tokens") or 0)
            cost = current.cost_usd + float(call.get("cost_usd") or 0.0)
            verification = dict(current.verification or {})
            gateway = dict(verification.get("gateway") or {})
            gateway["calls"] = int(gateway.get("calls", 0)) + 1
            gateway["prompt_tokens"] = int(gateway.get("prompt_tokens", 0)) + int(
                call.get("prompt_tokens") or 0
            )
            gateway["completion_tokens"] = int(gateway.get("completion_tokens", 0)) + int(
                call.get("completion_tokens") or 0
            )
            if not call.get("price_known", True):
                gateway["unknown_price_calls"] = int(gateway.get("unknown_price_calls", 0)) + 1
                gateway["unknown_prompt_tokens"] = int(
                    gateway.get("unknown_prompt_tokens", 0)
                ) + int(call.get("prompt_tokens") or 0)
                gateway["unknown_completion_tokens"] = int(
                    gateway.get("unknown_completion_tokens", 0)
                ) + int(call.get("completion_tokens") or 0)
            if not call.get("usage_known", True):
                gateway["unknown_usage_calls"] = int(gateway.get("unknown_usage_calls", 0)) + 1
            gateway["cost_usd"] = round(float(gateway.get("cost_usd", 0.0)) + float(call.get("cost_usd") or 0.0), 6)
            gateway["price_known"] = int(gateway.get("unknown_price_calls", 0)) == 0
            gateway["cost_status"] = observed_cost_status(
                calls=int(gateway.get("calls", 0)),
                unknown_price_calls=int(gateway.get("unknown_price_calls", 0)),
                unknown_usage_calls=int(gateway.get("unknown_usage_calls", 0)),
                cost_usd=float(gateway.get("cost_usd", 0.0)),
                fallback=str(call.get("cost_status") or CostStatus.UNKNOWN.value),
            )
            gateway["usd_cap_enforceable"] = (
                int(gateway.get("unknown_price_calls", 0)) == 0
                and int(gateway.get("unknown_usage_calls", 0)) == 0
            )
            verification["gateway"] = gateway
            self.store.set_trial_state(
                trial.trial_id,
                current.state,
                fence=self._fence_for(trial.trial_id, trial.attempts),
                prompt_tokens=prompt,
                completion_tokens=completion,
                cost_usd=round(cost, 6),
                verification=verification,
            )
        except Exception:
            pass

    def _gateway_stats(self, trial: Trial) -> dict[str, Any]:
        log_path = self.settings.run_dir(trial.run_id) / "trials" / trial.trial_id / "gateway.jsonl"
        calls = 0
        prompt = 0
        completion = 0
        cost = 0.0
        unknown = 0
        unknown_usage = 0
        unknown_prompt = 0
        unknown_completion = 0
        errors = 0
        statuses: list[int] = []
        budget_exceeded = False
        fallback_status = CostStatus.UNKNOWN.value
        if log_path.exists():
            for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                calls += 1
                prompt += int(row.get("prompt_tokens") or 0)
                completion += int(row.get("completion_tokens") or 0)
                cost += float(row.get("cost_usd") or 0.0)
                status = int(row.get("status") or 200)
                statuses.append(status)
                if not row.get("price_known", True):
                    unknown += 1
                    unknown_prompt += int(row.get("prompt_tokens") or 0)
                    unknown_completion += int(row.get("completion_tokens") or 0)
                if not row.get("usage_known", True):
                    # A streamed call that carried no usage object. Its token
                    # counts (and therefore cost) are unknown, not zero.
                    unknown_usage += 1
                if row.get("cost_status"):
                    fallback_status = str(row["cost_status"])
                if status >= 400:
                    errors += 1
                if row.get("budget_exceeded"):
                    budget_exceeded = True
        if unknown or unknown_usage:
            fallback_status = CostStatus.UNKNOWN.value
        elif calls == 0:
            fallback_status = str(
                ((trial.verification or {}).get("gateway") or {}).get("cost_status")
                or CostStatus.UNKNOWN.value
            )
        cost_status = observed_cost_status(
            calls=calls,
            unknown_price_calls=unknown,
            unknown_usage_calls=unknown_usage,
            cost_usd=cost,
            fallback=fallback_status,
        )
        return {
            "calls": calls,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "cost_usd": round(cost, 6),
            "unknown_price_calls": unknown,
            "unknown_usage_calls": unknown_usage,
            "unknown_prompt_tokens": unknown_prompt,
            "unknown_completion_tokens": unknown_completion,
            "cost_status": cost_status,
            "usd_cap_enforceable": unknown == 0 and unknown_usage == 0,
            "errors": errors,
            "statuses": statuses,
            "budget_exceeded": budget_exceeded,
            "price_known": unknown == 0,
        }

    # -- checkpoints ------------------------------------------------------

    def _span_attributes(self, trial: Trial, *, model_id: str = "") -> dict[str, Any]:
        return benchy_attributes(
            run_id=trial.run_id,
            trial_id=trial.trial_id,
            task_id=trial.task_id,
            model_id=model_id or trial.model_id,
            node_id="local",
            attempt=trial.attempts or 0,
            failure_class=trial.failure_class.value if trial.failure_class else "",
        )

    def _snapshot_workspace(self, trial: Trial, group: Any) -> dict[str, str]:
        """Capture the full workspace tree, using the driver's native snapshot.

        ``LocalGroup`` exposes a snapshot; Docker groups only expose path
        copies, so the workspace is copied into run staging and walked there.
        An empty dict means the workspace itself is empty (or unreadable); the
        capture still records a valid fsdiff and reports the file count.
        """
        if group is None:
            return {}
        driver = getattr(group, "driver", self.groups.driver)
        snapshotter = getattr(group, "snapshot", None)
        if callable(snapshotter):
            try:
                snapshot = snapshotter()
                if snapshot or driver != "docker":
                    return dict(snapshot or {})
            except Exception:
                pass
        staging = (
            self.settings.run_dir(trial.run_id)
            / "staging"
            / trial.trial_id
            / f"checkpoint-{int(time.time() * 1000)}"
        )
        try:
            staging.mkdir(parents=True, exist_ok=True)
            group.copy_out("/workspace", str(staging))
            root = staging / "workspace"
            if not root.exists():
                root = staging
            return snapshot_tree(root)
        except Exception:
            return {}
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _capture_checkpoint(
        self,
        claim: Claim,
        trial: Trial,
        group: Any,
        *,
        phase: str,
        resume_mode: str,
    ) -> Optional[Checkpoint]:
        if not trial.env_digest or not trial.manifest_hash:
            self._event(
                trial,
                "checkpoint.skipped",
                {
                    "phase": phase,
                    "reason": "trial has no env_digest/manifest_hash yet; not capturing an unverifiable checkpoint",
                },
            )
            return None
        current = self._snapshot_workspace(trial, group)
        try:
            transcript_offset = int(self._gateway_stats(trial)["calls"])
        except Exception:
            transcript_offset = 0
        try:
            checkpoint = self.checkpoints.capture(
                trial_id=trial.trial_id,
                run_id=trial.run_id,
                attempt=claim.attempt.attempt,
                env_digest=trial.env_digest,
                manifest_hash=trial.manifest_hash,
                baseline={},
                current=current,
                phase=phase,
                transcript_offset=transcript_offset,
                trial_state=trial.state.value,
                resume_mode=resume_mode,
            )
            self._event(
                trial,
                "checkpoint.created",
                {
                    "checkpoint_id": checkpoint.checkpoint_id,
                    "kind": checkpoint.kind,
                    "phase": phase,
                    "workspace_kind": (checkpoint.workspace or {}).get("kind", ""),
                    "file_count": (checkpoint.workspace or {}).get("file_count", 0),
                    "restorable": bool((checkpoint.workspace or {}).get("artifact_sha")),
                },
            )
            return checkpoint
        except Exception as exc:  # noqa: BLE001 - capture is disclosed, never fatal
            self._event(
                trial,
                "checkpoint.capture_failed",
                {"phase": phase, "reason": f"{type(exc).__name__}: {exc}"[:800]},
            )
            return None

    # -- collect / verify -------------------------------------------------

    def _collect(
        self, group: Any, task: TaskDef, trial: Trial, staging: Path, attempt: int
    ) -> tuple[str, dict[str, str | bytes], list[str]]:
        mode = task.verifier_mode
        artifacts_map: dict[str, str | bytes] = {}
        missing: list[str] = []
        patch = ""
        if mode == "artifact":
            # One collector for health and scored runs: Harbor artifact
            # mappings ({source, exclude}) must behave identically in both.
            # The old inline loop stringified the mapping into a literal path
            # and dropped every binary artifact from the scored trial.
            artifacts_map, missing = collect_task_artifacts(group, task, staging)
            for key, content in artifacts_map.items():
                normalized = key.lstrip("/") or "artifact"
                artifact = self.artifacts.put_run_bytes(
                    self.store,
                    trial.run_id,
                    content.encode("utf-8") if isinstance(content, str) else content,
                    trial_artifact_name(
                        trial.trial_id, attempt, f"artifacts/{normalized}"
                    ),
                    kind="artifact",
                    media_type="text/plain" if isinstance(content, str) else "application/octet-stream",
                )
                trial.evidence[f"artifact:{normalized}"] = artifact.sha256
                self._event(trial, "evidence.put", {
                    "name": artifact.name,
                    "sha256": artifact.sha256,
                    "size": artifact.size,
                })
        else:
            try:
                patch = group.diff()
            except Exception as exc:
                raise InfraFailure(FailureClass.INFRA_SANDBOX, f"patch collection failed: {exc}", retryable=True) from exc
            artifact = self.artifacts.put_run_text(
                self.store,
                trial.run_id,
                patch,
                trial_artifact_name(trial.trial_id, attempt, "patch"),
                kind="patch",
            )
            trial.evidence["patch"] = artifact.sha256
            self._event(
                trial,
                "evidence.put",
                {"name": artifact.name, "sha256": artifact.sha256, "size": artifact.size},
            )
        logs = group.logs(tail=1000) if hasattr(group, "logs") else ""
        if logs:
            artifact = self.artifacts.put_run_text(
                self.store,
                trial.run_id,
                logs,
                trial_artifact_name(trial.trial_id, attempt, "agent.log"),
                kind="log",
            )
            trial.evidence["agent_log"] = artifact.sha256
        # Gateway transcript is evidence, even when the run is excluded.
        transcript = self.settings.run_dir(trial.run_id) / "trials" / trial.trial_id / "transcript.jsonl"
        if transcript.exists():
            artifact = self.artifacts.put_run_text(
                self.store,
                trial.run_id,
                transcript.read_text(encoding="utf-8", errors="replace"),
                trial_artifact_name(trial.trial_id, attempt, "transcript.jsonl"),
                kind="transcript",
            )
            trial.evidence["transcript"] = artifact.sha256
        return patch, artifacts_map, missing

    def _finish_verdict(
        self,
        claim: Claim,
        run: Run,
        task: TaskDef,
        outcome: VerificationOutcome,
        patch: str,
        gateway_stats: dict[str, Any],
        started: float,
        group: Any = None,
    ) -> Trial:
        trial = claim.trial
        # The harness-tree assertion is captured before verification; keep it in
        # the persisted verification payload when the verifier's own dict replaces
        # ``trial.verification`` below.
        tree_assertion = dict((trial.verification or {}).get("harness_tree") or {})
        # A ceiling below the harness's own workflow is a setup defect, not a
        # model failure: exclude it with evidence instead of scoring it.
        budget_evidence = None
        if not outcome.excluded and outcome.verdict is not Verdict.PASS:
            try:
                budget_evidence = setup_budget_evidence(self._manifest(run).manifest)
            except Exception:  # noqa: BLE001 - a report must not depend on the row
                budget_evidence = None
        if budget_evidence is not None:
            outcome = replace(
                outcome,
                verdict=None,
                excluded=True,
                failure_class=FailureClass.SETUP_BUDGET,
                detail=(
                    f"applied_steps={budget_evidence['applied_steps']} < "
                    f"floor_steps={budget_evidence['floor_steps']} "
                    f"({budget_evidence['floor_source']})"
                ),
            )
        attempt = claim.attempt.attempt
        for repeat in outcome.repeats:
            artifact = self.artifacts.put_run_text(
                self.store,
                trial.run_id,
                repeat.output,
                trial_artifact_name(trial.trial_id, attempt, f"verifier/run-{repeat.repeat}.log"),
                kind="verifier",
            )
            trial.evidence[f"verifier_run_{repeat.repeat}"] = artifact.sha256
        verification_payload = outcome.to_dict()
        verification_payload["gateway"] = gateway_stats
        if tree_assertion:
            verification_payload["harness_tree"] = tree_assertion
        if budget_evidence is not None:
            verification_payload["budget"] = budget_evidence
        verification_payload["repeats_requested"] = run.spec.verification.repeats
        timeout_payload = dict((trial.verification or {}).get("timeout") or {})
        if timeout_payload:
            verification_payload["timeout"] = timeout_payload
        harness_image_payload = dict((trial.verification or {}).get("harness_image") or {})
        if harness_image_payload:
            verification_payload["harness_image"] = harness_image_payload
        trace_id = self._trace_ids.get(trial.trial_id, "")
        if trace_id:
            verification_payload["trace_id"] = trace_id
        artifact = self.artifacts.put_run_json(
            self.store,
            trial.run_id,
            verification_payload,
            trial_artifact_name(trial.trial_id, attempt, "verification.json"),
            kind="verification",
        )
        trial.evidence["verification"] = artifact.sha256
        trial.cost_usd = float(gateway_stats["cost_usd"])
        trial.prompt_tokens = int(gateway_stats["prompt_tokens"])
        trial.completion_tokens = int(gateway_stats["completion_tokens"])
        trial.duration_s = time.time() - started
        trial.env_digest = trial.env_digest or outcome.environment_digest
        trial.verification = verification_payload
        trial.evidence.update(
            {f"repeat_{r.repeat}": r.verdict.value for r in outcome.repeats}
        )
        if outcome.excluded:
            trial.verdict = None
            trial.failure_class = outcome.failure_class
            trial.excluded = True
            trial.exclude_reason = (
                f"{outcome.failure_class.value}: {outcome.detail or outcome.confidence}"
            )
            event: dict[str, Any] = {
                "reason": trial.exclude_reason,
                "failure_class": trial.failure_class.value,
                "confidence": outcome.confidence,
            }
            if budget_evidence is not None:
                event["evidence"] = budget_evidence
                self._record_exclusion(
                    trial, trial.exclude_reason, outcome.failure_class,
                    evidence=budget_evidence,
                )
            self._set(trial, TrialState.DEAD, "trial.excluded", event)
        else:
            trial.verdict = outcome.verdict
            trial.failure_class = outcome.failure_class
            trial.excluded = False
            trial.exclude_reason = ""
            self._set(trial, TrialState.VERDICT, "trial.state", {
                "from": TrialState.VERIFYING.value,
                "to": TrialState.VERDICT.value,
                "verdict": outcome.verdict.value if outcome.verdict else None,
                "confidence": outcome.confidence,
            })
        checkpoint = self._capture_checkpoint(
            claim,
            trial,
            group,
            phase="TRIAL_BOUNDARY",
            resume_mode="checkpoint_only",
        )
        if checkpoint is not None:
            self._event(trial, "checkpoint.created", {
                "checkpoint_id": checkpoint.checkpoint_id,
                "kind": checkpoint.kind,
                "workspace_kind": (checkpoint.workspace or {}).get("kind", ""),
                "restorable": bool((checkpoint.workspace or {}).get("artifact_sha")),
            })
        try:
            get_metrics().cost_per_trial(
                float(trial.cost_usd or 0.0),
                trial_id=trial.trial_id,
                model_id=trial.model_id,
                cost_status=trial.cost_status,
            )
        except Exception:
            pass
        self.store.finish_attempt(
            trial.trial_id,
            claim.attempt.attempt,
            state="SUCCEEDED" if not trial.excluded else "FAILED",
            failure_class=trial.failure_class.value,
            reason=trial.exclude_reason,
        )
        self._release(claim)
        self.store.append_event(
            trial.run_id,
            "trial.result",
            {
                "state": trial.state.value,
                "verdict": trial.verdict.value if trial.verdict else None,
                "failure_class": trial.failure_class.value,
                "excluded": trial.excluded,
                "confidence": outcome.confidence,
                "cost_usd": trial.cost_usd,
                "cost_status": trial.cost_status,
                "prompt_tokens": trial.prompt_tokens,
                "completion_tokens": trial.completion_tokens,
                "timeout_s": timeout_payload.get("effective_s"),
            },
            trial_id=trial.trial_id,
        )
        self._tier_b_early_check(run, trial)
        return trial

    # -- failure handling -------------------------------------------------

    def _handle_infra(
        self,
        claim: Claim,
        run: Run,
        failure_class: FailureClass,
        reason: str,
        *,
        retryable: bool,
        group: Any = None,
        evidence: dict[str, str] | None = None,
    ) -> Trial:
        trial = claim.trial
        trial.failure_class = failure_class
        event_data = {
            "failure_class": failure_class.value,
            "reason": reason[:1500],
            "attempt": trial.attempts,
            "retryable": retryable,
        }
        if evidence:
            event_data["evidence"] = dict(evidence)
        self._set(
            trial,
            TrialState.INFRA_FAILED,
            "trial.interrupted",
            event_data,
        )
        try:
            get_metrics().infra_failure(failure_class.value)
        except Exception:
            pass
        self.store.finish_attempt(
            trial.trial_id,
            claim.attempt.attempt,
            state="FAILED",
            failure_class=failure_class.value,
            reason=reason,
        )
        max_attempts = 1 + max(0, run.spec.retries.max_infra)
        can_retry = retryable and trial.attempts < max_attempts and run.status is not RunStatus.CANCELLED
        self._capture_checkpoint(
            claim,
            trial,
            group,
            phase="MID_TRIAL" if can_retry else "TRIAL_BOUNDARY",
            resume_mode="checkpoint_only",
        )
        if can_retry:
            action = self._action(
                trial,
                ActionType.RESTART_TRIAL,
                f"{failure_class.value}: {reason[:400]}; attempt {trial.attempts} failed, "
                f"restarting in a fresh sandbox",
                payload={"attempt": trial.attempts, "max_attempts": max_attempts},
                status=ActionStatus.SUCCEEDED,
            )
            self._set(
                trial,
                TrialState.PENDING,
                "trial.state",
                {"from": TrialState.INFRA_FAILED.value, "to": TrialState.PENDING.value,
                 "action_id": action.action_id, "reason": "bounded retry"},
            )
            self._release(claim)
            return trial
        # Terminal exclusion: disclose, never launder into a model failure.
        trial.excluded = True
        trial.verdict = None
        trial.exclude_reason = (
            f"{failure_class.value}: {reason[:800]}"
            if retryable
            else f"{failure_class.value}: {reason[:800]} (not retryable)"
        )
        self._record_exclusion(trial, trial.exclude_reason, failure_class)
        self._set(
            trial,
            TrialState.DEAD,
            "trial.excluded",
            {
                "reason": trial.exclude_reason,
                "failure_class": failure_class.value,
                "attempts": trial.attempts,
            },
        )
        self._action(
            trial,
            ActionType.ESCALATE,
            f"retry budget exhausted after {trial.attempts} attempt(s); excluded with reason",
            payload={"failure_class": failure_class.value, "reason": reason[:1000]},
            status=ActionStatus.SUCCEEDED,
        )
        self._release(claim)
        self.store.append_event(
            trial.run_id,
            "trial.result",
            {
                "state": trial.state.value,
                "verdict": None,
                "failure_class": failure_class.value,
                "excluded": True,
                "reason": trial.exclude_reason,
            },
            trial_id=trial.trial_id,
        )
        self._tier_b_early_check(run, trial)
        return trial

    def _handle_budget(self, claim: Claim, run: Run, reason: str) -> Trial:
        trial = claim.trial
        trial.failure_class = FailureClass.BUDGET_EXHAUSTED
        trial.excluded = True
        trial.verdict = None
        trial.exclude_reason = f"BUDGET_EXHAUSTED: {reason}"
        self._record_exclusion(trial, trial.exclude_reason, FailureClass.BUDGET_EXHAUSTED)
        self._set(
            trial,
            TrialState.DEAD,
            "budget.killed",
            {"reason": trial.exclude_reason, "attempt": trial.attempts},
        )
        self.store.finish_attempt(
            trial.trial_id,
            claim.attempt.attempt,
            state="FAILED",
            failure_class=FailureClass.BUDGET_EXHAUSTED.value,
            reason=reason,
        )
        self._action(
            trial,
            ActionType.PAUSE,
            f"budget killed the trial: {reason}",
            payload={"reason": reason},
            status=ActionStatus.SUCCEEDED,
        )
        if run.status in {RunStatus.RUNNING, RunStatus.QUEUED}:
            self.store.set_run_status(run.run_id, RunStatus.PAUSED)
            self.store.append_event(
                run.run_id,
                "run.paused",
                {"reason": "budget exhausted", "trial_id": trial.trial_id},
            )
        self._release(claim)
        self.store.append_event(
            trial.run_id,
            "trial.result",
            {
                "state": trial.state.value,
                "verdict": None,
                "failure_class": FailureClass.BUDGET_EXHAUSTED.value,
                "excluded": True,
                "reason": trial.exclude_reason,
            },
            trial_id=trial.trial_id,
        )
        self._tier_b_early_check(run, trial)
        return trial

    def _handle_unexpected(self, claim: Claim, run: Run, exc: Exception) -> Trial:
        self.store.append_event(
            claim.trial.run_id,
            "trial.exception",
            {"type": type(exc).__name__, "message": str(exc)[:800]},
            trial_id=claim.trial.trial_id,
        )
        return self._handle_infra(
            claim,
            run,
            FailureClass.INFRA_SANDBOX,
            f"controller error: {type(exc).__name__}: {exc}",
            retryable=True,
        )

    def _dead(self, claim: Claim, failure_class: FailureClass, reason: str, *, retry: bool) -> Trial:
        trial = claim.trial
        trial.excluded = True
        trial.failure_class = failure_class
        trial.exclude_reason = f"{failure_class.value}: {reason}"
        self._record_exclusion(trial, trial.exclude_reason, failure_class)
        self._set(trial, TrialState.DEAD, "trial.excluded", {
            "reason": trial.exclude_reason, "failure_class": failure_class.value,
        })
        self._release(claim)
        return trial

    def _record_exclusion(
        self,
        trial: Trial,
        reason: str,
        failure_class: FailureClass,
        *,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        payload = {
            "trial_id": trial.trial_id,
            "task_id": trial.task_id,
            "model_id": trial.model_id,
            "reason": reason,
            "failure_class": failure_class.value,
            "recorded_at": time.time(),
        }
        if evidence:
            payload["evidence"] = dict(evidence)
        artifact = self.artifacts.put_run_json(
            self.store,
            trial.run_id,
            payload,
            trial_artifact_name(trial.trial_id, trial.attempts or 1, "exclusion.json"),
            kind="exclusion",
        )
        trial.evidence = {**dict(trial.evidence or {}), "exclusion": artifact.sha256}

    def _finish_cancelled(self, claim: Claim, reason: str) -> None:
        trial = claim.trial
        trial.excluded = True
        trial.failure_class = FailureClass.POLICY_BLOCKED
        trial.exclude_reason = reason
        self._record_exclusion(trial, reason, FailureClass.POLICY_BLOCKED)
        self._set(trial, TrialState.DEAD, "trial.excluded", {"reason": reason})
        self._release(claim)

    # -- persistence / events ---------------------------------------------

    def _set(self, trial: Trial, state: TrialState, event_kind: str, data: dict[str, Any]) -> None:
        current = self.store.get_trial(trial.trial_id)
        fence = current_state = current.state
        if current_state is not state:
            ensure_trial(current_state, state)
        # The fence is carried through the lease on the claim; callers pass it
        # by updating via _lease_fence. It is attached in _execute's claim.
        trial.state = state
        trial.updated_at = time.time()
        fence_value = self._fence_for(trial.trial_id, trial.attempts)
        ok = self.store.set_trial_state(
            trial.trial_id,
            state,
            fence=fence_value,
            verdict=trial.verdict,
            failure_class=trial.failure_class,
            excluded=trial.excluded,
            exclude_reason=trial.exclude_reason,
            attempts=trial.attempts,
            cost_usd=trial.cost_usd,
            prompt_tokens=trial.prompt_tokens,
            completion_tokens=trial.completion_tokens,
            duration_s=trial.duration_s,
            env_digest=trial.env_digest,
            manifest_hash=trial.manifest_hash,
            evidence=trial.evidence,
            verification=trial.verification,
        )
        if not ok:
            raise StaleWorker(f"stale lease for trial {trial.trial_id}")
        self.store.append_event(
            trial.run_id,
            event_kind,
            data,
            trial_id=trial.trial_id,
            actor={"type": "system", "id": "executor"},
        )

    def _fence_for(self, trial_id: str, attempt: int | None = None) -> Optional[int]:
        if attempt is not None:
            known = self._fences.get((trial_id, int(attempt)))
            if known is not None:
                return known
        known = self._fences.get(trial_id)
        if known is not None:
            return known
        lease = self.store.active_lease(trial_id)
        return lease.fence if lease else None

    def _event(self, trial: Trial, kind: str, data: dict[str, Any]) -> None:
        self.store.append_event(
            trial.run_id, kind, data, trial_id=trial.trial_id, actor={"type": "system", "id": "executor"}
        )

    def _log(self, trial: Trial, line: str) -> None:
        if not line:
            return
        self.store.append_event(
            trial.run_id,
            "sandbox.log",
            {"chunk": line + "\n", "stream": "agent"},
            trial_id=trial.trial_id,
        )

    def _action(
        self,
        trial: Trial,
        action_type: ActionType,
        reason: str,
        *,
        payload: dict[str, Any] | None = None,
        status: ActionStatus = ActionStatus.SUCCEEDED,
    ) -> Action:
        action = Action.create(
            run_id=trial.run_id,
            type=action_type,
            actor="system",
            actor_id="guardian",
            reason=reason,
            trial_id=trial.trial_id,
            task_id=trial.task_id,
            payload=payload,
        )
        self.store.save_action(action)
        self.store.append_event(
            trial.run_id, "action.proposed", action.to_dict(), trial_id=trial.trial_id,
            actor={"type": "system", "id": "guardian"},
        )
        self.store.update_action(
            action.action_id,
            status=status.value,
            result={"ok": status is ActionStatus.SUCCEEDED, "reason": reason},
        )
        event_kind = "action.succeeded" if status is ActionStatus.SUCCEEDED else "action.failed"
        action.status = status
        action.result = {"ok": status is ActionStatus.SUCCEEDED, "reason": reason}
        self.store.append_event(
            trial.run_id, event_kind, action.to_dict(), trial_id=trial.trial_id,
            actor={"type": "system", "id": "guardian"},
        )
        return action

    def _release(self, claim: Claim) -> None:
        self.store.release_lease(claim.lease.lease_id, fence=claim.lease.fence)

    def _safe_destroy(self, claim: Claim, group: Any = None) -> None:
        try:
            if group is not None:
                driver = getattr(group, "driver", self.groups.driver)
                with get_tracer().span(
                    SPAN_SANDBOX_DESTROY,
                    self._span_attributes(claim.trial),
                ) as span:
                    span.set_attribute("benchy.sandbox.group_id", group.group_id)
                    span.set_attribute("benchy.sandbox.driver", str(driver))
                    self.groups.destroy(group)
                self.store.append_event(
                    claim.trial.run_id,
                    "sandbox.destroyed",
                    {"group_id": group.group_id, "purpose": getattr(group, "purpose", "agent"),
                     "driver": driver},
                    trial_id=claim.trial.trial_id,
                )
        except Exception:
            pass

    # -- injections (fixtures only) ---------------------------------------

    def _inject_oom(self, run: Run, trial: Trial, attempt: int) -> bool:
        inject = (run.spec.metadata or {}).get("inject") or {}
        if not inject:
            return False
        if inject.get("oom"):
            spec = inject["oom"]
            if isinstance(spec, dict):
                if spec.get("task_id") and spec["task_id"] != trial.task_id:
                    return False
                if spec.get("attempt") and int(spec["attempt"]) != attempt:
                    return False
                if spec.get("trial_index") and int(spec["trial_index"]) != trial.trial_index:
                    return False
                return attempt <= int(spec.get("times", 1))
            if isinstance(spec, int):
                return trial.trial_index == spec and attempt == 1
        if inject.get("oom_trial_index"):
            return trial.trial_index == int(inject["oom_trial_index"]) and attempt == 1
        return False

    def _flaky_sequence(
        self, run: Run, task: TaskDef, secrets: dict[str, Any]
    ) -> Optional[list[str]]:
        sequence = secrets.get("verdict_sequence")
        if sequence:
            return [str(item) for item in sequence]
        inject = (run.spec.metadata or {}).get("inject") or {}
        flaky = inject.get("verifier_flaky") or []
        if task.task_id in flaky or task.metadata.get("simulate", {}).get("verifier") == "flaky":
            return ["PASS", "FAIL"]
        return None

    def _tier_b_early_check(self, run: Run, trial: Trial) -> None:
        """Tier B early emission (additive, never changes the verdict).

        Guardian.observe() remains the authoritative Tier B pass at finalize.
        This helper emits the same ``health.gate`` codes mid-run so drift is
        visible before the run ends. It never mutates trial state, scores, or
        measurement material, and it skips codes already emitted for the run.
        """
        try:
            trials = self.store.list_trials(run.run_id)
            terminal = [t for t in trials if t.state in {TrialState.VERDICT, TrialState.DEAD}]
            if not terminal and trial.state not in {TrialState.VERDICT, TrialState.DEAD}:
                return
            seen: set[str] = set()
            try:
                for event in self.store.list_events(run.run_id, kind="health.gate", limit=1000):
                    code = str((event.data or {}).get("code") or "")
                    if code:
                        seen.add(code)
            except Exception:
                pass

            def _emit(code: str, detail: str, level: str = "warn") -> None:
                if code in seen:
                    return
                seen.add(code)
                self.store.append_event(
                    run.run_id,
                    "health.gate",
                    {"level": level, "code": code, "detail": detail, "tier": "B"},
                    trial_id=trial.trial_id,
                    actor={"type": "rule", "id": "guardian"},
                )

            # Unknown price fires as soon as any call is unpriced.
            unknown = sum(
                int((t.verification or {}).get("gateway", {}).get("unknown_price_calls", 0))
                for t in trials
            )
            if unknown:
                _emit("UNKNOWN_PRICE", f"{unknown} model call(s) had no known price; cost is unknown")

            # Cost doubling vs plan (unknown-price totals are excluded).
            plan = run.plan
            spent = round(sum(float(t.cost_usd or 0.0) for t in trials), 6)
            if plan is not None and plan.estimated_cost_usd is not None:
                estimated = float(plan.estimated_cost_usd or 0.0)
                if estimated > 0 and unknown == 0 and spent > 2.0 * estimated and spent - estimated > 0.05:
                    _emit(
                        "COST_DOUBLING",
                        f"actual ${spent:.4f} exceeds 2x plan estimate ${estimated:.4f}",
                    )
            # Intra-run drift needs >=3 terminal trials to avoid noisy 2-task demos.
            if len(terminal) >= 3:
                def _median(vals: list[float]) -> float:
                    ordered = sorted(vals)
                    mid = len(ordered) // 2
                    return float(ordered[mid]) if len(ordered) % 2 else (float(ordered[mid - 1]) + float(ordered[mid])) / 2.0

                durations = [float(t.duration_s or 0.0) for t in terminal if float(t.duration_s or 0.0) > 0]
                if len(durations) >= 3:
                    med = _median(durations)
                    peak = max(durations)
                    if med > 0 and peak > 2.0 * med and (peak - med) > 5.0:
                        _emit("LATENCY_DRIFT", f"max trial latency {peak:.1f}s exceeds 2x median {med:.1f}s")
                tok_counts = [
                    int(t.prompt_tokens or 0) + int(t.completion_tokens or 0) for t in terminal
                ]
                tok_counts = [c for c in tok_counts if c > 0]
                if len(tok_counts) >= 3:
                    med_tok = _median([float(c) for c in tok_counts])
                    peak_tok = max(tok_counts)
                    if med_tok > 0 and peak_tok > 2.0 * med_tok and (peak_tok - med_tok) > 500:
                        _emit(
                            "TOKENS_PER_TRIAL_DRIFT",
                            f"max tokens-per-trial {peak_tok} exceeds 2x median {int(med_tok)}",
                        )
                costs = [float(t.cost_usd or 0.0) for t in terminal]
                pos = [c for c in costs if c > 0]
                if len(pos) >= 3:
                    med_c = _median(pos)
                    peak_c = max(pos)
                    if med_c > 0 and peak_c > 2.0 * med_c and peak_c > 0.01:
                        _emit("COST_DOUBLING", f"max cost per trial ${peak_c:.4f} exceeds 2x median ${med_c:.4f}")

            if trial.state in {TrialState.DEAD}:
                _emit("EXCLUSIONS_DISCLOSED", "trial excluded; see trial.excluded for reason", level="info")
            retries = sum(max(0, t.attempts - 1) for t in trials)
            if retries and trials and retries / max(1, len(trials)) > 0.5:
                _emit("RETRY_RATE_SPIKE", f"{retries} retries across {len(trials)} trials")
        except Exception:
            # Early Tier B is best-effort observability; it must never fail a trial.
            return
