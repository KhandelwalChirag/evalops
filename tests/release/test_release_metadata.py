"""Release metadata contract for the current version.

These tests are static and offline: they protect the version bump, the release
notes/checksum/SBOM inventory, and the build recipe from drifting. They do not
build, publish, tag, or contact a registry — the actual release gate is
``scripts/release/build_release.sh`` plus a clean artifact install.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _version() -> str:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(project["project"]["version"])


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_version_is_consistent_across_package_lock_and_openapi() -> None:
    version = _version()
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), version

    for module in ("benchy", "evalops"):
        match = re.search(
            r'^__version__\s*=\s*"([^"]+)"',
            _read(f"{module}/__init__.py"),
            re.MULTILINE,
        )
        assert match, f"{module}/__init__.py has no __version__"
        assert match.group(1) == version

    lock = tomllib.loads(_read("uv.lock"))
    locked = [
        item["version"]
        for item in lock.get("package", [])
        if item.get("name") == "evalops" and (item.get("source") or {}).get("editable")
    ]
    assert locked == [version], locked

    openapi = json.loads(_read("benchy/openapi.json"))
    assert openapi["info"]["version"] == version


def test_changelog_has_a_dated_release_section_and_honest_status() -> None:
    version = _version()
    changelog = _read("CHANGELOG.md")
    assert re.search(rf"^## {re.escape(version)} — \d{{4}}-\d{{2}}-\d{{2}}$", changelog, re.M)
    assert "## Unreleased\n\n**Release status" not in changelog

    release = changelog.split(f"## {version} —", 1)[1].split("\n## ", 1)[0]
    lowered = release.lower()
    for term in (
        "no real coding-agent pass",
        "unsigned",
        "unpublished",
        "oss-008",
        "oss-009",
    ):
        assert term in lowered, term
    for feature in (
        "security",
        "async guided setup",
        "preflight",
        "assistant",
        "auto-concurrency",
        "retention",
        "recovery",
        "harness e2e matrix",
        "task triage",
        "documentation",
    ):
        assert feature in lowered, feature


def test_release_notes_and_inventory_exist_for_the_current_version() -> None:
    version = _version()
    notes = ROOT / "docs" / f"RELEASE-{version}.md"
    assert notes.exists(), notes
    text = notes.read_text(encoding="utf-8").lower()
    for term in ("sha256", "sbom", "unsigned", "oss-008", "oss-009", "tag"):
        assert term in text, term

    release_dir = ROOT / "docs" / "release" / version
    checksums = (release_dir / "SHA256SUMS").read_text(encoding="utf-8")
    wheel = f"evalops-{version}-py3-none-any.whl"
    sdist = f"evalops-{version}.tar.gz"
    lines = [line.split() for line in checksums.splitlines() if line.strip()]
    assert len(lines) == 2, checksums
    assert {line[1] for line in lines} == {wheel, sdist}
    for digest, _name in lines:
        assert re.fullmatch(r"[0-9a-f]{64}", digest), digest


def test_sbom_is_honest_cyclonedx_derived_from_the_lockfile() -> None:
    version = _version()
    path = ROOT / "docs" / "release" / version / "sbom.cdx.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["bomFormat"] == "CycloneDX"
    assert payload["specVersion"] == "1.5"
    assert payload["metadata"]["component"]["name"] == "evalops"
    assert payload["metadata"]["component"]["version"] == version
    assert len(payload["components"]) >= 20

    lock = tomllib.loads(_read("uv.lock"))
    locked = {
        (item["name"], item["version"])
        for item in lock.get("package", [])
        if item.get("name") and item.get("version")
    }
    seen: set[tuple[str, str]] = set()
    for component in payload["components"]:
        key = (component["name"], component["version"])
        assert key in locked, f"SBOM invented {key}"
        assert key not in seen, f"duplicate SBOM component {key}"
        seen.add(key)
        assert component["purl"].startswith("pkg:pypi/"), component["purl"]
        assert component.get("hashes"), f"{key} has no lockfile hash"


def test_build_recipe_builds_and_checksums_but_never_publishes() -> None:
    script = _read("scripts/release/build_release.sh")
    assert (ROOT / "scripts" / "release" / "build_release.sh").stat().st_mode & 0o111
    for required in (
        "uv build",
        "sha256sum",
        "scripts/release/generate_sbom.py",
        "version consistency",
        "doctor --json",
    ):
        assert required in script, required
    for forbidden in (
        "git tag",
        "twine upload",
        "uv publish",
        "gh release",
        "docker push",
    ):
        assert forbidden not in script, forbidden
