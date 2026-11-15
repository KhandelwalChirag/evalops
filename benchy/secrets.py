"""Secret references and local key storage (OSS-011 security baseline).

Benchy never stores a credential value in a contract, event, report, or
evidence bundle.  Endpoints carry a *reference*:

``env://NAME``
    Read ``NAME`` from the process environment.  The value may come from the
    shell, a systemd unit, or a local ``.env`` next to ``BENCHY_HOME``.

``secret://NAME``
    Local alias for ``env://`` kept for the original evalops contract.  A
    cloud deployment replaces the resolver with KMS/Secrets Manager without
    changing contracts.

``secret-file://secrets/setup/<id>.key``
    A file under ``BENCHY_HOME`` written with mode ``0600`` (directory
    ``0700``).  Reads re-check the mode and tighten it when possible; a file
    that remains group/world-readable is refused rather than trusted.

``keyring://service/username``
    The operating-system secret store through the optional ``keyring``
    package (Secret Service on Linux, Keychain on macOS, Credential Manager on
    Windows).  When the package is absent this raises
    :class:`benchy.errors.SecretError`; it never silently falls back to an
    environment variable or a plaintext file.

References are validated before they are saved: a raw API key pasted into
``api_key_ref`` is rejected instead of being persisted.  Values are read at
the moment of use by the gateway/executor and are never rendered back.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Mapping, Optional

from benchy.errors import SecretError

#: Schemes accepted in an endpoint ``api_key_ref``.
SECRET_SCHEMES = ("env", "secret", "secret-file", "keyring")

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PLAIN_NAME_RE = re.compile(r"^[A-Za-z0-9_.@:-]+$")
_HOME_ENV = "BENCHY_HOME"
_KEYRING_SERVICE_ENV = "BENCHY_KEYRING_SERVICE"
_DEFAULT_KEYRING_SERVICE = "benchy"
_MAX_REF_LENGTH = 512


def _split_ref(ref: str) -> tuple[str, str]:
    raw = (ref or "").strip()
    if not raw:
        return "", ""
    if "://" not in raw:
        return "", raw
    scheme, _, target = raw.partition("://")
    return scheme.strip().lower(), target.strip()


def looks_like_raw_secret(value: str) -> bool:
    """Heuristic: a credential pasted where a reference belongs.

    References are short and contain ``scheme://``.  Common provider keys are
    long opaque strings (``sk-…``, ``ghp_…``, ``AKIA…``) or a long token with
    no scheme.  Rejecting these is defence in depth: a raw key must never be
    written to SQLite, an event, or a bundle.
    """
    raw = (value or "").strip()
    if not raw:
        return False
    if "://" in raw:
        return False
    if raw.startswith(("sk-", "sk_", "ghp_", "gho_", "github_pat_", "xoxb-", "AKIA", "ASIA")):
        return True
    if len(raw) >= 32 and re.fullmatch(r"[A-Za-z0-9_\-./+=]+", raw):
        return True
    return False


def validate_secret_ref(ref: str, *, allow_empty: bool = True) -> str:
    """Validate a secret reference and return it unchanged.

    Raises :class:`SecretError` for unknown schemes, malformed names, paths
    that escape ``BENCHY_HOME``, and raw credential values.
    """
    raw = (ref or "").strip()
    if not raw:
        if allow_empty:
            return ""
        raise SecretError("a secret reference is required")
    if len(raw) > _MAX_REF_LENGTH:
        raise SecretError("secret reference is too long")
    scheme, target = _split_ref(raw)
    if not scheme:
        if looks_like_raw_secret(raw):
            raise SecretError(
                "api_key_ref must be a reference such as env://OPENROUTER_API_KEY, "
                "secret://NAME, secret-file://secrets/setup/<id>.key, or "
                "keyring://service/username — never a raw key"
            )
        raise SecretError(
            "unknown secret reference: expected one of "
            + ", ".join(f"{name}://…" for name in SECRET_SCHEMES)
        )
    if scheme not in SECRET_SCHEMES:
        raise SecretError(
            f"unknown secret reference scheme {scheme!r}: expected one of "
            + ", ".join(SECRET_SCHEMES)
        )
    if scheme in {"env", "secret"}:
        if not _ENV_NAME_RE.match(target):
            raise SecretError(f"{scheme}:// reference needs a valid variable name")
    elif scheme == "secret-file":
        relative = target.lstrip("/")
        if not relative or relative != target or "\x00" in relative:
            raise SecretError("secret-file:// reference must be relative to BENCHY_HOME")
        parts = Path(relative).parts
        if any(part in {"..", ""} for part in parts):
            raise SecretError("secret-file:// reference may not escape BENCHY_HOME")
    else:  # keyring
        if not target or "/" not in target or any(c.isspace() for c in target):
            raise SecretError("keyring:// reference needs service/username")
        service, _, username = target.partition("/")
        if not service or not username or not _PLAIN_NAME_RE.match(service):
            raise SecretError("keyring:// service or username is invalid")
    return raw


# ---------------------------------------------------------------------------
# Private files under BENCHY_HOME
# ---------------------------------------------------------------------------


def _home_root(home: str | os.PathLike[str] | None) -> Path:
    return Path(home or os.environ.get(_HOME_ENV) or (Path.home() / ".benchy")).expanduser().resolve()


def _is_posix() -> bool:
    return os.name == "posix"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _ensure_private(path: Path) -> None:
    """Require (or tighten) mode 0600 on POSIX; no-op where modes are coarse."""
    if not _is_posix():
        return
    mode = _mode(path)
    if mode & 0o077:
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            raise SecretError(
                f"secret file {path} is readable by group/others and could not be "
                f"tightened to 0600: {exc}"
            ) from exc
        if _mode(path) & 0o077:
            raise SecretError(
                f"secret file {path} is readable by group/others (mode {oct(mode)})"
            )


def resolve_secret_file(
    relative: str,
    *,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve a ``secret-file://`` target inside ``BENCHY_HOME``.

    Symlinks are resolved before the containment check, so a link that points
    outside the home directory is rejected.  The file must be a regular file.
    """
    root = _home_root(home)
    path = (root / relative.lstrip("/")).resolve()
    if path != root and root not in path.parents:
        raise SecretError("secret file path escapes BENCHY_HOME")
    try:
        info = path.lstat()
    except OSError as exc:
        raise SecretError(f"secret file is missing: {path}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise SecretError(f"secret file is not a regular file: {path}")
    _ensure_private(path)
    return path


def read_secret_file(
    relative: str,
    *,
    home: str | os.PathLike[str] | None = None,
) -> str:
    path = resolve_secret_file(relative, home=home)
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SecretError(f"secret file could not be read: {path}") from exc


def write_secret_file(
    relative: str,
    value: str,
    *,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    """Atomically write a secret file with mode 0600 under ``BENCHY_HOME``.

    The parent directory is created ``0700``.  The write goes to an exclusive
    temporary file in the same directory, is fsynced, then renamed into place;
    no plaintext ever lands in a world-readable file.
    """
    root = _home_root(home)
    relative = (relative or "").lstrip("/")
    if not relative or ".." in Path(relative).parts:
        raise SecretError("secret file path must be relative to BENCHY_HOME")
    path = (root / relative).resolve()
    if path != root and root not in path.parents:
        raise SecretError("secret file path escapes BENCHY_HOME")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if _is_posix():
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{os.urandom(6).hex()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.write(fd, value.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        if _is_posix():
            os.chmod(path, 0o600)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return path


# ---------------------------------------------------------------------------
# Keyring / OS secret store
# ---------------------------------------------------------------------------


def keyring_available() -> bool:
    try:
        import keyring  # noqa: F401
    except Exception:
        return False
    return True


def keyring_service(service: str = "") -> str:
    return (service or os.environ.get(_KEYRING_SERVICE_ENV) or _DEFAULT_KEYRING_SERVICE).strip()


def read_keyring(
    target: str,
    *,
    service: str = "",
) -> str:
    """Read ``keyring://service/username`` from the OS secret store.

    Raises :class:`SecretError` when ``keyring`` is not installed; a missing
    entry returns ``""`` (the same "not configured" contract as an unset
    environment variable).  There is deliberately no plaintext fallback.
    ``service`` supplies the default service name for this process.
    """
    service_name, _, username = (target or "").partition("/")
    service_name = service_name or keyring_service(service)
    username = username.strip()
    if not service_name or not username:
        raise SecretError("keyring:// reference needs service/username")
    if not keyring_available():
        raise SecretError(
            "keyring:// requires the optional 'keyring' package and an OS secret "
            "store; install keyring or use env:// / secret-file://"
        )
    try:
        import keyring

        value = keyring.get_password(service_name, username)
    except Exception as exc:  # noqa: BLE001 - backend errors surface honestly
        raise SecretError(f"OS keyring lookup failed: {exc}") from exc
    return (value or "").strip()


def describe_keyring() -> dict[str, object]:
    """Small status record for doctor/settings surfaces (never a secret)."""
    backend = ""
    if keyring_available():
        try:
            import keyring

            backend = type(keyring.get_keyring()).__name__
        except Exception:
            backend = "unavailable"
    return {
        "available": keyring_available(),
        "backend": backend,
        "service": keyring_service(),
        "package": "keyring",
        "plaintext_fallback": False,
    }


# ---------------------------------------------------------------------------
# Unified resolver
# ---------------------------------------------------------------------------


def secret_ref_kind(ref: str) -> str:
    """Return the scheme of a reference (``""`` when empty/no scheme).

    This is a *description* helper for status surfaces: it never resolves or
    returns a value.  Callers use it to show ``env``, ``secret-file``, etc.
    without exposing the credential.
    """
    scheme, _ = _split_ref(ref)
    return scheme


def describe_secret_ref(ref: str) -> dict[str, object]:
    """Safe metadata about a reference, suitable for API/UI status payloads.

    The returned mapping contains the scheme, the environment variable name
    when applicable, and whether the path is a Benchy-managed endpoint key.
    It never contains a value and never resolves the reference.
    """
    scheme, target = _split_ref(ref)
    managed_prefix = "secrets/endpoints/"
    return {
        "kind": scheme or "none",
        "env": target if scheme in {"env", "secret"} else "",
        "managed": bool(
            scheme == "secret-file" and target.lstrip("/").startswith(managed_prefix)
        ),
    }


def resolve_secret_ref(
    ref: str,
    *,
    home: str | os.PathLike[str] | None = None,
    environ: Optional[Mapping[str, str]] = None,
    keyring_service_name: str = "",
) -> str:
    """Resolve a validated reference to its value at the moment of use."""
    raw = validate_secret_ref(ref)
    if not raw:
        return ""
    scheme, target = _split_ref(raw)
    if scheme in {"env", "secret"}:
        env = os.environ if environ is None else environ
        return (env.get(target) or env.get(target.upper()) or "").strip()
    if scheme == "secret-file":
        return read_secret_file(target, home=home)
    if scheme == "keyring":
        return read_keyring(target, service=keyring_service_name)
    raise SecretError(f"unknown secret reference scheme {scheme!r}")


__all__ = [
    "SECRET_SCHEMES",
    "describe_keyring",
    "describe_secret_ref",
    "keyring_available",
    "looks_like_raw_secret",
    "read_keyring",
    "read_secret_file",
    "resolve_secret_file",
    "resolve_secret_ref",
    "secret_ref_kind",
    "validate_secret_ref",
    "write_secret_file",
]
