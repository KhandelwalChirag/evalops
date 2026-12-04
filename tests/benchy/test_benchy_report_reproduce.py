"""The run report's Reproduce line must be a command that can actually replay.

``benchy run start`` requires ``--model`` (and ``--trials`` changes the
denominator), so a reproduce line without them is not a reproduction recipe.
"""

from __future__ import annotations

from pathlib import Path

from benchy.domain import Arm, ModelRef, Run, RunSpec
from benchy.report import build_summary, render_markdown, reproduce_command
from benchy.states import RunStatus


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
    assert "--model model-a,model-b" in command
    assert "--trials 3" in command
    assert "--tasks task-a,task-b" in command
    # Endpoint credential references never leak into a shareable report line.
    assert "NIM_API_KEY" not in command
    assert "env://" not in command


def test_reproduce_command_is_stable_for_a_stored_run() -> None:
    run = _run()

    assert reproduce_command(run) == reproduce_command(run)


def test_bundle_report_and_reproduce_txt_carry_the_full_invocation(context, run_factory):
    run = run_factory(tasks=["write-greeting"])
    context.worker.drain(timeout_s=60)
    final = context.store.get_run(run.run_id)
    expected = reproduce_command(final)
    assert "--model fixture-model" in expected
    assert "--trials 1" in expected

    bundle = Path(final.recovery["bundle"]["path"])
    assert expected in (bundle / "report.md").read_text(encoding="utf-8")
    assert expected in (bundle / "reproduce.txt").read_text(encoding="utf-8")

    # Regenerating the report from the stored run yields the same command.
    summary = build_summary(context.store, context.settings, final)
    markdown = render_markdown(summary, final)
    assert expected in markdown
    assert reproduce_command(final) == expected
