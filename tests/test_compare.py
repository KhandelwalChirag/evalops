"""Paired run comparison: unmeasured tasks must never become silent losses."""

from __future__ import annotations

import json

from evalops.report.compare import compare_runs, render_markdown, to_dict


def write_run(
    root,
    run_id,
    results,
    *,
    harness="mini-swe-agent",
    model="m",
    bundle_ok=True,
    comparability_key="k-shared",
    capabilities=None,
    manifest_content_hash="",
    cost=None,
):
    run = root / run_id
    run.mkdir(parents=True)
    config = {
        "harness": harness,
        "model": model,
        "comparability_key": comparability_key,
        "capabilities": capabilities or {},
    }
    if manifest_content_hash:
        config["manifest_content_hash"] = manifest_content_hash
    report = {
        "run_id": run_id,
        "config": config,
        "bundle_ok": bundle_ok,
        "summary": {"cost_usd": 0.0},
        "results": results,
    }
    if cost is not None:
        # A benchy evidence bundle carries the run's cost truth in `cost`, not
        # in an evalops `summary`.
        report["cost"] = cost
    (run / "report.json").write_text(json.dumps(report), encoding="utf-8")
    return run


def result(task_id, verdict="PASS", *, excluded=False, reason=""):
    return {
        "task_id": task_id,
        "verdict": None if excluded else verdict,
        "excluded": excluded,
        "exclude_reason": reason,
    }


def test_pass_versus_fail_is_a_win(tmp_path):
    a = write_run(tmp_path, "a", [result("t1", "PASS"), result("t2", "FAIL")])
    b = write_run(tmp_path, "b", [result("t1", "FAIL"), result("t2", "FAIL")])

    comparison = compare_runs(a, b)

    assert comparison.wins == {"A": 1, "B": 0, "tie": 1}
    assert [r.winner for r in comparison.rows] == ["A", "tie"]


def test_excluded_task_is_unpaired_not_a_loss(tmp_path):
    a = write_run(tmp_path, "a", [result("t1", "PASS")])
    b = write_run(tmp_path, "b", [result("t1", excluded=True, reason="INFRA_MODEL: rate limited")])

    comparison = compare_runs(a, b)

    row = comparison.rows[0]
    assert not row.paired
    assert row.winner == "unpaired"
    assert comparison.wins == {"A": 0, "B": 0, "tie": 0}
    assert "INFRA_MODEL: rate limited" in render_markdown(comparison)


def test_task_missing_from_one_run_is_unpaired(tmp_path):
    a = write_run(tmp_path, "a", [result("t1", "PASS")])
    b = write_run(tmp_path, "b", [])  # subset run that did not select t1

    comparison = compare_runs(a, b)

    assert comparison.rows[0].b == "MISSING"
    assert not comparison.rows[0].paired
    assert "not selected" in render_markdown(comparison)


def test_a_task_with_any_failed_trial_is_fail(tmp_path):
    a = write_run(tmp_path, "a", [result("t1", "PASS", ), result("t1", "FAIL")])
    b = write_run(tmp_path, "b", [result("t1", "PASS")])

    comparison = compare_runs(a, b)
    assert comparison.rows[0].a == "FAIL"
    assert comparison.rows[0].winner == "B"


def test_markdown_states_when_n_is_too_small(tmp_path):
    a = write_run(tmp_path, "a", [result("t1", "PASS")])
    b = write_run(tmp_path, "b", [result("t1", "FAIL")])

    text = render_markdown(compare_runs(a, b))
    assert "not a significance claim" in text
    assert "| t1 | PASS | FAIL | A |" in text


def test_json_output_is_stable(tmp_path):
    a = write_run(tmp_path, "a", [result("t1", "PASS")])
    b = write_run(tmp_path, "b", [result("t1", "PASS")])

    payload = to_dict(compare_runs(a, b))

    assert payload["paired"] == 1
    assert payload["wins"] == {"A": 0, "B": 0, "tie": 1}
    assert payload["a"]["harness"] == "mini-swe-agent"


def test_config_falls_back_to_the_event_log(tmp_path):
    """Runs predating `config` in report.json still name their harness."""
    run = write_run(tmp_path, "legacy", [result("t1", "PASS")])
    report = json.loads((run / "report.json").read_text())
    report.pop("config")
    (run / "report.json").write_text(json.dumps(report), encoding="utf-8")
    (run / "events.jsonl").write_text(
        json.dumps({"kind": "run.started", "data": {"config": {"harness": "legacy-harness"}}}) + "\n",
        encoding="utf-8",
    )

    comparison = compare_runs(run, run)
    assert comparison.a.harness == "legacy-harness"


def test_per_test_results_are_read_from_the_bundle(tmp_path):
    """A task verdict says FAIL; the verifier's own report says *how*."""
    from evalops.report.compare import load_test_results

    run = write_run(tmp_path, "a", [result("t1", "FAIL")])
    sha = "a" * 64
    ctrf = {
        "results": {
            "summary": {"tests": 3, "passed": 1, "failed": 2},
            "tests": [
                {"name": "test_one", "status": "passed"},
                {"name": "test_two", "status": "failed"},
                {"name": "test_three", "status": "failed"},
            ],
        }
    }
    artifacts = run / "bundle" / "artifacts"
    artifacts.mkdir(parents=True)
    (artifacts / sha).write_text(json.dumps(ctrf), encoding="utf-8")

    report = json.loads((run / "report.json").read_text())
    report["results"][0]["evidence"] = {"verifier_log:ctrf.json": sha}
    (run / "report.json").write_text(json.dumps(report), encoding="utf-8")

    tests = load_test_results(run)
    assert tests["t1"].total == 3
    assert tests["t1"].passed == 1
    assert tests["t1"].score_text == "1/3"
    assert tests["t1"].statuses["test_two"] == "failed"


def test_missing_bundle_is_not_an_error(tmp_path):
    from evalops.report.compare import load_test_results

    run = write_run(tmp_path, "a", [result("t1", "PASS")])
    assert load_test_results(run) == {}


def test_loads_real_run_report_shape(tmp_path):
    """report.json written by write_report carries config + results."""
    a = write_run(tmp_path, "a", [result("t1", "PASS")], harness="oracle", model="unknown")
    comparison = compare_runs(a, a)
    assert comparison.a.harness == "oracle"
    assert comparison.a.bundle_ok is True


def test_unknown_price_is_not_rendered_as_a_known_zero(tmp_path):
    a = write_run(tmp_path, "a", [result("t1", "PASS")])
    b = write_run(tmp_path, "b", [result("t1", "PASS")])
    report_a = json.loads((a / "report.json").read_text())
    report_a["summary"] = {
        "cost_usd": 0.0,
        "unknown_price_calls": 2,
        "price_known": False,
    }
    report_a["results"][0]["evidence"] = {
        "unknown_price_calls": "2",
        "price_known": "0",
    }
    (a / "report.json").write_text(json.dumps(report_a), encoding="utf-8")

    comparison = compare_runs(a, b)
    assert comparison.a.price_known is False
    assert comparison.a.unknown_price_calls == 2

    markdown = render_markdown(comparison)
    a_line = next(line for line in markdown.splitlines() if line.startswith("- **A**"))
    assert "unknown (2 unknown-price calls)" in a_line
    assert "$0.0000" not in a_line

    payload = to_dict(comparison)
    assert payload["a"]["price_known"] is False
    assert payload["a"]["unknown_price_calls"] == 2
    assert payload["b"]["price_known"] is True


def test_unknown_price_falls_back_to_trial_evidence(tmp_path):
    """Older reports without summary price truth still carry trial receipts."""
    a = write_run(tmp_path, "a", [result("t1", "PASS")])
    report = json.loads((a / "report.json").read_text())
    report["results"][0]["evidence"] = {"unknown_price_calls": "1", "price_known": "0"}
    (a / "report.json").write_text(json.dumps(report), encoding="utf-8")

    comparison = compare_runs(a, a)
    assert comparison.a.unknown_price_calls == 1
    assert comparison.a.price_known is False
    assert "unknown (1 unknown-price call)" in render_markdown(comparison)


def test_runs_with_different_capabilities_are_not_comparable(tmp_path):
    """A 4-step smoke run and a 20-step ladder run are not a scored delta."""
    a = write_run(
        tmp_path,
        "smoke",
        [result("t1", "PASS")],
        comparability_key="k-4",
        capabilities={"max_steps": 4, "timeout_s": 900},
    )
    b = write_run(
        tmp_path,
        "ladder",
        [result("t1", "FAIL")],
        comparability_key="k-20",
        capabilities={"max_steps": 20, "timeout_s": 900},
    )

    comparison = compare_runs(a, b)

    assert comparison.comparable is False
    assert "max_steps" in comparison.not_comparable_reason
    markdown = render_markdown(comparison)
    assert "**NOT COMPARABLE**" in markdown
    assert "| t1 | PASS | FAIL | not comparable |" in markdown
    # No paired/win arithmetic across incomparable runs.
    assert comparison.paired == []
    assert comparison.wins == {"A": 0, "B": 0, "tie": 0}

    payload = to_dict(comparison)
    assert payload["comparable"] is False
    assert payload["not_comparable_reason"] == comparison.not_comparable_reason
    assert payload["paired"] == 0
    assert payload["wins"] == {"A": 0, "B": 0, "tie": 0}
    assert payload["tasks"][0]["winner"] == "not comparable"


def test_run_without_a_capability_key_is_not_comparable(tmp_path):
    """Legacy runs recorded no capability config; that is unknown, not equal."""
    a = write_run(tmp_path, "legacy", [result("t1", "PASS")], comparability_key="")
    b = write_run(tmp_path, "new", [result("t1", "PASS")])

    comparison = compare_runs(a, b)

    assert comparison.comparable is False
    assert "unknown capability config" in comparison.not_comparable_reason
    assert "**NOT COMPARABLE**" in render_markdown(comparison)


def test_same_capability_key_still_pairs_and_scores(tmp_path):
    """The guard never suppresses a real delta between identical ceilings."""
    a = write_run(
        tmp_path, "a", [result("t1", "PASS")],
        comparability_key="k-same", capabilities={"max_steps": 20},
    )
    b = write_run(
        tmp_path, "b", [result("t1", "FAIL")],
        comparability_key="k-same", capabilities={"max_steps": 20},
    )

    comparison = compare_runs(a, b)

    assert comparison.comparable is True
    assert comparison.not_comparable_reason == ""
    assert comparison.wins == {"A": 1, "B": 0, "tie": 0}
    assert "**NOT COMPARABLE**" not in render_markdown(comparison)
    assert to_dict(comparison)["comparable"] is True


FROZEN_CAPABILITIES = {
    "resume": "none",
    "network": True,
    "max_steps": 40,
    "timeout_s": 900,
    "multi_container": False,
    "gpu": False,
    "temperature": 0.0,
    "tool_allowlist": [],
}


def test_not_comparable_reason_names_only_the_capability_that_changed(tmp_path):
    """A refusal may never accuse a ceiling that is identical on both sides."""
    a = write_run(
        tmp_path, "a", [result("t1", "PASS")],
        comparability_key="k-40", capabilities=dict(FROZEN_CAPABILITIES),
    )
    b = write_run(
        tmp_path, "b", [result("t1", "FAIL")],
        comparability_key="k-12",
        capabilities={**FROZEN_CAPABILITIES, "max_steps": 12},
    )

    comparison = compare_runs(a, b)

    assert comparison.comparable is False
    assert "max_steps" in comparison.not_comparable_reason
    for unchanged in ("timeout", "tool allowlist", "temperature"):
        assert unchanged not in comparison.not_comparable_reason


def test_matching_capabilities_compare_even_when_the_recorded_keys_differ(tmp_path):
    """The gate is the capability config, not the byte string of a past key scheme.

    A key that also binds the model arm (spec_hash) or the manifest content
    refuses exactly the comparison this tool exists for: two models under the
    same ceilings. Two runs that record the same capability config are
    comparable whatever key their writer stamped on them.
    """
    a = write_run(
        tmp_path, "model-a", [result("t1", "PASS")],
        model="model-a",
        comparability_key="k-over-spec-hash-a",
        capabilities=dict(FROZEN_CAPABILITIES),
    )
    b = write_run(
        tmp_path, "model-b", [result("t1", "FAIL")],
        model="model-b",
        comparability_key="k-over-spec-hash-b",
        capabilities=dict(FROZEN_CAPABILITIES),
    )
    # The old keys differed only because the arms differed.
    assert json.loads((a / "report.json").read_text())["config"]["comparability_key"] != (
        json.loads((b / "report.json").read_text())["config"]["comparability_key"]
    )

    comparison = compare_runs(a, b)

    assert comparison.comparable is True
    assert comparison.not_comparable_reason == ""
    assert comparison.wins == {"A": 1, "B": 0, "tie": 0}
    assert "**NOT COMPARABLE**" not in render_markdown(comparison)


def test_two_legacy_runs_compare_with_a_stated_assumption(tmp_path):
    """Pre-freeze runs recorded no ceilings at all: pair them, but say so.

    Refusing every legacy bundle made `evalops compare` useless for the runs
    already in the repo. Unknown-on-both-sides is symmetric, so the comparison
    is allowed with an explicit caveat instead of a silent assumption.
    """
    a = write_run(tmp_path, "old-a", [result("t1", "PASS")], comparability_key="", capabilities={})
    b = write_run(tmp_path, "old-b", [result("t1", "FAIL")], comparability_key="", capabilities={})

    comparison = compare_runs(a, b)

    assert comparison.comparable is True
    assert comparison.wins == {"A": 1, "B": 0, "tie": 0}
    markdown = render_markdown(comparison)
    assert "not recorded" in markdown
    assert "assumes" in markdown
    assert to_dict(comparison)["warning"] == comparison.warning


def test_a_capability_the_contract_does_not_name_yet_still_splits_the_gate(tmp_path):
    """The gate hashes the recorded block whole, never a field whitelist.

    E1c2 adds `capabilities.budget`. A whitelist of the eight older names drops
    it and pairs two runs at 6 and 12 applied steps — the exact defect this gate
    exists to prevent. Both runs here even carry the same stored key, so only the
    recorded block itself can decide.
    """
    six = {**FROZEN_CAPABILITIES, "budget": {"applied_steps": 6, "floor_steps": 6}}
    twelve = {**FROZEN_CAPABILITIES, "budget": {"applied_steps": 12, "floor_steps": 6}}
    a = write_run(
        tmp_path, "six", [result("t1", "PASS")],
        comparability_key="k-shared", capabilities=six,
    )
    b = write_run(
        tmp_path, "twelve", [result("t1", "FAIL")],
        comparability_key="k-shared", capabilities=twelve,
    )

    comparison = compare_runs(a, b)

    assert comparison.comparable is False
    assert "budget.applied_steps: 6 vs 12" in comparison.not_comparable_reason
    assert "neither records" not in comparison.not_comparable_reason
    assert comparison.wins == {"A": 0, "B": 0, "tie": 0}


def test_a_capability_recorded_only_on_one_side_is_named_in_the_warning(tmp_path):
    """Coverage is measured on every recorded key, not just the contract's names.

    A pre-E1c2 run records no `budget`; pairing it with an E1c2 run under the
    same eight older ceilings is allowed, but the missing `budget` must be named
    rather than silently assumed equal.
    """
    a = write_run(
        tmp_path, "with-budget", [result("t1", "PASS")],
        capabilities={**FROZEN_CAPABILITIES, "budget": {"applied_steps": 12}},
        manifest_content_hash="a" * 64,
    )
    b = write_run(
        tmp_path, "without-budget", [result("t1", "FAIL")],
        capabilities=dict(FROZEN_CAPABILITIES),
        manifest_content_hash="a" * 64,
    )

    comparison = compare_runs(a, b)

    assert comparison.comparable is True
    assert "B does not record budget" in comparison.warning
    assert "A does not record" not in comparison.warning


def test_unknown_versus_known_names_the_side_that_records_it(tmp_path):
    """The refusal must name the side that records the config, in both orders.

    The label is what a reader uses to decide which run to re-run, so naming the
    legacy side as the recording one sends them to the wrong run twice over.
    """
    legacy = write_run(tmp_path, "legacy", [result("t1", "PASS")], comparability_key="")
    known = write_run(
        tmp_path, "known", [result("t1", "PASS")],
        capabilities=dict(FROZEN_CAPABILITIES), manifest_content_hash="a" * 64,
    )

    forward = compare_runs(legacy, known)  # A legacy, B records
    assert forward.comparable is False
    assert "unknown capability config" in forward.not_comparable_reason
    assert forward.not_comparable_reason.endswith("(recorded on B only)")
    assert "(recorded on A only)" not in forward.not_comparable_reason
    assert "(recorded on B only)" in render_markdown(forward)

    backward = compare_runs(known, legacy)  # A records, B legacy
    assert backward.comparable is False
    assert backward.not_comparable_reason.endswith("(recorded on A only)")
    assert "(recorded on B only)" not in backward.not_comparable_reason
    assert "(recorded on A only)" in render_markdown(backward)


def test_different_harness_content_is_refused_and_named(tmp_path):
    """Same ceilings over a different frozen harness build is not one config."""
    a = write_run(
        tmp_path, "build-a", [result("t1", "PASS")],
        comparability_key="k-a", capabilities=dict(FROZEN_CAPABILITIES),
        manifest_content_hash="a" * 64,
    )
    b = write_run(
        tmp_path, "build-b", [result("t1", "FAIL")],
        comparability_key="k-b", capabilities=dict(FROZEN_CAPABILITIES),
        manifest_content_hash="b" * 64,
    )

    comparison = compare_runs(a, b)

    assert comparison.comparable is False
    assert "harness content" in comparison.not_comparable_reason
    assert "aaaaaaaaaaaa" in comparison.not_comparable_reason
    for unchanged in ("max_steps", "timeout", "temperature", "tool_allowlist"):
        assert unchanged not in comparison.not_comparable_reason


def test_unmeasured_usage_is_a_lower_bound_never_an_exact_spend(tmp_path):
    """A known price with unmeasured token usage is a floor, not an exact $.

    benchy's own report marks such a run ``cost_status=UNKNOWN`` with
    ``usd_is_lower_bound=true``; the comparison must not out-claim it.
    """
    cost = {
        "evaluated_usd": 1.5,
        "price_known": True,
        "unknown_price_calls": 0,
        "unknown_usage_calls": 3,
        "usage_known": False,
        "cost_status": "UNKNOWN",
        "usd_is_lower_bound": True,
    }
    a = write_run(tmp_path, "a", [result("t1", "PASS")], cost=cost)
    b = write_run(tmp_path, "b", [result("t1", "PASS")])

    comparison = compare_runs(a, b)

    assert comparison.a.usd_is_lower_bound is True
    assert comparison.a.usage_known is False
    assert comparison.a.unknown_usage_calls == 3

    a_line = next(
        line for line in render_markdown(comparison).splitlines() if line.startswith("- **A**")
    )
    assert a_line.endswith("$1.5000 (lower bound: 3 unknown-usage calls)")
    assert not a_line.endswith("· $1.5000")  # never a bare exact figure

    payload = to_dict(comparison)
    assert payload["a"]["usd_is_lower_bound"] is True
    assert payload["a"]["usage_known"] is False
    assert payload["a"]["unknown_usage_calls"] == 3
    # The side that measured its usage is untouched.
    assert payload["b"]["usd_is_lower_bound"] is False


def test_lower_bound_without_a_usage_count_still_avoids_an_exact_figure(tmp_path):
    """`usage_known=false` alone is enough; the count need not be recorded."""
    cost = {
        "evaluated_usd": 0.25,
        "price_known": True,
        "unknown_price_calls": 0,
        "usage_known": False,
        "cost_status": "UNKNOWN",
        "usd_is_lower_bound": True,
    }
    a = write_run(tmp_path, "a", [result("t1", "PASS")], cost=cost)

    a_line = next(
        line
        for line in render_markdown(compare_runs(a, a)).splitlines()
        if line.startswith("- **A**")
    )
    assert a_line.endswith("$0.2500 (lower bound: usage unmeasured)")


def test_known_usage_still_renders_the_exact_figure(tmp_path):
    """No over-correction: fully measured spend is still an exact number."""
    cost = {
        "evaluated_usd": 1.5,
        "price_known": True,
        "unknown_price_calls": 0,
        "unknown_usage_calls": 0,
        "usage_known": True,
        "cost_status": "KNOWN",
        "usd_is_lower_bound": False,
    }
    a = write_run(tmp_path, "a", [result("t1", "PASS")], cost=cost)

    a_line = next(
        line
        for line in render_markdown(compare_runs(a, a)).splitlines()
        if line.startswith("- **A**")
    )
    assert a_line.endswith("· $1.5000")
    assert "lower bound" not in a_line


def test_unknown_price_still_wins_over_unmeasured_usage(tmp_path):
    """Both arms unknown: the price wording stays, and keeps its call count."""
    cost = {
        "evaluated_usd": 0.0,
        "price_known": False,
        "unknown_price_calls": 27,
        "unknown_usage_calls": 4,
        "usage_known": False,
        "cost_status": "UNKNOWN",
        "usd_is_lower_bound": True,
    }
    a = write_run(tmp_path, "a", [result("t1", "PASS")], cost=cost)

    a_line = next(
        line
        for line in render_markdown(compare_runs(a, a)).splitlines()
        if line.startswith("- **A**")
    )
    assert a_line.endswith("unknown (27 unknown-price calls)")


def test_zero_floor_lower_bound_prints_no_dollar_figure(tmp_path):
    """A lower bound whose own floor is zero is unmeasured, not a $0 spend.

    Every streamed call reported no token usage, so ``evaluated_usd`` is 0.0
    with nothing priced *from this run*; benchy's own ``cost.display`` for that
    bundle is ``UNKNOWN``, and compare must not print a dollar zero.
    """
    cost = {
        "evaluated_usd": 0.0,
        "price_known": True,
        "unknown_price_calls": 0,
        "unknown_usage_calls": 2,
        "usage_known": False,
        "cost_status": "UNKNOWN",
        "usd_is_lower_bound": True,
    }
    a = write_run(tmp_path, "d", [result("t1", "PASS")], cost=cost)

    a_line = next(
        line
        for line in render_markdown(compare_runs(a, a)).splitlines()
        if line.startswith("- **A**")
    )
    assert "$" not in a_line
    assert a_line.endswith("unknown (usage unmeasured: 2 unknown-usage calls)")
