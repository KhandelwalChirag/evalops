"""Terminal-Bench subset selection: fewer tasks, same invariants."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from evalops.cli import _load_tb_subset, build_parser


def make_task_dir(root, task_id: str):
    d = root / task_id
    (d / "environment").mkdir(parents=True)
    (d / "tests").mkdir()
    (d / "solution" / "files").mkdir(parents=True)
    (d / "environment" / "Dockerfile").write_text(
        "FROM python:3.13-slim\nWORKDIR /srv/app\nCOPY app/ /srv/app/\n", encoding="utf-8"
    )
    (d / "tests" / "Dockerfile").write_text(
        "FROM python:3.13-slim\nCOPY . /tests/\nRUN mkdir -p /srv/app\n", encoding="utf-8"
    )
    (d / "tests" / "test.sh").write_text("#!/bin/bash\necho 1 > /logs/verifier/reward.txt\n", encoding="utf-8")
    (d / "instruction.md").write_text("Repair the thing.", encoding="utf-8")
    (d / "task.toml").write_text(
        'schema_version = "2.0"\n'
        'artifacts = ["/srv/app/"]\n'
        f'[task]\nname = "synthetic/{task_id}"\nversion = "2.0.7"\n'
        '[verifier]\ntimeout_sec = 60.0\nenvironment_mode = "separate"\n'
        '[environment]\ncpus = 1\nmemory_mb = 1024\n',
        encoding="utf-8",
    )
    (d / "solution" / "solve.sh").write_text("#!/usr/bin/env bash\necho solved\n", encoding="utf-8")
    (d / "solution" / "files" / "patch.py").write_text("VALUE = 1\n", encoding="utf-8")
    return d


def _args(dirs, limit=0):
    return SimpleNamespace(task_dir=[str(d) for d in dirs], limit=limit)


def test_repeated_task_dir_selects_each_task(tmp_path):
    a = make_task_dir(tmp_path, "alpha")
    b = make_task_dir(tmp_path, "beta")

    subset = _load_tb_subset(_args([a, b]))

    assert subset is not None
    assert list(subset) == ["alpha", "beta"]  # deterministic order
    assert subset["alpha"][0].task_id == "alpha"


def test_limit_takes_a_prefix_of_the_sorted_subset(tmp_path):
    dirs = [make_task_dir(tmp_path, name) for name in ("gamma", "alpha", "beta")]

    subset = _load_tb_subset(_args(dirs, limit=2))

    assert subset is not None
    assert sorted(subset) == ["alpha", "beta"]


def test_duplicate_directories_are_loaded_once(tmp_path):
    a = make_task_dir(tmp_path, "alpha")

    subset = _load_tb_subset(_args([a, a]))

    assert subset is not None
    assert list(subset) == ["alpha"]


def test_duplicate_task_ids_are_refused(tmp_path):
    a = make_task_dir(tmp_path, "same")
    b = make_task_dir(tmp_path / "other", "same")

    assert _load_tb_subset(_args([a, b])) is None


def test_parser_accepts_repeated_task_dirs_and_limit():
    parser = build_parser()
    args = parser.parse_args(
        ["tb-run", "--task-dir", "/x/a", "--task-dir", "/x/b", "--limit", "2"]
    )
    assert args.task_dir == ["/x/a", "/x/b"]
    assert args.limit == 2


def test_exit_code_reflects_the_whole_subset():
    """A perfect two-task subset run must exit 0, not 1 (the old single-task check)."""
    from evalops.cli import _subset_exit_code

    assert _subset_exit_code(bundle_ok=True, passed=2, expected=2) == 0
    assert _subset_exit_code(bundle_ok=True, passed=1, expected=2) == 1
    assert _subset_exit_code(bundle_ok=False, passed=2, expected=2) == 1
    assert _subset_exit_code(bundle_ok=True, passed=0, expected=0) == 1


def test_single_task_dir_still_works(tmp_path):
    """The pre-subset invocation shape must keep working."""
    a = make_task_dir(tmp_path, "alpha")
    parser = build_parser()
    args = parser.parse_args(["tb-run", "--task-dir", str(a)])
    assert args.task_dir == [str(a)]
    assert args.limit == 0
    assert args.timeout == 0
