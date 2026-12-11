"""Docker integration tests — real containers, real git, real patches.

These run only when a Docker daemon is reachable; otherwise they skip. They are
slower than the fake-provider suite (provisioning installs git), which is
itself a finding: image caching is a Phase 5 economics item.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from evalops.core.recipe import Recipe
from evalops.exec.local_docker import DockerProvider


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        proc = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            timeout=30,
        )
        return proc.returncode == 0
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not docker_available(), reason="docker daemon not available")

WORKDIR = "/workspace"


def ensure_local_image(tag: str) -> None:
    """Pull ``tag`` unless the daemon already has it.

    ``prepare_git_image`` refuses to derive from a task image that is not
    local — correct for a trial, where the benchmark builds the task image
    before the executor asks for a git layer. A test that inspects the image
    directly has to state that precondition itself: CI runners start with an
    empty image cache, so the old version passed only on a host that had the
    image warm from an earlier run. (Hosted docker job 48023042565: ``task
    image 'python:3.12-slim' is not available locally``.)
    """
    inspected = subprocess.run(
        ["docker", "image", "inspect", tag], capture_output=True, text=True, timeout=60
    )
    if inspected.returncode == 0:
        return
    pulled = subprocess.run(
        ["docker", "pull", tag], capture_output=True, text=True, timeout=900
    )
    assert pulled.returncode == 0, (pulled.stdout + pulled.stderr)[-2000:]


def basic_recipe(**overrides) -> Recipe:
    defaults = dict(
        recipe_id="docker-basic",
        base_image="python:3.11-slim",
        setup=[],
        test_command="true",
        workdir=WORKDIR,
        network=False,
        timeout_seconds=120,
    )
    defaults.update(overrides)
    return Recipe(**defaults)


def git_recipe() -> Recipe:
    return basic_recipe(
        recipe_id="docker-git",
        setup=["apt-get update -qq && apt-get install -y -qq git"],
        network=True,
        timeout_seconds=600,
    )


def test_basic_ops_and_tree_hash_reproducibility():
    provider = DockerProvider()
    assert provider.startup_check() is None

    first = provider.create(basic_recipe(), "agent")
    second = provider.create(basic_recipe(), "compare")
    try:
        assert first.exec("python --version").ok

        first.put_text("a.txt", "hello")
        second.put_text("a.txt", "hello")
        assert first.get_text("a.txt") == "hello"
        assert first.exists("a.txt")
        assert not first.exists("missing.txt")

        # same content -> same canonical fingerprint
        assert first.tree_hash() == second.tree_hash()

        # different content -> different fingerprint
        second.put_text("a.txt", "different")
        assert first.tree_hash() != second.tree_hash()

        # nested writes create parent directories (gold solution trees need this)
        first.put_text("nested/dir/file.txt", "hi")
        assert first.get_text("nested/dir/file.txt") == "hi"

        # no git in this image: patch operations must fail loudly, not guess
        from evalops.exec.base import SandboxError

        with pytest.raises(SandboxError, match="git is not available"):
            first.has_changes()
    finally:
        first.destroy()
        second.destroy()


def test_git_baseline_diff_and_isolated_apply():
    provider = DockerProvider()
    recipe = git_recipe()

    agent = provider.create(recipe, "agent")
    try:
        # provisioning ends with a committed baseline: a fresh workspace is clean
        assert not agent.has_changes()

        assert agent.exec("echo 'hello' > solution.txt").ok
        assert agent.has_changes()
        patch = agent.diff()
        assert "solution.txt" in patch
        assert "+hello" in patch
    finally:
        agent.destroy()

    verifier = provider.create(recipe, "verify")
    try:
        assert not verifier.has_changes()
        verifier.apply_patch(patch)
        assert verifier.has_changes()
        assert verifier.get_text("solution.txt").strip() == "hello"

        check = verifier.exec(
            "python -c \"import sys; sys.exit(0 if open('solution.txt').read().strip()=='hello' else 1)\""
        )
        assert check.ok
    finally:
        verifier.destroy()


def test_patch_mode_derived_git_image_collects_and_reapplies_the_patch():
    """Patch mode on an image without git: the derived layer makes it work.

    run_d4cdf65b8006586d lost a finished trial to INFRA_SANDBOX because
    python:3.12-slim ships no git. The git-capable derived image must let the
    agent sandbox collect a real diff and a fresh verifier sandbox apply it.
    """
    from benchy.execution.harness_image import (
        build_docker_derived_image,
        docker_image_exists,
        docker_image_id,
        docker_image_user,
        prepare_git_image,
    )

    ensure_local_image("python:3.12-slim")
    prepared = prepare_git_image(
        base_image="python:3.12-slim",
        image_id=docker_image_id,
        image_user=docker_image_user,
        image_exists=docker_image_exists,
        build=lambda tag, dockerfile: build_docker_derived_image(
            tag, dockerfile, timeout_s=900
        ),
    )
    assert prepared.tag.startswith("benchy-git-")
    assert prepare_git_image(
        base_image="python:3.12-slim",
        image_id=docker_image_id,
        image_user=docker_image_user,
        image_exists=docker_image_exists,
        build=lambda tag, dockerfile: (_ for _ in ()).throw(AssertionError("rebuilt")),
    ).cache_hit is True

    provider = DockerProvider()
    agent = provider.create(
        basic_recipe(recipe_id="docker-git-image", base_image=prepared.tag, network=False),
        "agent",
    )
    try:
        assert agent.has_git is True
        assert not agent.has_changes()
        agent.put_text("notes.txt", "public notes\n")
        patch = agent.diff()
        assert "notes.txt" in patch
        assert "+public notes" in patch
    finally:
        agent.destroy()

    verifier = provider.create(
        basic_recipe(recipe_id="docker-git-image", base_image=prepared.tag, network=False),
        "verifier",
    )
    try:
        assert verifier.has_git is True
        verifier.apply_patch(patch)
        assert verifier.get_text("notes.txt") == "public notes\n"
    finally:
        verifier.destroy()


def test_derived_git_image_preserves_a_non_root_task_user(tmp_path):
    """A task image with ``USER nobody`` must stay non-root after the git layer.

    The post-merge review of PR #40 found the derived image forced
    ``Config.User=root`` on every base image, so patch-mode agents and
    verifiers silently ran as uid 0.
    """
    from benchy.execution.harness_image import (
        build_docker_derived_image,
        docker_image_exists,
        docker_image_id,
        docker_image_user,
        prepare_git_image,
    )

    base_tag = "benchy-test-nonroot-base:latest"
    (tmp_path / "Dockerfile").write_text(
        # A realistic non-root task image: the declared user owns its workdir.
        "FROM python:3.12-slim\n"
        "RUN mkdir -p /workspace && chown nobody:nogroup /workspace\n"
        "USER nobody\n",
        encoding="utf-8",
    )
    built = subprocess.run(
        ["docker", "build", "-q", "-t", base_tag, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert built.returncode == 0, (built.stdout + built.stderr)[-2000:]

    prepared = prepare_git_image(
        base_image=base_tag,
        image_id=docker_image_id,
        image_user=docker_image_user,
        image_exists=docker_image_exists,
        build=lambda tag, dockerfile: build_docker_derived_image(
            tag, dockerfile, timeout_s=900
        ),
    )
    assert prepared.to_dict()["exec_user"] == "nobody"
    derived_user = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Config.User}}", prepared.tag],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert derived_user.stdout.strip() == "nobody", derived_user.stdout

    # The sandboxes the executor really creates must run as the task user, and
    # git must work there: patch collection and application run in-container.
    provider = DockerProvider()
    for purpose in ("agent", "verifier-1"):
        sandbox = provider.create(
            basic_recipe(
                recipe_id=f"docker-git-image-{purpose}",
                base_image=prepared.tag,
                network=False,
            ),
            purpose,
        )
        try:
            probe = sandbox.exec(
                'test "$(id -u)" = 65534 && git --version >/dev/null && '
                "mkdir -p /tmp/repo && cd /tmp/repo && git init -q && "
                "echo hi > f && git add f && git diff --cached | grep -q '+hi'"
            )
            assert probe.ok, (purpose, probe.combined_output())
        finally:
            sandbox.destroy()


def test_verifier_container_is_kernel_network_less():
    """A verifier policy wins over recipe.network: only loopback exists."""
    from benchy.network_policy import build_policy

    provider = DockerProvider()
    recipe = basic_recipe(recipe_id="docker-verifier-none", network=True)
    verifier = provider.create(
        recipe, "verifier-1", network_policy=build_policy("verifier-1")
    )
    try:
        interfaces = set(verifier.exec("ls /sys/class/net").combined_output().split())
        assert interfaces == {"lo"}, interfaces
        probe = verifier.exec(
            "python -c \"import socket; socket.create_connection(('1.1.1.1', 80), 2)\""
        )
        assert not probe.ok
    finally:
        verifier.destroy()


def test_agent_commits_do_not_hide_the_work():
    """mini-swe-agent v2 commits its own changes; the patch must still find them.

    Diffing against HEAD made a completed task look like an empty patch — a
    harness-shaped hole in the measurement.
    """
    provider = DockerProvider()
    agent = provider.create(git_recipe(), "agent")
    try:
        assert agent.exec("echo 'hello' > solution.txt").ok
        commit = agent.exec(
            "git add -A && git -c user.email=agent@local -c user.name=agent commit -q -m 'agent work'"
        )
        assert commit.ok, commit.combined_output()

        assert agent.has_changes()
        patch = agent.diff()
        assert "solution.txt" in patch
        assert "+hello" in patch
    finally:
        agent.destroy()


def test_copy_out_preserves_nested_declared_paths(tmp_path):
    """Artifact staging must mirror the declared absolute path, not the basename."""
    provider = DockerProvider()
    sandbox = provider.create(basic_recipe(), "agent")
    try:
        sandbox.exec("mkdir -p /workspace/app && echo hello > /workspace/app/x.txt")
        staging = tmp_path / "staging"
        copied = sandbox.copy_out("/workspace/app/", str(staging))
        assert "workspace/app/x.txt" in copied
        assert (staging / "workspace" / "app" / "x.txt").read_text().strip() == "hello"
    finally:
        sandbox.destroy()


def test_seeded_workspace_reaches_agent_and_verifier(tmp_path):
    """Patch-mode tasks start from `task.files`; a patch must apply on the same tree."""
    provider = DockerProvider()
    recipe = git_recipe()
    recipe.seed_files = {"pkg/mod.py": "VALUE = 1\n"}

    agent = provider.create(recipe, "agent")
    try:
        assert agent.get_text("pkg/mod.py") == "VALUE = 1\n"
        assert agent.exec("echo 'VALUE = 2' > pkg/mod.py").ok
        patch = agent.diff()
    finally:
        agent.destroy()

    verifier = provider.create(recipe, "verify")
    try:
        verifier.apply_patch(patch)
        assert verifier.get_text("pkg/mod.py") == "VALUE = 2\n"
    finally:
        verifier.destroy()


def test_fsdiff_gold_applies_on_docker(tmp_path):
    """One patch format for every provider.

    A local task's gold file is an `fsdiff/1` tree diff. It used to apply on
    the fake provider only, so a suite worked offline and broke on Docker.
    """
    provider = DockerProvider()
    sandbox = provider.create(basic_recipe(), "verify")
    try:
        patch = json.dumps({"format": "fsdiff/1", "changes": {"solution.txt": "hello"}})
        sandbox.apply_patch(patch)
        assert sandbox.get_text("solution.txt") == "hello"
    finally:
        sandbox.destroy()


def test_apply_patch_rejects_garbage():
    provider = DockerProvider()
    sandbox = provider.create(git_recipe(), "verify")
    try:
        with pytest.raises(Exception):
            sandbox.apply_patch("this is not a patch")
    finally:
        sandbox.destroy()


def test_overlay_dockerfile_is_the_install_layer_and_keeps_the_harness(tmp_path):
    """§1.5 end to end: the real ``docker build`` accepts the spliced recipe.

    The overlay's ``RUN`` replaces the generated install command, so the image
    must carry the overlay's package *and* the runtime-authored harness copy —
    the two things the fake-provider suite asserts only as text.
    """
    from benchy.artifacts import ArtifactStore
    from benchy.config import Settings
    from benchy.execution.harness_image import (
        build_docker_harness_image,
        docker_image_exists,
        docker_image_id,
        docker_image_user,
        prepare_harness_image,
    )
    from benchy.onboarding.overlay import (
        overlay_metadata,
        store_overlay,
        write_overlay_file,
    )

    base = "python:3.12-slim"
    ensure_local_image(base)
    overlay_root = tmp_path / "overlay"
    write_overlay_file(
        overlay_root,
        "Dockerfile",
        f"FROM {base}\nRUN pip install --quiet --no-cache-dir six\n",
        base_image=base,
    )
    block = overlay_metadata(overlay_root, base_image=base)
    source = tmp_path / "src"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        "[project]\nname = 'overlay-proof'\nversion = '0.0.0'\n", encoding="utf-8"
    )
    manifest = {
        "name": "overlay-proof",
        "version": "0.0.0",
        "source": {"repo_url": "https://example.test/overlay-proof", "commit": "b" * 40},
        "install": {"kind": "pip", "command": "python -m pip install --no-cache-dir ."},
        "entrypoint": {"command_template": "overlay-proof {instruction}"},
        "metadata": {
            "harness_family": "overlay-proof",
            "install_pin": {
                "kind": "source-commit",
                "version": "0.0.0",
                "source_commit": "b" * 40,
            },
            "overlay": block,
        },
    }
    settings = Settings.load(tmp_path / "home")
    store = ArtifactStore(settings)
    assert store_overlay(store, overlay_root) == block["artifact_sha256"]

    prepared = prepare_harness_image(
        base_image=base,
        manifest=manifest,
        content_hash="c" * 64,
        source_path=source,
        image_id=docker_image_id,
        image_user=docker_image_user,
        image_exists=docker_image_exists,
        build=lambda plan, context: build_docker_harness_image(
            plan, context, timeout_s=900
        ),
        overlay_store=store,
    )
    try:
        assert prepared.preinstalled is True and prepared.cache_hit is False

        def run(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                ["docker", "run", "--rm", prepared.tag, *args],
                capture_output=True,
                text=True,
                timeout=120,
            )

        overlay_pkg = run("python", "-c", "import six; print(six.__version__)")
        assert overlay_pkg.returncode == 0, (overlay_pkg.stdout + overlay_pkg.stderr)[-2000:]
        # The source COPY/WORKDIR pair is runtime-authored and must survive.
        copied = run("test", "-f", "/opt/benchy-harness/pyproject.toml")
        assert copied.returncode == 0, (copied.stdout + copied.stderr)[-2000:]
        # The generated install command was replaced, not appended to.
        replaced = run("sh", "-c", "python -m pip show overlay-proof")
        assert replaced.returncode != 0
    finally:
        subprocess.run(
            ["docker", "rmi", "-f", prepared.tag],
            capture_output=True,
            text=True,
            timeout=180,
        )
