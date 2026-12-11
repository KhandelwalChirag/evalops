"""OSS-015: model entitlement and latency preflight (deterministic transport)."""

from __future__ import annotations

import json

import pytest

from benchy.domain import (
    Benchmark,
    BenchmarkVersion,
    ModelEndpoint,
    ModelInfo,
    TaskDef,
)
from benchy.errors import PreflightFailed
from benchy.model_preflight import (
    FULL_RUN_TASK_COUNT,
    ModelPreflight,
    TransportResponse,
    pricing_metadata,
)
from benchy.states import RunStatus


SSE_BODY = "\n\n".join(
    [
        "data: "
        + json.dumps(
            {"choices": [{"index": 0, "delta": {"content": "tok "}, "finish_reason": None}]}
        ),
        "data: "
        + json.dumps(
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 16},
            }
        ),
        "data: [DONE]",
    ]
) + "\n\n"


def _sse_body(deltas, *, usage=None, finish_reason="stop") -> bytes:
    """Build an OpenAI-style SSE stream from explicit ``delta`` payloads."""
    lines = [
        "data: "
        + json.dumps(
            {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
        )
        for delta in deltas
    ]
    final = {"choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]}
    if usage is not None:
        final["usage"] = usage
    lines.append("data: " + json.dumps(final))
    lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode()


# An extended-thinking model: every delta carries reasoning and no ``content``,
# and the upstream ignores ``stream_options`` so no usage chunk arrives.
REASONING_ONLY_SSE_BODY = _sse_body(
    [
        {"role": "assistant", "reasoning_content": "Step one: read the prompt. "},
        {"reasoning_content": "Step two: count from one to twenty. "},
        {"reasoning_content": "Step three: answer with the list. "},
    ]
)

# A 200 response whose deltas carry neither content nor reasoning and no usage.
EMPTY_SSE_BODY = _sse_body([{"role": "assistant"}, {}, {"content": ""}])


class ScriptedTransport:
    """Routes calls by method/path and records exact requests."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def request(self, method, url, *, headers=None, body=None, timeout=15.0, stream=False):
        payload = json.loads(body.decode()) if body else {}
        call = {
            "method": method,
            "url": url,
            "headers": dict(headers or {}),
            "body": payload,
            "timeout": timeout,
            "stream": stream,
        }
        self.calls.append(call)
        return self.handler(call)


def _json_response(
    status: int = 200,
    payload: dict | None = None,
    *,
    elapsed_s: float = 0.05,
    first_byte_s: float = 0.02,
) -> TransportResponse:
    return TransportResponse(
        status=status,
        body=json.dumps(payload or {}).encode(),
        first_byte_s=first_byte_s,
        elapsed_s=elapsed_s,
    )


def _catalog(*models: str) -> TransportResponse:
    return _json_response(
        200,
        {"object": "list", "data": [{"id": model, "object": "model"} for model in models]},
    )


def _chat_ok() -> TransportResponse:
    return _json_response(
        200,
        {
            "id": "chatcmpl-test",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 8, "completion_tokens": 2},
        },
    )


def _latency_ok(first_byte_s: float = 0.25, elapsed_s: float = 2.25) -> TransportResponse:
    return TransportResponse(
        status=200,
        body=SSE_BODY.encode(),
        first_byte_s=first_byte_s,
        elapsed_s=elapsed_s,
    )


def _add_endpoint(
    context,
    *,
    model_id: str = "vendor/model",
    provider: str = "openai-compatible",
    base_url: str = "https://provider.test/v1",
    pricing: dict | None = None,
    model_pricing: dict | None = None,
):
    endpoint = ModelEndpoint(
        endpoint_id=f"mep_test_{model_id.replace('/', '_')}",
        project_id=context.project.project_id,
        provider=provider,
        base_url=base_url,
        api_key_ref="",
        label="preflight test",
        models=[
            ModelInfo(
                model_id=model_id,
                label=model_id,
                pricing=dict(model_pricing or {}),
            )
        ],
        pricing=dict(pricing or {}),
    )
    context.store.save_endpoint(endpoint)
    return context.store.resolve_model(
        f"{endpoint.endpoint_id}::{model_id}", context.project.project_id
    )


def _happy_handler(call):
    if call["method"] == "GET" and call["url"].endswith("/models"):
        return _catalog("vendor/model")
    if call["method"] == "POST":
        if call["body"].get("stream"):
            return _latency_ok()
        return _chat_ok()
    raise AssertionError(f"unexpected call {call}")


def test_preflight_pass_records_entitlement_latency_and_pricing(context):
    model = _add_endpoint(
        context,
        pricing={
            "known": True,
            "input_per_1m": 0,
            "output_per_1m": 0,
            "free_tier": True,
            "source": "manual",
        },
    )
    transport = ScriptedTransport(_happy_handler)
    result = ModelPreflight(context.settings, context.store, transport=transport).probe(
        model, task_count=12
    )

    assert result.verdict == "pass"
    assert result.ok is True
    assert result.failure_class == ""
    assert result.full_run is True
    assert result.entitlement == {"catalog_ok": True, "listed": True, "chat_ok": True}
    assert [check.name for check in result.checks] == ["catalog", "chat", "latency"]
    assert all(check.status == "pass" for check in result.checks)
    assert result.latency["ttft_ms"] == 250.0
    assert result.latency["tokens_per_second"] == 8.0
    assert result.latency["bounded"]["max_tokens"] == 128
    assert result.latency["band"]["ok"] is True
    assert result.pricing["known"] is True
    assert result.pricing["known_zero"] is True
    assert result.pricing["free_tier"] is True

    # The bounded long request is a real streamed request with a token cap.
    latency_call = transport.calls[-1]
    assert latency_call["stream"] is True
    assert latency_call["body"]["max_tokens"] == 128
    assert len(latency_call["body"]["messages"][0]["content"]) > 3000

    # Metadata is stored where known; unknown prices are not invented.
    stored = context.store.get_endpoint(model.endpoint_id)
    assert stored.rate_limits["preflight"]["verdict"] == "pass"
    assert stored.rate_limits["preflight"]["latency"]["tokens_per_second"] == 8.0
    assert stored.models[0].pricing["free_tier"] is True


def test_unknown_price_is_not_claimed_free(context):
    model = _add_endpoint(context)
    result = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(_happy_handler)
    ).probe(model)
    assert result.verdict == "pass"
    assert result.pricing["known"] is False
    assert result.pricing["free_tier"] is None
    assert result.pricing["known_zero"] is False
    stored = context.store.get_endpoint(model.endpoint_id)
    assert "free_tier" not in stored.models[0].pricing


@pytest.mark.parametrize(
    "status, failure_class",
    [(401, "unauthorized"), (403, "forbidden"), (404, "not_found")],
)
def test_entitlement_failures_are_recorded_honestly(context, status, failure_class):
    model = _add_endpoint(context)

    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/model")
        return _json_response(status, {"error": {"message": "denied"}})

    result = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(handler)
    ).probe(model, task_count=12)

    assert result.verdict == "fail"
    assert result.ok is False
    assert result.failure_class == failure_class
    assert f"HTTP {status}" in result.reason
    assert result.entitlement["chat_ok"] is False
    chat = next(check for check in result.checks if check.name == "chat")
    assert chat.status == "fail"
    assert chat.http_status == status
    latency = next(check for check in result.checks if check.name == "latency")
    assert latency.status == "skipped"


def test_catalog_401_is_an_entitlement_failure_without_a_chat_call(context):
    model = _add_endpoint(context)
    transport = ScriptedTransport(
        lambda call: _json_response(401, {"error": {"message": "bad key"}})
    )
    result = ModelPreflight(context.settings, context.store, transport=transport).probe(model)

    assert result.verdict == "fail"
    assert result.failure_class == "unauthorized"
    assert "HTTP 401" in result.reason
    assert [call["method"] for call in transport.calls] == ["GET"]


def test_timeout_is_recorded_as_a_timeout_not_a_model_failure(context):
    model = _add_endpoint(context)

    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/model")
        raise TimeoutError("upstream timed out")

    result = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(handler)
    ).probe(model, task_count=12)

    assert result.verdict == "fail"
    assert result.failure_class == "timeout"
    assert "timeout" in result.reason.lower()
    chat = next(check for check in result.checks if check.name == "chat")
    assert chat.status == "fail"


def test_model_missing_from_catalog_fails_even_when_chat_answers(context):
    model = _add_endpoint(context)

    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/other-model")
        if call["body"].get("stream"):
            return _latency_ok()
        return _chat_ok()

    result = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(handler)
    ).probe(model, task_count=12)

    assert result.verdict == "fail"
    assert result.failure_class == "model_not_listed"
    assert "does not list vendor/model" in result.reason
    assert result.entitlement["chat_ok"] is True


def test_latency_below_band_warns_but_does_not_fail(context):
    model = _add_endpoint(context)

    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/model")
        if call["body"].get("stream"):
            # TTFT 12 s and 10 tokens over 8 s => 1.25 tok/s.
            return _latency_ok(first_byte_s=12.0, elapsed_s=20.0)
        return _chat_ok()

    result = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(handler)
    ).probe(model, task_count=12)

    assert result.verdict == "warn"
    assert result.ok is True
    assert result.below_band is True
    assert result.failure_class == ""
    assert result.latency["band"]["ok"] is False
    assert any("below the testable band" in warning for warning in result.warnings)
    assert "TTFT 12000 ms" in result.reason


# ---------------------------------------------------------------------------
# Reasoning models, usage accounting, and unmeasurable samples (F4)
# ---------------------------------------------------------------------------


def test_reasoning_only_stream_is_measured_and_not_below_band(context):
    """A thinking model fills ``reasoning_content``; that is generated output."""
    model = _add_endpoint(context)

    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/model")
        if call["body"].get("stream"):
            return TransportResponse(
                status=200,
                body=REASONING_ONLY_SSE_BODY,
                first_byte_s=0.5,
                elapsed_s=2.5,
            )
        return _chat_ok()

    transport = ScriptedTransport(handler)
    result = ModelPreflight(
        context.settings, context.store, transport=transport
    ).probe(model, task_count=12)

    assert result.verdict == "pass"
    assert result.below_band is False
    assert result.latency["measured"] is True
    assert result.latency["tokens_per_second"] > 0
    assert result.latency["band"]["ok"] is True
    assert "below the testable band" not in result.reason
    latency = next(check for check in result.checks if check.name == "latency")
    assert latency.status == "pass"
    assert "0.00 tok/s" not in latency.detail

    # The probe asks for usage the same way the gateway does.
    assert transport.calls[-1]["body"]["stream_options"] == {"include_usage": True}


def test_stream_without_usage_or_countable_tokens_is_unmeasurable(context):
    """A 200 with nothing to count is unmeasurable, never 0.00 tok/s."""
    model = _add_endpoint(context)

    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/model")
        if call["body"].get("stream"):
            return TransportResponse(
                status=200,
                body=EMPTY_SSE_BODY,
                first_byte_s=0.3,
                elapsed_s=1.0,
            )
        return _chat_ok()

    result = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(handler)
    ).probe(model, task_count=12)

    assert result.latency["measured"] is False
    assert result.latency["unmeasurable"] is True
    assert "unmeasurable" in result.latency["reason"]
    assert result.latency.get("tokens_per_second") is None
    assert result.below_band is False
    assert "below the testable band" not in result.reason
    assert "0.00 tok/s" not in result.reason
    latency = next(check for check in result.checks if check.name == "latency")
    assert latency.status == "skipped"
    assert "unmeasurable" in latency.detail

    stored = context.store.get_endpoint(model.endpoint_id)
    assert stored.rate_limits["preflight"]["latency"]["unmeasurable"] is True


def test_upstream_rejecting_stream_options_is_retried_once_as_a_stream(context):
    """An upstream that predates ``stream_options`` is retried as a stream."""
    model = _add_endpoint(context)
    transport = ScriptedTransport(
        lambda call: (
            _catalog("vendor/model")
            if call["method"] == "GET"
            else (
                _json_response(400, {"error": {"message": "unknown field stream_options"}})
                if call["body"].get("stream") and "stream_options" in call["body"]
                else (_latency_ok() if call["body"].get("stream") else _chat_ok())
            )
        )
    )

    result = ModelPreflight(
        context.settings, context.store, transport=transport
    ).probe(model, task_count=12)

    assert result.verdict == "pass"
    assert result.latency["streamed"] is True
    assert result.latency["tokens_per_second"] == 8.0
    assert result.latency["bounded"]["stream_options"] is False

    stream_calls = [call for call in transport.calls if call["body"].get("stream")]
    assert len(stream_calls) == 2
    assert stream_calls[0]["body"]["stream_options"] == {"include_usage": True}
    assert "stream_options" not in stream_calls[1]["body"]


def test_buffered_fallback_reports_whole_request_throughput(context):
    """A provider that rejects streaming still yields an honest throughput."""
    model = _add_endpoint(context)

    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/model")
        if call["body"].get("stream"):
            return _json_response(400, {"error": {"message": "streaming unsupported"}})
        if len(call["body"]["messages"][0]["content"]) > 3000:
            return _json_response(
                200,
                {
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "1 2 3 4 5"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 900, "completion_tokens": 20},
                },
                first_byte_s=0.05,
                elapsed_s=2.0,
            )
        return _chat_ok()

    result = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(handler)
    ).probe(model, task_count=12)

    assert result.verdict == "pass"
    assert result.latency["streamed"] is False
    assert result.latency["ttft_estimated"] is True
    assert result.latency["ttft_ms"] == 2000.0
    assert result.latency["tokens_per_second"] == 10.0
    assert result.latency["completion_tokens"] == 20


def test_latency_probe_http_error_still_fails(context):
    """A non-200 latency probe is unchanged: it fails, it is not unmeasurable."""
    model = _add_endpoint(context)

    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/model")
        if call["body"].get("stream"):
            return _json_response(500, {"error": {"message": "upstream exploded"}})
        return _chat_ok()

    result = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(handler)
    ).probe(model, task_count=12)

    assert result.verdict == "fail"
    assert result.failure_class == "provider_error"
    latency = next(check for check in result.checks if check.name == "latency")
    assert latency.status == "fail"
    assert "unmeasurable" not in latency.detail


def test_catalog_404_is_disclosed_and_chat_still_probed(context):
    model = _add_endpoint(context)

    def handler(call):
        if call["method"] == "GET":
            return _json_response(404, {"error": {"message": "no catalog"}})
        if call["body"].get("stream"):
            return _latency_ok()
        return _chat_ok()

    result = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(handler)
    ).probe(model)

    assert result.verdict == "warn"
    assert result.ok is True
    assert result.entitlement["catalog_ok"] is False
    assert result.entitlement["chat_ok"] is True
    catalog = next(check for check in result.checks if check.name == "catalog")
    assert catalog.status == "warn"
    assert catalog.http_status == 404
    assert any("no /models catalog" in warning for warning in result.warnings)


def test_transport_that_raises_httperror_is_normalised(context):
    import urllib.error

    model = _add_endpoint(context)

    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/model")
        raise urllib.error.HTTPError(
            "https://provider.test/v1/chat/completions",
            401,
            "Unauthorized",
            {},
            None,
        )

    result = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(handler)
    ).probe(model)
    assert result.verdict == "fail"
    assert result.failure_class == "unauthorized"
    assert "HTTP 401" in result.reason


def test_fixture_provider_passes_without_a_live_probe(context):
    model = context.store.resolve_model("fixture-model", context.project.project_id)
    transport = ScriptedTransport(lambda call: (_ for _ in ()).throw(AssertionError("no HTTP")))
    result = ModelPreflight(context.settings, context.store, transport=transport).probe(
        model, task_count=12
    )
    assert result.verdict == "pass"
    assert result.entitlement["fixture"] is True
    assert result.latency["measured"] is False
    assert transport.calls == []


def test_pricing_metadata_distinguishes_free_from_unknown():
    unknown = pricing_metadata({})
    assert unknown["known"] is False and unknown["free_tier"] is None
    free = pricing_metadata(
        {
            "known": True,
            "input_per_1m": 0,
            "output_per_1m": 0,
            "tier": "free",
            "source": "nim-free-tier",
        }
    )
    assert free["known_zero"] is True
    assert free["free_tier"] is True
    assert free["free_tier_source"] == "nim-free-tier"


# ---------------------------------------------------------------------------
# Run-start enforcement: full refused, subset proceeds with a warning
# ---------------------------------------------------------------------------


def _twelve_task_benchmark(context):
    project_id = context.project.project_id
    benchmark = Benchmark(
        benchmark_id="bmk_preflight_twelve",
        project_id=project_id,
        name="preflight-twelve",
        version="1.0.0",
        source=f"local:{project_id}/preflight-twelve",
        license="MIT",
    )
    context.store.save_benchmark(benchmark)
    tasks = [
        TaskDef(
            task_id=f"preflight-task-{index:02d}",
            benchmark_version_id="",
            instruction="Write ok.txt containing ok.",
            environment={"files": {"README.md": "preflight"}},
            verification={"mode": "artifact", "command": "python verify.py"},
            resources={"cpus": 1.0, "memory_mb": 128, "disk_mb": 64},
            metadata={"simulate": {"agent": "pass", "calls": 1}},
        )
        for index in range(FULL_RUN_TASK_COUNT)
    ]
    version = BenchmarkVersion(
        benchmark_version_id="",
        benchmark_id=benchmark.benchmark_id,
        version="1.0.0",
        digest="",
        verifier_mode="artifact",
        tasks=tasks,
        requirements={},
        provenance={"source": "local:test", "license": "MIT"},
        health="healthy",
    )
    secrets = {
        task.task_id: {"verifier_files": {"verify.py": "print('PASS')"}}
        for task in version.tasks
    }
    context.store.save_benchmark_version(version, secrets)
    return version


def _create_preflight_run(context, frozen_harness, version, *, task_ids, metadata=None):
    model = _add_endpoint(context, model_id="vendor/blocked")
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=frozen_harness.manifest_id,
        arms=[{"benchmark_version_id": version.benchmark_version_id, "model_ids": [model.model_id]}],
        benchmark_version_id=version.benchmark_version_id,
        task_ids=task_ids,
        trials_per_task=1,
        budget={"max_usd": 5.0, "max_prompt_tokens": 500_000},
        concurrency={"max_trials": 2, "max_per_node": 2},
        verification={"repeats": 2},
        metadata=metadata or {},
    )
    context.runs.plan(run.run_id)
    return run


def _blocked_preflight(context):
    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/blocked")
        return _json_response(403, {"error": {"message": "not entitled"}})

    return ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(handler)
    )


def test_full_run_is_refused_when_the_model_cannot_answer(
    context, frozen_harness
):
    version = _twelve_task_benchmark(context)
    run = _create_preflight_run(
        context, frozen_harness, version, task_ids=version.task_ids
    )
    context.runs.preflight = _blocked_preflight(context)

    with pytest.raises(PreflightFailed) as excinfo:
        context.runs.start(run.run_id, reason="test")

    error = excinfo.value
    assert error.code == "MODEL_PREFLIGHT_FAILED"
    assert error.status == 422
    assert error.fields["failure_class"] == "forbidden"
    assert error.fields["task_count"] == str(FULL_RUN_TASK_COUNT)
    assert "full run" in error.detail.lower()
    assert "subset" in error.detail.lower()

    stored = context.store.get_run(run.run_id)
    assert stored.status is RunStatus.PLANNED
    assert context.store.list_trials(run.run_id) == []
    assert stored.recovery["preflight"][0]["verdict"] == "fail"
    assert stored.recovery["preflight_required"] is True


def test_subset_run_proceeds_with_a_recorded_preflight_warning(
    context, frozen_harness
):
    version = _twelve_task_benchmark(context)
    run = _create_preflight_run(
        context, frozen_harness, version, task_ids=version.task_ids[:1]
    )
    context.runs.preflight = _blocked_preflight(context)

    started = context.runs.start(run.run_id, reason="subset diagnostic")

    assert started.status is RunStatus.QUEUED
    assert len(context.store.list_trials(run.run_id)) == 1
    recovery = started.recovery
    assert recovery["preflight_required"] is False
    assert recovery["preflight"][0]["verdict"] == "fail"
    assert recovery["preflight"][0]["failure_class"] == "forbidden"
    assert recovery["preflight_warnings"] == []

    events = context.store.list_events(run.run_id, kind="run.preflight")
    assert len(events) == 1
    assert events[0].data["full_run"] is False
    assert events[0].data["verdicts"][0]["verdict"] == "fail"
    # A subset may proceed, but the event is explicit that the model is broken.
    assert events[0].data["verdicts"][0]["failure_class"] == "forbidden"


def test_explicit_subset_scope_proceeds_even_with_twelve_tasks(
    context, frozen_harness
):
    version = _twelve_task_benchmark(context)
    run = _create_preflight_run(
        context,
        frozen_harness,
        version,
        task_ids=version.task_ids,
        metadata={"scope": "subset"},
    )
    context.runs.preflight = _blocked_preflight(context)

    started = context.runs.start(run.run_id, reason="explicit subset scope")

    assert started.status is RunStatus.QUEUED
    assert started.recovery["preflight_required"] is False
    assert started.recovery["preflight"][0]["verdict"] == "fail"


def test_below_band_warning_is_recorded_on_a_full_run(context, frozen_harness):
    version = _twelve_task_benchmark(context)
    run = _create_preflight_run(
        context, frozen_harness, version, task_ids=version.task_ids
    )

    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/blocked")
        if call["body"].get("stream"):
            return _latency_ok(first_byte_s=15.0, elapsed_s=25.0)
        return _chat_ok()

    context.runs.preflight = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(handler)
    )
    started = context.runs.start(run.run_id, reason="slow but answers")

    assert started.status is RunStatus.QUEUED
    assert started.recovery["preflight_required"] is True
    assert started.recovery["preflight"][0]["verdict"] == "warn"
    assert started.recovery["preflight_warnings"]
    assert "below the testable band" in started.recovery["preflight_warnings"][0]


def test_reasoning_model_full_run_is_not_warned_about_zero_tokens(
    context, frozen_harness
):
    """The observed defect: a working thinking model must not warn at run start."""
    version = _twelve_task_benchmark(context)
    run = _create_preflight_run(
        context, frozen_harness, version, task_ids=version.task_ids
    )

    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/blocked")
        if call["body"].get("stream"):
            return TransportResponse(
                status=200,
                body=REASONING_ONLY_SSE_BODY,
                first_byte_s=0.4,
                elapsed_s=3.0,
            )
        return _chat_ok()

    context.runs.preflight = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(handler)
    )
    started = context.runs.start(run.run_id, reason="reasoning model")

    assert started.status is RunStatus.QUEUED
    assert started.recovery["preflight_warnings"] == []
    result = started.recovery["preflight"][0]
    assert result["verdict"] == "pass"
    assert result["below_band"] is False
    assert result["latency"]["measured"] is True
    assert result["latency"]["tokens_per_second"] > 0
    assert "0.00 tok/s" not in result["reason"]

    events = context.store.list_events(run.run_id, kind="run.preflight")
    assert events[0].data["warnings"] == []
    assert events[0].data["verdicts"][0]["verdict"] == "pass"


# ---------------------------------------------------------------------------
# API surface
# ---------------------------------------------------------------------------


def test_api_preflight_route_returns_a_verdict(api_client):
    response = api_client.post(
        "/api/v1/models:preflight",
        json={"model_ref": "fixture-model", "task_count": 12},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["verdict"] == "pass"
    assert payload["ok"] is True
    assert payload["full_run"] is True
    assert payload["entitlement"]["fixture"] is True
    assert [check["name"] for check in payload["checks"]] == [
        "catalog",
        "chat",
        "latency",
    ]


def test_api_preflight_route_rejects_unknown_model(api_client):
    response = api_client.post(
        "/api/v1/models:preflight", json={"model_ref": "does-not-exist"}
    )
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"
