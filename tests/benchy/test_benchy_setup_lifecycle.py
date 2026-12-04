"""OSS-002: setup session lifecycle — edit, duplicate, delete, retry, cancel.

The tests exercise the API-facing state machine against the fixture repo and
simulated runtime. No test clones from the network or calls a real model.

Legal transitions under test:

* draft/failed → edit in place (same session id), delete, start/retry
* failed/cancelled → retry with saved inputs (never a second run)
* starting with an active job → cancel only
* started (a run exists) → no destructive setup edit/delete/cancel

Every mutation writes a durable audit event with an actor; duplicate copies
inputs only, never jobs, run links, or a raw secret.
"""

from __future__ import annotations

import json

from benchy.errors import ValidationError
from benchy.states import RunStatus


def _create(api_client, builtins, **overrides):
    bmv = builtins["terminal_bench"]
    body = {
        "repo_url": "fixture://demo-harness",
        "benchmark_version_ids": [bmv.benchmark_version_id],
        "scope": "subset",
        "task_ids": [bmv.task_ids[0]],
        "model_ref": "fixture-model",
        "assistant_harness": "builtin",
        "trials_per_task": 1,
        "verification_repeats": 2,
        "max_usd": 5.0,
        "max_wall_clock_s": 600,
    }
    body.update(overrides)
    response = api_client.post("/api/v1/setup/sessions", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _session(api_client, session_id):
    response = api_client.get(f"/api/v1/setup/sessions/{session_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _events(api_client, session_id):
    response = api_client.get(f"/api/v1/setup/sessions/{session_id}/events")
    assert response.status_code == 200, response.text
    return response.json()["items"]


def _fail_first_resolve(monkeypatch, context):
    real_resolve = context.onboarding.resolve_source
    calls = {"n": 0}

    def flaky_resolve(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValidationError(
                "fake clone failed: unreachable repository",
                fields={"repo_url": "unreachable"},
            )
        return real_resolve(**kwargs)

    monkeypatch.setattr(context.onboarding, "resolve_source", flaky_resolve)
    return calls


def _started_session(api_client, context, builtins):
    session = _create(api_client, builtins)
    started = api_client.post(
        f"/api/v1/setup/sessions/{session['session_id']}:start", json={}
    )
    assert started.status_code == 202, started.text
    context.worker.drain(timeout_s=90)
    current = _session(api_client, session["session_id"])
    assert current["status"] == "started", current["error"]
    assert current["run_id"]
    return current


# -- edit ------------------------------------------------------------------


def test_edit_draft_in_place_preserves_identity_and_audits(api_client, context, builtins):
    created = _create(api_client, builtins)
    session_id = created["session_id"]
    assert len(context.store.list_setup_sessions()) == 1

    edited = api_client.patch(
        f"/api/v1/setup/sessions/{session_id}",
        json={
            "commit": "main",
            "trials_per_task": 3,
            "max_usd": 9.5,
            "actor": "alice",
        },
    )
    assert edited.status_code == 200, edited.text
    payload = edited.json()

    assert payload["session_id"] == session_id
    assert payload["created_at"] == created["created_at"]
    assert payload["updated_at"] >= created["updated_at"]
    assert payload["status"] == "draft"
    assert payload["repo"]["commit"] == "main"
    assert payload["trials_per_task"] == 3
    assert payload["budget"]["max_usd"] == 9.5
    assert payload["run_id"] is None
    # The edit did not create a second session.
    assert len(context.store.list_setup_sessions()) == 1

    events = _events(api_client, session_id)
    kinds = [event["kind"] for event in events]
    assert "setup.session.created" in kinds
    assert "setup.session.edited" in kinds
    edited_event = next(event for event in events if event["kind"] == "setup.session.edited")
    assert edited_event["actor"] == {"type": "user", "id": "alice"}
    assert "trials_per_task" in edited_event["data"]["changed_fields"]
    assert edited_event["data"]["status_before"] == "draft"
    assert edited_event["data"]["status_after"] == "draft"
    # No secret material or internal key reference leaks through the API.
    raw = json.dumps(payload)
    assert "api_key_ref" not in raw
    assert "secret-file://" not in raw


def test_setup_edit_updated_at_never_regresses_when_clock_steps_back(
    api_client, context, builtins, monkeypatch
):
    """A backwards host-clock step must not move a session's audit clock back.

    This host's wall clock is measured to step back by up to ~1.65 s under
    load. The edit must still stamp ``updated_at`` at or above the value
    already stored on the record, and must never rewrite ``created_at``.
    """
    from benchy import hashing
    from benchy import setup as setup_mod

    created = _create(api_client, builtins)
    floor = float(created["updated_at"])
    stepped_back = floor - 1.65  # the worst measured backward step on this host

    # The module clock ``setup`` reads and the hashing clock the floor is
    # taken against both report the stepped-back time.
    monkeypatch.setattr(setup_mod, "now", lambda: stepped_back)
    monkeypatch.setattr(hashing, "now", lambda: stepped_back)

    edited = api_client.patch(
        f"/api/v1/setup/sessions/{created['session_id']}",
        json={
            "commit": "main",
            "trials_per_task": 3,
            "max_usd": 9.5,
            "actor": "alice",
        },
    )
    assert edited.status_code == 200, edited.text
    payload = edited.json()
    assert payload["created_at"] == created["created_at"]
    assert payload["updated_at"] >= floor


def test_setup_second_edit_never_regresses_below_stored_updated_at(
    api_client, context, builtins, monkeypatch
):
    """A later edit must floor against the *stored* stamp, not ``created_at``.

    The edit path composes a fresh record whose ``updated_at`` is the session's
    ``created_at``. Once an earlier edit has advanced the stamp, a backwards
    clock step between created_at and that stamp must not move ``updated_at``
    backwards below the value already persisted.
    """
    from benchy import hashing
    from benchy import setup as setup_mod

    created = _create(api_client, builtins)
    session_id = created["session_id"]
    created_at = float(created["created_at"])

    # Deterministic first edit: the clock sits 5 s ahead, so the stored stamp
    # is unambiguously above created_at regardless of the host clock.
    first_stamp = created_at + 5.0
    monkeypatch.setattr(setup_mod, "now", lambda: first_stamp)
    monkeypatch.setattr(hashing, "now", lambda: first_stamp)
    first = api_client.patch(
        f"/api/v1/setup/sessions/{session_id}",
        json={"trials_per_task": 3, "actor": "alice"},
    )
    assert first.status_code == 200, first.text
    stored = float(first.json()["updated_at"])
    assert stored > created_at

    # The clock steps back by half the gap: still above created_at, but below
    # the stored stamp. Flooring against created_at would regress the record.
    stepped_back = created_at + (stored - created_at) / 2.0
    monkeypatch.setattr(setup_mod, "now", lambda: stepped_back)
    monkeypatch.setattr(hashing, "now", lambda: stepped_back)

    second = api_client.patch(
        f"/api/v1/setup/sessions/{session_id}",
        json={"trials_per_task": 4, "actor": "alice"},
    )
    assert second.status_code == 200, second.text
    payload = second.json()
    assert payload["created_at"] == created["created_at"]
    assert float(payload["updated_at"]) >= stored, (
        f"regressed below stored updated_at: {payload['updated_at']} < {stored}"
    )


def test_edit_is_idempotent_with_an_idempotency_key(api_client, context, builtins):
    created = _create(api_client, builtins)
    session_id = created["session_id"]
    body = {"trials_per_task": 2, "actor": "bob"}
    headers = {"Idempotency-Key": "edit-once"}
    first = api_client.patch(
        f"/api/v1/setup/sessions/{session_id}", json=body, headers=headers
    )
    second = api_client.patch(
        f"/api/v1/setup/sessions/{session_id}", json=body, headers=headers
    )
    assert first.status_code == second.status_code == 200
    assert first.json()["updated_at"] == second.json()["updated_at"]
    assert first.json()["trials_per_task"] == 2
    edited = [
        event
        for event in _events(api_client, session_id)
        if event["kind"] == "setup.session.edited"
    ]
    assert len(edited) == 1


def test_edit_validation_failure_changes_nothing(api_client, context, builtins):
    created = _create(api_client, builtins)
    session_id = created["session_id"]
    before = _session(api_client, session_id)

    bad = api_client.patch(
        f"/api/v1/setup/sessions/{session_id}",
        json={"scope": "subset", "task_ids": ["not-a-real-task"]},
    )
    assert bad.status_code == 422, bad.text
    assert "task_ids" in bad.json()["fields"]

    after = _session(api_client, session_id)
    assert after["updated_at"] == before["updated_at"]
    assert after["selected_task_ids"] == before["selected_task_ids"]
    assert not [
        event
        for event in _events(api_client, session_id)
        if event["kind"] == "setup.session.edited"
    ]


def test_edit_rejects_started_and_cancelled_sessions(api_client, context, builtins):
    started = _started_session(api_client, context, builtins)
    response = api_client.patch(
        f"/api/v1/setup/sessions/{started['session_id']}",
        json={"trials_per_task": 2},
    )
    assert response.status_code == 409, response.text
    assert response.json()["fields"]["run_id"] == started["run_id"]

    cancelled = _create(api_client, builtins)
    api_client.post(f"/api/v1/setup/sessions/{cancelled['session_id']}:start", json={})
    api_client.post(f"/api/v1/setup/sessions/{cancelled['session_id']}:cancel", json={})
    blocked = api_client.patch(
        f"/api/v1/setup/sessions/{cancelled['session_id']}",
        json={"trials_per_task": 2},
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["fields"]["status"] == "cancelled"

    missing = api_client.patch(
        "/api/v1/setup/sessions/setup_does_not_exist", json={"trials_per_task": 2}
    )
    assert missing.status_code == 404


def test_edit_failed_session_resets_to_draft_then_starts(
    api_client, context, builtins, monkeypatch
):
    _fail_first_resolve(monkeypatch, context)
    created = _create(api_client, builtins)
    session_id = created["session_id"]
    api_client.post(f"/api/v1/setup/sessions/{session_id}:start", json={})
    context.worker.drain(timeout_s=60)
    failed = _session(api_client, session_id)
    assert failed["status"] == "failed"
    assert failed["error"]["fields"]["repo_url"] == "unreachable"

    edited = api_client.patch(
        f"/api/v1/setup/sessions/{session_id}",
        json={"trials_per_task": 1, "actor": "carol"},
    )
    assert edited.status_code == 200, edited.text
    draft = edited.json()
    assert draft["status"] == "draft"
    assert draft["error"] is None
    assert draft["run_id"] is None
    # The failed job remains as durable history.
    assert draft["job"]["status"] == "failed"

    restarted = api_client.post(
        f"/api/v1/setup/sessions/{session_id}:start", json={}
    )
    assert restarted.status_code == 202, restarted.text
    context.worker.drain(timeout_s=90)
    final = _session(api_client, session_id)
    assert final["status"] == "started", final["error"]
    assert final["progress"]["run_status"] in {
        RunStatus.COMPLETED.value,
        RunStatus.RUNNING.value,
        RunStatus.QUEUED.value,
    }
    kinds = [event["kind"] for event in _events(api_client, session_id)]
    assert "setup.session.failed" in kinds
    assert "setup.session.edited" in kinds
    assert "setup.session.completed" in kinds


def test_edit_model_change_preserves_the_stored_key_reference(
    api_client, context, builtins
):
    created = _create(
        api_client,
        builtins,
        provider="openai-compatible",
        base_url="https://api.example.invalid/v1",
        api_key="sk-edit-me",
    )
    session_id = created["session_id"]
    assert created["model"]["key_present"] is True
    key_file = context.settings.home / "secrets" / "setup" / f"{session_id}.key"
    assert key_file.exists()
    old_ref = context.store.get_setup_session(session_id)["selection"]["model"]["api_key_ref"]

    edited = api_client.patch(
        f"/api/v1/setup/sessions/{session_id}",
        json={"model_ref": "fixture-model-2", "actor": "frank"},
    )
    assert edited.status_code == 200, edited.text
    payload = edited.json()
    assert payload["model"]["model_id"] == "fixture-model-2"
    assert payload["model"]["key_present"] is True
    record = context.store.get_setup_session(session_id)
    assert record["selection"]["model"]["api_key_ref"] == old_ref
    assert key_file.exists()
    # The replaced session-owned endpoint is swept, not left orphaned.
    endpoints = {endpoint.endpoint_id for endpoint in context.store.list_endpoints()}
    assert record["selection"]["model"]["endpoint_id"] in endpoints
    assert created["model"]["endpoint_id"] not in endpoints


# -- duplicate -------------------------------------------------------------


def test_duplicate_copies_inputs_but_not_links_jobs_or_secrets(
    api_client, context, builtins
):
    secret = "sk-live-do-not-copy-this-value"
    source = _create(
        api_client,
        builtins,
        provider="openai-compatible",
        base_url="https://api.example.invalid/v1",
        api_key=secret,
        trials_per_task=2,
    )
    assert source["session_id"]
    assert not context.store.list_setup_jobs(session_id=source["session_id"])

    duplicated = api_client.post(
        f"/api/v1/setup/sessions/{source['session_id']}:duplicate",
        json={"actor": "dana", "reason": "second attempt"},
    )
    assert duplicated.status_code == 201, duplicated.text
    copy = duplicated.json()

    assert copy["session_id"] != source["session_id"]
    assert copy["status"] == "draft"
    assert copy["created_at"] >= source["created_at"]
    assert copy["run_id"] is None
    assert copy["source_id"] is None
    assert copy["harness_manifest_id"] is None
    assert copy["agent_run_id"] is None
    assert copy["gates"] is None
    assert copy["repo"]["repo_url"] == source["repo"]["repo_url"]
    assert copy["repo"]["commit"] == source["repo"]["commit"]
    assert copy["benchmark_version_ids"] == source["benchmark_version_ids"]
    assert copy["selected_task_ids"] == source["selected_task_ids"]
    assert copy["trials_per_task"] == 2
    assert copy["model"]["model_ref"] == source["model"]["model_ref"]
    assert copy["model"]["provider"] == source["model"]["provider"]
    assert not context.store.list_setup_jobs(session_id=copy["session_id"])
    # No second run and no plaintext secret in the new record/response.
    assert copy["run"] is None
    raw = json.dumps(copy)
    assert secret not in raw
    assert "api_key_ref" not in raw
    assert "secret-file://" not in raw

    events = _events(api_client, copy["session_id"])
    duplicated_event = next(
        event for event in events if event["kind"] == "setup.session.duplicated"
    )
    assert duplicated_event["actor"] == {"type": "user", "id": "dana"}
    assert duplicated_event["data"]["source_session_id"] == source["session_id"]

    # A repeat with the same Idempotency-Key returns the same copy.
    again = api_client.post(
        f"/api/v1/setup/sessions/{source['session_id']}:duplicate",
        json={"actor": "dana", "reason": "second attempt"},
        headers={"Idempotency-Key": "duplicate-once"},
    )
    repeat = api_client.post(
        f"/api/v1/setup/sessions/{source['session_id']}:duplicate",
        json={"actor": "dana", "reason": "second attempt"},
        headers={"Idempotency-Key": "duplicate-once"},
    )
    assert again.status_code == repeat.status_code == 201
    assert again.json()["session_id"] == repeat.json()["session_id"]


def test_duplicate_created_at_never_precedes_source(
    api_client, context, builtins, monkeypatch
):
    """A copy must never be stamped earlier than the session it was copied from.

    The host clock can step backwards under load (NTP/hypervisor resync), so the
    duplicate path must not trust a fresh read over a source timestamp that is
    already later. Pin the clock to a second read 1 s earlier than the first and
    require the copy to clamp up to the source value, not round to a whole
    second.
    """
    from benchy import setup as setup_module

    first_read = 2_000_000.25
    reads = {"n": 0}

    def rewinding_clock():
        reads["n"] += 1
        return first_read if reads["n"] == 1 else first_read - 1.0

    monkeypatch.setattr(setup_module, "now", rewinding_clock)
    source = _create(
        api_client,
        builtins,
        provider="openai-compatible",
        base_url="https://api.example.invalid/v1",
        api_key="sk-duplicate-clock-step",
    )
    assert source["created_at"] == first_read

    duplicated = api_client.post(
        f"/api/v1/setup/sessions/{source['session_id']}:duplicate", json={}
    )
    assert duplicated.status_code == 201, duplicated.text
    copy = duplicated.json()

    assert copy["created_at"] >= source["created_at"]
    # Clamped to the source timestamp exactly: no rounding to whole seconds.
    assert copy["created_at"] == source["created_at"]
    assert copy["created_at"] % 1 != 0
    assert copy["updated_at"] >= copy["created_at"]


def test_duplicate_of_started_session_has_no_run(api_client, context, builtins):
    started = _started_session(api_client, context, builtins)
    copy = api_client.post(
        f"/api/v1/setup/sessions/{started['session_id']}:duplicate", json={}
    )
    assert copy.status_code == 201, copy.text
    payload = copy.json()
    assert payload["status"] == "draft"
    assert payload["run_id"] is None
    assert payload["run"] is None
    assert payload["started"] is False
    assert payload["dashboard_url"] is None
    assert not context.store.list_setup_jobs(session_id=payload["session_id"])
    assert payload["warnings"]


# -- delete ----------------------------------------------------------------


def test_delete_failed_session_cascades_and_is_idempotent(
    api_client, context, builtins, monkeypatch
):
    secret = "sk-delete-me-after-failure"
    _fail_first_resolve(monkeypatch, context)
    created = _create(
        api_client,
        builtins,
        provider="openai-compatible",
        base_url="https://api.example.invalid/v1",
        api_key=secret,
    )
    session_id = created["session_id"]
    api_client.post(f"/api/v1/setup/sessions/{session_id}:start", json={})
    context.worker.drain(timeout_s=60)
    failed = _session(api_client, session_id)
    assert failed["status"] == "failed"
    assert context.store.list_setup_jobs(session_id=session_id)
    secret_path = context.settings.home / "secrets" / "setup" / f"{session_id}.key"
    assert secret_path.exists()

    response = api_client.delete(
        f"/api/v1/setup/sessions/{session_id}", params={"actor": "erin"}
    )
    assert response.status_code == 200, response.text
    deleted = response.json()
    assert deleted["deleted"] is True
    assert deleted["already_deleted"] is False
    assert deleted["previous_status"] == "failed"
    assert deleted["jobs_deleted"] == 1
    assert deleted["secret_deleted"] is True
    assert deleted["audit_event_id"]

    # The session and its jobs are gone; the tombstone and audit remain.
    assert api_client.get(f"/api/v1/setup/sessions/{session_id}").status_code == 404
    assert context.store.list_setup_jobs(session_id=session_id) == []
    assert not secret_path.exists()
    events = context.store.list_events(f"setup-{session_id}")
    deletion = next(event for event in events if event.kind == "setup.session.deleted")
    assert deletion.actor == {"type": "user", "id": "erin"}
    assert deletion.data["jobs_deleted"] == 1

    # Repeat DELETE is idempotent, not a 404 and not a second event.
    repeated = api_client.delete(f"/api/v1/setup/sessions/{session_id}")
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["already_deleted"] is True
    assert repeated.json()["deleted_at"] == deleted["deleted_at"]
    assert len(
        [
            event
            for event in context.store.list_events(f"setup-{session_id}")
            if event.kind == "setup.session.deleted"
        ]
    ) == 1


def test_delete_draft_removes_it_without_a_job(api_client, context, builtins):
    created = _create(api_client, builtins)
    session_id = created["session_id"]
    deleted = api_client.delete(f"/api/v1/setup/sessions/{session_id}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["jobs_deleted"] == 0
    assert api_client.get(f"/api/v1/setup/sessions/{session_id}").status_code == 404
    assert api_client.delete("/api/v1/setup/sessions/setup_missing").status_code == 404


def test_delete_rejects_started_and_cancelled_sessions(api_client, context, builtins):
    started = _started_session(api_client, context, builtins)
    blocked = api_client.delete(f"/api/v1/setup/sessions/{started['session_id']}")
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["fields"]["run_id"] == started["run_id"]

    cancelled = _create(api_client, builtins)
    api_client.post(f"/api/v1/setup/sessions/{cancelled['session_id']}:start", json={})
    api_client.post(f"/api/v1/setup/sessions/{cancelled['session_id']}:cancel", json={})
    blocked = api_client.delete(f"/api/v1/setup/sessions/{cancelled['session_id']}")
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["fields"]["status"] == "cancelled"


def test_shared_secret_survives_until_the_last_reference_is_deleted(
    api_client, context, builtins
):
    source = _create(
        api_client,
        builtins,
        provider="openai-compatible",
        base_url="https://api.example.invalid/v1",
        api_key="sk-shared-secret",
    )
    copy = api_client.post(
        f"/api/v1/setup/sessions/{source['session_id']}:duplicate", json={}
    ).json()
    secret_path = (
        context.settings.home / "secrets" / "setup" / f"{source['session_id']}.key"
    )
    assert secret_path.exists()

    first = api_client.delete(f"/api/v1/setup/sessions/{source['session_id']}")
    assert first.status_code == 200, first.text
    assert first.json()["secret_deleted"] is False
    assert secret_path.exists(), "a secret still referenced by the duplicate was removed"

    second = api_client.delete(f"/api/v1/setup/sessions/{copy['session_id']}")
    assert second.status_code == 200, second.text
    assert second.json()["secret_deleted"] is True
    assert not secret_path.exists()


# -- retry / cancel transitions -------------------------------------------


def test_retry_and_cancel_illegal_transitions_are_explicit(api_client, context, builtins):
    draft = _create(api_client, builtins)
    retry = api_client.post(f"/api/v1/setup/sessions/{draft['session_id']}:retry", json={})
    assert retry.status_code == 409, retry.text
    assert retry.json()["fields"]["status"] == "draft"

    cancel = api_client.post(f"/api/v1/setup/sessions/{draft['session_id']}:cancel", json={})
    assert cancel.status_code == 409, cancel.text

    started = _started_session(api_client, context, builtins)
    cancel_run = api_client.post(
        f"/api/v1/setup/sessions/{started['session_id']}:cancel", json={}
    )
    assert cancel_run.status_code == 409, cancel_run.text
    assert cancel_run.json()["fields"]["run_id"] == started["run_id"]

    # Cancelling a failed/cancelled session is an idempotent no-op.
    cancelled = _create(api_client, builtins)
    api_client.post(f"/api/v1/setup/sessions/{cancelled['session_id']}:start", json={})
    api_client.post(f"/api/v1/setup/sessions/{cancelled['session_id']}:cancel", json={})
    again = api_client.post(
        f"/api/v1/setup/sessions/{cancelled['session_id']}:cancel", json={}
    )
    assert again.status_code == 200
    assert again.json()["status"] == "cancelled"


def test_retry_idempotent_while_active_and_after_success(
    api_client, context, builtins, monkeypatch
):
    _fail_first_resolve(monkeypatch, context)
    created = _create(api_client, builtins)
    session_id = created["session_id"]
    api_client.post(f"/api/v1/setup/sessions/{session_id}:start", json={})
    context.worker.drain(timeout_s=60)
    failed = _session(api_client, session_id)
    assert failed["status"] == "failed"

    first = api_client.post(f"/api/v1/setup/sessions/{session_id}:retry", json={})
    second = api_client.post(f"/api/v1/setup/sessions/{session_id}:retry", json={})
    assert first.status_code == second.status_code == 202
    assert first.json()["job"]["job_id"] == second.json()["job"]["job_id"]
    assert len(context.store.list_setup_jobs(session_id=session_id)) == 2

    context.worker.drain(timeout_s=90)
    final = _session(api_client, session_id)
    assert final["status"] == "started", final["error"]

    replay = api_client.post(f"/api/v1/setup/sessions/{session_id}:retry", json={})
    assert replay.status_code == 202
    assert replay.json()["run_id"] == final["run_id"]
    assert len(context.store.list_setup_jobs(session_id=session_id)) == 2
    kinds = [event["kind"] for event in _events(api_client, session_id)]
    assert kinds.count("setup.session.retried") == 1


def test_actions_are_server_owned_and_honest(api_client, context, builtins):
    draft = _create(api_client, builtins)
    actions = draft["actions"]
    assert actions["edit"]["allowed"] is True
    assert actions["duplicate"]["allowed"] is True
    assert actions["delete"]["allowed"] is True
    assert actions["start"]["allowed"] is True
    assert actions["retry"]["allowed"] is False
    assert "failed or cancelled" in actions["retry"]["reason"]

    started = _started_session(api_client, context, builtins)
    blocked = started["actions"]
    assert blocked["edit"]["allowed"] is False
    assert blocked["delete"]["allowed"] is False
    assert "already produced a run" in blocked["edit"]["reason"]
    assert blocked["start"]["allowed"] is False
    assert blocked["duplicate"]["allowed"] is True


def test_retry_cancelled_session_uses_saved_inputs(api_client, context, builtins):
    created = _create(api_client, builtins)
    session_id = created["session_id"]
    api_client.post(f"/api/v1/setup/sessions/{session_id}:start", json={})
    cancelled = api_client.post(
        f"/api/v1/setup/sessions/{session_id}:cancel", json={"reason": "pause"}
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    first_job = cancelled.json()["job"]["job_id"]

    retried = api_client.post(
        f"/api/v1/setup/sessions/{session_id}:retry", json={"actor": "gina"}
    )
    assert retried.status_code == 202, retried.text
    assert retried.json()["status"] == "starting"
    assert retried.json()["job"]["job_id"] != first_job
    assert retried.json()["repo"]["repo_url"] == created["repo"]["repo_url"]
    assert retried.json()["selected_task_ids"] == created["selected_task_ids"]

    context.worker.drain(timeout_s=90)
    final = _session(api_client, session_id)
    assert final["status"] == "started", final["error"]
    assert final["run_id"]
    kinds = [event["kind"] for event in _events(api_client, session_id)]
    assert "setup.session.cancelled" in kinds
    assert "setup.session.retried" in kinds


def test_retry_after_cancel_reports_the_new_job_even_if_the_clock_steps_back(
    api_client, context, builtins, monkeypatch
):
    """A retried setup must never answer with the cancelled job's id.

    Cancel and retry are two requests milliseconds apart. Under host load
    ``time.time()`` can step backwards between them (WSL2 syncs to the Windows
    clock), and the API picked "the" job of a session by ``created_at`` — so the
    retry response reported the *cancelled* job even though a second job row
    existed. The current job is now the last inserted row, which cannot depend
    on the clock.
    """
    created = _create(api_client, builtins)
    session_id = created["session_id"]
    api_client.post(f"/api/v1/setup/sessions/{session_id}:start", json={})
    cancelled = api_client.post(
        f"/api/v1/setup/sessions/{session_id}:cancel", json={"reason": "pause"}
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    first_job = cancelled.json()["job"]["job_id"]

    stale = context.store.get_setup_job(first_job)["created_at"] - 5.0
    monkeypatch.setattr("benchy.setup.now", lambda: stale)
    retried = api_client.post(
        f"/api/v1/setup/sessions/{session_id}:retry", json={"actor": "gina"}
    )
    assert retried.status_code == 202, retried.text
    reported = retried.json()["job"]["job_id"]
    assert reported != first_job
    jobs = context.store.list_setup_jobs(session_id=session_id)
    assert len(jobs) == 2, jobs
    assert set(job["job_id"] for job in jobs) == {first_job, reported}
    assert _session(api_client, session_id)["job"]["job_id"] == reported


def test_events_endpoint_404s_after_delete(api_client, context, builtins):
    created = _create(api_client, builtins)
    session_id = created["session_id"]
    api_client.delete(f"/api/v1/setup/sessions/{session_id}")
    assert api_client.get(f"/api/v1/setup/sessions/{session_id}/events").status_code == 404
