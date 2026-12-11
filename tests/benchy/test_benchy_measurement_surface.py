"""Fixture runs must be visibly non-measurements, and nothing may pre-select them.

Card t_f93c3d33. ``ops/NORTH_STAR.md:134`` excludes fixture runs by definition
and the CLI refuses to default to the fixture arm (``benchy/handoff.py:118``),
but the report and the console still presented a fixture run as a measurement:
``report.json``/``report.md`` carried no marker at all, and ``app.js`` selected
the fixture arm for the handoff plan and ticked its checkbox unconditionally.

The marker is derived from the *recorded arm provider* (a fixture arm is one
whose endpoint is ``mep_benchy_fake`` / ``fake://benchy`` / provider
``benchy-fake``), never from a task label, a card, or the run id, so a renamed
task cannot relabel a measurement. Explicit run-metadata stamps (``kind:
planted`` / ``kind: demo``) win over the provider because a planted probe is not
a measurement even when its arms are real model ids.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from benchy.api import _run_public
from benchy.domain import Arm, ModelRef, Run, RunSpec
from benchy.report import build_summary, render_markdown
from benchy.states import RunStatus

WEB = Path(__file__).resolve().parents[2] / "benchy" / "web"
APP_JS = (WEB / "assets" / "app.js").read_text(encoding="utf-8")


def _fixture_model() -> ModelRef:
    return ModelRef(
        endpoint_id="mep_benchy_fake",
        model_id="fixture-model",
        provider="benchy-fake",
        base_url="fake://benchy",
        label="fixture model",
    )


def _real_model() -> ModelRef:
    return ModelRef(
        endpoint_id="mep_nim",
        model_id="nvidia/nemotron",
        provider="nvidia-nim",
        base_url="https://integrate.api.nvidia.com/v1",
        price_known=True,
        input_per_1m=0.1,
        output_per_1m=0.3,
        pricing_source="gateway",
    )


def _run(
    *models: ModelRef,
    metadata: dict | None = None,
    run_id: str = "run_test0001",
) -> Run:
    spec = RunSpec(
        project_id="proj_test",
        harness_manifest_id="harn_test",
        arms=[
            Arm(benchmark_version_id="bmkv_test", model=model) for model in models
        ],
        task_ids=["task-a"],
        trials_per_task=1,
        metadata=dict(metadata or {}),
    )
    return Run(
        run_id=run_id,
        project_id="proj_test",
        status=RunStatus.COMPLETED,
        spec=spec,
    )


def _summary(context, run: Run) -> dict:
    return build_summary(context.store, context.settings, run)


def _header(summary: dict, run: Run) -> str:
    markdown = render_markdown(summary, run)
    # Everything before the first "## " section: title, status, provenance,
    # harness/benchmark/runtime/spec-hash lines.
    return markdown.split("\n## ", 1)[0]


# --------------------------------------------------------------------------
# report.json / report.md
# --------------------------------------------------------------------------


def test_fixture_arm_run_is_not_a_measurement(context):
    run = _run(_fixture_model())
    summary = _summary(context, run)

    assert summary["run"]["measurement"] is False
    assert summary["run"]["provenance"]["kind"] == "fixture"


def test_real_model_arm_run_is_a_measurement(context):
    run = _run(_real_model())
    summary = _summary(context, run)

    assert summary["run"]["measurement"] is True
    assert summary["run"]["provenance"]["kind"] == "model"


def test_fixture_report_header_carries_the_non_measurement_marker(context):
    run = _run(_fixture_model())
    header = _header(_summary(context, run), run)

    assert "**Measurement:** no" in header
    assert "fixture" in header.lower()


def test_real_model_report_header_does_not_claim_a_fixture(context):
    run = _run(_real_model())
    header = _header(_summary(context, run), run)

    assert "**Measurement:** yes" in header
    assert "fixture" not in header.lower()


def test_provenance_comes_from_the_recorded_arm_not_a_label_or_run_id(context):
    # A real arm stays a measurement whatever the label, task, or run id says.
    labelled = _run(
        _real_model(),
        metadata={"label": "fixture demo", "task_label": "fixture"},
        run_id="run_fixture_0001",
    )
    assert _summary(context, labelled)["run"]["measurement"] is True

    # And a fixture arm stays non-measurement even under an innocuous run id.
    disguised = _run(_fixture_model(), run_id="run_9803b1c9385b5a3a")
    summary = _summary(context, disguised)
    assert summary["run"]["measurement"] is False
    assert summary["run"]["provenance"]["kind"] == "fixture"


def test_planted_probe_is_not_a_measurement_even_with_real_model_arms(context):
    run = _run(_real_model(), metadata={"kind": "planted"})
    summary = _summary(context, run)

    assert summary["run"]["measurement"] is False
    assert summary["run"]["provenance"]["kind"] == "planted"
    assert "**Measurement:** no" in _header(summary, run)


def test_demo_run_is_labelled_a_demo(context):
    run = _run(_fixture_model(), metadata={"kind": "demo", "demo": True})
    summary = _summary(context, run)

    assert summary["run"]["measurement"] is False
    assert summary["run"]["provenance"]["kind"] == "demo"
    header = _header(summary, run)
    assert "**Measurement:** no" in header
    assert "demo" in header.lower()


def test_legacy_demo_flag_without_kind_is_still_a_demo(context):
    run = _run(_fixture_model(), metadata={"demo": True})
    summary = _summary(context, run)

    assert summary["run"]["measurement"] is False
    assert summary["run"]["provenance"]["kind"] == "demo"


def test_api_run_payload_exposes_the_provenance_the_console_badges(
    context, run_factory
):
    fixture_run = run_factory(models=["fixture-model"], tasks=["write-greeting"])
    fixture_payload = _run_public(context, context.store.get_run(fixture_run.run_id))
    assert fixture_payload["measurement"] is False
    assert fixture_payload["provenance"]["kind"] == "fixture"

    # A real endpoint model is what makes a run a measurement.
    from benchy.domain import ModelEndpoint, ModelInfo

    context.store.save_endpoint(
        ModelEndpoint(
            endpoint_id="mep_nim_test",
            project_id=context.project.project_id,
            provider="nvidia-nim",
            base_url="https://integrate.api.nvidia.com/v1",
            api_key_ref="",
            label="NIM",
            models=[
                ModelInfo(
                    model_id="nvidia/nemotron",
                    label="Nemotron",
                    pricing={
                        "known": True,
                        "input_per_1m": 0.1,
                        "output_per_1m": 0.3,
                        "source": "manual",
                    },
                )
            ],
        )
    )
    real_run = run_factory(models=["nvidia/nemotron"], tasks=["write-greeting"])
    real_payload = _run_public(context, context.store.get_run(real_run.run_id))
    assert real_payload["measurement"] is True
    assert real_payload["provenance"]["kind"] == "model"


# --------------------------------------------------------------------------
# console (static: app.js has no JS test harness on this host)
# --------------------------------------------------------------------------


def _js_function(name: str) -> str:
    """Extract a top-level ``function <name>(`` block by brace matching."""
    start = APP_JS.index(f"function {name}(")
    index = APP_JS.index("{", start)
    depth = 0
    for offset in range(index, len(APP_JS)):
        char = APP_JS[offset]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return APP_JS[start : offset + 1]
    raise AssertionError(f"unbalanced braces in {name}")


def test_console_never_preselects_the_fixture_arm():
    # The two pre-selections the audit found (audit row 9 / F3).
    assert 'm.model_id === "fixture-model" ? "checked"' not in APP_JS
    assert 'state.models.filter((m) => m.model_id === "fixture-model")' not in APP_JS
    # The empty-selection default is a shared helper that skips fixture arms.
    defaults = _js_function("defaultModelRefs")
    assert "isFixtureModel(" in defaults
    assert 'model_id === "fixture-model"' not in defaults


def test_console_default_arm_for_an_empty_selection_is_a_real_model_or_empty():
    defaults = _js_function("defaultModelRefs")
    # Falls back to a real endpoint model, or to nothing at all (never a fixture).
    assert "return" in defaults
    assert "[]" in defaults

    handoff = _js_function("renderHandoff")
    assert "defaultModelRefs(state.models)" in handoff
    assert 'model_id === "fixture-model"' not in handoff

    plan_form = _js_function("renderNewRun")
    assert "defaultModelRefs(models.items)" in plan_form or "defaultModelRefs(" in plan_form
    assert 'name="model"' in plan_form
    # Every model checkbox is driven by the resolved non-fixture default.
    assert 'm.ref === defaultModelRef ? "checked"' in plan_form or (
        'defaultModelRef' in plan_form and "checked" in plan_form
    )
    assert 'm.model_id === "fixture-model"' not in plan_form


def test_run_rows_and_the_home_focus_mark_fixture_runs():
    assert "function isFixtureModel(" in APP_JS
    assert "function runProvenance(" in APP_JS

    row = _js_function("runRow")
    assert "provenanceBadge(run)" in row

    home = _js_function("renderHome")
    assert "runProvenance(focus)" in home
    assert "no measurement yet" in home.lower()


def test_the_wizard_never_defaults_to_the_fixture_arm():
    defaults = _js_function("ensureSetupDefaults")
    # A provider that offers a real model still wins, but the arm itself is only
    # ever a real endpoint model: on a fixture-only host the arm stays empty and
    # Continue refuses with "A model id is required." (validateSetupStep). The
    # old `|| models[0] || (opts.models || [])[0]` fallback selected the fixture
    # on a fresh install, which is the pre-selection this card forbids.
    assert "isFixtureModel(" in defaults
    assert "|| models[0]" not in defaults
    assert "(opts.models || [])[0]" not in defaults
    # A provider that does have models keeps the configured-model branch, so the
    # panel cannot silently flip to the free-text "Other model id" input.
    assert 'models.length ? "configured" : "custom"' in defaults


def test_the_wizard_requires_an_explicit_model_choice_and_labels_the_fixture():
    panel = _js_function("setupModelView")
    # An *enabled* empty option: a `disabled` placeholder would let the browser
    # auto-select the fixture option again on a fresh install.
    assert '<option value=""' in panel
    assert 'value="" disabled' not in panel
    assert "Choose a model" in panel
    # The fixture stays labelled and explained wherever it can be chosen.
    assert "isFixtureModel(model)" in panel
    assert "Fixture model." in panel
    assert "fixture (not a measurement)" in panel


def test_the_wizard_does_not_pick_a_model_when_the_provider_changes():
    bind = _js_function("bindSetupStep")
    # Switching provider, or flipping the model-source toggle, must not auto-pick
    # the first model: on a fixture-only host that is the fixture arm.
    assert "isFixtureModel(" in bind
    assert "models[0]?.ref" not in bind


def test_the_review_marks_a_fixture_arm_as_not_a_measurement():
    warnings = _js_function("setupWarnings")
    # The planning step that starts the run says the fixture is not a
    # measurement, so the label does not depend on having scrolled back to the
    # model panel.
    assert "isFixtureModel(model)" in warnings
    assert "not a measurement" in warnings


def test_run_provenance_js_treats_the_fixture_provider_as_non_measurement():
    provenance = _js_function("runProvenance")
    fixture = _js_function("isFixtureModel")
    assert 'provider' in fixture and 'benchy-fake' in fixture
    assert 'fake://' in fixture
    assert 'measurement: true' in provenance or 'measurement: kind === "model"' in provenance
