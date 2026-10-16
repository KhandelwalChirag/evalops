"""Price table for cost accounting.

SAMPLE VALUES — edit to match your provider's current pricing. This table is
deliberately a plain dict instead of a service call: accounting must work
offline, and stale prices are a data problem, not a code problem.

Unknown models return `(0.0, False)` — cost is reported as *unknown*, never
silently zero (the report surfaces `unknown_price_calls`).
"""

from __future__ import annotations

# substring match on model id (lowercase); longest match wins.
# values: (input_usd_per_1m, output_usd_per_1m)
_PRICES: dict[str, tuple[float, float]] = {
    # --- sample entries (EDIT ME) ------------------------------------------
    "gpt-5.5-mini": (0.25, 2.0),
    "gpt-5.5": (1.25, 10.0),
    "claude-opus-4.7": (15.0, 75.0),
    "claude-sonnet-4.6": (3.0, 15.0),
    "gemini-3.5-flash": (0.10, 0.40),
    "gemini-3-flash": (0.075, 0.30),
    "deepseek-v4": (0.27, 1.10),
    "kimi-k2.6": (0.6, 2.5),
    "qwen3-coder": (0.3, 1.2),
    "fake-model": (1.0, 2.0),  # used by the offline demo/tests
}


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> tuple[float, bool]:
    """Return (usd, price_known). Unknown models -> (0.0, False)."""
    key = (model or "").lower()
    best: tuple[str, tuple[float, float]] | None = None
    for name, prices in _PRICES.items():
        if name in key:
            if best is None or len(name) > len(best[0]):
                best = (name, prices)
    if best is None:
        return 0.0, False
    in_price, out_price = best[1]
    cost = prompt_tokens / 1_000_000 * in_price + completion_tokens / 1_000_000 * out_price
    return round(cost, 6), True
