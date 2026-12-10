"""Track Q productization tests: auth, storage seam, observability, signing.

Local-first: every test passes without cloud infrastructure. Postgres/S3
adapters are exercised only as honest errors when their DSN/bucket + driver
are absent (skipped semantics in docs, explicit raises here). Bundles are
synthetic (no worker drain) except where noted; unsigned v1 bundles must
keep verifying.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from benchy.hashing import sha256_bytes, sha256_file, sha256_json


# ---------------------------------------------------------------------------
# Synthetic bundle helper (minimal layout that passes EvidenceService.verify)
# ---------------------------------------------------------------------------


def _synthetic_bundle(tmp_path: Path, *, run_id: str = "run_synth") -> Path:
    bundle = tmp_path / "bundle"
    (bundle / "artifacts").mkdir(parents=True)
    blob = b"hello artifact\n"
    sha = sha256_bytes(blob)
    (bundle / "artifacts" / sha).write_bytes(blob)
    events = b""
    (bundle / "events.jsonl").write_bytes(events)
    manifest: dict = {
        "bundle_format": "benchy/1",
        "schema_version": 1,
        "run_id": run_id,
        "created_at": 0.0,
        "spec": {"arms": [], "task_ids": [], "harness_manifest_id": "harness_x"},
        "artifacts": [
            {"name": "hello.txt", "sha256": sha, "size": len(blob),
             "media_type": "text/plain", "kind": "artifact"}
        ],
        "events_sha256": sha256_bytes(events),
        "summary": {"verification": {"repeats_per_trial": 2, "detail": []}},
        "reports": {},
    }
    manifest["digest"] = sha256_json(manifest)
    (bundle / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    return bundle


# ---------------------------------------------------------------------------
# Auth: default open local (v1 preserved)
# ---------------------------------------------------------------------------


def test_auth_default_open_local(monkeypatch):
    from benchy.auth import AuthConfig, authenticate_token, principal_from_headers

    monkeypatch.delenv("BENCHY_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BENCHY_GITHUB_CLIENT_ID", raising=False)
    monkeypatch.delenv("BENCHY_GITHUB_CLIENT_SECRET", raising=False)
    cfg = AuthConfig.from_env({})
    assert cfg.mode == "open"
    assert cfg.enforcement_on is False
    assert authenticate_token(None, cfg).user_id == "local-admin"
    assert authenticate_token("anything", cfg).is_admin is True
    assert principal_from_headers({}, cfg).kind == "local"


def test_auth_token_enforced(monkeypatch):
    from benchy.auth import AuthConfig, authenticate_token, principal_from_headers
    from benchy.errors import PolicyError

    cfg = AuthConfig.from_env({"BENCHY_AUTH_TOKEN": "s3cr3t-token"})
    assert cfg.mode == "token"
    assert cfg.enforcement_on is True
    assert authenticate_token("s3cr3t-token", cfg).kind == "token"
    with pytest.raises(PolicyError):
        authenticate_token("wrong", cfg)
    with pytest.raises(PolicyError):
        authenticate_token(None, cfg)
    assert principal_from_headers({"Authorization": "Bearer s3cr3t-token"}, cfg).kind == "token"
    assert principal_from_headers({"X-Benchy-Token": "s3cr3t-token"}, cfg).kind == "token"
    with pytest.raises(PolicyError):
        principal_from_headers({}, cfg)


def test_auth_middleware_dependency_open_vs_token():
    from benchy.auth import AuthConfig, make_auth_dependency
    from benchy.errors import PolicyError

    class _Req:
        class url:  # minimal fakes
            path = "/api/v1/runs"

        headers: dict = {}

    open_dep = make_auth_dependency(AuthConfig.from_env({}))
    assert open_dep(_Req()).user_id == "local-admin"
    token_dep = make_auth_dependency(AuthConfig.from_env({"BENCHY_AUTH_TOKEN": "tok"}))
    with pytest.raises(PolicyError):
        token_dep(_Req())


def test_project_isolation_no_cross_project_reads(context):
    from benchy.auth import (
        LOCAL_PRINCIPAL,
        Principal,
        assert_project_access,
        filter_projects,
        get_run_for_principal,
        list_runs_for_principal,
    )
    from benchy.errors import NotFound, PolicyError

    p_a = context.store.create_project("team-a")
    p_b = context.store.create_project("team-b")
    restricted = Principal(kind="oauth", user_id="github:alice",
                           project_ids=frozenset({p_a.project_id}), is_admin=False)
    # Project-level gate.
    assert_project_access(restricted, p_a.project_id) is None
    with pytest.raises(PolicyError):
        assert_project_access(restricted, p_b.project_id)
    assert [p.name for p in filter_projects(restricted, [p_a, p_b])] == ["team-a"]
    assert len(filter_projects(LOCAL_PRINCIPAL, [p_a, p_b])) == 2
    # Run-level: craft two runs via the store directly is heavy; instead
    # verify the helper hides a run owned by another project as NotFound.
    # Use the run_factory path for a real run owned by the default project.
    other = Principal(kind="oauth", user_id="github:bob",
                      project_ids=frozenset({"proj_other"}), is_admin=False)
    # No run exists yet with this id — NotFound either way, but the helper
    # must not leak existence: both missing and foreign raise NotFound.
    with pytest.raises(NotFound):
        get_run_for_principal(context.store, other, "run_missing_xyz")
    assert list_runs_for_principal(context.store, other) == []


def test_project_isolation_hides_foreign_run(context, run_factory):
    from benchy.auth import Principal, get_run_for_principal
    from benchy.errors import NotFound

    run = run_factory(tasks=["write-greeting"])
    foreign = Principal(kind="oauth", user_id="github:mallory",
                        project_ids=frozenset({"proj_not_owner"}), is_admin=False)
    with pytest.raises(NotFound):
        get_run_for_principal(context.store, foreign, run.run_id)
    owner = Principal(kind="token", user_id="token-operator",
                      project_ids=frozenset({run.project_id}), is_admin=False)
    assert get_run_for_principal(context.store, owner, run.run_id).run_id == run.run_id


def test_session_create_verify_revoke():
    from benchy.auth import AuthConfig, SessionManager
    from benchy.errors import PolicyError

    cfg = AuthConfig.from_env({"BENCHY_AUTH_TOKEN": "session-secret-value"})
    manager = SessionManager(cfg)
    token = manager.create(
        type("P", (), {"user_id": "github:alice", "kind": "oauth"})()  # type: ignore[arg-type]
    )
    principal = manager.verify(token)
    assert principal is not None
    assert principal.user_id == "github:alice"
    assert manager.verify("tampered.token") is None
    manager.revoke(token)
    assert manager.verify(token) is None
    with pytest.raises(PolicyError):
        manager.principal_for(token)


def test_github_oauth_honest_without_secrets():
    from benchy.auth import (
        AuthConfig,
        exchange_github_code,
        github_authorization_url,
        principal_from_github_user,
    )
    from benchy.errors import ValidationError

    cfg = AuthConfig.from_env({})
    with pytest.raises(ValidationError, match="not configured"):
        github_authorization_url(cfg)
    with pytest.raises(ValidationError, match="not configured"):
        exchange_github_code(cfg, "some-code")
    # When configured, the constructor itself fails honestly without a code.
    configured = AuthConfig.from_env(
        {"BENCHY_GITHUB_CLIENT_ID": "id", "BENCHY_GITHUB_CLIENT_SECRET": "sec"}
    )
    with pytest.raises(ValidationError, match="auth code"):
        exchange_github_code(configured, "")
    # URL building is offline and well-formed.
    url = github_authorization_url(configured, state="st123")
    assert url.startswith("https://github.com/login/oauth/authorize")
    assert "client_id=id" in url
    assert "state=st123" in url
    # Principal mapping never fabricates a token.
    principal = principal_from_github_user({"login": "octocat"})
    assert principal.user_id == "github:octocat"
    assert principal.kind == "oauth"


def test_quota_stub_permissive_and_validated():
    from benchy.auth import QuotaPolicy, check_quota
    from benchy.errors import ValidationError

    assert QuotaPolicy().to_dict()["enforced"] is False
    check_quota(QuotaPolicy(), cost_usd=12.5)  # no-op locally
    with pytest.raises(ValidationError):
        check_quota(QuotaPolicy(), cost_usd=-1.0)


def test_audit_auth_change_writes_jsonl_and_event(context, tmp_path, monkeypatch):
    from benchy.auth import LOCAL_PRINCIPAL, audit_auth_change

    monkeypatch.setenv("BENCHY_HOME", str(tmp_path / "home"))
    record = audit_auth_change(
        principal=LOCAL_PRINCIPAL, action="token.rotated", target="proj_x",
        detail="test", store=context.store, run_id="run_audit_test",
    )
    assert record["action"] == "token.rotated"
    events = context.store.list_events("run_audit_test")
    assert any(e.kind == "auth.changed" for e in events)
    mirror = tmp_path / "home" / "audit" / "auth.jsonl"
    assert mirror.exists()
    line = json.loads(mirror.read_text().splitlines()[-1])
    assert line["action"] == "token.rotated"


# ---------------------------------------------------------------------------
# Storage seam: SQLite default, cloud behind flags (honest skip/raise)
# ---------------------------------------------------------------------------


def test_storage_default_sqlite_and_fs(settings, monkeypatch):
    from benchy.storage import backend_description, get_artifact_store, get_store

    monkeypatch.delenv("BENCHY_DATABASE_URL", raising=False)
    monkeypatch.delenv("BENCHY_ARTIFACT_S3", raising=False)
    desc = backend_description({})
    assert desc["database"] == "sqlite"
    assert desc["artifacts"] == "fs"
    store = get_store(settings, env={})
    try:
        projects = store.list_projects()
        assert isinstance(projects, list)
    finally:
        store.close()
    artifacts = get_artifact_store(settings, env={})
    artifact = artifacts.put_bytes(b"benchy-seam-check", "seam.txt", "text/plain")
    assert artifacts.has(artifact.sha256)
    assert artifacts.get_text(artifact.sha256) == "benchy-seam-check"


def test_storage_postgres_requires_dsn_and_driver(monkeypatch):
    from benchy.storage import PostgresStore

    monkeypatch.delenv("BENCHY_DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="BENCHY_DATABASE_URL"):
        PostgresStore("")
    try:
        PostgresStore("postgres://localhost/db")
    except RuntimeError as exc:
        # Either the driver is missing (local env) or a real connection
        # attempt would be required — both are honest, never a green fake.
        assert "psycopg" in str(exc) or "driver" in str(exc).lower()


def test_storage_s3_requires_bucket_and_driver():
    from benchy.storage import S3ArtifactStore

    with pytest.raises(RuntimeError, match="BENCHY_ARTIFACT_S3"):
        S3ArtifactStore("")
    with pytest.raises(RuntimeError, match="s3://"):
        S3ArtifactStore("not-a-uri")
    try:
        S3ArtifactStore("s3://benchy-bucket/prefix")
    except RuntimeError as exc:
        assert "boto3" in str(exc) or "driver" in str(exc).lower()


def _present_driver(monkeypatch, name: str) -> None:
    """Make ``import <name>`` succeed without installing the real driver."""
    import sys
    import types

    monkeypatch.setitem(sys.modules, name, types.ModuleType(name))


def _absent_driver(monkeypatch, name: str) -> None:
    """Make ``import <name>`` raise ImportError (a ``None`` entry does that)."""
    import sys

    monkeypatch.setitem(sys.modules, name, None)


def test_storage_postgres_fails_closed_without_driver(monkeypatch):
    """No psycopg → the existing clear RuntimeError naming the driver."""
    import benchy.storage as storage

    _absent_driver(monkeypatch, "psycopg")
    with pytest.raises(RuntimeError, match="psycopg"):
        storage.PostgresStore("postgres://localhost/db")
    with pytest.raises(RuntimeError, match="psycopg"):
        storage.get_store(env={"BENCHY_DATABASE_URL": "postgres://x"})


def test_storage_postgres_seam_fails_closed_with_named_error(monkeypatch):
    """psycopg present → a named NotImplementedError, never a half-working store."""
    import benchy.storage as storage

    _present_driver(monkeypatch, "psycopg")
    with pytest.raises(NotImplementedError) as excinfo:
        storage.get_store(env={"BENCHY_DATABASE_URL": "postgres://x"})
    message = str(excinfo.value)
    assert "Postgres" in message
    assert "seam" in message
    assert "not implemented" in message
    assert "sqlite" in message.lower()


def test_storage_postgres_seam_never_attribute_error(monkeypatch):
    """A constructed stub may only fail with NotImplementedError (if lazy)."""
    import benchy.storage as storage

    _present_driver(monkeypatch, "psycopg")
    try:
        store = storage.get_store(env={"BENCHY_DATABASE_URL": "postgres://x"})
    except NotImplementedError:
        return
    with pytest.raises(NotImplementedError):
        store.get_run("run_does_not_exist")


def test_storage_s3_fails_closed_without_driver(monkeypatch):
    import benchy.storage as storage

    _absent_driver(monkeypatch, "boto3")
    with pytest.raises(RuntimeError, match="boto3"):
        storage.S3ArtifactStore("s3://bucket/prefix")
    with pytest.raises(RuntimeError, match="boto3"):
        storage.get_artifact_store(env={"BENCHY_ARTIFACT_S3": "s3://bucket/prefix"})


def test_storage_s3_seam_fails_closed_with_named_error(monkeypatch):
    import benchy.storage as storage

    _present_driver(monkeypatch, "boto3")
    with pytest.raises(NotImplementedError) as excinfo:
        storage.get_artifact_store(env={"BENCHY_ARTIFACT_S3": "s3://bucket/prefix"})
    message = str(excinfo.value)
    assert "S3" in message
    assert "seam" in message
    assert "not implemented" in message
    assert "filesystem" in message.lower()


def test_storage_s3_seam_never_attribute_error(monkeypatch):
    import benchy.storage as storage

    _present_driver(monkeypatch, "boto3")
    try:
        artifacts = storage.get_artifact_store(env={"BENCHY_ARTIFACT_S3": "s3://b/p"})
    except NotImplementedError:
        return
    with pytest.raises(NotImplementedError):
        artifacts.get_bytes("0" * 64)


def test_storage_backend_description_unchanged_by_seam(monkeypatch):
    """The description reports the requested backend honestly, without opening it."""
    from benchy.storage import backend_description

    assert backend_description({})["database"] == "sqlite"
    assert backend_description({})["artifacts"] == "fs"
    assert backend_description({"BENCHY_DATABASE_URL": "postgres://x"})["database"] == "postgres"
    assert backend_description({"BENCHY_DATABASE_URL": "postgres://x"})["database_url_set"] == "yes"
    assert backend_description({"BENCHY_ARTIFACT_S3": "s3://b/p"})["artifacts"] == "s3"


def test_storage_factories_only_used_by_context():
    """Grep-level: only benchy/context.py wires the storage factories."""
    repo_root = Path(__file__).resolve().parents[2]
    offenders = []
    for path in sorted((repo_root / "benchy").rglob("*.py")):
        if path.name == "storage.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "storage.get_store" in text or "storage.get_artifact_store" in text:
            offenders.append(str(path.relative_to(repo_root)))
    assert offenders == [str(Path("benchy") / "context.py")]


def test_storage_factory_respects_env_flags():
    from benchy.storage import backend_description

    assert backend_description({"BENCHY_DATABASE_URL": "postgres://h/db"})["database"] == "postgres"
    assert backend_description({"BENCHY_ARTIFACT_S3": "s3://b/p"})["artifacts"] == "s3"
    assert backend_description({"BENCHY_DATABASE_BACKEND": "sqlite",
                                "BENCHY_ARTIFACT_BACKEND": "fs"})["database"] == "sqlite"


def test_storage_queue_semantics_documented():
    from benchy.storage import POSTGRES_CLAIM_SQL, QUEUE_SEMANTICS

    assert "SKIP LOCKED" in POSTGRES_CLAIM_SQL
    assert "BEGIN IMMEDIATE" in QUEUE_SEMANTICS


def test_storage_factories_select_configured_adapters(settings, monkeypatch):
    import benchy.storage as storage

    class FakePostgres:
        def __init__(self, dsn: str):
            self.dsn = dsn

    class FakeS3:
        def __init__(self, uri: str):
            self.uri = uri

    monkeypatch.setattr(storage, "PostgresStore", FakePostgres)
    monkeypatch.setattr(storage, "S3ArtifactStore", FakeS3)
    pg = storage.get_store(env={"BENCHY_DATABASE_URL": "postgres://localhost/db"})
    assert isinstance(pg, FakePostgres) and pg.dsn == "postgres://localhost/db"
    s3 = storage.get_artifact_store(env={"BENCHY_ARTIFACT_S3": "s3://bucket/prefix"})
    assert isinstance(s3, FakeS3) and s3.uri == "s3://bucket/prefix"
    # Explicit backend overrides can force the local default even when a URL
    # is present in the environment.
    local = storage.get_store(settings, env={
        "BENCHY_DATABASE_URL": "postgres://localhost/db",
        "BENCHY_DATABASE_BACKEND": "sqlite",
    })
    assert not isinstance(local, FakePostgres)
    local.close()


def test_context_uses_storage_factories_and_reports_backend(settings, monkeypatch):
    import benchy.context as context_module
    from benchy.context import AppContext
    from benchy.storage import LocalArtifactAdapter, SQLiteStoreAdapter

    calls: list[str] = []
    real_store = SQLiteStoreAdapter(settings)
    real_artifacts = LocalArtifactAdapter(settings)

    def _store(_settings=None, **_kwargs):
        calls.append("store")
        return real_store

    def _artifacts(_settings=None, **_kwargs):
        calls.append("artifacts")
        return real_artifacts

    monkeypatch.setattr(context_module.storage, "get_store", _store)
    monkeypatch.setattr(context_module.storage, "get_artifact_store", _artifacts)
    monkeypatch.delenv("BENCHY_DATABASE_URL", raising=False)
    monkeypatch.delenv("BENCHY_ARTIFACT_S3", raising=False)
    ctx = AppContext.create(settings, runtime="simulated", start_worker=False)
    try:
        assert calls == ["store", "artifacts"]
        assert ctx.store is real_store
        assert ctx.artifacts is real_artifacts
        assert ctx.storage_backend["database"] == "sqlite"
        assert ctx.storage_backend["artifacts"] == "fs"
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# Observability: disabled by default, no-op spans, redaction
# ---------------------------------------------------------------------------


def test_observability_disabled_by_default():
    from benchy.observability import ObservabilityConfig, Tracer, is_enabled

    cfg = ObservabilityConfig.from_env({})
    assert cfg.enabled is False
    assert is_enabled(cfg) is False
    tracer = Tracer(cfg)
    assert tracer.enabled is False
    assert tracer.is_recording() is False
    with tracer.span("trial.execute") as span:
        span.set_attribute("benchy.run_id", "run_x")  # must not raise
    # No fake span: the stand-in never produces a span context and nothing is
    # recorded by the local exporter.
    assert tracer.start_span("trial.execute").get_span_context() is None
    assert tracer.snapshot_spans() == []


def test_observability_span_attributes_and_vocabulary():
    from benchy.observability import (
        REQUIRED_SPAN_NAMES,
        benchy_attributes,
        get_metrics,
        get_tracer,
    )

    for name in ("run.plan", "trial.execute", "sandbox.create", "sandbox.exec",
                 "sandbox.destroy", "gateway.call", "verifier.run"):
        assert name in REQUIRED_SPAN_NAMES
    attrs = benchy_attributes(run_id="run_1", trial_id="trial_1", task_id="t",
                              model_id="m", node_id="n", attempt=2,
                              failure_class="NONE")
    assert attrs["benchy.run_id"] == "run_1"
    assert attrs["benchy.attempt"] == 2
    assert len(attrs) == 7
    metrics = get_metrics()
    metrics.reset()
    metrics.queue_depth(3, run_id="run_1")
    metrics.trial_latency(1.25, trial_id="trial_1", model_id="m")
    metrics.infra_failure("TIMEOUT")
    metrics.verifier_disagreement(trial_id="trial_1")
    metrics.cost_per_trial(0.42, trial_id="trial_1", model_id="m")
    snapshot = metrics.snapshot().to_dict()
    assert snapshot["gauges"]["benchy.queue_depth{run_id=run_1}"] == 3.0
    assert snapshot["counters"]["benchy.infra_failures{failure_class=TIMEOUT}"] == 1.0
    assert snapshot["histogram_count"]["benchy.trial_latency_s{model_id=m,trial_id=trial_1}"] == 1
    assert get_tracer().enabled is False


def test_observability_redaction():
    from benchy.observability import redact

    assert redact({"api_key": "x", "ok": "y"})["api_key"] == "***"
    assert redact({"nested": {"access_token": "t"}})["nested"]["access_token"] == "***"
    assert "sk-***" in redact("key sk-AAAAAAAAAAAAAAAAAAAA end") or "***" in redact("sk-AAAAAAAAAAAAAAAAAAAA")
    assert redact({"prompt": "hello"})["prompt"] == "hello"
    assert redact([{"password": "p"}])[0]["password"] == "***"


def test_observability_install_disabled_is_noop(monkeypatch):
    from benchy.observability import install_otel

    monkeypatch.delenv("BENCHY_OTEL_ENABLED", raising=False)
    assert install_otel()["status"] == "disabled"


def test_observability_in_memory_exporter_records_enabled_spans():
    from benchy.observability import (
        ATTRIBUTE_KEYS,
        ObservabilityConfig,
        Tracer,
        benchy_attributes,
    )

    cfg = ObservabilityConfig(enabled=True, exporter="none")
    tracer = Tracer(cfg)
    assert tracer.enabled is True
    with tracer.span(
        "trial.execute",
        benchy_attributes(run_id="run_1", trial_id="trial_1", task_id="task_1",
                          model_id="m", node_id="n", attempt=1),
    ) as span:
        span.set_attribute("benchy.failure_class", "NONE")
        span.add_event("checkpoint.created", {"benchy.checkpoint_id": "ckpt_1"})
    spans = tracer.snapshot_spans()
    assert len(spans) == 1
    record = spans[0]
    assert record["name"] == "trial.execute"
    assert len(record["trace_id"]) == 32
    assert set(ATTRIBUTE_KEYS) <= set(record["attributes"])
    assert record["attributes"]["benchy.run_id"] == "run_1"
    assert record["events"][0]["name"] == "checkpoint.created"
    assert record["ended_at"] >= record["started_at"]
    # A disabled tracer is a hard no-op: nothing recorded.
    assert Tracer(ObservabilityConfig(enabled=False)).snapshot_spans() == []


def test_observability_instrumented_run_emits_spans_and_metrics(context, run_factory):
    from benchy.observability import (
        ATTRIBUTE_KEYS,
        REQUIRED_SPAN_NAMES,
        ObservabilityConfig,
        get_metrics,
        get_tracer,
    )

    old_runtime = context.settings.runtime
    # Use the real fixture harness subprocess so sandbox.exec is genuinely
    # exercised (simulated mode writes files without executing a command).
    context.settings.runtime = "process"
    tracer = get_tracer(ObservabilityConfig(enabled=True, exporter="none"))
    metrics = get_metrics(ObservabilityConfig(enabled=True, exporter="none"))
    tracer.clear_spans()
    metrics.reset()
    try:
        run = run_factory(tasks=["write-greeting"])
        context.worker.drain(timeout_s=60)
        spans = tracer.snapshot_spans()
        snapshot = metrics.snapshot().to_dict()
    finally:
        context.settings.runtime = old_runtime
        get_tracer(ObservabilityConfig(enabled=False))
        get_metrics(ObservabilityConfig(enabled=False))
    assert context.store.get_run(run.run_id).status.value == "COMPLETED"
    names = {span["name"] for span in spans}
    assert REQUIRED_SPAN_NAMES <= names, REQUIRED_SPAN_NAMES - names
    trial_spans = [span for span in spans if span["name"] == "trial.execute"]
    assert trial_spans
    assert set(ATTRIBUTE_KEYS) <= set(trial_spans[0]["attributes"])
    assert trial_spans[0]["attributes"]["benchy.run_id"] == run.run_id
    assert trial_spans[0]["attributes"]["benchy.task_id"] == "write-greeting"
    assert trial_spans[0]["trace_id"]
    trial = context.store.list_trials(run.run_id)[0]
    assert trial.verification["trace_id"] == trial_spans[0]["trace_id"]
    assert any(key.startswith("benchy.queue_depth") for key in snapshot["gauges"])
    assert any(key.startswith("benchy.trial_latency_s") for key in snapshot["histogram_count"])
    assert any(key.startswith("benchy.cost_per_trial_usd") for key in snapshot["histogram_count"])
    assert any(key.startswith("benchy.cost_usd") for key in snapshot["counters"])


# ---------------------------------------------------------------------------
# Signing: unsigned-safe, tamper fails, SBOM sidecar
# ---------------------------------------------------------------------------


def test_signing_unsigned_bundle_still_verifies(context, tmp_path):
    from benchy.signing import check_bundle_signature, verify_bundle_with_signature

    bundle = _synthetic_bundle(tmp_path)
    result = context.evidence.verify_bundle(bundle)
    assert result.ok, result.errors
    sig = check_bundle_signature(bundle, b"any-key")
    assert sig.status == "unsigned"
    combined = verify_bundle_with_signature(context.evidence, bundle, signer=b"any-key")
    assert combined["ok"] is True
    assert combined["signature"]["status"] == "unsigned"


def test_signing_sign_then_verify_and_tamper_fails(context, tmp_path):
    from benchy.signing import HmacSigner, verify_signature

    bundle = _synthetic_bundle(tmp_path)
    signer = HmacSigner(b"test-signing-key", key_id="test")
    sidecar = __import__("benchy.signing", fromlist=["sign_bundle"]).sign_bundle(bundle, signer)
    assert sidecar.exists()
    record = json.loads(sidecar.read_text())
    assert record["algorithm"] == "hmac-sha256"
    assert record["manifest_digest"] in json.dumps(record)
    # Sidecar is additive: v1 verification still passes.
    assert context.evidence.verify_bundle(bundle).ok
    assert verify_signature(bundle, signer).status == "valid"
    # Tampering the manifest invalidates the signature.
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest["run_id"] = "run_forged"
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    assert verify_signature(bundle, signer).status == "invalid"
    assert not context.evidence.verify_bundle(bundle).ok


def test_signing_artifact_tamper_fails_bundle_verification(context, tmp_path):
    from benchy.signing import HmacSigner, verify_bundle_with_signature

    bundle = _synthetic_bundle(tmp_path)
    signer = HmacSigner(b"k" * 16)
    __import__("benchy.signing", fromlist=["sign_bundle"]).sign_bundle(bundle, signer)
    # Tamper one artifact byte: v1 hash check must fail (signing cannot
    # mask tampering because it covers the manifest digest, not blobs).
    blob = next((bundle / "artifacts").iterdir())
    data = bytearray(blob.read_bytes())
    data[0] ^= 1
    blob.write_bytes(bytes(data))
    combined = verify_bundle_with_signature(context.evidence, bundle, signer=signer)
    assert combined["ok"] is False
    assert any("hash mismatch" in e for e in combined["errors"])


def test_signing_sbom_sidecar_and_signed_with_sbom(context, tmp_path):
    from benchy.signing import (
        HmacSigner,
        generate_sbom_from_manifest,
        load_signature_sidecar,
        sign_bundle_with_sbom,
        verify_signature,
        write_sbom,
    )

    bundle = _synthetic_bundle(tmp_path)
    manifest = json.loads((bundle / "manifest.json").read_text())
    sbom = generate_sbom_from_manifest(manifest, image_digests={"app:1.0": "sha256:" + "a" * 64})
    assert sbom["bom-format"] == "CycloneDX"
    assert any(c["name"] == "hello.txt" for c in sbom["components"])
    assert any(c["kind"] == "image" for c in sbom["components"])
    signer = HmacSigner(b"sbom-key")
    paths = sign_bundle_with_sbom(bundle, signer, image_digests={"app:1.0": "sha256:" + "a" * 64})
    assert paths["sbom"].exists() and paths["signature"].exists()
    assert load_signature_sidecar(bundle)["sbom"]
    assert verify_signature(bundle, signer).status == "valid"


def test_signing_hmac_refuses_missing_key(monkeypatch):
    from benchy.signing import HmacSigner

    monkeypatch.delenv("BENCHY_SIGNING_HMAC_KEY", raising=False)
    with pytest.raises(ValueError, match="BENCHY_SIGNING_HMAC_KEY"):
        HmacSigner.from_env()


def test_bundle_export_unsigned_by_default(context, run_factory, monkeypatch):
    from benchy.report import build_summary, render_markdown

    monkeypatch.delenv("BENCHY_SIGNING_HMAC_KEY", raising=False)
    monkeypatch.delenv("BENCHY_SIGNING_ENABLED", raising=False)
    run = run_factory(tasks=["write-greeting"])
    context.worker.drain(timeout_s=40)
    final = context.store.get_run(run.run_id)
    bundle = Path(final.recovery["bundle"]["path"])
    assert not (bundle / "signature.json").exists()
    assert not (bundle / "sbom.json").exists()
    result = context.evidence.verify_bundle(bundle)
    assert result.ok, result.errors
    assert result.signature["status"] == "unsigned"

    summary = build_summary(context.store, context.settings, final)
    security = summary["security"]
    assert security["agent_egress_kernel_enforced"] is False
    assert security["agent_egress_enforcement"] == "modeled"
    # This suite runs the process driver, which has no kernel boundary (the
    # Docker verifier's --network none path is covered by the policy test).
    assert security["driver"] == "process"
    assert security["verifier_kernel_enforced"] is False
    assert "not an egress or isolation boundary" in security["agent_egress_disclosure"]
    markdown = render_markdown(summary, final)
    assert "## Security posture" in markdown
    assert "Agent egress: **modeled**" in markdown
    assert "not an egress or isolation boundary" in markdown


def test_bundle_export_signs_and_writes_sbom_when_configured(
    context, run_factory, monkeypatch
):
    from benchy.signing import load_signature_sidecar

    monkeypatch.setenv("BENCHY_SIGNING_HMAC_KEY", "export-signing-key")
    run = run_factory(tasks=["write-greeting"])
    context.worker.drain(timeout_s=40)
    bundle = Path(context.store.get_run(run.run_id).recovery["bundle"]["path"])
    assert (bundle / "signature.json").exists()
    assert (bundle / "sbom.json").exists()
    sidecar = load_signature_sidecar(bundle)
    assert sidecar["algorithm"] == "hmac-sha256"
    assert sidecar["sbom"]
    sbom = json.loads((bundle / "sbom.json").read_text())
    assert sbom["bom-format"] == "CycloneDX"
    assert sbom["components"]

    result = context.evidence.verify_bundle(bundle)
    assert result.ok, result.errors
    assert result.signature["status"] == "valid"
    assert result.sbom and result.sbom["components"] == len(sbom["components"])

    # Tampering with the SBOM invalidates the signed bundle.
    sbom["components"] = []
    (bundle / "sbom.json").write_text(json.dumps(sbom))
    assert not context.evidence.verify_bundle(bundle).ok


def test_verify_signed_bundle_without_key_reports_unverified(context, tmp_path, monkeypatch):
    from benchy.signing import HmacSigner, sign_bundle

    bundle = _synthetic_bundle(tmp_path)
    sign_bundle(bundle, HmacSigner(b"sidecar-key"))
    monkeypatch.delenv("BENCHY_SIGNING_HMAC_KEY", raising=False)
    result = context.evidence.verify_bundle(bundle)
    assert result.ok, result.errors
    assert result.signature["status"] == "unverified"
    assert any("BENCHY_SIGNING_HMAC_KEY" in warning for warning in result.warnings)


def test_malformed_signature_sidecar_fails_verification(context, tmp_path):
    bundle = _synthetic_bundle(tmp_path)
    (bundle / "signature.json").write_text("{not-json", encoding="utf-8")
    result = context.evidence.verify_bundle(bundle)
    assert result.ok is False
    assert any("signature" in error for error in result.errors)


def test_signing_ed25519_honest_without_cryptography():
    from benchy.signing import Ed25519Signer

    try:
        Ed25519Signer.generate()
    except RuntimeError as exc:
        assert "cryptography" in str(exc)
    else:  # pragma: no cover - cryptography present, verify round-trip
        signer = Ed25519Signer.generate()
        sig = signer.sign_bytes(b"payload")
        assert signer.verify_bytes(b"payload", sig.signature) is True
        assert signer.verify_bytes(b"tampered", sig.signature) is False


# ---------------------------------------------------------------------------
# Conformance edges: tiny budget display, provider profiles, egress disclosure
# ---------------------------------------------------------------------------


def test_tiny_budget_warning_keeps_sub_cent_precision(context, frozen_harness, builtins):
    from benchy.planner import format_usd

    assert format_usd(0) == "$0.00"
    assert format_usd(0.000001) == "$0.000001"
    assert format_usd(0.005) == "$0.005"
    assert format_usd(1.234) == "$1.23"

    bmv = builtins["terminal_bench"]
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=frozen_harness.manifest_id,
        arms=[{
            "benchmark_version_id": bmv.benchmark_version_id,
            "model_ids": ["fixture-model"],
        }],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=["write-greeting"],
        budget={"max_usd": 0.000001},
    )
    plan = context.runs.plan(run.run_id)
    assert plan.budget_ok is False
    warning = next(w for w in plan.warnings if "estimated cost" in w)
    assert "$0.00 exceeds" not in warning
    assert "$0.000001" in warning


def test_container_providers_must_declare_security_profile():
    from evalops.provider_contract import (
        REQUIRED_SECURITY_PROFILE_KEYS,
        security_profile_check,
    )

    class _NoProfile:
        name = "docker"

    with pytest.raises(AssertionError, match="security_profile"):
        security_profile_check(_NoProfile())

    class _LegacyFake:
        name = "fake"

    assert "legacy" in security_profile_check(_LegacyFake())

    class _PartialProfile:
        name = "modal"

        def security_profile(self):
            return {"provider": "modal", "isolation": "sandbox", "network": "none"}

    with pytest.raises(AssertionError, match="missing required"):
        security_profile_check(_PartialProfile())

    class _Container:
        name = "docker"

        def security_profile(self):
            return {
                "provider": "docker",
                "isolation": "fresh container per trial",
                "hard_boundary": True,
                "host_mounts": False,
                "docker_socket": False,
                "non_root": False,
                "network": "benchy-egress",
            }

    result = security_profile_check(_Container())
    assert "isolation declared" in result
    assert len(REQUIRED_SECURITY_PROFILE_KEYS) == 7


def test_docker_provider_declares_truthful_security_profile():
    from evalops.exec.local_docker import DockerProvider
    from evalops.provider_contract import (
        REQUIRED_SECURITY_PROFILE_KEYS,
        security_profile_check,
    )

    provider = DockerProvider()
    profile = provider.security_profile()
    assert set(REQUIRED_SECURITY_PROFILE_KEYS) <= set(profile)
    assert profile["provider"] == "docker"
    assert profile["hard_boundary"] is True
    assert profile["host_mounts"] is False
    assert profile["docker_socket"] is False
    assert "--network none" in profile["network"]
    assert "modeled" in profile["network"]
    assert "iptables" in profile["network"]
    assert security_profile_check(provider).startswith("isolation declared")


def test_network_policy_disclosure_says_modeled_vs_network_none():
    from benchy.network_policy import build_policy

    agent = build_policy("agent", gateway_host="host.docker.internal")
    disclosure = agent.disclosure("docker")
    assert "modeled" in disclosure
    assert "iptables" in disclosure

    verifier = build_policy("verifier-1", gateway_host="host.docker.internal")
    assert verifier.network_mode() == "none"
    assert "network-none" in verifier.disclosure("docker")


# ---------------------------------------------------------------------------
# OpenAPI + TS client + multi-arm helper
# ---------------------------------------------------------------------------


def test_openapi_schema_exported_and_valid(settings):
    from benchy.openapi import build_openapi_schema

    schema = build_openapi_schema(settings)
    assert schema["openapi"].startswith("3.")
    assert "/api/v1/runs" in schema["paths"]
    assert "/api/v1/health" in schema["paths"]


def test_typescript_client_present_and_typed():
    path = Path(__file__).resolve().parents[2] / "benchy" / "api_client.ts"
    assert path.exists(), "benchy/api_client.ts is required (see benchy/openapi.py docs)"
    text = path.read_text()
    assert "export class BenchyClient" in text
    assert "createRun" in text and "verifyRun" in text and "streamEvents" in text
    assert "openapi-typescript" in text
    # Rough structural check that the client is syntactically balanced.
    assert text.count("{") == text.count("}")
    assert text.count("(") == text.count(")")


def test_multi_benchmark_arm_builder():
    from benchy.errors import ValidationError
    from benchy.multi_benchmark import build_arms, build_multi_benchmark_run_payload

    arms = build_arms([
        {"benchmark_version_id": "bmkv_a", "model_ids": ["m1", "m1"]},
        {"benchmark_version_id": "bmkv_b", "model_id": "m2"},
    ])
    assert arms[0] == {"benchmark_version_id": "bmkv_a", "model_ids": ["m1"]}
    assert arms[1]["model_ids"] == ["m2"]
    with pytest.raises(ValidationError, match="at least one arm"):
        build_arms([])
    with pytest.raises(ValidationError, match="unknown arm field"):
        build_arms([{"benchmark_version_id": "x", "model_ids": ["m"], "bogus": 1}])
    payload = build_multi_benchmark_run_payload(
        harness_manifest_id="harn_x",
        first_benchmark_version_id="bmkv_a",
        arm_specs=[
            {"benchmark_version_id": "bmkv_a", "model_ids": ["m1"]},
            {"benchmark_version_id": "bmkv_b", "model_ids": ["m2"]},
        ],
        task_ids=["t1", "t2"],
    )
    assert payload["arms"][0]["benchmark_version_id"] == "bmkv_a"
    assert payload["task_ids"] == ["t1", "t2"]


def test_track_q_modules_import_without_side_effects():
    import benchy.auth
    import benchy.multi_benchmark
    import benchy.observability
    import benchy.signing
    import benchy.storage

    assert benchy.auth.LOCAL_PRINCIPAL.user_id == "local-admin"
    assert benchy.storage.QUEUE_SEMANTICS.startswith("SQLite")
