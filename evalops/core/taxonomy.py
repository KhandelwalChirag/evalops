"""Rules-first failure taxonomy (design doc §3 D9).

Deterministic rules classify the overwhelming majority of failures. An LLM
classifier (not implemented here) is reserved for the ambiguous tail, and its
output would always be a suggestion with evidence — never authoritative.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from evalops.core.models import FailureClass

# scope: one of "env", "agent", "verifier", "gateway"
# (pattern, class, retryable, reason)
_RULES: list[tuple[str, str, FailureClass, bool, str]] = [
    # --- environment provisioning -----------------------------------------
    ("env", r"no space left on device", FailureClass.INFRA_SANDBOX, True, "disk exhausted"),
    ("env", r"out of memory|oom", FailureClass.INFRA_SANDBOX, True, "oom during provisioning"),
    ("env", r"could not resolve host|temporary failure in name resolution", FailureClass.INFRA_ENV, True, "dns failure"),
    ("env", r"network is unreachable|connection refused|connection reset", FailureClass.INFRA_ENV, True, "network failure"),
    ("env", r"permission denied", FailureClass.INFRA_ENV, True, "permission error"),
    ("env", r"command not found", FailureClass.INFRA_ENV, True, "missing executable"),
    ("env", r"unable to locate package|failed to fetch|could not find a version", FailureClass.INFRA_ENV, True, "package resolution failed"),
    ("env", r"read-only file system", FailureClass.INFRA_ENV, True, "read-only fs"),
    # --- agent / harness ----------------------------------------------------
    ("agent", r"rate limit|too many requests|\b429\b", FailureClass.INFRA_MODEL, True, "model rate limited"),
    ("agent", r"\b50[0-9]\b|service unavailable|internal server error|bad gateway", FailureClass.INFRA_MODEL, True, "model provider error"),
    ("agent", r"connection refused|connection reset|could not resolve host", FailureClass.INFRA_MODEL, True, "endpoint unreachable"),
    # --- verifier -----------------------------------------------------------
    # Order matters. A test that fails inside its own body is a MODEL failure,
    # even when the failure looks like missing infrastructure ("[Errno 2] No
    # such file or directory: 'solution.txt'" was once classified as a
    # retryable verifier fault — which turns a real loss into an exclusion).
    ("verifier", r"error collecting|errors? during collection|=+ ERRORS =+", FailureClass.VERIFIER, True, "verifier could not collect"),
    ("verifier", r"\bFAILED\b|=+ FAILURES =+|\b\d+ failed\b", FailureClass.MODEL_FAIL, False, "tests ran and failed"),
    ("verifier", r"importerror|cannot import|modulenotfounderror|syntaxerror", FailureClass.VERIFIER, True, "verifier could not collect/import"),
    ("verifier", r"no tests ran|collected 0 items", FailureClass.VERIFIER, True, "verifier ran no tests"),
    ("verifier", r"\[errno 2\]", FailureClass.MODEL_FAIL, False, "test failed on a missing file"),
    ("verifier", r"no such file or directory", FailureClass.VERIFIER, True, "verifier path missing"),
    # --- gateway ------------------------------------------------------------
    ("gateway", r"rate limit|too many requests|\b429\b", FailureClass.INFRA_MODEL, True, "model rate limited"),
    ("gateway", r"\b50[0-9]\b|service unavailable", FailureClass.INFRA_MODEL, True, "model provider error"),
]

_COMPILED = [
    (scope, re.compile(pattern, re.IGNORECASE), fc, retryable, reason)
    for scope, pattern, fc, retryable, reason in _RULES
]


@dataclass
class Classification:
    failure_class: FailureClass
    retryable: bool
    reason: str


def classify(
    scope: str,
    output: str = "",
    *,
    exit_code: int = 0,
    timed_out: bool = False,
    produced_patch: bool = True,
) -> Classification:
    """Classify a failure within a given scope.

    Scopes: "env", "agent", "verifier", "gateway".
    """
    if scope not in {"env", "agent", "verifier", "gateway"}:
        raise ValueError(f"unknown scope: {scope}")

    if scope in {"agent", "env"} and timed_out:
        if scope == "env":
            return Classification(FailureClass.INFRA_ENV, True, "provisioning timed out")
        return Classification(FailureClass.HARNESS_CRASH, True, "agent timed out")

    text = output or ""
    for rule_scope, pattern, fc, retryable, reason in _COMPILED:
        if rule_scope == scope and pattern.search(text):
            return Classification(fc, retryable, reason)

    # Structural defaults.
    if scope == "env":
        return Classification(FailureClass.INFRA_ENV, True, "environment provisioning failed")
    if scope == "gateway":
        return Classification(FailureClass.INFRA_MODEL, True, "gateway failure")
    if scope == "agent":
        if exit_code != 0 and not produced_patch:
            return Classification(FailureClass.HARNESS_CRASH, True, "harness exited without producing a patch")
        return Classification(FailureClass.NONE, False, "agent completed")
    # verifier: tests actually ran and failed -> that is a real result.
    return Classification(FailureClass.MODEL_FAIL, False, "tests failed")
