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

The image tag is content-addressed, so a present image is a cache hit and a
missing one is built once (serialised per tag). The executor then uses that
image for the agent group and skips the trial-time install.

The helpers in this module are pure/injectable so the cache and tag behaviour
can be tested without a Docker daemon. :class:`HarnessImageError` is the loud,
actionable failure path for an unavailable base image or a failed build.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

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

    def to_dict(self) -> dict[str, Any]:
        return {
            "tag": self.tag,
            "base_image": self.base_image,
            "base_image_id": self.base_image_id,
            "preinstalled": self.preinstalled,
            "cache_hit": self.cache_hit,
            "install": dict(self.install),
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
    writer = (
        '"$PY" -c \'import pathlib,sys; site=sys.argv[1]; '
        'path=pathlib.Path("/usr/local/libexec/benchy-harness"); '
        'path.write_text(sys.argv[2].replace("{site}", repr(site))); '
        'path.chmod(0o755)\' "$SITE" ' + shlex.quote(launcher_src)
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
) -> dict[str, Any]:
    return {
        "schema": IMAGE_SCHEMA,
        "base_image_id": base_image_id,
        "harness_name": str(manifest.get("name") or ""),
        "harness_version": str(manifest.get("version") or ""),
        "harness_content_hash": content_hash or sha256_json(dict(manifest)),
        "install": install.to_dict(),
        "install_command": install.command,
    }


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_.-]+", "-", text.lower()).strip("-.")
    return cleaned[:32] or "harness"


def harness_image_tag(
    *,
    base_image_id: str,
    manifest: Mapping[str, Any],
    content_hash: str,
    install: HarnessInstallPlan,
) -> str:
    identity = harness_image_identity(
        base_image_id=base_image_id,
        manifest=manifest,
        content_hash=content_hash,
        install=install,
    )
    digest = sha256_json(identity)[:16]
    return f"{HARNESS_IMAGE_PREFIX}-{_slug(str(manifest.get('name') or 'harness'))}-{digest}"


def render_harness_dockerfile(base_image: str, install: HarnessInstallPlan) -> str:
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
    run = install.command
    if install.runtime_check:
        run += f" && {install.runtime_check}"
    lines.append(f"RUN {run}")
    return "\n".join(lines) + "\n"


def prepare_harness_image(
    *,
    base_image: str,
    manifest: Mapping[str, Any],
    content_hash: str,
    source_path: str | Path | None,
    source_subdir: str = ".",
    image_id: Callable[[str], Optional[str]],
    image_exists: Callable[[str], bool],
    build: Callable[[HarnessImagePlan, Path], None],
    lock_for: Optional[Callable[[str], Any]] = None,
) -> PreparedHarnessImage:
    """Return a derived harness image, building it once per cache key.

    ``image_id``/``image_exists``/``build`` are injected so the cache contract
    is testable without Docker. ``build`` receives the plan and a prepared
    build context directory.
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
        )

    tag = harness_image_tag(
        base_image_id=base_id,
        manifest=manifest,
        content_hash=content_hash,
        install=install,
    )
    identity = harness_image_identity(
        base_image_id=base_id,
        manifest=manifest,
        content_hash=content_hash,
        install=install,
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
            )
        plan = HarnessImagePlan(
            tag=tag,
            base_image=str(base_image),
            base_image_id=base_id,
            harness_name=str(manifest.get("name") or ""),
            harness_version=str(manifest.get("version") or ""),
            harness_content_hash=content_hash,
            install=install,
            dockerfile=render_harness_dockerfile(str(base_image), install),
            cache_key=sha256_json(identity),
        )
        if install.needs_source and not source_available:
            raise HarnessImageError(
                f"harness {manifest.get('name')!r} needs its source tree to build "
                "the runtime image, but no source checkout is available",
                base_image=str(base_image),
                tag=tag,
            )
        import tempfile

        with tempfile.TemporaryDirectory(prefix="benchy-harness-build-") as tmp:
            context = Path(tmp)
            (context / "Dockerfile").write_text(plan.dockerfile, encoding="utf-8")
            if plan.install.needs_source:
                write_harness(Path(str(source_path)), context / "harness", source_subdir)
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
# Schema 2 restores the base image's declared ``USER`` after the root-only git
# install. The bump is required, not cosmetic: the tag is a cache key, so a
# schema-1 image (which silently ran as root) would otherwise be reused.
GIT_IMAGE_SCHEMA = 2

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
    # Effective ``USER`` of the derived image (``""`` means the runtime
    # default, i.e. root). Disclosed so a report can show the sandbox user.
    user: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tag": self.tag,
            "base_image": self.base_image,
            "base_image_id": self.base_image_id,
            "cache_hit": self.cache_hit,
            "user": self.user,
            "provides": ["git"],
        }


def git_image_identity(*, base_image_id: str) -> dict[str, Any]:
    return {
        "schema": GIT_IMAGE_SCHEMA,
        "base_image_id": base_image_id,
        "bootstrap": GIT_BOOTSTRAP_COMMAND,
    }


def git_image_tag(*, base_image_id: str) -> str:
    digest = sha256_json(git_image_identity(base_image_id=base_image_id))[:16]
    return f"{GIT_IMAGE_PREFIX}-{digest}"


def render_git_dockerfile(base_image: str, *, user: str = "") -> str:
    """Dockerfile for the git layer.

    The install runs as root because package managers require it, but the
    sandbox must keep running as the user the base image declared: the derived
    image is what ``docker run`` starts (``--user`` is unset by default), so
    dropping ``USER`` would silently escalate every patch-mode trial to root.
    ``user`` is the base image's ``Config.User``; ``""`` means the image
    already defaults to root and no restore line is needed.
    """
    lines = [
        f"FROM {base_image}",
        "USER root",
        f"RUN {GIT_BOOTSTRAP_COMMAND}",
    ]
    restore = str(user or "").strip()
    if restore:
        lines.append(f"USER {restore}")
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
    without a Docker daemon. A base image that is absent locally, a build that
    fails, or an unreadable ``Config.User`` raises :class:`HarnessImageError` —
    patch mode must never run against an image that cannot collect evidence,
    nor against one that escalated the declared sandbox user to root.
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
    try:
        base_user = image_user(base)
    except Exception as exc:  # noqa: BLE001
        raise HarnessImageError(
            f"cannot read the declared user of {base!r}, so the git layer cannot "
            f"preserve it: {exc}",
            base_image=base,
            detail=str(exc),
        ) from exc
    if base_user is None:
        raise HarnessImageError(
            f"cannot read the declared user of {base!r}, so the git layer cannot "
            "preserve it; refusing to derive an image that would run as root",
            base_image=base,
        )
    effective_user = str(base_user).strip()

    tag = git_image_tag(base_image_id=base_id)

    def _cached() -> PreparedGitImage:
        return PreparedGitImage(
            tag=tag,
            base_image=base,
            base_image_id=base_id,
            cache_hit=True,
            user=effective_user,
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
            build(tag, render_git_dockerfile(base, user=effective_user))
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
            user=effective_user,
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
    """Declared ``Config.User`` of a local image.

    Returns ``""`` when the image declares no user (Docker then runs as root)
    and ``None`` only when the image cannot be inspected, so callers can tell
    "runs as root by default" from "unknown user" instead of assuming either.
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
