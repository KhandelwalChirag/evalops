"""Terminal-Bench loader: format mapping and gold-placement invariants."""

from __future__ import annotations

import pytest

from evalops.tasks.terminal_bench import load_terminal_bench


def make_task_dir(root, *, with_verifier=True):
    d = root / "synthetic-tb-task"
    (d / "environment").mkdir(parents=True)
    (d / "tests").mkdir()
    (d / "solution" / "files").mkdir(parents=True)

    (d / "environment" / "Dockerfile").write_text(
        "FROM python:3.13-slim\nWORKDIR /srv/app\nCOPY app/ /srv/app/\n", encoding="utf-8"
    )
    if with_verifier:
        (d / "tests" / "Dockerfile").write_text(
            "FROM python:3.13-slim\nCOPY . /tests/\nRUN mkdir -p /srv/app\n", encoding="utf-8"
        )
        (d / "tests" / "test.sh").write_text("#!/bin/bash\necho 1 > /logs/verifier/reward.txt\n", encoding="utf-8")
    (d / "instruction.md").write_text("Repair the thing.", encoding="utf-8")
    (d / "task.toml").write_text(
        'schema_version = "2.0"\n'
        'artifacts = ["/srv/app/", "/srv/app/out.json"]\n'
        '[task]\nname = "synthetic/task"\nversion = "2.0.7"\n'
        '[verifier]\ntimeout_sec = 123.0\nenvironment_mode = "separate"\n'
        '[environment]\ncpus = 2\nmemory_mb = 4096\n',
        encoding="utf-8",
    )
    (d / "solution" / "solve.sh").write_text("#!/usr/bin/env bash\necho solved\n", encoding="utf-8")
    (d / "solution" / "files" / "patch.py").write_text("VALUE = 1\n", encoding="utf-8")
    return d


def test_binary_gold_fixtures_are_preserved(tmp_path):
    """An oracle that opens a reference PNG must receive real bytes, not a skip."""
    from benchy.verification import decode_secret_file

    task_dir = make_task_dir(tmp_path)
    payload = b"\x89PNG\r\n\x1a\n\x00\x01gold"
    (task_dir / "solution" / "files" / "target.png").write_bytes(payload)

    _, gold = load_terminal_bench(task_dir)

    encoded = gold["gold_files"]["/solution/files/target.png"]
    assert encoded == {
        "encoding": "base64",
        "data": __import__("base64").b64encode(payload).decode("ascii"),
    }
    assert decode_secret_file(encoded) == payload
    assert isinstance(gold["gold_files"]["/solution/files/patch.py"], str)


def test_artifact_mappings_are_normalised_and_service_is_flagged(tmp_path):
    """Harbor allows {source, exclude} and {source, service} artifacts.

    The first is a normal directory artifact; the second needs a compose
    service and must be surfaced as unsupported, not stringified into a
    nonsensical path like ``/workspace/{'source': ...}``.
    """
    task_dir = make_task_dir(tmp_path)
    (task_dir / "task.toml").write_text(
        'schema_version = "1.0"\n'
        'artifacts = [\n'
        '  { source = "/srv/app/out", exclude = ["*.pyc", "__pycache__"] },\n'
        '  { source = "/tmp/kafka.tgz", service = "kafka" },\n'
        ']\n'
        '[task]\nname = "synthetic/task"\nversion = "2.0.7"\n'
        '[verifier]\ntimeout_sec = 123.0\nenvironment_mode = "separate"\n'
        '[environment]\ncpus = 2\nmemory_mb = 4096\n',
        encoding="utf-8",
    )

    task, _ = load_terminal_bench(task_dir)

    assert task.verification["artifact_specs"][0] == {
        "source": "/srv/app/out",
        "exclude": ["*.pyc", "__pycache__"],
    }
    assert task.verification["artifact_specs"][1]["service"] == "kafka"
    assert task.metadata["unsupported_features"] == [
        "multi-container artifact service='kafka' (/tmp/kafka.tgz)"
    ]


def test_loader_maps_separate_verifier_task(tmp_path):
    task_dir = make_task_dir(tmp_path)
    task, gold = load_terminal_bench(task_dir)

    assert task.task_id == "synthetic-tb-task"
    assert task.benchmark == "terminal-bench"
    assert task.version == "2.0.7"
    assert task.verification_mode == "artifact"
    assert task.workdir == "/srv/app"
    assert task.verification["copy_paths"] == ["/srv/app/", "/srv/app/out.json"]
    assert task.verification["verify_command"] == "bash /tests/test.sh"
    assert task.verification["verdict_file"] == "/logs/verifier/reward.txt"
    assert task.verification["timeout_seconds"] == 123
    assert task.verification["agent"]["image_tag"].startswith("evalops-tb-")
    assert task.verification["verifier"]["image_tag"].startswith("evalops-tb-verify-")
    assert task.verification["agent"]["build_context"].endswith("environment")
    assert task.verification["verifier"]["build_context"].endswith("tests")


def test_declared_resources_are_carried_into_recipes(tmp_path):
    from evalops.orchestrator.artifact_verify import agent_recipe_for, verifier_recipe_for

    task_dir = make_task_dir(tmp_path)
    task, _ = load_terminal_bench(task_dir)

    expected = {"cpus": 2, "memory_mb": 4096}
    assert task.verification["agent"]["resources"] == expected
    assert task.verification["verifier"]["resources"] == expected
    assert agent_recipe_for(task).resources == expected
    assert verifier_recipe_for(task).resources == expected


def test_image_tags_are_content_addressed(tmp_path):
    task_dir = make_task_dir(tmp_path)
    task_a, _ = load_terminal_bench(task_dir)
    task_b, _ = load_terminal_bench(task_dir)
    assert task_a.verification["agent"]["image_tag"] == task_b.verification["agent"]["image_tag"]

    # changing the environment changes the tag
    (task_dir / "environment" / "Dockerfile").write_text(
        "FROM python:3.13-slim\nWORKDIR /srv/app\nRUN echo changed\n", encoding="utf-8"
    )
    task_c, _ = load_terminal_bench(task_dir)
    assert task_c.verification["agent"]["image_tag"] != task_a.verification["agent"]["image_tag"]


def test_gold_never_lands_inside_the_artifact_tree(tmp_path):
    """Regression: placing gold inside /app poisons verifier structural gates."""
    task_dir = make_task_dir(tmp_path)
    task, gold = load_terminal_bench(task_dir)

    assert gold["gold_command"] == "bash /solution/solve.sh"
    assert gold["gold_files"], "synthetic solution should be packaged"
    for path in gold["gold_files"]:
        assert path.startswith("/solution/"), path
        for artifact in task.verification["copy_paths"]:
            assert not path.startswith(artifact.rstrip("/") + "/"), (
                f"gold file {path} is inside artifact tree {artifact}"
            )


def test_shared_verifier_tasks_are_rejected(tmp_path):
    task_dir = make_task_dir(tmp_path, with_verifier=False)
    with pytest.raises(NotImplementedError, match="shared-verifier"):
        load_terminal_bench(task_dir)


def test_missing_task_toml_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_terminal_bench(tmp_path / "nope")
