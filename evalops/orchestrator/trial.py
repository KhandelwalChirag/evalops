"""Trial runner — the state machine that survives failure without lying.

Every failure is an explicit state (design doc §3 D1). Retries are bounded and
disclosed; checkpoints are keyed to the environment hash; and no path exists
that turns an infrastructure failure into a pass.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from evalops.adapters.base import HarnessAdapter
from evalops.core.events import EventLog
from evalops.core.evidence import ArtifactStore, RunManifest
from evalops.core.hashing import sha256_text
from evalops.core.models import (
    FailureClass,
    RunConfig,
    Task,
    TrialResult,
    TrialState,
    Verdict,
    can_transition,
)
from evalops.core.recipe import Recipe
from evalops.core.secretstore import SecretStore
from evalops.core.taxonomy import classify
from evalops.exec.base import ExecutionProvider, Sandbox, SandboxError
from evalops.gateway.base import read_costs
from evalops.gateway.proxy import GatewayConfig, GatewayProxy
from evalops.orchestrator.artifact_verify import run_artifact_verifier
from evalops.orchestrator.verify import detect_tampering, run_verifier
from evalops.state.store import RunStateStore


class _AttemptInfraError(Exception):
    """Internal control-flow signal for a retryable/exhausted infra failure."""

    def __init__(self, failure_class: FailureClass, retryable: bool, reason: str):
        super().__init__(reason)
        self.failure_class = failure_class
        self.retryable = retryable
        self.reason = reason


def record_gateway_log(
    store: ArtifactStore,
    manifest: RunManifest,
    evidence: dict[str, str],
    gateway_log: Optional[Path],
    trial_id: str,
) -> float:
    """Bundle the model transcript and return the trial's spend.

    Artifact-mode trials used to compute cost but drop the transcript, so their
    bundles had a number with no receipts. The transcript is an artifact in both
    modes; a report can only be audited if the calls are in the bundle.

    Cost truth travels with the receipt: the same transcript that proves the
    spend also proves whether a zero means "$0.00" or "this model has no price".
    """
    if not gateway_log or not gateway_log.exists():
        return 0.0
    artifact = store.put_text(gateway_log.read_text(encoding="utf-8"), f"trial/{trial_id}/gateway.jsonl")
    manifest.add(artifact)
    evidence["gateway_log"] = artifact.sha256
    costs = read_costs(gateway_log)
    unknown = int(costs["unknown_price_calls"])
    evidence["gateway_calls"] = str(int(costs["calls"]))
    evidence["unknown_price_calls"] = str(unknown)
    evidence["price_known"] = "1" if unknown == 0 else "0"
    return float(costs["total_usd"])


@dataclass
class _AttemptOutcome:
    verdict: Verdict
    failure_class: FailureClass
    patch_digest: str
    env_hash: str
    evidence: dict[str, str] = field(default_factory=dict)
    cost_usd: float = 0.0
    tampered: list[str] = field(default_factory=list)
    duration_s: float = 0.0


class TrialRunner:
    def __init__(
        self,
        *,
        provider: ExecutionProvider,
        adapter: HarnessAdapter,
        secrets: SecretStore,
        store: ArtifactStore,
        events: EventLog,
        manifest: RunManifest,
        config: RunConfig,
        gateway_upstream: str = "",
        gateway_api_key: str = "",
        gateway_advertise_host: str = "",
        state: Optional[RunStateStore] = None,
    ):
        self.provider = provider
        self.adapter = adapter
        self.secrets = secrets
        self.store = store
        self.events = events
        self.manifest = manifest
        self.config = config
        self.gateway_upstream = gateway_upstream
        self.gateway_api_key = gateway_api_key
        self.gateway_advertise_host = gateway_advertise_host
        self.state = state
        self._task_id = ""
        self._trial_index = 0

    # -- events / state machine -------------------------------------------------

    def _transition(self, trial_id: str, to_state: TrialState, **data: object) -> None:
        current = self.events.trial_state(trial_id)
        if current is None:
            current = TrialState.PENDING.value
            self.events.append(self.config.run_id, "trial.state", {"from": None, "to": current}, trial_id=trial_id)
        if current == to_state.value:
            return
        if not can_transition(TrialState(current), to_state):
            raise RuntimeError(f"illegal transition {current} -> {to_state.value} (trial {trial_id})")
        self.events.append(
            self.config.run_id, "trial.state", {"from": current, "to": to_state.value, **data}, trial_id=trial_id
        )
        if self.state is not None and self._task_id:
            self.state.mark_trial_state(
                self.config.run_id,
                self._task_id,
                self._trial_index,
                to_state,
                attempts=int(data.get("attempt") or 0),
            )

    # -- entry point --------------------------------------------------------------

    def run(self, task: Task, recipe: Recipe, trial_index: int) -> TrialResult:
        trial_id = f"{task.task_id}__t{trial_index}"
        self._task_id = task.task_id
        self._trial_index = trial_index
        self._transition(trial_id, TrialState.PENDING, phase="created")
        result = self._run_attempts(task, recipe, trial_id, trial_index)
        self.events.append(self.config.run_id, "trial.result", result.to_dict(), trial_id=trial_id)
        if self.state is not None:
            self.state.save_result(self.config.run_id, result)
            self.state.checkpoint_boundary(self.config.run_id, result)
        return result

    # -- attempts -------------------------------------------------------------------

    def _run_attempts(self, task: Task, recipe: Recipe, trial_id: str, trial_index: int) -> TrialResult:
        max_attempts = 1 + max(0, self.config.max_infra_retries)
        attempts = 0
        total_cost = 0.0
        total_gateway_calls = 0
        total_unknown_price_calls = 0
        started = time.time()
        last_error: Optional[_AttemptInfraError] = None
        artifact_mode = task.verification_mode == "artifact"
        gold_tests = {} if artifact_mode else self.secrets.get_gold_tests(task.task_id)

        def cost_truth_evidence() -> dict[str, str]:
            """Trial-level cost truth, including calls from earlier attempts."""
            return {
                "gateway_calls": str(total_gateway_calls),
                "unknown_price_calls": str(total_unknown_price_calls),
                "price_known": "1" if total_unknown_price_calls == 0 else "0",
            }

        def dead_result(exc: _AttemptInfraError) -> TrialResult:
            """Terminal exclusion: disclosed, never counted as a model failure."""
            reason = f"{exc.failure_class.value}: {exc.reason[:300]}"
            self._transition(trial_id, TrialState.DEAD, reason=reason)
            self.events.append(
                self.config.run_id,
                "trial.excluded",
                {"reason": reason, "failure_class": exc.failure_class.value},
                trial_id=trial_id,
            )
            return TrialResult(
                task_id=task.task_id,
                trial_index=trial_index,
                state=TrialState.DEAD,
                failure_class=exc.failure_class,
                attempts=attempts,
                excluded=True,
                exclude_reason=reason,
                cost_usd=total_cost,
                duration_s=time.time() - started,
                resume_mode=self.adapter.capabilities().resume_mode,
                evidence=cost_truth_evidence(),
            )

        while attempts < max_attempts:
            attempts += 1
            if self.events.trial_state(trial_id) == TrialState.INFRA_FAILED.value:
                self._transition(trial_id, TrialState.PENDING, phase=f"retry {attempts}")
            self._transition(trial_id, TrialState.PROVISIONING, attempt=attempts)
            self.events.append(self.config.run_id, "trial.attempt", {"attempt": attempts}, trial_id=trial_id)

            sandbox: Optional[Sandbox] = None
            gateway: Optional[GatewayProxy] = None
            gateway_log: Optional[Path] = None
            try:
                sandbox = self.provider.create(
                    recipe, purpose="agent", run_id=self.config.run_id, trial_id=trial_id
                )
                env_hash = sandbox.tree_hash()
                self._transition(trial_id, TrialState.READY, env_hash=env_hash)

                try:
                    self.adapter.install(sandbox)
                except (SandboxError, RuntimeError) as exc:
                    cls = classify("env", str(exc))
                    raise _AttemptInfraError(cls.failure_class, cls.retryable or True, f"adapter install: {exc}")

                model_base_url = self.gateway_upstream
                if self.gateway_upstream:
                    gateway_log = self.store.root / "tmp" / f"gateway_{trial_id}_{attempts}.jsonl"
                    gateway = GatewayProxy(
                        GatewayConfig(
                            upstream_base_url=self.gateway_upstream,
                            run_id=self.config.run_id,
                            trial_id=trial_id,
                            log_path=gateway_log,
                            api_key=self.gateway_api_key,
                            advertise_host=self.gateway_advertise_host or "127.0.0.1",
                        )
                    )
                    model_base_url = gateway.start()

                self._transition(trial_id, TrialState.RUNNING, model=self.config.model)
                # When a gateway is in front of the provider it holds the real
                # credential; the sandbox must only ever see a placeholder.
                # Otherwise the agent's shell env is a leaked secret.
                agent_api_key = "evalops-gateway" if gateway is not None else self.gateway_api_key
                agent_result = self.adapter.run(
                    sandbox,
                    task,
                    model=self.config.model,
                    model_base_url=model_base_url,
                    api_key=agent_api_key,
                    timeout=recipe.timeout_seconds,
                )
                if gateway:
                    gateway.stop()
                    gateway = None

                tampered = detect_tampering(sandbox, gold_tests) if gold_tests else []
                if tampered:
                    self.events.append(
                        self.config.run_id, "integrity.tamper", {"paths": tampered}, trial_id=trial_id
                    )

                evidence: dict[str, str] = {}
                cost = 0.0
                if gateway_log and gateway_log.exists():
                    cost = record_gateway_log(
                        self.store, self.manifest, evidence, gateway_log, trial_id
                    )
                    total_gateway_calls += int(evidence.get("gateway_calls", "0") or 0)
                    total_unknown_price_calls += int(
                        evidence.get("unknown_price_calls", "0") or 0
                    )
                    evidence.update(cost_truth_evidence())
                total_cost += cost
                self.events.append(
                    self.config.run_id,
                    "trial.cost",
                    {
                        "attempt": attempts,
                        "cost_usd": cost,
                        # A zero cost with unknown prices is not a zero price.
                        "unknown_price_calls": int(
                            evidence.get("unknown_price_calls", "0") or 0
                        ),
                        "price_known": evidence.get("price_known", "1") == "1",
                    },
                    trial_id=trial_id,
                )

                if agent_result.stdout or agent_result.stderr:
                    agent_artifact = self.store.put_text(
                        f"{agent_result.stdout}\n--- stderr ---\n{agent_result.stderr}",
                        f"trial/{trial_id}/agent_output",
                    )
                    self.manifest.add(agent_artifact)
                    evidence["agent_output"] = agent_artifact.sha256

                # ---------------- artifact verification (Terminal-Bench) ----
                if artifact_mode:
                    if not agent_result.ok:
                        cls = classify(
                            "agent",
                            f"{agent_result.stdout}\n{agent_result.stderr}",
                            exit_code=agent_result.exit_code,
                            timed_out=agent_result.timed_out,
                            produced_patch=False,
                        )
                        raise _AttemptInfraError(cls.failure_class, cls.retryable, f"agent: {cls.reason}")

                    self._transition(
                        trial_id,
                        TrialState.COLLECTING,
                        artifacts=list(task.verification.get("copy_paths") or []),
                    )
                    self._transition(trial_id, TrialState.VERIFYING)
                    outcome = run_artifact_verifier(self.provider, task, sandbox)

                    verifier_artifact = self.store.put_text(outcome.output, f"trial/{trial_id}/verifier")
                    self.manifest.add(verifier_artifact)
                    evidence["verifier"] = verifier_artifact.sha256
                    if outcome.verdict_text:
                        verdict_artifact = self.store.put_text(
                            outcome.verdict_text, f"trial/{trial_id}/verdict.txt"
                        )
                        self.manifest.add(verdict_artifact)
                        evidence["verdict"] = verdict_artifact.sha256
                    if outcome.copied:
                        copied_artifact = self.store.put_json(
                            outcome.copied, f"trial/{trial_id}/artifacts.json"
                        )
                        self.manifest.add(copied_artifact)
                        evidence["artifacts"] = copied_artifact.sha256
                    for name, text in outcome.evidence_files.items():
                        log_artifact = self.store.put_text(
                            text, f"trial/{trial_id}/verifier_logs/{name}"
                        )
                        self.manifest.add(log_artifact)
                        evidence[f"verifier_log:{name}"] = log_artifact.sha256

                    if outcome.verdict == Verdict.ERROR and outcome.retryable:
                        raise _AttemptInfraError(
                            FailureClass.VERIFIER, True, f"artifact verifier could not judge: {outcome.output[:200]}"
                        )

                    self._transition(trial_id, TrialState.VERDICT, verdict=outcome.verdict.value)
                    evidence.update(cost_truth_evidence())
                    return TrialResult(
                        task_id=task.task_id,
                        trial_index=trial_index,
                        state=TrialState.VERDICT,
                        verdict=outcome.verdict,
                        failure_class=outcome.failure_class,
                        attempts=attempts,
                        cost_usd=total_cost,
                        duration_s=time.time() - started,
                        env_hash=env_hash,
                        resume_mode=self.adapter.capabilities().resume_mode,
                        evidence=evidence,
                    )

                # ---------------- patch verification (SWE-bench style) ------
                try:
                    patch = sandbox.diff()
                    produced = sandbox.has_changes()
                except SandboxError as exc:
                    raise _AttemptInfraError(FailureClass.INFRA_SANDBOX, True, f"patch extraction: {exc}")

                self._transition(trial_id, TrialState.COLLECTING, patch_digest=sha256_text(patch), produced=produced)

                if not agent_result.ok and not produced:
                    zone = f"{agent_result.stdout}\n{agent_result.stderr}"
                    cls = classify(
                        "agent",
                        zone,
                        exit_code=agent_result.exit_code,
                        timed_out=agent_result.timed_out,
                        produced_patch=produced,
                    )
                    raise _AttemptInfraError(cls.failure_class, cls.retryable, f"agent: {cls.reason}")

                self._transition(trial_id, TrialState.VERIFYING)
                outcome = run_verifier(
                    self.provider, recipe, patch=patch, gold_tests=gold_tests, timeout=recipe.timeout_seconds
                )

                patch_artifact = self.store.put_text(patch, f"trial/{trial_id}/patch")
                verifier_artifact = self.store.put_text(outcome.output, f"trial/{trial_id}/verifier")
                self.manifest.add(patch_artifact)
                self.manifest.add(verifier_artifact)
                evidence["patch"] = patch_artifact.sha256
                evidence["verifier"] = verifier_artifact.sha256
                if tampered:
                    tamper_artifact = self.store.put_json(tampered, f"trial/{trial_id}/tamper")
                    self.manifest.add(tamper_artifact)
                    evidence["tamper"] = tamper_artifact.sha256
                if outcome.failure_class == FailureClass.VERIFIER and outcome.retryable:
                    raise _AttemptInfraError(FailureClass.VERIFIER, True, f"verifier could not judge: {outcome.output[:200]}")

                self._transition(trial_id, TrialState.VERDICT, verdict=outcome.verdict.value)
                evidence.update(cost_truth_evidence())
                return TrialResult(
                    task_id=task.task_id,
                    trial_index=trial_index,
                    state=TrialState.VERDICT,
                    verdict=outcome.verdict,
                    failure_class=outcome.failure_class,
                    attempts=attempts,
                    cost_usd=total_cost,
                    duration_s=time.time() - started,
                    env_hash=env_hash,
                    patch_digest=sha256_text(patch),
                    resume_mode=self.adapter.capabilities().resume_mode,
                    evidence=evidence,
                )

            except _AttemptInfraError as exc:
                last_error = exc
                self._transition(
                    trial_id,
                    TrialState.INFRA_FAILED,
                    failure_class=exc.failure_class.value,
                    reason=exc.reason[:500],
                    attempt=attempts,
                )
                if not exc.retryable or attempts >= max_attempts:
                    return dead_result(exc)
            except Exception as exc:  # noqa: BLE001 - a trial must not kill the run
                # A controller-side exception (a store error, a provider bug, an
                # unexpected gateway failure) is an infrastructure event, not a
                # model result. Catch it, disclose it, and let the bounded retry
                # policy decide. KeyboardInterrupt/SystemExit still propagate.
                last_error = _AttemptInfraError(
                    FailureClass.INFRA_SANDBOX,
                    True,
                    f"unexpected controller error: {type(exc).__name__}: {exc}",
                )
                self.events.append(
                    self.config.run_id,
                    "trial.exception",
                    {"type": type(exc).__name__, "message": str(exc)[:500], "attempt": attempts},
                    trial_id=trial_id,
                )
                self._transition(
                    trial_id,
                    TrialState.INFRA_FAILED,
                    failure_class=last_error.failure_class.value,
                    reason=last_error.reason[:500],
                    attempt=attempts,
                )
                if attempts >= max_attempts:
                    return dead_result(last_error)
            finally:
                if gateway:
                    gateway.stop()
                if sandbox:
                    sandbox.destroy()

        # Unreachable in practice; kept for totality.
        reason = last_error.reason if last_error else "unknown failure"
        return TrialResult(
            task_id=task.task_id,
            trial_index=trial_index,
            state=TrialState.DEAD,
            excluded=True,
            exclude_reason=reason,
            cost_usd=total_cost,
            duration_s=time.time() - started,
            evidence=cost_truth_evidence(),
        )
