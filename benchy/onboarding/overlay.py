"""The overlay write channel.

Frozen contract: ``ops/specs/E2-additive-authority.md`` §1.1-§1.3. An overlay is a
build-context/launch layer, never a patch to the harness tree: writes are confined
to ``Dockerfile``, ``context/**`` and ``runtime/**`` under ``overlay_root``, every
refusal carries a §1.2 machine-readable code, and the digest is runtime-derived
(``hash_tree``) so it becomes part of the manifest identity.
"""

from __future__ import annotations

import io
import os
import re
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, NoReturn

from benchy.hashing import hash_tree, sha256_bytes

SCHEMA_VERSION = 1
MAX_FILE_BYTES = 200 * 1024
MAX_TREE_BYTES = 1024 * 1024
MAX_FILES = 32
MAX_DEPTH = 4
MAX_WRITES = 24  # §3.1: overlay writes across all repair attempts

DOCKERFILE = "Dockerfile"
ZONE_DIRS = ("context", "runtime")
EXCLUDED_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv"})
DENIED_DESTINATIONS = ("/opt/benchy-harness", "/workspace", "/tests")

# Rule 5: the secret-name patterns already used for bundle/workspace scanning.
_SECRET_NAME_PATTERNS = tuple(
    re.compile(p)
    for p in (
        r"secret", r"credential", r"^id_rsa", r"^\.env", r"\.env$", r"\.pem$",
        r"\.key$", r"^\.npmrc$", r"^\.pypirc$", r"^\.netrc$",
    )
)


class OverlayPolicyError(RuntimeError):
    """A §1.2 refusal. ``code`` is the machine-readable contract value."""

    def __init__(self, code: str, message: str, *, path: str = "") -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.path = code, message, path


class OverlayIntegrityError(RuntimeError):
    """A materialised tree no longer matches the digest it was frozen with."""


def _refuse(code: str, message: str, path: str = "") -> NoReturn:
    raise OverlayPolicyError(code, message, path=path)


def overlay_files(root: str | os.PathLike[str]) -> list[Path]:
    root_path = Path(root)
    if not root_path.exists():
        return []
    return sorted(p for p in root_path.rglob("*") if p.is_file() and not p.is_symlink())


def resolve_overlay_path(root: str | os.PathLike[str], path: str) -> Path:
    """Resolve an overlay-relative write target, or refuse with a §1.2 code."""
    root_path = Path(root).resolve()
    raw = str(path or "")
    if not raw.strip():
        _refuse("overlay.absolute", "an overlay write needs a path", raw)
    if Path(raw).is_absolute():
        _refuse("overlay.absolute", "overlay paths are relative to overlay_root", raw)
    parts = tuple(p for p in PurePosixPath(raw.replace("\\", "/")).parts if p not in ("", "."))
    if not parts:
        _refuse("overlay.absolute", "empty overlay path", raw)
    if parts[0] == "..":
        _refuse("overlay.absolute", "a path may not start with '..'", raw)
    for index in range(len(parts)):
        if root_path.joinpath(*parts[: index + 1]).is_symlink():
            _refuse("overlay.symlink", "the overlay never follows or writes symlinks", raw)
    candidate = root_path.joinpath(*parts).resolve()
    if candidate != root_path and not candidate.is_relative_to(root_path):
        _refuse("overlay.escape", "path resolves outside overlay_root", raw)
    for part in parts[:-1]:
        if part in EXCLUDED_DIRS:
            _refuse("overlay.excluded_dir", f"'{part}' is excluded from the overlay", raw)
    if not ((len(parts) == 1 and parts[0] == DOCKERFILE) or (len(parts) >= 2 and parts[0] in ZONE_DIRS)):
        _refuse("overlay.zone", "writes are confined to Dockerfile, context/** and runtime/**", raw)
    if len(parts) > MAX_DEPTH:
        _refuse("overlay.too_large", f"path depth exceeds {MAX_DEPTH}", raw)
    if any(pattern.search(parts[-1]) for pattern in _SECRET_NAME_PATTERNS):
        _refuse("overlay.secret_path", "secret-bearing file names are refused", raw)
    return candidate


def _content_bytes(content: str | bytes, path: str) -> bytes:
    if isinstance(content, (bytes, bytearray)):
        data = bytes(content)
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            _refuse("overlay.binary", "v1 overlays are UTF-8 text only", path)
    elif isinstance(content, str):
        try:
            data = content.encode("utf-8")
        except UnicodeEncodeError:
            _refuse("overlay.binary", "v1 overlays are UTF-8 text only", path)
    else:
        _refuse("overlay.binary", "content must be text", path)
    if b"\x00" in data:
        _refuse("overlay.binary", "NUL bytes are refused", path)
    return data


def _check_tree_budget(root: Path, target: Path, extra_bytes: int, path: str) -> None:
    others = [item for item in overlay_files(root) if item != target]
    if len(others) + 1 > MAX_FILES:
        _refuse("overlay.too_large", f"the overlay is limited to {MAX_FILES} files", path)
    if sum(item.stat().st_size for item in others) + extra_bytes > MAX_TREE_BYTES:
        _refuse("overlay.too_large", "the overlay tree is limited to 1 MiB", path)


def _check_dockerfile(text: str, base_image: str, path: str) -> None:
    instructions = [
        line for line in (raw.strip() for raw in text.splitlines()) if line and not line.startswith("#")
    ]
    match = re.match(
        r"^FROM\s+(\S+)(?:\s+AS\s+\S+)?$", instructions[0] if instructions else "", re.IGNORECASE
    )
    if not base_image or not match or match.group(1) != base_image:
        _refuse(
            "overlay.base_image_mismatch",
            f"the first instruction must be 'FROM {base_image or '<manifest base image>'}'",
            path,
        )
    for instruction in instructions:
        keyword, _, rest = instruction.partition(" ")
        if keyword.upper() not in {"COPY", "ADD"}:
            continue
        rest = rest.strip()
        if rest.startswith("["):
            tokens = [token.strip().strip('"') for token in rest.strip("[]").split(",")]
        else:
            tokens = [token for token in rest.split() if not token.startswith("--")]
        destination = tokens[-1].strip("\"'") if tokens else ""
        for denied in DENIED_DESTINATIONS:
            if destination == denied or destination.startswith(denied + "/"):
                _refuse("overlay.dockerfile_destination_denied", f"COPY/ADD may not write under {denied}", path)


def write_overlay_file(
    root: str | os.PathLike[str],
    path: str,
    content: str | bytes,
    *,
    base_image: str,
    writes_used: int = 0,
) -> dict[str, Any]:
    """Write one overlay file after every §1.2 rule passes."""
    if writes_used >= MAX_WRITES:
        _refuse("overlay.budget_exhausted", f"the budget allows {MAX_WRITES} writes", str(path))
    root_path = Path(root)
    target = resolve_overlay_path(root_path, path)
    data = _content_bytes(content, str(path))
    if len(data) > MAX_FILE_BYTES:
        _refuse("overlay.too_large", "a single overlay file is limited to 200 KiB", str(path))
    _check_tree_budget(root_path, target, len(data), str(path))
    relative = target.relative_to(root_path.resolve()).as_posix()
    if relative == DOCKERFILE:
        _check_dockerfile(data.decode("utf-8"), base_image, str(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / f".{target.name}.overlay-tmp"
    temporary.write_bytes(data)
    os.replace(temporary, target)
    return {
        "path": relative,
        "sha256": sha256_bytes(data),
        "bytes": len(data),
        "overlay_digest": overlay_digest(root_path),
    }


def overlay_digest(root: str | os.PathLike[str]) -> str:
    """``hash_tree`` of the overlay, or "" when it holds no files."""
    return hash_tree(root) if overlay_files(root) else ""


def validate_overlay(root: str | os.PathLike[str], base_image: str) -> list[str]:
    """Return the sorted §1.2 refusal codes for an existing tree ([] = valid)."""
    root_path = Path(root)
    codes: set[str] = set()
    files = overlay_files(root_path)
    for item in files:
        relative = item.relative_to(root_path).as_posix()
        try:
            resolve_overlay_path(root_path, relative)
            data = item.read_bytes()
            if len(data) > MAX_FILE_BYTES:
                _refuse("overlay.too_large", "file too large", relative)
            if b"\x00" in data:
                _refuse("overlay.binary", "NUL bytes are refused", relative)
            data.decode("utf-8")
            if relative == DOCKERFILE:
                _check_dockerfile(data.decode("utf-8"), base_image, relative)
        except (OverlayPolicyError, UnicodeDecodeError) as exc:
            codes.add(getattr(exc, "code", "overlay.binary"))
    if any(item.is_symlink() for item in root_path.rglob("*")):
        codes.add("overlay.symlink")
    if len(files) > MAX_FILES or sum(item.stat().st_size for item in files) > MAX_TREE_BYTES:
        codes.add("overlay.too_large")
    return sorted(codes)


def overlay_artifact_bytes(root: str | os.PathLike[str]) -> bytes:
    """Deterministic tar of the overlay tree (sorted names, zeroed metadata)."""
    root_path = Path(root)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for item in overlay_files(root_path):
            data = item.read_bytes()
            info = tarfile.TarInfo(item.relative_to(root_path).as_posix())
            info.size, info.mtime, info.uid, info.gid = len(data), 0, 0, 0
            info.uname = info.gname = ""
            info.mode = 0o755 if item.stat().st_mode & 0o111 else 0o644
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def overlay_metadata(
    root: str | os.PathLike[str], *, base_image: str, rule_ids: Iterable[str] = ()
) -> dict[str, Any]:
    """The §1.3 ``metadata.overlay`` block, derived from the tree at call time."""
    root_path = Path(root)
    codes = validate_overlay(root_path, base_image)
    if codes:
        raise OverlayPolicyError(codes[0], "overlay tree violates §1.2: " + ", ".join(codes))
    files = overlay_files(root_path)
    return {
        "schema_version": SCHEMA_VERSION,
        "digest": hash_tree(root_path),
        "artifact_sha256": sha256_bytes(overlay_artifact_bytes(root_path)),
        "base_image": base_image,
        "file_count": len(files),
        "bytes": sum(item.stat().st_size for item in files),
        "rule_ids": sorted({str(rule) for rule in rule_ids if rule}),
    }


def store_overlay(store: Any, root: str | os.PathLike[str]) -> str:
    """Persist the overlay tar content-addressed; return its ``artifact_sha256``."""
    return store.put_bytes(
        overlay_artifact_bytes(root), f"overlay-{overlay_digest(root)[:12]}.tar", "application/x-tar"
    ).sha256


def materialise_overlay(
    store: Any, artifact_sha256: str, digest: str, destination: str | os.PathLike[str]
) -> Path:
    """Unpack a stored overlay and verify ``hash_tree == digest``."""
    if not digest or not artifact_sha256:
        raise OverlayIntegrityError("an overlay needs both a digest and an artifact sha256")
    target = Path(destination)
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(store.get_bytes(artifact_sha256)), mode="r:") as archive:
        try:
            archive.extractall(target, filter="data")
        except TypeError:  # pragma: no cover - Python < 3.12
            archive.extractall(target)
    actual = hash_tree(target)
    if actual != digest:
        raise OverlayIntegrityError(
            f"materialised overlay digest {actual} does not match the manifest digest {digest}"
        )
    return target
