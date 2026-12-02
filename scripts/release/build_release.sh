#!/usr/bin/env bash
# Build and inventory the local release artifacts for the current version.
#
# This script is intentionally offline-first: `uv build` uses the locked build
# backend, the checksums are local SHA256, and the SBOM is derived from
# `pyproject.toml` + `uv.lock`. It does not upload, tag, sign, or publish.
#
# Usage:
#   bash scripts/release/build_release.sh
#   bash scripts/release/build_release.sh --skip-install-check
#
# Outputs:
#   dist/evalops-<version>-py3-none-any.whl
#   dist/evalops-<version>.tar.gz
#   dist/SHA256SUMS
#   docs/release/<version>/SHA256SUMS
#   docs/release/<version>/sbom.cdx.json
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-python3}"
VERSION="$("$PYTHON" - <<'PY'
import tomllib
from pathlib import Path
print(tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"])
PY
)"
RELEASE_DIR="docs/release/$VERSION"
SKIP_INSTALL_CHECK=0
for arg in "$@"; do
  case "$arg" in
    --skip-install-check) SKIP_INSTALL_CHECK=1 ;;
    -h|--help)
      sed -n '2,20p' "$0"
      exit 0
      ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

echo "Release version: $VERSION"

# --- version consistency ---------------------------------------------------
"$PYTHON" - "$VERSION" <<'PY'
import re
import sys
import tomllib
from pathlib import Path

version = sys.argv[1]
problems: list[str] = []

project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]
if project["version"] != version:
    problems.append(f"pyproject.toml version {project['version']} != {version}")
for module in ("benchy", "evalops"):
    text = Path(module, "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match or match.group(1) != version:
        problems.append(f"{module}/__init__.py __version__ != {version}")
lock = tomllib.loads(Path("uv.lock").read_text(encoding="utf-8"))
locked = [p["version"] for p in lock.get("package", []) if p.get("name") == project["name"]]
if not locked:
    problems.append("uv.lock has no project package entry")
elif version not in locked:
    problems.append(f"uv.lock project version {locked} != {version}")
openapi = Path("benchy/openapi.json")
if openapi.exists():
    import json
    schema_version = json.loads(openapi.read_text(encoding="utf-8"))["info"]["version"]
    if schema_version != version:
        problems.append(f"benchy/openapi.json info.version {schema_version} != {version}")
if problems:
    print("version consistency failed:", file=sys.stderr)
    for problem in problems:
        print(f"  - {problem}", file=sys.stderr)
    raise SystemExit(1)
print("Version consistency: OK")
PY

# --- build -----------------------------------------------------------------
rm -rf build
mkdir -p dist "$RELEASE_DIR"
uv build --out-dir dist

WHEEL="$(ls dist/evalops-"$VERSION"-*.whl)"
SDIST="dist/evalops-$VERSION.tar.gz"
test -f "$SDIST"
test -f "$WHEEL"

# --- checksums -------------------------------------------------------------
(
  cd dist
  sha256sum "$(basename "$WHEEL")" "$(basename "$SDIST")" > SHA256SUMS
)
cp dist/SHA256SUMS "$RELEASE_DIR/SHA256SUMS"

# --- SBOM ------------------------------------------------------------------
"$PYTHON" scripts/release/generate_sbom.py --out "$RELEASE_DIR/sbom.cdx.json"

# --- artifact install check ------------------------------------------------
if [ "$SKIP_INSTALL_CHECK" = "0" ]; then
  CHECK_ROOT="${RELEASE_CHECK_ROOT:-/tmp/opencode/oss-010/release-check}"
  rm -rf "$CHECK_ROOT"
  mkdir -p "$CHECK_ROOT"
  "$PYTHON" -m venv "$CHECK_ROOT/venv"
  "$CHECK_ROOT/venv/bin/python" -m pip install --quiet --upgrade pip
  "$CHECK_ROOT/venv/bin/python" -m pip install --quiet "$WHEEL"
  "$CHECK_ROOT/venv/bin/benchy" --version
  BENCHY_HOME="$CHECK_ROOT/home" BENCHY_PORT=8810 \
    "$CHECK_ROOT/venv/bin/benchy" doctor --json > "$CHECK_ROOT/doctor.json" || {
      echo "doctor failed; output follows" >&2
      cat "$CHECK_ROOT/doctor.json" >&2
      exit 1
    }
  # Run from a neutral directory (no checkout on sys.path) so this proves the
  # installed artifact, not the working tree.
  (
    cd "$CHECK_ROOT"
    "$CHECK_ROOT/venv/bin/python" - "$VERSION" <<'PY'
import os
import sys
import benchy
import evalops
expected = sys.argv[1]
assert benchy.__version__ == expected, benchy.__version__
assert evalops.__version__ == expected, evalops.__version__
for module in (benchy, evalops):
    path = os.path.realpath(module.__file__)
    assert path.startswith(os.path.realpath(sys.prefix)), path
print(
    f"Import check: benchy {benchy.__version__} / evalops {evalops.__version__} "
    f"from {os.path.dirname(benchy.__file__)}"
)
PY
  )
fi

echo
echo "Artifacts:"
sha256sum "$WHEEL" "$SDIST"
echo "Checksums: $RELEASE_DIR/SHA256SUMS"
echo "SBOM:      $RELEASE_DIR/sbom.cdx.json"
echo
echo "Not done by this script: signing, tagging, or publishing (OSS-008/OSS-009)."
