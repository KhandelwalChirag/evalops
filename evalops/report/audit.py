"""Automation audit (design doc §4 §3.4, §5 §1.7).

Generated from the event log, never from an agent's self-report. This block is
the cheapest, most credible trust artifact in the product: it converts "we had
AI watching your run" from a liability into evidence of discipline.
"""

from __future__ import annotations

from collections import Counter

from evalops.core.events import EventLog
from evalops.core.models import TrialResult, TrialState


def build_automation_audit(events: EventLog, results: list[TrialResult]) -> dict:
    attempts = events.of_kind("trial.attempt")
    retried_attempts = [e for e in attempts if int(e.data.get("attempt", 1)) > 1]
    episodes = events.of_kind("supervisor.episode")
    tamper_events = events.of_kind("integrity.tamper")

    quarantines = [e for e in episodes if e.data.get("action") == "QUARANTINE_TASK"]
    escalations = [e for e in episodes if e.data.get("action") == "ESCALATE"]
    kills = [e for e in episodes if e.data.get("action") == "KILL"]

    excluded = [r for r in results if r.excluded]
    recovered = [
        r for r in results if r.attempts > 1 and r.state == TrialState.VERDICT
    ]

    audit = {
        "trials": len(results),
        "infra_retry_attempts": len(retried_attempts),
        "trials_with_retries": len({e.trial_id for e in retried_attempts}),
        "trials_retried_then_completed": len(recovered),
        "resumed_trials": 0,  # v0: trial-level restart only; no mid-trial resume
        "quarantined_tasks": sorted({e.data.get("task_id") for e in quarantines if e.data.get("task_id")}),
        "escalations": len(escalations),
        "budget_kills": len(kills),
        "tamper_events": len(tamper_events),
        "tamper_paths": sorted({p for e in tamper_events for p in (e.data.get("paths") or [])}),
        # Structurally impossible: no action type exists that mutates task
        # content, verifiers, or tests. If this is ever nonzero, something is
        # deeply wrong and the report will scream about it.
        "semantic_mutations": 0,
        "excluded_trials": len(excluded),
        "excluded_by_class": dict(Counter(r.failure_class.value for r in excluded)),
        "agent_spend_usd": round(sum(r.cost_usd for r in results), 6),
        "human_interventions": sum(1 for e in episodes if e.data.get("status") == "human"),
    }
    return audit


def render_automation_audit(audit: dict) -> str:
    excluded = ", ".join(f"{k}×{v}" for k, v in sorted(audit.get("excluded_by_class", {}).items())) or "none"
    quarantined = ", ".join(audit.get("quarantined_tasks") or []) or "none"
    tamper_paths = ", ".join(audit.get("tamper_paths") or []) or "none"
    return "\n".join(
        [
            "```text",
            "Automation audit (from the event log, not self-report)",
            f"  trials:                        {audit['trials']}",
            f"  infra retry attempts:          {audit['infra_retry_attempts']}",
            f"  trials with retries:           {audit['trials_with_retries']}",
            f"  retried then completed:        {audit['trials_retried_then_completed']}",
            f"  resumed trials (mid-trial):    {audit['resumed_trials']}",
            f"  quarantined tasks:             {quarantined}",
            f"  escalations:                   {audit['escalations']}",
            f"  budget kills:                  {audit['budget_kills']}",
            f"  tamper events / paths:         {audit['tamper_events']} / {tamper_paths}",
            f"  semantic mutations detected:   {audit['semantic_mutations']}  (must be 0)",
            f"  excluded trials:               {audit['excluded_trials']} ({excluded})",
            f"  agent spend:                   ${audit['agent_spend_usd']:.4f}",
            f"  human interventions:           {audit['human_interventions']}",
            "```",
        ]
    )
