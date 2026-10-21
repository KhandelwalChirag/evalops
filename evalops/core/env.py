"""Environment and credential resolution (stdlib only).

evalops has no runtime dependencies, so `.env` parsing lives here: a key that
the user already keeps in a file should not require a shell dance. Two rules
shape this module:

1. A credential is read from the environment, never written to a run, a
   manifest, or a bundle. Reports record *where* the key came from
   (`env:OPENROUTER_API_KEY`), never the value.
2. Resolution is explicit and inspectable: `evalops suite validate` prints the
   source it would use, so a run never fails later with a 401 because the wrong
   variable was empty.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Optional

# Provider key variables checked in order when a suite does not name one.
DEFAULT_KEY_VARS = ("OPENROUTER_API_KEY", "OPENAI_API_KEY")


def parse_dotenv(text: str) -> dict[str, str]:
    """Parse a minimal `.env` file: KEY=value, optional quotes, `#` comments."""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def load_dotenv_file(path: str | os.PathLike[str]) -> dict[str, str]:
    """Read a `.env` file if it exists. Missing files are not an error."""
    file = Path(path)
    if not file.is_file():
        return {}
    return parse_dotenv(file.read_text(encoding="utf-8"))


def candidate_env_files(explicit: str = "", *, suite_dir: Optional[Path] = None) -> list[Path]:
    """`.env` files to consult, most specific first."""
    files: list[Path] = []
    if explicit:
        files.append(Path(explicit))
    if suite_dir is not None:
        files.append(suite_dir / ".env")
    files.append(Path.cwd() / ".env")
    seen: set[Path] = set()
    ordered: list[Path] = []
    for file in files:
        resolved = file.resolve()
        if resolved not in seen:
            seen.add(resolved)
            ordered.append(file)
    return ordered


def set_secret(name: str, value: str, path: str | os.PathLike[str]) -> Path:
    """Write a secret into a `.env` file, replacing any existing value.

    The file is the user's own; evalops never writes a key anywhere else, and
    a `.env` in a git repository is expected to be ignored.
    """
    if not name or "=" in name or name.strip() != name:
        raise ValueError(f"invalid variable name: {name!r}")
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    lines = file.read_text(encoding="utf-8").splitlines() if file.exists() else []
    kept = [line for line in lines if not line.split("=", 1)[0].strip() == name]
    kept.append(f"{name}={value}")
    file.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return file


def remove_secret(name: str, path: str | os.PathLike[str]) -> bool:
    """Remove a variable from a `.env` file. Returns True if it was there."""
    file = Path(path)
    if not file.exists():
        return False
    lines = file.read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if line.split("=", 1)[0].strip() != name]
    if len(kept) == len(lines):
        return False
    file.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return True


def list_secrets(path: str | os.PathLike[str]) -> dict[str, str]:
    """The variables in a `.env` file, as stored (never printed by the CLI)."""
    return load_dotenv_file(path)


def mask(value: str) -> str:
    """A safe preview: enough to recognise, never enough to use."""
    if not value:
        return ""
    if len(value) <= 8:
        return "•" * len(value)
    return f"{value[:4]}…{value[-2:]} ({len(value)} chars)"


def resolve_secret(
    name: str = "",
    *,
    env: Optional[dict[str, str]] = None,
    env_files: Iterable[str | os.PathLike[str]] = (),
) -> tuple[str, str]:
    """Return `(value, source)` for a credential.

    `source` is a label safe to publish (`env:OPENROUTER_API_KEY`,
    `file:.env`, or `missing`). The value itself never leaves this function
    except to the caller that needs to authenticate.
    """
    environ = dict(os.environ if env is None else env)
    candidates = [name] if name else list(DEFAULT_KEY_VARS)
    for candidate in candidates:
        value = environ.get(candidate, "").strip()
        if value:
            return value, f"env:{candidate}"
    for path in env_files:
        values = load_dotenv_file(path)
        for candidate in candidates:
            value = values.get(candidate, "").strip()
            if value:
                return value, f"file:{Path(path).name}"
    return "", "missing"
