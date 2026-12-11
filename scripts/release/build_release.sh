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
# The wheel is built from the source tree, never from the sdist: `uv build` with
# no flags builds the sdist first and then the wheel *from that sdist*, where
# `build_py` runs in an unpacked copy with no `.git` and the build stamp
# (`benchy/_build_stamp.json`, setup.py) can only record `commit: null`
# (t_54df7455). `uv build --wheel` computes the stamp where `.git` still is.
rm -rf build
mkdir -p dist "$RELEASE_DIR"
uv build --wheel --out-dir dist
uv build --sdist --out-dir dist

WHEEL="$(ls dist/evalops-"$VERSION"-*.whl)"
SDIST="dist/evalops-$VERSION.tar.gz"
test -f "$SDIST"
test -f "$WHEEL"

# --- build identity --------------------------------------------------------
# A wheel from a git checkout must be able to name the commit it was built from
# (t_de977a4d); a release artifact that cannot is unattributable. Fail here, not
# at a user's `benchy --version`. `diff-index` is the exact command
# `build_stamp.stamp_for` uses, so the comparison is apples-to-apples.
GIT_COMMIT="$(git rev-parse HEAD 2>/dev/null || true)"
[ "${#GIT_COMMIT}" -eq 40 ] || GIT_COMMIT=""
EXPECTED_DIRTY=""
if [ -n "$GIT_COMMIT" ]; then
  if git diff-index --quiet HEAD -- 2>/dev/null; then EXPECTED_DIRTY=false; else EXPECTED_DIRTY=true; fi
fi

"$PYTHON" - "$WHEEL" "$GIT_COMMIT" "$EXPECTED_DIRTY" <<'PY'
import json
import sys
import zipfile
from pathlib import Path

wheel, commit, dirty = sys.argv[1], sys.argv[2], sys.argv[3]
with zipfile.ZipFile(wheel) as archive:
    try:
        stamp = json.loads(archive.read("benchy/_build_stamp.json").decode("utf-8"))
    except KeyError:
        raise SystemExit(f"wheel {wheel} carries no benchy/_build_stamp.json")

if not commit:
    print(f"Build identity: unstamped ({Path(wheel).name}); source is not a git checkout")
    raise SystemExit(0)

problems: list[str] = []
if stamp.get("commit") != commit:
    problems.append(f"stamp commit {stamp.get('commit')!r} != checkout HEAD {commit}")
if stamp.get("dirty") is not (dirty == "true"):
    problems.append(f"stamp dirty {stamp.get('dirty')!r} != checkout state {dirty}")
if problems:
    print(f"build identity failed for {Path(wheel).name}:", file=sys.stderr)
    for problem in problems:
        print(f"  - {problem}", file=sys.stderr)
    print("  (a wheel built through the sdist round-trip has no .git to stamp)", file=sys.stderr)
    raise SystemExit(1)
print(f"Build identity: OK ({Path(wheel).name} is {commit[:12]}, dirty {dirty})")
PY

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
  VERSION_LINE="$("$CHECK_ROOT/venv/bin/benchy" --version)"
  echo "$VERSION_LINE"
  # `benchy --version` is where a user first asks which code they are running;
  # a git-sourced release must answer with the commit, not "unstamped build".
  if [ -n "$GIT_COMMIT" ]; then
    case "$VERSION_LINE" in
      *"(commit ${GIT_COMMIT:0:12})"*)
        echo "Version line: names the build commit ${GIT_COMMIT:0:12}" ;;
      *)
        echo "benchy --version does not name this build's commit ${GIT_COMMIT:0:12}:" >&2
        echo "  $VERSION_LINE" >&2
        exit 1 ;;
    esac
  fi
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
    "$CHECK_ROOT/venv/bin/python" - "$VERSION" "$GIT_COMMIT" <<'PY'
import os
import sys
import benchy
import evalops
from benchy import build_info

expected = sys.argv[1]
expected_commit = sys.argv[2] if len(sys.argv) > 2 else ""
assert benchy.__version__ == expected, benchy.__version__
assert evalops.__version__ == expected, evalops.__version__
for module in (benchy, evalops):
    path = os.path.realpath(module.__file__)
    assert path.startswith(os.path.realpath(sys.prefix)), path
# `build_identity` is exactly the dict `/api/v1/health` serves as `build`.
identity = build_info.build_identity()
if expected_commit:
    assert identity["source"] == "stamped", identity
    assert identity["commit"] == expected_commit, identity
print(
    f"Import check: benchy {benchy.__version__} / evalops {evalops.__version__} "
    f"from {os.path.dirname(benchy.__file__)}; "
    f"/health build.source={identity['source']} commit={(identity['commit'] or 'none')[:12]}"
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
