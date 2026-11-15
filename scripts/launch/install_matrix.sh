#!/usr/bin/env bash
# Expensive half of the install matrix: install this checkout into a fresh
# virtualenv with the selected Python and exercise the installed entry point.
#
# CI runs this on ubuntu-latest and macos-latest for Python 3.11, 3.12, 3.13.
# It needs network access for build/runtime dependencies; the cheap contract
# checks in install_matrix.py run without network.
set -euo pipefail

PYTHON_BIN="${PYTHON_BIN:-python3}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/benchy-install-matrix.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

say() { printf '%s\n' "$*"; }

say "Install matrix: $("$PYTHON_BIN" -V 2>&1) on $(uname -s) ($ROOT)"
"$PYTHON_BIN" -m venv "$WORK/venv"
"$WORK/venv/bin/python" -m pip install --quiet --upgrade pip
"$WORK/venv/bin/python" -m pip install --quiet -e "$ROOT"

BENCHY="$WORK/venv/bin/benchy"
PY="$WORK/venv/bin/python"
export BENCHY_HOME="$WORK/home"
export BENCHY_RUNTIME="simulated"
export BENCHY_PORT="0"

say "Installed: $("$BENCHY" --version)"
"$BENCHY" dashboard --json > "$WORK/dashboard.json"
"$PY" - "$WORK/dashboard.json" <<'PY'
import json
import sys

payload = json.loads(open(sys.argv[1], encoding="utf-8").read())
assert payload["url"].startswith("http://127.0.0.1:"), payload
print(f"dashboard: {payload['url']} (source={payload['source']})")
PY

"$BENCHY" doctor --json > "$WORK/doctor.json" || {
  cat "$WORK/doctor.json"
  echo "benchy doctor reported a required failure" >&2
  exit 1
}
"$PY" - "$WORK/doctor.json" <<'PY'
import json
import sys

payload = json.loads(open(sys.argv[1], encoding="utf-8").read())
assert payload["ok"] is True, payload
required = {name: check for name, check in payload["checks"].items() if check.get("required")}
failed = [name for name, check in required.items() if check["status"] == "fail"]
assert not failed, failed
print("doctor: required checks pass (" + ", ".join(sorted(required)) + ")")
PY

# The actual installer must select this checkout and must not write in dry-run.
cd "$ROOT"
BENCHY_INSTALL_DRY_RUN=1 BENCHY_INSTALL_DIR="$WORK/dry-src" HOME="$WORK/dry-home" \
  bash "$ROOT/install.sh" > "$WORK/install-dry-run.txt"
grep -q "Dry run: no files were written" "$WORK/install-dry-run.txt"
grep -q "Would run: benchy up --open" "$WORK/install-dry-run.txt"
[ ! -d "$WORK/dry-src" ] || { echo "dry-run wrote BENCHY_INSTALL_DIR" >&2; exit 1; }
[ ! -d "$WORK/dry-home" ] || { echo "dry-run wrote HOME" >&2; exit 1; }
say "installer dry-run: no writes"

"$PY" "$ROOT/scripts/launch/install_matrix.py" --check --json > "$WORK/matrix.json"
"$PY" - "$WORK/matrix.json" <<'PY'
import json
import sys

payload = json.loads(open(sys.argv[1], encoding="utf-8").read())
assert payload["ok"] is True, payload
assert payload["platform"] in {"linux", "wsl", "macos"}, payload
print(f"install matrix checks: pass ({payload['platform']}, Python {payload['python']})")
PY

say "Install matrix: PASS"
