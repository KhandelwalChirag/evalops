"""Explicit cost truth for priced, known-free, and unknown model calls.

The old contract had a single ``price_known`` boolean. That is not enough to
tell a genuinely free model (``$0.00`` is the true price) from a model whose
price we do not know (``$0.00`` would be a lie). Every cost surface therefore
carries one of three statuses:

``KNOWN``
    Every priced call used an explicitly known non-zero price table entry.
``KNOWN_FREE``
    The provider explicitly declared the price as zero (for example a free
    tier or a local model). ``$0.00`` is the true cost.
``UNKNOWN``
    At least one call has no known price. The observed USD amount is a lower
    bound, never the true total, and must be rendered as ``unknown``.

Unknown prices never stop token accounting or budget enforcement: prompt and
completion token caps are the hard limit when a USD cap cannot be evaluated.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Mapping, Optional

UNKNOWN = "UNKNOWN"


class CostStatus(str, Enum):
    """The only valid cost-truth states."""

    KNOWN = "KNOWN"
    KNOWN_FREE = "KNOWN_FREE"
    UNKNOWN = "UNKNOWN"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value


VALID_STATUSES = frozenset(status.value for status in CostStatus)


def normalize_status(value: Any, *, default: str = CostStatus.UNKNOWN.value) -> str:
    """Coerce a value to a valid status without silently upgrading truth."""
    text = str(value or "").strip().upper()
    return text if text in VALID_STATUSES else default


def price_status(
    price_known: bool,
    input_per_1m: Optional[float] = None,
    output_per_1m: Optional[float] = None,
    *,
    free: bool = False,
    pricing: Optional[Mapping[str, Any]] = None,
) -> str:
    """Return the price status for a frozen model reference.

    ``free=True`` is the only way to claim a zero price without explicit zero
    rates. A missing price table entry is *unknown*, never free. A partially
    specified price table (known input, missing output) is also unknown: the
    output half would otherwise be silently costed at zero.
    """
    if free is True:
        return CostStatus.KNOWN_FREE.value
    if not price_known:
        return CostStatus.UNKNOWN.value
    if input_per_1m is None:
        return CostStatus.UNKNOWN.value
    if output_per_1m is None:
        return CostStatus.UNKNOWN.value
    try:
        input_rate = float(input_per_1m)
        output_rate = float(output_per_1m)
    except (TypeError, ValueError):
        return CostStatus.UNKNOWN.value
    if input_rate < 0 or output_rate < 0:
        return CostStatus.UNKNOWN.value
    if input_rate == 0.0 and output_rate == 0.0:
        return CostStatus.KNOWN_FREE.value
    return CostStatus.KNOWN.value


def pricing_status(pricing: Optional[Mapping[str, Any]]) -> str:
    """Classify a merged endpoint/model ``pricing`` mapping.

    Only an explicit declaration can produce a known price:

    * ``{"free": true}`` -> ``KNOWN_FREE``
    * ``{"known": true, "input_per_1m": ..., "output_per_1m": ...}``
    * everything else, including ``{}``, -> ``UNKNOWN``
    """
    if not isinstance(pricing, Mapping):
        return CostStatus.UNKNOWN.value
    if pricing.get("free") is True:
        return CostStatus.KNOWN_FREE.value
    known = bool(pricing.get("known", False))
    return price_status(
        known,
        pricing.get("input_per_1m"),
        pricing.get("output_per_1m"),
    )


def resolve_pricing(
    pricing: Optional[Mapping[str, Any]],
) -> tuple[bool, float, float, str]:
    """Return ``(price_known, input_per_1m, output_per_1m, status)``.

    An explicit free declaration is stored as known-zero rates. A missing
    table entry stays unknown and its rates are reported as zero *placeholders*
    only; ``price_known=False`` prevents them from being used for accounting.
    """
    if not isinstance(pricing, Mapping):
        return False, 0.0, 0.0, CostStatus.UNKNOWN.value
    if pricing.get("free") is True:
        return True, 0.0, 0.0, CostStatus.KNOWN_FREE.value
    status = pricing_status(pricing)
    try:
        input_rate = float(pricing.get("input_per_1m") or 0.0)
    except (TypeError, ValueError):
        input_rate = 0.0
    try:
        output_rate = float(pricing.get("output_per_1m") or 0.0)
    except (TypeError, ValueError):
        output_rate = 0.0
    return status != CostStatus.UNKNOWN.value, input_rate, output_rate, status


def observed_cost_status(
    *,
    calls: int,
    unknown_price_calls: int,
    cost_usd: float,
    fallback: str = CostStatus.UNKNOWN.value,
    unknown_usage_calls: int = 0,
) -> str:
    """Classify an observed call ledger (trial, run, or gateway log).

    ``fallback`` is used when there were no calls at all: the run has no
    observed spend, so the model's price status is the honest answer.
    ``unknown_usage_calls`` counts calls whose token usage the upstream never
    reported. Their cost cannot be derived from the price, so the total is a
    lower bound even when every price is known: ``UNKNOWN``, never ``$0.00``.
    """
    if int(unknown_price_calls or 0) > 0:
        return CostStatus.UNKNOWN.value
    if int(unknown_usage_calls or 0) > 0:
        return CostStatus.UNKNOWN.value
    if int(calls or 0) <= 0:
        return normalize_status(fallback)
    if float(cost_usd or 0.0) == 0.0:
        # Zero observed cost is only "known free" when the price itself was
        # explicitly declared zero. A priced model can legitimately spend
        # $0.00 on an empty call; that is still a known price.
        return (
            CostStatus.KNOWN_FREE.value
            if normalize_status(fallback) == CostStatus.KNOWN_FREE.value
            else CostStatus.KNOWN.value
        )
    return CostStatus.KNOWN.value


def display_cost(cost_usd: Optional[float], status: str, *, digits: int = 4) -> str:
    """Render a cost with its truth status; unknown is never ``$0.00``."""
    status = normalize_status(status)
    if status == CostStatus.UNKNOWN.value:
        return "unknown"
    if cost_usd is None:
        return CostStatus.KNOWN_FREE.value.lower() if status == CostStatus.KNOWN_FREE.value else "unknown"
    value = float(cost_usd)
    if status == CostStatus.KNOWN_FREE.value:
        return f"$0.00 (known free)" if value == 0.0 else f"${value:.{digits}f}"
    return f"${value:.{digits}f}"


def status_label(status: str) -> str:
    return {
        CostStatus.KNOWN.value: "known",
        CostStatus.KNOWN_FREE.value: "known free",
        CostStatus.UNKNOWN.value: "unknown",
    }.get(normalize_status(status), "unknown")


def combine_statuses(statuses: list[str]) -> str:
    """Combine several statuses without over-claiming precision."""
    normalized = [normalize_status(item) for item in statuses]
    if not normalized:
        return CostStatus.UNKNOWN.value
    if CostStatus.UNKNOWN.value in normalized:
        return CostStatus.UNKNOWN.value
    if all(item == CostStatus.KNOWN_FREE.value for item in normalized):
        return CostStatus.KNOWN_FREE.value
    return CostStatus.KNOWN.value
