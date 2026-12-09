"""Reports: summary arithmetic, denominator integrity, HTML rendering/escaping."""

from __future__ import annotations

import json
from pathlib import Path

from evalops.core.models import FailureClass, RunConfig, TrialResult, TrialState, Verdict
from evalops.report.report import (
    build_summary,
    render_report_html,
    render_report_markdown,
    write_report,
)


def _result(task_id, *, verdict=None, excluded=False, fclass=FailureClass.NONE, cost=0.0, evidence=None):
    return TrialResult(
        task_id=task_id,
        trial_index=0,
        state=TrialState.DEAD if excluded else TrialState.VERDICT,
        verdict=verdict,
        failure_class=fclass,
        excluded=excluded,
        exclude_reason=f"{fclass.value}: disk exhausted" if excluded else "",
        cost_usd=cost,
        evidence=evidence or {},
    )


def _summary():
    return build_summary(
        [
            _result("good", verdict=Verdict.PASS, cost=0.01),
            _result("bad", verdict=Verdict.FAIL, cost=0.02),
            _result("broken", excluded=True, fclass=FailureClass.INFRA_ENV),
        ]
    )


def test_summary_separates_excluded_from_scored():
    summary = _summary()
    assert summary["attempted"] == 3
    assert summary["scored"] == 2
    assert summary["passed"] == 1
    assert summary["failed"] == 1
    assert summary["excluded"] == 1
    assert summary["pass_rate"] == 0.5
    assert summary["excluded_by_class"] == {"INFRA_ENV": 1}
    assert summary["cost_usd"] == 0.03


def test_summary_per_task_rows():
    summary = _summary()
    assert summary["per_task"]["broken"]["excluded"] == 1
    assert summary["per_task"]["good"]["passed"] == 1


def test_markdown_reports_exclusions_and_reproducibility():
    config = RunConfig(run_id="r1", tasks=["good"], harness="fake", model="fake-model")
    summary = _summary()
    md = render_report_markdown(
        run_id="r1",
        config=config,
        summary=summary,
        results=[
            _result("good", verdict=Verdict.PASS),
            _result("broken", excluded=True, fclass=FailureClass.INFRA_ENV),
        ],
        audit={
            "trials": 2, "infra_retry_attempts": 0, "trials_with_retries": 0,
            "trials_retried_then_completed": 0, "resumed_trials": 0,
            "quarantined_tasks": [], "escalations": 0, "budget_kills": 0,
            "tamper_events": 0, "tamper_paths": [], "semantic_mutations": 0,
            "excluded_trials": 1, "excluded_by_class": {"INFRA_ENV": 1},
            "agent_spend_usd": 0.0, "human_interventions": 0,
        },
        manifest_digest="deadbeef" * 8,
        env_hashes=["abc123"],
        bundle_ok=True,
        bundle_errors=[],
    )
    assert "denominator integrity" in md
    assert "INFRA_ENV" in md
    assert "deadbeef" in md
    assert "bundle verification: OK" in md


def test_html_is_self_contained_and_escapes_input():
    config = RunConfig(run_id="run<script>", tasks=["t"], harness="fake", model="fake-model")
    summary = _summary()
    html = render_report_html(
        run_id="run<script>",
        config=config,
        summary=summary,
        results=[_result("good", verdict=Verdict.PASS, evidence={"tamper": "x"})],
        audit={
            "trials": 1, "infra_retry_attempts": 0, "trials_with_retries": 0,
            "trials_retried_then_completed": 0, "resumed_trials": 0,
            "quarantined_tasks": [], "escalations": 0, "budget_kills": 0,
            "tamper_events": 1, "tamper_paths": ["test_solution.py"],
            "semantic_mutations": 0, "excluded_trials": 0, "excluded_by_class": {},
            "agent_spend_usd": 0.0, "human_interventions": 0,
        },
        manifest_digest="abc123",
        env_hashes=["hash1"],
        bundle_ok=True,
        bundle_errors=[],
    )
    assert html.startswith("<!doctype html>")
    assert "<style>" in html  # self-contained, no external assets
    assert "run&lt;script&gt;" in html  # escaped
    assert "<script>alert" not in html
    assert "Integrity signals" in html
    assert "Automation audit" in html
    assert "Reproducibility" in html


def _write_capability_run(root: Path, run_id: str, *, max_steps: int) -> Path:
    """A real evalops run report, written by the same writer every run uses."""
    config = RunConfig(
        run_id=run_id,
        tasks=["good"],
        harness="mini-swe-agent",
        model="some-model",
        harness_config={"max_steps": max_steps},
    )
    results = [_result("good", verdict=Verdict.PASS)]
    root.mkdir(parents=True, exist_ok=True)
    report_md, report_json, _ = write_report(
        root,
        run_id=run_id,
        config=config,
        summary=build_summary(results),
        results=results,
        audit={
            "trials": 1, "infra_retry_attempts": 0, "trials_with_retries": 0,
            "trials_retried_then_completed": 0, "resumed_trials": 0,
            "quarantined_tasks": [], "escalations": 0, "budget_kills": 0,
            "tamper_events": 0, "tamper_paths": [], "semantic_mutations": 0,
            "excluded_trials": 0, "excluded_by_class": {},
            "agent_spend_usd": 0.0, "human_interventions": 0,
        },
        manifest_digest="0" * 64,
        env_hashes=[],
        bundle_ok=True,
        bundle_errors=[],
    )
    return Path(report_json).parent


def test_written_report_records_the_capability_config_and_key(tmp_path):
    """An evalops run must be comparable with the next one it produces.

    The only writer of `comparability_key` was benchy's, so every run this CLI
    wrote compared as "unknown capability config" against everything.
    """
    run = _write_capability_run(tmp_path / "r1", "r1", max_steps=20)

    payload = json.loads((run / "report.json").read_text(encoding="utf-8"))

    assert payload["config"]["capabilities"] == {"max_steps": 20}
    assert payload["config"]["comparability_key"]
    # No default is invented for a ceiling the run never recorded.
    assert "timeout_s" not in payload["config"]["capabilities"]
    assert "tool_allowlist" not in payload["config"]["capabilities"]


def test_two_evalops_runs_compare_by_their_recorded_capabilities(tmp_path):
    """Same config pairs; a different step ceiling still refuses the delta."""
    from evalops.report.compare import compare_runs

    a = _write_capability_run(tmp_path / "a", "a", max_steps=20)
    b = _write_capability_run(tmp_path / "b", "b", max_steps=20)
    tight = _write_capability_run(tmp_path / "tight", "tight", max_steps=4)

    assert compare_runs(a, b).comparable is True

    refusal = compare_runs(a, tight)
    assert refusal.comparable is False
    assert "max_steps" in refusal.not_comparable_reason


def test_partially_recorded_runs_pair_but_name_the_fields_they_assume(tmp_path):
    """`harness_config` records 2 of the contract's 8 fields; say so.

    Pairing on a partial recording makes the same assumption as pairing two
    legacy runs. The unrecorded fields are named in the warning rather than
    silently treated as equal.
    """
    from evalops.report.compare import compare_runs, render_markdown, to_dict

    a = _write_capability_run(tmp_path / "a", "a", max_steps=20)
    b = _write_capability_run(tmp_path / "b", "b", max_steps=20)

    comparison = compare_runs(a, b)

    assert comparison.comparable is True
    assert comparison.not_comparable_reason == ""
    assert comparison.warning
    for unrecorded in ("temperature", "tool_allowlist", "gpu", "resume"):
        assert unrecorded in comparison.warning
    assert "max_steps" not in comparison.warning
    assert "partly recorded" in render_markdown(comparison)
    assert to_dict(comparison)["warning"] == comparison.warning
