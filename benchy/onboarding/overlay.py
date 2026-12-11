"""The overlay write channel.

Frozen contract: ``ops/specs/E2-additive-authority.md`` §1.1-§1.3. An overlay is a
build-context/launch layer, never a patch to the harness tree: writes are confined
to ``Dockerfile``, ``context/**`` and ``runtime/**`` under ``overlay_root``, every
refusal carries a §1.2 machine-readable code, and the digest is runtime-derived
(``hash_tree``) so it becomes part of the manifest identity.
"""

from __future__ import annotations

import io
import json
import os
import posixpath
import re
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn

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

# Rule 12: after the single FROM <base_image>, the only instruction an overlay
# may express is a RUN whose leading tokens are one of these package managers.
RUN_PREFIXES = (
    ("pip",),
    ("pip3",),
    ("python", "-m", "pip"),
    ("npm",),
    ("npx",),
    ("apt-get",),
    ("apk",),
    ("uv",),
    ("go",),
    ("cargo",),
    ("bundle",),
)

# Rule 12's payload rule (v1.3): after an allowlisted prefix the payload may not
# chain, redirect or expand, and a line continuation is refused outright. The set
# closes over the families ``ProbeTools.shell`` already refuses
# (``benchy/onboarding/agent.py``: ``>``, ``<``, ``|``, ``;``, ``&&``, ``||``,
# ``$(``, backtick, newline) and adds ``${`` and a bare ``&``, so the two
# channels agree instead of one being looser than the other.
RUN_METACHARACTERS = ("&", "|", ";", ">", "<", "`", "$", "\n")

# Rule 5: the secret-name patterns already used for bundle/workspace scanning —
# the probe's read guard (``agent.py``: .env*, .pem/.key/.p12/.pfx, id_rsa*) plus
# ``write_harness``'s ignore list (``base.py``: .aws, .ssh). Anchored to the whole
# name or the suffix, so ``.aws.bak`` and ``my.ssh.txt`` stay legal.
_SECRET_NAME_PATTERNS = tuple(
    re.compile(p)
    for p in (
        r"secret", r"credential", r"^id_rsa", r"^\.env", r"\.env$", r"\.pem$",
        r"\.key$", r"^\.npmrc$", r"^\.pypirc$", r"^\.netrc$",
        r"^\.aws$", r"^\.ssh$", r"\.p12$", r"\.pfx$",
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
    if candidate == root_path or not candidate.is_relative_to(root_path):
        _refuse("overlay.escape", "path resolves to overlay_root itself or outside it", raw)
    # §1.2 rules 3/4 are decided on the path the write lands on, never the raw
    # text: `context/../ok.txt` lands outside all three zones and `context/.git`
    # lands an excluded name in the tree, both of which the raw parts hide.
    relative_parts = candidate.relative_to(root_path).parts
    for part in relative_parts:
        if part in EXCLUDED_DIRS:
            _refuse("overlay.excluded_dir", f"'{part}' is excluded from the overlay", raw)
    if not (
        (len(relative_parts) == 1 and relative_parts[0] == DOCKERFILE)
        or (len(relative_parts) >= 2 and relative_parts[0] in ZONE_DIRS)
    ):
        _refuse("overlay.zone", "writes are confined to Dockerfile, context/** and runtime/**", raw)
    if len(relative_parts) > MAX_DEPTH:
        _refuse("overlay.too_large", f"path depth exceeds {MAX_DEPTH}", raw)
    if any(pattern.search(relative_parts[-1]) for pattern in _SECRET_NAME_PATTERNS):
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


def _check_destination_type(root: Path, target: Path, path: str) -> None:
    """Refuse a destination whose type makes the write impossible (§1.2 rule 4).

    A target that already exists as a directory, or a parent component that
    exists as anything but a directory, is not a legal file destination inside
    a zone. Both are refused with ``overlay.zone`` *before* a temp file is
    created, so a failed write cannot leave a ``.overlay-tmp`` in the tree.
    """
    root_path = Path(root).resolve()
    relative = target.relative_to(root_path).parts
    for index in range(1, len(relative)):
        ancestor = root_path.joinpath(*relative[:index])
        if ancestor.exists() and not ancestor.is_dir():
            _refuse(
                "overlay.zone",
                f"{ancestor.relative_to(root_path).as_posix()} is a file, not a directory",
                path,
            )
    if target.is_dir():
        _refuse(
            "overlay.zone",
            f"{target.relative_to(root_path).as_posix()} is a directory, not a file",
            path,
        )


def _dockerfile_instructions(text: str) -> list[str]:
    """Logical instructions: comments dropped, ``\\`` continuations joined."""
    return [instruction for instruction, _ in _dockerfile_instruction_scan(text)]


def _dockerfile_instruction_scan(text: str) -> list[tuple[str, bool]]:
    """Each logical instruction, plus whether a ``\\`` continuation joined it.

    Rule 12 step (a) refuses a continuation outright, and the joined form cannot
    see the trailing ``\\``, so the flag has to be captured here, where the
    splitter still sees the raw line. Join semantics are unchanged: this is the
    same pass ``_dockerfile_instructions`` has always done.
    """
    instructions: list[tuple[str, bool]] = []
    pending = ""
    continued = False
    for raw in text.splitlines():
        line = raw.strip()
        if not pending and (not line or line.startswith("#")):
            continue
        if line.endswith("\\"):
            pending += line[:-1].rstrip() + " "
            continued = True
            continue
        pending += line
        instruction = pending.strip()
        pending = ""
        if instruction and not instruction.startswith("#"):
            instructions.append((instruction, continued))
        continued = False
    if pending.strip():
        instructions.append((pending.strip(), continued))
    return instructions


def _copy_operands(rest: str) -> list[str]:
    """COPY/ADD operands: leading ``--flag`` tokens stripped, shell and JSON form."""
    tokens = rest.split()
    while tokens and tokens[0].startswith("--"):
        tokens.pop(0)
    tail = " ".join(tokens).strip()
    if tail.startswith("["):
        try:
            parsed = json.loads(tail)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
        return [item.strip().strip("\"'") for item in tail.strip("[]").split(",") if item.strip()]
    return tail.split()


def _resolve_destination(workdir: str, destination: str) -> str:
    """Resolve a COPY/ADD destination the way the builder does (§1.2 rule 11)."""
    destination = destination.strip().strip("\"'")
    if not destination:
        return ""
    if destination.startswith("/"):
        resolved = posixpath.normpath(destination)
    else:
        resolved = posixpath.normpath(posixpath.join(workdir or "/", destination))
    # POSIX keeps a leading '//' intact; Docker does not give it a meaning.
    if resolved.startswith("/"):
        resolved = posixpath.normpath("/" + resolved.lstrip("/") or "/")
    return resolved


def _denied_destination(resolved: str) -> str | None:
    """The denied root a resolved destination equals or sits under (§1.2 rule 11)."""
    if not resolved.startswith("/"):
        return None
    for denied in DENIED_DESTINATIONS:
        if resolved == denied or resolved.startswith(denied + "/"):
            return denied
    return None


def _run_payload(rest: str) -> tuple[list[str], bool]:
    """A RUN payload's tokens and whether it is exec/JSON form."""
    body = rest.strip()
    if body.startswith("["):
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            return [str(item) for item in parsed], True
    return body.split(), False


def _run_is_allowed(rest: str, continued: bool = False) -> bool:
    """Rule 12: one allowlisted package-manager command, and nothing after it.

    An allowlisted leading prefix is necessary but not sufficient (v1.3): the
    payload the builder actually executes is the joined text, so a chain after
    the prefix — ``&&``, ``||``/``|``, ``;``, ``>``/``>>``, ``<``, a backtick,
    ``$``/``$(``/``${``, a bare ``&`` — is refused, and so is any ``\\`` line
    continuation, even one whose joined payload is clean. A chained RUN is the
    ``COPY`` instruction's shell equivalent and could write into the harness tree
    at build time, which E2b's byte-identical bracket starts *after*.
    """
    tokens, is_exec = _run_payload(rest)
    if not any(tuple(tokens[: len(prefix)]) == prefix for prefix in RUN_PREFIXES):
        return False
    if continued:
        return False
    if is_exec:
        # Exec form runs no shell; refusing a metacharacter argv element is
        # defence in depth rather than the only barrier.
        return not any(char in token for token in tokens for char in RUN_METACHARACTERS)
    return not any(char in rest for char in RUN_METACHARACTERS)


def _check_dockerfile(text: str, base_image: str, path: str) -> None:
    scan = _dockerfile_instruction_scan(text)
    instructions = [instruction for instruction, _ in scan]
    match = re.match(
        r"^FROM\s+(\S+)(?:\s+AS\s+\S+)?$", instructions[0] if instructions else "", re.IGNORECASE
    )
    if not base_image or not match or match.group(1) != base_image:
        _refuse(
            "overlay.base_image_mismatch",
            f"the first instruction must be 'FROM {base_image or '<manifest base image>'}', got "
            f"{instructions[0] if instructions else '<no instructions>'}",
            path,
        )
    # Rule 11 is decided on the destination the *builder* resolves: relative
    # destinations join the active WORKDIR (default '/'), then normpath. It runs
    # before rule 12, so a COPY/ADD into the harness tree keeps its narrower code.
    workdir = "/"
    unresolvable_workdir = False
    for instruction in instructions:
        head = instruction.split(None, 1)
        keyword = head[0].upper()
        rest = head[1].strip() if len(head) > 1 else ""
        if keyword == "FROM":
            workdir, unresolvable_workdir = "/", False
            continue
        if keyword == "WORKDIR":
            value = rest.strip().strip("\"'")
            if "$" in value:
                unresolvable_workdir = True
            elif value:
                workdir = _resolve_destination(workdir, value)
            continue
        if keyword not in {"COPY", "ADD"}:
            continue
        operands = _copy_operands(rest)
        if len(operands) < 2:
            _refuse("overlay.dockerfile_destination_denied", "COPY/ADD without a destination", path)
        destination = operands[-1]
        if "$" in destination or unresolvable_workdir:
            _refuse(
                "overlay.dockerfile_destination_denied",
                "a COPY/ADD destination that depends on a build variable cannot be proved safe",
                path,
            )
        resolved = _resolve_destination(workdir, destination)
        denied = _denied_destination(resolved)
        if denied is not None:
            _refuse(
                "overlay.dockerfile_destination_denied",
                f"COPY/ADD resolves to {resolved}, which would write under {denied}",
                path,
            )
    # Rule 12: exactly the single FROM above, then package-manager RUNs only —
    # decided on the payload, not just the leading tokens (v1.3).
    for index, (instruction, continued) in enumerate(scan):
        head = instruction.split(None, 1)
        keyword = head[0].upper()
        rest = head[1].strip() if len(head) > 1 else ""
        if index == 0 and keyword == "FROM":
            continue
        if keyword == "FROM":
            _refuse(
                "overlay.dockerfile_instruction_denied",
                "an overlay carries exactly one FROM (rule 10)",
                path,
            )
        if keyword != "RUN":
            _refuse(
                "overlay.dockerfile_instruction_denied",
                f"{keyword} is outside the package-manager allowlist",
                path,
            )
        if not _run_is_allowed(rest, continued):
            _refuse(
                "overlay.dockerfile_instruction_denied",
                "RUN must be one allowlisted package manager command "
                "(pip, pip3, python -m pip, npm, npx, apt-get, apk, uv, go, cargo, bundle) "
                "with no shell chaining, redirect, expansion or line continuation",
                path,
            )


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
    _check_destination_type(root_path, target, str(path))
    relative = target.relative_to(root_path.resolve()).as_posix()
    if relative == DOCKERFILE:
        _check_dockerfile(data.decode("utf-8"), base_image, str(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / f".{target.name}.overlay-tmp"
    try:
        temporary.write_bytes(data)
        os.replace(temporary, target)
    except BaseException:
        # Never leave a temp file inside the overlay: it would be counted,
        # digested and tarred by the next propose (§1.7).
        temporary.unlink(missing_ok=True)
        raise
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


def overlay_run_instructions(
    root: str | os.PathLike[str], base_image: str
) -> list[str] | None:
    """The validated ``RUN`` payloads of ``overlay/Dockerfile`` (§1.5).

    ``None`` means the overlay carries no ``Dockerfile``: such an overlay only
    contributes launch config, so the generated install layer still applies.
    ``[]`` means a ``Dockerfile`` **is** present and names no ``RUN`` (rule 10's
    ``FROM`` alone): the overlay owns the install slot and the slot is empty, so
    the caller must not fall back to the generated install — the composed recipe
    stays a pure function of the overlay bytes. The two cases are a different
    overlay identity (different digests) and therefore must not render the same
    image.

    The tree is re-validated first — a frozen manifest arrives from another
    machine, so the build never trusts a tree it did not check (§1.2 rules
    10-12). An invalid tree raises :class:`OverlayPolicyError` carrying the
    §1.2 code; the caller never falls back to the generated install.
    """
    root_path = Path(root)
    codes = validate_overlay(root_path, base_image)
    if codes:
        raise OverlayPolicyError(
            codes[0], "overlay tree violates §1.2: " + ", ".join(codes), path=DOCKERFILE
        )
    dockerfile = root_path / DOCKERFILE
    if not dockerfile.is_file():
        return None
    runs: list[str] = []
    for instruction in _dockerfile_instructions(dockerfile.read_text(encoding="utf-8")):
        head = instruction.split(None, 1)
        if not head:
            continue
        if head[0].upper() == "FROM":
            # §1.5: the recipe's FROM is runtime-authored and already matches
            # (rule 10); the overlay's single FROM is never re-emitted.
            continue
        runs.append(head[1].strip() if len(head) > 1 else "")
    return [run for run in runs if run]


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


def overlay_metadata(root: str | os.PathLike[str], *, base_image: str) -> dict[str, Any]:
    """The §1.3 ``metadata.overlay`` block, derived from the tree at call time.

    Deliberately no ``rule_ids``: identity is a function of the overlay bytes and
    the base image, never of the repair history (§1.3).
    """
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
