#!/usr/bin/env bash
# Benchy local installer.
#
# From a checkout:   bash install.sh
# From the internet: curl -fsSL <repo>/install.sh | bash
#
# Requires Python 3.11+ and git. Uses uv when available, then pipx, then a
# private virtualenv. It never starts a long-running server; it prints the
# dashboard command at the end.
#
# The 3.11 floor is a gate, not a label. `uv` provisions the Python it needs,
# so the host interpreter is irrelevant on that path; `pipx` builds each app's
# venv from its own default interpreter and the private-venv path uses the
# host `python3`, so those two refuse an interpreter below 3.11 before they
# clone or install, instead of failing after the banner said it was installing.
set -euo pipefail

MIN_PY_MAJOR=3
MIN_PY_MINOR=11

REPO_URL="${BENCHY_REPO_URL:-https://github.com/KhandelwalChirag/evalops.git}"
REF="${BENCHY_INSTALL_REF:-master}"
INSTALL_DIR="${BENCHY_INSTALL_DIR:-$HOME/.benchy/src}"

say() { printf '%s\n' "$*"; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

# py_at_least <version> <major> <minor>: true when <version> >= <major>.<minor>.
# Numeric per-component comparison (awk), so "3.9" is below "3.11" and an
# unparsable version fails the check instead of passing it.
py_at_least() {
  awk -v have="$1" -v want="$2.$3" 'BEGIN {
    split(have, h, "."); split(want, w, ".")
    for (i = 1; i <= 2; i++) {
      if (h[i] + 0 > w[i] + 0) exit 0
      if (h[i] + 0 < w[i] + 0) exit 1
    }
    exit 0
  }'
}

PLATFORM="linux"
case "$(uname -s 2>/dev/null || echo unknown)" in
  Darwin) PLATFORM="macos" ;;
  Linux)
    if grep -qi microsoft /proc/version 2>/dev/null; then PLATFORM="wsl"; fi
    ;;
esac
command -v python3 >/dev/null 2>&1 || fail "python3 is required"
command -v git >/dev/null 2>&1 || fail "git is required"
PY_VERSION="$(python3 -V 2>&1 | awk '{print $2}' || true)"
PY_VERSION="${PY_VERSION:-unknown}"

# Which installer runs, and which interpreter that installer will build its
# environment from. Keep the two separate: the banner must name the interpreter
# that is actually used, not just whatever `python3` happens to be.
if command -v uv >/dev/null 2>&1; then
  INSTALLER="uv"
elif command -v pipx >/dev/null 2>&1; then
  INSTALLER="pipx"
else
  INSTALLER="venv"
fi

INSTALL_PY="$PY_VERSION"
INSTALL_PY_NOTE="system python3"

# pipx builds each app venv from its own default interpreter, which need not be
# $PATH's python3, so ask it rather than blaming the host version. The probe
# runs with HOME in a throwaway dir: pipx creates its state directories on
# first use, and a dry run must not write the caller's HOME.
probe_pipx_python() {
  local probe_home pipx_py
  probe_home="$(mktemp -d 2>/dev/null || true)"
  [ -n "$probe_home" ] || return 0
  pipx_py="$(HOME="$probe_home" PIPX_HOME="$probe_home/pipx" \
    PIPX_BIN_DIR="$probe_home/bin" \
    pipx environment --value PIPX_DEFAULT_PYTHON 2>/dev/null || true)"
  rm -rf "$probe_home"
  printf '%s' "$pipx_py"
}

if [ "$INSTALLER" = "pipx" ]; then
  PIPX_PY="$(probe_pipx_python)"
  if [ -n "$PIPX_PY" ] && [ -x "$PIPX_PY" ]; then
    INSTALL_PY="$("$PIPX_PY" -V 2>&1 | awk '{print $2}' || true)"
    INSTALL_PY="${INSTALL_PY:-unknown}"
    INSTALL_PY_NOTE="pipx default interpreter ($PIPX_PY)"
  else
    INSTALL_PY_NOTE="pipx default interpreter (unreported)"
  fi
fi

say "Platform: $PLATFORM"
say "System Python: $PY_VERSION"
if [ "$INSTALLER" = "uv" ]; then
  say "Install interpreter: uv-managed Python $MIN_PY_MAJOR.$MIN_PY_MINOR+ (uv provisions its own)"
else
  say "Install interpreter: Python $INSTALL_PY ($INSTALL_PY_NOTE)"
fi

# Gate on the interpreter the chosen path will really use. `uv` downloads what
# it needs, so only the host-interpreter paths can fail this.
case "$INSTALLER" in
  uv) INSTALLER_LABEL="uv tool" ;;
  pipx) INSTALLER_LABEL="pipx" ;;
  *) INSTALLER_LABEL="private virtualenv" ;;
esac
REFUSAL=""
if [ "$INSTALLER" != "uv" ] \
  && ! py_at_least "$INSTALL_PY" "$MIN_PY_MAJOR" "$MIN_PY_MINOR"; then
  REFUSAL="benchy needs Python $MIN_PY_MAJOR.$MIN_PY_MINOR+, but the $INSTALLER_LABEL path builds its environment from Python $INSTALL_PY ($INSTALL_PY_NOTE). Install uv (it provisions its own interpreter) or a newer Python $MIN_PY_MAJOR.$MIN_PY_MINOR+."
fi
DRY_RUN="${BENCHY_INSTALL_DRY_RUN:-0}"
if [ -n "$REFUSAL" ] && [ "$DRY_RUN" != "1" ]; then
  fail "$REFUSAL"
fi

if [ -f ./pyproject.toml ] && grep -q 'name = "evalops"' ./pyproject.toml 2>/dev/null; then
  SRC="$(pwd)"
  CHECKOUT=1
  say "Installing Benchy from this checkout: $SRC"
else
  SRC="$INSTALL_DIR"
  CHECKOUT=0
fi

if [ "$DRY_RUN" = "1" ]; then
  say ""
  say "Dry run: no files were written and no packages were installed."
  if [ "$CHECKOUT" = "0" ]; then
    if [ -d "$SRC/.git" ]; then
      say "Would update checkout: $SRC"
    else
      say "Would clone $REPO_URL@$REF into $SRC"
    fi
  fi
  if [ -n "$REFUSAL" ]; then
    say "Would refuse: $REFUSAL"
  elif [ "$INSTALLER" = "uv" ]; then
    say "Would run: uv tool install --force --from $SRC evalops"
  elif [ "$INSTALLER" = "pipx" ]; then
    say "Would run: pipx install --force $SRC"
  else
    say "Would create $INSTALL_DIR/.venv and install $SRC"
  fi
  say "Would run: benchy doctor"
  say "Would run: benchy dashboard"
  say "Would run: benchy up --open"
  exit 0
fi

if [ "$CHECKOUT" = "0" ]; then
  if [ -d "$SRC/.git" ]; then
    say "Updating Benchy checkout: $SRC"
    git -C "$SRC" fetch --quiet origin "$REF" || fail "could not fetch $REF from $REPO_URL"
    git -C "$SRC" checkout --quiet FETCH_HEAD
  else
    say "Cloning Benchy into $SRC"
    mkdir -p "$(dirname "$SRC")"
    git clone --quiet --depth 1 --branch "$REF" "$REPO_URL" "$SRC" \
      || fail "could not clone $REPO_URL (private repos need access)"
  fi
fi

case "$INSTALLER" in
  uv)
    say "Installing with uv tool..."
    uv tool install --force --from "$SRC" evalops
    BIN_DIR="$(uv tool dir --bin 2>/dev/null || true)"
    if [ -n "$BIN_DIR" ]; then export PATH="$BIN_DIR:$PATH"; fi
    ;;
  pipx)
    say "Installing with pipx..."
    pipx install --force "$SRC"
    ;;
  venv)
    VENV="$INSTALL_DIR/.venv"
    say "uv/pipx not found; creating a private virtualenv at $VENV"
    python3 -m venv "$VENV"
    "$VENV/bin/python" -m pip install --quiet --upgrade pip
    "$VENV/bin/python" -m pip install --quiet "$SRC"
    mkdir -p "$HOME/.local/bin"
    ln -sf "$VENV/bin/benchy" "$HOME/.local/bin/benchy"
    export PATH="$HOME/.local/bin:$PATH"
    say "Add $HOME/.local/bin to PATH if it is not already there."
    ;;
esac

command -v benchy >/dev/null 2>&1 || fail "benchy was installed but is not on PATH"

say ""
say "Benchy installed."
say "  benchy doctor      # first-run checks"
say "  benchy up --open   # start the live dashboard"
say ""
benchy doctor || true
say ""
benchy dashboard || true
