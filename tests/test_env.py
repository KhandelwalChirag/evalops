"""Credential handling: the user's key, stored once, never leaked."""

from __future__ import annotations

from pathlib import Path

import pytest

from evalops.core.env import (
    candidate_env_files,
    list_secrets,
    load_dotenv_file,
    mask,
    parse_dotenv,
    remove_secret,
    resolve_secret,
    set_secret,
)


def test_parse_dotenv_handles_quotes_comments_and_export():
    values = parse_dotenv(
        "\n".join(
            [
                "# comment",
                "PLAIN=value",
                'QUOTED="quoted"',
                "export EXPORTED=1",
                "EMPTY=",
            ]
        )
    )
    assert values["PLAIN"] == "value"
    assert values["QUOTED"] == "quoted"
    assert values["EXPORTED"] == "1"
    assert values["EMPTY"] == ""


def test_set_secret_replaces_instead_of_appending(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1\nKEEP=2\nNVIDIA_NIM_API_KEY=old\n", encoding="utf-8")

    set_secret("NVIDIA_NIM_API_KEY", "new-value", env)

    values = list_secrets(env)
    assert values["NVIDIA_NIM_API_KEY"] == "new-value"
    assert values["KEEP"] == "2"
    assert list(list_secrets(env).keys()).count("NVIDIA_NIM_API_KEY") == 1


def test_set_secret_rejects_nonsense_names(tmp_path):
    with pytest.raises(ValueError):
        set_secret("has=equals", "v", tmp_path / ".env")
    with pytest.raises(ValueError):
        set_secret("", "v", tmp_path / ".env")


def test_remove_secret(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1\nB=2\n", encoding="utf-8")
    assert remove_secret("A", env) is True
    assert remove_secret("A", env) is False
    assert list_secrets(env) == {"B": "2"}


def test_mask_never_reveals_the_secret():
    masked = mask("nvapi-abcdefghijklmnop")
    assert "abcdefghij" not in masked
    assert masked.startswith("nvap")
    assert "22 chars" in masked
    assert mask("short") == "•" * 5


def test_resolution_prefers_the_environment_over_the_file(tmp_path):
    env = tmp_path / ".env"
    env.write_text("KEY=from-file\n", encoding="utf-8")
    value, source = resolve_secret("KEY", env={"KEY": "from-env"}, env_files=[env])
    assert value == "from-env"
    assert source == "env:KEY"


def test_resolution_falls_back_to_the_file(tmp_path):
    env = tmp_path / ".env"
    env.write_text("KEY=from-file\n", encoding="utf-8")
    value, source = resolve_secret("KEY", env={}, env_files=[env])
    assert value == "from-file"
    assert source == "file:.env"


def test_missing_secret_is_reported_not_invented(tmp_path):
    value, source = resolve_secret("KEY", env={}, env_files=[tmp_path / "nope.env"])
    assert value == ""
    assert source == "missing"


def test_candidate_env_files_are_ordered_and_deduplicated(tmp_path):
    suite_dir = tmp_path / "suite"
    suite_dir.mkdir()
    explicit = tmp_path / "explicit.env"
    files = candidate_env_files(str(explicit), suite_dir=suite_dir)
    assert files[0] == explicit
    assert (suite_dir / ".env") in files
    assert len(files) == len(set(f.resolve() for f in files))


def test_load_dotenv_file_missing_is_not_an_error(tmp_path):
    assert load_dotenv_file(tmp_path / "nope.env") == {}
