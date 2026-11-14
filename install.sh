#!/usr/bin/env bash
# Benchy local installer.
#
# From a checkout:   bash install.sh
# From the internet: curl -fsSL <repo>/install.sh | bash
#
# Requires Python 3.11+ and git. Uses uv when available, then pipx, then a
# private virtualenv. It never starts a long-running server; it prints the
# dashboard command at the end.
set -euo pipefail

REPO_URL="${BENCHY_REPO_URL:-https://github.com/KhandelwalChirag/evalops.git}"
REF="${BENCHY_INSTALL_REF:-master}"
INSTALL_DIR="${BENCHY_INSTALL_DIR:-$HOME/.benchy/src}"

say() { printf '%s\n' "$*"; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

command -v python3 >/dev/null 2>&1 || fail "python3 is required"
command -v git >/dev/null 2>&1 || fail "git is required"

if [ -f ./pyproject.toml ] && grep -q 'name = "evalops"' ./pyproject.toml 2>/dev/null; then
  SRC="$(pwd)"
  say "Installing Benchy from this checkout: $SRC"
else
  SRC="$INSTALL_DIR"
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

if command -v uv >/dev/null 2>&1; then
  say "Installing with uv tool..."
  uv tool install --force --from "$SRC" evalops
  BIN_DIR="$(uv tool dir --bin 2>/dev/null || true)"
  [ -n "$BIN_DIR" ] && export PATH="$BIN_DIR:$PATH"
elif command -v pipx >/dev/null 2>&1; then
  say "Installing with pipx..."
  pipx install --force "$SRC"
else
  VENV="$INSTALL_DIR/.venv"
  say "uv/pipx not found; creating a private virtualenv at $VENV"
  python3 -m venv "$VENV"
  "$VENV/bin/python" -m pip install --quiet --upgrade pip
  "$VENV/bin/python" -m pip install --quiet "$SRC"
  mkdir -p "$HOME/.local/bin"
  ln -sf "$VENV/bin/benchy" "$HOME/.local/bin/benchy"
  export PATH="$HOME/.local/bin:$PATH"
  say "Add $HOME/.local/bin to PATH if it is not already there."
fi

command -v benchy >/dev/null 2>&1 || fail "benchy was installed but is not on PATH"

say ""
say "Benchy installed."
say "  benchy doctor      # first-run checks"
say "  benchy up --open   # start the live dashboard"
say ""
benchy doctor || true
say ""
benchy dashboard || true
