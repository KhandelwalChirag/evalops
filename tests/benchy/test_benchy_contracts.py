from __future__ import annotations

import json

import pytest

from benchy.domain import Arm, BenchmarkVersion, Budget, ModelRef, RunSpec, TaskDef
from benchy.hashing import canonical_json, sha256_json
from benchy.ids import deterministic_id, new_id, valid_id
from benchy.states import RunStatus, TrialState, ensure_run, ensure_trial
from benchy.errors import IllegalTransition


def model(ref: str = "fixture-model") -> ModelRef:
    return ModelRef(
        endpoint_id="mep_benchy_fake",
        model_id=ref,
        label=ref,
        price_known=True,
        input_per_1m=1.0,
        output_per_1m=2.0,
        pricing_source="manual",
        provider="benchy-fake",
        base_url="fake://benchy",
        api_key_ref="",
    )


def spec(*, task_ids=("b", "a"), trials=1, key="") -> RunSpec:
    return RunSpec(
        project_id="proj_test",
        harness_manifest_id="harn_test",
        arms=[Arm(benchmark_version_id="bmkv_test", model=model())],
        task_ids=list(task_ids),
        trials_per_task=trials,
        budget=Budget(max_usd=5),
        run_id="run_test",
        idempotency_key=key,
    )


def test_ids_are_prefixed_and_deterministic():
    generated = new_id("trial")
    assert valid_id(generated, "trial")
    assert deterministic_id("run", "a", "b") == deterministic_id("run", "a", "b")
    assert deterministic_id("run", "a", "b") != deterministic_id("run", "a", "c")
    assert not valid_id("trial_", "trial")


def test_canonical_hash_is_stable_and_rejects_nan():
    assert sha256_json({"b": 2, "a": 1}) == sha256_json({"a": 1, "b": 2})
    assert canonical_json({"a": 1}) == '{"a":1}'
    with pytest.raises(ValueError):
        sha256_json({"x": float("nan")})


def test_run_spec_sorts_tasks_and_digest_ignores_run_id():
    a = spec(task_ids=["z", "a", "m"])
    b = spec(task_ids=["m", "z", "a"])
    assert a.task_ids == ["a", "m", "z"]
    assert a.digest() == b.digest()
    sealed = a.seal()
    assert sealed.spec_hash == a.digest()
    roundtrip = RunSpec.from_dict(json.loads(json.dumps(sealed.to_dict())))
    assert roundtrip.digest() == sealed.spec_hash
    assert roundtrip.run_id == sealed.run_id


def test_run_spec_hash_changes_with_measurement():
    base = spec()
    assert spec(trials=2).digest() != base.digest()
    assert spec(task_ids=["a"]).digest() != base.digest()


def test_task_fingerprint_is_independent_of_version_id():
    t1 = TaskDef(
        task_id="t",
        benchmark_version_id="bmkv_a",
        instruction="do it",
        environment={"files": {"a": "x"}},
        verification={"mode": "patch", "command": "true"},
    )
    t2 = TaskDef(
        task_id="t",
        benchmark_version_id="bmkv_b",
        instruction="do it",
        environment={"files": {"a": "x"}},
        verification={"mode": "patch", "command": "true"},
    )
    assert t1.fingerprint == t2.fingerprint


def test_benchmark_digest_changes_with_task_set_and_is_sorted():
    t1 = TaskDef(task_id="a", benchmark_version_id="", instruction="a")
    t2 = TaskDef(task_id="b", benchmark_version_id="", instruction="b")
    v1 = BenchmarkVersion("", "bmk_x", "1", "", "patch", [t2, t1])
    v2 = BenchmarkVersion("", "bmk_x", "1", "", "patch", [t1])
    assert v1.task_ids == ["a", "b"]
    assert v1.digest != v2.digest
    assert all(task.benchmark_version_id == v1.benchmark_version_id for task in v1.tasks)


def test_legal_and_illegal_transitions():
    ensure_run(RunStatus.DRAFT, RunStatus.PLANNED)
    with pytest.raises(IllegalTransition):
        ensure_run(RunStatus.COMPLETED, RunStatus.RUNNING)
    ensure_trial(TrialState.PENDING, TrialState.PROVISIONING)
    with pytest.raises(IllegalTransition):
        ensure_trial(TrialState.VERDICT, TrialState.RUNNING)
