"""Gateway records: one line per model call, plus aggregation helpers.

The per-trial JSONL file produced here is copied into the evidence bundle as
the transcript record. Cost totals come from the same file — accounting and
evidence are the same artifact, deliberately.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from evalops.gateway.pricing import estimate_cost


@dataclass
class ModelCallRecord:
    ts: float
    run_id: str
    trial_id: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    price_known: bool = True
    status: int = 200
    duration_s: float = 0.0
    path: str = "/v1/chat/completions"
    streamed: bool = False
    error: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


class GatewayRecorder:
    """Appends call records to a JSONL file. Thread-safe enough for one proxy
    thread per trial (the file is appended line-by-line)."""

    def __init__(self, log_path: str | Path):
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._totals: dict[str, float] = {}

    def record(
        self,
        *,
        run_id: str,
        trial_id: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        status: int = 200,
        duration_s: float = 0.0,
        path: str = "/v1/chat/completions",
        streamed: bool = False,
        error: str = "",
    ) -> ModelCallRecord:
        cost, known = estimate_cost(model, prompt_tokens, completion_tokens)
        record = ModelCallRecord(
            ts=time.time(),
            run_id=run_id,
            trial_id=trial_id,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost,
            price_known=known,
            status=status,
            duration_s=duration_s,
            path=path,
            streamed=streamed,
            error=error,
        )
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(record.to_json() + "\n")
        return record


def read_costs(log_path: str | Path) -> dict[str, Any]:
    """Sum costs from a gateway log. Unknown-price calls are counted so the
    report can say so rather than pretending the cost is zero."""
    total = 0.0
    calls = 0
    unknown = 0
    prompt_tokens = 0
    completion_tokens = 0
    path = Path(log_path)
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                data = json.loads(line)
                calls += 1
                total += float(data.get("cost_usd", 0.0))
                prompt_tokens += int(data.get("prompt_tokens", 0))
                completion_tokens += int(data.get("completion_tokens", 0))
                if not data.get("price_known", True):
                    unknown += 1
    return {
        "total_usd": round(total, 6),
        "calls": calls,
        "unknown_price_calls": unknown,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }


def estimate_tokens(text: str) -> int:
    """Rough fallback when a provider omits usage: ~4 chars per token."""
    return max(1, len(text) // 4)
