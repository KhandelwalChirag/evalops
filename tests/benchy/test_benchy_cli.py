from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import pytest

from benchy.cli import main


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


def test_cli_demo_and_offline_verify(tmp_path, capsys):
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
