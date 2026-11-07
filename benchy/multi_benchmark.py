"""Multi-benchmark / multi-arm composition helper (UI builder seam).

The web UI composes a multi-benchmark run from the arrays already
exposed by ``POST /api/v1/runs`` (``arms`` + ``task_ids``). This module
is the trivial server-side equivalent: build the ``arms`` payload for a
run that spans several benchmark versions and model refs, with the same
validation the API applies. No ``web/`` changes are needed — the UI can
call the API with the arms list produced here.
"""

from __future__ import annotations

from typing import Any, Mapping

from benchy.errors import ValidationError


def build_arms(
    arm_specs: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalise ``[{benchmark_version_id, model_ids|model_id}]`` into API arms.

    Each entry becomes ``{benchmark_version_id, model_ids}`` with
    de-duplicated model refs. Empty specs and unknown keys fail loudly
    (mirrors the API's strict request models) rather than being dropped.
    """
    if not arm_specs:
        raise ValidationError("multi-benchmark run requires at least one arm")
    arms: list[dict[str, Any]] = []
    for spec in arm_specs:
        if not isinstance(spec, Mapping):
            raise ValidationError("arm spec must be an object")
        unknown = set(spec) - {"benchmark_version_id", "model_ids", "model_id"}
        if unknown:
            raise ValidationError(f"unknown arm field(s): {sorted(unknown)}")
        bmv = str(spec.get("benchmark_version_id") or "").strip()
        if not bmv:
            raise ValidationError("arm.benchmark_version_id is required")
        model_ids = [str(m).strip() for m in (spec.get("model_ids") or []) if str(m).strip()]
        single = str(spec.get("model_id") or "").strip()
        if single and single not in model_ids:
            model_ids.append(single)
        model_ids = list(dict.fromkeys(model_ids))  # de-duplicate, keep order
        if not model_ids:
            raise ValidationError("arm requires model_ids or model_id")
        arms.append({"benchmark_version_id": bmv, "model_ids": model_ids})
    return arms


def build_multi_benchmark_run_payload(
    *,
    harness_manifest_id: str,
    first_benchmark_version_id: str,
    arm_specs: list[Mapping[str, Any]],
    task_ids: list[str],
    trials_per_task: int = 1,
    budget: Mapping[str, Any] | None = None,
    concurrency: Mapping[str, Any] | None = None,
    retries: Mapping[str, Any] | None = None,
    verification: Mapping[str, Any] | None = None,
    baseline_run_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the complete ``POST /api/v1/runs`` body for a multi-benchmark run.

    ``first_benchmark_version_id`` is the run-level primary; ``arm_specs``
    may include it (it becomes the first arm). Task ids are the union the
    planner applies per arm's benchmark version — the planner rejects
    unknown task ids for a given arm, so callers should pass tasks valid
    for every arm or split the run. Prefer one benchmark per run when
    task sets differ.
    """
    arms = build_arms(arm_specs)
    if not harness_manifest_id:
        raise ValidationError("harness_manifest_id is required")
    if not task_ids:
        raise ValidationError("task_ids: at least one task is required")
    if first_benchmark_version_id not in {a["benchmark_version_id"] for a in arms}:
        # The API requires the top-level id to be a real version; keep it
        # explicit rather than silently replacing it with arms[0].
        raise ValidationError("first_benchmark_version_id must match one of the arms")
    payload: dict[str, Any] = {
        "harness_manifest_id": harness_manifest_id,
        "benchmark_version_id": first_benchmark_version_id,
        "arms": arms,
        "task_ids": sorted({str(t).strip() for t in task_ids if str(t).strip()}),
        "trials_per_task": int(trials_per_task),
    }
    for key, value in {
        "budget": budget, "concurrency": concurrency, "retries": retries,
        "verification": verification, "metadata": metadata,
    }.items():
        if value:
            payload[key] = dict(value)
    if baseline_run_id:
        payload["baseline_run_id"] = baseline_run_id
    return payload


__all__ = ["build_arms", "build_multi_benchmark_run_payload"]
