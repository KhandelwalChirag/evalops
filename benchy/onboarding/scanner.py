"""Deterministic repository inventory + fallback harness manifest.

The scanner has no LLM dependency. It is both the onboarding agent's initial
context and the honest fallback when no model is configured. It never mutates
the repository.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from benchy.hashing import sha256_json, sha256_text
from benchy.onboarding.overlay import overlay_files, overlay_metadata

TEXT_SUFFIXES = {
    ".md", ".txt", ".rst", ".toml", ".yaml", ".yml", ".json", ".cfg", ".ini",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".sh", ".dockerfile",
    ".gitignore", ".env.example",
}
KEY_FILES = [
    "README.md", "README.rst", "README", "AGENTS.md", "CONTRIBUTING.md",
    "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt",
    "package.json", "Cargo.toml", "go.mod", "Dockerfile",
    "docker-compose.yml", "docker-compose.yaml", "Makefile", "LICENSE",
]
IGNORE_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build", ".tox"}

# -- harness identity ---------------------------------------------------------
#
# The onboarding recipe (install command, entrypoint, base image, smoke
# protocol) is selected by *what the repository declares itself to be*: a
# console script / npm bin, a distribution / package name from the python or
# node metadata a recipe can install, or the exact repository slug.  Prose is
# not an identity — OpenHands' README names OpenCode among the agents it can
# drive and moatless-tools depends on mini-swe-agent, and both were onboarded
# as that other product (installing ``opencode-ai`` and running ``mini``).
# README mentions are recorded as hints for the audit trail and never select a
# recipe.
#
# Only metadata from the ecosystems a recipe can install is read.  A Cargo
# ``[[bin]]`` or a go module says nothing a pip/npm recipe can build, so a
# Rust crate with a binary called ``mini`` stays generic instead of getting a
# source install it cannot satisfy — same failure class, one ecosystem over.

FAMILY_IDENTITY: dict[str, dict[str, tuple[str, ...]]] = {
    "mini-swe-agent": {
        "executable": ("mini",),
        "package": ("mini-swe-agent", "minisweagent"),
    },
    "aider": {"executable": ("aider",), "package": ("aider-chat", "aider")},
    "opencode": {
        "executable": ("opencode",),
        "package": ("opencode", "opencode-ai", "@opencode/cli", "@sst/opencode"),
    },
    "cline": {"executable": ("cline",), "package": ("cline", "claude-dev")},
}
FAMILY_PRIORITY = ("mini-swe-agent", "aider", "opencode", "cline")
# A declared executable is the strongest signal, a declared package name next,
# the repository slug last: a bin says what will be run, the slug only says what
# the project is called.
_IDENTITY_RANK = {"executable": 2, "package": 1, "slug": 0}
_FAMILY_PROSE = {
    "mini-swe-agent": (r"mini-swe-agent", r"\bmini\b[\s\-_]*swe\b"),
    "aider": (r"\baider\b",),
    "opencode": (r"\bopencode\b",),
    "cline": (r"\bcline\b",),
}


@dataclass(frozen=True)
class FamilyEvidence:
    """Which harness family the repository declares, and from which signal."""

    family: str = "generic"
    # "<file>:<field>", "repo:slug", "repo:fixture-url", "none" or "conflict".
    signal: str = "none"
    identifier: str = ""
    # Families the README merely mentions. Audit trail only: never a recipe.
    prose_hints: tuple[str, ...] = ()
    # Families tied at the winning signal strength, when detection fails closed.
    conflict: tuple[str, ...] = ()


@dataclass(frozen=True)
class VersionEvidence:
    """The resolved version and the checked-in file that declared it."""

    version: str = "0.0.0"
    source: str = ""
    declared_by: str = ""



@dataclass
class Inventory:
    root: str
    files: list[str] = field(default_factory=list)
    key_files: dict[str, str] = field(default_factory=dict)
    language: str = "unknown"
    ecosystems: list[str] = field(default_factory=list)
    harness_family: str = "generic"
    # Why that family won, so an onboarding verdict can be audited.
    family_signal: str = "none"
    family_identifier: str = ""
    family_prose_hints: list[str] = field(default_factory=list)
    family_conflict: list[str] = field(default_factory=list)
    version_source: str = ""
    version_declared_by: str = ""
    entrypoints: list[str] = field(default_factory=list)
    scripts: dict[str, str] = field(default_factory=dict)
    headless_flags: list[str] = field(default_factory=list)
    env_names: list[str] = field(default_factory=list)
    test_commands: list[str] = field(default_factory=list)
    license: str = ""
    version: str = ""
    dockerized: bool = False
    ci_workflows: list[str] = field(default_factory=list)
    readme_excerpt: str = ""
    tree_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "file_count": len(self.files),
            "files": self.files[:500],
            "language": self.language,
            "ecosystems": list(self.ecosystems),
            "harness_family": self.harness_family,
            "family_signal": self.family_signal,
            "family_identifier": self.family_identifier,
            "family_prose_hints": list(self.family_prose_hints),
            "family_conflict": list(self.family_conflict),
            "version_source": self.version_source,
            "version_declared_by": self.version_declared_by,
            "entrypoints": list(self.entrypoints),
            "scripts": dict(self.scripts),
            "headless_flags": list(self.headless_flags),
            "env_names": list(self.env_names),
            "test_commands": list(self.test_commands),
            "license": self.license,
            "version": self.version,
            "dockerized": self.dockerized,
            "ci_workflows": list(self.ci_workflows),
            "readme_excerpt": self.readme_excerpt[:4000],
            "inventory_hash": sha256_json(
                {
                    "files": self.files,
                    "entrypoints": self.entrypoints,
                    "language": self.language,
                    "harness_family": self.harness_family,
                }
            ),
        }


def _read(path: Path, limit: int = 12000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def detect_license(root: Path) -> str:
    for name in ("LICENSE", "LICENSE.md", "LICENSE.txt", "COPYING"):
        path = root / name
        if path.exists():
            text = _read(path, 600)
            lowered = text.lower()
            if "mit license" in lowered or "permission is hereby granted" in lowered:
                return "MIT"
            if "apache license" in lowered:
                return "Apache-2.0"
            if "gnu general public license" in lowered:
                return "GPL"
            return text.splitlines()[0][:80] if text else "unknown"
    try:
        pyproject = _read(root / "pyproject.toml")
        match = re.search(r"license\s*=\s*\{[^}]*text\s*=\s*\"([^\"]+)\"", pyproject)
        if match:
            return match.group(1)
    except OSError:
        pass
    return "unknown"


def _version_attr(root: Path, dotted: str) -> str:
    """Read ``__version__`` from a setuptools ``attr =`` target."""
    module = dotted.split(".", 1)[0]
    candidates = [
        root / "src" / module / "__init__.py",
        root / module / "__init__.py",
    ]
    for candidate in candidates:
        text = _read(candidate, 8000)
        match = re.search(r'(?m)^\s*__version__\s*=\s*["\']([^"\']+)["\']', text)
        if match:
            return match.group(1).strip()
    return ""


def _package_json_version(path: Path) -> str:
    try:
        data = json.loads(_read(path))
    except (json.JSONDecodeError, OSError):
        return ""
    if isinstance(data, dict) and data.get("version"):
        return str(data["version"]).strip()
    return ""


def _package_json_name(path: Path) -> str:
    try:
        data = json.loads(_read(path))
    except (json.JSONDecodeError, OSError):
        return ""
    if isinstance(data, dict):
        return str(data.get("name") or "").strip()
    return ""


def detect_version(root: Path) -> VersionEvidence:
    """Resolve the harness version from checked-in metadata, never PyPI/npm.

    Aider uses setuptools-scm (dynamic version), mini-swe-agent uses an
    ``attr`` version, and OpenCode keeps its publishable version in a nested
    workspace package (``packages/opencode``).  Returning ``0.0.0`` is an
    explicit "unresolved" signal that callers must fail closed on.

    The evidence names the file and the package that declared the version, so a
    pin can be checked against what the repository actually declares instead of
    being attached to a third-party package by name alone.
    """
    pyproject = _read(root / "pyproject.toml")
    declared_by = _toml_name(_toml_section(pyproject, "[project]")) or _toml_name(
        _toml_section(pyproject, "[tool.poetry]")
    )
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject)
    if match:
        return VersionEvidence(match.group(1).strip(), "pyproject.toml:version", declared_by)
    dynamic = re.search(
        r'(?ms)^\[tool\.setuptools\.dynamic\].*?^version\s*=\s*\{\s*attr\s*=\s*"([^"]+)"',
        pyproject,
    )
    if dynamic:
        version = _version_attr(root, dynamic.group(1))
        if version:
            return VersionEvidence(
                version,
                "pyproject.toml:[tool.setuptools.dynamic].version",
                declared_by,
            )
    # Package ``__init__`` versions (Aider keeps a safe fallback there even
    # when setuptools-scm writes aider/_version.py at build time).
    init_candidates = sorted(root.glob("*/__init__.py")) + sorted(root.glob("src/*/__init__.py"))
    for candidate in init_candidates:
        if "test" in candidate.parts or "tests" in candidate.parts:
            continue
        text = _read(candidate, 8000)
        match = re.search(r'(?m)^\s*__version__\s*=\s*["\']([^"\']+)["\']', text)
        if match:
            return VersionEvidence(
                match.group(1).strip(),
                f"{candidate.relative_to(root).as_posix()}:__version__",
                candidate.parent.name,
            )
    version = _package_json_version(root / "package.json")
    if version:
        return VersionEvidence(
            version, "package.json:version", _package_json_name(root / "package.json")
        )
    # OpenCode publishes from a workspace package while the repository root
    # package is private/versionless.  Prefer the package that owns the
    # ``opencode`` binary.
    package_candidates = [root / "packages" / "opencode" / "package.json"]
    package_candidates += sorted(root.glob("packages/*/package.json"))
    for candidate in package_candidates:
        if not candidate.exists():
            continue
        try:
            data = json.loads(_read(candidate))
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict) or not data.get("version"):
            continue
        bins = data.get("bin")
        owns_bin = (
            data.get("name") in {"opencode", "opencode-ai", "@opencode/cli"}
            or (isinstance(bins, dict) and "opencode" in bins)
        )
        if owns_bin:
            return VersionEvidence(
                str(data["version"]).strip(),
                f"{candidate.relative_to(root).as_posix()}:version",
                str(data.get("name") or "").strip(),
            )
    return VersionEvidence()


def _toml_section(text: str, header: str) -> str:
    match = re.search(rf"(?ms)^{re.escape(header)}\s*$\n(.*?)(?=^\[|\Z)", text)
    return match.group(1) if match else ""


def _toml_name(section: str) -> str:
    match = re.search(r'(?m)^\s*name\s*=\s*[\'"]([^\'"]+)[\'"]', section)
    return match.group(1).strip() if match else ""


def _ini_name(section: str) -> str:
    """A ``setup.cfg`` value: INI quotes nothing, so ``name = aider-chat`` counts.

    ``setup.cfg`` is configparser, not TOML: real files write the name bare, so
    requiring quotes (``_toml_name``) made the ``setup.cfg`` identity signal
    dead for every real checkout — a repo that declares ``aider-chat`` in
    ``[metadata]`` scanned as ``generic`` and was refused as "no headless
    entrypoint".  Quotes are accepted as well, and a trailing ``#``/``;`` is
    dropped: configparser's default would keep that text inside the value, and
    the name it starts with is still the declared one (the version guard, not
    this parser, decides whether the recipe can be pinned).
    """
    match = re.search(r"(?m)^\s*name\s*=\s*(\"[^\"]*\"|'[^']*'|[^#;\n]+)", section)
    if not match:
        return ""
    return match.group(1).strip().strip("\"'").strip()


def _repo_slug(repo_url: str) -> str:
    text = (repo_url or "").strip().replace("\\", "/").rstrip("/")
    if not text or text.lower().startswith("fixture://"):
        return ""
    if text.endswith(".git"):
        text = text[: -4]
    return text.rsplit("/", 1)[-1].strip().lower()


def _declared_identities(root: Path) -> list[tuple[str, str, str]]:
    """Identifiers the checked-in metadata declares: (kind, signal, identifier).

    Only declarations from the python and node metadata a recipe can install
    count.  A README line such as "OpenHands can drive OpenCode" is not an
    identity, and neither is a dependency list entry.
    """
    found: list[tuple[str, str, str]] = []
    pyproject = _read(root / "pyproject.toml")
    if pyproject:
        for header in ("[project]", "[tool.poetry]"):
            name = _toml_name(_toml_section(pyproject, header))
            if name:
                found.append(("package", "pyproject:name", name))
                break
        for header, signal in (
            ("[project.scripts]", "pyproject:project.scripts"),
            ("[tool.poetry.scripts]", "pyproject:poetry.scripts"),
        ):
            for line in _toml_section(pyproject, header).splitlines():
                match = re.match(r'\s*([A-Za-z0-9_.-]+)\s*=\s*[\'"]', line)
                if match:
                    found.append(("executable", signal, match.group(1)))
    setup_cfg = _read(root / "setup.cfg")
    if setup_cfg:
        name = _ini_name(_toml_section(setup_cfg, "[metadata]"))
        if name:
            found.append(("package", "setup.cfg:name", name))
    for candidate in [root / "package.json", *sorted(root.glob("packages/*/package.json"))]:
        if not candidate.is_file():
            continue
        name = _package_json_name(candidate)
        if name:
            found.append(("package", "package.json:name", name))
        try:
            data = json.loads(_read(candidate))
        except json.JSONDecodeError:
            continue
        bins = data.get("bin") if isinstance(data, dict) else None
        if isinstance(bins, str) and name:
            found.append(("executable", "package.json:bin", name))
        elif isinstance(bins, dict):
            for key in bins:
                found.append(("executable", "package.json:bin", str(key)))
    return found


def _family_for(kind: str, identifier: str) -> str:
    ident = identifier.strip().lower()
    if not ident:
        return ""
    for family in FAMILY_PRIORITY:
        table = FAMILY_IDENTITY[family]
        if kind == "slug":
            if ident in {family, *table["package"]}:
                return family
        elif ident in table[kind]:
            return family
    return ""


def _prose_family_hints(text: str) -> tuple[str, ...]:
    """Families a README merely mentions. Recorded, never used as a recipe."""
    lowered = (text or "").lower()
    return tuple(
        family
        for family in (*FAMILY_PRIORITY, "demo-harness")
        if any(re.search(pattern, lowered) for pattern in _FAMILY_PROSE.get(family, ()))
        or (family == "demo-harness" and ("fixture://" in lowered or "demo-harness" in lowered))
    )


def detect_family(repo_url: str, root: Path, readme: str = "") -> FamilyEvidence:
    """Detect the harness family from declared identity, never from prose."""
    mentions = _prose_family_hints(readme)

    def hints(selected: str) -> tuple[str, ...]:
        # A family that selected the recipe is not a "hint"; only the ones the
        # README mentions and the recipe ignores are worth recording.
        return tuple(family for family in mentions if family != selected)

    if (repo_url or "").strip().lower().startswith("fixture://"):
        return FamilyEvidence(
            "demo-harness", "repo:fixture-url", repo_url.strip(), hints("demo-harness")
        )
    identities = _declared_identities(root)
    # The slug is the repo's own published name, and only that: a directory
    # name is not evidence of what the checkout is (that was half of the old
    # haystack). No repo_url means no slug signal.
    slug = _repo_slug(repo_url)
    if slug:
        identities.append(("slug", "repo:slug", slug))
    best = -1
    winners: list[tuple[str, str, str]] = []
    for kind, signal, identifier in identities:
        family = _family_for(kind, identifier)
        if not family:
            continue
        rank = _IDENTITY_RANK[kind]
        if rank > best:
            best, winners = rank, [(family, signal, identifier)]
        elif rank == best:
            winners.append((family, signal, identifier))
    distinct = sorted({winner[0] for winner in winners})
    if not distinct:
        return FamilyEvidence("generic", "none", "", hints("generic"))
    if len(distinct) > 1:
        # Two products declared at the same strength: fail closed rather than
        # install a third party package on a coin toss.
        return FamilyEvidence("generic", "conflict", "", hints("generic"), tuple(distinct))
    family, signal, identifier = winners[0]
    return FamilyEvidence(family, signal, identifier, hints(family))


def _parse_scripts(root: Path) -> dict[str, str]:
    scripts: dict[str, str] = {}
    pyproject = _read(root / "pyproject.toml")
    section = re.search(r"(?ms)^\[project\.scripts\]\s*(.*?)(?=^\[|\Z)", pyproject)
    if section:
        for line in section.group(1).splitlines():
            match = re.match(r'\s*([A-Za-z0-9_.-]+)\s*=\s*"([^"]+)"', line)
            if match:
                scripts[match.group(1)] = match.group(2)
    try:
        data = json.loads(_read(root / "package.json") or "{}")
        if isinstance(data, dict):
            bin_field = data.get("bin") or {}
            if isinstance(bin_field, str):
                scripts[root.name] = bin_field
            elif isinstance(bin_field, dict):
                scripts.update({str(k): str(v) for k, v in bin_field.items()})
            if isinstance(data.get("scripts"), dict):
                for key in ("agent", "start", "run", "cli"):
                    if key in data["scripts"]:
                        scripts[f"npm:{key}"] = str(data["scripts"][key])
    except (json.JSONDecodeError, OSError):
        pass
    return scripts


def _node_bins(root: Path) -> list[tuple[str, str]]:
    """The checked-in npm ``bin`` declarations: ``(name, relative target)``."""
    try:
        data = json.loads(_read(root / "package.json") or "{}")
    except json.JSONDecodeError:
        return []
    if not isinstance(data, dict):
        return []
    bins = data.get("bin")
    name = str(data.get("name") or "").strip()
    if isinstance(bins, str):
        return [(name, bins.strip())] if name and bins.strip() else []
    if isinstance(bins, dict):
        return [
            (str(key).strip(), str(value).strip())
            for key, value in bins.items()
            if str(key).strip() and isinstance(value, str) and value.strip()
        ]
    return []


def _python_console_scripts(root: Path) -> list[str]:
    """Console script names ``pip install .`` writes from the checked-in metadata."""
    pyproject = _read(root / "pyproject.toml")
    names: list[str] = []
    for header in ("[project.scripts]", "[tool.poetry.scripts]"):
        for line in _toml_section(pyproject, header).splitlines():
            match = re.match(r"\s*([A-Za-z0-9_.-]+)\s*=\s*[\"']", line)
            if match:
                names.append(match.group(1))
    return names


_NODE_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs")

# Scripts a checked-in package.json may declare that produce build output.  The
# scanner cannot execute a repo (and must not guess): it runs only a *named*
# build script, in this order, when the declared bin target is absent from the
# checkout.  The install gate then proves the target exists after the build —
# a script that does not produce it fails there instead of at one_task.
_NODE_BUILD_SCRIPTS = ("build", "bundle", "compile")


def _node_build_script(root: Path, target: str = "") -> str:
    """The declared npm script this recipe may run to produce a missing bin.

    Preference, in order: a declared build script whose name matches the
    target's directory (``bundle/gemini.js`` + ``bundle``) or stem, then the
    first declared script from ``_NODE_BUILD_SCRIPTS``.  The gate is the proof:
    a chosen script that does not produce the file fails install.
    """
    try:
        data = json.loads(_read(root / "package.json") or "{}")
    except json.JSONDecodeError:
        return ""
    scripts = data.get("scripts") if isinstance(data, dict) else None
    if not isinstance(scripts, dict):
        return ""
    declared = [
        name
        for name in _NODE_BUILD_SCRIPTS
        if isinstance(scripts.get(name), str) and scripts[name].strip()
    ]
    if not declared:
        return ""
    for candidate in (*Path(target).parts, Path(target).stem):
        if candidate in declared:
            return candidate
    return declared[0]


def _generic_entrypoint(
    root: Path, install_kind: str
) -> tuple[str, str, dict[str, str]]:
    """``(command_template, refusal_reason, build_step)`` for a generic repo.

    The entrypoint must name something the install step provides, because a
    frozen manifest promises install can satisfy it.  For python that is the
    console script ``pip install .`` writes onto PATH.  For node it is the
    checked-in ``bin`` script: ``npm install`` installs dependencies but never
    links the package's *own* bin onto PATH, so the declared name alone is not a
    command (``agent-canvas``/``gemini`` both died with exit 127 that way).  A
    bin whose target is absent from the checkout is build output: it is accepted
    only when ``package.json`` declares one of the named build scripts, and
    then ``build_step`` carries the script and the file it must produce so the
    install command runs it.  Without a declared build script the repo is
    refused with the missing file named, rather than shipping a manifest whose
    one_task can only fail.
    """
    if install_kind == "pip":
        scripts = _python_console_scripts(root)
        if scripts:
            return f"{scripts[0]} {{instruction}}", "", {}
        return "", (
            "no headless entrypoint: pyproject.toml declares no console script in "
            "[project.scripts] or [tool.poetry.scripts], so the pip install writes "
            "no executable the entrypoint could name — provide a manifest"
        ), {}
    if install_kind == "npm":
        bins = _node_bins(root)
        if not bins:
            return "", (
                "package.json declares no npm bin; `npm install` installs "
                "dependencies only and an npm script (start/run) is not a headless "
                "entrypoint — provide a manifest with a documented CLI"
            ), {}
        name, target = bins[0]
        relative = target[2:] if target.startswith("./") else target
        if relative.startswith("/") or ".." in Path(relative).parts:
            return "", (
                f"the npm bin {name!r} points at {relative!r}, which is outside the "
                "package tree — provide a manifest with an entrypoint the install "
                "can provide"
            ), {}
        build_step: dict[str, str] = {}
        if not (root / relative).is_file():
            script = _node_build_script(root, relative)
            if not script:
                return "", (
                    f"the npm bin {name!r} points at {relative!r}, which is not in the "
                    "checkout: it is a build artifact and this install command does not "
                    "build it, and package.json declares no build/bundle/compile script "
                    "to produce it — add the build step to the recipe, provide a "
                    "package.json build script, or provide a manifest whose entrypoint "
                    "the install can provide"
                ), {}
            build_step = {"script": script, "produced": relative}
        if not relative.endswith(_NODE_SCRIPT_SUFFIXES):
            return "", (
                f"the npm bin {name!r} points at {relative!r}, which is not a node "
                "script this recipe can run headlessly — provide a manifest"
            ), {}
        return f"node {relative} {{instruction}}", "", build_step
    return "", (
        "no python or node package metadata declares an installable executable; "
        "provide a manifest with a documented headless entrypoint"
    ), {}


def scan(root: str | Path, *, repo_url: str = "") -> Inventory:
    root_path = Path(root).resolve()
    if not root_path.exists():
        raise FileNotFoundError(f"repository path does not exist: {root_path}")
    files: list[str] = []
    for path in sorted(root_path.rglob("*")):
        if any(part in IGNORE_DIRS for part in path.parts):
            continue
        if path.is_file():
            files.append(path.relative_to(root_path).as_posix())
        if len(files) >= 4000:
            break
    key_files: dict[str, str] = {}
    for name in KEY_FILES:
        path = root_path / name
        if path.exists() and path.is_file():
            key_files[name] = _read(path)
    for path in sorted((root_path / ".github" / "workflows").glob("*")):
        if path.is_file():
            key_files[f".github/workflows/{path.name}"] = _read(path, 4000)
    readme = key_files.get("README.md") or key_files.get("README.rst") or key_files.get("README") or ""
    ecosystems: list[str] = []
    language = "unknown"
    if "pyproject.toml" in key_files or "setup.py" in key_files or "requirements.txt" in key_files:
        ecosystems.append("python")
        language = "Python"
    if "package.json" in key_files:
        ecosystems.append("node")
        language = "TypeScript" if any(f.endswith(".ts") for f in files) else "JavaScript"
    if "Cargo.toml" in key_files:
        ecosystems.append("rust")
        language = "Rust"
    if "go.mod" in key_files:
        ecosystems.append("go")
        language = "Go"
    scripts = _parse_scripts(root_path)
    entrypoints = list(scripts.keys())
    headless_flags = []
    for flag in ("--yes", "-y", "--non-interactive", "--no-interactive", "--print", "--message", "run"):
        if flag in readme or flag in json.dumps(key_files)[:20000]:
            headless_flags.append(flag)
    env_names = sorted(
        {
            name
            for name in re.findall(r"\b[A-Z][A-Z0-9_]{3,}\b", readme + "\n" + json.dumps(key_files))
            if name
            in {
                "OPENAI_API_KEY", "OPENAI_API_BASE", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY",
                "NVIDIA_NIM_API_KEY", "MODEL", "MODEL_ID", "AIDER_MODEL", "OPENCODE_MODEL",
            }
        }
    )
    test_commands: list[str] = []
    for pattern in (r"pytest[^\n`]*", r"npm test[^\n`]*", r"cargo test[^\n`]*", r"go test[^\n`]*"):
        match = re.search(pattern, readme)
        if match:
            test_commands.append(match.group(0).strip())
    family = detect_family(repo_url, root_path, readme)
    version = detect_version(root_path)
    return Inventory(
        root=str(root_path),
        files=files,
        key_files=key_files,
        language=language,
        ecosystems=ecosystems,
        harness_family=family.family,
        family_signal=family.signal,
        family_identifier=family.identifier,
        family_prose_hints=list(family.prose_hints),
        family_conflict=list(family.conflict),
        version_source=version.source,
        version_declared_by=version.declared_by,
        entrypoints=entrypoints,
        scripts=scripts,
        headless_flags=headless_flags,
        env_names=env_names,
        test_commands=test_commands,
        license=detect_license(root_path),
        version=version.version,
        dockerized="Dockerfile" in key_files,
        ci_workflows=[name for name in key_files if name.startswith(".github/workflows/")],
        readme_excerpt=readme[:6000],
    )


def source_dict(
    *, repo_url: str, commit: str, subdir: str = ".", license: str = ""
) -> dict[str, str]:
    return {"repo_url": repo_url, "commit": commit, "subdir": subdir, "license": license}


def _usable_version(version: str) -> bool:
    """An exact, installer-safe version, not the ``0.0.0`` sentinel."""
    text = (version or "").strip()
    if not text or text == "0.0.0":
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+!-]*", text))


def _probe_image(family: str, ecosystems: list[str]) -> str:
    if family == "opencode":
        return "node:22-bookworm-slim"
    if family in {"aider", "mini-swe-agent"}:
        # Full python images ship git + pip; Aider invokes git and builds a
        # source install like a real user would.
        return "python:3.11"
    if "node" in ecosystems and "python" not in ecosystems:
        return "node:22-bookworm-slim"
    return "python:3.12-slim"


def probe_base_image(inventory: Inventory) -> str:
    """The probe image the manifest declares; §1.2 rule 10 compares against it."""
    return _probe_image(inventory.harness_family, inventory.ecosystems)


def propose_manifest(
    inventory: Inventory,
    source: dict[str, str],
    *,
    overlay_root: str | Path | None = None,
) -> dict[str, Any]:
    family = inventory.harness_family
    name = {
        "aider": "aider",
        "mini-swe-agent": "mini-swe-agent",
        "opencode": "opencode",
        "cline": "cline",
        "demo-harness": "demo-harness",
    }.get(family, Path(inventory.root).name or "harness")
    version = (inventory.version or "0.0.0").strip()
    if inventory.family_conflict:
        return {
            "unsupported": True,
            "reason": (
                "conflicting harness identity: this repository declares "
                f"{' and '.join(inventory.family_conflict)} at the same signal strength; "
                "refusing to guess which third-party recipe to install — provide a "
                "manifest, or a checkout that declares a single harness"
            ),
            "confidence": 0.0,
            "inventory": inventory.to_dict(),
        }
    if family in {"aider", "opencode", "mini-swe-agent"} and not _usable_version(version):
        return {
            "unsupported": True,
            "reason": (
                f"{family}: no exact version could be resolved from the checked-out source "
                f"(found {version or 'nothing'}); refusing to generate a mutable "
                f"'latest package' install. Pin a release tag/commit that declares its version."
            ),
            "confidence": 0.0,
            "inventory": inventory.to_dict(),
        }
    unresolved: list[str] = []
    confidence = 0.6
    # A declared npm build script the generic recipe must run to produce the
    # bin target it names; empty for every recipe that needs no build step.
    build_step: dict[str, str] = {}
    base_image = probe_base_image(inventory)
    install_pin: dict[str, Any] = {
        "kind": "source-commit",
        "version": version,
        "source_commit": source.get("commit", ""),
    }
    install = {
        "kind": "none",
        "command": "",
        "workdir": "/workspace",
        "timeout_s": 900,
        "cache_key": sha256_text(json.dumps(inventory.scripts))[:16],
    }
    entrypoint = {
        "command_template": "",
        "workdir": "/workspace",
        "shell": True,
        "env": {},
        "timeout_s": 900,
    }
    health = {"version_command": "", "smoke_command": ""}
    flags: list[str] = []

    if family == "demo-harness":
        install.update({"kind": "none", "command": "", "workdir": "/opt/benchy-harness"})
        entrypoint.update(
            {
                "command_template": (
                    "python harness.py --instruction {instruction} --model {model} "
                    "--workdir {workdir} --max-steps {max_steps}"
                ),
                "workdir": "/opt/benchy-harness",
                "env": {
                    "OPENAI_API_BASE": "{base_url}",
                    "OPENAI_API_KEY": "{api_key}",
                    "BENCHY_MODEL": "{model}",
                },
            }
        )
        health["version_command"] = "python harness.py --version"
        health["smoke_command"] = "python harness.py --help-agent"
        confidence = 0.98
        flags = ["--version", "--help-agent"]
        install_pin = {"kind": "source-commit", "version": version, "source_commit": source.get("commit", "")}
    elif family == "aider":
        pinned = shlex.quote(version)
        install.update(
            {
                "kind": "pip",
                # Install the checked-out commit, not mutable PyPI latest.
                # setuptools-scm normally needs .git, which is deliberately not
                # copied into the probe; pretend the version we recorded.
                "command": (
                    f"SETUPTOOLS_SCM_PRETEND_VERSION={pinned} "
                    "python -m pip install --quiet --no-cache-dir "
                    "--break-system-packages ."
                ),
                "workdir": "/opt/benchy-harness",
            }
        )
        entrypoint.update(
            {
                "command_template": (
                    "aider --message {instruction} --yes --no-auto-commits "
                    "--no-check-update --no-stream --edit-format whole "
                    "--model openai/{model} --openai-api-base {base_url} "
                    "--openai-api-key {api_key}"
                ),
                "workdir": "/workspace",
                "env": {
                    "OPENAI_API_BASE": "{base_url}",
                    "OPENAI_API_KEY": "{api_key}",
                    "AIDER_MODEL": "openai/{model}",
                },
            }
        )
        health["version_command"] = "aider --version"
        health["smoke_command"] = "aider --help"
        flags = ["--yes", "--no-auto-commits", "--no-check-update", "--edit-format", "whole"]
        confidence = 0.86
        install_pin = {"kind": "source-commit", "version": version, "source_commit": source.get("commit", "")}
    elif family == "mini-swe-agent":
        pinned = shlex.quote(version)
        install.update(
            {
                "kind": "pip",
                "command": (
                    f"SETUPTOOLS_SCM_PRETEND_VERSION={pinned} "
                    "python -m pip install --quiet --no-cache-dir "
                    "--break-system-packages ."
                ),
                "workdir": "/opt/benchy-harness",
            }
        )
        entrypoint.update(
            {
                "command_template": (
                    "mini -c mini.yaml -c agent.step_limit={max_steps} -t {instruction} "
                    "-m openai/{model} -y --exit-immediately"
                ),
                "workdir": "/workspace",
                "env": {
                    "OPENAI_API_BASE": "{base_url}",
                    "OPENAI_API_KEY": "{api_key}",
                    "MSWEA_CONFIGURED": "true",
                    "MSWEA_COST_TRACKING": "ignore_errors",
                },
            }
        )
        health["version_command"] = "mini --help"
        flags = ["-y", "--exit-immediately"]
        confidence = 0.82
        install_pin = {
            "kind": "source-commit",
            "version": version,
            "source_commit": source.get("commit", ""),
        }
    elif family == "opencode":
        # An exact-package pin names a *third party* package, so the version
        # has to be one this repository declares for opencode itself.  A repo
        # whose only opencode signal is its slug (or worse, its README) would
        # otherwise be forced to install opencode-ai@<someone else's version>.
        declared_by = (inventory.version_declared_by or "").strip().lower()
        if declared_by not in {"opencode", *FAMILY_IDENTITY["opencode"]["package"]}:
            return {
                "unsupported": True,
                "reason": (
                    f"opencode: refusing to pin opencode-ai@{version} — this repository "
                    f"declares version {version} for {declared_by or 'no package'}, not for "
                    "opencode-ai. The recipe would install a third-party package the "
                    "repository does not declare."
                ),
                "confidence": 0.0,
                "inventory": inventory.to_dict(),
            }
        install.update(
            {
                "kind": "npm",
                "command": (
                    "npm install -g --no-fund --no-audit "
                    f"opencode-ai@{version}"
                ),
                "workdir": "/opt/benchy-harness",
            }
        )
        opencode_config = {
            "$schema": "https://opencode.ai/config.json",
            "autoupdate": False,
            "provider": {
                "benchy": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "Benchy gateway",
                    "options": {
                        "baseURL": "{base_url}",
                        "apiKey": "{api_key}",
                    },
                    "models": {
                        "{model}": {
                            "name": "{model}",
                            "tool_call": True,
                        }
                    },
                }
            },
        }
        entrypoint.update(
            {
                "command_template": "opencode run --model benchy/{model} --auto {instruction}",
                "workdir": "/workspace",
                "env": {
                    "OPENAI_API_BASE": "{base_url}",
                    "OPENAI_API_KEY": "{api_key}",
                    "OPENCODE_CONFIG_CONTENT": json.dumps(opencode_config, separators=(",", ":")),
                    "OPENCODE_DISABLE_AUTOUPDATE": "true",
                    "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
                    "OPENCODE_DISABLE_LSP_DOWNLOAD": "true",
                },
            }
        )
        health["version_command"] = "opencode --version"
        flags = ["run", "--auto"]
        confidence = 0.62
        unresolved = ["OpenCode config discovery and non-interactive exit must pass gates"]
        install_pin = {
            "kind": "exact-package",
            "package": "opencode-ai",
            "version": version,
        }
    elif family == "cline":
        return {
            "unsupported": True,
            "reason": (
                "Cline is a VS Code extension and this repository does not expose a documented "
                "headless CLI/SDK; GUI automation is out of scope."
            ),
            "confidence": 0.0,
            "inventory": inventory.to_dict(),
        }
    else:
        install_kind = "pip" if "python" in inventory.ecosystems else "npm" if "node" in inventory.ecosystems else "none"
        template, refusal, build_step = _generic_entrypoint(Path(inventory.root), install_kind)
        if refusal:
            # No executable the install step could provide means there is
            # nothing honest to gate. Refuse with the file/metadata named, so
            # the failure is a recipe decision rather than one_task's exit 127.
            return {
                "unsupported": True,
                "reason": refusal,
                "confidence": 0.0,
                "inventory": inventory.to_dict(),
            }
        entrypoint["command_template"] = template
        entrypoint["workdir"] = "/opt/benchy-harness"
        flags = ["--help"]
        confidence = 0.44
        unresolved = ["generic entrypoint derived from declared package metadata; human review required"]
        install["kind"] = install_kind
        if install_kind == "pip":
            pretence = (
                f"SETUPTOOLS_SCM_PRETEND_VERSION={shlex.quote(version)} "
                if _usable_version(version)
                else ""
            )
            install["command"] = (
                f"{pretence}python -m pip install --quiet --no-cache-dir "
                "--break-system-packages ."
            )
        elif install_kind == "npm":
            install["command"] = "npm install --no-fund --no-audit"
            if build_step:
                # Dependencies first, then the declared build that produces the
                # bin target the entrypoint names.  The install gate proves the
                # file exists afterwards; a script that does not produce it
                # fails there, not at one_task.
                install["command"] += f" && npm run {build_step['script']}"
        else:
            install["command"] = ""
        install["workdir"] = "/opt/benchy-harness"
        install_pin = {
            "kind": "source-commit",
            "version": version,
            "source_commit": source.get("commit", ""),
        }

    smoke_protocol = {
        "demo-harness": "fixture-json-plan",
        "aider": "aider-whole-file",
        "opencode": "opencode-write-tool",
        "mini-swe-agent": "mini-swe-agent",
    }.get(family, "generic")

    manifest = {
        "schema_version": 1,
        "name": name,
        "version": version,
        "source": source,
        "install": install,
        "entrypoint": entrypoint,
        "model_contract": {
            "api": "openai-chat",
            "base_url_env": "OPENAI_API_BASE",
            "api_key_env": "OPENAI_API_KEY",
            "model_env": "BENCHY_MODEL",
            "extra_headers": {},
        },
        "headless": {
            "stdin": "closed",
            "tty": False,
            "non_interactive_flags": flags,
            "exit_after_run": True,
        },
        "artifacts": {"collect": [{"path": ".", "required": False, "mode": "diff"}], "max_bytes": 536870912},
        "capabilities": {
            "resume": "none",
            "network": True,
            "max_steps": 40,
            "timeout_s": 900,
            "multi_container": False,
            "gpu": False,
            # Resolved values, not implied defaults: the frozen manifest is the
            # object that says what the harness was allowed to do.
            "temperature": 0.0,
            "tool_allowlist": [],
        },
        "resources": {"cpus": 2, "memory_mb": 4096, "disk_mb": 10240, "gpus": 0},
        "health": health,
        "metadata": {
            "language": inventory.language,
            "ecosystems": inventory.ecosystems,
            "harness_family": family,
            # Why this recipe won. ``prose_hints`` lists families the README
            # mentions and is audit trail only — prose never selects a recipe.
            "detection": {
                "family": family,
                "signal": inventory.family_signal,
                "identifier": inventory.family_identifier,
                "prose_hints": inventory.family_prose_hints,
                "version_source": inventory.version_source,
                "version_declared_by": inventory.version_declared_by,
            },
            "dockerized": inventory.dockerized,
            "ci_workflows": inventory.ci_workflows,
            "inventory_hash": inventory.to_dict()["inventory_hash"],
            "provenance": "deterministic scanner + onboarding agent",
            # The gates use a family-appropriate sandbox image and verify a
            # deterministic smoke artifact, not a fixture-only response.txt.
            "probe": {
                "base_image": base_image,
                "family": family,
                "requires_gateway": True,
            },
            "smoke": {
                "protocol": smoke_protocol,
                "artifact": "response.txt",
                "content": "ok",
                "instruction": "Create response.txt containing exactly: ok",
            },
            "install_pin": install_pin,
        },
    }
    # The build step rides metadata: the install schema rejects unknown keys,
    # and the bound is the same one the whole install+build runs under.
    if build_step:
        manifest["metadata"]["install_build"] = {
            "script": build_step["script"],
            "command": f"npm run {build_step['script']}",
            "produced": build_step["produced"],
            "timeout_s": install["timeout_s"],
        }
    # E2a §1.3: the overlay digest is runtime-derived and rides metadata, so it
    # changes manifest_id. There is deliberately no top-level "overlay" key.
    if overlay_root is not None and overlay_files(overlay_root):
        manifest["metadata"]["overlay"] = overlay_metadata(overlay_root, base_image=base_image)
    # Canonicalise through the kernel manifest contract so ids and hashes are
    # the same objects the planner consumes.
    from benchy.harness_budget import stamp_budget
    from evalops.contracts.harness import HarnessManifest

    canonical = HarnessManifest.from_dict(stamp_budget(manifest))
    return {
        "manifest": canonical.to_dict(),
        "confidence": confidence,
        "unresolved": unresolved,
        "inventory": inventory.to_dict(),
        "rationale": (
            f"Detected {inventory.language} ({', '.join(inventory.ecosystems) or 'no ecosystem'}) "
            f"and harness family {family}."
        ),
    }
