"""Typed errors that map to RFC 7807 problem responses at the API boundary."""

from __future__ import annotations


class BenchyError(Exception):
    status = 400
    code = "BENCHY_ERROR"
    title = "Request failed"

    def __init__(self, detail: str = "", *, fields: dict[str, str] | None = None):
        super().__init__(detail or self.title)
        self.detail = detail or self.title
        self.fields = fields or {}


class ValidationError(BenchyError):
    status = 422
    code = "VALIDATION_FAILED"
    title = "Validation failed"


class NotFound(BenchyError):
    status = 404
    code = "NOT_FOUND"
    title = "Not found"


class Conflict(BenchyError):
    status = 409
    code = "CONFLICT"
    title = "Conflict"


class HandoffBlocked(Conflict):
    """A refused handoff that carries a structured BLOCKED/UNSUPPORTED verdict.

    Stays a ``Conflict`` so every existing ``except Conflict`` caller and the
    409 problem+json contract keep working; the verdict rides alongside.
    """

    status = 409
    code = "HANDOFF_BLOCKED"
    title = "Handoff blocked"

    def __init__(self, verdict: dict, *, detail: str = ""):
        verdict = dict(verdict or {})
        super().__init__(detail or str(verdict.get("diagnosis") or self.title))
        self.verdict = verdict
        if self.verdict.get("status") == "UNSUPPORTED":
            self.code = "HANDOFF_UNSUPPORTED"
            self.title = "Handoff unsupported"


class PolicyError(BenchyError):
    status = 403
    code = "POLICY_BLOCKED"
    title = "Blocked by policy"


class CsrfError(BenchyError):
    """Unsafe cross-site or cookie request without a valid CSRF token."""

    status = 403
    code = "CSRF_BLOCKED"
    title = "Request blocked by CSRF policy"


class RateLimited(BenchyError):
    """The per-client API token bucket is empty."""

    status = 429
    code = "RATE_LIMITED"
    title = "Too many requests"


class IllegalTransition(BenchyError):
    status = 409
    code = "ILLEGAL_TRANSITION"
    title = "Illegal state transition"


class CapacityImpossible(BenchyError):
    status = 422
    code = "CAPACITY_IMPOSSIBLE"
    title = "Requirements cannot be placed"


class HealthBlocked(BenchyError):
    """Every selected task is excluded by its health gate, not by capacity."""

    status = 422
    code = "HEALTH_BLOCKED"
    title = "No healthy tasks"


class PreflightFailed(BenchyError):
    """The selected model cannot answer; a full run must not start."""

    status = 422
    code = "MODEL_PREFLIGHT_FAILED"
    title = "Model preflight failed"


class CheckpointRejected(BenchyError):
    status = 409
    code = "CHECKPOINT_REJECTED"
    title = "Checkpoint rejected"


class SecretError(BenchyError):
    status = 400
    code = "SECRET_ERROR"
    title = "Secret reference error"


class BudgetExhausted(BenchyError):
    status = 409
    code = "BUDGET_EXHAUSTED"
    title = "Budget exhausted"
