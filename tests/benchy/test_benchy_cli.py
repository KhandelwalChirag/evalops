from __future__ import annotations

import json
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from benchy.cli import EXIT_USAGE, build_parser, cmd_handoff_evaluate, main
from benchy.demo import wait_for_run
from benchy.domain import Trial
from benchy.errors import NotFound
from benchy.states import RunStatus, TrialState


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
    printed = capsys.readouterr().out
    assert printed.startswith("benchy ")
    # The release alone cannot answer "which code is this" (t_de977a4d).
    assert "commit " in printed or "unstamped build" in printed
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


def _old_terminal_run(context, run_factory):
    run = run_factory(tasks=["write-greeting"], start=False)
    context.store.set_run_status(run.run_id, "CANCELLED")
    with context.store._tx() as conn:
        conn.execute(
            "UPDATE runs SET created_at=1.0, updated_at=1.0, finished_at=1.0 WHERE run_id=?",
            (run.run_id,),
        )
    return context.store.get_run(run.run_id)


def _no_docker():
    class _Docker:
        def containers(self):
            return []

        def images(self):
            return []

    return _Docker()


def test_cli_clean_dry_run_refusal_and_real_cleanup(
    settings, context, run_factory, capsys, monkeypatch
):
    import benchy.retention as retention

    monkeypatch.setattr(retention, "default_docker_inventory", _no_docker)
    stale = _old_terminal_run(context, run_factory)
    home = str(settings.home)
    args = [
        "clean",
        "--home",
        home,
        "--runs",
        "--artifacts",
        "--older-than",
        "0s",
        "--keep-last",
        "0",
    ]

    assert main([*args, "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] is True
    assert stale.run_id in plan["runs"]["delete_ids"]
    assert plan["runs"]["deleted"] == []
    assert context.store.get_run(stale.run_id).run_id == stale.run_id

    # Non-interactive real cleanup without --yes is refused, not performed.
    assert main(args) == 2
    captured = capsys.readouterr()
    assert "refusing to delete without confirmation" in captured.err
    assert context.store.get_run(stale.run_id).run_id == stale.run_id

    assert main([*args, "--yes", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["dry_run"] is False
    assert result["runs"]["deleted"]
    with pytest.raises(NotFound):
        context.store.get_run(stale.run_id)


def test_cli_clean_docker_scopes_respect_ownership(settings, capsys, monkeypatch):
    import benchy.retention as retention

    class _Docker:
        def __init__(self):
            self.removed_containers = []
            self.removed_images = []

        def containers(self):
            return [
                {
                    "id": "c-owned",
                    "name": "benchy-agent-dead",
                    "state": "exited",
                    "labels": {"benchy.managed": "true"},
                    "created_at": 1.0,
                },
                {
                    "id": "c-foreign",
                    "name": "postgres",
                    "state": "exited",
                    "labels": {},
                    "created_at": 1.0,
                },
            ]

        def images(self):
            return [
                {
                    "id": "sha256:owned",
                    "repo_tags": ["benchy-harness-x:latest"],
                    "created_at": 1.0,
                    "labels": {},
                },
                {
                    "id": "sha256:base",
                    "repo_tags": ["python:3.12-slim"],
                    "created_at": 1.0,
                    "labels": {},
                },
            ]

        def image_in_use(self, image_id):
            return False

        def remove_container(self, container_id):
            self.removed_containers.append(container_id)
            return True

        def remove_image(self, image_id):
            self.removed_images.append(image_id)
            return True

    docker = _Docker()
    monkeypatch.setattr(retention, "default_docker_inventory", lambda: docker)
    code = main(
        [
            "clean",
            "--home",
            str(settings.home),
            "--images",
            "--containers",
            "--older-than",
            "0s",
            "--keep-last",
            "0",
            "--yes",
            "--json",
        ]
    )
    assert code == 0, capsys.readouterr()
    payload = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in payload["containers"]["deleted"]] == ["c-owned"]
    assert [item["id"] for item in payload["images"]["deleted"]] == ["sha256:owned"]
    assert payload["containers"]["ignored"] == 1
    assert payload["images"]["ignored"] == 1
    assert docker.removed_containers == ["c-owned"]
    assert docker.removed_images == ["sha256:owned"]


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


def test_cli_run_show_default_is_a_human_summary_and_json_is_the_payload(
    api_server, context, run_factory, capsys
):
    """`run show` is the evidence step: readable by default, `--json` for machines.

    The card this guards: the flag used to be a no-op because ``_print`` dumps
    JSON for any dict in both branches, so a user inspecting a finished run got
    ~150 lines of JSON where the docs promised a summary.
    """
    run = run_factory(tasks=["write-greeting"])
    wait_for_run(context, run.run_id, timeout_s=60)
    sealed = context.store.get_run(run.run_id)
    bundle = (sealed.recovery or {}).get("bundle") or {}
    assert bundle.get("verified") is True and bundle.get("digest")

    assert (
        main(
            [
                "run", "show", "--url", api_server, run.run_id,
                "--home", str(context.settings.home),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    # A summary, not the API document.
    assert not out.lstrip().startswith("{"), out
    assert f"run        {run.run_id}" in out
    assert "status     COMPLETED" in out
    assert "1/1 scored" in out and "100.0%" in out
    assert bundle["path"] in out
    assert bundle["digest"] in out
    # Where to read the evidence from here.
    assert f"benchy run report {run.run_id}" in out
    assert "events.jsonl" in out
    assert len(out.splitlines()) <= 15, out

    # `--json` still carries the whole run projection, unchanged.
    assert main(["run", "show", "--url", api_server, run.run_id, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run_id"] == run.run_id
    assert payload["status"] == "COMPLETED"
    assert payload["summary"]["denominator"]["scored"] == 1
    assert payload["bundle"]["digest"] == bundle["digest"]


def test_cli_run_show_unsealed_run_says_so_instead_of_scoring(api_server, run_factory, capsys):
    """A run with no sealed report has no denominator; the summary must not imply one."""
    run = run_factory(tasks=["write-greeting"], start=False)

    assert main(["run", "show", "--url", api_server, run.run_id]) == 0
    out = capsys.readouterr().out
    assert not out.lstrip().startswith("{"), out
    assert f"run        {run.run_id}" in out
    assert "score      not sealed yet" in out
    assert "bundle     not sealed yet" in out
    assert "0/0 scored" in out


def test_cli_run_verify_default_is_a_verdict_and_json_is_the_payload(
    api_server, context, run_factory, capsys
):
    """`run verify` prints the evidence verdict; the verifier document is `--json`.

    Before the card: the default and ``--json`` both dumped the API document,
    because ``_print`` serialises any dict in both branches, so the help text's
    "machine-readable JSON output" described the only output there was.
    """
    run = run_factory(tasks=["write-greeting"])
    wait_for_run(context, run.run_id, timeout_s=60)
    bundle = (context.store.get_run(run.run_id).recovery or {}).get("bundle") or {}
    assert bundle.get("verified") is True and bundle.get("path")

    assert main(["run", "verify", "--url", api_server, run.run_id]) == 0
    out = capsys.readouterr().out
    assert not out.lstrip().startswith("{"), out
    assert f"{'run':<10} {run.run_id}" in out
    assert f"{'evidence':<10} OK {bundle['path']}" in out
    assert len(out.splitlines()) <= 6, out

    # `--json` is still the exact verifier document, unchanged.
    assert main(["run", "verify", "--url", api_server, run.run_id, "--json"]) == 0
    raw = capsys.readouterr().out
    payload = json.loads(raw)
    assert raw == json.dumps(payload, indent=2, sort_keys=True) + "\n"
    assert payload["run_id"] == run.run_id
    assert payload["ok"] is True and payload["path"] == bundle["path"]
    assert payload["artifacts_checked"] >= 1 and payload["manifest_digest"]


def _held_run(context, run):
    """Park a run in RUNNING with one in-flight trial so the worker leaves it alone.

    The worker claims only PENDING trials and only seals a RUNNING run whose
    trials are all terminal; a VERIFYING trial with no lease is neither, so the
    row stays where the test put it and each answer is the command's own.
    """
    trial = Trial(
        trial_id=f"trial_{run.run_id}_hold",
        run_id=run.run_id,
        task_id=run.spec.task_ids[0],
        model_id="fixture-model",
        trial_index=0,
        benchmark_version_id=run.spec.arms[0].benchmark_version_id,
        state=TrialState.VERIFYING,
    )
    context.store.add_trials(run.run_id, [trial])
    context.store.set_run_status(run.run_id, RunStatus.RUNNING)


def test_cli_run_lifecycle_default_is_a_summary_and_json_is_the_payload(
    api_server, context, run_factory, capsys
):
    """pause/resume/cancel/retry print action + run + status, not the projection."""
    run = run_factory(tasks=["write-greeting"], start=False)
    _held_run(context, run)

    assert main(["run", "pause", "--url", api_server, run.run_id]) == 0
    out = capsys.readouterr().out
    assert out.splitlines() == [
        f"{'action':<10} pause",
        f"{'run':<10} {run.run_id}",
        f"{'status':<10} PAUSED",
    ], out

    # `--json` still carries the whole run projection (the idempotency key
    # replays the pause answer, so the document is stable).
    assert main(["run", "pause", "--url", api_server, run.run_id, "--json"]) == 0
    raw = capsys.readouterr().out
    payload = json.loads(raw)
    assert raw == json.dumps(payload, indent=2, sort_keys=True) + "\n"
    assert payload["run_id"] == run.run_id and payload["status"] == "PAUSED"
    assert payload["spec"] and payload["totals"]  # the whole run, not the summary

    assert main(["run", "resume", "--url", api_server, run.run_id]) == 0
    out = capsys.readouterr().out
    assert f"{'action':<10} resume" in out and f"{'status':<10} QUEUED" in out
    assert not out.lstrip().startswith("{"), out

    # A paused run is neither claimed nor finalized by the worker, so cancel's
    # answer is stable (a run mid-cancel briefly looks terminal to the worker's
    # finalizer, a race no display test should ride).
    cancelled = run_factory(tasks=["write-greeting"], start=False)
    context.store.set_run_status(cancelled.run_id, RunStatus.PAUSED)
    assert main(["run", "cancel", "--url", api_server, cancelled.run_id]) == 0
    out = capsys.readouterr().out
    assert f"{'action':<10} cancel" in out and f"{'status':<10} CANCELLED" in out
    assert not out.lstrip().startswith("{"), out

    done = run_factory(tasks=["write-greeting"])
    wait_for_run(context, done.run_id, timeout_s=60)
    trial_id = context.store.list_trials(done.run_id)[0].trial_id
    retry = ["run", "retry", "--url", api_server, done.run_id, "--trial-id", trial_id]
    assert main(retry) == 0
    out = capsys.readouterr().out
    assert not out.lstrip().startswith("{"), out
    assert f"{'action':<10} retry" in out and f"{'trial':<10} {trial_id}" in out
    assert f"{'run':<10} {done.run_id}" in out and len(out.splitlines()) == 4, out
    # The worker may claim the re-opened trial before the answer is serialised,
    # so only the fact that the run is live again is stable here.
    status = next(line.split()[1] for line in out.splitlines() if line.startswith("status"))
    assert status in {"QUEUED", "RUNNING", "COMPLETED"}

    assert main([*retry, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run_id"] == done.run_id and payload["spec"] and payload["totals"]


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
    from benchy.model_preflight import ModelPreflight, TransportResponse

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


def test_cli_models_test_connection_classifies_failure_and_success(context, capsys, monkeypatch):
    from benchy.domain import ModelEndpoint, ModelInfo
    from benchy.model_preflight import ModelPreflight, TransportResponse

    secret = "sk-cli-" + "C" * 32
    monkeypatch.setenv("BENCHY_CLI_PROVIDER_KEY", secret)
    endpoint = ModelEndpoint(
        endpoint_id="mep_cli_connection",
        project_id=context.project.project_id,
        provider="openai-compatible",
        base_url="https://provider.test/v1",
        api_key_ref="env://BENCHY_CLI_PROVIDER_KEY",
        label="cli connection",
        models=[ModelInfo(model_id="vendor/model", label="model")],
    )
    context.store.save_endpoint(endpoint)

    class _Transport:
        def __init__(self, status_for_chat=None):
            self.status_for_chat = status_for_chat

        def request(self, *args, **kwargs):
            method, url = args[0], args[1]
            if method == "GET":
                return TransportResponse(
                    status=200,
                    body=json.dumps({"data": [{"id": "vendor/model"}]}).encode(),
                    first_byte_s=0.01,
                    elapsed_s=0.02,
                )
            if self.status_for_chat:
                return TransportResponse(
                    status=self.status_for_chat,
                    body=b'{"error":{"message":"denied"}}',
                    first_byte_s=0.01,
                    elapsed_s=0.02,
                )
            return TransportResponse(
                status=200,
                body=json.dumps(
                    {"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}
                ).encode(),
                first_byte_s=0.01,
                elapsed_s=0.02,
            )

    context.preflight = ModelPreflight(
        context.settings, context.store, transport=_Transport(status_for_chat=401)
    )
    with _serve_api(context) as url:
        code = main(
            [
                "models", "test-connection", "--url", url,
                "--endpoint-id", endpoint.endpoint_id, "--json",
            ]
        )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["failure_class"] == "unauthorized"
    assert payload["http_status"] == 401
    assert secret not in json.dumps(payload)

    context.preflight = ModelPreflight(
        context.settings, context.store, transport=_Transport()
    )
    with _serve_api(context) as url:
        code = main(
            [
                "models", "test-connection", "--url", url,
                "--endpoint-id", endpoint.endpoint_id, "--json",
            ]
        )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["key"]["source"] == "env"
    assert secret not in json.dumps(payload)


def test_cli_models_rotate_and_delete_key(context, capsys, monkeypatch):
    import io

    from benchy.domain import ModelEndpoint, ModelInfo

    pasted = "sk-cli-pasted-" + "P" * 28
    endpoint = ModelEndpoint(
        endpoint_id="mep_cli_rotate",
        project_id=context.project.project_id,
        provider="openai-compatible",
        base_url="https://provider.test/v1",
        api_key_ref="",
        label="cli rotate",
        models=[ModelInfo(model_id="vendor/model", label="model")],
    )
    context.store.save_endpoint(endpoint)
    with _serve_api(context) as url:
        monkeypatch.setattr("sys.stdin", io.StringIO(pasted + "\n"))
        code = main(
            [
                "models", "rotate-key", "--url", url,
                "--endpoint-id", endpoint.endpoint_id,
                "--api-key-stdin", "--json",
            ]
        )
        assert code == 0
        rotated = json.loads(capsys.readouterr().out)
        assert rotated["key_source"] == "secret-file"
        assert rotated["key_present"] is True
        assert rotated["api_key_ref"].startswith("secret-file://secrets/endpoints/")
        assert pasted not in json.dumps(rotated)
        path = (
            context.settings.home
            / "secrets/endpoints"
            / f"{endpoint.endpoint_id}.key"
        )
        assert path.read_text(encoding="utf-8") == pasted

        code = main(
            [
                "models", "delete-key", "--url", url,
                "--endpoint-id", endpoint.endpoint_id, "--json",
            ]
        )
        assert code == 0
        deleted = json.loads(capsys.readouterr().out)
        assert deleted["deleted"] is True
        assert deleted["file_removed"] is True
        assert not path.exists()


# ---------------------------------------------------------------------------
# `benchy health` exit-code contract.
#
# The watchdog gates its API restart on `if ! ... benchy health --json`; a zero
# exit must therefore mean "API up", and every failure path must be non-zero.
# ---------------------------------------------------------------------------


def _closed_port() -> int:
    """Reserve then release a TCP port so nothing is listening on it."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def test_health_json_unreachable_api_exits_nonzero(capsys):
    from benchy import cli

    url = f"http://127.0.0.1:{_closed_port()}"
    code = main(["health", "--url", url, "--json"])
    captured = capsys.readouterr()

    # Non-zero is what makes `if ! ... health` in ops/bin/watchdog.sh true.
    assert code == cli.EXIT_INFRA
    assert code != 0
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["status"] == "unreachable"
    assert payload["url"] == url
    assert "unreachable" in payload["detail"]


def test_health_json_reachable_api_exits_zero(api_server, capsys):
    from benchy import cli

    code = main(["health", "--url", api_server, "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0 == cli.EXIT_OK
    assert payload["ok"] is True
    assert payload["status"] == "ok"
    assert payload["product"] == "benchy"


def test_health_json_degraded_uses_distinct_exit_code(monkeypatch, capsys):
    from benchy import cli

    monkeypatch.setattr(
        cli.ApiClient,
        "get",
        lambda self, path: {"status": "degraded", "product": "benchy"},
    )
    code = main(["health", "--url", "http://127.0.0.1:1", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == cli.EXIT_DEGRADED
    assert code not in {0, cli.EXIT_INFRA}
    assert payload["ok"] is False
    assert payload["status"] == "degraded"

    # A reachable API that answers with an HTTP error is degraded, not "down".
    def _http_error(self, path):
        raise cli.ApiError(500, {"detail": "boom"})

    monkeypatch.setattr(cli.ApiClient, "get", _http_error)
    code = main(["health", "--url", "http://127.0.0.1:1", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == cli.EXIT_DEGRADED
    assert payload["ok"] is False
    assert payload["status"] == "error"
    assert payload["http_status"] == 500


# ---------------------------------------------------------------------------
# `--json` used to be a no-op wherever a command handed `_print` a dict: both
# branches dumped JSON, so the default output was the API document and the help
# text's "machine-readable JSON output" promised a human default that was not
# there. Each command below renders a short summary by default and keeps the
# exact payload behind `--json` (same contract as `benchy run show`).
# ---------------------------------------------------------------------------


def test_cli_health_default_is_one_status_line(api_server, monkeypatch, capsys):
    """`benchy health` default is the verdict; the document is `--json`'s job."""
    from benchy import cli

    assert main(["health", "--url", api_server]) == 0
    assert capsys.readouterr().out.splitlines() == [f"{'status':<10} ok · {api_server}"]
    assert main(["health", "--url", api_server, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok" and payload["ok"] is True  # the whole document
    assert payload["product"] == "benchy"

    # A reachable API that answers non-ok stays one honest line and exit 4.
    monkeypatch.setattr(cli.ApiClient, "get", lambda self, path: {"status": "degraded"})
    assert main(["health", "--url", api_server]) == cli.EXIT_DEGRADED
    assert capsys.readouterr().out.splitlines() == [f"{'status':<10} degraded · {api_server}"]


def test_cli_harness_show_and_freeze_default_to_a_summary(api_server, frozen_harness, capsys):
    """`harness show`/`freeze`: identity + gate verdict, not the raw record."""
    # `freeze` on an already-frozen harness is the idempotent replay of the same
    # record, so both commands render the same summary.
    for command in (["harness", "show"], ["harness", "freeze"]):
        assert main([*command, frozen_harness.manifest_id, "--url", api_server]) == 0
        out = capsys.readouterr().out
        assert not out.lstrip().startswith("{"), out
        assert f"{'harness':<10} {frozen_harness.manifest_id} frozen" in out
        assert frozen_harness.content_hash in out and f"{'gates':<10} " in out
        assert len(out.splitlines()) <= 12, out

    assert main(
        ["harness", "show", frozen_harness.manifest_id, "--url", api_server, "--json"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["manifest_id"] == frozen_harness.manifest_id
    assert payload["gates"] and payload["report_md"]  # the whole record, unchanged


def test_cli_settings_default_is_a_summary(api_server, context, capsys):
    """`benchy settings` default names the state locations; `--json` carries it all."""
    assert main(["settings", "--url", api_server]) == 0
    out = capsys.readouterr().out
    assert f"{'home':<10} {context.settings.home}" in out
    assert f"{'db':<10} {context.settings.db_path}" in out
    assert len(out.splitlines()) <= 12, out  # a summary, not the document
    assert main(["settings", "--url", api_server, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["home"] == str(context.settings.home)
    assert payload["key_store"]["package"] == "keyring"


def test_cli_benchmarks_register_default_is_a_summary_and_json_is_the_payload(
    api_server, tmp_path, capsys
):
    """`benchmarks register` names what it registered; `--json` keeps the document."""
    suite = tmp_path / "cli-suite"
    suite.mkdir()
    for task_id in ("alpha", "beta"):
        (suite / f"{task_id}.json").write_text(
            json.dumps(
                {
                    "task_id": task_id,
                    "instruction": "do it",
                    "environment": {"base_image": "python:3.12-slim", "files": {"a.txt": "x"}},
                    "verification": {"mode": "artifact", "command": "true"},
                }
            ),
            encoding="utf-8",
        )
    command = [
        "benchmarks", "register", "--url", api_server,
        "--name", "cli-suite", "--source", str(suite), "--license", "MIT",
    ]

    assert main(command) == 0
    out = capsys.readouterr().out
    assert not out.lstrip().startswith("{"), out
    assert f"{'benchmark':<10} bmkv_" in out
    assert f"{'name':<10} cli-suite@1.0.0" in out
    assert f"{'verifier':<10} artifact" in out
    assert f"{'tasks':<10} 2 tasks" in out
    assert f"{'health':<10} " in out
    assert f"{'license':<10} MIT" in out
    assert len(out.splitlines()) <= 8, out

    # The same registration replays through its idempotency key, so `--json`
    # carries the identical document.
    assert main([*command, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["benchmark"]["name"] == "cli-suite"
    assert payload["benchmark"]["license"] == "MIT"
    assert payload["version"]["benchmark_version_id"].startswith("bmkv_")
    assert payload["version"]["verifier_mode"] == "artifact"
    assert payload["version"]["task_count"] == 2
    assert len(payload["tasks"]) == 2


def test_cli_models_endpoint_and_probe_default_to_a_summary(api_server, capsys):
    """`models endpoint`/`probe` render where the endpoint points, not the record."""
    create = [
        "models", "endpoint", "--url", api_server,
        "--provider", "benchy-fake", "--base-url", "fake://benchy",
        "--label", "cli-summary-endpoint", "--model", "fixture-model",
    ]
    assert main([*create, "--json"]) == 0
    endpoint_id = json.loads(capsys.readouterr().out)["endpoint_id"]
    assert main(create) == 0  # the same idempotency key replays the record
    out = capsys.readouterr().out
    assert not out.lstrip().startswith("{"), out
    assert f"{'endpoint':<10} {endpoint_id}" in out
    assert f"{'provider':<10} benchy-fake" in out and f"{'models':<10} fixture-model" in out

    assert main(["models", "probe", "--url", api_server, "--endpoint-id", endpoint_id]) == 0
    out = capsys.readouterr().out
    assert f"{'probe':<10} ok" in out and "fixture-model" in out
    assert main(
        ["models", "probe", "--url", api_server, "--endpoint-id", endpoint_id, "--json"]
    ) == 0
    assert json.loads(capsys.readouterr().out) == {
        "endpoint_id": endpoint_id, "ok": True, "models": ["fixture-model"]
    }


def test_cli_handoff_checkpoints_and_repair_default_to_a_summary(
    context, run_factory, monkeypatch, capsys
):
    """`handoff checkpoints`/`repair` print the lines the docs show, not the payload."""
    from benchy import cli

    class _NoCloseContext:
        def handoff(self):
            return context.handoff()

        def close(self):
            pass

    monkeypatch.setattr(cli, "_local_context", lambda args, **kwargs: _NoCloseContext())
    run = run_factory(tasks=["write-greeting"])
    wait_for_run(context, run.run_id, timeout_s=60)

    assert main(["handoff", "checkpoints", run.run_id]) == 0
    out = capsys.readouterr().out
    assert not out.lstrip().startswith("{"), out
    inventory = context.handoff().checkpoints.inventory(run.run_id)
    assert f"{'run':<10} {run.run_id}" in out
    assert f"{'captures':<10} {len(inventory)}" in out
    for item in inventory:  # the line docs/RECOVERY.md records for this command
        assert f"{item['checkpoint_id']}  trial={item['trial_id']}  kind={item['kind']}" in out

    assert main(["handoff", "checkpoints", run.run_id, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run_id"] == run.run_id and payload["trial_count"] == 1

    assert main(["handoff", "repair", run.run_id]) == 0
    out = capsys.readouterr().out
    assert not out.lstrip().startswith("{"), out
    assert f"{'executed':<10} 0" in out and f"{'escalated':<10} 0" in out
    assert main(["handoff", "repair", run.run_id, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["executed"] == [] and payload["escalated"] == []


def test_cli_handoff_run_default_prints_only_human_lines(monkeypatch, capsys):
    """`handoff evaluate` printed the payload *and* the lines, so `--json` was noise."""
    payload = {
        "harness": {"manifest_id": "harn_x", "status": "frozen"},
        "run": {"run_id": "run_x", "status": "COMPLETED",
                "totals": {"passed": 1, "failed": 0, "excluded": 0, "scored": 1,
                           "calls": 2, "cost_usd": 0.0, "cost_status": "UNKNOWN"}},
        "verify": "OK", "bundle_digest": "a" * 64,
        "verification": {"ok": True, "errors": []},
    }

    class FakeContext:
        def handoff(self):
            return type("H", (), {"evaluate": lambda self, **kwargs: payload})()

        def close(self):
            pass

    monkeypatch.setattr("benchy.cli._local_context", lambda args: FakeContext())
    base = ["handoff", "evaluate", "--repo", "fixture://demo-harness", "--model", "fixture-model"]

    assert cmd_handoff_evaluate(build_parser().parse_args(base)) == 0
    out = capsys.readouterr().out
    assert not out.lstrip().startswith("{"), out
    assert f"{'run':<10} run_x status=COMPLETED" in out and "1/1 scored" in out
    # No cost_display in the payload: the fallback says "unknown", never "$0.00".
    assert f"{'cost':<10} unknown · 2 calls" in out and "$0.00" not in out
    assert "{" not in out and "}" not in out  # no dict dump anywhere in the summary

    assert cmd_handoff_evaluate(build_parser().parse_args([*base, "--json"])) == 0
    assert json.loads(capsys.readouterr().out) == payload


def test_handoff_evaluate_blocked_exits_4(context, git_repo, monkeypatch, capsys):
    from benchy import cli

    repo = git_repo(
        "cli-blocked-repo",
        {
            "README.md": "# mytool\n\nA small CLI.\n",
            # The declared bin target is checked in: a missing one is refused at
            # scan time now, and this fixture exists to reach the gates.
            "cli.js": "console.log('mytool');\n",
            "package.json": '{"name": "mytool", "version": "1.2.3", "bin": {"mytool": "cli.js"}}',
        },
    )

    class _NoCloseContext:
        def __init__(self, inner):
            self._inner = inner

        def handoff(self):
            return self._inner.handoff()

        def close(self):
            pass

    monkeypatch.setattr(
        cli, "_local_context", lambda args, **kwargs: _NoCloseContext(context)
    )

    def _args(*extra):
        return build_parser().parse_args(
            ["handoff", "evaluate", "--repo", str(repo), "--model", "fixture-model", *extra]
        )

    assert cli.EXIT_BLOCKED == 4
    assert cmd_handoff_evaluate(_args()) == cli.EXIT_BLOCKED
    out = capsys.readouterr().out
    assert "BLOCKED" in out
    assert "next" in out
    assert "artifact" in out

    assert cmd_handoff_evaluate(_args("--json")) == cli.EXIT_BLOCKED
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == "BLOCKED"
    assert printed["failing_gates"]


def test_handoff_arm_cli_parsing_keeps_double_colon_model_refs(monkeypatch, capsys):
    captured: dict = {}

    class FakeHandoff:
        def evaluate(self, **kwargs):
            captured.update(kwargs)
            return {"run": {"run_id": "run_x", "status": "COMPLETED", "totals": {}},
                    "harness": {"manifest_id": "harn_x", "status": "frozen"}}

    class FakeContext:
        def handoff(self):
            return FakeHandoff()

        def close(self):
            pass

    monkeypatch.setattr("benchy.cli._local_context", lambda args: FakeContext())
    args = build_parser().parse_args(
        ["handoff", "evaluate", "--repo", "fixture://demo-harness",
         "--arm", "bmkv_tb_lite_200:mep_x::m1,fixture-model", "--json"]
    )
    # No fixture default survives: --model is empty unless explicitly given.
    assert args.model == ""
    assert args.arm == ["bmkv_tb_lite_200:mep_x::m1,fixture-model"]
    assert cmd_handoff_evaluate(args) == 0
    assert captured["arms"] == [
        {
            "benchmark_version_id": "bmkv_tb_lite_200",
            "model_ids": ["mep_x::m1", "fixture-model"],
        }
    ]
    assert captured["model_refs"] == []


def test_handoff_cli_requires_explicit_model_and_arm_grammar(monkeypatch, capsys):
    from benchy import cli

    class FakeContext:
        def handoff(self):
            raise AssertionError("must not evaluate without a named model")

        def close(self):
            pass

    monkeypatch.setattr("benchy.cli._local_context", lambda args: FakeContext())

    neither = build_parser().parse_args(
        ["handoff", "evaluate", "--repo", "fixture://demo-harness", "--json"]
    )
    assert cmd_handoff_evaluate(neither) == cli.EXIT_USAGE
    err = capsys.readouterr().err
    assert "fixture-model is never a default" in err

    no_colon = build_parser().parse_args(
        ["handoff", "evaluate", "--repo", "fixture://demo-harness",
         "--arm", "bmkv_tb_lite_200", "--json"]
    )
    assert cmd_handoff_evaluate(no_colon) == cli.EXIT_USAGE
    err = capsys.readouterr().err
    assert "--arm" in err and "BENCHMARK_VERSION_ID" in err


NESTED_COMMANDS = [
    "run",
    "harness",
    "benchmarks",
    "models",
    "handoff",
    "providers",
    "nodes",
    "autoscale",
    "agents",
]


@pytest.mark.parametrize("command", NESTED_COMMANDS)
def test_cli_nested_command_alone_shows_its_own_usage(command, capsys):
    """`benchy run` with no action must not reach an AttributeError traceback.

    A stranger's second command is a parent command with no subcommand; argparse
    must refuse it with that command's own usage and a usage exit code.
    """
    with pytest.raises(SystemExit) as exc:
        main([command])
    assert exc.value.code == EXIT_USAGE
    captured = capsys.readouterr()
    assert "AttributeError" not in captured.err
    assert "_command" not in captured.err  # no internal dest names in user-facing output
    usage_lines = [line for line in captured.err.splitlines() if line.startswith("usage:")]
    assert usage_lines, captured.err
    assert usage_lines[0].startswith(f"usage: benchy {command} "), usage_lines[0]


def test_cli_nested_help_prints_that_subcommand(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["run", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("usage: benchy run ")
    assert "start" in out
