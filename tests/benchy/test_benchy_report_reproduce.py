"""The run report's Reproduce line must be a command that can actually replay.

``benchy run start`` requires ``--model`` (and ``--trials`` changes the
denominator), so a reproduce line without them is not a reproduction recipe.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from benchy.domain import Arm, HarnessRecord, ModelEndpoint, ModelInfo, ModelRef, Run, RunSpec
from benchy.hashing import sha256_json
from benchy.report import build_summary, render_markdown, reproduce_command
from benchy.states import RunStatus
from evalops.report.compare import compare_runs


def _run(*, trials: int = 3, models: tuple[str, ...] = ("model-a", "model-b")) -> Run:
    spec = RunSpec(
        project_id="proj_test",
        harness_manifest_id="harn_test",
        arms=[
            Arm(
                benchmark_version_id="bmkv_test",
                model=ModelRef(
                    endpoint_id=f"mep_{index}",
                    model_id=model_id,
                    api_key_ref="env://NIM_API_KEY",
                ),
            )
            for index, model_id in enumerate(models)
        ],
        task_ids=["task-a", "task-b"],
        trials_per_task=trials,
    )
    return Run(
        run_id="run_test",
        project_id="proj_test",
        status=RunStatus.RUNNING,
        spec=spec,
    )


def test_reproduce_command_names_every_model_and_the_trial_count() -> None:
    command = reproduce_command(_run(trials=3))

    assert command.startswith("benchy run start --harness harn_test")
    # Each model is qualified with the endpoint the arm was resolved on.
    assert "--model mep_0::model-a,mep_1::model-b" in command
    assert "--trials 3" in command
    assert "--tasks task-a,task-b" in command
    # Endpoint credential references never leak into a shareable report line.
    assert "NIM_API_KEY" not in command
    assert "env://" not in command


def test_reproduce_command_dedupes_identical_endpoint_model_pairs() -> None:
    run = _run(models=("model-a", "model-b"))
    # Two arms on the same endpoint and model are one ``--model`` entry.
    run.spec.arms.append(
        Arm(
            benchmark_version_id="bmkv_test",
            model=ModelRef(endpoint_id="mep_0", model_id="model-a"),
        )
    )

    assert "--model mep_0::model-a,mep_1::model-b " in reproduce_command(run)


def test_reproduce_command_qualifies_each_model_with_its_recorded_endpoint(
    context, run_factory
) -> None:
    # Two endpoints offer the same model id at different base URLs and prices.
    # A bare model ref resolves against the oldest one, so only the qualified
    # ref can replay the second arm on the endpoint recorded in its evidence.
    older = ModelEndpoint(
        endpoint_id="mep_dup_older",
        project_id=context.project.project_id,
        provider="provider-a",
        base_url="https://a.provider.test/v1",
        api_key_ref="env://A_KEY",
        label="older duplicate",
        models=[ModelInfo(model_id="vendor/dupe", label="dupe")],
        pricing={"known": True, "input_per_1m": 1.0, "output_per_1m": 2.0, "source": "manual"},
        created_at=1000.0,
    )
    newer = ModelEndpoint(
        endpoint_id="mep_dup_newer",
        project_id=context.project.project_id,
        provider="provider-b",
        base_url="https://b.provider.test/v1",
        api_key_ref="env://B_KEY",
        label="newer duplicate",
        models=[ModelInfo(model_id="vendor/dupe", label="dupe")],
        pricing={"known": True, "input_per_1m": 3.0, "output_per_1m": 4.0, "source": "manual"},
        created_at=2000.0,
    )
    # Saved newest-first so ordering cannot come from insertion order.
    for endpoint in (newer, older):
        context.store.save_endpoint(endpoint)

    run = run_factory(
        models=["mep_dup_older::vendor/dupe", "mep_dup_newer::vendor/dupe"],
        start=False,
    )
    stored = context.store.get_run(run.run_id)
    assert [arm.model.endpoint_id for arm in stored.spec.arms] == [
        "mep_dup_older",
        "mep_dup_newer",
    ]

    command = reproduce_command(stored)
    refs = command.split("--model ", 1)[1].split(" ")[0].split(",")
    assert refs == ["mep_dup_older::vendor/dupe", "mep_dup_newer::vendor/dupe"]

    for arm in stored.spec.arms:
        ref = f"{arm.model.endpoint_id}::{arm.model.model_id}"
        resolved = context.store.resolve_model(ref, context.project.project_id)
        assert resolved.endpoint_id == arm.model.endpoint_id
        assert resolved.base_url == arm.model.base_url
        assert resolved.input_per_1m == arm.model.input_per_1m

    # The hazard the qualification removes: the bare id lands on the oldest
    # endpoint, which is not where the second arm ran.
    bare = context.store.resolve_model("vendor/dupe", context.project.project_id)
    assert bare.endpoint_id == "mep_dup_older"
    assert stored.spec.arms[1].model.base_url == "https://b.provider.test/v1"
    # Endpoint ids may appear; endpoint credentials may not.
    assert "env://" not in command
    assert "A_KEY" not in command
    assert "B_KEY" not in command


def test_reproduce_command_is_stable_for_a_stored_run() -> None:
    run = _run()

    assert reproduce_command(run) == reproduce_command(run)


def test_bundle_report_and_reproduce_txt_carry_the_full_invocation(context, run_factory):
    run = run_factory(tasks=["write-greeting"])
    context.worker.drain(timeout_s=60)
    final = context.store.get_run(run.run_id)
    expected = reproduce_command(final)
    arm = final.spec.arms[0]
    assert f"--model {arm.model.endpoint_id}::{arm.model.model_id}" in expected
    assert "--trials 1" in expected

    bundle = Path(final.recovery["bundle"]["path"])
    assert expected in (bundle / "report.md").read_text(encoding="utf-8")
    assert expected in (bundle / "reproduce.txt").read_text(encoding="utf-8")

    # Regenerating the report from the stored run yields the same command.
    summary = build_summary(context.store, context.settings, final)
    markdown = render_markdown(summary, final)
    assert expected in markdown
    assert reproduce_command(final) == expected


def test_report_carries_comparability_key(context, frozen_harness, run_factory):
    """Every run records the frozen capability config and a key over it.

    Two runs of the same spec are comparable; a run on a different step ceiling
    is not. The key is what compare.py uses to refuse a scored delta across
    ceilings.
    """
    run = run_factory(tasks=["write-greeting"], start=False)
    stored = context.store.get_run(run.run_id)

    summary = build_summary(context.store, context.settings, stored)
    sealed = summary["run"]
    assert sealed["capabilities"]["max_steps"] == 40
    assert sealed["capabilities"]["timeout_s"] == 900
    assert sealed["capabilities"]["temperature"] == 0.0
    assert sealed["capabilities"]["tool_allowlist"] == []
    assert sealed["capabilities_digest"]
    assert sealed["manifest_content_hash"] == frozen_harness.content_hash
    assert sealed["comparability_key"]
    # report.json carries the same key where a compare tool reads its config.
    assert summary["config"]["comparability_key"] == sealed["comparability_key"]

    # Stable for the same sealed spec.
    again = build_summary(context.store, context.settings, stored)["run"]
    assert again["comparability_key"] == sealed["comparability_key"]

    # A lower step ceiling is a different frozen manifest, so a different key.
    tight_manifest = json.loads(json.dumps(frozen_harness.manifest))
    tight_manifest["capabilities"]["max_steps"] = 12
    tight = context.store.save_harness(
        replace(
            frozen_harness,
            manifest_id=f"harn_tight_{tight_manifest['capabilities']['max_steps']}",
            content_hash=sha256_json(tight_manifest),
            manifest=tight_manifest,
        )
    )
    spec = replace(stored.spec, harness_manifest_id=tight.manifest_id, spec_hash="").seal()
    tight_summary = build_summary(
        context.store, context.settings, replace(stored, spec=spec)
    )
    assert tight_summary["run"]["capabilities"]["max_steps"] == 12
    assert tight_summary["run"]["comparability_key"] != sealed["comparability_key"]


def _bundle(context, run_id: str) -> Path:
    """The run directory `evalops compare` reads: bundle/report.json."""
    return Path(context.store.get_run(run_id).recovery["bundle"]["path"])


def _tight_harness(context, frozen_harness: HarnessRecord, max_steps: int) -> HarnessRecord:
    manifest = json.loads(json.dumps(frozen_harness.manifest))
    manifest["capabilities"]["max_steps"] = max_steps
    return context.store.save_harness(
        replace(
            frozen_harness,
            manifest_id=f"harn_cmp_steps_{max_steps}",
            content_hash=sha256_json(manifest),
            manifest=manifest,
        )
    )


def test_cross_model_runs_with_identical_capabilities_are_comparable(context, run_factory):
    """Two real runs, same frozen ceilings, different model arm: a scored delta.

    The comparability key must bind the capability config, never the model arm.
    The arm is part of the sealed spec hash, so a key over spec_hash made every
    cross-model comparison — the reason `evalops compare` exists — refuse as
    "different frozen capability config" while no capability differed.
    """
    left = run_factory(models=["fixture-model"], tasks=["write-greeting"])
    context.worker.drain(timeout_s=60)
    right = run_factory(models=["mystery-model"], tasks=["write-greeting"])
    context.worker.drain(timeout_s=60)

    comparison = compare_runs(_bundle(context, left.run_id), _bundle(context, right.run_id))

    assert comparison.a.model == "fixture-model"
    assert comparison.b.model == "mystery-model"
    assert comparison.a.capabilities == comparison.b.capabilities
    assert comparison.comparable is True, comparison.not_comparable_reason
    assert comparison.not_comparable_reason == ""
    # A complete recording makes no assumption, so it carries no caveat.
    assert comparison.warning == ""
    assert [row.task_id for row in comparison.paired]


def test_a_lower_frozen_step_ceiling_is_still_not_comparable(context, frozen_harness, run_factory):
    """The other direction: a real ceiling change must still refuse the delta."""
    left = run_factory(models=["fixture-model"], tasks=["write-greeting"])
    context.worker.drain(timeout_s=60)
    right = run_factory(
        models=["fixture-model"],
        tasks=["write-greeting"],
        harness=_tight_harness(context, frozen_harness, 12),
    )
    context.worker.drain(timeout_s=60)

    comparison = compare_runs(_bundle(context, left.run_id), _bundle(context, right.run_id))

    assert comparison.comparable is False
    assert "max_steps" in comparison.not_comparable_reason
    assert "timeout" not in comparison.not_comparable_reason

