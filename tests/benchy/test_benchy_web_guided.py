"""Static wiring checks for the guided setup console (T3).

The web app is a dependency-free ES module, so it has no bundler or compile
step. These checks keep the route, template, and write-only secret assumptions
from silently drifting.
"""

from __future__ import annotations

from pathlib import Path

WEB = Path(__file__).resolve().parents[2] / "benchy" / "web"


def _read(name: str) -> str:
    return (WEB / name).read_text(encoding="utf-8")


def test_guided_setup_routes_are_wired():
    html = _read("index.html")
    js = _read("assets/app.js")

    # Primary navigation and the one obvious primary action.
    assert 'href="#/setup"' in html
    assert 'data-nav="setup"' in html
    assert 'id="new-run-btn"' in html
    assert 'href="#/setup"' in js  # CTA links also exist in page templates

    # Hash route + real setup API calls.
    assert 'parts[0] === "setup"' in js
    assert 'api("/setup/options")' in js
    assert 'api("/setup/sessions"' in js
    assert ":start`" in js
    assert ":retry" in js
    assert ":cancel" in js
    assert "data-setup-cancel" in js
    assert "/setup/sessions/${encodeURIComponent(sessionId)}" in js
    assert "history.replaceState" in js
    # Setup phase is server truth, not client invention.
    assert "SETUP_PHASE_ORDER" in js
    assert "session.job.phase" in js
    assert "Reloading this page resumes" in js
    assert "Start returns immediately" in js


def test_setup_keys_are_write_only_in_templates():
    js = _read("assets/app.js")

    assert 'type="password"' in js
    assert 'autocomplete="new-password"' in js
    # The secret value must never be interpolated into an HTML template.
    for bad in ("esc(f.apiKey)", "esc(s.form.apiKey)", "value=\"${f.apiKey}\"", "value=\"${s.form.apiKey}\""):
        assert bad not in js
    # Only presence labels are rendered.
    assert "key_present" in js
    assert "provided (write-only)" in js


def test_assistant_unavailable_ux_is_explicit_and_honest():
    js = _read("assets/app.js")

    assert "Assistant unavailable — deterministic fallback." in js
    assert "assistant_availability" in js
    assert "fallback: " in js
    assert "deterministic scanner" in js
    assert "No assistant command runs and no model capability is claimed." in js
    # The old wording implied onboarding synthesized an assistant manifest.
    assert "does not synthesize an assistant manifest" not in js


def test_system_health_panel_degrades_honestly():
    js = _read("assets/app.js")

    assert '"/system/health"' in js
    assert '"/system/issues?limit=200"' in js
    assert '"/system/capacity"' in js
    assert '"/system/capacity:apply"' in js
    assert "system observation API is not available" in js
    assert "does not expose" in js
    assert "No fake data" in js
    # Applying a recommendation is user-initiated only.
    assert "data-apply-capacity" in js
    assert "Apply recommended concurrency" in js


def test_run_first_screen_and_mobile_css_exist():
    js = _read("assets/app.js")
    css = _read("assets/styles.css")

    for label in ("Guardian & issues", "Elapsed", "ETA", "Excluded", "Retries"):
        assert label in js
    assert "run-snapshot" in js
    assert ".run-snapshot" in css
    assert "@media (max-width: 640px)" in css
    assert ".status-strip" in css
    assert "overflow: hidden" in css


def test_system_observation_routes_are_available(api_client):
    health = api_client.get("/api/v1/system/health")
    assert health.status_code == 200
    payload = health.json()
    assert isinstance(payload["ok"], bool)
    assert payload["status"] in {"pass", "warn", "fail"}
    assert any(check["id"] == "worker" for check in payload["checks"])

    issues = api_client.get("/api/v1/system/issues?limit=20")
    assert issues.status_code == 200
    assert "counts" in issues.json()
    assert isinstance(issues.json()["items"], list)

    capacity = api_client.get("/api/v1/system/capacity")
    assert capacity.status_code == 200
    recommendation = capacity.json()["recommendation"]
    assert "concurrency" in recommendation
    assert "capped_by" in recommendation


def test_web_assets_are_served(api_client):
    index = api_client.get("/")
    assert index.status_code == 200
    assert "New evaluation" in index.text
    assert api_client.get("/assets/app.js").status_code == 200
    assert api_client.get("/assets/styles.css").status_code == 200
