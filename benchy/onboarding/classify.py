"""The three-bucket classifier as data (E2, spec §2).

Classification is a **table lookup**: ``RULES`` is data, ``classify()`` walks it
first-match-wins, and no model decides a bucket for a live failure. An unmatched
signature is ``UNCLASSIFIED`` with ``rule_id=""``; the caller must not repair it.

The repair budget lives here too because it is the same decision table's
consumer: an attempt is a full nine-gate run (§3.1), the counter increments on
the run and never on the write, and a failed classification burns no attempt.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from benchy.onboarding.assistant import redact_secrets

SETUP_FIXABLE = "SETUP_FIXABLE"
SETUP_BUDGET = "SETUP_BUDGET"
MEASUREMENT = "MEASUREMENT"
STRUCTURAL = "STRUCTURAL"
INFRA = "INFRA"
UNCLASSIFIED = "UNCLASSIFIED"

OVERLAY_WRITE = "OVERLAY_WRITE"
RAISE_APPLIED_BUDGET = "RAISE_APPLIED_BUDGET"
NONE = "NONE"

# §3.1 bounds: constants, not config.
MAX_ATTEMPTS = 3  # gate runs per repo; attempt 0 is the manifest-only run
MAX_OVERLAY_WRITES = 24
ATTEMPT_TIMEOUT_S = 120
SETUP_PHASE_TIMEOUT_S = 600

# §2.2: matched against the failing gate's detail plus log excerpt, bounded.
DETAIL_LIMIT = 4000
UNKNOWN = "unknown"


@dataclass(frozen=True)
class Rule:
    rule_id: str  # "R01" … stable, never reused
    bucket: str
    gates: tuple[str, ...]  # empty means "any gate"
    pattern: str  # Python re, matched against the gate detail/log excerpt
    action: str
    reason: str  # template; may interpolate {gate} {match} {floor} {applied}
    evidence_keys: tuple[str, ...]


@dataclass(frozen=True)
class Classification:
    bucket: str
    rule_id: str  # "" only for UNCLASSIFIED
    reason: str
    action: str
    evidence: dict[str, Any]


_BUDGET_EVIDENCE = (
    "applied_steps",
    "floor_steps",
    "floor_source",
    "multiplier",
    "applied_timeout_s",
    "floor_timeout_s",
)

# §2.2's ten rows, in order. R01–R03 and R06–R09 are signatures; R04/R05/R06 and
# R10 additionally require facts the budget or the detail must carry, checked by
# ``_matches`` so the row stays data.
RULES: tuple[Rule, ...] = (
    Rule(
        rule_id="R01",
        bucket=SETUP_FIXABLE,
        gates=("install",),
        pattern=(
            r"ModuleNotFoundError|No module named|command not found|"
            r"not recognized as an internal|E: Unable to locate package|"
            r"npm ERR!|error: failed to run custom build command"
        ),
        action=OVERLAY_WRITE,
        reason="install_dependency_missing",
        evidence_keys=("gate", "detail", "match"),
    ),
    Rule(
        rule_id="R02",
        bucket=SETUP_FIXABLE,
        gates=("build_reproducible",),
        pattern=(
            r"returned a non-zero code|exec format error|no matching manifest for|"
            r"failed to solve|digest mismatch"
        ),
        action=OVERLAY_WRITE,
        reason="image_build_not_reproducible",
        evidence_keys=("gate", "detail", "match"),
    ),
    Rule(
        rule_id="R03",
        bucket=SETUP_FIXABLE,
        gates=("headless_boot",),
        pattern=(
            r"exec format error|Permission denied|Cannot find module|"
            r"No such file or directory|not found"
        ),
        action=OVERLAY_WRITE,
        reason="headless_entrypoint_unusable",
        evidence_keys=("gate", "detail", "match"),
    ),
    Rule(
        rule_id="R04",
        bucket=SETUP_BUDGET,
        gates=("one_task",),
        pattern=r"artifact[^\n]{0,80}(?:empty|size 0|missing|not produced)|"
        r"exists=False|content_matches=False|was not created|content was .*expected",
        action=RAISE_APPLIED_BUDGET,
        reason="ceiling_below_floor: applied={applied} floor={floor}",
        evidence_keys=("gate", "detail", "match") + _BUDGET_EVIDENCE,
    ),
    Rule(
        rule_id="R05",
        bucket=SETUP_BUDGET,
        gates=("one_task",),
        pattern=r"timed out|timeout",
        action=RAISE_APPLIED_BUDGET,
        reason="timeout_below_floor: applied={applied} floor={floor}",
        evidence_keys=("gate", "detail", "match") + _BUDGET_EVIDENCE,
    ),
    Rule(
        rule_id="R06",
        bucket=MEASUREMENT,
        gates=("one_task",),
        pattern=r"artifact[^\n]{0,80}(?:empty|size 0|missing|not produced)|no artifact|"
        r"exists=False|content_matches=False|was not created|content was .*expected",
        action=NONE,
        reason="smoke_failed_at_or_above_floor",
        evidence_keys=("gate", "detail", "match") + _BUDGET_EVIDENCE,
    ),
    Rule(
        rule_id="R07",
        bucket=INFRA,
        gates=("gateway_transcript",),
        pattern=r"401|403|invalid api key|quota|rate limit|429",
        action=NONE,
        reason="model_endpoint_refused",
        evidence_keys=("gate", "detail", "match", "failure_class"),
    ),
    Rule(
        rule_id="R08",
        bucket=INFRA,
        gates=("gateway_transcript",),
        pattern=(
            r"Connection refused|Could not resolve host|"
            r"Temporary failure in name resolution"
        ),
        action=NONE,
        reason="network_unreachable",
        evidence_keys=("gate", "detail", "match", "failure_class"),
    ),
    Rule(
        rule_id="R09",
        bucket=MEASUREMENT,
        gates=("no_task_mutation",),
        pattern=r"(?s).*",
        action=NONE,
        reason="probe_mutated_its_own_tree",
        evidence_keys=("gate", "detail"),
    ),
    Rule(
        rule_id="R10",
        bucket=STRUCTURAL,
        gates=(),  # any gate
        pattern=(
            r"harness (?:source|tree|prompt)|def run_agent|\bcc_|"
            r"harness source file|edit (?:the )?harness"
        ),
        action=NONE,
        reason="fix_would_edit_harness_source",
        evidence_keys=("gate", "detail", "match"),
    ),
)

_INFRA_FAILURE_CLASS = {"R07": "INFRA_MODEL", "R08": "INFRA_ENV"}


@dataclass(frozen=True)
class RepairDecision:
    """One classification plus the stop point it implies (§3.3)."""

    classification: Classification
    reason_code: str
    stop: bool

    @property
    def status(self) -> str:
        return verdict_status(self.classification.bucket, self.reason_code)

    def as_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.classification.bucket,
            "rule_id": self.classification.rule_id,
            "reason_code": self.reason_code,
            "evidence": dict(self.classification.evidence),
        }


def verdict_status(bucket: str, reason_code: str) -> str:
    """§2.3: ``UNSUPPORTED`` vs ``BLOCKED`` — never interchanged."""
    if bucket in {STRUCTURAL, UNCLASSIFIED}:
        return "UNSUPPORTED"
    if bucket == SETUP_FIXABLE and reason_code == "REPAIR_EXHAUSTED":
        return "UNSUPPORTED"
    return "BLOCKED"


def budget_fields(budget: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalise the six §2.2 budget fields, defaulting to "no sourced floor"."""
    raw: Mapping[str, Any] = {}
    if isinstance(budget, Mapping):
        raw = budget
    elif hasattr(budget, "to_dict"):
        raw = budget.to_dict()  # type: ignore[union-attr]
    fields = {key: raw.get(key) for key in _BUDGET_EVIDENCE}
    fields["floor_source"] = str(fields.get("floor_source") or UNKNOWN)
    for key in ("floor_steps", "applied_steps", "floor_timeout_s", "applied_timeout_s"):
        try:
            fields[key] = int(fields.get(key) or 0)
        except (TypeError, ValueError):
            fields[key] = 0
    try:
        fields["multiplier"] = float(fields.get("multiplier") or 0.0)
    except (TypeError, ValueError):
        fields["multiplier"] = 0.0
    return fields


def has_floor(budget: Mapping[str, Any] | None) -> bool:
    """R04/R05/R06 may only speak when a sourced floor exists (E1c2's rule)."""
    fields = budget_fields(budget)
    return fields["floor_steps"] > 0 and fields["floor_source"] != UNKNOWN


def _budget_predicate(rule_id: str, budget: Mapping[str, Any] | None) -> bool:
    if rule_id not in {"R04", "R05", "R06"}:
        return True
    if not has_floor(budget):
        return False
    fields = budget_fields(budget)
    if rule_id == "R04":
        return fields["floor_steps"] > 0 and fields["applied_steps"] < fields["floor_steps"]
    if rule_id == "R05":
        return (
            fields["floor_timeout_s"] > 0
            and fields["applied_timeout_s"] < fields["floor_timeout_s"]
        )
    if rule_id == "R06":
        steps_ok = fields["applied_steps"] >= fields["floor_steps"]
        timeout_ok = (
            fields["floor_timeout_s"] <= 0
            or fields["applied_timeout_s"] >= fields["floor_timeout_s"]
        )
        return steps_ok and timeout_ok
    return True


def _matches(rule: Rule, gate_name: str, text: str, budget: Mapping[str, Any] | None) -> bool:
    if rule.gates and gate_name not in rule.gates:
        return False
    if re.search(rule.pattern, text, re.IGNORECASE) is None:
        return False
    return _budget_predicate(rule.rule_id, budget)


def _evidence(
    rule: Rule, gate_name: str, text: str, match: str, budget: Mapping[str, Any] | None
) -> dict[str, Any]:
    evidence: dict[str, Any] = {"gate": gate_name, "detail": text}
    if "match" in rule.evidence_keys:
        evidence["match"] = match[:200]
    if rule.rule_id in {"R04", "R05", "R06"}:
        evidence.update(budget_fields(budget))
    if rule.rule_id in _INFRA_FAILURE_CLASS:
        evidence["failure_class"] = _INFRA_FAILURE_CLASS[rule.rule_id]
    missing = [key for key in rule.evidence_keys if key not in evidence]
    if missing:  # pragma: no cover - a rule table bug, not a classification
        raise AssertionError(f"{rule.rule_id} is missing evidence keys {missing}")
    return {key: evidence[key] for key in rule.evidence_keys}


def classify(
    gate_name: str,
    detail: str,
    *,
    budget: Mapping[str, Any] | None,
) -> Classification:
    """First match wins. No match ⇒ ``UNCLASSIFIED`` with no rule id (§2.1)."""
    # The classifier must never see a secret: bound, then redact once, and use
    # the redacted text for both the match and the stored evidence.
    text = redact_secrets(str(detail or "")[:DETAIL_LIMIT])
    gate_name = str(gate_name or "")
    for rule in RULES:
        if not _matches(rule, gate_name, text, budget):
            continue
        match = re.search(rule.pattern, text, re.IGNORECASE)
        matched = match.group(0) if match else ""
        evidence = _evidence(rule, gate_name, text, matched, budget)
        reason = rule.reason.format(
            gate=gate_name,
            match=matched,
            floor=evidence.get("floor_steps", 0),
            applied=evidence.get("applied_steps", 0),
        )
        return Classification(
            bucket=rule.bucket,
            rule_id=rule.rule_id,
            reason=reason,
            action=rule.action,
            evidence=evidence,
        )
    return Classification(
        bucket=UNCLASSIFIED,
        rule_id="",
        reason="unclassified_signature",
        action=NONE,
        evidence={"gate": gate_name, "detail": text},
    )


def classify_failures(
    failures: Iterable[Mapping[str, Any]],
    *,
    budget: Mapping[str, Any] | None,
) -> Classification:
    """Classify the first failing gate that has a rule; else ``UNCLASSIFIED``.

    An unclassified gate must not stop the loop while another failure is
    repairable, but the returned classification is still a table lookup — the
    caller never guesses a bucket for the gate that had no match.
    """
    unknown: Classification | None = None
    for failure in failures or ():
        gate_name = str(failure.get("gate") or failure.get("name") or "")
        detail = str(failure.get("detail") or "")
        log = str(failure.get("log") or "")
        text = "\n".join(part for part in (detail, log) if part)
        classified = classify(gate_name, text, budget=budget)
        if classified.bucket != UNCLASSIFIED:
            return classified
        unknown = unknown or classified
    if unknown is not None:
        return unknown
    return classify("", "", budget=budget)


def decide(
    failures: Iterable[Mapping[str, Any]],
    *,
    budget: Mapping[str, Any] | None,
    attempt: int,
    writes: int = 0,
    elapsed_s: float = 0.0,
    attempt_s: float = 0.0,
    max_attempts: int = MAX_ATTEMPTS,
    max_writes: int = MAX_OVERLAY_WRITES,
    setup_budget_s: float = SETUP_PHASE_TIMEOUT_S,
    attempt_timeout_s: float = ATTEMPT_TIMEOUT_S,
) -> RepairDecision:
    """§3.3's stop point: exactly one of success/stop/exhausted, in order."""
    classified = classify_failures(failures, budget=budget)
    if classified.bucket == UNCLASSIFIED:
        return RepairDecision(classified, "UNCLASSIFIED_SIGNATURE", True)
    if classified.bucket != SETUP_FIXABLE:
        code = {
            SETUP_BUDGET: "SETUP_BUDGET",
            MEASUREMENT: "MEASUREMENT_NOT_SETUP",
            STRUCTURAL: "STRUCTURAL",
            INFRA: "INFRA",
        }.get(classified.bucket, "UNCLASSIFIED_SIGNATURE")
        return RepairDecision(classified, code, True)
    exhausted = (
        attempt + 1 >= max_attempts
        or writes >= max_writes
        or elapsed_s >= setup_budget_s
        or attempt_s >= attempt_timeout_s
    )
    if exhausted:
        return RepairDecision(classified, "REPAIR_EXHAUSTED", True)
    return RepairDecision(classified, "", False)


__all__ = [
    "ATTEMPT_TIMEOUT_S",
    "Classification",
    "DETAIL_LIMIT",
    "INFRA",
    "MAX_ATTEMPTS",
    "MAX_OVERLAY_WRITES",
    "MEASUREMENT",
    "NONE",
    "OVERLAY_WRITE",
    "RAISE_APPLIED_BUDGET",
    "RULES",
    "RepairDecision",
    "Rule",
    "SETUP_BUDGET",
    "SETUP_FIXABLE",
    "SETUP_PHASE_TIMEOUT_S",
    "STRUCTURAL",
    "UNCLASSIFIED",
    "budget_fields",
    "classify",
    "classify_failures",
    "decide",
    "has_floor",
    "verdict_status",
]
