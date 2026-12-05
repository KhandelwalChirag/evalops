#!/usr/bin/env bash
# Local CI gate: run the required checks on a PR head and post a `local-ci`
# commit status. Replaces GitHub-hosted Actions on this repo (no billing).
#
# Usage: ops/bin/local-ci.sh <pr-number>
# Exit: 0 success, 1 failed, 2 usage/lock/infra.
set -uo pipefail
export PATH="$HOME/.local/bin:$PATH"

OWNER_REPO="KhandelwalChirag/evalops"
ROOT="/mnt/c/Users/hkhan/evalops"
PR="${1:-}"
LOG_DIR="$ROOT/ops/reports/ci"
LOCK="${LOCAL_CI_LOCK:-/tmp/benchy-local-ci.lock}"

if [ -z "$PR" ]; then echo "usage: local-ci.sh <pr-number>" >&2; exit 2; fi
if ! mkdir "$LOCK" 2>/dev/null; then
  echo "local-ci is already running (lock $LOCK)" >&2
  exit 2
fi
# Owner metadata lets the sweep tell a live run from an orphaned lock.
printf 'pid=%s since=%s host=%s\n' "$$" "$(date +%s)" "$(hostname 2>/dev/null || echo wsl)" \
  > "$LOCK/owner" 2>/dev/null || true
# No trap here: cleanup() below installs the single EXIT trap that also removes
# the lock. A second trap would replace this one and leak the lock.

mkdir -p "$LOG_DIR"
cd "$ROOT" || exit 2

META=$(gh pr view "$PR" --json headRefOid,headRefName,baseRefName,isCrossRepository,url 2>/dev/null) || {
  echo "cannot read PR #$PR" >&2; exit 2;
}
SHA=$(printf '%s' "$META" | python3 -c 'import sys,json; print(json.load(sys.stdin)["headRefOid"])')
BRANCH=$(printf '%s' "$META" | python3 -c 'import sys,json; print(json.load(sys.stdin)["headRefName"])')
BASE=$(printf '%s' "$META" | python3 -c 'import sys,json; print(json.load(sys.stdin)["baseRefName"])')
CROSS=$(printf '%s' "$META" | python3 -c 'import sys,json; print(json.load(sys.stdin)["isCrossRepository"])')
URL=$(printf '%s' "$META" | python3 -c 'import sys,json; print(json.load(sys.stdin)["url"])')

if [ "$CROSS" = "True" ]; then
  echo "PR #$PR is from a fork; local CI cannot guarantee the head. Skipping." >&2
  exit 2
fi

LOG="$LOG_DIR/pr-${PR}-${SHA:0:12}.log"
WT="$ROOT/.worktrees/ci-pr-${PR}"
STATUS_API="repos/${OWNER_REPO}/statuses/${SHA}"

post_status() {
  local state="$1" desc="$2"
  gh api -X POST "$STATUS_API" \
    -f state="$state" -f context="local-ci" \
    -f description="$desc" -f target_url="$URL" >/dev/null 2>&1 || true
}

cleanup() {
  git worktree remove --force "$WT" >/dev/null 2>&1 || true
  rm -rf "$WT" 2>/dev/null || true
  # The lock must be released here, not in an earlier trap: a second
  # `trap ... EXIT` replaces the first, so a separate lock trap silently never
  # runs and every completed run leaks the lock (observed at 21:31 and 22:11).
  rm -rf "$LOCK" 2>/dev/null || true
}
trap 'cleanup; rm -rf "$WT"' EXIT

post_status pending "local gates running on ${SHA:0:12}"

# Fresh worktree, LF checkout. Never use core.autocrlf=true here: it breaks
# shell scripts (see t_b34d83f7).
git fetch -q origin "+refs/pull/${PR}/head:refs/remotes/origin/pr/${PR}" || {
  post_status error "cannot fetch PR head"
  echo "fetch failed" >&2; exit 2;
}
git -c core.autocrlf=false worktree add --detach "$WT" "origin/pr/${PR}" >/dev/null 2>&1 || {
  post_status error "cannot create worktree"
  echo "worktree failed" >&2; exit 2;
}

cd "$WT" || exit 2
export UV_CACHE_DIR="${UV_CACHE_DIR:-$ROOT/.uv-cache}"
export UV_PROJECT_ENVIRONMENT="$WT/.venv"

run_gate() {
  local name="$1"; shift
  echo "=== $name ===" >>"$LOG"
  "$@" >>"$LOG" 2>&1
  local rc=$?
  echo "=== $name exit=$rc ===" >>"$LOG"
  return $rc
}

FAILED=""
{
  echo "PR #$PR  $URL"
  echo "head $SHA  base $BASE  branch $BRANCH"
  echo "started $(date -Is)"
} >"$LOG"

if ! run_gate "venv" uv venv --python 3.12; then
  FAILED="venv"
elif ! run_gate "install" uv pip install -e ".[dev]"; then
  FAILED="install"
elif ! run_gate "pytest" uv run pytest -q; then
  FAILED="pytest"
elif ! run_gate "security" uv run python scripts/security_audit.py; then
  FAILED="security"
fi

echo "finished $(date -Is)" >>"$LOG"

if [ -z "$FAILED" ]; then
  post_status success "local gates: pytest + security passed (${SHA:0:12})"
  gh pr comment "$PR" --body "## [bot:local-ci] green

\`local-ci\` passed on \`${SHA:0:12}\`: full \`pytest -q\` + \`scripts/security_audit.py\`.
Log: \`${LOG#/mnt/c/Users/hkhan/evalops/}\`" >/dev/null 2>&1 || true
  echo "GREEN PR #$PR $SHA"
  exit 0
else
  post_status failure "local gates failed: $FAILED (${SHA:0:12})"
  TAIL=$(tail -n 30 "$LOG" 2>/dev/null | sed 's/`/\\`/g')
  gh pr comment "$PR" --body "## [bot:local-ci] red — $FAILED

\`${SHA:0:12}\` failed at **$FAILED**. Full log: \`${LOG#/mnt/c/Users/hkhan/evalops/}\`

\`\`\`text
$TAIL
\`\`\`" >/dev/null 2>&1 || true
  echo "RED PR #$PR $SHA at $FAILED"
  exit 1
fi
