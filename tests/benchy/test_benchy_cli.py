from __future__ import annotations

import json
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from benchy.cli import main
from benchy.demo import wait_for_run


@contextmanager
def _serve_api(context):
    import uvicorn

    from benchy.api import create_app

    app = create_app(context.settings, context=context, start_worker=True)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    assert server.started
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def api_server(context):
    with _serve_api(context) as url:
        yield url


def test_cli_version_and_init(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    capsys.readouterr()
    code = main(["init", "--home", str(tmp_path / "home"), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["runtime"] in {"process", "docker"}
    assert payload["project_id"].startswith("proj_")


def test_cli_demo_and_offline_verify(tmp_path, capsys, monkeypatch):
    # Keep the acceptance demo offline and deterministic. Runtime=auto may pick
    # Docker, whose host-gateway networking is not part of this test's contract.
    monkeypatch.setenv("BENCHY_RUNTIME", "simulated")
    home = str(tmp_path / "home")
    code = main(["demo", "--home", home, "--json", "--timeout", "90"])
    assert code == 0, capsys.readouterr()
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "COMPLETED"
    bundle = payload["bundle"]["path"]
    assert payload["verify"]["ok"] is True
    code = main(["verify", bundle, "--home", home, "--json"])
    assert code == 0
    verify = json.loads(capsys.readouterr().out)
    assert verify["ok"] is True
    assert verify["artifacts_checked"] > 5


def test_cli_run_start_wait_and_ci_against_api(tmp_path, frozen_harness, builtins, context):
    import uvicorn

    from benchy.api import create_app

    app = create_app(context.settings, context=context, start_worker=True)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    assert server.started
    port = server.servers[0].sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    try:
        code = main(
            [
                "run", "start", "--url", url,
                "--harness", frozen_harness.manifest_id,
                "--benchmark", builtins["terminal_bench"].benchmark_version_id,
                "--tasks", "write-greeting",
                "--model", "fixture-model",
                "--wait", "--json", "--timeout", "60",
            ]
        )
        assert code == 0
        # The run is durable: list it through the API and gate it in CI mode.
        import urllib.request

        with urllib.request.urlopen(url + "/api/v1/runs?limit=1") as response:
            run_id = json.loads(response.read())["items"][0]["run_id"]
        assert main(["ci", "--url", url, run_id, "--json"]) == 0
        assert main(["health", "--url", url, "--json"]) == 0
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_cli_run_start_wait_json_stdout_is_one_document(api_server, frozen_harness, builtins, capsys):
    code = main(
        [
            "run", "start", "--url", api_server,
            "--harness", frozen_harness.manifest_id,
            "--benchmark", builtins["terminal_bench"].benchmark_version_id,
            "--tasks", "write-greeting",
            "--model", "fixture-model",
            "--wait", "--verify", "--json", "--timeout", "60",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads(captured.out)
    assert payload["run"]["status"] == "COMPLETED"
    assert payload["verify"]["ok"] is True
    assert payload["report"]["denominator"]["scored"] == 1
    # Event logs are redirected to stderr when --json is set.
    assert "QUEUED" not in captured.out


def test_cli_run_report_formats_and_out(api_server, context, run_factory, tmp_path, capsys):
    run = run_factory(tasks=["write-greeting"])
    wait_for_run(context, run.run_id, timeout_s=60)
    report = context.store.get_report(run.run_id)
    assert report["md"] and report["html"] and report["json"]

    assert main(["run", "report", "--url", api_server, run.run_id, "--format", "md"]) == 0
    assert capsys.readouterr().out == report["md"]

    assert main(["run", "report", "--url", api_server, run.run_id, "--format", "html"]) == 0
    assert capsys.readouterr().out == report["html"]

    assert main(["run", "report", "--url", api_server, run.run_id, "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["denominator"]["scored"] == 1

    md_path = tmp_path / "report.md"
    assert main(["run", "report", "--url", api_server, run.run_id, "--format", "md", "--out", str(md_path)]) == 0
    assert md_path.read_text() == report["md"]
    assert capsys.readouterr().out.strip() == str(md_path)

    html_path = tmp_path / "report.html"
    assert main(["run", "report", "--url", api_server, run.run_id, "--format", "html", "--out", str(html_path)]) == 0
    assert html_path.read_text() == report["html"]
    assert capsys.readouterr().out.strip() == str(html_path)

    json_path = tmp_path / "report.json"
    assert main(["run", "report", "--url", api_server, run.run_id, "--format", "json", "--out", str(json_path)]) == 0
    assert json.loads(json_path.read_text())["denominator"]["scored"] == 1
    assert capsys.readouterr().out.strip() == str(json_path)


def test_cli_models_preflight_pass_and_unknown_model(api_server, capsys):
    assert main(
        [
            "models", "preflight", "--url", api_server,
            "fixture-model", "--tasks", "12", "--json",
        ]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "pass"
    assert payload["full_run"] is True
    assert payload["entitlement"]["fixture"] is True

    # An unresolvable model is an API 404, i.e. a usage/infra error for the CLI.
    assert main(["models", "preflight", "--url", api_server, "does-not-exist"]) == 2
    assert "model not found" in capsys.readouterr().err


def test_cli_models_preflight_exit_code_reflects_a_broken_model(context, capsys):
    from benchy.domain import ModelEndpoint, ModelInfo
    from benchy.preflight import ModelPreflight, TransportResponse

    endpoint = ModelEndpoint(
        endpoint_id="mep_cli_blocked",
        project_id=context.project.project_id,
        provider="openai-compatible",
        base_url="https://provider.test/v1",
        api_key_ref="",
        label="cli blocked",
        models=[ModelInfo(model_id="vendor/blocked", label="blocked")],
    )
    context.store.save_endpoint(endpoint)

    def handler(call):
        if call["method"] == "GET":
            return TransportResponse(
                status=200,
                body=json.dumps(
                    {"data": [{"id": "vendor/blocked", "object": "model"}]}
                ).encode(),
                first_byte_s=0.01,
                elapsed_s=0.02,
            )
        return TransportResponse(
            status=403, body=b'{"error":{"message":"denied"}}', first_byte_s=0.01,
            elapsed_s=0.02,
        )

    class _Transport:
        def request(self, *args, **kwargs):
            call = {"method": args[0], "url": args[1], "body": kwargs.get("body")}
            return handler(call)

    context.preflight = ModelPreflight(
        context.settings, context.store, transport=_Transport()
    )
    with _serve_api(context) as url:
        code = main(
            [
                "models", "preflight", "--url", url,
                "vendor/blocked", "--tasks", "12", "--json",
            ]
        )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "fail"
    assert payload["failure_class"] == "forbidden"
