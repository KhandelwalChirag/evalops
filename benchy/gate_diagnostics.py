"""Separate a gate failure caused by the manifest from one caused by the box.

The onboarding gates clone the harness and drive it inside a sandbox. Some
failures say nothing at all about the manifest: the sandbox was OOM-killed
(``exit 137``), or the container a later gate expected was already gone
(``No such container``, a Docker daemon that cannot be reached). Recording
those as a manifest rejection is a false claim about the harness, and because
the ``harnesses`` row used to be rewritten in place it also rewrote the status
a past run had been measured under.

This module is deliberately dependency-free: both the store (which appends the
attempt log) and the onboarding service (which decides the record's status)
import it.
"""

from __future__ import annotations

from typing import Any, Mapping

MANIFEST = "manifest"
INFRA = "infra"

# Lower-case substrings. Kept narrow on purpose: a signature loose enough to
# match an honest manifest failure would excuse a real rejection.
INFRA_SIGNATURES: tuple[str, ...] = (
    "exit 137",  # SIGKILL: OOM, or a sandbox reaped mid-gate
    "no such container",  # the probe group was destroyed under the gate
    "cannot connect to the docker daemon",
    "error during connect",
    "is the docker daemon running",
    "/var/run/docker.sock",
)

# Checks whose failure is a consequence of an earlier one, not a statement
# about the manifest: a failed ``install`` skips ``one_task``, and a container
# that never booted cannot produce a gateway transcript.
DEPENDENT_GATES = frozenset({"one_task", "gateway_transcript"})


def is_infra_detail(detail: str) -> bool:
    """True when a check's detail carries an infrastructure signature."""
    text = str(detail or "").lower()
    return any(signature in text for signature in INFRA_SIGNATURES)


def failed_checks(report: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    return [
        dict(check)
        for check in (report or {}).get("checks") or []
        if str(check.get("status") or "") == "fail"
    ]


def classify_gate_report(report: Mapping[str, Any] | None) -> str:
    """``infra`` only when *every* independent failing check died of infra.

    One manifest-shaped failure is enough to call it a manifest failure, and
    evidence that is only consequential (a skipped dependent gate) is not
    enough to excuse a rejection.
    """
    independent = [
        check
        for check in failed_checks(report)
        if str(check.get("id") or check.get("gate_id") or "") not in DEPENDENT_GATES
    ]
    if not independent:
        return MANIFEST
    if all(is_infra_detail(str(check.get("detail") or "")) for check in independent):
        return INFRA
    return MANIFEST
