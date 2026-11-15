#!/usr/bin/env python3
"""Generate an offline CycloneDX SBOM for a Benchy release from ``uv.lock``.

The SBOM is deliberately derived only from files in the release checkout:
``pyproject.toml`` for the project component and ``uv.lock`` for the pinned,
hashed dependency inventory. It never contacts a registry and never invents a
package that is not locked. Container digests are not included because release
artifacts are Python wheels/sdists, not images.

Usage::

    python scripts/release/generate_sbom.py \
        --out docs/release/2.1.0/sbom.cdx.json

The output is CycloneDX 1.5 JSON. The serial number is a UUIDv5 of the project
name and version, so regenerating for the same release is byte-stable apart from
the optional ``--timestamp`` value.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tomllib
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_NAMESPACE = uuid.UUID("5b9e3f6d-5d1a-4c0f-8f2e-0b6a7c9d1e2f")


def _normalise(name: str) -> str:
    """PEP 503 normalised distribution name (also used in purls)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _project(root: Path) -> dict[str, Any]:
    return tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]


def _lock(root: Path) -> dict[str, Any]:
    return tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))


def _hashes(entry: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in ("sdist", "wheel", "wheels"):
        value = entry.get(key)
        if isinstance(value, dict):
            digest = value.get("hash", "")
            if digest.startswith("sha256:"):
                found.append(digest.split(":", 1)[1])
        elif isinstance(value, list):
            for item in value:
                if not isinstance(item, dict):
                    continue
                digest = item.get("hash", "")
                if digest.startswith("sha256:"):
                    found.append(digest.split(":", 1)[1])
    # Legacy/alternate lock shapes may carry a flat list of hashes.
    for item in entry.get("hashes") or []:
        text = str(item)
        if text.startswith("sha256:"):
            found.append(text.split(":", 1)[1])
    return sorted(set(found))


def build_sbom(root: Path = ROOT, *, timestamp: str | None = None) -> dict[str, Any]:
    project = _project(root)
    lock = _lock(root)
    name = str(project["name"])
    version = str(project["version"])

    components: list[dict[str, Any]] = []
    for entry in lock.get("package") or []:
        pkg_name = str(entry.get("name") or "")
        pkg_version = str(entry.get("version") or "")
        if not pkg_name or not pkg_version:
            continue
        source = entry.get("source") or {}
        if isinstance(source, dict) and source.get("editable"):
            # The project itself is metadata.component, not a dependency.
            if _normalise(pkg_name) == _normalise(name):
                continue
        purl = f"pkg:pypi/{_normalise(pkg_name)}@{pkg_version}"
        component: dict[str, Any] = {
            "type": "library",
            "bom-ref": purl,
            "name": pkg_name,
            "version": pkg_version,
            "purl": purl,
        }
        if isinstance(source, dict) and source.get("registry"):
            component["properties"] = [
                {"name": "uv:source", "value": str(source["registry"])}
            ]
        digests = _hashes(entry)
        if digests:
            component["hashes"] = [
                {"alg": "SHA-256", "content": digest} for digest in digests
            ]
        components.append(component)

    components.sort(key=lambda item: (_normalise(item["name"]), item["version"]))
    serial = uuid.uuid5(DEFAULT_NAMESPACE, f"{name}@{version}")
    metadata: dict[str, Any] = {
        "component": {
            "type": "application",
            "bom-ref": f"pkg:pypi/{_normalise(name)}@{version}",
            "name": name,
            "version": version,
            "purl": f"pkg:pypi/{_normalise(name)}@{version}",
            "licenses": [{"license": {"id": "MIT"}}],
        },
        "tools": {
            "components": [
                {
                    "type": "application",
                    "name": "benchy-release-sbom",
                    "version": "1.0",
                }
            ]
        },
    }
    if timestamp:
        metadata["timestamp"] = timestamp
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{serial}",
        "version": 1,
        "metadata": metadata,
        "components": components,
    }


def write_sbom(
    out: Path, *, root: Path = ROOT, timestamp: str | None = None
) -> Path:
    payload = build_sbom(root, timestamp=timestamp)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        default="docs/release/2.1.0/sbom.cdx.json",
        help="output path (default: %(default)s)",
    )
    parser.add_argument("--root", default=str(ROOT), help="checkout root")
    parser.add_argument(
        "--timestamp",
        default=None,
        help="optional ISO-8601 timestamp; omitted for a deterministic SBOM",
    )
    args = parser.parse_args(argv)
    path = write_sbom(
        Path(args.out),
        root=Path(args.root).resolve(),
        timestamp=args.timestamp,
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    print(
        f"Wrote {path} "
        f"({len(payload['components'])} components, sha256 {digest})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
