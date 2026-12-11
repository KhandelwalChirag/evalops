"""Derived harness images and trial-time install fallback planning.

A benchmark agent image is the *task* environment (Terminal-Bench builds it
from ``environment/Dockerfile``). Installing a harness into it on every trial
is both slow and fragile: many minimal images have no ``git``, no compiler,
and a network policy that was written for model traffic, not PyPI.

The portable model is one derived image per
``(base image id, harness name/version/content hash, install plan)``:

    FROM <benchmark agent image>
    RUN <install the exact harness release>
    RUN command -v <harness binary>
    USER <the exec user the task image declares>

The derived layer installs as root but always restores the base image's
``Config.User``: a task image that declares ``USER nobody`` must not silently
run as uid 0 just because a harness or git was added to it.

The image tag is content-addressed, so a present image is a cache hit and a
missing one is built once (serialised per tag). The executor then uses that
image for the agent group and skips the trial-time install.

The helpers in this module are pure/injectable so the cache and tag behaviour
can be tested without a Docker daemon. :class:`HarnessImageError` is the loud,
actionable failure path for an unavailable base image or a failed build.
"""

from __future__ import annotations

import base64
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from benchy.execution.base import SandboxError, write_harness
from benchy.hashing import sha256_json

IMAGE_SCHEMA = 1
HARNESS_IMAGE_PREFIX = "benchy-harness"
DEFAULT_HARNESS_BUILD_TIMEOUT_S = 1800

_PACKAGE_BY_FAMILY = {
    "mini-swe-agent": "mini-swe-agent",
    "aider": "aider-chat",
}
_BINARY_BY_FAMILY = {
    "mini-swe-agent": "mini",
    "aider": "aider",
    "opencode": "opencode",
}
_SAFE_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+!-]*$")


class HarnessImageError(SandboxError):
    """The harness runtime image could not be prepared.

    Executors must classify this as ``INFRA_ENV`` (not a model/task failure)
    and surface the message: running without the harness would produce a
    meaningless measurement.
    """

    def __init__(
        self,
        message: str,
        *,
        base_image: str = "",
        tag: str = "",
        detail: str = "",
    ) -> None:
        self.base_image = base_image
        self.tag = tag
        self.detail = detail
        super().__init__(message)


# -- derived-image exec user -------------------------------------------------
#
# A derived image installs tooling as root but must hand the container back to
# the exec user the task image declared (``USER nobody`` in risk-scorer-replay
# would otherwise silently become uid 0). Every derived Dockerfile therefore
# ends with ``USER <base user>`` when the base declares a non-root user.

_ROOT_USER_SPECS = frozenset({"", "root", "0", "0:0", "root:root"})
_USER_SPEC = re.compile(
    r"^(?:[A-Za-z0-9_][A-Za-z0-9_.-]*|[0-9]+)"
    r"(?::(?:[A-Za-z0-9_][A-Za-z0-9_.-]*|[0-9]+))?$"
)


def normalize_exec_user(user: Any) -> str:
    """Canonical ``USER`` value (``""`` means root, so no restore line)."""
    text = str(user or "").strip()
    if text in _ROOT_USER_SPECS:
        return ""
    if not _USER_SPEC.fullmatch(text):
        raise HarnessImageError(
            f"refusing to re-emit an unsafe image user {text!r}: a derived image "
            "must run as the task image's declared exec user, never a smuggled "
            "Dockerfile instruction"
        )
    return text


def _user_restore_lines(base_user: Any) -> list[str]:
    user = normalize_exec_user(base_user)
    return [f"USER {user}"] if user else []


def _read_exec_user(
    image_user: Callable[[str], Optional[str]], base_image: str
) -> str:
    """Read and validate the base image's exec user (``""`` means root)."""
    try:
        raw = image_user(base_image)
    except Exception as exc:  # noqa: BLE001 - image inspection is the infra seam
        raise HarnessImageError(
            f"cannot determine the exec user of {base_image!r}: {exc}",
            base_image=base_image,
            detail=str(exc),
        ) from exc
    if raw is None:
        raise HarnessImageError(
            f"cannot determine the exec user of {base_image!r}; refusing to derive "
            "an image that could silently run as root instead of the user the task "
            "image declares",
            base_image=base_image,
        )
    return normalize_exec_user(raw)


def _user_identity(base_user: Any) -> dict[str, Any]:
    """Identity fragment for a non-root user (omitted for root: same image)."""
    user = normalize_exec_user(base_user)
    return {"base_user": user} if user else {}


@dataclass(frozen=True)
class HarnessInstallPlan:
    """How to install the harness inside a derived image (or last-resort trial)."""

    kind: str  # pypi | source | command
    command: str
    package: str = ""
    version: str = ""
    needs_source: bool = False
    runtime_check: str = ""
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "package": self.package,
            "version": self.version,
            "needs_source": self.needs_source,
            "runtime_check": self.runtime_check,
        }


@dataclass(frozen=True)
class HarnessImagePlan:
    tag: str
    base_image: str
    base_image_id: str
    harness_name: str
    harness_version: str
    harness_content_hash: str
    install: HarnessInstallPlan
    dockerfile: str
    cache_key: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tag": self.tag,
            "base_image": self.base_image,
            "base_image_id": self.base_image_id,
            "harness": self.harness_name,
            "harness_version": self.harness_version,
            "harness_content_hash": self.harness_content_hash,
            "install": self.install.to_dict(),
            "cache_key": self.cache_key,
        }


@dataclass(frozen=True)
class PreparedHarnessImage:
    tag: str
    base_image: str
    base_image_id: str
    preinstalled: bool
    cache_hit: bool
    install: dict[str, Any]
    exec_user: str = "root"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tag": self.tag,
            "base_image": self.base_image,
            "base_image_id": self.base_image_id,
            "preinstalled": self.preinstalled,
            "cache_hit": self.cache_hit,
            "install": dict(self.install),
            # Effective Config.User of the derived image: the task image's
            # declared user, restored after the root-only install step.
            "exec_user": self.exec_user,
        }


def _manifest_metadata(manifest: Mapping[str, Any]) -> dict[str, Any]:
    return dict(manifest.get("metadata") or {})


def harness_family(manifest: Mapping[str, Any]) -> str:
    metadata = _manifest_metadata(manifest)
    family = str(metadata.get("harness_family") or "").strip()
    if family:
        return family
    name = str(manifest.get("name") or "").strip().lower()
    if name in _PACKAGE_BY_FAMILY:
        return name
    return name


def _usable_version(version: Any) -> bool:
    text = str(version or "").strip()
    return bool(text and text != "0.0.0" and _SAFE_VERSION.fullmatch(text))


def _pin(manifest: Mapping[str, Any]) -> dict[str, Any]:
    return dict(_manifest_metadata(manifest).get("install_pin") or {})


def _python_bootstrap() -> str:
    """Portable interpreter/pip selection for minimal benchmark images.

    Ubuntu images ship ``python3`` only and mark the environment externally
    managed (PEP 668). ``ensurepip`` is attempted when pip is missing so a slim
    image is not silently treated as "harness installed".
    """
    return (
        "if command -v python >/dev/null 2>&1; then PY=python; "
        'elif command -v python3 >/dev/null 2>&1; then PY=python3; '
        'else echo "harness image: no python interpreter on PATH" >&2; exit 42; fi; '
        'if ! "$PY" -m pip --version >/dev/null 2>&1; then '
        '"$PY" -m ensurepip --upgrade >/dev/null 2>&1 || '
        '{ echo "harness image: no pip for $PY" >&2; exit 42; }; fi; '
    )


_PYPI_LAUNCHERS = {
    # package: (binary, module, attribute)
    "mini-swe-agent": ("mini", "minisweagent.run.mini", "app"),
    "aider-chat": ("aider", "aider.main", "main"),
}


def _pypi_install_command(
    package: str, version: str, *, extra: str = "", family: str = ""
) -> str:
    suffix = f" {extra}" if extra else ""
    launcher = _PYPI_LAUNCHERS.get(package)
    if launcher is None:
        # Unknown harness: keep the historical system install so the adapter is
        # not silently broken by an isolation path we have not exercised.
        return (
            _python_bootstrap()
            + '"$PY" -m pip install --quiet --no-cache-dir --break-system-packages '
            + f"{shlex.quote(package)}=={shlex.quote(version)}{suffix}"
        )
    binary, module, attribute = launcher
    # Install into a private prefix instead of the task image's system Python.
    # Benchmark images often ship Debian-managed numpy/scipy; a system install
    # upgrades numpy and breaks the very task the agent is fixing. The prefix
    # keeps the harness dependency tree (litellm pulls numpy/pandas) out of the
    # task environment, and the launcher removes PYTHONPATH before the agent's
    # shell commands so the task's own interpreter is untouched.
    find_site = (
        '"$PY" -c \'import glob,sys; p=sys.argv[1]; '
        'c=sorted(glob.glob(p+"/**/site-packages",recursive=True)'
        '+glob.glob(p+"/**/dist-packages",recursive=True)); '
        'print(c[0] if c else "")\' "$PREFIX"'
    )
    launcher_src = (
        "import os, sys\n"
        "sys.path.insert(0, {site})\n"
        "os.environ.pop('PYTHONPATH', None)\n"
        "from {module} import {attribute}\n"
        "sys.argv[0] = {binary!r}\n"
        "raise SystemExit({attribute}())\n"
    ).format(
        site="{site}",
        module=module,
        attribute=attribute,
        binary=binary,
    )
    # `{site}` is substituted at image build time by the small Python writer.
    # The launcher is base64-encoded: docker parses every newline of a
    # Dockerfile as an instruction separator, so embedding this multi-line
    # Python payload literally inside the RUN splits it into bogus instructions
    # ("unknown instruction: sys.path.insert(0,") and the image never builds.
    # Base64 keeps the RUN a single line; `{site}` still survives until the
    # concrete site-packages path is known inside the image.
    encoded_launcher = base64.b64encode(launcher_src.encode("utf-8")).decode("ascii")
    writer = (
        '"$PY" -c \'import base64,pathlib,sys; '
        'path=pathlib.Path("/usr/local/libexec/benchy-harness"); '
        'src=base64.b64decode(sys.argv[1]).decode().replace("{site}", repr(sys.argv[2])); '
        'path.write_text(src); path.chmod(0o755)\' '
        + shlex.quote(encoded_launcher)
        + ' "$SITE"'
    )
    return (
        _python_bootstrap()
        + "set -e; PREFIX=/opt/benchy-harness; "
        + '"$PY" -m pip install --quiet --no-cache-dir --break-system-packages '
        + f'--ignore-installed --prefix "$PREFIX" {shlex.quote(package)}=={shlex.quote(version)}{suffix}; '
        + f"SITE=$({find_site}); "
        + 'if [ -z "$SITE" ]; then echo "harness image: no site-packages under $PREFIX" >&2; exit 43; fi; '
        + f"mkdir -p /usr/local/libexec; {writer}; "
        + f"printf '#!/bin/sh\\nexec %s /usr/local/libexec/benchy-harness \"$@\"\\n' \"$PY\" "
        + f"> /usr/local/bin/{binary}; chmod 0755 /usr/local/bin/{binary}"
    )


def _pythonize(command: str) -> str:
    """Use the chosen interpreter rather than assuming ``python`` exists."""
    return command.replace("python -m pip", '"$PY" -m pip')


def _source_setup(manifest: Mapping[str, Any]) -> str:
    family = harness_family(manifest)
    if family != "aider":
        return ""
    # Aider's setuptools-scm file list is derived from git. The build context
    # deliberately excludes .git, so give setuptools an explicit MANIFEST.in
    # when the base image has no git (mirrors the onboarding gate).
    return (
        "if ! command -v git >/dev/null 2>&1; then "
        "printf 'recursive-include aider/resources *\\n' > MANIFEST.in; fi; "
    )


def plan_harness_install(
    manifest: Mapping[str, Any],
    *,
    source_available: bool,
) -> Optional[HarnessInstallPlan]:
    """Resolve the install strategy, or ``None`` when the harness needs none.

    ``mini-swe-agent`` source pins use the exact PyPI release: it is the same
    version the manifest declares, needs no git/compiler in the benchmark
    image, and is exactly the fallback the trial-time path already used.
    Aider source pins build from the copied source tree (with a MANIFEST.in
    workaround when git is absent). An explicit exact-package pin always wins.
    """
    install = dict(manifest.get("install") or {})
    kind = str(install.get("kind") or "none").strip().lower()
    command = str(install.get("command") or "").strip()
    if kind == "none" or not command:
        return None

    metadata = _manifest_metadata(manifest)
    family = harness_family(manifest)
    pin = _pin(manifest)
    pin_kind = str(pin.get("kind") or "").strip()
    version = str(pin.get("version") or "").strip()
    binary = _BINARY_BY_FAMILY.get(family, "")
    runtime_check = f"command -v {shlex.quote(binary)}" if binary else ""

    if kind == "pip" and pin_kind == "exact-package":
        package = str(pin.get("package") or _PACKAGE_BY_FAMILY.get(family) or "").strip()
        if not package or not _usable_version(version):
            raise HarnessImageError(
                f"harness {manifest.get('name')!r} declares an exact-package pin "
                "without a usable package/version; cannot build a reproducible harness image"
            )
        return HarnessInstallPlan(
            kind="pypi",
            command=_pypi_install_command(package, version, family=family),
            package=package,
            version=version,
            runtime_check=runtime_check,
            rationale="exact package release declared by the manifest",
        )

    if kind == "pip" and pin_kind == "source-commit":
        package = _PACKAGE_BY_FAMILY.get(family, "")
        if family == "mini-swe-agent" and package and _usable_version(version):
            return HarnessInstallPlan(
                kind="pypi",
                command=_pypi_install_command(package, version, extra="mcp", family=family),
                package=package,
                version=version,
                runtime_check=runtime_check,
                rationale=(
                    "exact PyPI release for the source-pinned version; avoids "
                    "requiring git/compiler tooling in minimal benchmark images"
                ),
            )
        if source_available:
            setup = _source_setup(manifest)
            return HarnessInstallPlan(
                kind="source",
                command=setup + _python_bootstrap() + _pythonize(command),
                needs_source=True,
                runtime_check=runtime_check,
                rationale="source-pinned harness installed from the copied source tree",
            )
        if package and _usable_version(version):
            extra = " mcp" if family == "mini-swe-agent" else ""
            return HarnessInstallPlan(
                kind="pypi",
                command=_pypi_install_command(package, version, extra=extra.strip(), family=family),
                package=package,
                version=version,
                runtime_check=runtime_check,
                rationale="exact PyPI release fallback (harness source is unavailable)",
            )
        raise HarnessImageError(
            f"harness {manifest.get('name')!r} is source-pinned but its source "
            "tree is unavailable; cannot prepare a harness image"
        )

    if kind == "npm" and pin_kind == "exact-package":
        package = str(pin.get("package") or "").strip()
        if not package or not _usable_version(version):
            raise HarnessImageError(
                f"harness {manifest.get('name')!r} declares an npm exact-package pin "
                "without a usable package/version"
            )
        command = (
            "if ! command -v npm >/dev/null 2>&1; then "
            'echo "harness image: npm is not available" >&2; exit 42; fi; '
            f"npm install -g --no-fund --no-audit {shlex.quote(package)}@{shlex.quote(version)}"
        )
        return HarnessInstallPlan(
            kind="npm",
            command=command,
            package=package,
            version=version,
            runtime_check=runtime_check,
            rationale="exact npm package release",
        )

    # Generic command manifest: copy the source only when the command installs
    # the current directory (otherwise the source would not be used).
    needs_source = bool(re.search(r"(?:^|\s)(?:\.|install\s+\.)(?:\s|$)", command))
    setup = _source_setup(manifest) if needs_source else ""
    prepared_command = _pythonize(command)
    if kind == "pip" or re.search(r"\b(?:python3?|pip)\b", prepared_command):
        prepared_command = _python_bootstrap() + prepared_command
    return HarnessInstallPlan(
        kind="source" if needs_source else "command",
        command=setup + prepared_command,
        needs_source=needs_source,
        runtime_check=runtime_check,
        rationale="manifest install command",
    )


def exact_pypi_fallback(manifest: Mapping[str, Any]) -> Optional[HarnessInstallPlan]:
    """The last-resort trial-time install for a source-pinned harness.

    Only exact versions are used; a mutable ``latest`` install would make the
    measurement depend on when it ran. This is the existing no-git fallback,
    now shared with the derived-image planner so both paths agree.
    """
    pin = _pin(manifest)
    if str(pin.get("kind") or "") != "source-commit":
        return None
    family = harness_family(manifest)
    package = _PACKAGE_BY_FAMILY.get(family, "")
    version = str(pin.get("version") or "").strip()
    if not package or not _usable_version(version):
        return None
    extra = " mcp" if family == "mini-swe-agent" else ""
    return HarnessInstallPlan(
        kind="pypi",
        command=_pypi_install_command(package, version, extra=extra.strip(), family=family),
        package=package,
        version=version,
        runtime_check=(
            f"command -v {shlex.quote(_BINARY_BY_FAMILY[family])}"
            if family in _BINARY_BY_FAMILY
            else ""
        ),
        rationale="exact PyPI fallback because the image has no git",
    )


def harness_image_identity(
    *,
    base_image_id: str,
    manifest: Mapping[str, Any],
    content_hash: str,
    install: HarnessInstallPlan,
    base_user: str = "",
    overlay_digest: str = "",
) -> dict[str, Any]:
    identity = {
        "schema": IMAGE_SCHEMA,
        "base_image_id": base_image_id,
        "harness_name": str(manifest.get("name") or ""),
        "harness_version": str(manifest.get("version") or ""),
        "harness_content_hash": content_hash or sha256_json(dict(manifest)),
        "install": install.to_dict(),
        "install_command": install.command,
    }
    # A non-root base adds a restore instruction to the Dockerfile, so it must
    # also change the tag; a root base renders exactly the pre-fix text.
    identity.update(_user_identity(base_user))
    # §1.5: the overlay is the install layer, so two overlays never share a
    # cached image. The key is additive: without an overlay the payload is
    # byte-identical to the pre-overlay identity, which is E2b's Leg A baseline.
    overlay_digest = str(overlay_digest or "").strip()
    if overlay_digest:
        identity["overlay_digest"] = overlay_digest
    return identity


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_.-]+", "-", text.lower()).strip("-.")
    return cleaned[:32] or "harness"


def harness_image_tag(
    *,
    base_image_id: str,
    manifest: Mapping[str, Any],
    content_hash: str,
    install: HarnessInstallPlan,
    base_user: str = "",
    overlay_digest: str = "",
) -> str:
    identity = harness_image_identity(
        base_image_id=base_image_id,
        manifest=manifest,
        content_hash=content_hash,
        install=install,
        base_user=base_user,
        overlay_digest=overlay_digest,
    )
    digest = sha256_json(identity)[:16]
    return f"{HARNESS_IMAGE_PREFIX}-{_slug(str(manifest.get('name') or 'harness'))}-{digest}"


def render_harness_dockerfile(
    base_image: str,
    install: HarnessInstallPlan,
    base_user: str = "",
    overlay_runs: Sequence[str] | None = None,
) -> str:
    """The derived recipe: base image + the install layer + the exec-user restore.

    ``overlay_runs`` are the validated ``RUN`` payloads of ``overlay/Dockerfile``
    (§1.5). They take the *install slot*, not the whole recipe: ``FROM``,
    ``USER root``, the ``ENV PIP_…`` line, the source ``COPY``/``WORKDIR`` pair
    and the exec-user restore tail stay runtime-authored, so an overlay can
    neither drop the harness from the image nor escalate past the base image's
    user. The overlay's own ``FROM`` is not passed in — it is never re-emitted.

    ``None`` means the overlay carries no ``Dockerfile``, so the generated
    install ``RUN`` applies. An empty sequence means a ``Dockerfile`` is present
    and the install slot is *empty*: the overlay owns the layer and installs
    nothing, so the generated install ``RUN`` is not emitted — the recipe must
    stay a pure function of the overlay bytes.
    """
    lines = [
        f"FROM {base_image}",
        "USER root",
        "ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1",
    ]
    if install.needs_source:
        lines.extend(
            [
                "COPY harness /opt/benchy-harness",
                "WORKDIR /opt/benchy-harness",
            ]
        )
    if overlay_runs is not None:
        # The overlay *is* the install layer; its runtime check (if any) is the
        # overlay author's, and the generated install command is not emitted.
        # An empty list is a present-but-zero-RUN Dockerfile: the slot stays
        # empty rather than falling back to the manifest's install.
        runs = [str(run).strip() for run in overlay_runs if str(run).strip()]
        lines.extend(f"RUN {run}" for run in runs)
    else:
        run = install.command
        if install.runtime_check:
            run += f" && {install.runtime_check}"
        if "\n" in run or "\r" in run:
            raise HarnessImageError(
                "the harness install command contains a newline; docker parses each "
                "Dockerfile line as an instruction, so the RUN payload must be a "
                "single line. Encode embedded payloads (see _pypi_install_command) "
                "instead of emitting raw newlines."
            )
        lines.append(f"RUN {run}")
    # Give the container back to the task image's exec user: the harness layer
    # adds tooling, it must never escalate the agent to root.
    lines.extend(_user_restore_lines(base_user))
    return "\n".join(lines) + "\n"


OVERLAY_DIR = "/opt/benchy-overlay"


def _overlay_block(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """The frozen ``metadata.overlay`` block, or ``{}`` when there is none."""
    return dict(_manifest_metadata(manifest).get("overlay") or {})


def _materialise_overlay_build_root(
    store: Any, overlay: Mapping[str, Any], destination: Path
) -> Path:
    """Re-materialise the frozen overlay from its stored tar (§1.5).

    The probe workdir is never consulted: a frozen manifest can arrive on any
    machine, so the bytes come from the content-addressed artifact and the
    tree is verified against the manifest digest before it is used.
    """
    from benchy.onboarding.overlay import OverlayIntegrityError, materialise_overlay

    if store is None:
        raise HarnessImageError(
            "the manifest declares an overlay but no artifact store is available; "
            "refusing to build an image that silently drops the overlay install layer"
        )
    try:
        return materialise_overlay(
            store,
            str(overlay.get("artifact_sha256") or ""),
            str(overlay.get("digest") or ""),
            destination,
        )
    except OverlayIntegrityError as exc:
        raise HarnessImageError(
            f"the stored overlay does not match the manifest digest: {exc}",
            detail=str(exc),
        ) from exc
    except Exception as exc:  # noqa: BLE001 - a missing/corrupt blob is infra
        raise HarnessImageError(
            f"cannot materialise the stored overlay: {exc}", detail=str(exc)
        ) from exc


def _overlay_run_payloads(
    overlay_root: Path, base_image: str
) -> list[str] | None:
    """Validated ``RUN`` payloads of the overlay Dockerfile (§1.2, §1.5).

    ``None`` = no ``Dockerfile`` (generated install applies); ``[]`` = a
    ``Dockerfile`` is present with no ``RUN``, so the install slot is empty.

    A tree that fails the rules is a hard error carrying the §1.2 code: the
    build never falls back to the generated install layer for an overlay the
    runtime refused, because that would run a recipe the manifest does not
    describe.
    """
    from benchy.onboarding.overlay import OverlayPolicyError, overlay_run_instructions

    try:
        return overlay_run_instructions(overlay_root, base_image)
    except OverlayPolicyError as exc:
        raise HarnessImageError(
            f"the overlay was refused by §1.2 ({exc.code}): {exc.message}",
            base_image=base_image,
            detail=exc.code,
        ) from exc


def prepare_harness_image(
    *,
    base_image: str,
    manifest: Mapping[str, Any],
    content_hash: str,
    source_path: str | Path | None,
    source_subdir: str = ".",
    image_id: Callable[[str], Optional[str]],
    image_user: Callable[[str], Optional[str]],
    image_exists: Callable[[str], bool],
    build: Callable[[HarnessImagePlan, Path], None],
    lock_for: Optional[Callable[[str], Any]] = None,
    overlay_store: Any = None,
) -> PreparedHarnessImage:
    """Return a derived harness image, building it once per cache key.

    ``image_id``/``image_user``/``image_exists``/``build`` are injected so the
    cache contract is testable without Docker. The exec user of the base image
    is part of the derived Dockerfile and tag, so a non-root task image keeps
    its privilege boundary through the harness layer. ``build`` receives the
    plan and a prepared build context directory.

    When ``manifest.metadata.overlay`` exists, its Dockerfile's ``RUN`` payloads
    take the generated install slot (§1.5) and the digest enters the cache
    identity. ``overlay_store`` (an ``ArtifactStore``-shaped object with
    ``get_bytes``) re-materialises the frozen overlay from its stored tar, so
    the build never trusts a live workdir.
    """
    if not str(base_image or "").strip():
        raise HarnessImageError("the task does not declare a base image for the harness")
    try:
        base_id = str(image_id(base_image) or "").strip()
    except Exception as exc:  # noqa: BLE001 - image inspection is the infra seam
        raise HarnessImageError(
            f"cannot inspect benchmark base image {base_image!r}: {exc}. "
            "Pre-pull/build the task image (or re-register the benchmark) so the "
            "harness image can be derived from it.",
            base_image=base_image,
            detail=str(exc),
        ) from exc
    if not base_id:
        raise HarnessImageError(
            f"benchmark base image {base_image!r} is not available locally, so the "
            "harness cannot be derived from it. Build/pull the task image (or "
            "re-register the benchmark) before starting the run; the harness is "
            "never silently skipped.",
            base_image=base_image,
        )

    # Read the declared exec user before any tag is computed: it is part of the
    # derived Dockerfile, so it is part of the cache identity too.
    exec_user = _read_exec_user(image_user, str(base_image))
    effective_user = exec_user or "root"

    source_available = bool(source_path is not None and str(source_path).strip())

    try:
        install = plan_harness_install(manifest, source_available=source_available)
    except HarnessImageError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HarnessImageError(
            f"cannot plan the harness install for {manifest.get('name')!r}: {exc}",
            base_image=base_image,
            detail=str(exc),
        ) from exc

    if install is None:
        return PreparedHarnessImage(
            tag=str(base_image),
            base_image=str(base_image),
            base_image_id=base_id,
            preinstalled=False,
            cache_hit=True,
            install={},
            exec_user=effective_user,
        )

    overlay = _overlay_block(manifest)
    overlay_digest = str(overlay.get("digest") or "").strip()

    tag = harness_image_tag(
        base_image_id=base_id,
        manifest=manifest,
        content_hash=content_hash,
        install=install,
        base_user=exec_user,
        overlay_digest=overlay_digest,
    )
    identity = harness_image_identity(
        base_image_id=base_id,
        manifest=manifest,
        content_hash=content_hash,
        install=install,
        base_user=exec_user,
        overlay_digest=overlay_digest,
    )

    def _exists() -> bool:
        try:
            return bool(image_exists(tag))
        except Exception:  # noqa: BLE001 - an inspect failure means "not cached"
            return False

    if _exists():
        return PreparedHarnessImage(
            tag=tag,
            base_image=str(base_image),
            base_image_id=base_id,
            preinstalled=True,
            cache_hit=True,
            install=install.to_dict(),
            exec_user=effective_user,
        )

    def _build_locked() -> PreparedHarnessImage:
        if _exists():
            return PreparedHarnessImage(
                tag=tag,
                base_image=str(base_image),
                base_image_id=base_id,
                preinstalled=True,
                cache_hit=True,
                install=install.to_dict(),
                exec_user=effective_user,
            )
        if install.needs_source and not source_available:
            raise HarnessImageError(
                f"harness {manifest.get('name')!r} needs its source tree to build "
                "the runtime image, but no source checkout is available",
                base_image=str(base_image),
                tag=tag,
            )
        import tempfile

        with tempfile.TemporaryDirectory(
            prefix="benchy-harness-build-"
        ) as tmp, tempfile.TemporaryDirectory(prefix="benchy-overlay-") as overlay_tmp:
            context = Path(tmp)
            overlay_root: Path | None = None
            # None = no overlay Dockerfile (generated install applies); [] = a
            # Dockerfile is present with no RUN, so the install slot is empty.
            overlay_runs: list[str] | None = None
            if overlay_digest:
                overlay_root = _materialise_overlay_build_root(
                    overlay_store, overlay, Path(overlay_tmp)
                )
                overlay_runs = _overlay_run_payloads(overlay_root, str(base_image))
            plan = HarnessImagePlan(
                tag=tag,
                base_image=str(base_image),
                base_image_id=base_id,
                harness_name=str(manifest.get("name") or ""),
                harness_version=str(manifest.get("version") or ""),
                harness_content_hash=content_hash,
                install=install,
                dockerfile=render_harness_dockerfile(
                    str(base_image), install, base_user=exec_user, overlay_runs=overlay_runs
                ),
                cache_key=sha256_json(identity),
            )
            (context / "Dockerfile").write_text(plan.dockerfile, encoding="utf-8")
            if plan.install.needs_source:
                write_harness(Path(str(source_path)), context / "harness", source_subdir)
            if overlay_root is not None:
                # §1.5: overlay/context/** -> context/overlay/**. Under rule 12
                # nothing here is COPY-able yet; the layout exists for a v2 that
                # permits a destination-restricted COPY.
                source_context = overlay_root / "context"
                if source_context.is_dir():
                    shutil.copytree(source_context, context / "context" / "overlay")
            try:
                build(plan, context)
            except HarnessImageError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise HarnessImageError(
                    f"harness image build failed for {plan.tag} from {base_image!r}: "
                    f"{exc}. The base image must contain a usable Python toolchain "
                    "for this harness. Rebuild the task image or pin a harness "
                    "release that installs from a wheel; the trial will not run "
                    "without its harness.",
                    base_image=str(base_image),
                    tag=plan.tag,
                    detail=str(exc),
                ) from exc
        if not _exists():
            raise HarnessImageError(
                f"harness image build finished but {plan.tag} is not present; "
                "the build was not recorded and the trial cannot run without its harness",
                base_image=str(base_image),
                tag=plan.tag,
            )
        return PreparedHarnessImage(
            tag=tag,
            base_image=str(base_image),
            base_image_id=base_id,
            preinstalled=True,
            cache_hit=False,
            install=install.to_dict(),
            exec_user=effective_user,
        )

    if lock_for is None:
        return _build_locked()
    with lock_for(tag):
        return _build_locked()


# -- git-capable execution images (patch mode) ------------------------------
#
# A patch-mode trial collects the agent's work as a git diff and re-applies it
# in a fresh verifier sandbox. Both steps need `git` *inside* the container, so
# a benchmark base image without it (python:*-slim, most minimal distros) turns
# a finished model call into an INFRA_SANDBOX exclusion after the fact. The
# derived image below adds git once per base image, content-addressed, and is
# disclosed on the group so the effective image is auditable.

GIT_IMAGE_PREFIX = "benchy-git"
GIT_IMAGE_SCHEMA = 1

# One idempotent shell snippet so the image tag is a function of the exact
# command that produced it. `command -v git` keeps an image that already ships
# git a no-op layer; a missing package manager exits non-zero so the build
# fails loudly instead of handing back an image that cannot collect a patch.
GIT_BOOTSTRAP_COMMAND = (
    "if command -v git >/dev/null 2>&1; then echo 'benchy: git already present'; "
    "elif command -v apt-get >/dev/null 2>&1; then "
    "apt-get update -qq && DEBIAN_FRONTEND=noninteractive "
    "apt-get install -y -qq --no-install-recommends git && rm -rf /var/lib/apt/lists/*; "
    "elif command -v apk >/dev/null 2>&1; then apk add --no-cache git; "
    "elif command -v dnf >/dev/null 2>&1; then dnf install -y git; "
    "elif command -v yum >/dev/null 2>&1; then yum install -y git; "
    "elif command -v microdnf >/dev/null 2>&1; then microdnf install -y git; "
    "else echo 'benchy: no package manager found to install git' >&2; exit 42; fi; "
    "git --version >/dev/null"
)


@dataclass(frozen=True)
class PreparedGitImage:
    tag: str
    base_image: str
    base_image_id: str
    cache_hit: bool
    exec_user: str = "root"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tag": self.tag,
            "base_image": self.base_image,
            "base_image_id": self.base_image_id,
            "cache_hit": self.cache_hit,
            "provides": ["git"],
            # Effective Config.User of the derived image: the task image's user,
            # restored after the root-only bootstrap.
            "exec_user": self.exec_user,
        }


def git_image_identity(*, base_image_id: str, base_user: str = "") -> dict[str, Any]:
    identity = {
        "schema": GIT_IMAGE_SCHEMA,
        "base_image_id": base_image_id,
        "bootstrap": GIT_BOOTSTRAP_COMMAND,
    }
    # Only a non-root base adds a USER restore line, so only that case changes
    # the tag; root-based images keep their pre-fix image and cache entry.
    identity.update(_user_identity(base_user))
    return identity


def git_image_tag(*, base_image_id: str, base_user: str = "") -> str:
    digest = sha256_json(
        git_image_identity(base_image_id=base_image_id, base_user=base_user)
    )[:16]
    return f"{GIT_IMAGE_PREFIX}-{digest}"


def render_git_dockerfile(base_image: str, base_user: str = "") -> str:
    lines = [
        f"FROM {base_image}",
        "USER root",
        f"RUN {GIT_BOOTSTRAP_COMMAND}",
    ]
    # Adding git must not change who the container runs as: restore the base
    # image's exec user after the root-only bootstrap.
    lines.extend(_user_restore_lines(base_user))
    return "\n".join(lines) + "\n"


def prepare_git_image(
    *,
    base_image: str,
    image_id: Callable[[str], Optional[str]],
    image_user: Callable[[str], Optional[str]],
    image_exists: Callable[[str], bool],
    build: Callable[..., None],
    lock_for: Optional[Callable[[str], Any]] = None,
) -> PreparedGitImage:
    """Return a git-capable image derived from ``base_image``.

    ``build(tag, dockerfile)`` is injected so the cache contract is testable
    without a Docker daemon. A base image that is absent locally, a base image
    whose exec user cannot be read, or a build that fails raises
    :class:`HarnessImageError` — patch mode must never run against an image
    that cannot collect evidence or that silently escalated to root.
    """
    base = str(base_image or "").strip()
    if not base:
        raise HarnessImageError(
            "patch mode needs git inside the trial image, but the group declares no base image"
        )
    try:
        base_id = str(image_id(base) or "").strip()
    except Exception as exc:  # noqa: BLE001 - image inspection is the infra seam
        raise HarnessImageError(
            f"cannot inspect {base!r} to add git for patch collection: {exc}",
            base_image=base,
            detail=str(exc),
        ) from exc
    if not base_id:
        raise HarnessImageError(
            f"task image {base!r} is not available locally, so git cannot be added to it. "
            "Build/pull the task image before running a patch-mode trial.",
            base_image=base,
        )

    # Read the exec user before the tag: it is part of the rendered Dockerfile,
    # so it must be part of the cache identity too.
    exec_user = _read_exec_user(image_user, base)
    effective_user = exec_user or "root"

    tag = git_image_tag(base_image_id=base_id, base_user=exec_user)

    def _cached() -> PreparedGitImage:
        return PreparedGitImage(
            tag=tag,
            base_image=base,
            base_image_id=base_id,
            cache_hit=True,
            exec_user=effective_user,
        )

    try:
        if image_exists(tag):
            return _cached()
    except Exception:  # noqa: BLE001 - an inspect failure means "not cached"
        pass

    def _build_locked() -> PreparedGitImage:
        try:
            if image_exists(tag):
                return _cached()
        except Exception:  # noqa: BLE001
            pass
        try:
            build(tag, render_git_dockerfile(base, base_user=exec_user))
        except HarnessImageError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HarnessImageError(
                f"could not build a git-capable image from {base!r} for patch "
                f"collection: {exc}",
                base_image=base,
                tag=tag,
                detail=str(exc),
            ) from exc
        try:
            present = bool(image_exists(tag))
        except Exception:  # noqa: BLE001
            present = False
        if not present:
            raise HarnessImageError(
                f"git-capable image build finished but {tag} is not present; "
                "patch mode cannot collect or apply a patch without git",
                base_image=base,
                tag=tag,
            )
        return PreparedGitImage(
            tag=tag,
            base_image=base,
            base_image_id=base_id,
            cache_hit=False,
            exec_user=effective_user,
        )

    if lock_for is None:
        return _build_locked()
    with lock_for(tag):
        return _build_locked()


# -- real Docker adapters (not used by the pure unit tests) -----------------


def _docker(*args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def docker_image_id(image: str) -> Optional[str]:
    """Content identity of a local image, or ``None`` when it is absent."""
    try:
        proc = _docker("image", "inspect", "--format", "{{.Id}}", image, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def docker_image_user(image: str) -> Optional[str]:
    """Declared ``Config.User`` of a local image (``""`` means root).

    Returns ``None`` only when the image cannot be inspected. Callers fail
    loudly on ``None`` rather than assuming root: a wrong assumption here is
    exactly the privilege escalation this seam exists to prevent.
    """
    try:
        proc = _docker(
            "image", "inspect", "--format", "{{.Config.User}}", image, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def docker_image_exists(tag: str) -> bool:
    if not tag:
        return False
    try:
        return _docker("image", "inspect", tag, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def build_docker_derived_image(
    tag: str,
    dockerfile: str,
    *,
    timeout_s: int = DEFAULT_HARNESS_BUILD_TIMEOUT_S,
) -> None:
    """Build a self-contained derived image (no extra build context files).

    Used for the git-capable layer that patch-mode groups need. The Dockerfile
    is written into a temporary context so the build is reproducible from the
    string alone (its content is part of the image tag).
    """
    import tempfile

    with tempfile.TemporaryDirectory(prefix="benchy-derived-build-") as tmp:
        context = Path(tmp)
        (context / "Dockerfile").write_text(dockerfile, encoding="utf-8")
        proc = _docker(
            "build",
            "-t",
            tag,
            "--label",
            "benchy.managed=true",
            "--label",
            "benchy.derived-image=true",
            "-f",
            str(context / "Dockerfile"),
            str(context),
            timeout=timeout_s,
        )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-4000:]
        raise HarnessImageError(
            f"docker build failed for {tag}: {detail}", tag=tag, detail=detail
        )


def build_docker_harness_image(
    plan: HarnessImagePlan,
    context: Path,
    *,
    timeout_s: int = DEFAULT_HARNESS_BUILD_TIMEOUT_S,
) -> None:
    """Build a derived harness image from a prepared context."""
    proc = _docker(
        "build",
        "-t",
        plan.tag,
        "--label",
        "benchy.managed=true",
        "--label",
        "benchy.harness-image=true",
        "-f",
        str(context / "Dockerfile"),
        str(context),
        timeout=timeout_s,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-4000:]
        raise HarnessImageError(
            f"docker build failed for {plan.tag}: {detail}",
            base_image=plan.base_image,
            tag=plan.tag,
            detail=detail,
        )
