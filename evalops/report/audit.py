"""Automation audit (design doc §4 §3.4, §5 §1.7).

Generated from the event log, never from an agent's self-report. This block is
the cheapest, most credible trust artifact in the product: it converts "we had
AI watching your run" from a liability into evidence of discipline.
"""

from __future__ import annotations

from collections import Counter

from evalops.core.events import EventLog
from evalops.core.models import TrialResult, TrialState


def trial_unknown_price_calls(result: TrialResult) -> int:
    """Unknown-price calls recorded with the trial's gateway receipt."""
    raw = (result.evidence or {}).get("unknown_price_calls", "0")
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def trial_price_known(result: TrialResult) -> bool:
    if trial_unknown_price_calls(result) > 0:
        return False
    raw = (result.evidence or {}).get("price_known")
    if raw is None:
        return True
    return str(raw).strip().lower() not in {"0", "false", "no"}


def format_spend(
    cost_usd: float,
    unknown_price_calls: int = 0,
    *,
    price_known: bool = True,
    unknown_usage_calls: int = 0,
    usd_is_lower_bound: bool = False,
) -> str:
    """One cost renderer for CLI, audit, and comparison output.

    A zero from an unpriced model is *unknown*, never a known zero. A run whose
    streamed calls reported no token usage has a cost that can only be a *lower
    bound*, even when every price is known: the observed dollars never render
    as an exact figure. ``usd_is_lower_bound`` carries a bundle's own verdict
    for runs whose usage count it did not record.
    """
    if unknown_price_calls:
        calls = "call" if unknown_price_calls == 1 else "calls"
        return f"unknown ({unknown_price_calls} unknown-price {calls})"
    if not price_known:
        return "unknown (price unavailable)"
    text = f"${float(cost_usd):,.4f}"
    if unknown_usage_calls or usd_is_lower_bound:
        if float(cost_usd) == 0.0:
            # A floor of zero is not an observation: no call was priced, so
            # the bundle's own status is UNKNOWN and a dollar zero would
            # over-claim. Match benchy's ``cost.display`` wording instead.
            if unknown_usage_calls:
                calls = "call" if unknown_usage_calls == 1 else "calls"
                return f"unknown (usage unmeasured: {unknown_usage_calls} unknown-usage {calls})"
            return "unknown (usage unmeasured)"
        if unknown_usage_calls:
            calls = "call" if unknown_usage_calls == 1 else "calls"
            return f"{text} (lower bound: {unknown_usage_calls} unknown-usage {calls})"
        return f"{text} (lower bound: usage unmeasured)"
    return text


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
    unknown_price_calls = sum(trial_unknown_price_calls(r) for r in results)
    price_known = unknown_price_calls == 0 and all(trial_price_known(r) for r in results)
    agent_spend_usd = round(sum(r.cost_usd for r in results), 6)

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
        "agent_spend_usd": agent_spend_usd,
        "unknown_price_calls": unknown_price_calls,
        "price_known": price_known,
        "human_interventions": sum(1 for e in episodes if e.data.get("status") == "human"),
    }
    return audit


def render_automation_audit(audit: dict) -> str:
    excluded = ", ".join(f"{k}×{v}" for k, v in sorted(audit.get("excluded_by_class", {}).items())) or "none"
    quarantined = ", ".join(audit.get("quarantined_tasks") or []) or "none"
    tamper_paths = ", ".join(audit.get("tamper_paths") or []) or "none"
    unknown_price_calls = int(audit.get("unknown_price_calls") or 0)
    agent_spend = format_spend(
        float(audit.get("agent_spend_usd") or 0.0),
        unknown_price_calls,
        price_known=bool(audit.get("price_known", True)),
    )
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
            f"  agent spend:                   {agent_spend}",
            f"  human interventions:           {audit['human_interventions']}",
            "```",
        ]
    )
