"""Agent evaluation metrics for the planted-failure suite (13 §6).

Metrics required by the testing contract:

- detection rate — planted failures classified with the expected ``FailureClass``;
- false-positive rate — clean/control episodes incorrectly flagged;
- repair success — retryable failures that recover within the retry budget;
- escalation quality — escalate-expected failures that actually escalate;
- time/cost per episode.

Metrics are computed from episode records and written to ``run.recovery["agent_metrics"]``
so they appear in the report recovery section. No discarded episodes: every planted
failure and every clean control is visible, including failures to detect.

Episode record shape (plain dicts for JSON storage)::

    {
      "name": "oom",
      "expected_class": "INFRA_SANDBOX",
      "observed_class": "INFRA_SANDBOX",
      "detected": True,
      "expected_action": "RESTART_TRIAL",
      "observed_action": "RESTART_TRIAL",
      "repaired": True,       # retryable and eventually PASS / not excluded
      "escalated": False,     # an ESCALATE action was taken
      "duration_s": 3.1,
      "cost_usd": 0.002,
      "planted": True,
    }
"""

from __future__ import annotations

from typing import Any

from benchy.states import ActionType, FailureClass


def _get(episode: dict[str, Any], key: str, default: Any = None) -> Any:
    return episode.get(key, default)


def compute_metrics(
    episodes: list[dict[str, Any]],
    clean_episodes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute 13 §6 metrics from episode records.

    ``episodes`` are planted-failure episodes; ``clean_episodes`` are control
    runs with no injected failure. Both are lists of plain dicts as stored in
    ``run.recovery``.
    """
    clean_episodes = clean_episodes or []
    planted = [e for e in episodes if bool(e.get("planted", True))]
    planted_total = len(planted)
    detected = sum(1 for e in planted if bool(e.get("detected")))
    detection_rate = (detected / planted_total) if planted_total else 0.0

    clean_total = len(clean_episodes)
    false_alarms = sum(1 for e in clean_episodes if bool(e.get("detected")))
    false_positive_rate = (false_alarms / clean_total) if clean_total else 0.0

    retryable = [
        e
        for e in planted
        if str(e.get("expected_action") or "") not in {"NONE", "", "ESCALATE"}
    ]
    repaired = sum(1 for e in retryable if bool(e.get("repaired")))
    repair_success = (repaired / len(retryable)) if retryable else 0.0

    escalate_expected = [e for e in planted if str(e.get("expected_action") or "") == "ESCALATE"]
    escalate_correct = sum(
        1
        for e in escalate_expected
        if bool(e.get("escalated")) and str(e.get("observed_action") or e.get("expected_action")) == "ESCALATE"
    )
    escalation_quality = (escalate_correct / len(escalate_expected)) if escalate_expected else 0.0

    all_episodes = list(planted) + list(clean_episodes)
    durations = [
        float(e.get("duration_s") or 0.0) for e in all_episodes if e.get("duration_s") is not None
    ]
    costs = [float(e.get("cost_usd") or 0.0) for e in all_episodes if e.get("cost_usd") is not None]
    time_per_episode = sum(durations) / len(durations) if durations else 0.0
    cost_per_episode = sum(costs) / len(costs) if costs else 0.0

    return {
        "planted_total": planted_total,
        "detected": detected,
        "detection_rate": round(detection_rate, 6),
        "clean_total": clean_total,
        "false_alarms": false_alarms,
        "false_positive_rate": round(false_positive_rate, 6),
        "retryable_total": len(retryable),
        "repaired": repaired,
        "repair_success": round(repair_success, 6),
        "escalate_total": len(escalate_expected),
        "escalate_correct": escalate_correct,
        "escalation_quality": round(escalation_quality, 6),
        "episodes": len(all_episodes),
        "time_per_episode_s": round(time_per_episode, 4),
        "cost_per_episode_usd": round(cost_per_episode, 6),
        "total_cost_usd": round(sum(costs), 6),
        "total_time_s": round(sum(durations), 4),
    }


def episode_from_result(result: dict[str, Any], *, planted: bool = True) -> dict[str, Any]:
    """Normalise a planted-runner result dict into a recovery episode."""
    return {
        "name": str(result.get("name") or "unknown"),
        "expected_class": str(result.get("expected_class") or FailureClass.NONE.value),
        "observed_class": str(result.get("observed_class") or FailureClass.NONE.value),
        "detected": bool(result.get("detected")),
        "expected_action": str(result.get("expected_action") or ActionType.NONE.value),
        "observed_action": str(result.get("observed_action") or ActionType.NONE.value),
        "repaired": bool(result.get("repaired")),
        "escalated": bool(result.get("escalated")),
        "duration_s": float(result.get("duration_s") or 0.0),
        "cost_usd": float(result.get("cost_usd") or 0.0),
        "planted": bool(planted),
        "detail": str(result.get("detail") or ""),
    }


def record_episode(store: Any, run_id: str, episode: dict[str, Any]) -> dict[str, Any]:
    """Append one episode to the run's recovery and refresh aggregate metrics.

    Persists under ``run.recovery["agent_metrics"]`` and ``run.recovery["agent_episodes"]``
    so the report recovery section (see ``benchy.report.build_summary``) carries
    the metrics without a new API path or persisted schema change.
    """
    run = store.get_run(run_id)
    recovery = dict(run.recovery or {})
    episodes = list(recovery.get("agent_episodes") or [])
    episodes.append(episode)
    recovery["agent_episodes"] = episodes
    planted = [e for e in episodes if bool(e.get("planted", True))]
    clean = [e for e in episodes if not bool(e.get("planted", True))]
    metrics = compute_metrics(planted, clean)
    # Keep the flat list out of the small aggregate view; report still lists it.
    metrics["episode_count"] = len(episodes)
    recovery["agent_metrics"] = metrics
    store.set_run_recovery(run_id, recovery)
    return metrics


def agent_metrics_for_run(store: Any, run_id: str) -> dict[str, Any]:
    """Read back the persisted metrics for a run (empty dict when none)."""
    run = store.get_run(run_id)
    return dict((run.recovery or {}).get("agent_metrics") or {})
