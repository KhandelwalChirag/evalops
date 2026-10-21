"""Core primitives: hashing, events, state machine, secrets, evidence, taxonomy."""

from __future__ import annotations

import json

import pytest

from evalops.core.events import EventLog
from evalops.core.evidence import ArtifactStore, RunManifest, export_bundle, verify_bundle
from evalops.core.hashing import canonical_json, hash_fs_map, hash_json, hash_tree, sha256_text
from evalops.core.models import FailureClass, TrialState, can_transition, is_excludable
from evalops.core.secretstore import SecretStore
from evalops.core.taxonomy import classify


# --------------------------------------------------------------------- hashing


def test_canonical_json_is_deterministic():
    assert canonical_json({"b": 1, "a": [2, 3]}) == canonical_json({"a": [2, 3], "b": 1})
    assert canonical_json({"a": 1}) == '{"a":1}'


def test_hash_tree_ignores_volatile_metadata(tmp_path):
    (tmp_path / "a.txt").write_text("hello")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.txt").write_text("world")
    first = hash_tree(tmp_path)
    # rewrite identical content; touch timestamps
    (tmp_path / "a.txt").write_text("hello")
    assert hash_tree(tmp_path) == first
    # content change flips the hash
    (tmp_path / "a.txt").write_text("hello!")
    assert hash_tree(tmp_path) != first


def test_hash_tree_excludes_default_patterns(tmp_path):
    (tmp_path / "keep.txt").write_text("x")
    git = tmp_path / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref")
    pycache = tmp_path / "__pycache__"
    pycache.mkdir()
    (pycache / "x.pyc").write_text("junk")
    without_noise = hash_tree(tmp_path)
    (git / "HEAD").write_text("changed")
    (pycache / "x.pyc").write_text("changed too")
    assert hash_tree(tmp_path) == without_noise


def test_hash_fs_map_order_independent():
    assert hash_fs_map({"b": "2", "a": "1"}) == hash_fs_map({"a": "1", "b": "2"})


# ---------------------------------------------------------------- events/state


def test_event_log_append_and_project(tmp_path):
    log = EventLog(tmp_path / "events.jsonl")
    log.append("run1", "trial.state", {"from": None, "to": "PENDING"}, trial_id="t1")
    log.append("run1", "trial.state", {"from": "PENDING", "to": "PROVISIONING"}, trial_id="t1")
    assert log.trial_state("t1") == "PROVISIONING"
    events = log.read_all()
    assert [e.seq for e in events] == [1, 2]
    assert log.for_trial("t1")[1].data["to"] == "PROVISIONING"


def test_event_log_reload_continues_sequence(tmp_path):
    path = tmp_path / "events.jsonl"
    log = EventLog(path)
    log.append("run1", "x", {})
    resumed = EventLog(path)
    event = resumed.append("run1", "y", {})
    assert event.seq == 2


def test_state_machine_transitions():
    assert can_transition(TrialState.PENDING, TrialState.PROVISIONING)
    assert can_transition(TrialState.INFRA_FAILED, TrialState.PENDING)
    assert not can_transition(TrialState.VERDICT, TrialState.PENDING)
    assert not can_transition(TrialState.DEAD, TrialState.RUNNING)


def test_excludable_classes():
    assert is_excludable(FailureClass.INFRA_ENV)
    assert is_excludable(FailureClass.TASK_FLAKY)
    assert not is_excludable(FailureClass.MODEL_FAIL)
    assert not is_excludable(FailureClass.NONE)


# ------------------------------------------------------------------- secrets


def test_secret_store_roundtrip(tmp_path):
    store = SecretStore(tmp_path / "secrets")
    store.put_gold("task-a", gold_patch="PATCH", gold_tests={"test_a.py": "def test_a(): pass"})
    assert store.has_gold("task-a")
    assert store.get_gold_patch("task-a") == "PATCH"
    assert store.get_gold_tests("task-a") == {"test_a.py": "def test_a(): pass"}


def test_secret_store_rejects_path_traversal(tmp_path):
    store = SecretStore(tmp_path / "secrets")
    with pytest.raises(ValueError):
        store.put_text("../escape", "x")
    with pytest.raises(ValueError):
        store.put_text("a/b", "x")


# ------------------------------------------------------------------- evidence


def test_manifest_digest_and_bundle_verify(tmp_path):
    store = ArtifactStore(tmp_path / "store")
    manifest = RunManifest("run-1", {"model": "x"})
    artifact = store.put_text("hello world", "trial/t0/patch")
    manifest.add(artifact)
    digest = manifest.digest()

    events = tmp_path / "events.jsonl"
    events.write_text('{"seq":1}\n', encoding="utf-8")

    bundle = tmp_path / "bundle"
    export_bundle(manifest, store, events, bundle)

    ok, errors, loaded = verify_bundle(bundle)
    assert ok, errors
    assert loaded["digest"] == digest
    assert loaded["run_id"] == "run-1"


def test_bundle_detects_artifact_tampering(tmp_path):
    store = ArtifactStore(tmp_path / "store")
    manifest = RunManifest("run-1", {})
    artifact = store.put_text("original", "trial/t0/patch")
    manifest.add(artifact)
    bundle = tmp_path / "bundle"
    export_bundle(manifest, store, tmp_path / "events.jsonl", bundle)

    (bundle / "artifacts" / artifact.sha256).write_text("tampered!", encoding="utf-8")
    ok, errors, _ = verify_bundle(bundle)
    assert not ok
    assert any("hash mismatch" in e for e in errors)


def test_bundle_detects_manifest_tampering(tmp_path):
    store = ArtifactStore(tmp_path / "store")
    manifest = RunManifest("run-1", {})
    manifest.add(store.put_text("x", "n"))
    bundle = tmp_path / "bundle"
    export_bundle(manifest, store, tmp_path / "events.jsonl", bundle)

    manifest_path = bundle / "manifest.json"
    data = json.loads(manifest_path.read_text())
    data["run_id"] = "forged"
    manifest_path.write_text(json.dumps(data), encoding="utf-8")
    ok, errors, _ = verify_bundle(bundle)
    assert not ok
    assert any("digest mismatch" in e for e in errors)


def test_manifest_digest_changes_with_content(tmp_path):
    store = ArtifactStore(tmp_path / "store")
    m1 = RunManifest("run-1", {"a": 1})
    m1.add(store.put_text("x", "n"))
    m2 = RunManifest("run-1", {"a": 1})
    m2.add(store.put_text("y", "n"))
    assert m1.digest() != m2.digest()


# ------------------------------------------------------------------ taxonomy


def test_classify_env_failures():
    assert classify("env", "No space left on device").failure_class == FailureClass.INFRA_SANDBOX
    assert classify("env", "Could not resolve host: pypi.org").failure_class == FailureClass.INFRA_ENV
    assert classify("env", "bash: foo: command not found").failure_class == FailureClass.INFRA_ENV


def test_classify_agent_failures():
    assert classify("agent", "429 Too Many Requests").failure_class == FailureClass.INFRA_MODEL
    assert classify("agent", "Rate limit exceeded").retryable
    crash = classify("agent", "boom", exit_code=1, produced_patch=False)
    assert crash.failure_class == FailureClass.HARNESS_CRASH
    assert crash.retryable
    # agent finished fine -> NONE
    assert classify("agent", "done", exit_code=0).failure_class == FailureClass.NONE


def test_classify_verifier_failures():
    assert classify("verifier", "ERROR collecting test module").failure_class == FailureClass.VERIFIER
    assert classify("verifier", "ModuleNotFoundError: No module named 'x'").retryable
    # real test failure -> MODEL_FAIL, not retryable: counted against the subject
    result = classify("verifier", "1 failed, 0 passed", exit_code=1)
    assert result.failure_class == FailureClass.MODEL_FAIL
    assert not result.retryable


def test_a_test_failing_on_a_missing_file_is_a_model_failure():
    """The agent's code raised FileNotFoundError: that is a loss, not infra.

    Classifying it as a retryable verifier fault turns a real failure into an
    exclusion — the one thing the platform must never do.
    """
    output = (
        "=========================== short test summary info ============================\n"
        "FAILED test_solution.py::test_solution - FileNotFoundError: "
        "[Errno 2] No such file or directory: 'solution.txt'\n"
    )
    result = classify("verifier", output, exit_code=1)
    assert result.failure_class == FailureClass.MODEL_FAIL
    assert not result.retryable


def test_a_missing_verifier_script_is_still_a_verifier_fault():
    """The verifier's own tooling missing is infra, and stays retryable."""
    result = classify("verifier", "bash: /tests/test.sh: No such file or directory", exit_code=127)
    assert result.failure_class == FailureClass.VERIFIER
    assert result.retryable


def test_classify_unknown_scope_raises():
    with pytest.raises(ValueError):
        classify("nonsense", "x")


def test_recipe_identity_includes_the_starting_workspace():
    """A different seed tree is a different environment, not the same recipe."""
    from evalops.core.models import Task
    from evalops.core.recipe import Recipe

    task = Task(task_id="seed", files={"a.py": "print(1)\n"})
    recipe = Recipe.from_task(task)
    assert recipe.seed_files == {"a.py": "print(1)\n"}

    changed = Recipe.from_task(Task(task_id="seed", files={"a.py": "print(2)\n"}))
    assert recipe.hash() != changed.hash()


def test_fake_provider_seeds_task_files_into_the_workspace():
    from evalops.core.models import Task
    from evalops.core.recipe import Recipe
    from evalops.exec.fake import FakeProvider

    task = Task(task_id="seed", files={"pkg/mod.py": "VALUE = 1\n"})
    sandbox = FakeProvider().create(Recipe.from_task(task), "agent")
    try:
        assert sandbox.get_text("pkg/mod.py") == "VALUE = 1\n"
    finally:
        sandbox.destroy()
