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
from typing import Any, Iterable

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


@dataclass
class Inventory:
    root: str
    files: list[str] = field(default_factory=list)
    key_files: dict[str, str] = field(default_factory=dict)
    language: str = "unknown"
    ecosystems: list[str] = field(default_factory=list)
    harness_family: str = "generic"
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


def detect_version(root: Path) -> str:
    """Resolve the harness version from checked-in metadata, never PyPI/npm.

    Aider uses setuptools-scm (dynamic version), mini-swe-agent uses an
    ``attr`` version, and OpenCode keeps its publishable version in a nested
    workspace package (``packages/opencode``).  Returning ``0.0.0`` is an
    explicit "unresolved" signal that callers must fail closed on.
    """
    pyproject = _read(root / "pyproject.toml")
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject)
    if match:
        return match.group(1).strip()
    dynamic = re.search(
        r'(?ms)^\[tool\.setuptools\.dynamic\].*?^version\s*=\s*\{\s*attr\s*=\s*"([^"]+)"',
        pyproject,
    )
    if dynamic:
        version = _version_attr(root, dynamic.group(1))
        if version:
            return version
    # Package ``__init__`` versions (Aider keeps a safe fallback there even
    # when setuptools-scm writes aider/_version.py at build time).
    init_candidates = sorted(root.glob("*/__init__.py")) + sorted(root.glob("src/*/__init__.py"))
    for candidate in init_candidates:
        if "test" in candidate.parts or "tests" in candidate.parts:
            continue
        text = _read(candidate, 8000)
        match = re.search(r'(?m)^\s*__version__\s*=\s*["\']([^"\']+)["\']', text)
        if match:
            return match.group(1).strip()
    version = _package_json_version(root / "package.json")
    if version:
        return version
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
            return str(data["version"]).strip()
    return "0.0.0"


def detect_family(repo_url: str, root: Path, readme: str) -> str:
    haystack = f"{repo_url} {root.name} {readme[:4000]}".lower()
    if "mini-swe-agent" in haystack or re.search(r"\bmini\b", haystack) and "swe" in haystack:
        return "mini-swe-agent"
    if "aider" in haystack:
        return "aider"
    if "opencode" in haystack:
        return "opencode"
    if "cline" in haystack:
        return "cline"
    if "demo-harness" in haystack or "fixture://" in haystack:
        return "demo-harness"
    return "generic"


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
    return Inventory(
        root=str(root_path),
        files=files,
        key_files=key_files,
        language=language,
        ecosystems=ecosystems,
        harness_family=detect_family(repo_url, root_path, readme),
        entrypoints=entrypoints,
        scripts=scripts,
        headless_flags=headless_flags,
        env_names=env_names,
        test_commands=test_commands,
        license=detect_license(root_path),
        version=detect_version(root_path),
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
    overlay_rule_ids: Iterable[str] = (),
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
        script = next(iter(inventory.scripts), "")
        if script:
            entrypoint["command_template"] = f"{script} {{instruction}}"
            entrypoint["workdir"] = "/opt/benchy-harness"
            flags = ["--help"]
            confidence = 0.44
            unresolved = ["generic entrypoint guessed from package metadata; human review required"]
        else:
            unresolved = ["no headless entrypoint found; provide a manifest manually"]
            confidence = 0.18
            # Without a documented CLI entrypoint there is nothing honest to
            # gate. Return a precise unsupported result rather than a manifest
            # with an empty command.
            return {
                "unsupported": True,
                "reason": (
                    "no headless entrypoint was found in README/package metadata; "
                    "provide a manifest manually or use a documentation entrypoint"
                ),
                "confidence": 0.0,
                "inventory": inventory.to_dict(),
            }
        install_kind = "pip" if "python" in inventory.ecosystems else "npm" if "node" in inventory.ecosystems else "none"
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
    # E2a §1.3: the overlay digest is runtime-derived and rides metadata, so it
    # changes manifest_id. There is deliberately no top-level "overlay" key.
    if overlay_root is not None and overlay_files(overlay_root):
        manifest["metadata"]["overlay"] = overlay_metadata(
            overlay_root, base_image=base_image, rule_ids=overlay_rule_ids
        )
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
