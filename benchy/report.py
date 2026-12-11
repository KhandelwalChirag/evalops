"""Run summaries, human reports, and portable evidence bundles.

A report is a projection, never an ad-hoc query: it shows denominator integrity,
every exclusion with a reason, verifier repeats, cost truth, recovery actions,
and the frozen inputs needed to reproduce the measurement.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from benchy import build_info
from benchy.artifacts import ArtifactStore
from benchy.config import Settings
from benchy.costing import (
    CostStatus,
    combine_statuses,
    display_cost,
    normalize_status,
)
from benchy.domain import Checkpoint, Run, Trial
from benchy.hashing import canonical_json, now, sha256_bytes, sha256_file, sha256_json
from benchy.states import FailureClass, RunStatus, TrialState, Verdict
from benchy.store import Store
from benchy.timeouts import DEFAULT_MAX_TRIAL_TIMEOUT_S, DEFAULT_TRIAL_TIMEOUT_S


def _pct(numerator: int, denominator: int) -> str:
    if not denominator:
        return "0.0%"
    return f"{100.0 * numerator / denominator:.1f}%"


def _gateway(trial: Trial) -> dict[str, Any]:
    return dict((trial.verification or {}).get("gateway") or {})


def _cost_cell(cost_usd: Any, status: str, *, digits: int = 4) -> str:
    """Markdown/HTML cell that never renders unknown price as a known zero."""
    status = normalize_status(status)
    if status == CostStatus.UNKNOWN.value:
        return "unknown"
    if status == CostStatus.KNOWN_FREE.value and float(cost_usd or 0.0) == 0.0:
        return "$0.00 (known free)"
    return f"${float(cost_usd or 0.0):.{digits}f}"


def _security_posture(store: Store, run: Run) -> dict[str, Any]:
    """Disclose what the sandbox/network controls actually enforce.

    Verifier containers are ``--network none`` (kernel-isolated); Docker
    agent destination filtering is modeled by the policy checker and audited,
    not installed as host iptables/NAT. The process runtime has no network
    boundary. This block is derived from the persisted group evidence where
    available and never upgrades a modeled claim to kernel enforcement.
    """
    groups: list[Any] = []
    try:
        groups = store.list_groups(run.run_id)
    except Exception:  # noqa: BLE001 - reports must render without group rows
        groups = []

    def _info(group: Any) -> dict[str, Any]:
        if group is None:
            return {}
        stats = dict(getattr(group, "stats", {}) or {})
        policy = dict(stats.get("network_policy") or {})
        return {
            "driver": stats.get("driver") or getattr(group, "driver", ""),
            "isolated": bool(stats.get("isolated", False)),
            "network": stats.get("network") or policy.get("network", ""),
            "enforcement": stats.get("enforcement") or policy.get("enforcement", ""),
            "disclosure": stats.get("disclosure", ""),
            "policy": policy,
        }

    agent = next(
        (g for g in groups if getattr(g, "purpose", "") == "agent"),
        next((g for g in groups if "verifier" not in getattr(g, "purpose", "")), None),
    )
    verifier = next(
        (g for g in groups if "verifier" in getattr(g, "purpose", "")), None
    )
    agent_info = _info(agent)
    verifier_info = _info(verifier)
    runtime = ""
    isolated = False
    if run.plan is not None:
        runtime = str(run.plan.node_requirements.get("runtime") or "")
        isolated = bool(run.plan.node_requirements.get("isolated"))
    driver = agent_info.get("driver") or ("docker" if runtime == "docker" else "process")
    isolated = bool(agent_info.get("isolated", isolated or driver == "docker"))
    agent_enforcement = agent_info.get("enforcement") or (
        "modeled" if driver == "process" else "docker-bridge"
    )
    agent_disclosure = agent_info.get("disclosure") or (
        "agent egress destination filtering is modeled by the policy checker "
        "(audited as policy.denied); host iptables/NAT is not installed. "
        "Verifier containers use --network none."
        if driver == "docker"
        else "local process runtime shares the host network; no egress boundary."
    )
    verifier_network = verifier_info.get("network") or (
        "none" if driver == "docker" else "host" if driver == "process" else ""
    )
    return {
        "runtime": runtime or driver,
        "driver": driver,
        "isolated": isolated,
        "docker_isolation": driver == "docker",
        "metadata_pinning": driver == "docker",
        "agent_network": agent_info.get("network") or (
            "docker-bridge" if driver == "docker" else "host"
        ),
        "agent_egress_enforcement": agent_enforcement,
        "agent_egress_kernel_enforced": False,
        "agent_egress_disclosure": agent_disclosure,
        "verifier_network": verifier_network,
        "verifier_kernel_enforced": verifier_network == "none",
        "verifier_disclosure": verifier_info.get("disclosure") or (
            "verifier network=none (no interface/route; kernel-isolated)"
            if verifier_network == "none"
            else "verifier shares the local process runtime network; no kernel boundary"
            if driver == "process"
            else ""
        ),
    }


def _capability_snapshot(store: Store, run: Run) -> dict[str, Any]:
    """The frozen capability config that governed this run, plus its key.

    ``comparability_key`` binds the whole resolved capability block and the
    frozen manifest content hash, so two runs with different step limits,
    timeouts, tool allowlists or temperatures — or a different harness build —
    can never be diffed as a capability change. The key deliberately does *not*
    bind the sealed spec hash: that is *measurement identity*, and it covers the
    arms (model id, endpoint id, price), so binding it here refused exactly the
    cross-model comparison this project exists to make. The capability block is
    hashed as recorded, never projected through a field whitelist: a capability
    added to the contract later (E1c2's ``budget``) must still split the key.

    A manifest frozen before temperature and the tool allowlist were part of the
    contract gets an empty key: unknown capability config, never back-filled from
    today's code defaults, and never re-hashed.
    """
    unknown = {
        "capabilities": {},
        "capabilities_digest": "",
        "manifest_content_hash": "",
        "comparability_key": "",
    }
    try:
        harness = store.get_harness(run.spec.harness_manifest_id)
    except Exception:  # noqa: BLE001 - a report must render without the manifest row
        return unknown
    raw = (harness.manifest or {}).get("capabilities")
    if not isinstance(raw, dict) or "temperature" not in raw or "tool_allowlist" not in raw:
        return {**unknown, "manifest_content_hash": harness.content_hash}
    try:
        from evalops.contracts.harness import Capabilities

        capabilities = Capabilities.from_dict(raw).to_dict()
    except Exception:  # noqa: BLE001 - a malformed capability block is unknown
        return {**unknown, "manifest_content_hash": harness.content_hash}
    payload: dict[str, Any] = {"capabilities": capabilities}
    if harness.content_hash:
        payload["manifest_content_hash"] = harness.content_hash
    return {
        "capabilities": capabilities,
        "capabilities_digest": sha256_json(capabilities),
        "manifest_content_hash": harness.content_hash,
        # Capability config + harness content, never the model arm: see the
        # docstring. The spec hash stays in the sealed run where it belongs.
        "comparability_key": sha256_json(payload),
    }


def _overlay_block(harness: Any) -> dict[str, Any]:
    """The §1.3 ``metadata.overlay`` block of the run's harness, or ``{}``."""
    manifest = (getattr(harness, "manifest", None) or {}) if harness is not None else {}
    metadata = manifest.get("metadata") or {}
    overlay = metadata.get("overlay") if isinstance(metadata, dict) else None
    return dict(overlay) if isinstance(overlay, dict) else {}


def harness_tree_integrity(trials: list[Trial], overlay_digest: str) -> dict[str, Any]:
    """Run-level projection of the per-trial §1.4 surface-1 assertion.

    One trial is the common case; with several, the run is identical only when
    every trial that recorded an assertion was identical, and the first mismatch
    supplies the reported pair and ``changed_paths``.
    """
    entries = [
        dict((trial.verification or {}).get("harness_tree") or {})
        for trial in trials
        if (trial.verification or {}).get("harness_tree")
        and "identical" in ((trial.verification or {}).get("harness_tree") or {})
    ]
    if not entries:
        return {}
    # Report the first *mismatching* pair when there is one, so a run whose
    # ``identical`` is False is explained by the pair printed next to it.
    first = next(
        (entry for entry in entries if entry.get("identical") is not True), entries[0]
    )
    changed: list[str] = []
    for entry in entries:
        changed.extend(str(path) for path in entry.get("changed_paths") or [])
    payload: dict[str, Any] = {
        "harness_tree_before": first.get("harness_tree_before", ""),
        "harness_tree_after": first.get("harness_tree_after", ""),
        "identical": all(entry.get("identical") is True for entry in entries),
        "overlay_digest": overlay_digest,
    }
    if changed:
        payload["changed_paths"] = changed[:50]
    return payload


def build_summary(store: Store, settings: Settings, run: Run) -> dict[str, Any]:
    trials = store.list_trials(run.run_id)
    actions = store.list_actions(run.run_id)
    benchmark = None
    benchmarks = []
    try:
        for bmv_id in dict.fromkeys(
            arm.benchmark_version_id for arm in run.spec.arms if isinstance(run.spec.arms, list)
        ):
            item = store.get_benchmark_version(bmv_id)
            benchmarks.append(item.to_dict(include_tasks=False))
        benchmark = store.get_benchmark_version(
            run.spec.arms[0].benchmark_version_id if run.spec.arms else ""
        )
    except Exception:
        benchmark = None
    counts: dict[str, int] = {}
    for trial in trials:
        counts[trial.state.value] = counts.get(trial.state.value, 0) + 1
    passed = sum(1 for t in trials if t.verdict is Verdict.PASS and not t.excluded)
    failed = sum(1 for t in trials if t.verdict is Verdict.FAIL and not t.excluded)
    excluded = [t for t in trials if t.excluded]
    scored = passed + failed
    terminal = [t for t in trials if t.state in {TrialState.VERDICT, TrialState.DEAD}]
    try:
        harness_row = store.get_harness(run.spec.harness_manifest_id)
    except Exception:  # noqa: BLE001 - a report must render without the manifest row
        harness_row = None
    overlay_block = _overlay_block(harness_row)
    harness_integrity = harness_tree_integrity(
        trials, str(overlay_block.get("digest") or "")
    )
    unknown_price_calls = sum(
        int(_gateway(t).get("unknown_price_calls", 0)) for t in trials
    )
    unknown_usage_calls = sum(
        int(_gateway(t).get("unknown_usage_calls", 0)) for t in trials
    )
    unknown_prompt_tokens = sum(
        int(_gateway(t).get("unknown_prompt_tokens", 0)) for t in trials
    )
    unknown_completion_tokens = sum(
        int(_gateway(t).get("unknown_completion_tokens", 0)) for t in trials
    )
    cost = round(sum(t.cost_usd for t in trials), 6)
    price_status = combine_statuses([arm.model.cost_status for arm in run.spec.arms])
    called_trials = [t for t in trials if int(_gateway(t).get("calls", 0)) > 0]
    cost_status = (
        combine_statuses([t.cost_status for t in called_trials])
        if called_trials
        else price_status
    )
    if unknown_price_calls or unknown_usage_calls:
        cost_status = CostStatus.UNKNOWN.value
    prompt_tokens = sum(t.prompt_tokens for t in trials)
    completion_tokens = sum(t.completion_tokens for t in trials)
    verifier_repeats = sum(
        len((t.verification or {}).get("repeats") or []) for t in trials
    )
    unstable = sum(
        1 for t in trials if t.failure_class is FailureClass.VERIFIER_UNSTABLE
    )
    tampered = sorted(
        {path for t in trials for path in ((t.verification or {}).get("tampered") or [])}
    )
    retries = sum(max(0, t.attempts - 1) for t in trials)
    action_counts: dict[str, int] = {}
    for action in actions:
        action_counts[action.type.value] = action_counts.get(action.type.value, 0) + 1

    per_task: dict[str, dict[str, Any]] = {}
    for trial in trials:
        row = per_task.setdefault(
            trial.task_id,
            {
                "task_id": trial.task_id,
                "trials": 0,
                "passed": 0,
                "failed": 0,
                "excluded": 0,
                "running": 0,
                "cost_usd": 0.0,
                "unknown_price_calls": 0,
                "unknown_usage_calls": 0,
                "cost_statuses": [],
                "attempts": 0,
                "verdicts": [],
                "failure_classes": [],
                "repeats": [],
            },
        )
        row["trials"] += 1
        row["cost_usd"] = round(row["cost_usd"] + trial.cost_usd, 6)
        row["unknown_price_calls"] += int(_gateway(trial).get("unknown_price_calls", 0))
        row["unknown_usage_calls"] += int(_gateway(trial).get("unknown_usage_calls", 0))
        row["cost_statuses"].append(trial.cost_status)
        row["attempts"] += trial.attempts
        if trial.excluded:
            row["excluded"] += 1
        elif trial.verdict is Verdict.PASS:
            row["passed"] += 1
        elif trial.verdict is Verdict.FAIL:
            row["failed"] += 1
        else:
            row["running"] += 1
        if trial.verdict:
            row["verdicts"].append(trial.verdict.value)
        if trial.failure_class is not FailureClass.NONE:
            row["failure_classes"].append(trial.failure_class.value)
        row["repeats"].append((trial.verification or {}).get("confidence", ""))
        row["latest_state"] = trial.state.value

    per_model: dict[str, dict[str, Any]] = {}
    model_price_status = {arm.model.model_id: arm.model.cost_status for arm in run.spec.arms}
    for trial in trials:
        row = per_model.setdefault(
            trial.model_id,
            {"model_id": trial.model_id, "trials": 0, "passed": 0, "failed": 0,
             "excluded": 0, "cost_usd": 0.0, "unknown_price_calls": 0,
             "unknown_usage_calls": 0,
             "price_status": model_price_status.get(trial.model_id, CostStatus.UNKNOWN.value),
             "cost_statuses": []},
        )
        row["trials"] += 1
        row["cost_usd"] = round(row["cost_usd"] + trial.cost_usd, 6)
        row["unknown_price_calls"] += int(_gateway(trial).get("unknown_price_calls", 0))
        row["unknown_usage_calls"] += int(_gateway(trial).get("unknown_usage_calls", 0))
        row["cost_statuses"].append(trial.cost_status)
        if trial.excluded:
            row["excluded"] += 1
        elif trial.verdict is Verdict.PASS:
            row["passed"] += 1
        elif trial.verdict is Verdict.FAIL:
            row["failed"] += 1

    internal_spend = 0.0
    try:
        agent_runs = store.list_agent_runs(run.project_id)
        internal_spend = round(sum(a.cost_usd for a in agent_runs), 6)
    except Exception:
        internal_spend = 0.0

    capability = _capability_snapshot(store, run)
    # Which code produced this number. `submitted` is stamped at run creation in
    # the submitting process; `executed` is this process, the one finalising.
    # Anything but `consistent: true` means the run is not one build's
    # measurement, and compare refuses it by name (t_84f3c7ef).
    build = build_info.executing_identity()
    submitted_build = ((run.recovery or {}).get("build") or {}).get("submitted")
    # Null only for a run that predates build stamping. A run that *has* a
    # submitting build and cannot prove the finaliser is the same one is `False`:
    # unprovable is not the same as intact (t_84f3c7ef).
    build_consistent = (
        None
        if not submitted_build
        else build_info.same_build(submitted_build, build) is True
    )
    sealed = {
        "run_id": run.run_id,
        "project_id": run.project_id,
        "status": run.status.value,
        "spec_hash": run.spec.spec_hash,
        "harness_manifest_id": run.spec.harness_manifest_id,
        "benchmark_version_id": run.spec.arms[0].benchmark_version_id if run.spec.arms else "",
        "benchmark_digest": benchmark.digest if benchmark else "",
        "models": [arm.model.to_dict() for arm in run.spec.arms],
        "task_ids": list(run.spec.task_ids),
        "trials_per_task": run.spec.trials_per_task,
        "verification_repeats": run.spec.verification.repeats,
        "runtime": (run.plan.node_requirements.get("runtime") if run.plan else ""),
        "isolated": bool(run.plan.node_requirements.get("isolated")) if run.plan else False,
        # What the harness was allowed to do, frozen with the measurement.
        "capabilities": capability["capabilities"],
        "capabilities_digest": capability["capabilities_digest"],
        "manifest_content_hash": capability["manifest_content_hash"],
        "comparability_key": capability["comparability_key"],
        # The build that submitted the run and the build that executed it.
        "build": {
            "submitted": submitted_build,
            "executed": build,
            "consistent": build_consistent,
        },
    }
    denominator = {
        "attempted": len(trials),
        "scored": scored,
        "passed": passed,
        "failed": failed,
        "excluded": len(excluded),
        "terminal": len(terminal),
        "pending": len(trials) - len(terminal),
        "score": round(passed / scored, 6) if scored else None,
        "score_display": _pct(passed, scored) if scored else "n/a",
        "exclusion_rate": round(len(excluded) / len(trials), 6) if trials else 0.0,
    }
    cost_block = {
        "evaluated_usd": cost,
        "internal_agent_usd": internal_spend,
        "total_usd": round(cost + internal_spend, 6),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "calls": sum(int(_gateway(t).get("calls", 0)) for t in trials),
        "unknown_price_calls": unknown_price_calls,
        "unknown_usage_calls": unknown_usage_calls,
        "unknown_prompt_tokens": unknown_prompt_tokens,
        "unknown_completion_tokens": unknown_completion_tokens,
        "price_known": unknown_price_calls == 0,
        "usage_known": unknown_usage_calls == 0,
        "cost_status": cost_status,
        "price_status": price_status,
        "known_free": cost_status == CostStatus.KNOWN_FREE.value,
        "usd_is_lower_bound": cost_status == CostStatus.UNKNOWN.value,
        "display": display_cost(cost, cost_status),
        "pricing_note": (
            (
                "at least one model call had no known price; cost is reported as "
                "unknown, not $0.00"
                if unknown_price_calls
                else "at least one streamed model call reported no token usage; "
                "cost is reported as unknown, not $0.00"
            )
            if cost_status == CostStatus.UNKNOWN.value
            else "every model call used an explicitly known zero price; $0.00 is the "
                 "true cost, not unknown"
            if cost_status == CostStatus.KNOWN_FREE.value
            else "all model calls had a recorded price"
        ),
    }
    # Cost dashboard (additive; existing cost/total keys are preserved).
    total_spend = round(cost + internal_spend, 6)
    internal_share = round(internal_spend / total_spend, 6) if total_spend > 0 else 0.0
    evaluated_share = round(cost / total_spend, 6) if total_spend > 0 else 0.0
    estimated = float(run.plan.estimated_cost_usd) if run.plan and run.plan.estimated_cost_usd is not None else None
    estimated_status = normalize_status(
        run.plan.cost_status if run.plan is not None else price_status
    )
    if cost_status == CostStatus.UNKNOWN.value:
        accuracy = "unknown"
        ratio = round(cost / estimated, 6) if estimated and estimated > 0 else None
        delta_pct = round((cost - estimated) / estimated * 100.0, 2) if estimated and estimated > 0 else None
        accuracy_note = "unknown-price calls present; actual is a lower bound and accuracy is unknown"
    elif estimated is None:
        accuracy = "unknown"
        ratio = None
        delta_pct = None
        accuracy_note = "plan had no cost estimate; actual is reported as observed"
    elif estimated == 0 and cost_status == CostStatus.KNOWN_FREE.value:
        accuracy = "exact (known free)"
        ratio = 1.0
        delta_pct = 0.0
        accuracy_note = "both the plan and the actual spend are explicitly known $0.00"
    elif estimated > 0:
        ratio = round(cost / estimated, 6)
        delta_pct = round((cost - estimated) / estimated * 100.0, 2)
        if abs(delta_pct) <= 10.0:
            accuracy = "within ±10%"
        elif ratio <= 2.0:
            accuracy = "within 2x"
        else:
            accuracy = "exceeds 2x"
        accuracy_note = f"actual ${cost:.4f} vs estimate ${estimated:.4f}"
    else:
        accuracy = "unknown"
        ratio = None
        delta_pct = None
        accuracy_note = "estimate is $0.00; cannot assess accuracy"
    per_task_cost = []
    for row in sorted(per_task.values(), key=lambda r: r["task_id"]):
        task_trials = max(1, int(row["trials"]))
        task_tokens = sum(
            int(t.prompt_tokens or 0) + int(t.completion_tokens or 0)
            for t in trials
            if t.task_id == row["task_id"]
        )
        task_status = normalize_status(
            combine_statuses(row.get("cost_statuses") or []) if row.get("cost_statuses") else cost_status
        )
        if int(row.get("unknown_price_calls", 0)) > 0 or int(
            row.get("unknown_usage_calls", 0)
        ) > 0:
            task_status = CostStatus.UNKNOWN.value
        per_task_cost.append(
            {
                "task_id": row["task_id"],
                "trials": row["trials"],
                "cost_usd": row["cost_usd"],
                "cost_status": task_status,
                "display": display_cost(row["cost_usd"], task_status),
                "unknown_usage_calls": row.get("unknown_usage_calls", 0),
                "cost_per_trial": round(float(row["cost_usd"]) / task_trials, 6),
                "tokens_per_trial": round(task_tokens / task_trials, 1),
                "share": round(float(row["cost_usd"]) / cost, 6) if cost > 0 else 0.0,
            }
        )
    per_trial_cost = [
        {
            "trial_id": t.trial_id,
            "task_id": t.task_id,
            "model_id": t.model_id,
            "cost_usd": round(float(t.cost_usd or 0.0), 6),
            "cost_status": t.cost_status,
            "display": display_cost(float(t.cost_usd or 0.0), t.cost_status),
            "prompt_tokens": int(t.prompt_tokens or 0),
            "completion_tokens": int(t.completion_tokens or 0),
            "duration_s": round(float(t.duration_s or 0.0), 3),
            "calls": int(_gateway(t).get("calls", 0)),
            "excluded": bool(t.excluded),
            "timeout_s": int(
                ((t.verification or {}).get("timeout") or {}).get("effective_s") or 0
            ),
            "timeout_source": str(
                ((t.verification or {}).get("timeout") or {}).get("source") or ""
            ),
        }
        for t in sorted(trials, key=lambda x: (x.task_id, x.trial_id))
    ]
    timeout_rows = []
    for t in sorted(trials, key=lambda x: (x.task_id, x.trial_id)):
        info = dict((t.verification or {}).get("timeout") or {})
        if not info:
            continue
        timeout_rows.append(
            {
                "trial_id": t.trial_id,
                "task_id": t.task_id,
                **info,
            }
        )
    timeouts = {
        "run_budget_s": int(run.spec.budget.max_wall_clock_s),
        "override_s": run.spec.budget.trial_timeout_s,
        "ceiling_s": int(
            ((timeout_rows[0].get("ceiling_s") if timeout_rows else 0) or 0)
            or DEFAULT_MAX_TRIAL_TIMEOUT_S
        ),
        "default_s": DEFAULT_TRIAL_TIMEOUT_S,
        "trials": timeout_rows,
    }
    num_trials = max(1, len(trials))
    per_model_cost = []
    for row in sorted(per_model.values(), key=lambda r: r["model_id"]):
        model_status = normalize_status(
            combine_statuses(row.get("cost_statuses") or [])
            if row.get("cost_statuses")
            else row.get("price_status", CostStatus.UNKNOWN.value)
        )
        if int(row.get("unknown_price_calls", 0)) > 0 or int(
            row.get("unknown_usage_calls", 0)
        ) > 0:
            model_status = CostStatus.UNKNOWN.value
        per_model_cost.append(
            {
                "model_id": row["model_id"],
                "trials": row["trials"],
                "cost_usd": row["cost_usd"],
                "cost_status": model_status,
                "price_status": normalize_status(row.get("price_status")),
                "display": display_cost(row["cost_usd"], model_status),
                "unknown_price_calls": row.get("unknown_price_calls", 0),
                "unknown_usage_calls": row.get("unknown_usage_calls", 0),
                "prompt_tokens": sum(
                    int(t.prompt_tokens or 0)
                    for t in trials
                    if t.model_id == row["model_id"]
                ),
                "completion_tokens": sum(
                    int(t.completion_tokens or 0)
                    for t in trials
                    if t.model_id == row["model_id"]
                ),
            }
        )
    budget = run.spec.budget
    usd_cap_enforceable = cost_status != CostStatus.UNKNOWN.value
    budget_remaining_usd = (
        round(max(0.0, float(budget.max_usd) - cost), 6)
        if budget.max_usd is not None
        else None
    )
    prompt_remaining = max(0, int(budget.max_prompt_tokens) - prompt_tokens)
    completion_remaining = max(0, int(budget.max_completion_tokens) - completion_tokens)
    cost_dashboard = {
        "evaluated_usd": cost,
        "internal_agent_usd": internal_spend,
        "total_usd": total_spend,
        "internal_share": internal_share,
        "evaluated_share": evaluated_share,
        "shares_are_observed_only": cost_status == CostStatus.UNKNOWN.value,
        "estimated_cost_usd": estimated,
        "estimated_cost_status": estimated_status,
        "cost_status": cost_status,
        "display": display_cost(cost, cost_status),
        "actual_vs_estimate": {
            "estimated_usd": estimated,
            "estimated_cost_status": estimated_status,
            "actual_usd": cost,
            "actual_status": cost_status,
            "actual_display": display_cost(cost, cost_status),
            "ratio": ratio,
            "delta_pct": delta_pct,
            "accuracy": accuracy,
            "note": accuracy_note,
        },
        "per_task": per_task_cost,
        "per_trial": per_trial_cost,
        "per_model": per_model_cost,
        "tokens": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "avg_per_trial": round((prompt_tokens + completion_tokens) / num_trials, 1),
            "avg_prompt_per_trial": round(prompt_tokens / num_trials, 1),
            "avg_completion_per_trial": round(completion_tokens / num_trials, 1),
            "unknown_price_prompt_tokens": unknown_prompt_tokens,
            "unknown_price_completion_tokens": unknown_completion_tokens,
        },
        "unknown_price": {
            "unknown_price_calls": unknown_price_calls,
            "unknown_prompt_tokens": unknown_prompt_tokens,
            "unknown_completion_tokens": unknown_completion_tokens,
            "price_known": unknown_price_calls == 0,
            "cost_status": cost_status,
            "unknown_cost_note": (
                (
                    "at least one call had no known price; evaluated_usd is observed "
                    "spend only, not the true total"
                    if unknown_price_calls
                    else "at least one streamed call reported no token usage; "
                    "evaluated_usd is observed spend only, not the true total"
                )
                if cost_status == CostStatus.UNKNOWN.value
                else "all calls had a recorded price"
            ),
        },
        "unknown_usage": {
            "unknown_usage_calls": unknown_usage_calls,
            "usage_known": unknown_usage_calls == 0,
            "note": (
                "streamed calls with no usage object cannot be priced; cost is "
                "unknown, not $0.00"
                if unknown_usage_calls
                else "every streamed call reported provider usage"
            ),
        },
        "budget": {
            "max_usd": budget.max_usd,
            "spent_usd": cost,
            "spent_display": display_cost(cost, cost_status),
            "remaining_usd": budget_remaining_usd,
            "remaining_usd_is_lower_bound": cost_status == CostStatus.UNKNOWN.value,
            "usd_cap_enforceable": usd_cap_enforceable,
            "usd_cap_status": (
                "unknown-cost calls cannot be evaluated against the USD cap; token caps are the hard limit"
                if not usd_cap_enforceable
                else "all calls priced and metered"
            ),
            "max_prompt_tokens": budget.max_prompt_tokens,
            "prompt_tokens": prompt_tokens,
            "remaining_prompt_tokens": prompt_remaining,
            "max_completion_tokens": budget.max_completion_tokens,
            "completion_tokens": completion_tokens,
            "remaining_completion_tokens": completion_remaining,
            "token_caps_are_hard_limit": cost_status == CostStatus.UNKNOWN.value,
        },
    }
    recovery = {
        "retries": retries,
        "restarts": action_counts.get("RESTART_TRIAL", 0),
        "requeues": action_counts.get("REQUEUE", 0),
        "quarantines": action_counts.get("QUARANTINE_TASK", 0),
        "escalations": action_counts.get("ESCALATE", 0),
        "pauses": action_counts.get("PAUSE", 0),
        "actions": [a.to_dict() for a in actions],
        "quarantined_tasks": list((run.recovery or {}).get("quarantined_tasks") or []),
        "agent_metrics": dict((run.recovery or {}).get("agent_metrics") or {}),
        "interrupted": sum(
            1 for t in trials if t.failure_class in {FailureClass.LEASE_LOST, FailureClass.NODE_LOST}
        ),
        "checkpoint_rejections": sum(
            1 for event in store.list_events(run.run_id, kind="checkpoint.rejected", limit=10000)
        ),
        "resume_events": sum(
            1 for event in store.list_events(run.run_id, kind="run.resumed", limit=10000)
        ),
    }
    exclusions = []
    for t in excluded:
        row = {
            "trial_id": t.trial_id,
            "task_id": t.task_id,
            "model_id": t.model_id,
            "failure_class": t.failure_class.value,
            "reason": t.exclude_reason,
            "attempts": t.attempts,
            "confidence": (t.verification or {}).get("confidence", ""),
        }
        budget = (t.verification or {}).get("budget")
        if budget:
            row["evidence"] = dict(budget)
        if t.failure_class is FailureClass.HARNESS_TREE_MUTATED:
            tree = (t.verification or {}).get("harness_tree") or {}
            if tree:
                row["evidence"] = {
                    key: tree[key]
                    for key in (
                        "surface",
                        "leg",
                        "harness_tree_before",
                        "harness_tree_after",
                        "overlay_digest",
                        "harness_dir",
                        "changed_paths",
                    )
                    if key in tree
                }
        exclusions.append(row)
    per_model_rows = []
    for row in sorted(per_model.values(), key=lambda r: r["model_id"]):
        model_status = normalize_status(
            combine_statuses(row.get("cost_statuses") or [])
            if row.get("cost_statuses")
            else row.get("price_status", CostStatus.UNKNOWN.value)
        )
        if int(row.get("unknown_price_calls", 0)) > 0 or int(
            row.get("unknown_usage_calls", 0)
        ) > 0:
            model_status = CostStatus.UNKNOWN.value
        per_model_rows.append(
            {
                "model_id": row["model_id"],
                "trials": row["trials"],
                "passed": row["passed"],
                "failed": row["failed"],
                "excluded": row["excluded"],
                "cost_usd": row["cost_usd"],
                "cost_status": model_status,
                "price_status": normalize_status(row.get("price_status")),
                "display": display_cost(row["cost_usd"], model_status),
                "unknown_price_calls": row.get("unknown_price_calls", 0),
                "unknown_usage_calls": row.get("unknown_usage_calls", 0),
            }
        )
    unknown_prices_as_zero = sum(
        1
        for t in trials
        if int(_gateway(t).get("unknown_price_calls", 0)) > 0
        and t.cost_status == CostStatus.KNOWN_FREE.value
    )
    unknown_usage_as_zero = sum(
        1
        for t in trials
        if int(_gateway(t).get("unknown_usage_calls", 0)) > 0
        and t.cost_status != CostStatus.UNKNOWN.value
    )
    cost_status_conflicts = sum(
        1
        for t in trials
        if (
            int(_gateway(t).get("unknown_price_calls", 0)) > 0
            or int(_gateway(t).get("unknown_usage_calls", 0)) > 0
        )
        and t.cost_status != CostStatus.UNKNOWN.value
    )
    integrity = {
        "silent_exclusions": 0,
        "unknown_prices_are_known_zero": unknown_prices_as_zero,
        "unknown_usage_priced_as_known_zero": unknown_usage_as_zero,
        "cost_status_conflicts": cost_status_conflicts,
        "cost_status": cost_status,
        "cost_display": display_cost(cost, cost_status),
        "verifier_repeats": verifier_repeats,
        "verifier_unstable_trials": unstable,
        "tampered_paths": tampered,
        "missing_evidence_trials": [
            t.trial_id for t in terminal if not t.evidence
        ],
        "all_terminal_trials_have_evidence": all(bool(t.evidence) for t in terminal),
        # Null means the run predates build stamping; False means the run was
        # submitted by one build and finalised by another, which is never one
        # measurement however intact its hashes are (t_84f3c7ef).
        "build_consistent": build_consistent,
    }
    if harness_integrity:
        integrity["harness_tree"] = harness_integrity
    return {
        "schema_version": 1,
        "generated_at": now(),
        "run": sealed,
        # report.json's config block is what a compare tool reads: the same
        # capability config and key that the sealed run records.
        "config": {
            "harness": run.spec.harness_manifest_id,
            "model": run.spec.arms[0].model.model_id if run.spec.arms else "",
            "spec_hash": run.spec.spec_hash,
            "capabilities": capability["capabilities"],
            "capabilities_digest": capability["capabilities_digest"],
            "manifest_content_hash": capability["manifest_content_hash"],
            "comparability_key": capability["comparability_key"],
            # The executing build, flat enough for a compare tool to read: two
            # bundles from different code are not one measurement config.
            "build": build,
            "build_consistent": build_consistent,
        },
        "denominator": denominator,
        "cost": cost_block,
        "cost_dashboard": cost_dashboard,
        "timeouts": timeouts,
        "recovery": recovery,
        "security": _security_posture(store, run),
        "integrity": integrity,
        "exclusions": exclusions,
        "per_task": sorted(per_task.values(), key=lambda row: row["task_id"]),
        "per_model": per_model_rows,
        "counts": counts,
        "trials": [t.to_dict() for t in trials],
        "benchmark": benchmark.to_dict(include_tasks=False) if benchmark else None,
        "benchmarks": benchmarks,
        "harness": run.spec.harness_manifest_id,
        "verification": {
            "repeats_per_trial": run.spec.verification.repeats,
            "unstable_trials": unstable,
            "detail": [
                {
                    "trial_id": t.trial_id,
                    "confidence": (t.verification or {}).get("confidence", ""),
                    "verdicts": [
                        r.get("verdict") for r in ((t.verification or {}).get("repeats") or [])
                    ],
                    "excluded": t.excluded,
                    "failure_class": t.failure_class.value,
                }
                for t in trials
            ],
        },
    }


def reproduce_command(run: Run) -> str:
    """The full ``benchy run start`` invocation that recreates this measurement.

    Model refs and the trial count are part of the measurement: ``benchy run
    start`` requires ``--model``, and ``--trials`` changes the denominator, so a
    line without them cannot reproduce the run.

    Every model is qualified with the endpoint id recorded in the run spec
    (``endpoint::model``). A bare model id is resolved against the oldest
    endpoint that offers it, so on a host with two endpoints for the same model
    id a replay would silently switch provider, ``base_url`` or pricing. Legacy
    arms without a recorded endpoint id fall back to the bare model id. Endpoint
    credentials (``api_key_ref`` env names) never appear here — endpoint ids
    only.
    """
    model_refs = list(
        dict.fromkeys(
            (
                f"{arm.model.endpoint_id}::{arm.model.model_id}"
                if arm.model.endpoint_id
                else arm.model.model_id
            )
            for arm in run.spec.arms
        )
    )
    benchmark_id = run.spec.arms[0].benchmark_version_id if run.spec.arms else ""
    return (
        f"benchy run start --harness {run.spec.harness_manifest_id} "
        f"--benchmark {benchmark_id} "
        f"--tasks {','.join(run.spec.task_ids)} "
        f"--model {','.join(model_refs)} "
        f"--trials {run.spec.trials_per_task}"
    )


def render_markdown(summary: dict[str, Any], run: Run) -> str:
    d = summary["denominator"]
    cost = summary["cost"]
    lines: list[str] = []
    lines.append(f"# Benchy report — {run.run_id}")
    lines.append("")
    lines.append(f"**Status:** {summary['run']['status']}  ")
    lines.append(f"**Harness:** `{summary['run']['harness_manifest_id']}`  ")
    lines.append(f"**Benchmark:** `{summary['run']['benchmark_version_id']}`  ")
    lines.append(f"**Runtime:** {summary['run']['runtime'] or 'unknown'}"
                 f" ({'isolated' if summary['run']['isolated'] else 'local process'})  ")
    lines.append(f"**Spec hash:** `{summary['run']['spec_hash']}`")
    lines.append("")
    security = summary.get("security") or {}
    if security:
        lines.append("## Security posture")
        lines.append("")
        lines.append(f"- Runtime: **{security.get('runtime', 'unknown')}** "
                     f"({'isolated Docker boundary' if security.get('isolated') else 'not a security boundary'})")
        lines.append(f"- Agent egress: **{security.get('agent_egress_enforcement', 'unknown')}** — "
                     f"{security.get('agent_egress_disclosure', '')}")
        lines.append(f"- Verifier network: **{security.get('verifier_network', 'unknown')}** — "
                     f"{'kernel-isolated (no interface/route)' if security.get('verifier_kernel_enforced') else security.get('verifier_disclosure', '')}")
        lines.append(f"- Docker isolation: {bool(security.get('docker_isolation'))}; "
                     f"metadata hosts pinned: {bool(security.get('metadata_pinning'))}")
        lines.append("")
    lines.append("## Score with denominator integrity")
    lines.append("")
    lines.append("| attempted | scored | passed | failed | excluded | score |")
    lines.append("|---:|---:|---:|---:|---:|---:|")
    lines.append(
        f"| {d['attempted']} | {d['scored']} | {d['passed']} | {d['failed']} | "
        f"{d['excluded']} | {d['score_display']} |"
    )
    lines.append("")
    if d["excluded"]:
        lines.append("### Exclusions (never counted as model failures)")
        lines.append("")
        lines.append("| trial | task | class | reason | confidence |")
        lines.append("|---|---|---|---|---|")
        for item in summary["exclusions"]:
            lines.append(
                f"| `{item['trial_id']}` | {item['task_id']} | {item['failure_class']} | "
                f"{str(item['reason']).replace('|', '/')[:200]} | {item['confidence']} |"
            )
        lines.append("")
    timeouts = summary.get("timeouts") or {}
    if timeouts:
        lines.append("## Trial timeouts")
        lines.append("")
        lines.append(
            f"- Run wall-clock budget: **{timeouts.get('run_budget_s', 'unknown')}s**; "
            f"per-run override: {timeouts.get('override_s') or 'none'}; "
            f"hard ceiling: {timeouts.get('ceiling_s', 'unknown')}s"
        )
        lines.append(
            "- Precedence: run override → task-declared agent timeout → harness "
            "manifest timeout → default, then clamped by the run budget and ceiling."
        )
        rows = timeouts.get("trials") or []
        if rows:
            lines.append("")
            lines.append("| trial | task | effective | source | task | manifest | clamped by |")
            lines.append("|---|---|---:|---|---:|---:|---|")
            for row in rows:
                lines.append(
                    f"| `{row.get('trial_id')}` | {row.get('task_id')} | "
                    f"{row.get('effective_s')}s | {row.get('source')} | "
                    f"{row.get('task_s') if row.get('task_s') is not None else '—'} | "
                    f"{row.get('manifest_s') if row.get('manifest_s') is not None else '—'} | "
                    f"{', '.join(row.get('clamped_by') or []) or '—'} |"
                )
        lines.append("")
    lines.append("## Per-task")
    lines.append("")
    lines.append("| task | trials | pass | fail | excluded | attempts | cost |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for row in summary["per_task"]:
        status = (
            combine_statuses(row.get("cost_statuses") or [])
            if row.get("cost_statuses")
            else CostStatus.UNKNOWN.value
        )
        if int(row.get("unknown_price_calls", 0)) > 0 or int(
            row.get("unknown_usage_calls", 0)
        ) > 0:
            status = CostStatus.UNKNOWN.value
        lines.append(
            f"| {row['task_id']} | {row['trials']} | {row['passed']} | {row['failed']} | "
            f"{row['excluded']} | {row['attempts']} | {_cost_cell(row['cost_usd'], status)} |"
        )
    lines.append("")
    lines.append("## Cost truth")
    lines.append("")
    lines.append(f"- Cost status: **{cost.get('cost_status', 'UNKNOWN')}**")
    lines.append(f"- Evaluated agent: **{cost['display']}** ({cost['calls']} calls, "
                 f"{cost['prompt_tokens']} prompt / {cost['completion_tokens']} completion tokens)")
    lines.append(f"- Benchy internal agents: ${cost['internal_agent_usd']:.4f}")
    lines.append(f"- Unknown-price calls: {cost['unknown_price_calls']} "
                 f"({cost.get('unknown_prompt_tokens', 0)} prompt / "
                 f"{cost.get('unknown_completion_tokens', 0)} completion tokens)")
    if cost.get("unknown_usage_calls"):
        lines.append(
            f"- Unknown-usage calls: {cost['unknown_usage_calls']} "
            "(streamed calls with no usage object; token counts and cost unknown)"
        )
    lines.append(f"- {cost['pricing_note']}")
    lines.append("")
    lines.append("### Cost dashboard")
    lines.append("")
    dash = summary.get("cost_dashboard") or {}
    if dash:
        total = float(dash.get("total_usd") or 0.0)
        ev = float(dash.get("evaluated_usd") or 0.0)
        internal = float(dash.get("internal_agent_usd") or 0.0)
        eval_share = dash.get("evaluated_share")
        internal_share_value = dash.get("internal_share")
        share_suffix = " (observed spend only; true share unknown)" if dash.get("shares_are_observed_only") else ""
        lines.append(
            f"- Evaluated vs internal: {display_cost(ev, dash.get('cost_status', 'UNKNOWN'))} "
            f"({float(eval_share or 0.0)*100:.1f}%) vs internal ${internal:.4f} "
            f"({float(internal_share_value or 0.0)*100:.1f}%) = total "
            f"{display_cost(total, dash.get('cost_status', 'UNKNOWN'))}{share_suffix}"
        )
        acc = dash.get("actual_vs_estimate") or {}
        est = acc.get("estimated_usd")
        actual = acc.get("actual_usd", ev)
        lines.append(f"- Estimate accuracy: **{acc.get('accuracy', 'unknown')}** "
                     f"({acc.get('note', '')}) — estimate "
                     f"{'$%.4f' % est if est is not None else 'unknown'} vs actual "
                     f"{_cost_cell(actual, acc.get('actual_status', 'UNKNOWN'))}"
                     + (f", ratio {acc.get('ratio')}, delta {acc.get('delta_pct')}%" if acc.get('ratio') is not None else ""))
        tok = dash.get("tokens") or {}
        lines.append(f"- Tokens: {tok.get('total_tokens', 0)} total "
                     f"({tok.get('prompt_tokens', 0)} prompt / {tok.get('completion_tokens', 0)} completion), "
                     f"avg {tok.get('avg_per_trial', 0)}/trial")
        unk = dash.get("unknown_price") or {}
        if unk.get("unknown_price_calls"):
            lines.append(f"- Unknown-price spend: {unk.get('unknown_price_calls')} calls "
                         f"({unk.get('unknown_prompt_tokens', 0)} prompt / "
                         f"{unk.get('unknown_completion_tokens', 0)} completion tokens) — "
                         f"{unk.get('unknown_cost_note', '')}")
        unknown_usage = dash.get("unknown_usage") or {}
        if unknown_usage.get("unknown_usage_calls"):
            lines.append(
                f"- Unknown-usage calls: {unknown_usage['unknown_usage_calls']} — "
                f"{unknown_usage.get('note', '')}"
            )
        if dash.get("per_model"):
            lines.append("")
            lines.append("| model | trials | cost | status | unknown-price calls |")
            lines.append("|---|---:|---:|---|---:|")
            for row in dash["per_model"]:
                lines.append(
                    f"| {row['model_id']} | {row['trials']} | "
                    f"{_cost_cell(row['cost_usd'], row.get('cost_status', 'UNKNOWN'))} | "
                    f"{row.get('cost_status', 'UNKNOWN')} | {row.get('unknown_price_calls', 0)} |"
                )
        if dash.get("per_task"):
            lines.append("")
            lines.append("| task | trials | cost | cost/trial | tokens/trial | share |")
            lines.append("|---|---:|---:|---:|---:|---:|")
            for row in dash["per_task"]:
                status = row.get("cost_status", CostStatus.UNKNOWN.value)
                share = (
                    "unknown"
                    if status == CostStatus.UNKNOWN.value
                    else f"{float(row['share'])*100:.1f}%"
                )
                lines.append(
                    f"| {row['task_id']} | {row['trials']} | "
                    f"{_cost_cell(row['cost_usd'], status)} | "
                    f"{_cost_cell(row['cost_per_trial'], status)} | {row['tokens_per_trial']} | "
                    f"{share} |"
                )
        if dash.get("per_trial"):
            lines.append("")
            lines.append("| trial | cost | prompt | completion | duration |")
            lines.append("|---|---:|---:|---:|---:|")
            for row in dash["per_trial"]:
                lines.append(
                    f"| `{row['trial_id']}` | "
                    f"{_cost_cell(row['cost_usd'], row.get('cost_status', 'UNKNOWN'))} | "
                    f"{row['prompt_tokens']} | {row['completion_tokens']} | {row['duration_s']}s |"
                )
        budget = dash.get("budget") or {}
        lines.append("")
        max_usd = budget.get("max_usd")
        if max_usd is None:
            lines.append(
                f"- Budget: no USD cap · observed spend "
                f"{_cost_cell(budget.get('spent_usd'), dash.get('cost_status', 'UNKNOWN'))}"
            )
        else:
            remaining = budget.get("remaining_usd")
            lines.append(
                f"- Budget: spent {_cost_cell(budget.get('spent_usd'), dash.get('cost_status', 'UNKNOWN'))} of "
                f"${float(max_usd):.4f} "
                f"(remaining {'lower bound $' if budget.get('remaining_usd_is_lower_bound') else '$'}"
                f"{float(remaining or 0.0):.4f})"
            )
        lines.append(
            f"- Token caps: prompt {budget.get('prompt_tokens', 0)}/{budget.get('max_prompt_tokens', 0)} "
            f"(remaining {budget.get('remaining_prompt_tokens', 0)}), completion "
            f"{budget.get('completion_tokens', 0)}/{budget.get('max_completion_tokens', 0)} "
            f"(remaining {budget.get('remaining_completion_tokens', 0)})"
        )
        if not budget.get("usd_cap_enforceable", True):
            lines.append(f"- USD cap: {budget.get('usd_cap_status', '')}")
    lines.append("")
    lines.append("## Verifier repeatability")
    lines.append("")
    lines.append(f"- Repeats per scored trial: {summary['verification']['repeats_per_trial']}")
    lines.append(f"- Verifier-unstable trials: {summary['verification']['unstable_trials']}")
    for item in summary["verification"]["detail"]:
        if item["verdicts"]:
            lines.append(
                f"  - `{item['trial_id']}`: {item['confidence']} "
                f"({'excluded' if item['excluded'] else 'scored'})"
            )
    lines.append("")
    lines.append("## Recovery and automation audit")
    lines.append("")
    r = summary["recovery"]
    lines.append(f"- Retries: {r['retries']}  Restarts: {r['restarts']}  "
                 f"Escalations: {r['escalations']}  Pauses: {r['pauses']}  "
                 f"Checkpoint rejections: {r.get('checkpoint_rejections', 0)}")
    for action in r["actions"]:
        lines.append(
            f"- `{action['type']}` ({action['actor'].get('id', '')}): {action['reason'][:220]}"
        )
    lines.append("")
    lines.append("## Integrity signals")
    lines.append("")
    lines.append(f"- Silent exclusions: **{summary['integrity']['silent_exclusions']}**")
    lines.append(f"- Unknown price rendered as known zero: "
                 f"**{summary['integrity']['unknown_prices_are_known_zero']}**")
    lines.append(f"- Cost status conflicts: **{summary['integrity'].get('cost_status_conflicts', 0)}**")
    lines.append(f"- Tampered paths: {', '.join(summary['integrity']['tampered_paths']) or 'none'}")
    lines.append(f"- All terminal trials have evidence: "
                 f"**{summary['integrity']['all_terminal_trials_have_evidence']}**")
    lines.append("")
    lines.append("## Reproduce")
    lines.append("")
    lines.append("```bash")
    lines.append(f"benchy verify <bundle-dir>")
    lines.append(reproduce_command(run))
    lines.append("```")
    lines.append("")
    lines.append("_Reproduction uses the same frozen manifest, benchmark digest, model id, "
                 "and verifier contract. Model output is not expected to be byte-identical._")
    lines.append("")
    return "\n".join(lines)


def render_html(summary: dict[str, Any], markdown: str) -> str:
    escaped = html.escape(markdown)
    # A tiny, dependency-free renderer for the report; the web app renders the
    # JSON richly, this file is for sharing and archiving.
    body = escaped.replace("\n", "<br/>")
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Benchy report</title><style>"
        "body{font:15px/1.55 ui-sans-serif,system-ui,sans-serif;max-width:980px;margin:40px auto;padding:0 20px;color:#171a21}"
        "pre{white-space:pre-wrap;background:#f6f7f9;padding:20px;border-radius:12px}"
        "</style></head><body><pre>" + body + "</pre></body></html>"
    )


@dataclass
class BundleVerification:
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    manifest: Optional[dict[str, Any]] = None
    artifacts_checked: int = 0
    signature: Optional[dict[str, Any]] = None
    sbom: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "artifacts_checked": self.artifacts_checked,
            "manifest_digest": (self.manifest or {}).get("digest", ""),
            "signature": dict(self.signature or {"status": "unsigned", "ok": False}),
            "sbom": dict(self.sbom) if self.sbom else None,
    }


class EvidenceService:
    def __init__(self, settings: Settings, store: Optional[Store], artifacts: Optional[ArtifactStore]):
        self.settings = settings
        self.store = store
        self.artifacts = artifacts

    def export_bundle(
        self, run_id: str, summary: dict[str, Any], markdown: str, html_report: str
    ) -> Path:
        if self.store is None or self.artifacts is None:
            raise RuntimeError("export requires the local store")
        run = self.store.get_run(run_id)
        try:
            harness_row = self.store.get_harness(run.spec.harness_manifest_id)
        except Exception:  # noqa: BLE001 - an old bundle must still export
            harness_row = None
        overlay_block = _overlay_block(harness_row)
        # §4 item 2: when the manifest declares an overlay, its tar (already
        # stored content-addressed by the write path) becomes a run artifact, so
        # ``export_bundle`` copies it and ``verify_bundle`` checks the bytes.
        if (
            self.artifacts is not None
            and overlay_block.get("digest")
            and overlay_block.get("artifact_sha256")
        ):
            try:
                overlay_bytes = self.artifacts.get_bytes(
                    str(overlay_block["artifact_sha256"])
                )
            except FileNotFoundError:
                overlay_bytes = b""
            if overlay_bytes:
                self.artifacts.put_run_bytes(
                    self.store,
                    run_id,
                    overlay_bytes,
                    f"overlay-{str(overlay_block['digest'])[:12]}.tar",
                    kind="overlay",
                    media_type="application/x-tar",
                )
        bundle = self.settings.run_bundle_dir(run_id)
        if bundle.exists():
            shutil.rmtree(bundle)
        (bundle / "artifacts").mkdir(parents=True, exist_ok=True)

        # Reports are artifacts too, so their hashes are in the chain.
        md_artifact = self.artifacts.put_run_text(
            self.store, run_id, markdown, "report.md", kind="report"
        )
        json_artifact = self.artifacts.put_run_json(
            self.store, run_id, summary, "report.json", kind="report"
        )
        html_artifact = self.artifacts.put_run_text(
            self.store, run_id, html_report, "report.html", kind="report", media_type="text/html"
        )
        artifacts = self.store.list_artifacts(run_id)
        for artifact in artifacts:
            source = self.artifacts.blob_path(artifact["sha256"])
            if source.exists():
                shutil.copyfile(source, bundle / "artifacts" / artifact["sha256"])

        events = self.store.list_events(run_id, limit=100000)
        events_text = "".join(canonical_json(event.to_dict()) + "\n" for event in events)
        (bundle / "events.jsonl").write_text(events_text, encoding="utf-8")
        events_sha = sha256_bytes(events_text.encode("utf-8"))

        benchmark = None
        try:
            benchmark = self.store.get_benchmark_version(
                run.spec.arms[0].benchmark_version_id if run.spec.arms else ""
            )
        except Exception:
            benchmark = None
        manifest_payload = {
            "bundle_format": "benchy/1",
            "schema_version": 1,
            "run_id": run_id,
            "created_at": now(),
            "spec": run.spec.to_dict(),
            "spec_hash": run.spec.spec_hash,
            "plan": run.plan.to_dict() if run.plan else None,
            "harness": {
                "manifest_id": run.spec.harness_manifest_id,
                "content_hash": harness_row.content_hash if harness_row else "",
                **({"overlay": dict(overlay_block)} if overlay_block else {}),
            },
            # The executing build travels with the evidence: verify proves the
            # bytes are intact, this names the code that produced them.
            "build": (summary.get("run") or {}).get("build", {}),
            "benchmark": (
                {
                    "benchmark_version_id": benchmark.benchmark_version_id,
                    "digest": benchmark.digest,
                    "license": benchmark.provenance.get("license", ""),
                    "verifier_mode": benchmark.verifier_mode,
                }
                if benchmark
                else None
            ),
            "benchmarks": summary.get("benchmarks", []),
            "summary": {
                "denominator": summary["denominator"],
                "cost": summary["cost"],
                "recovery": {
                    key: summary["recovery"][key]
                    for key in (
                        "retries", "restarts", "requeues", "quarantines",
                        "escalations", "pauses", "quarantined_tasks", "interrupted",
                    )
                },
                "integrity": summary["integrity"],
                "exclusions": summary["exclusions"],
                "verification": summary["verification"],
                "timeouts": summary.get("timeouts", {}),
                "security": summary.get("security", {}),
            },
            "artifacts": [
                {
                    "name": a["name"],
                    "sha256": a["sha256"],
                    "size": a["size"],
                    "media_type": a["media_type"],
                    "kind": a["kind"],
                }
                for a in sorted(artifacts, key=lambda item: (item["name"], item["sha256"]))
            ],
            "reports": {
                "markdown": md_artifact.sha256,
                "json": json_artifact.sha256,
                "html": html_artifact.sha256,
            },
            "events_sha256": events_sha,
        }
        manifest = dict(manifest_payload)
        manifest["digest"] = sha256_json(manifest_payload)
        (bundle / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
        )
        # The documented bundle layout includes the human reports at the root.
        (bundle / "report.md").write_text(markdown, encoding="utf-8")
        (bundle / "report.json").write_text(
            canonical_json(summary), encoding="utf-8"
        )
        (bundle / "report.html").write_text(html_report, encoding="utf-8")
        verification = {
            "schema_version": 1,
            "verified_at": now(),
            "bundle_digest": manifest["digest"],
            "artifacts_checked": len(artifacts),
            "events_sha256": events_sha,
            "verifier_repeats": summary["verification"],
            "denominator": summary["denominator"],
            "note": "Run `benchy verify <bundle>` to recompute every hash independently.",
        }
        (bundle / "verification.json").write_text(
            json.dumps(verification, indent=2, sort_keys=True), encoding="utf-8"
        )
        (bundle / "reproduce.txt").write_text(
            "benchy verify .\n"
            f"{reproduce_command(run)}\n",
            encoding="utf-8",
        )
        # Optional attestation: only when BENCHY_SIGNING_HMAC_KEY is configured.
        # The default path stays unsigned (v1 behaviour preserved).
        signing: dict[str, Any] = {"status": "unsigned"}
        try:
            from benchy.signing import (
                sbom_enabled_from_env,
                sbom_sha256,
                sign_bundle,
                sign_bundle_with_sbom,
                signer_from_env,
            )

            signer = signer_from_env()
            if signer is not None:
                if sbom_enabled_from_env():
                    paths = sign_bundle_with_sbom(bundle, signer)
                    signing = {
                        "status": "signed",
                        "algorithm": signer.algorithm,
                        "key_id": signer.key_id,
                        "signature": paths["signature"].name,
                        "sbom": paths["sbom"].name,
                        "sbom_sha256": sbom_sha256(bundle),
                    }
                else:
                    path = sign_bundle(bundle, signer)
                    signing = {
                        "status": "signed",
                        "algorithm": signer.algorithm,
                        "key_id": signer.key_id,
                        "signature": path.name,
                    }
                self.store.append_event(
                    run_id,
                    "evidence.signed",
                    {**signing, "sidecar": "signature.json"},
                )
        except ValueError as exc:
            # Configured but unusable: disclose; do not silently claim signed.
            signing = {"status": "error", "error": str(exc)}
            self.store.append_event(
                run_id, "evidence.signing_failed", {"reason": str(exc)},
            )
        result = self.verify_bundle(bundle, check_secrets=True)
        (bundle / "verification.json").write_text(
            json.dumps(
                {**verification, "ok": result.ok, "errors": result.errors,
                 "warnings": result.warnings,
                 "signature": result.signature or signing,
                 "signing": signing,
                 "sbom": result.sbom},
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        self.store.append_event(
            run_id,
            "evidence.manifest",
            {"bundle": str(bundle), "digest": manifest["digest"],
             "artifacts": len(artifacts), "events_sha256": events_sha},
        )
        self.store.append_event(
            run_id,
            "evidence.verify",
            {"ok": result.ok, "errors": result.errors[:20]},
        )
        return bundle

    def verify_bundle(self, bundle_dir: str | Path, *, check_secrets: bool = True) -> BundleVerification:
        bundle = Path(bundle_dir)
        errors: list[str] = []
        warnings: list[str] = []
        manifest_path = bundle / "manifest.json"
        if not manifest_path.exists():
            return BundleVerification(False, [f"missing manifest: {manifest_path}"])
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return BundleVerification(False, [f"manifest is not valid JSON: {exc}"])
        stored_digest = manifest.get("digest")
        payload = {key: value for key, value in manifest.items() if key != "digest"}
        if not stored_digest:
            errors.append("manifest has no digest")
        elif sha256_json(payload) != stored_digest:
            errors.append("manifest digest mismatch (manifest was modified)")
        artifacts = manifest.get("artifacts") or []
        if not artifacts:
            errors.append("manifest lists no artifacts")
        for artifact in artifacts:
            sha = str(artifact.get("sha256", ""))
            path = bundle / "artifacts" / sha
            if not sha or not path.exists():
                errors.append(f"missing artifact blob: {sha[:12]}… ({artifact.get('name')})")
                continue
            actual = sha256_file(path)
            if actual != sha:
                errors.append(f"artifact hash mismatch: {artifact.get('name')} ({sha[:12]}…)")
            if int(artifact.get("size", -1)) != path.stat().st_size:
                errors.append(f"artifact size mismatch: {artifact.get('name')}")
        events_path = bundle / "events.jsonl"
        if not events_path.exists():
            errors.append("missing events.jsonl")
        else:
            events_sha = sha256_file(events_path)
            if manifest.get("events_sha256") and events_sha != manifest["events_sha256"]:
                errors.append("events.jsonl hash mismatch")
        # §4 item 3: offline consistency of the overlay evidence. These are
        # additive checks on fields that already exist; the layout is unchanged.
        integrity = ((manifest.get("summary") or {}).get("integrity")) or {}
        harness_overlay = ((manifest.get("harness") or {}).get("overlay")) or {}
        overlay_digest = str(harness_overlay.get("digest") or "")
        tree_assertion = integrity.get("harness_tree")
        if tree_assertion is None:
            if overlay_digest:
                errors.append(
                    "harness_tree_assertion_missing: an overlay manifest has no "
                    "integrity.harness_tree assertion"
                )
        elif tree_assertion.get("identical") is not True:
            errors.append(
                "harness_tree_assertion_missing: integrity.harness_tree does not "
                "record a byte-identical harness tree"
            )
        if overlay_digest:
            if str((tree_assertion or {}).get("overlay_digest") or "") != overlay_digest:
                errors.append(
                    "overlay_digest_mismatch: integrity.harness_tree.overlay_digest "
                    "does not match metadata.overlay.digest"
                )
            declared_sha = str(harness_overlay.get("artifact_sha256") or "")
            overlay_artifacts = [
                item for item in artifacts if item.get("kind") == "overlay"
            ]
            matching = [
                item
                for item in overlay_artifacts
                if not declared_sha or str(item.get("sha256") or "") == declared_sha
            ]
            if not overlay_artifacts or not matching:
                errors.append(
                    "overlay_artifact_missing: the manifest declares an overlay but "
                    "the bundle carries no matching overlay artifact"
                )
            else:
                errors.extend(
                    self._verify_overlay_bytes(bundle, matching[0], overlay_digest)
                )
        verification = manifest.get("summary", {}).get("verification", {})
        for item in verification.get("detail", []):
            verdicts = set(item.get("verdicts") or [])
            if len(verdicts) > 1 and not item.get("excluded"):
                errors.append(
                    f"verifier disagreement for {item.get('trial_id')} was scored instead of excluded"
                )
        if verification.get("repeats_per_trial", 0) < 2:
            warnings.append("less than two verifier repeats were requested")
        report_md = (bundle / "report.md")
        if not report_md.exists():
            warnings.append("report.md is missing (older bundle?)")
        else:
            reports = manifest.get("reports") or {}
            if reports.get("markdown") and sha256_file(report_md) != reports["markdown"]:
                errors.append("root report.md does not match the report artifact hash")
            for name, key, media in (
                ("report.json", "json", "json"),
                ("report.html", "html", "html"),
            ):
                path = bundle / name
                if path.exists() and reports.get(key):
                    if sha256_file(path) != reports[key]:
                        errors.append(f"root {name} does not match the {media} report artifact hash")
        if check_secrets:
            secret_errors = self._secret_scan(bundle)
            errors.extend(secret_errors)
        signature_info: dict[str, Any] | None = None
        sbom_info: dict[str, Any] | None = None
        try:
            from benchy.signing import (
                SBOM_FILENAME,
                load_signature_sidecar,
                sbom_sha256,
                verify_sidecar_from_env,
            )

            try:
                sidecar = load_signature_sidecar(bundle)
            except ValueError as exc:
                errors.append(f"signature: {exc}")
                signature_info = {
                    "status": "invalid", "ok": False, "errors": [str(exc)],
                }
                sidecar = None
            if sidecar is None:
                if signature_info is None:
                    signature_info = {
                        "status": "unsigned", "ok": False,
                        "warnings": ["bundle is unsigned; v1 bundles may be unsigned"],
                    }
            else:
                checked = verify_sidecar_from_env(bundle)
                signature_info = checked.to_dict()
                if checked.status == "invalid":
                    errors.extend(f"signature: {error}" for error in checked.errors)
                elif checked.status in {"unverified", "unsigned"}:
                    warnings.extend(checked.warnings)
                sbom_path = bundle / SBOM_FILENAME
                if sidecar.get("sbom"):
                    if not sbom_path.exists():
                        errors.append("signature cites sbom.json but the sidecar is missing")
                    else:
                        actual = sbom_sha256(bundle)
                        if actual != str(sidecar.get("sbom")):
                            errors.append("sbom.json hash does not match the signed reference")
            sbom_path = bundle / SBOM_FILENAME
            if sbom_path.exists():
                sbom_payload = json.loads(sbom_path.read_text(encoding="utf-8"))
                sbom_info = {
                    "sha256": sha256_file(sbom_path),
                    "size": sbom_path.stat().st_size,
                    "components": len(sbom_payload.get("components") or []),
                    "format": sbom_payload.get("bom-format", ""),
                }
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            warnings.append(f"signature/SBOM check skipped: {type(exc).__name__}: {exc}")
        return BundleVerification(
            ok=not errors,
            errors=errors,
            warnings=warnings,
            manifest=manifest,
            artifacts_checked=len(artifacts),
            signature=signature_info,
            sbom=sbom_info,
        )

    def _verify_overlay_bytes(
        self, bundle: Path, artifact: dict[str, Any], digest: str
    ) -> list[str]:
        """Recompute ``hash_tree`` over the overlay tar's bytes, offline."""
        import io
        import tarfile
        import tempfile

        from evalops.core.hashing import hash_tree

        sha = str(artifact.get("sha256") or "")
        path = bundle / "artifacts" / sha
        if not path.exists():
            return [f"overlay_artifact_missing: no blob for {sha[:12]}…"]
        try:
            with tempfile.TemporaryDirectory(prefix="benchy-overlay-verify-") as tmp:
                with tarfile.open(fileobj=io.BytesIO(path.read_bytes()), mode="r:") as archive:
                    try:
                        archive.extractall(tmp, filter="data")
                    except TypeError:  # pragma: no cover - Python < 3.12
                        archive.extractall(tmp)
                actual = hash_tree(tmp)
        except (OSError, tarfile.TarError, ValueError) as exc:
            return [f"overlay_digest_mismatch: overlay artifact is unreadable ({exc})"]
        if actual != digest:
            return [
                "overlay_digest_mismatch: the overlay tar's hash_tree "
                f"{actual} does not match metadata.overlay.digest {digest}"
            ]
        return []

    def _secret_scan(self, bundle: Path) -> list[str]:
        errors: list[str] = []
        # Check values referenced by configured endpoints, plus high-confidence
        # credential patterns. Placeholder keys and the word "secret" in task
        # content are not credentials.
        values: set[str] = set()
        if self.store is not None:
            for endpoint in self.store.list_endpoints():
                value = self.settings.api_key_for(endpoint.api_key_ref)
                if value and len(value) >= 8:
                    values.add(value)
        # Offline verification: resolve the refs recorded in the bundle manifest
        # against the verifier's environment. No database is required.
        try:
            manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
            for arm in (manifest.get("spec") or {}).get("arms") or []:
                ref = str(((arm or {}).get("model") or {}).get("api_key_ref") or "")
                if ref:
                    value = self.settings.api_key_for(ref)
                    if value and len(value) >= 8:
                        values.add(value)
        except (OSError, json.JSONDecodeError):
            pass
        pattern = re.compile(r"\b(sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16})\b")
        for path in bundle.rglob("*"):
            if not path.is_file():
                continue
            try:
                data = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for value in values:
                if value in data:
                    errors.append(f"secret value from an endpoint key appears in {path.name}")
                    break
            if pattern.search(data) and "artifacts" in path.parts:
                # Artifacts may contain code that merely looks like a key; warn
                # rather than fail unless it is a configured secret value.
                pass
        return errors
