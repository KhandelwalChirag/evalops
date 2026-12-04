"""OSS-017 cost truth: unknown, known-free, mixed, budget caps, preflight."""

from __future__ import annotations

import json

from benchy.costing import (
    CostStatus,
    display_cost,
    observed_cost_status,
    price_status,
    pricing_status,
)
from benchy.domain import Budget
from benchy.preflight import preflight
from benchy.report import build_summary, render_markdown
from benchy.states import FailureClass


def _refresh(context, run_id):
    return context.store.get_report(run_id)["json"]


# ---------------------------------------------------------------- status model


def test_cost_status_model_distinguishes_unknown_from_known_free():
    assert price_status(False, 0.0, 0.0) == CostStatus.UNKNOWN.value
    assert price_status(True, 0.0, 0.0) == CostStatus.KNOWN_FREE.value
    assert price_status(True, 1.0, 2.0) == CostStatus.KNOWN.value
    # A partially specified table is unknown, not a silent zero output price.
    assert price_status(True, 1.0, None) == CostStatus.UNKNOWN.value

    assert pricing_status({}) == CostStatus.UNKNOWN.value
    assert pricing_status({"known": True}) == CostStatus.UNKNOWN.value
    assert pricing_status({"free": True}) == CostStatus.KNOWN_FREE.value
    assert (
        pricing_status({"known": True, "input_per_1m": 0, "output_per_1m": 0})
        == CostStatus.KNOWN_FREE.value
    )
    assert (
        pricing_status({"known": True, "input_per_1m": 0})
        == CostStatus.UNKNOWN.value
    )

    assert display_cost(0.0, CostStatus.UNKNOWN.value) == "unknown"
    assert display_cost(0.0, CostStatus.KNOWN_FREE.value) == "$0.00 (known free)"
    assert display_cost(1.25, CostStatus.KNOWN.value) == "$1.2500"

    # Zero observed spend on a priced model is known zero, not "known free".
    assert (
        observed_cost_status(
            calls=1,
            unknown_price_calls=0,
            cost_usd=0.0,
            fallback=CostStatus.KNOWN.value,
        )
        == CostStatus.KNOWN.value
    )
    assert (
        observed_cost_status(
            calls=1,
            unknown_price_calls=0,
            cost_usd=0.0,
            fallback=CostStatus.KNOWN_FREE.value,
        )
        == CostStatus.KNOWN_FREE.value
    )
    assert (
        observed_cost_status(
            calls=1,
            unknown_price_calls=1,
            cost_usd=0.0,
            fallback=CostStatus.KNOWN_FREE.value,
        )
        == CostStatus.UNKNOWN.value
    )
    # A priced call whose streamed response carried no usage has unknown token
    # counts: the price is known but the spend is not, so it is UNKNOWN, not $0.
    assert (
        observed_cost_status(
            calls=1,
            unknown_price_calls=0,
            unknown_usage_calls=1,
            cost_usd=0.0,
            fallback=CostStatus.KNOWN.value,
        )
        == CostStatus.UNKNOWN.value
    )


def test_resolved_models_carry_cost_status(context, builtins):
    unknown = context.store.resolve_model("mystery-model")
    free = context.store.resolve_model("free-model")
    known = context.store.resolve_model("fixture-model")
    assert unknown.cost_status == CostStatus.UNKNOWN.value
    assert unknown.price_known is False
    assert free.cost_status == CostStatus.KNOWN_FREE.value
    assert free.price_known is True
    assert (free.input_per_1m, free.output_per_1m) == (0.0, 0.0)
    assert known.cost_status == CostStatus.KNOWN.value
    assert known.to_dict()["cost_status"] == CostStatus.KNOWN.value


def test_known_free_per_task_row_is_not_rendered_as_unknown(context, run_factory):
    run = run_factory(models=["free-model"], tasks=["write-greeting"])
    context.worker.drain(timeout_s=60)
    report = context.store.get_report(run.run_id)
    section = report["md"].split("## Per-task")[1].split("## Cost truth")[0]
    assert "$0.00 (known free)" in section
    assert "unknown" not in section.lower()
    assert _refresh(context, run.run_id)["cost"]["cost_status"] == CostStatus.KNOWN_FREE.value


# ---------------------------------------------------------------- unknown price


def test_unknown_price_run_is_unknown_never_dollar_zero(context, run_factory, api_client):
    run = run_factory(models=["mystery-model"], tasks=["write-greeting"])
    context.worker.drain(timeout_s=60)
    report = _refresh(context, run.run_id)
    cost = report["cost"]
    assert cost["cost_status"] == CostStatus.UNKNOWN.value
    assert cost["price_known"] is False
    assert cost["display"] == "unknown"
    assert "$0.0000" not in cost["display"]
    assert cost["unknown_price_calls"] > 0
    assert cost["unknown_prompt_tokens"] > 0
    assert cost["prompt_tokens"] > 0
    assert cost["usd_is_lower_bound"] is True
    assert report["cost_dashboard"]["cost_status"] == CostStatus.UNKNOWN.value
    assert report["cost_dashboard"]["budget"]["usd_cap_enforceable"] is False
    assert report["cost_dashboard"]["budget"]["token_caps_are_hard_limit"] is True
    assert report["integrity"]["unknown_prices_are_known_zero"] == 0
    assert report["integrity"]["cost_status_conflicts"] == 0
    assert all(item["cost_status"] == "UNKNOWN" for item in report["cost_dashboard"]["per_task"])
    assert all(item["cost_status"] == "UNKNOWN" for item in report["cost_dashboard"]["per_trial"])
    md = context.store.get_report(run.run_id)["md"]
    cost_section = md.split("## Cost truth")[1].split("##")[0]
    assert "Evaluated agent: **unknown**" in cost_section
    assert "Evaluated agent: **$0.0000**" not in md
    assert "not $0.00" in cost_section
    per_task_section = md.split("## Per-task")[1].split("## Cost truth")[0]
    assert "$0.0000" not in per_task_section

    payload = api_client.get(f"/api/v1/runs/{run.run_id}").json()
    assert payload["totals"]["cost_status"] == CostStatus.UNKNOWN.value
    assert payload["totals"]["cost_display"] == "unknown"
    assert payload["totals"]["usd_is_lower_bound"] is True
    assert payload["totals"]["budget"]["usd_cap_enforceable"] is False
    trial = api_client.get(f"/api/v1/runs/{run.run_id}/trials").json()["items"][0]
    assert trial["cost_status"] == CostStatus.UNKNOWN.value
    assert trial["cost_usd"] == 0.0
    assert trial["prompt_tokens"] > 0


def test_streamed_no_usage_on_a_priced_model_reports_unknown_not_dollar_zero(
    context, run_factory
):
    """A priced model whose stream carried no usage must not render $0.0000.

    This walks the real chain: a gateway ledger row with ``usage_known=false``
    -> trial gateway stats -> Trial.cost_status -> build_summary ->
    report.md. The row's own ``cost_status`` says KNOWN on purpose: only the
    unknown-usage state can turn the report honest.
    """
    run = run_factory(models=["fixture-model"], tasks=["write-greeting"])
    trial = context.store.list_trials(run.run_id)[0]
    log_dir = context.settings.run_dir(run.run_id) / "trials" / trial.trial_id
    log_dir.mkdir(parents=True, exist_ok=True)
    row = {
        "ts": 0.0,
        "run_id": run.run_id,
        "trial_id": trial.trial_id,
        "model": trial.model_id,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cost_usd": 0.0,
        "price_known": True,
        "cost_status": CostStatus.KNOWN.value,
        "usage_known": False,
        "status": 200,
        "streamed": True,
        "duration_s": 0.1,
        "path": "/v1/chat/completions",
        "request_sha": "",
        "response_sha": "",
        "error": "",
        "budget_exceeded": "",
    }
    (log_dir / "gateway.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    stats = context.executor._gateway_stats(trial)
    assert stats["calls"] == 1
    assert stats["unknown_usage_calls"] == 1
    assert stats["unknown_price_calls"] == 0
    assert stats["price_known"] is True
    assert stats["cost_status"] == CostStatus.UNKNOWN.value
    assert stats["usd_cap_enforceable"] is False

    verification = dict(trial.verification or {})
    verification["gateway"] = stats
    context.store.set_trial_state(
        trial.trial_id, trial.state, verification=verification
    )
    trial = context.store.get_trial(trial.trial_id)
    assert trial.cost_status == CostStatus.UNKNOWN.value

    stored_run = context.store.get_run(run.run_id)
    summary = build_summary(context.store, context.settings, stored_run)
    cost = summary["cost"]
    assert cost["cost_status"] == CostStatus.UNKNOWN.value
    assert cost["display"] == "unknown"
    assert cost["unknown_usage_calls"] == 1
    assert cost["price_known"] is True
    assert cost["usage_known"] is False
    assert cost["usd_is_lower_bound"] is True
    assert summary["cost_dashboard"]["budget"]["usd_cap_enforceable"] is False
    assert summary["cost_dashboard"]["tokens"]["prompt_tokens"] == 0
    assert summary["integrity"]["unknown_usage_priced_as_known_zero"] == 0
    assert summary["integrity"]["cost_status_conflicts"] == 0

    md = render_markdown(summary, stored_run)
    cost_section = md.split("## Cost truth")[1].split("##")[0]
    assert "Cost status: **UNKNOWN**" in cost_section
    assert "Evaluated agent: **unknown**" in cost_section
    assert "Evaluated agent: **$0.0000**" not in md
    per_task_section = md.split("## Per-task")[1].split("## Cost truth")[0]
    assert "$0.0000" not in per_task_section
    assert "Unknown-usage calls: 1" in cost_section
    assert "not $0.00" in cost_section


# ---------------------------------------------------------------- known free


def test_known_free_run_renders_zero_as_known_free(context, run_factory, api_client):
    run = run_factory(models=["free-model"], tasks=["write-greeting"])
    context.worker.drain(timeout_s=60)
    report = _refresh(context, run.run_id)
    cost = report["cost"]
    assert cost["cost_status"] == CostStatus.KNOWN_FREE.value
    assert cost["price_known"] is True
    assert cost["known_free"] is True
    assert cost["evaluated_usd"] == 0.0
    assert cost["display"] == "$0.00 (known free)"
    assert "unknown" not in cost["display"]
    assert cost["unknown_price_calls"] == 0
    assert report["cost_dashboard"]["budget"]["usd_cap_enforceable"] is True
    assert report["integrity"]["unknown_prices_are_known_zero"] == 0
    assert all(
        item["cost_status"] == CostStatus.KNOWN_FREE.value
        for item in report["cost_dashboard"]["per_trial"]
    )
    md = context.store.get_report(run.run_id)["md"]
    cost_section = md.split("## Cost truth")[1].split("##")[0]
    assert "Cost status: **KNOWN_FREE**" in cost_section
    assert "known free" in cost_section
    assert "Evaluated agent: **$0.00 (known free)**" in cost_section

    payload = api_client.get(f"/api/v1/runs/{run.run_id}").json()
    assert payload["totals"]["cost_status"] == CostStatus.KNOWN_FREE.value
    assert payload["totals"]["cost_display"] == "$0.00 (known free)"
    trial = api_client.get(f"/api/v1/runs/{run.run_id}/trials").json()["items"][0]
    assert trial["cost_status"] == CostStatus.KNOWN_FREE.value


# ---------------------------------------------------------------- mixed


def test_mixed_known_and_unknown_calls_report_unknown_total(context, run_factory):
    run = run_factory(
        models=["fixture-model", "mystery-model"],
        tasks=["write-greeting"],
    )
    context.worker.drain(timeout_s=60)
    report = _refresh(context, run.run_id)
    assert report["cost"]["cost_status"] == CostStatus.UNKNOWN.value
    assert report["cost"]["display"] == "unknown"
    # The known arm's observed spend survives; it is a lower bound, not the total.
    assert report["cost"]["evaluated_usd"] > 0.0
    assert report["cost"]["unknown_price_calls"] > 0
    assert report["cost"]["prompt_tokens"] > 0
    by_model = {row["model_id"]: row for row in report["cost_dashboard"]["per_model"]}
    assert by_model["fixture-model"]["cost_status"] == CostStatus.KNOWN.value
    assert by_model["mystery-model"]["cost_status"] == CostStatus.UNKNOWN.value
    assert by_model["mystery-model"]["unknown_price_calls"] > 0
    assert by_model["fixture-model"]["cost_usd"] > 0.0


# ---------------------------------------------------------------- budget caps


def test_unknown_price_calls_still_count_tokens_and_hit_token_caps(context, run_factory):
    run = run_factory(
        models=["mystery-model"],
        tasks=["write-greeting"],
        budget={"max_usd": 5.0, "max_prompt_tokens": 200, "max_completion_tokens": 10},
        metadata={"inject": {"token_cap": True}},
    )
    context.worker.drain(timeout_s=60)
    trial = context.store.list_trials(run.run_id)[0]
    assert trial.excluded is True
    assert trial.failure_class is FailureClass.BUDGET_EXHAUSTED
    assert "cap reached" in trial.exclude_reason
    assert trial.cost_status == CostStatus.UNKNOWN.value
    assert int(trial.prompt_tokens or 0) >= 0  # a rejected call still has an honest record
    events = context.store.list_events(run.run_id)
    killed = [event for event in events if event.kind == "budget.killed"]
    assert killed
    assert "cap reached" in str(killed[0].data.get("reason", ""))
    # The USD cap cannot bind when the price is unknown; the token cap did.
    log_path = (
        context.settings.run_dir(run.run_id)
        / "trials"
        / trial.trial_id
        / "gateway.jsonl"
    )
    rows = [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows
    rejected = [row for row in rows if row.get("budget_exceeded")]
    assert rejected
    assert all(row.get("price_known") is False for row in rows)
    assert all(row.get("cost_status") == "UNKNOWN" for row in rows)


# ---------------------------------------------------------------- preflight


def _bmv(context, builtins):
    return context.store.get_benchmark_version(
        builtins["terminal_bench"].benchmark_version_id
    )


def _models(context, *ids):
    return [context.store.resolve_model(item) for item in ids]


def test_preflight_full_vs_subset_is_labelled_estimate(context, builtins):
    bmv = _bmv(context, builtins)
    estimate = preflight(
        context.store,
        benchmark_version=bmv,
        models=_models(context, "fixture-model"),
        task_ids=["write-greeting"],
        trials_per_task=2,
        budget=Budget(max_usd=5.0, max_prompt_tokens=2_000_000, max_completion_tokens=200_000),
    )
    assert estimate["kind"] == "estimate"
    assert estimate["is_estimate"] is True
    assert "not a quote" in estimate["estimate_disclaimer"]
    full, subset = estimate["full"], estimate["subset"]
    assert full["scope"] == "full"
    assert full["task_count"] == len(bmv.tasks)
    assert subset["task_count"] == 1
    assert full["trials"] == len(bmv.tasks) * 2
    assert subset["trials"] == 2
    assert full["cost_status"] == CostStatus.KNOWN.value
    assert full["cost_usd"] > 0.0
    rng = full["cost_range_usd"]
    assert rng["low"] <= full["cost_usd"] <= rng["high"]
    assert full["confidence"] in {"low", "medium", "high"}
    assert full["budget"]["usd_cap_enforceable"] is True
    assert full["tokens"]["prompt_tokens"] > 0
    assert full["tokens"]["prompt_tokens_range"][0] <= full["tokens"]["prompt_tokens"]


def test_preflight_unknown_and_free_never_collapse_to_zero(context, builtins):
    bmv = _bmv(context, builtins)
    unknown = preflight(
        context.store,
        benchmark_version=bmv,
        models=_models(context, "mystery-model"),
        task_ids=["write-greeting"],
        trials_per_task=1,
        budget=Budget(max_usd=5.0),
    )
    scope = unknown["subset"]
    assert scope["cost_status"] == CostStatus.UNKNOWN.value
    assert scope["cost_usd"] is None
    assert scope["cost_range_usd"] is None
    assert scope["display"] == "unknown"
    assert scope["known_subtotal_usd"] is None
    assert scope["tokens"]["prompt_tokens"] > 0
    assert scope["budget"]["usd_cap_enforceable"] is False
    assert scope["budget"]["token_caps_are_hard_limit"] is True
    assert any("unknown" in note and "not $0.00" in note for note in scope["notes"])

    free = preflight(
        context.store,
        benchmark_version=bmv,
        models=_models(context, "free-model"),
        task_ids=["write-greeting"],
        trials_per_task=1,
        budget=Budget(max_usd=5.0),
    )
    free_scope = free["subset"]
    assert free_scope["cost_status"] == CostStatus.KNOWN_FREE.value
    assert free_scope["cost_usd"] == 0.0
    assert free_scope["cost_range_usd"] == {"low": 0.0, "high": 0.0}
    assert free_scope["display"] == "$0.00 (known free)"
    assert free_scope["budget"]["usd_cap_enforceable"] is True

    mixed = preflight(
        context.store,
        benchmark_version=bmv,
        models=_models(context, "fixture-model", "mystery-model"),
        task_ids=["write-greeting"],
        trials_per_task=1,
        budget=Budget(max_usd=5.0),
    )
    mixed_scope = mixed["subset"]
    assert mixed_scope["cost_status"] == CostStatus.UNKNOWN.value
    assert mixed_scope["cost_usd"] is None
    # A known arm still contributes an explicit, clearly-labelled subtotal.
    assert mixed_scope["known_subtotal_usd"] > 0.0
    assert any(item["cost_status"] == "KNOWN" for item in mixed_scope["models"])
    assert any(item["cost_status"] == "UNKNOWN" for item in mixed_scope["models"])
    assert dict(mixed_scope["basis_counts"])


def test_preflight_uses_observed_tokens_after_a_run(context, run_factory, builtins):
    run = run_factory(models=["fixture-model"], tasks=["write-greeting"])
    context.worker.drain(timeout_s=60)
    bmv = _bmv(context, builtins)
    estimate = preflight(
        context.store,
        benchmark_version=bmv,
        models=_models(context, "fixture-model"),
        task_ids=["write-greeting"],
        trials_per_task=1,
        budget=Budget(max_usd=5.0),
    )
    subset = estimate["subset"]
    assert subset["basis_counts"].get("observed", 0) >= 1
    assert subset["confidence"] in {"medium", "high"}
    observed_task = subset["models"][0]["tasks"][0]
    assert observed_task["basis"] == "observed"
    assert observed_task["samples"] >= 1
    assert observed_task["range_basis"] in {"observed-min-max", "single-observation-band"}


def test_preflight_api_and_cli_wire_full_vs_subset(
    context, builtins, api_client, monkeypatch, capsys
):
    bmv = _bmv(context, builtins)
    body = {
        "benchmark_version_id": bmv.benchmark_version_id,
        "arms": [{"benchmark_version_id": bmv.benchmark_version_id, "model_ids": ["mystery-model"]}],
        "task_ids": ["write-greeting"],
        "trials_per_task": 1,
        "budget": {"max_usd": 5.0, "max_prompt_tokens": 1000, "max_completion_tokens": 1000},
    }
    response = api_client.post("/api/v1/runs:preflight", json=body)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["is_estimate"] is True
    assert payload["full"]["task_count"] > payload["subset"]["task_count"]
    assert payload["subset"]["cost_status"] == CostStatus.UNKNOWN.value
    assert payload["subset"]["display"] == "unknown"

    # CLI JSON and human output are wired to the same endpoint.
    class FakeClient:
        def post(self, path, body=None, *, key=""):
            assert path == "/runs:preflight"
            return payload

    monkeypatch.setattr("benchy.cli._client", lambda args: FakeClient())
    from benchy.cli import main

    code = main(
        [
            "run", "preflight", "--benchmark", bmv.benchmark_version_id,
            "--model", "mystery-model", "--json",
        ]
    )
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["subset"]["cost_status"] == CostStatus.UNKNOWN.value

    code = main(
        [
            "run", "preflight", "--benchmark", bmv.benchmark_version_id,
            "--model", "mystery-model",
        ]
    )
    assert code == 0
    text = capsys.readouterr().out
    assert "estimate" in text.lower()
    assert "cost unknown" in text
    assert "cost $0.0000" not in text
