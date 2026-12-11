"""Structured handoff verdicts: ``BLOCKED`` or ``UNSUPPORTED``.

A refused handoff is evidence, not a truncated string. The verdict names the
failing gates, says what to do next, and is persisted as a content-addressed
artifact so a caller can re-verify the refusal offline.

Everything here is deterministic code: ``diagnosis`` and ``next_step`` come
from the harness status and the gate report, never from a model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from benchy.onboarding.classify import verdict_status as classification_status
from benchy.onboarding.gates import REQUIRED_GATES
from benchy.states import ManifestStatus

SCHEMA_VERSION = 1
BLOCKED = "BLOCKED"
UNSUPPORTED = "UNSUPPORTED"
DIAGNOSIS_LIMIT = 800

# One next step per required gate (benchy/onboarding/gates.py:REQUIRED_GATES).
NEXT_STEPS: dict[str, str] = {
    "clone": "confirm the repo URL/commit is public and reachable",
    "install": "declare a non-interactive install command",
    "build_reproducible": (
        "make the build reproducible from the pinned commit (no network 'latest' fetch)"
    ),
    "headless_boot": "declare a headless boot command that runs without a TTY",
    "one_task": "declare one task the harness can run non-interactively",
    "gateway_transcript": "point the harness at the gateway and record a transcript",
    "clean_exit": "make the harness exit 0 when the task finishes",
    "no_task_mutation": "stop the harness from mutating task files",
    "resources_declared": "declare the resources the harness needs",
}
FALLBACK_NEXT_STEP = "read the gate detail"
UNSUPPORTED_NEXT_STEP = (
    "the scanner found no runnable agent entrypoint; this repo is not onboardable "
    "without an overlay (see epic E2)"
)
# §2.3: the reason code decides the next step; the wording never implies the
# scanner failed when the classifier stopped a repair.
NEXT_STEP_BY_REASON: dict[str, str] = {
    "REPAIR_EXHAUSTED": (
        "the bounded repair budget is exhausted; the last failing gates are listed "
        "and the attempt trail is in overlay-repair-log.json"
    ),
    "SETUP_BUDGET": (
        "the applied ceiling is below the harness's own floor; excluded as "
        "SETUP_BUDGET, not scored and never MODEL_FAIL"
    ),
    "MEASUREMENT_NOT_SETUP": (
        "the harness ran; this is a measurement outcome, not a setup defect the "
        "agent may repair"
    ),
    "STRUCTURAL": (
        "the fix would edit the harness's own prompt, agent loop or tool design; "
        "that is structurally unsupported"
    ),
    "UNCLASSIFIED_SIGNATURE": (
        "no rule matches this gate signature; it is a recorded classifier gap, "
        "not a guessed bucket"
    ),
    "INFRA": (
        "the product did not get a fair attempt (infra failure); not folded into "
        "the onboarding rate"
    ),
}
# The assistant-fallback exit reaches the table outside the repair loop (the
# assistant *is* what fell back), so it writes no ``overlay-repair-log.json`` —
# that file only comes from the agent's in-loop persist paths, and the fallback
# returns the deterministic outcome instead. The exhaustion wording above would
# tell a human the attempt trail is on disk, which is a false claim in the
# verdict of record, so this path leads with what actually happened and keeps
# the reason's own guidance.
ASSISTANT_FALLBACK_LEAD = "the assistant fallback gated the deterministic baseline once"
ASSISTANT_FALLBACK_TAIL_BY_REASON: dict[str, str] = {
    "REPAIR_EXHAUSTED": (
        "fix the failing gate(s) above or restore the assistant, then re-scan"
    ),
}


def gate_order(name: str) -> int:
    try:
        return REQUIRED_GATES.index(name)
    except ValueError:
        return len(REQUIRED_GATES)


def verdict_status(record: Any) -> str:
    """UNSUPPORTED iff the scanner said so; otherwise any non-gated state is BLOCKED."""
    if record.status is ManifestStatus.UNSUPPORTED or str(
        getattr(record, "unsupported_reason", "") or ""
    ):
        return UNSUPPORTED
    return BLOCKED


def failing_gate_entries(record: Any) -> list[dict[str, Any]]:
    checks = (record.gate_report or {}).get("checks", [])
    failing = [
        {
            "name": str(check.get("id") or ""),
            "status": str(check.get("status") or ""),
            "required": bool(check.get("required")),
            "detail": str(check.get("detail") or ""),
        }
        for check in checks
        if check.get("status") != "pass"
    ]
    return sorted(failing, key=lambda gate: gate_order(gate["name"]))


def diagnosis_for(status: str, gates: list[dict[str, Any]], reason: str = "") -> str:
    # An UNSUPPORTED record's own reason is the actionable sentence (which bin
    # target is missing, which identity conflicted). Naming only "no required
    # gate failures were recorded" hides it, and the caller has no gate to read.
    if status == UNSUPPORTED and reason.strip():
        return f"harness is {status.lower()}: {reason.strip()}"[:DIAGNOSIS_LIMIT]
    names = [gate["name"] for gate in gates if gate["required"]]
    detail = ", ".join(names) if names else "no required gate failures were recorded"
    return f"harness is {status.lower()}: {detail}"[:DIAGNOSIS_LIMIT]


def next_step_for(status: str, gates: list[dict[str, Any]]) -> str:
    if status == UNSUPPORTED:
        return UNSUPPORTED_NEXT_STEP
    for gate in gates:
        if gate["required"]:
            return NEXT_STEPS.get(gate["name"], FALLBACK_NEXT_STEP)
    return FALLBACK_NEXT_STEP


def next_step_for_classification(classification: dict[str, Any], default: str) -> str:
    """§2.3 next step for a coded exit: the reason decides, unless it would lie.

    ``REPAIR_EXHAUSTED`` normally means a bounded loop ran and its attempt trail
    is on disk. The assistant-fallback exit takes that arm only because no
    repairer exists, and it persists no trail, so it never names one — for any
    reason code. Other reason codes keep their own guidance, which stays true
    here; the fallback only adds the context a human needs to read it.
    """
    reason_code = str(classification.get("reason_code") or "")
    evidence = classification.get("evidence") or {}
    attempts = evidence.get("attempts_used")
    spent = attempts if isinstance(attempts, int) and not isinstance(attempts, bool) else None
    if str(evidence.get("stop_reason") or "") == "assistant_fallback":
        lead = ASSISTANT_FALLBACK_LEAD
        # `attempts_used` counts gate runs in the agent run, so it can be non-zero
        # when the loop gated an overlay before the assistant fell back; the
        # wording may only say no repair ran when the count is actually zero.
        if spent in (0, None):
            lead = f"{lead} and no repair was attempted"
        tail = ASSISTANT_FALLBACK_TAIL_BY_REASON.get(reason_code) or NEXT_STEP_BY_REASON.get(
            reason_code, default
        )
        return f"{lead}; {tail}"
    return NEXT_STEP_BY_REASON.get(reason_code, default)


@dataclass(frozen=True)
class HandoffVerdict:
    status: str
    manifest_id: str
    harness_status: str
    failing_gates: tuple[dict[str, Any], ...]
    diagnosis: str
    next_step: str
    checks: int
    checks_passed: int
    at: float
    artifact: dict[str, str] = field(default_factory=dict)
    # E2c: additive; {bucket, rule_id, reason_code, evidence} or {} when the
    # classifier did not decide (the scanner's own UNSUPPORTED path).
    classification: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": self.status,
            "manifest_id": self.manifest_id,
            "harness_status": self.harness_status,
            "failing_gates": [dict(gate) for gate in self.failing_gates],
            "diagnosis": self.diagnosis,
            "next_step": self.next_step,
            "checks": self.checks,
            "checks_passed": self.checks_passed,
            "at": self.at,
            "artifact": dict(self.artifact),
            "classification": dict(self.classification),
        }

    def body(self) -> dict[str, Any]:
        """The persisted bytes: ``to_dict()`` minus the artifact self-reference.

        The artifact declares the sha256 of its own bytes, so the block cannot
        be inside the hashed payload; it is added after persistence.
        """
        return {key: value for key, value in self.to_dict().items() if key != "artifact"}


def build_handoff_verdict(*, record: Any, at: float) -> HandoffVerdict:
    status = verdict_status(record)
    gates = failing_gate_entries(record)
    checks = list((record.gate_report or {}).get("checks", []))
    classification: dict[str, Any] = {}
    raw = (record.gate_report or {}).get("classification")
    if isinstance(raw, dict) and raw.get("bucket"):
        classification = {
            "bucket": str(raw.get("bucket") or ""),
            "rule_id": str(raw.get("rule_id") or ""),
            "reason_code": str(raw.get("reason_code") or ""),
            "evidence": dict(raw.get("evidence") or {}),
        }
        # §2.3: an exhausted setup repair and a structural/unknown defect are
        # UNSUPPORTED; budget, measurement and infra are BLOCKED. Never swapped.
        status = classification_status(
            classification["bucket"], classification["reason_code"]
        )
    next_step = next_step_for(status, gates)
    if classification:
        next_step = next_step_for_classification(classification, next_step)
    return HandoffVerdict(
        status=status,
        manifest_id=str(record.manifest_id),
        harness_status=str(getattr(record.status, "value", record.status)),
        failing_gates=tuple(gates),
        diagnosis=diagnosis_for(
            status, gates, str(getattr(record, "unsupported_reason", "") or "")
        ),
        next_step=next_step,
        checks=len(checks),
        checks_passed=sum(1 for check in checks if check.get("status") == "pass"),
        at=float(at),
        classification=classification,
    )
