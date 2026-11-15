"""OSS-002 UI wiring: session lifecycle controls and honest disabled reasons.

The web app is a dependency-free ES module with no bundler or JS test runner in
this repo, so these checks assert the rendered template contract and the exact
API calls the controls make. They complement the API/state-machine tests.
"""

from __future__ import annotations

from pathlib import Path

WEB = Path(__file__).resolve().parents[2] / "benchy" / "web"


def _js() -> str:
    return (WEB / "assets" / "app.js").read_text(encoding="utf-8")


def test_lifecycle_controls_are_rendered():
    js = _js()
    for attr in (
        "data-setup-edit",
        "data-setup-duplicate",
        "data-setup-delete",
        "data-setup-save",
        "data-setup-resume-start",
        "data-setup-cancel",
        "data-setup-action-reasons",
    ):
        assert attr in js, attr
    assert "Edit inputs" in js
    assert "Duplicate" in js
    assert "Delete session" in js
    assert "Save draft" in js
    assert "Save & start" in js
    assert "Retry start" in js


def test_lifecycle_controls_call_the_real_endpoints():
    js = _js()
    assert "method: \"PATCH\"" in js
    assert "body: { ...setupPayload(), actor: currentActor() }" in js
    assert ":duplicate`" in js
    assert "method: \"DELETE\"" in js
    assert "?actor=${encodeURIComponent(currentActor())}" in js
    assert "\"X-Benchy-Actor\"" not in js  # the API reads the query actor
    assert "Idempotency-Key" in js
    assert "idempotencyKey: uid()" in js


def test_delete_requires_confirmation_and_is_dangerous():
    js = _js()
    assert 'title: "Delete setup session"' in js
    assert 'confirm: "Delete session"' in js
    assert "danger: true" in js
    assert "cannot be undone" in js
    assert "The audit trail is kept" in js


def test_disabled_reasons_are_honest_and_server_owned():
    js = _js()
    # The server supplies actions.{edit,delete,retry,start,cancel} reasons.
    assert "session?.actions?.[name]" in js
    assert 'data-setup-action-reasons' in js
    assert "unavailable:" in js
    assert "title=\"${esc(entry.reason)}\"" in js
    # No client-side guess that a run can be destructively edited.
    assert "Editing a draft or failed session updates this same id" in js
    assert "Setup inputs are frozen once a run exists" in js


def test_edit_mode_reuses_the_saved_session_instead_of_recreating():
    js = _js()
    assert "editMode: false" in js
    assert "setupFormFromSession" in js
    assert "Edit saved setup" in js
    assert "The same saved session is updated in place" in js
    # The PATCH path is the same /setup/sessions/{id} resource, not POST create.
    assert "method: \"PATCH\"" in js
    assert "saveSetupEdit" in js


def test_duplicate_and_delete_do_not_render_secret_material():
    js = _js()
    for bad in (
        "esc(session.model.api_key_ref)",
        "esc(copy.model.api_key_ref)",
        "value=\"${session.model.api_key}\"",
    ):
        assert bad not in js
    assert "model.key_present" in js
    assert "key_present" in js
