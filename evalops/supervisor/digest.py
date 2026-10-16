"""Heartbeat digests (design doc §5 §1.2).

The LLM supervisor never reads raw logs. A deterministic aggregator distills
the run into a compact digest — numbers, clusters, deltas, questions — and the
agent consumes the digest, pulling raw evidence lazily only when it must
decide something.

The digest is also the human-facing artifact: same data in the UI.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from evalops.core.models import FailureClass, TrialResult, TrialState, Verdict

INFRA_CLASSES = {
    FailureClass.INFRA_ENV,
    FailureClass.INFRA_SANDBOX,
    FailureClass.INFRA_MODEL,
    FailureClass.HARNESS_CRASH,
    FailureClass.VERIFIER,
}


@dataclass
class ErrorCluster:
    signature: str
    count: int
    failure_class: str


@dataclass
class HeartbeatDigest:
    run_id: str
    trials_total: int
    trials_done: int
    trials_failed: int
    trials_excluded: int
    cost_spent: float
    budget: float
    error_clusters: list[ErrorCluster] = field(default_factory=list)
    task_infra_failures: dict[str, int] = field(default_factory=dict)
    anomalies: list[str] = field(default_factory=list)
    quarantined_tasks: list[str] = field(default_factory=list)

    def render(self) -> str:
        lines = [
            f"[{self.run_id}] {self.trials_done}/{self.trials_total} trials · "
            f"failed={self.trials_failed} excluded={self.trials_excluded} · "
            f"cost={self.cost_spent:.4f}/{self.budget:.2f}"
        ]
        for cluster in self.error_clusters:
            lines.append(f"  cluster x{cluster.count}: {cluster.signature}")
        for anomaly in self.anomalies:
            lines.append(f"  anomaly: {anomaly}")
        return "\n".join(lines)


def build_digest(
    *,
    run_id: str,
    results: list[TrialResult],
    budget: float,
    trials_total: int,
    quarantined: set[str] | None = None,
) -> HeartbeatDigest:
    errors: dict[str, ErrorCluster] = {}
    task_infra: dict[str, int] = {}
    spend = 0.0

    for result in results:
        spend += result.cost_usd
        if result.excluded:
            signature = f"{result.failure_class.value}: {result.exclude_reason.split(':', 1)[-1].strip()[:80]}"
            cluster = errors.get(signature)
            if cluster is None:
                errors[signature] = ErrorCluster(signature, 1, result.failure_class.value)
            else:
                cluster.count += 1
            if result.failure_class in INFRA_CLASSES:
                task_infra[result.task_id] = task_infra.get(result.task_id, 0) + 1

    anomalies: list[str] = []
    done = [r for r in results if r.state == TrialState.VERDICT]
    tail = results[-5:]
    if len(tail) >= 5 and all(r.state == TrialState.VERDICT and r.verdict == Verdict.FAIL for r in tail):
        if len({r.task_id for r in tail}) == 1:
            anomalies.append(
                f"suspect task: 5 consecutive FAILs on {tail[0].task_id} — task health may be stale"
            )

    return HeartbeatDigest(
        run_id=run_id,
        trials_total=trials_total,
        trials_done=len(results),
        trials_failed=sum(1 for r in done if r.verdict == Verdict.FAIL),
        trials_excluded=sum(1 for r in results if r.excluded),
        cost_spent=round(spend, 6),
        budget=budget,
        error_clusters=sorted(errors.values(), key=lambda c: -c.count),
        task_infra_failures=task_infra,
        anomalies=anomalies,
        quarantined_tasks=sorted(quarantined or set()),
    )
