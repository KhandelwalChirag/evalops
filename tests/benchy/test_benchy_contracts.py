from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchy.benchmarks import register_local_suite, register_terminal_bench
from benchy.cli import build_parser, cmd_handoff_evaluate
from benchy.domain import Arm, BenchmarkVersion, Budget, ModelRef, RunSpec, TaskDef
from benchy.hashing import canonical_json, sha256_json
from benchy.ids import deterministic_id, new_id, valid_id
from benchy.states import RunStatus, TrialState, ensure_run, ensure_trial
from benchy.errors import IllegalTransition
from evalops.contracts.base import ContractError, hash_json
from evalops.contracts.harness import Capabilities, HarnessManifest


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


# ---------------------------------------------------------------------------
# Terminal-Bench registration through the v1 loader (#4)
# ---------------------------------------------------------------------------


def _tb_task_dir(root: Path, task_id: str = "synthetic-tb-task") -> Path:
    d = root / task_id
    (d / "environment" / "app").mkdir(parents=True)
    (d / "tests" / "nested").mkdir(parents=True)
    (d / "solution" / "files").mkdir(parents=True)
    (d / "environment" / "Dockerfile").write_text(
        "FROM python:3.12-slim\nWORKDIR /srv/app\nCOPY app/ /srv/app/\n",
        encoding="utf-8",
    )
    (d / "environment" / "app" / "main.py").write_text("VALUE = 0\n", encoding="utf-8")
    (d / "tests" / "Dockerfile").write_text(
        "FROM python:3.12-slim\nCOPY . /tests/\nRUN mkdir -p /srv/app\n",
        encoding="utf-8",
    )
    (d / "tests" / "test.sh").write_text(
        "#!/bin/bash\nmkdir -p /logs/verifier\necho 1 > /logs/verifier/reward.txt\n",
        encoding="utf-8",
    )
    # A verifier file beyond test.sh must survive via the build context.
    (d / "tests" / "nested" / "helper.py").write_text("HELP = 1\n", encoding="utf-8")
    (d / "instruction.md").write_text("Repair the thing.\n", encoding="utf-8")
    (d / "task.toml").write_text(
        'schema_version = "2.0"\n'
        'artifacts = ["/srv/app/out.txt"]\n'
        '[task]\nname = "synthetic/task"\nversion = "2.0.7"\n'
        '[verifier]\ntimeout_sec = 45.0\nenvironment_mode = "separate"\n'
        '[agent]\ntimeout_sec = 120.0\n'
        '[environment]\ncpus = 2\nmemory_mb = 2048\nstorage_mb = 4096\n',
        encoding="utf-8",
    )
    (d / "solution" / "solve.sh").write_text(
        "#!/usr/bin/env bash\necho solved > /srv/app/out.txt\n", encoding="utf-8"
    )
    (d / "solution" / "files" / "gold.py").write_text("VALUE = 1\n", encoding="utf-8")
    return d


def test_terminal_bench_registration_preserves_the_v1_task_contract(context, tmp_path):
    task_dir = _tb_task_dir(tmp_path)

    bmv = register_terminal_bench(
        context.store,
        context.project.project_id,
        [task_dir],
        name="tb-contract",
        version="2.3.0",
        build_images=False,
    )
    assert bmv.verifier_mode == "artifact"
    task = bmv.tasks[0]
    assert task.task_id == "synthetic-tb-task"
    assert task.environment["workdir"] == "/srv/app"
    assert task.verification["mode"] == "artifact"
    assert task.verification["copy_paths"] == ["/srv/app/out.txt"]
    assert task.verification["command"] == "bash /tests/test.sh"
    assert task.verification["verify_command"] == "bash /tests/test.sh"
    assert task.verification["verdict_file"] == "/logs/verifier/reward.txt"
    assert task.verification["timeout_s"] == 45
    assert task.verification["agent"]["build_context"].endswith("environment")
    assert task.verification["agent"]["dockerfile"].endswith("environment/Dockerfile")
    assert task.verification["verifier"]["build_context"].endswith("tests")
    assert task.verification["verifier"]["dockerfile"].endswith("tests/Dockerfile")
    assert task.verification["agent"]["image_tag"].startswith("evalops-tb-")
    assert task.verification["verifier"]["image_tag"].startswith("evalops-tb-verify-")
    assert task.resources["cpus"] == 2
    assert task.resources["memory_mb"] == 2048
    assert task.resources["timeout_s"] == 120
    assert task.metadata["build"]["agent_build_context"].endswith("environment")
    assert task.metadata["build"]["verifier_build_context"].endswith("tests")

    secrets = context.store.task_secrets(bmv.benchmark_version_id, task.task_id)
    assert secrets["gold_command"] == "bash /solution/solve.sh"
    assert secrets["gold_files"]
    for path in secrets["gold_files"]:
        assert path.startswith("/solution/"), path
        assert not path.startswith("/srv/app/"), "gold must live outside the artifact tree"
    assert secrets["tests_dir"].endswith("tests")


def test_terminal_bench_registration_rejects_shared_verifier_tasks(context, tmp_path):
    task_dir = _tb_task_dir(tmp_path, "shared-verifier")
    (task_dir / "tests" / "Dockerfile").unlink()

    with pytest.raises(NotImplementedError, match="shared-verifier"):
        register_terminal_bench(
            context.store,
            context.project.project_id,
            [task_dir],
            name="tb-shared",
            build_images=False,
        )


def test_terminal_bench_registration_rejects_missing_environment_dockerfile(
    context, tmp_path
):
    task_dir = _tb_task_dir(tmp_path, "missing-env")
    (task_dir / "environment" / "Dockerfile").unlink()

    with pytest.raises(FileNotFoundError, match="environment/Dockerfile"):
        register_terminal_bench(
            context.store,
            context.project.project_id,
            [task_dir],
            name="tb-missing-env",
            build_images=False,
        )


# ---------------------------------------------------------------------------
# Verifier mode derivation and handoff --family (#20)
# ---------------------------------------------------------------------------


def _local_task(path: Path, task_id: str, mode: str) -> Path:
    path.write_text(
        json.dumps(
            {
                "task_id": task_id,
                "instruction": "do it",
                "environment": {"base_image": "python:3.12-slim", "files": {"a.txt": "x"}},
                "verification": {"mode": mode, "command": "true"},
            }
        )
    )
    return path


def test_local_suite_derives_verifier_mode_from_tasks(context, tmp_path):
    root = tmp_path / "artifact-suite"
    root.mkdir()
    _local_task(root / "a.json", "a", "artifact")
    _local_task(root / "b.json", "b", "artifact")

    bmv = register_local_suite(
        context.store, context.project.project_id, root, name="artifact-suite"
    )

    assert bmv.verifier_mode == "artifact"


def test_local_suite_rejects_mixed_verifier_modes(context, tmp_path):
    root = tmp_path / "mixed-suite"
    root.mkdir()
    _local_task(root / "a.json", "a", "artifact")
    _local_task(root / "b.json", "b", "patch")

    with pytest.raises(ValueError, match="mixed verifier modes"):
        register_local_suite(
            context.store, context.project.project_id, root, name="mixed-suite"
        )


def test_handoff_evaluate_accepts_and_forwards_family(monkeypatch, capsys):
    captured: dict = {}

    class FakeHandoff:
        def evaluate(self, **kwargs):
            captured.update(kwargs)
            return {
                "run": {"run_id": "run_x", "status": "COMPLETED", "totals": {}},
                "harness": {"manifest_id": "harn_x", "status": "frozen"},
            }

    class FakeContext:
        def handoff(self):
            return FakeHandoff()

        def close(self):
            pass

    monkeypatch.setattr("benchy.cli._local_context", lambda args: FakeContext())
    args = build_parser().parse_args(
        [
            "handoff",
            "evaluate",
            "--repo",
            "fixture://demo-harness",
            "--model",
            "fixture-model",
            "--family",
            "swe-bench",
            "--json",
        ]
    )
    code = cmd_handoff_evaluate(args)

    assert code == 0
    assert args.family == "swe-bench"
    assert captured["benchmark_family"] == "swe-bench"


def test_capabilities_carry_temperature_and_tool_allowlist():
    """A frozen manifest must declare what the harness was allowed to do.

    temperature and the tool allowlist change what a harness can do exactly like
    max_steps and timeout_s do, so they are part of the capability contract.
    """
    caps = Capabilities.from_dict(
        {
            "max_steps": 20,
            "timeout_s": 900,
            "temperature": 0.2,
            "tool_allowlist": ["bash", "edit"],
        }
    )
    assert caps.temperature == 0.2
    assert caps.tool_allowlist == ["bash", "edit"]
    roundtrip = Capabilities.from_dict(json.loads(json.dumps(caps.to_dict())))
    assert roundtrip == caps

    # Additive and optional: a manifest written before this change still parses.
    legacy = Capabilities.from_dict({"max_steps": 20})
    assert legacy.temperature == 0.0
    assert legacy.tool_allowlist == []

    # Unknown keys are still rejected, not silently dropped.
    with pytest.raises(ContractError, match="unknown fields"):
        Capabilities.from_dict({"temperature": 0.0, "vendor_knob": True})

    # A temperature outside the provider range is a contract error.
    with pytest.raises(ContractError, match="temperature"):
        Capabilities.from_dict({"temperature": 2.5})


def test_manifest_hash_changes_when_step_limit_changes(frozen_harness):
    """D2: the id already derives from content, so a ceiling change moves it.

    This is the property the comparability key relies on: a 4-step smoke
    manifest and a 20-step ladder manifest are different content-addressed
    objects, not the same harness scored twice.
    """

    def draft(manifest):
        data = json.loads(json.dumps(manifest))
        for key in ("manifest_id", "content_hash", "frozen_at", "created_at"):
            data.pop(key, None)
        data["status"] = "draft"
        return HarnessManifest.from_dict(data)

    base = draft(frozen_harness.manifest)
    hot = json.loads(json.dumps(frozen_harness.manifest))
    hot["capabilities"]["max_steps"] = base.capabilities.max_steps + 16
    hotter = draft(hot)

    assert hash_json(base.identity_payload()) != hash_json(hotter.identity_payload())
    assert base.manifest_id != hotter.manifest_id

    # A temperature change is a capability change too, and must move the id.
    warm_manifest = json.loads(json.dumps(frozen_harness.manifest))
    warm_manifest["capabilities"]["temperature"] = 0.7
    warm = draft(warm_manifest)
    assert hash_json(warm.identity_payload()) != hash_json(base.identity_payload())
