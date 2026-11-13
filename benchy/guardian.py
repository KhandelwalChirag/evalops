"""Guardian: deterministic signals, optional proposal-only diagnosis.

Tier A (deterministic) failure classification is enforced by the executor. Tier B
heuristics run when a run finishes and are recorded as health signals. Tier C is
wired after Tier B at finalize and is currently a **deterministic** proposal
generator (no LLM call): it can only *propose*; it has no executor and cannot
touch a score. The v1 ``evalops.supervisor.llm.LlmSupervisor`` is not wired in
this branch, so the UI/docs must not claim LLM monitoring here. The run
continues under deterministic policy in all cases.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Optional

from benchy.config import Settings
from benchy.domain import Proposal, Run, Trial
from benchy.hashing import sha256_json
from benchy.ids import new_id
from benchy.states import FailureClass, TrialState, Verdict
from benchy.store import Store

# Tier B codes from 08 §2.2 — exposed for tests/metrics.
TIER_B_CODES = frozenset(
    {
        "TASK_ALL_PASS",
        "TASK_ALL_FAIL",
        "RETRY_RATE_SPIKE",
        "LATENCY_DRIFT",
        "TOKENS_PER_TRIAL_DRIFT",
        "VERIFIER_DISAGREEMENT",
        "MISSING_EVIDENCE",
        "COST_DOUBLING",
        "UNKNOWN_PRICE",
        "EXCLUSIONS_DISCLOSED",
    }
)


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (float(ordered[mid - 1]) + float(ordered[mid])) / 2.0


@dataclass
class Signal:
    level: str  # info | warn | critical
    code: str
    detail: str
    trial_id: str = ""
    task_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "code": self.code,
            "detail": self.detail,
            "trial_id": self.trial_id,
            "task_id": self.task_id,
        }


class Guardian:
    def __init__(self, settings: Settings, store: Store):
        self.settings = settings
        self.store = store

    def compact_digest(self, run: Run, signals: list[Signal]) -> dict[str, Any]:
        """Tier C input: a compact digest, never raw logs.

        The digest carries only codes, counts, and failure classes so a second
        model can reason about the run without seeing transcripts.
        """
        trials = self.store.list_trials(run.run_id)
        counts: dict[str, int] = {}
        for signal in signals:
            counts[signal.code] = counts.get(signal.code, 0) + 1
        return {
            "run_id": run.run_id,
            "status": run.status.value,
            "signal_counts": counts,
            "codes": sorted(counts),
            "failure_classes": sorted({t.failure_class.value for t in trials}),
            "excluded": sum(1 for t in trials if t.excluded),
            "terminal": sum(1 for t in trials if t.state in {TrialState.VERDICT, TrialState.DEAD}),
            "trials": len(trials),
        }

    def observe(self, run: Run) -> list[Signal]:
        trials = self.store.list_trials(run.run_id)
        signals: list[Signal] = []
        by_task: dict[str, list[Trial]] = {}
        for trial in trials:
            by_task.setdefault(trial.task_id, []).append(trial)

        for task_id, items in sorted(by_task.items()):
            terminal = [t for t in items if t.state in {TrialState.VERDICT, TrialState.DEAD}]
            if terminal and all(t.verdict is Verdict.PASS and not t.excluded for t in terminal):
                if len(terminal) >= 2:
                    signals.append(
                        Signal("info", "TASK_ALL_PASS", f"{task_id}: all {len(terminal)} trials passed", task_id=task_id)
                    )
            scored = [t for t in terminal if not t.excluded and t.verdict in {Verdict.PASS, Verdict.FAIL}]
            if scored and all(t.verdict is Verdict.FAIL for t in scored):
                signals.append(
                    Signal("warn", "TASK_ALL_FAIL", f"{task_id}: all {len(scored)} scored trials failed", task_id=task_id)
                )

        unstable = [t for t in trials if t.failure_class is FailureClass.VERIFIER_UNSTABLE]
        if unstable:
            signals.append(
                Signal(
                    "warn",
                    "VERIFIER_DISAGREEMENT",
                    f"{len(unstable)} trial(s) excluded because verifier repeats disagreed",
                )
            )
        missing = [
            t.trial_id
            for t in trials
            if t.state in {TrialState.VERDICT, TrialState.DEAD} and not t.evidence
        ]
        if missing:
            signals.append(
                Signal("critical", "MISSING_EVIDENCE", f"{len(missing)} terminal trial(s) have no evidence refs")
            )
        unknown = sum(
            int((t.verification or {}).get("gateway", {}).get("unknown_price_calls", 0))
            for t in trials
        )
        if unknown:
            signals.append(
                Signal("warn", "UNKNOWN_PRICE", f"{unknown} model call(s) had no known price; cost is unknown")
            )
        retries = sum(max(0, t.attempts - 1) for t in trials)
        if retries and trials and retries / max(1, len(trials)) > 0.5:
            signals.append(
                Signal("warn", "RETRY_RATE_SPIKE", f"{retries} retries across {len(trials)} trials")
            )
        # Tier B — latency drift (08 §2.2).
        fired: set[str] = set()
        terminal_trials = [t for t in trials if t.state in {TrialState.VERDICT, TrialState.DEAD}]
        plan = run.plan
        durations = [float(t.duration_s or 0.0) for t in terminal_trials if float(t.duration_s or 0.0) > 0]
        if len(durations) >= 3 and durations:
            med = _median(durations)
            peak = max(durations)
            if med > 0 and peak > 2.0 * med and (peak - med) > 5.0:
                signals.append(
                    Signal(
                        "warn",
                        "LATENCY_DRIFT",
                        f"max trial latency {peak:.1f}s exceeds 2x median {med:.1f}s",
                    )
                )
                fired.add("LATENCY_DRIFT")
        if plan is not None and plan.trials and plan.estimated_wall_clock_s and durations:
            expected = float(plan.estimated_wall_clock_s) / max(1, int(plan.trials))
            mean_dur = sum(durations) / max(1, len(durations))
            if expected > 0 and mean_dur > 2.0 * expected and (mean_dur - expected) > 10.0:
                if "LATENCY_DRIFT" not in fired:
                    signals.append(
                        Signal(
                            "warn",
                            "LATENCY_DRIFT",
                            f"mean trial latency {mean_dur:.1f}s exceeds 2x plan estimate {expected:.1f}s per trial",
                        )
                    )
                    fired.add("LATENCY_DRIFT")
        # Tier B — tokens-per-trial drift.
        token_counts = [
            int(t.prompt_tokens or 0) + int(t.completion_tokens or 0) for t in terminal_trials
        ]
        token_counts = [c for c in token_counts if c > 0]
        if len(token_counts) >= 3:
            med_tok = _median([float(c) for c in token_counts])
            peak_tok = max(token_counts)
            if med_tok > 0 and peak_tok > 2.0 * med_tok and (peak_tok - med_tok) > 500:
                signals.append(
                    Signal(
                        "warn",
                        "TOKENS_PER_TRIAL_DRIFT",
                        f"max tokens-per-trial {peak_tok} exceeds 2x median {int(med_tok)}",
                    )
                )
                fired.add("TOKENS_PER_TRIAL_DRIFT")
        # Tier B — cost doubling (per-trial and vs plan estimate).
        costs = [float(t.cost_usd or 0.0) for t in terminal_trials]
        positive_costs = [c for c in costs if c > 0]
        if len(positive_costs) >= 3:
            med_cost = _median(positive_costs)
            peak_cost = max(positive_costs)
            if med_cost > 0 and peak_cost > 2.0 * med_cost and peak_cost > 0.01:
                signals.append(
                    Signal(
                        "warn",
                        "COST_DOUBLING",
                        f"max cost per trial ${peak_cost:.4f} exceeds 2x median ${med_cost:.4f}",
                    )
                )
                fired.add("COST_DOUBLING")
        if plan is not None and plan.estimated_cost_usd is not None:
            estimated = float(plan.estimated_cost_usd or 0.0)
            spent = round(sum(float(t.cost_usd or 0.0) for t in trials), 6)
            # Unknown-price spend understates the true cost; never claim a
            # doubling from an incomplete total.
            if estimated > 0 and unknown == 0 and spent > 2.0 * estimated and spent - estimated > 0.05:
                if "COST_DOUBLING" not in fired:
                    signals.append(
                        Signal(
                            "warn",
                            "COST_DOUBLING",
                            f"actual ${spent:.4f} exceeds 2x plan estimate ${estimated:.4f}",
                        )
                    )
                    fired.add("COST_DOUBLING")
        excluded = [t for t in trials if t.excluded]
        if excluded:
            signals.append(
                Signal(
                    "info",
                    "EXCLUSIONS_DISCLOSED",
                    f"{len(excluded)} trial(s) excluded with reasons; not counted as model failures",
                )
            )
        for signal in signals:
            self.store.append_event(
                run.run_id,
                "health.gate",
                signal.to_dict(),
                trial_id=signal.trial_id or None,
                actor={"type": "rule", "id": "guardian"},
            )
        recovery = dict(run.recovery or {})
        recovery["guardian"] = [signal.to_dict() for signal in signals]
        recovery["guardian_observed_at"] = time.time()
        self.store.set_run_recovery(run.run_id, recovery)
        return signals

    def diagnose(self, run: Run, signals: list[Signal]) -> Optional[Proposal]:
        """Tier C: proposal-only diagnosis.

        Consumes only the compact digest produced by ``compact_digest`` (never
        raw logs or transcripts) and returns a ``Proposal`` that is stored for
        human review. It never executes an action, never edits a score, and
        never touches measurement material (tasks/tests/verifiers/gold).
        When no deterministic signal warrants a proposal, returns ``None``
        and the run continues unchanged under Tier A/B policy.
        """
        if not signals:
            return None
        critical = [s for s in signals if s.level == "critical"]
        warn = [s for s in signals if s.level == "warn"]
        needs_proposal = bool(critical) or bool(warn)
        if not needs_proposal:
            return None
        digest_payload = self.compact_digest(run, signals)
        digest = sha256_json(digest_payload)
        if critical:
            kind = "ESCALATE"
            confidence = 0.85
            reason = (
                "critical Tier B signal(s) require operator review: "
                + ", ".join(sorted({s.code for s in critical}))
            )
        elif any(s.code in {"TASK_ALL_FAIL", "MISSING_EVIDENCE", "COST_DOUBLING", "LATENCY_DRIFT", "TOKENS_PER_TRIAL_DRIFT"} for s in warn):
            kind = "PROPOSE_RECIPE_PATCH"
            confidence = 0.6
            reason = (
                "Tier B drift/failure signals suggest a recipe or task-health review: "
                + ", ".join(sorted({s.code for s in warn}))
            )
        else:
            # Informational retry / exclusion noise does not need a proposal.
            return None
        payload = {
            "digest": digest,
            "kind": kind,
            "reason": reason,
            "signal_counts": digest_payload["signal_counts"],
            "failure_classes": digest_payload["failure_classes"],
            "proposal_only": True,
            "diagnosis_mode": "deterministic",
            "note": "Tier C proposal; deterministic policy remains authoritative; no action executed.",
        }
        proposal = Proposal(
            proposal_id=new_id("prop"),
            agent_run_id="guardian",
            kind=kind,
            payload=payload,
            confidence=confidence,
            evidence=[f"health.gate:{s.code}" for s in signals],
            unresolved=[reason],
            status="PROPOSED",
            idempotency_key=digest[:24],
        )
        self.store.save_proposal(proposal)
        try:
            self.store.append_event(
                run.run_id,
                "proposal.proposed",
                {"kind": kind, "digest": digest, "proposal_id": proposal.proposal_id},
                actor={"type": "rule", "id": "guardian"},
            )
        except Exception:
            pass
        return proposal
