"""Reports: summary arithmetic, denominator integrity, HTML rendering/escaping."""

from __future__ import annotations

from evalops.core.models import FailureClass, RunConfig, TrialResult, TrialState, Verdict
from evalops.report.report import build_summary, render_report_html, render_report_markdown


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
