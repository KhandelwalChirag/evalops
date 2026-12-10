"""Install/launch surfaces: dashboard URL, dashboard command, doctor, and up."""

from __future__ import annotations

import contextlib
import http.server
import json
import socket
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from benchy import cli, doctor
from benchy.cli import build_parser, cmd_up, main
from benchy.config import Settings
from benchy.launch import dashboard_source, dashboard_url

_ENV_NAMES = (
    "BENCHY_HOME",
    "BENCHY_PUBLIC_URL",
    "BENCHY_HOST",
    "BENCHY_PORT",
    "BENCHY_RUNTIME",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "NVIDIA_NIM_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)


@pytest.fixture(autouse=True)
def isolated_launch_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _settings(home: Path, monkeypatch, **env: str) -> Settings:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings.load(home)


def _passing_model_setup() -> dict:
    return {
        "database": True,
        "external_endpoints": 1,
        "external_models": 2,
        "fixture_endpoints": 0,
        "key_references": 1,
        "env_keys": [],
    }


# ---------------------------------------------------------------------------
# URL helper
# ---------------------------------------------------------------------------


def test_dashboard_url_defaults_to_loopback(tmp_path, monkeypatch):
    settings = _settings(tmp_path / "home", monkeypatch)
    assert dashboard_url(settings) == "http://127.0.0.1:8787/"
    assert dashboard_source(settings) == "bind"


def test_dashboard_url_uses_public_url_when_configured(tmp_path, monkeypatch):
    settings = _settings(
        tmp_path / "home",
        monkeypatch,
        BENCHY_PUBLIC_URL="https://benchy.example.com",
    )
    assert dashboard_url(settings) == "https://benchy.example.com/"
    assert dashboard_source(settings) == "public_url"


def test_dashboard_url_advertises_loopback_for_wildcard_binds(tmp_path, monkeypatch):
    settings = _settings(
        tmp_path / "home",
        monkeypatch,
        BENCHY_HOST="0.0.0.0",
        BENCHY_PORT="9123",
    )
    assert dashboard_url(settings) == "http://127.0.0.1:9123/"
    assert dashboard_source(settings) == "loopback"
    assert dashboard_url(settings, host="::", port=9444) == "http://127.0.0.1:9444/"
    assert dashboard_url(settings, host="127.0.0.1", port=8788) == "http://127.0.0.1:8788/"


# ---------------------------------------------------------------------------
# benchy dashboard
# ---------------------------------------------------------------------------


def test_dashboard_json_is_stable_and_has_no_browser_side_effect(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        "benchy.cli.webbrowser.open",
        lambda url: pytest.fail(f"dashboard --json opened a browser: {url}"),
    )
    home = tmp_path / "home"
    code = main(["dashboard", "--home", str(home), "--json"])
    assert code == 0
    assert not home.exists()
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "url": "http://127.0.0.1:8787/",
        "source": "bind",
        "public_url": False,
    }


def test_dashboard_prints_the_public_url(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BENCHY_PUBLIC_URL", "https://benchy.example.com/base/")
    code = main(["dashboard", "--home", str(tmp_path / "home"), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["url"] == "https://benchy.example.com/base/"
    assert payload["source"] == "public_url"


def test_dashboard_open_uses_the_stdlib_webbrowser(tmp_path, monkeypatch, capsys):
    opened: list[str] = []
    monkeypatch.setattr(
        "benchy.cli.webbrowser.open",
        lambda url: opened.append(url) or True,
    )
    code = main(["dashboard", "--home", str(tmp_path / "home"), "--open"])
    assert code == 0
    assert opened == ["http://127.0.0.1:8787/"]
    assert "Dashboard: http://127.0.0.1:8787/" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# benchy up
# ---------------------------------------------------------------------------


def _free_port() -> int:
    """A port nothing is listening on right now (the test then really binds it)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


class _FakeUpApp:
    class groups:  # noqa: N801 - mirrors AppContext.groups
        driver = "process"


def _fake_create_app(recorded: list) -> object:
    app = types.SimpleNamespace(state=types.SimpleNamespace(context=_FakeUpApp()))

    def create_app(settings, start_worker=False):
        recorded.append(settings)
        return app

    return create_app


def test_up_parser_and_open_wiring(tmp_path, monkeypatch, capsys):
    parsed = build_parser().parse_args(["up"])
    assert parsed.open is False

    calls: dict = {}
    port = _free_port()
    created: list = []

    class FakeConfig:
        def __init__(self, app, host, port, log_level):
            calls["config"] = {"app": app, "host": host, "port": port, "log_level": log_level}

    class FakeServer:
        def __init__(self, config):
            calls["server"] = config

        def run(self, sockets=None):
            calls["uvicorn"] = {
                "host": calls["config"]["host"],
                "port": calls["config"]["port"],
                "sockets": [sock.getsockname() for sock in sockets or []],
            }

    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.Config = FakeConfig
    fake_uvicorn.Server = FakeServer
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setattr("benchy.api.create_app", _fake_create_app(created))
    monkeypatch.setattr(
        "benchy.cli.webbrowser.open",
        lambda url: calls.setdefault("opened", url) or True,
    )

    args = build_parser().parse_args(
        [
            "up",
            "--home",
            str(tmp_path / "home"),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--open",
        ]
    )
    assert args.open is True
    assert cmd_up(args) == 0

    # The socket the server serves from is already bound to the requested port
    # before uvicorn is handed it, so the banner cannot precede the bind.
    assert len(created) == 1
    assert calls["opened"] == f"http://127.0.0.1:{port}/"
    assert calls["uvicorn"]["host"] == "127.0.0.1"
    assert calls["uvicorn"]["port"] == port
    assert calls["uvicorn"]["sockets"] == [("127.0.0.1", port)]
    assert f"Dashboard: http://127.0.0.1:{port}/" in capsys.readouterr().out


def test_up_on_a_taken_port_fails_before_announcing_success(
    tmp_path, monkeypatch, capsys
):
    """A busy port is a product error: no banner, no errno, its own exit code."""
    occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    occupied.bind(("127.0.0.1", 0))
    occupied.listen(1)
    port = occupied.getsockname()[1]

    served: list = []
    created: list = []

    fake_uvicorn = types.ModuleType("uvicorn")

    class FakeConfig:
        def __init__(self, app, host, port, log_level):
            served.append((host, port))

    class FakeServer:
        def __init__(self, config):
            self.config = config

        def run(self, sockets=None):
            served.append(("run", sockets))

    fake_uvicorn.Config = FakeConfig
    fake_uvicorn.Server = FakeServer
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setattr("benchy.api.create_app", _fake_create_app(created))

    try:
        args = build_parser().parse_args(
            [
                "up",
                "--home",
                str(tmp_path / "home"),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ]
        )
        code = cmd_up(args)
    finally:
        occupied.close()

    captured = capsys.readouterr()
    assert code == cli.EXIT_PORT_IN_USE
    # Distinguishable from "server down" (3) and "usage" (2): a supervisor can
    # tell a port collision from an unreachable API.
    assert code not in {cli.EXIT_OK, cli.EXIT_INFRA, cli.EXIT_USAGE, cli.EXIT_DEGRADED}
    assert "Dashboard" not in captured.out
    assert "starting at" not in captured.out
    assert "Press Ctrl-C" not in captured.out
    assert created == []
    assert served == []
    assert f"Port {port}" in captured.err
    assert "already taken" in captured.err
    assert "benchy up --port" in captured.err


# ---------------------------------------------------------------------------
# benchy doctor
# ---------------------------------------------------------------------------


def _patch_doctor_probes(
    monkeypatch,
    *,
    docker: bool = True,
    port: bool = True,
    identity: bool = False,
    home: bool = True,
    models: dict | None = None,
) -> None:
    monkeypatch.setattr(doctor, "docker_reachable", lambda: docker)
    port_free = port
    home_ok = home
    identity_match = identity
    monkeypatch.setattr(doctor, "port_available", lambda host, port: port_free)
    monkeypatch.setattr(
        doctor, "dashboard_identity", lambda host, port: identity_match
    )
    monkeypatch.setattr(doctor, "home_writable", lambda path: home_ok)
    monkeypatch.setattr(doctor, "model_setup", lambda settings: models or _passing_model_setup())


def _patch_non_port_doctor_probes(monkeypatch) -> None:
    """Stub every probe except the port and identity probes under test."""
    monkeypatch.setattr(doctor, "docker_reachable", lambda: True)
    monkeypatch.setattr(doctor, "home_writable", lambda path: True)
    monkeypatch.setattr(
        doctor, "model_setup", lambda settings: _passing_model_setup()
    )


@contextlib.contextmanager
def _health_stub(*, status: int = 200, body: bytes):
    """Serve a canned answer on ``/api/v1/health`` from a real HTTP server."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
            if self.path != "/api/v1/health":
                self.send_error(404)
                return
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args) -> None:  # noqa: A002 - stdlib name
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)



def test_doctor_json_passes_and_does_not_print_secret_values(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("BENCHY_RUNTIME", "auto")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-super-secret-value")
    _patch_doctor_probes(monkeypatch)

    code = main(["doctor", "--home", str(tmp_path / "home"), "--json"])
    output = capsys.readouterr().out
    assert code == 0
    payload = json.loads(output)
    assert payload["ok"] is True
    assert payload["dashboard_url"] == "http://127.0.0.1:8787/"
    assert payload["checks"]["python"]["status"] == "pass"
    assert payload["checks"]["docker"]["status"] == "pass"
    assert payload["checks"]["dashboard_port"]["status"] == "pass"
    assert payload["checks"]["benchy_home"]["status"] == "pass"
    assert payload["checks"]["models"]["status"] == "pass"
    assert "sk-super-secret-value" not in output


def test_doctor_process_runtime_makes_missing_docker_a_warning(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("BENCHY_RUNTIME", "process")
    _patch_doctor_probes(monkeypatch, docker=False)

    code = main(["doctor", "--home", str(tmp_path / "home"), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["checks"]["docker"]["status"] == "warn"
    assert payload["checks"]["docker"]["required"] is False
    assert "not isolated" in payload["checks"]["docker"]["detail"]


def test_doctor_auto_runtime_makes_missing_docker_a_failure(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("BENCHY_RUNTIME", "auto")
    _patch_doctor_probes(monkeypatch, docker=False)

    code = main(["doctor", "--home", str(tmp_path / "home"), "--json"])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["checks"]["docker"]["status"] == "fail"
    assert payload["checks"]["docker"]["required"] is True


def test_doctor_fails_port_home_and_model_checks(tmp_path, monkeypatch, capsys):
    _patch_doctor_probes(
        monkeypatch,
        port=False,
        home=False,
        models={
            "database": True,
            "external_endpoints": 0,
            "external_models": 0,
            "fixture_endpoints": 0,
            "key_references": 0,
            "env_keys": [],
        },
    )

    code = main(["doctor", "--home", str(tmp_path / "home"), "--json"])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    for name in ("dashboard_port", "benchy_home", "models"):
        assert payload["checks"][name]["status"] == "fail"
        assert payload["checks"][name]["required"] is True


def test_doctor_passes_when_benchy_dashboard_holds_the_port(
    tmp_path, monkeypatch, capsys
):
    home = tmp_path / "home"
    with _health_stub(body=b'{"status": "ok", "product": "benchy"}') as server:
        port = server.server_port
        settings = _settings(home, monkeypatch, BENCHY_PORT=str(port))
        _patch_non_port_doctor_probes(monkeypatch)

        payload = doctor.run_doctor(
            settings,
            port_probe=doctor.port_available,
            identity_probe=doctor.dashboard_identity,
        )
        check = payload["checks"]["dashboard_port"]
        assert payload["ok"] is True
        assert check["status"] == "pass"
        assert check["required"] is True
        assert "already running" in check["detail"]
        assert f"127.0.0.1:{port}" in check["detail"]

        # The CLI acceptance path must agree and exit 0.
        code = main(["doctor", "--json", "--home", str(home)])
        cli_payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert cli_payload["ok"] is True
    assert cli_payload["checks"]["dashboard_port"]["status"] == "pass"
    assert "already running" in cli_payload["checks"]["dashboard_port"]["detail"]


def test_doctor_fails_when_foreign_server_holds_the_port(
    tmp_path, monkeypatch, capsys
):
    home = tmp_path / "home"
    with _health_stub(body=b'{"detail": "Not Found"}') as server:
        port = server.server_port
        settings = _settings(home, monkeypatch, BENCHY_PORT=str(port))
        _patch_non_port_doctor_probes(monkeypatch)

        payload = doctor.run_doctor(
            settings,
            port_probe=doctor.port_available,
            identity_probe=doctor.dashboard_identity,
        )
        check = payload["checks"]["dashboard_port"]
        assert payload["ok"] is False
        assert check["status"] == "fail"
        assert check["required"] is True
        assert "already running" not in check["detail"]

        # Same port configured, same foreign listener: the CLI exits 1.
        code = main(["doctor", "--json", "--home", str(home)])
        cli_payload = json.loads(capsys.readouterr().out)

    assert code == 1
    assert cli_payload["checks"]["dashboard_port"]["status"] == "fail"


def test_doctor_fails_when_busy_port_does_not_answer_http(tmp_path, monkeypatch):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    port = listener.getsockname()[1]
    try:
        settings = _settings(tmp_path / "home", monkeypatch, BENCHY_PORT=str(port))
        _patch_non_port_doctor_probes(monkeypatch)
        started = time.monotonic()
        payload = doctor.run_doctor(
            settings,
            port_probe=doctor.port_available,
            identity_probe=doctor.dashboard_identity,
        )
        elapsed = time.monotonic() - started
    finally:
        listener.close()

    check = payload["checks"]["dashboard_port"]
    assert payload["ok"] is False
    assert check["status"] == "fail"
    assert check["required"] is True
    assert elapsed < 5, f"doctor took {elapsed:.1f}s against a silent listener"


def test_doctor_reports_an_unwritable_home_instead_of_raising(
    tmp_path, monkeypatch, capsys
):
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    home = blocked / "home"
    monkeypatch.setattr(doctor, "docker_reachable", lambda: True)
    monkeypatch.setattr(doctor, "port_available", lambda host, port: True)
    monkeypatch.setattr(doctor, "dashboard_identity", lambda host, port: False)
    monkeypatch.setattr(doctor, "model_setup", lambda settings: _passing_model_setup())

    code = main(["doctor", "--home", str(home), "--json"])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["checks"]["benchy_home"]["status"] == "fail"
    assert "not writable" in payload["checks"]["benchy_home"]["detail"]


def test_doctor_fixture_models_are_an_honest_warning(tmp_path, monkeypatch):
    settings = Settings.load(tmp_path / "home")
    payload = doctor.run_doctor(
        settings,
        docker_probe=lambda: True,
        port_probe=lambda host, port: True,
        home_probe=lambda path: True,
        model_probe=lambda s: {
            "database": True,
            "external_endpoints": 0,
            "external_models": 0,
            "fixture_endpoints": 1,
            "key_references": 0,
            "env_keys": [],
        },
    )
    assert payload["ok"] is True
    assert payload["checks"]["models"]["status"] == "warn"
    assert "fixture models only" in payload["checks"]["models"]["detail"]


def test_doctor_uninitialized_state_is_a_warning_not_a_failure(tmp_path, monkeypatch):
    settings = Settings.load(tmp_path / "home")
    payload = doctor.run_doctor(
        settings,
        docker_probe=lambda: True,
        port_probe=lambda host, port: True,
        home_probe=lambda path: True,
        model_probe=lambda s: {
            "database": False,
            "external_endpoints": 0,
            "external_models": 0,
            "fixture_endpoints": 0,
            "key_references": 0,
            "env_keys": [],
        },
    )
    assert payload["ok"] is True
    assert payload["checks"]["models"]["status"] == "warn"
    assert "local state is not initialized" in payload["checks"]["models"]["detail"]
