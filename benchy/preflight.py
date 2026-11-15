"""Cost preflight estimates for a full benchmark or a task subset.

A preflight is explicitly an *estimate*, never a quote. It uses two sources:

1. observed prompt/completion token usage from earlier trials for the same
   model and task (preferred), and
2. the task's configured ``simulate`` token hints (or conservative defaults)
   when no observation exists.

Every scope carries a confidence level and a token/cost range. When a model's
price is unknown the cost is ``None`` and the scope is labelled ``UNKNOWN``:
token counts and token-cap budgeting still work, while the USD cap is reported
as not enforceable for the unpriced calls.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from statistics import median
from typing import Any, Iterable, Mapping, Optional

from benchy.costing import CostStatus, combine_statuses, display_cost
from benchy.domain import BenchmarkVersion, Budget, ModelRef, TaskDef
from benchy.hashing import now

DEFAULT_CALLS = 2
DEFAULT_PROMPT_TOKENS_PER_CALL = 1800
DEFAULT_COMPLETION_TOKENS_PER_CALL = 600
PREFLIGHT_VERSION = 1

_CONFIDENCE_RANGE = {
    "high": (0.85, 1.15),
    "medium": (0.65, 1.5),
    "low": (0.5, 2.0),
}


@dataclass(frozen=True)
class TokenSamples:
    """Observed token usage for one model/task pairing."""

    samples: tuple[tuple[int, int, int], ...]  # (prompt, completion, calls)

    def __len__(self) -> int:
        return len(self.samples)


@dataclass
class ScopeEstimate:
    scope: str
    task_ids: list[str]
    trials: int
    calls: int
    tokens: dict[str, Any]
    cost_status: str
    cost_usd: Optional[float]
    cost_range_usd: Optional[dict[str, float]]
    known_subtotal_usd: Optional[float]
    confidence: str
    basis_counts: dict[str, int]
    models: list[dict[str, Any]]
    budget: dict[str, Any]
    notes: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "is_estimate": True,
            "task_ids": list(self.task_ids),
            "task_count": len(self.task_ids),
            "trials": self.trials,
            "calls": self.calls,
            "tokens": dict(self.tokens),
            "cost_status": self.cost_status,
            "cost_usd": self.cost_usd,
            "display": display_cost(self.cost_usd, self.cost_status),
            "cost_range_usd": dict(self.cost_range_usd) if self.cost_range_usd else None,
            "known_subtotal_usd": self.known_subtotal_usd,
            "confidence": self.confidence,
            "basis_counts": dict(self.basis_counts),
            "models": [dict(item) for item in self.models],
            "budget": dict(self.budget),
            "notes": list(self.notes),
        }


class PreflightService:
    """Estimate token usage and cost without creating or starting a run."""

    def __init__(self, store: Any):
        self.store = store

    # -- observed tokens ---------------------------------------------------

    def _samples(self) -> dict[str, dict[Any, TokenSamples]]:
        by_pair: dict[tuple[str, str], list[tuple[int, int, int]]] = defaultdict(list)
        by_model: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
        by_task: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
        try:
            runs = self.store.list_runs(limit=500)
        except Exception:  # noqa: BLE001 - preflight must work on an empty store
            runs = []
        for run in runs:
            try:
                trials = self.store.list_trials(run.run_id)
            except Exception:  # noqa: BLE001
                continue
            for trial in trials:
                prompt = int(getattr(trial, "prompt_tokens", 0) or 0)
                completion = int(getattr(trial, "completion_tokens", 0) or 0)
                if prompt + completion <= 0:
                    continue
                gateway = (getattr(trial, "verification", None) or {}).get("gateway") or {}
                calls = int(gateway.get("calls") or 0) or 1
                sample = (prompt, completion, max(1, calls))
                by_pair[(trial.model_id, trial.task_id)].append(sample)
                by_model[trial.model_id].append(sample)
                by_task[trial.task_id].append(sample)
        return {
            "pair": {key: TokenSamples(tuple(value)) for key, value in by_pair.items()},
            "model": {key: TokenSamples(tuple(value)) for key, value in by_model.items()},
            "task": {key: TokenSamples(tuple(value)) for key, value in by_task.items()},
        }

    # -- per-task tokens ---------------------------------------------------

    @staticmethod
    def _configured_tokens(task: TaskDef) -> tuple[int, int, int]:
        simulate = dict((task.metadata or {}).get("simulate") or {})
        calls = max(1, int(simulate.get("calls") or DEFAULT_CALLS))
        prompt = int(
            simulate.get("prompt_tokens") or DEFAULT_PROMPT_TOKENS_PER_CALL * calls
        )
        completion = int(
            simulate.get("completion_tokens") or DEFAULT_COMPLETION_TOKENS_PER_CALL * calls
        )
        return max(0, prompt), max(0, completion), calls

    def _task_estimate(
        self,
        *,
        task: TaskDef,
        model: ModelRef,
        samples: Mapping[str, Mapping[Any, TokenSamples]],
    ) -> dict[str, Any]:
        pair = samples["pair"].get((model.model_id, task.task_id))
        if pair and len(pair):
            basis = "observed"
            observed = pair.samples
        else:
            model_samples = samples["model"].get(model.model_id)
            task_samples = samples["task"].get(task.task_id)
            observed = None
            basis = "configured"
            if model_samples and len(model_samples):
                observed = model_samples.samples
                basis = "observed-model"
            elif task_samples and len(task_samples):
                observed = task_samples.samples
                basis = "observed-task"
        if observed:
            prompt = int(median([item[0] for item in observed]))
            completion = int(median([item[1] for item in observed]))
            calls = max(1, int(round(median([item[2] for item in observed]))))
            if len(observed) >= 2:
                prompt_low = min(item[0] for item in observed)
                prompt_high = max(item[0] for item in observed)
                completion_low = min(item[1] for item in observed)
                completion_high = max(item[1] for item in observed)
                range_basis = "observed-min-max"
            else:
                low, high = _CONFIDENCE_RANGE["medium"]
                prompt_low, prompt_high = int(prompt * low), int(prompt * high)
                completion_low = int(completion * low)
                completion_high = int(completion * high)
                range_basis = "single-observation-band"
            sample_count = len(observed)
        else:
            prompt, completion, calls = self._configured_tokens(task)
            low, high = _CONFIDENCE_RANGE["low"]
            prompt_low, prompt_high = int(prompt * low), int(prompt * high)
            completion_low, completion_high = int(completion * low), int(completion * high)
            range_basis = "configured-band"
            sample_count = 0
        return {
            "task_id": task.task_id,
            "basis": basis,
            "samples": sample_count,
            "calls": calls,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "prompt_tokens_range": [prompt_low, prompt_high],
            "completion_tokens_range": [completion_low, completion_high],
            "range_basis": range_basis,
        }

    # -- scopes ------------------------------------------------------------

    def estimate(
        self,
        *,
        benchmark_version: BenchmarkVersion,
        models: list[ModelRef],
        task_ids: list[str],
        trials_per_task: int = 1,
        budget: Optional[Budget] = None,
        scope: str = "subset",
        samples: Optional[Mapping[str, Mapping[Any, TokenSamples]]] = None,
    ) -> ScopeEstimate:
        budget = budget or Budget()
        trials_per_task = max(1, int(trials_per_task or 1))
        by_id = {task.task_id: task for task in benchmark_version.tasks}
        selected = [by_id[task_id] for task_id in task_ids if task_id in by_id]
        samples = samples or self._samples()
        basis_counts: dict[str, int] = defaultdict(int)
        model_rows: list[dict[str, Any]] = []
        total_prompt = total_completion = total_calls = 0
        total_prompt_low = total_prompt_high = 0
        total_completion_low = total_completion_high = 0
        all_pair_observed = True
        any_observation = False
        for model in models:
            prompt_total = completion_total = calls_total = 0
            prompt_low = prompt_high = completion_low = completion_high = 0
            price_status = model.cost_status
            model_cost = 0.0
            model_cost_low = model_cost_high = 0.0
            model_tasks = []
            for task in selected:
                item = self._task_estimate(task=task, model=model, samples=samples)
                basis_counts[item["basis"]] += 1
                if item["basis"] == "observed":
                    any_observation = True
                elif item["basis"].startswith("observed"):
                    any_observation = True
                    all_pair_observed = False
                else:
                    all_pair_observed = False
                prompt_total += item["prompt_tokens"]
                completion_total += item["completion_tokens"]
                calls_total += item["calls"]
                prompt_low += item["prompt_tokens_range"][0]
                prompt_high += item["prompt_tokens_range"][1]
                completion_low += item["completion_tokens_range"][0]
                completion_high += item["completion_tokens_range"][1]
                model_tasks.append(item)
            prompt_total *= trials_per_task
            completion_total *= trials_per_task
            calls_total *= trials_per_task
            prompt_low *= trials_per_task
            prompt_high *= trials_per_task
            completion_low *= trials_per_task
            completion_high *= trials_per_task
            if price_status != CostStatus.UNKNOWN.value:
                model_cost = round(
                    prompt_total / 1_000_000 * model.input_per_1m
                    + completion_total / 1_000_000 * model.output_per_1m,
                    6,
                )
                model_cost_low = round(
                    prompt_low / 1_000_000 * model.input_per_1m
                    + completion_low / 1_000_000 * model.output_per_1m,
                    6,
                )
                model_cost_high = round(
                    prompt_high / 1_000_000 * model.input_per_1m
                    + completion_high / 1_000_000 * model.output_per_1m,
                    6,
                )
            model_rows.append(
                {
                    "model_id": model.model_id,
                    "label": model.label or model.model_id,
                    "provider": model.provider,
                    "pricing_source": model.pricing_source,
                    "price_known": model.price_known,
                    "cost_status": price_status,
                    "input_per_1m": model.input_per_1m,
                    "output_per_1m": model.output_per_1m,
                    "trials": len(selected) * trials_per_task,
                    "calls": calls_total,
                    "prompt_tokens": prompt_total,
                    "completion_tokens": completion_total,
                    "prompt_tokens_range": [prompt_low, prompt_high],
                    "completion_tokens_range": [completion_low, completion_high],
                    "cost_usd": None if price_status == CostStatus.UNKNOWN.value else model_cost,
                    "cost_range_usd": (
                        None
                        if price_status == CostStatus.UNKNOWN.value
                        else {"low": model_cost_low, "high": model_cost_high}
                    ),
                    "display": display_cost(
                        None if price_status == CostStatus.UNKNOWN.value else model_cost,
                        price_status,
                    ),
                    "tasks": model_tasks,
                }
            )
            total_prompt += prompt_total
            total_completion += completion_total
            total_calls += calls_total
            total_prompt_low += prompt_low
            total_prompt_high += prompt_high
            total_completion_low += completion_low
            total_completion_high += completion_high
        statuses = [row["cost_status"] for row in model_rows]
        cost_status = combine_statuses(statuses)
        known_rows = [row for row in model_rows if row["cost_status"] != CostStatus.UNKNOWN.value]
        known_subtotal = (
            round(sum(float(row["cost_usd"] or 0.0) for row in known_rows), 6)
            if known_rows
            else None
        )
        if cost_status == CostStatus.UNKNOWN.value:
            cost_usd = None
            cost_range = None
        else:
            cost_usd = round(sum(float(row["cost_usd"] or 0.0) for row in model_rows), 6)
            cost_range = {
                "low": round(sum(float((row["cost_range_usd"] or {}).get("low") or 0.0) for row in model_rows), 6),
                "high": round(sum(float((row["cost_range_usd"] or {}).get("high") or 0.0) for row in model_rows), 6),
            }
        if all_pair_observed and any_observation:
            confidence = "high"
        elif any_observation:
            confidence = "medium"
        else:
            confidence = "low"
        if not selected:
            confidence = "low"
        tokens = {
            "prompt_tokens": total_prompt,
            "completion_tokens": total_completion,
            "total_tokens": total_prompt + total_completion,
            "prompt_tokens_range": [total_prompt_low, total_prompt_high],
            "completion_tokens_range": [total_completion_low, total_completion_high],
            "total_tokens_range": [
                total_prompt_low + total_completion_low,
                total_prompt_high + total_completion_high,
            ],
            "basis_counts": dict(basis_counts),
        }
        budget_assessment = self._assess_budget(
            budget=budget,
            cost_status=cost_status,
            cost_range=cost_range,
            prompt_tokens=total_prompt,
            completion_tokens=total_completion,
            prompt_tokens_high=total_prompt_high,
            completion_tokens_high=total_completion_high,
        )
        notes = [
            "this is an estimate with a range, not a quote",
            "observed token usage from earlier trials is preferred; configured task hints fill gaps",
        ]
        unknown_models = [row["model_id"] for row in model_rows if row["cost_status"] == CostStatus.UNKNOWN.value]
        if unknown_models:
            notes.append(
                "unknown price for " + ", ".join(unknown_models) + ": USD cost is unknown, "
                "not $0.00; token caps remain the hard budget"
            )
        if cost_status == CostStatus.KNOWN_FREE.value:
            notes.append("every listed model price is explicitly zero (known free)")
        return ScopeEstimate(
            scope=scope,
            task_ids=[task.task_id for task in selected],
            trials=sum(int(row["trials"]) for row in model_rows),
            calls=total_calls,
            tokens=tokens,
            cost_status=cost_status,
            cost_usd=cost_usd,
            cost_range_usd=cost_range,
            known_subtotal_usd=known_subtotal,
            confidence=confidence,
            basis_counts=dict(basis_counts),
            models=model_rows,
            budget=budget_assessment,
            notes=notes,
        )

    @staticmethod
    def _assess_budget(
        *,
        budget: Budget,
        cost_status: str,
        cost_range: Optional[Mapping[str, float]],
        prompt_tokens: int,
        completion_tokens: int,
        prompt_tokens_high: int,
        completion_tokens_high: int,
    ) -> dict[str, Any]:
        unknown = cost_status == CostStatus.UNKNOWN.value
        usd_cap_enforceable = not unknown
        usd_fits = None
        if budget.max_usd is not None and usd_cap_enforceable and cost_range is not None:
            usd_fits = float(cost_range.get("high") or 0.0) <= float(budget.max_usd)
        token_caps_fit = (
            prompt_tokens_high <= int(budget.max_prompt_tokens)
            and completion_tokens_high <= int(budget.max_completion_tokens)
        )
        budget_ok = token_caps_fit and (usd_fits is not False)
        if unknown:
            note = (
                "unknown-price calls cannot be evaluated against the USD cap; "
                "prompt/completion token caps are the hard limit"
            )
        elif budget.max_usd is None:
            note = "no USD cap is configured"
        elif usd_fits:
            note = "the high end of the estimate fits the USD cap"
        else:
            note = "the high end of the estimate exceeds the USD cap"
        if not token_caps_fit:
            note += "; the token estimate exceeds a token cap"
        return {
            "budget_ok": budget_ok,
            "max_usd": budget.max_usd,
            "usd_cap_enforceable": usd_cap_enforceable,
            "usd_fits_high_estimate": usd_fits,
            "token_caps_are_hard_limit": unknown,
            "token_caps_fit": token_caps_fit,
            "max_prompt_tokens": budget.max_prompt_tokens,
            "prompt_tokens": prompt_tokens,
            "prompt_tokens_high": prompt_tokens_high,
            "remaining_prompt_tokens": int(budget.max_prompt_tokens) - prompt_tokens,
            "max_completion_tokens": budget.max_completion_tokens,
            "completion_tokens": completion_tokens,
            "completion_tokens_high": completion_tokens_high,
            "remaining_completion_tokens": int(budget.max_completion_tokens) - completion_tokens,
            "note": note,
        }


def preflight(
    store: Any,
    *,
    benchmark_version: BenchmarkVersion,
    models: list[ModelRef],
    task_ids: Iterable[str] | None = None,
    trials_per_task: int = 1,
    budget: Optional[Budget] = None,
) -> dict[str, Any]:
    """Return a labelled full-vs-subset estimate for a prospective run."""
    service = PreflightService(store)
    samples = service._samples()
    full_ids = [task.task_id for task in benchmark_version.tasks]
    requested = [str(task_id) for task_id in (task_ids or []) if str(task_id).strip()]
    subset_ids = requested or list(full_ids)
    full = service.estimate(
        benchmark_version=benchmark_version,
        models=models,
        task_ids=full_ids,
        trials_per_task=trials_per_task,
        budget=budget,
        scope="full",
        samples=samples,
    )
    subset = service.estimate(
        benchmark_version=benchmark_version,
        models=models,
        task_ids=subset_ids,
        trials_per_task=trials_per_task,
        budget=budget,
        scope="subset",
        samples=samples,
    )
    return {
        "schema_version": PREFLIGHT_VERSION,
        "kind": "estimate",
        "is_estimate": True,
        "generated_at": now(),
        "benchmark_version_id": benchmark_version.benchmark_version_id,
        "benchmark_id": benchmark_version.benchmark_id,
        "version": benchmark_version.version,
        "trials_per_task": max(1, int(trials_per_task or 1)),
        "confidence": subset.confidence,
        "estimate_disclaimer": (
            "Preflight numbers are estimates with ranges and confidence, not a "
            "quote. Observed token usage is used where available; configured "
            "task hints or conservative defaults fill the rest."
        ),
        "range_note": (
            "cost_range_usd and the token ranges are low/high bands; UNKNOWN "
            "means at least one model price is unknown and the USD total cannot "
            "be computed. Unknown is never rendered as $0.00."
        ),
        "full": full.to_dict(),
        "subset": subset.to_dict(),
        "notes": list(dict.fromkeys(full.notes + subset.notes)),
    }
