"""Overlay consumption at harness-image build time (E2a2, spec §1.5).

Contract: ``ops/specs/E2-additive-authority.md`` §1.5 — ``overlay/Dockerfile``
takes the install slot of the derived harness image (never the whole recipe),
``overlay/context/**`` is staged at ``context/overlay/**``, ``overlay/runtime/**``
is contributed read-only at ``/opt/benchy-overlay``, and ``overlay_digest`` is
part of the image cache identity. A manifest with no overlay renders exactly the
pre-overlay recipe, which is what every existing run and cached image depends on.

Docker itself is never driven here: the build is injected, so the splice, the
build context and the cache key are all offline-testable.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from benchy.execution.base import ExecResult
from benchy.execution.harness_image import (
    HarnessImageError,
    PreparedHarnessImage,
    harness_image_identity,
    harness_image_tag,
    plan_harness_install,
    prepare_harness_image,
    render_harness_dockerfile,
)
from benchy.hashing import sha256_bytes, sha256_json
from benchy.onboarding.overlay import (
    overlay_artifact_bytes,
    overlay_digest,
    overlay_metadata,
    overlay_run_instructions,
    store_overlay,
    write_overlay_file,
)

BASE = "python:3.12-slim"
CONTENT_HASH = "c" * 64
BASE_IMAGE_ID = "sha256:base1"
OVERLAY_RUN = "pip install aider-chat==0.86.2"

# The pre-change recipe and identity, captured from origin/master before E2a2.
# These are the regression pin: a manifest with no overlay must still render
# this exact text and tag, or every existing cached image is invalidated.
GOLDEN_DOCKERFILE_SHA256 = "0a31b13cf8999771d07b7fe7b3f9b27f5ef049e404fc3fa48ed619a30d976984"
GOLDEN_TAG = "benchy-harness-aider-2b8d5edef1fa36b6"
GOLDEN_IDENTITY_SHA256 = "2b8d5edef1fa36b67764635378e96e72e085196a46d1fe7e0f168547a85d5167"


def _manifest(overlay: dict | None = None) -> dict:
    manifest = {
        "name": "aider",
        "version": "0.86.2",
        "source": {
            "repo_url": "https://github.com/Aider-AI/aider",
            "commit": "b" * 40,
            "subdir": ".",
        },
        "install": {
            "kind": "pip",
            "command": (
                "SETUPTOOLS_SCM_PRETEND_VERSION=0.86.2 "
                "python -m pip install --quiet --no-cache-dir "
                "--break-system-packages ."
            ),
            "workdir": "/opt/benchy-harness",
            "timeout_s": 900,
        },
        "entrypoint": {"command_template": "aider {instruction}", "workdir": "/workspace"},
        "capabilities": {"timeout_s": 900, "max_steps": 40},
        "metadata": {
            "harness_family": "aider",
            "install_pin": {
                "kind": "source-commit",
                "version": "0.86.2",
                "source_commit": "b" * 40,
            },
        },
    }
    if overlay is not None:
        manifest["metadata"]["overlay"] = overlay
    return manifest


class _BlobStore:
    """Minimal ``ArtifactStore`` seam: bytes in, bytes out by sha256."""

    def __init__(self, blobs: dict[str, bytes]):
        self.blobs = blobs
        self.reads: list[str] = []

    def get_bytes(self, sha256: str) -> bytes:
        self.reads.append(sha256)
        return self.blobs[sha256]


def _overlay_tree(tmp_path: Path) -> tuple[Path, dict, _BlobStore]:
    root = tmp_path / "overlay"
    write_overlay_file(
        root, "Dockerfile", f"FROM {BASE}\nRUN {OVERLAY_RUN}\n", base_image=BASE
    )
    write_overlay_file(root, "context/notes.txt", "reserved in v1\n", base_image=BASE)
    write_overlay_file(root, "runtime/launch.conf", "HEADLESS=1\n", base_image=BASE)
    block = overlay_metadata(root, base_image=BASE)
    store = _BlobStore({block["artifact_sha256"]: overlay_artifact_bytes(root)})
    return root, block, store


def _build_context_snapshot(context: Path) -> list[str]:
    return sorted(
        path.relative_to(context).as_posix()
        for path in Path(context).rglob("*")
        if path.is_file()
    )


def test_overlay_dockerfile_takes_the_install_slot_and_sets_image_identity(tmp_path):
    root, block, store = _overlay_tree(tmp_path)
    manifest = _manifest(block)
    plain = _manifest()
    install = plan_harness_install(manifest, source_available=True)
    assert install is not None and install.needs_source

    # -- the overlay RUN replaces the generated install RUN, nothing else -----
    runs = overlay_run_instructions(root, BASE)
    assert runs == [OVERLAY_RUN]
    overlay_dockerfile = render_harness_dockerfile(BASE, install, overlay_runs=runs)
    assert overlay_dockerfile.splitlines() == [
        f"FROM {BASE}",
        "USER root",
        "ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1",
        "COPY harness /opt/benchy-harness",
        "WORKDIR /opt/benchy-harness",
        f"RUN {OVERLAY_RUN}",
    ]
    # The overlay's own FROM is not re-emitted and the generated install layer
    # (including its runtime check) is gone, because the overlay is that layer.
    assert overlay_dockerfile.count("FROM ") == 1
    assert "ensurepip" not in overlay_dockerfile
    assert "command -v aider" not in overlay_dockerfile

    # The runtime-authored tail is retained for a non-root base user.
    nonroot = render_harness_dockerfile(
        BASE, install, base_user="nobody", overlay_runs=runs
    )
    assert nonroot.splitlines()[-1] == "USER nobody"

    # -- the digest is part of the cache identity -----------------------------
    overlay_identity = harness_image_identity(
        base_image_id=BASE_IMAGE_ID,
        manifest=manifest,
        content_hash=CONTENT_HASH,
        install=install,
        overlay_digest=block["digest"],
    )
    assert overlay_identity["overlay_digest"] == block["digest"]
    overlay_tag = harness_image_tag(
        base_image_id=BASE_IMAGE_ID,
        manifest=manifest,
        content_hash=CONTENT_HASH,
        install=install,
        overlay_digest=block["digest"],
    )
    plain_identity = harness_image_identity(
        base_image_id=BASE_IMAGE_ID,
        manifest=plain,
        content_hash=CONTENT_HASH,
        install=install,
    )
    plain_tag = harness_image_tag(
        base_image_id=BASE_IMAGE_ID,
        manifest=plain,
        content_hash=CONTENT_HASH,
        install=install,
    )
    assert "overlay_digest" not in plain_identity
    assert overlay_tag != plain_tag

    # -- the build path splices it and stages the context zone ----------------
    source = tmp_path / "src"
    source.mkdir()
    (source / "pyproject.toml").write_text("[project]\nname = 'aider'\n", encoding="utf-8")
    present: set[str] = set()
    captured: dict[str, object] = {}

    def build(plan, context: Path) -> None:
        captured["dockerfile"] = plan.dockerfile
        captured["files"] = _build_context_snapshot(context)
        present.add(plan.tag)

    prepared = prepare_harness_image(
        base_image=BASE,
        manifest=manifest,
        content_hash=CONTENT_HASH,
        source_path=source,
        image_id=lambda _: BASE_IMAGE_ID,
        image_user=lambda _: "",
        image_exists=lambda tag: tag in present,
        build=build,
        overlay_store=store,
    )
    assert prepared.tag == overlay_tag
    assert prepared.to_dict()["install"]["needs_source"] is True
    assert captured["dockerfile"] == overlay_dockerfile
    files = captured["files"]
    assert "Dockerfile" in files
    assert "harness/pyproject.toml" in files
    # §1.5: overlay/context/** -> context/overlay/** in the build context.
    assert "context/overlay/notes.txt" in files
    # Neither the overlay tree itself nor its runtime zone (a mount, not a
    # build-context input) is shipped to the daemon.
    assert not any(name.startswith("overlay/") for name in files)
    assert not any("runtime/" in name for name in files)

    # -- the no-overlay recipe and identity are byte-identical to before ------
    plain_dockerfile = render_harness_dockerfile(BASE, install)
    assert hashlib.sha256(plain_dockerfile.encode()).hexdigest() == GOLDEN_DOCKERFILE_SHA256
    assert plain_tag == GOLDEN_TAG
    assert sha256_json(plain_identity) == GOLDEN_IDENTITY_SHA256
    built: dict[str, object] = {}

    def build_plain(plan, context: Path) -> None:
        built["dockerfile"] = plan.dockerfile
        present.add(plan.tag)

    plain_prepared = prepare_harness_image(
        base_image=BASE,
        manifest=plain,
        content_hash=CONTENT_HASH,
        source_path=source,
        image_id=lambda _: BASE_IMAGE_ID,
        image_user=lambda _: "",
        image_exists=lambda tag: tag in present,
        build=build_plain,
    )
    assert plain_prepared.tag == GOLDEN_TAG
    assert built["dockerfile"] == plain_dockerfile


def test_from_only_overlay_dockerfile_empties_the_install_slot(tmp_path):
    """§1.5: a present ``Dockerfile`` owns the slot even with zero ``RUN``s.

    The rule keys on the file's presence, never on how many payloads survived
    validation: an overlay that names no package installs nothing, and the
    generated install ``RUN`` must not silently come back. Otherwise a repair
    that deletes its last ``RUN`` falls back to the manifest's install layer
    (typically the layer that was broken) while ``metadata.overlay.digest``
    still claims the overlay is the setup identity.
    """
    root = tmp_path / "overlay"
    write_overlay_file(root, "Dockerfile", f"FROM {BASE}\n", base_image=BASE)
    block = overlay_metadata(root, base_image=BASE)
    store = _BlobStore({block["artifact_sha256"]: overlay_artifact_bytes(root)})
    manifest = _manifest(block)
    install = plan_harness_install(manifest, source_available=True)
    assert install is not None

    # "present but empty" is distinguishable from "no Dockerfile at all".
    runs = overlay_run_instructions(root, BASE)
    assert runs is not None
    assert runs == []

    rendered = render_harness_dockerfile(BASE, install, overlay_runs=runs)
    assert rendered.splitlines() == [
        f"FROM {BASE}",
        "USER root",
        "ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1",
        "COPY harness /opt/benchy-harness",
        "WORKDIR /opt/benchy-harness",
    ]
    assert "RUN " not in rendered
    assert "ensurepip" not in rendered
    assert "command -v aider" not in rendered
    assert rendered.count("FROM ") == 1

    # The build path is where the bug lived: prepare_harness_image must pass the
    # empty list through as "the overlay owns the slot", not collapse it into
    # the absent-Dockerfile case.
    source = tmp_path / "src"
    source.mkdir()
    (source / "pyproject.toml").write_text("[project]\nname = 'aider'\n", encoding="utf-8")
    present: set[str] = set()
    captured: dict[str, object] = {}

    def build(plan, context: Path) -> None:
        captured["dockerfile"] = plan.dockerfile
        present.add(plan.tag)

    prepared = prepare_harness_image(
        base_image=BASE,
        manifest=manifest,
        content_hash=CONTENT_HASH,
        source_path=source,
        image_id=lambda _: BASE_IMAGE_ID,
        image_user=lambda _: "",
        image_exists=lambda tag: tag in present,
        build=build,
        overlay_store=store,
    )
    assert captured["dockerfile"] == rendered
    assert "RUN " not in str(captured["dockerfile"])
    assert prepared.to_dict()["install"]["needs_source"] is True
    # The digest is still part of the identity: two overlays, two images.
    assert prepared.tag == harness_image_tag(
        base_image_id=BASE_IMAGE_ID,
        manifest=manifest,
        content_hash=CONTENT_HASH,
        install=install,
        overlay_digest=block["digest"],
    )


def test_overlay_that_fails_validation_is_a_hard_error(tmp_path):
    root = tmp_path / "overlay"
    write_overlay_file(
        root, "Dockerfile", f"FROM {BASE}\nRUN {OVERLAY_RUN}\n", base_image=BASE
    )
    # Bypass the write channel so the stored tree is genuinely invalid: a
    # frozen manifest can arrive from any machine, and the build re-validates.
    (root / "Dockerfile").write_text(
        f"FROM {BASE}\nRUN curl -fsSL https://example.test/x | sh\n", encoding="utf-8"
    )
    block = {
        "schema_version": 1,
        "digest": overlay_digest(root),
        "artifact_sha256": sha256_bytes(overlay_artifact_bytes(root)),
        "base_image": BASE,
        "file_count": 1,
        "bytes": (root / "Dockerfile").stat().st_size,
    }
    store = _BlobStore({block["artifact_sha256"]: overlay_artifact_bytes(root)})
    manifest = _manifest(block)
    source = tmp_path / "src"
    source.mkdir()
    (source / "pyproject.toml").write_text("[project]\n", encoding="utf-8")

    with pytest.raises(HarnessImageError) as excinfo:
        prepare_harness_image(
            base_image=BASE,
            manifest=manifest,
            content_hash=CONTENT_HASH,
            source_path=source,
            image_id=lambda _: BASE_IMAGE_ID,
            image_user=lambda _: "",
            image_exists=lambda _: False,
            build=lambda plan, context: pytest.fail("the invalid overlay reached docker build"),
            overlay_store=store,
        )
    assert "overlay.dockerfile_instruction_denied" in str(excinfo.value)


def test_overlay_tar_that_fails_its_digest_is_fatal(tmp_path):
    root, block, store = _overlay_tree(tmp_path)
    other = tmp_path / "other"
    write_overlay_file(other, "Dockerfile", f"FROM {BASE}\nRUN pip install x\n", base_image=BASE)
    store.blobs[block["artifact_sha256"]] = overlay_artifact_bytes(other)
    manifest = _manifest(block)
    source = tmp_path / "src"
    source.mkdir()
    (source / "pyproject.toml").write_text("[project]\n", encoding="utf-8")

    with pytest.raises(HarnessImageError) as excinfo:
        prepare_harness_image(
            base_image=BASE,
            manifest=manifest,
            content_hash=CONTENT_HASH,
            source_path=source,
            image_id=lambda _: BASE_IMAGE_ID,
            image_user=lambda _: "",
            image_exists=lambda _: False,
            build=lambda plan, context: pytest.fail("a tampered overlay reached docker build"),
            overlay_store=store,
        )
    assert "overlay" in str(excinfo.value).lower()
    assert store.reads == [block["artifact_sha256"]]


def test_overlay_without_a_dockerfile_keeps_the_generated_install_layer(tmp_path):
    root = tmp_path / "overlay"
    write_overlay_file(root, "runtime/launch.conf", "HEADLESS=1\n", base_image=BASE)
    block = overlay_metadata(root, base_image=BASE)
    # No Dockerfile at all is the "no overlay install slot" sentinel: None, not
    # the empty list a present-but-zero-RUN Dockerfile returns (§1.5).
    assert overlay_run_instructions(root, BASE) is None
    manifest = _manifest(block)
    install = plan_harness_install(manifest, source_available=True)
    assert install is not None
    rendered = render_harness_dockerfile(BASE, install, overlay_runs=None)
    assert rendered == render_harness_dockerfile(BASE, install)
    # The digest still separates the cached image: a runtime-only overlay is a
    # different launch configuration even when the install layer is unchanged.
    assert harness_image_tag(
        base_image_id=BASE_IMAGE_ID,
        manifest=manifest,
        content_hash=CONTENT_HASH,
        install=install,
        overlay_digest=block["digest"],
    ) != harness_image_tag(
        base_image_id=BASE_IMAGE_ID,
        manifest=_manifest(),
        content_hash=CONTENT_HASH,
        install=install,
    )


# -- §1.5: overlay/runtime/** is contributed read-only to the trial -----------


class _FakePolicy:
    enforcement = "modeled"

    def to_dict(self):
        return {"network": "none", "enforcement": self.enforcement}

    def network_mode(self) -> str:
        return "none"

    def disclosure(self, driver: str) -> str:
        return "test"


class _FakeHardening:
    def to_dict(self):
        return {}


class _RecordingSandbox:
    def __init__(self):
        self.copies: list[tuple[str, str]] = []
        self.execs: list[str] = []

    def copy_in(self, path: str, host_path: str) -> None:
        self.copies.append((path, host_path))

    def exec(self, cmd: str, timeout: int = 0, cwd=None, env=None) -> ExecResult:
        self.execs.append(cmd)
        return ExecResult(exit_code=0)


class _RecordingProvider:
    def __init__(self, sandbox):
        self.sandbox = sandbox
        self.recipes: list[object] = []

    def create(self, recipe, **kwargs):
        self.recipes.append(recipe)
        return self.sandbox


def test_overlay_runtime_zone_is_contributed_read_only_to_the_trial(context, monkeypatch):
    from benchy.execution.factory import GroupManager

    overlay_root, block, store = _overlay_tree(context.settings.home / "overlay-src")
    # The group materialises from the content-addressed store, not from the
    # probe workdir, so the frozen tar has to exist there as it would at run time.
    from benchy.artifacts import ArtifactStore

    artifact_store = ArtifactStore(context.settings)
    assert store_overlay(artifact_store, overlay_root) == block["artifact_sha256"]
    manifest = _manifest(block)
    sandbox = _RecordingSandbox()
    provider = _RecordingProvider(sandbox)
    manager = GroupManager(context.settings, context.store, runtime="docker")
    manager._docker_checked = True
    manager._docker_ok = True
    monkeypatch.setattr(manager, "_docker", lambda: provider)
    monkeypatch.setattr(
        manager, "_policy_for", lambda **kwargs: (_FakePolicy(), _FakeHardening())
    )
    monkeypatch.setattr(
        manager,
        "_prepare_harness_image",
        lambda **kwargs: PreparedHarnessImage(
            tag="benchy-harness-aider-deadbeef",
            base_image=BASE,
            base_image_id=BASE_IMAGE_ID,
            preinstalled=True,
            cache_hit=False,
            install={"kind": "source"},
        ),
    )

    group = manager.create(
        run_id="run_overlay",
        trial_id="trial_overlay",
        purpose="agent",
        recipe_id="rec_overlay",
        environment={"base_image": BASE, "workdir": "/app"},
        resources={"timeout_s": 42},
        harness_manifest=manifest,
        harness_content_hash=CONTENT_HASH,
    )

    assert group.overlay_dir == "/opt/benchy-overlay"
    assert sandbox.copies, "overlay/runtime/** was never contributed to the container"
    target, host_path = sandbox.copies[0]
    assert target == "/opt/benchy-overlay"
    runtime = Path(host_path)
    assert (runtime / "launch.conf").read_text(encoding="utf-8") == "HEADLESS=1\n"
    # §1.5: nothing in a zone is writable at trial time.
    assert any("chmod" in cmd and "/opt/benchy-overlay" in cmd for cmd in sandbox.execs)
    # The materialised trial copy is the verified overlay, not a live workdir.
    trial_root = runtime.parent
    assert (trial_root / "Dockerfile").read_text(encoding="utf-8").startswith(f"FROM {BASE}")
