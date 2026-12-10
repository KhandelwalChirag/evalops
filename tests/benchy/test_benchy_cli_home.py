"""`--home` / `BENCHY_HOME` on API-backed CLI commands (card t_d58ed545).

The bug: `benchy run list` and `benchy settings` accepted `--home` and threw it
away, answering from whatever server happened to be on the default URL. A user
who names a home therefore read another instance's runs and called them theirs.

The invariant these tests pin:

* an API-backed command is answered by a server that reports the home it serves
  (`GET /api/v1/health` carries `home` and `db`);
* when a home is named (`--home` or `BENCHY_HOME`), the client refuses to answer
  from a server serving a different home: exit 2, both homes named, and no data
  from the wrong home printed;
* a matching home works — the flag is honoured, not merely forbidden;
* a server too old to report its home is a warning, never a silent pass.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from benchy.cli import EXIT_USAGE, main


@contextmanager
def _serve_api(context):
    import uvicorn

    from benchy.api import create_app

    app = create_app(context.settings, context=context, start_worker=False)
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


@contextmanager
def _serve_stub(routes: dict[str, object]):
    """A minimal API stand-in that answers only the routes it was given.

    A route value is either a body (answered `200`) or a ``(status, body)``
    pair, so a stub can reproduce an unhealthy `/health` while the rest of the
    API stays up.
    """

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server contract
            route = routes.get(self.path, {})
            status, body_value = route if isinstance(route, tuple) else (200, route)
            body = json.dumps(body_value).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # keep pytest output clean
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        thread.join(timeout=10)


# ---------------------------------------------------------------------------
# The server must be able to say which home it answers for.
# ---------------------------------------------------------------------------


def test_health_reports_the_home_and_db_it_serves(context):
    from fastapi.testclient import TestClient

    from benchy.api import create_app

    app = create_app(context.settings, context=context, start_worker=False)
    body = TestClient(app).get("/api/v1/health").json()
    assert body["home"] == str(context.settings.home)
    assert body["db"] == str(context.settings.db_path)


# ---------------------------------------------------------------------------
# A named home that the server is not serving is refused, not answered.
# ---------------------------------------------------------------------------


def test_run_list_refuses_a_home_the_server_is_not_serving(
    api_server, context, run_factory, capsys, tmp_path
):
    run = run_factory()
    elsewhere = tmp_path / "somebody-elses-home"
    elsewhere.mkdir()

    code = main(["run", "list", "--url", api_server, "--home", str(elsewhere), "--json"])

    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    # Nothing that came from the wrong home may be printed as if it were the answer.
    assert captured.out.strip() == ""
    assert run.run_id not in captured.out
    # The message names both homes and the server, so the user can act on it.
    assert str(elsewhere) in captured.err
    assert str(context.settings.home) in captured.err
    assert api_server in captured.err
    assert "HOME_MISMATCH" in captured.err


def test_run_list_answers_when_the_named_home_is_the_one_served(
    api_server, context, run_factory, capsys
):
    run = run_factory()

    code = main(["run", "list", "--url", api_server, "--home", str(context.settings.home), "--json"])

    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads(captured.out)
    assert [item["run_id"] for item in payload["items"]] == [run.run_id]
    # The listing names the server and home it answered for.
    assert payload["server"]["url"] == api_server
    assert payload["server"]["home"] == str(context.settings.home)


def test_run_list_text_mode_names_the_server_and_home(api_server, context, run_factory, capsys):
    run = run_factory()

    assert main(["run", "list", "--url", api_server]) == 0

    out = capsys.readouterr().out
    assert run.run_id in out
    assert f"# server {api_server}" in out
    assert f"home {context.settings.home}" in out


# ---------------------------------------------------------------------------
# The env var is the same lever as the flag: the card's reproduction, verbatim.
# ---------------------------------------------------------------------------


def test_benchy_home_env_is_honoured_by_api_commands(
    api_server, context, capsys, tmp_path, monkeypatch
):
    elsewhere = tmp_path / "somebody-elses-home"
    elsewhere.mkdir()

    monkeypatch.setenv("BENCHY_HOME", str(elsewhere))
    code = main(["settings", "--url", api_server, "--json"])

    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    assert captured.out.strip() == ""
    assert str(elsewhere) in captured.err
    assert str(context.settings.home) in captured.err

    # Pointed at the home the server actually serves, the same command works and
    # the output names that home.
    monkeypatch.setenv("BENCHY_HOME", str(context.settings.home))
    assert main(["settings", "--url", api_server, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["home"] == str(context.settings.home)
    assert payload["server"]["url"] == api_server


def test_the_same_home_spelled_differently_is_not_a_mismatch(api_server, context, capsys):
    """`~`, a trailing slash, or a symlink must not read as a different home."""
    spelled = str(context.settings.home) + "/"
    assert main(["settings", "--url", api_server, "--home", spelled, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["home"] == str(context.settings.home)

    link = context.settings.home.parent / "home-by-another-name"
    try:
        link.symlink_to(context.settings.home, target_is_directory=True)
    except (OSError, NotImplementedError):  # Windows without the privilege
        pytest.skip("symlinks unavailable on this platform")
    assert main(["settings", "--url", api_server, "--home", str(link), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["home"] == str(context.settings.home)


# ---------------------------------------------------------------------------
# Compatibility: a server that cannot report its home is a warning, not a pass
# and not a hard failure.
# ---------------------------------------------------------------------------


def test_server_without_home_identity_warns_instead_of_passing_silently(
    capsys, tmp_path
):
    settings = {"home": "/served/home", "db": "/served/home/benchy.db"}
    with _serve_stub(
        {
            "/api/v1/health": {"status": "ok", "product": "benchy", "version": "0.0.0"},
            "/api/v1/settings": settings,
        }
    ) as url:
        code = main(["settings", "--url", url, "--home", str(tmp_path / "named"), "--json"])

    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert "does not report its home" in captured.err
    payload = json.loads(captured.out)
    assert payload["home"] == "/served/home"
    # The server *answered* without naming a home, so its home is unmeasured:
    # the same word the not-answered case uses, never "" beside a real payload.
    assert payload["server"] == {"url": url, "home": "unknown", "db": "unknown"}


def test_text_and_json_agree_that_a_home_less_server_is_unknown(capsys, tmp_path):
    """`run list`'s header and its JSON name the same unmeasured home."""
    with _serve_stub(
        {
            "/api/v1/health": {"status": "ok", "product": "benchy", "version": "0.0.0"},
            "/api/v1/runs?limit=50": {"items": []},
        }
    ) as url:
        assert main(["run", "list", "--url", url]) == 0
        header = capsys.readouterr().out
        assert f"# server {url}  home unknown" in header

        assert main(["run", "list", "--url", url, "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)

    assert payload["server"]["home"] == "unknown"
    assert payload["server"]["db"] == "unknown"


def test_token_enforced_api_withholds_the_home_from_health(context, monkeypatch):
    """`/health` is unauthenticated: it must not hand out an absolute home path."""
    from fastapi.testclient import TestClient

    from benchy.api import create_app

    monkeypatch.setenv("BENCHY_AUTH_TOKEN", "s3cret-token")
    app = create_app(context.settings, context=context, start_worker=False)
    body = TestClient(app).get("/api/v1/health").json()
    assert body["status"] == "ok"
    assert "home" not in body and "db" not in body
    assert str(context.settings.home) not in json.dumps(body)


def test_health_json_stays_parseable_when_the_home_does_not_match(
    api_server, capsys, tmp_path
):
    elsewhere = tmp_path / "somebody-elses-home"
    elsewhere.mkdir()

    code = main(["health", "--url", api_server, "--home", str(elsewhere), "--json"])

    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    payload = json.loads(captured.out)  # exactly one parseable object
    assert payload["ok"] is False
    assert payload["status"] == "home_mismatch"
    assert payload["requested_home"] == str(elsewhere)
    assert payload["url"] == api_server


def test_unreachable_api_keeps_its_own_error_when_a_home_is_named(capsys, tmp_path):
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    code = main(["settings", "--url", f"http://127.0.0.1:{port}", "--home", str(tmp_path)])

    captured = capsys.readouterr()
    # Exit 3 is "nothing answered" -- the home check must not mask it as usage.
    assert code == 3
    assert "unreachable" in captured.err.lower()


# ---------------------------------------------------------------------------
# What the output says about the server: `benchy health` names it too, and no
# command makes a home claim about a server that never answered.
# ---------------------------------------------------------------------------


def test_health_names_the_server_it_answered(api_server, capsys):
    assert main(["health", "--url", api_server, "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["url"] == api_server
    assert payload["home"]  # the served home travels with the health answer


def test_a_dead_api_is_not_reported_as_a_server_without_a_home(capsys, tmp_path):
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    code = main(
        ["health", "--url", f"http://127.0.0.1:{port}", "--home", str(tmp_path), "--json"]
    )

    captured = capsys.readouterr()
    assert code == 3
    payload = json.loads(captured.out)
    assert payload["status"] == "unreachable"
    # Nothing answered, so nothing may be claimed about what it reports.
    assert "does not report its home" not in captured.err


def test_an_unhealthy_health_is_not_reported_as_a_server_without_a_home(capsys, tmp_path):
    named = tmp_path / "named-home"
    named.mkdir()
    with _serve_stub(
        {
            "/api/v1/health": (503, {"detail": "not ready"}),
            "/api/v1/settings": {"home": "/served/home", "db": "/served/home/benchy.db"},
        }
    ) as url:
        code = main(["settings", "--url", url, "--home", str(named), "--json"])

    captured = capsys.readouterr()
    assert code == 0, captured.err
    # A 5xx `/health` is not evidence that the server omits its identity.
    assert "does not report its home" not in captured.err
    payload = json.loads(captured.out)
    # The command's own answer is untouched ...
    assert payload["home"] == "/served/home"
    # ... and the identity that could not be read says so, instead of "".
    assert payload["server"]["home"] == "unknown"
    assert payload["server"]["url"] == url

