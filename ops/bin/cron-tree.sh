#!/usr/bin/env bash
# Pinned cron tree: refresh a dedicated clone of origin/master and exec the
# entrypoint FROM THAT TREE, so a merged ops fix is live on the next tick.
#
# Why (t_6941e56d): the cron entry point used to exec
# `/c/Users/hkhan/evalops/ops/bin/watchdog.sh` — the human checkout, which sat 95
# commits behind master with 49 dirty paths. #199 merged at 19:58 and the false
# "shared .venv is broken" alarm kept firing at 20:01 and 20:16, because the
# process that runs predated the fix. Every watchdog improvement of the previous
# days was in the same position: correct on master, absent from the process that
# runs. That is the failure this file exists to end (ops/POLICY.md §Pinned cron
# tree).
#
# The invariant, in one line: **the cron executes from a pinned tree, and a
# dirty human checkout is never in the execution path.**
#
# What this does, in order, on every invocation: fetch origin/master; stash (not
# discard) any uncommitted path and say so, because cards must not edit this
# tree; move the tree to the pin; exec `ops/bin/<script>` from the tree with
# CRON_TREE_SHA exported so a message can name the code that produced it. A
# refresh that fails runs the last known good commit and says so once per
# distinct failure — silence about running old code is the bug, not the noise.
#
# Usage:
#   ops/bin/cron-tree.sh [--tree DIR] [--dry-run] -- <script> [args...]
#   ops/bin/cron-tree.sh --tree DIR --dry-run -- watchdog.sh     # resolve only
#
#   <script> is a bare file name under the tree's ops/bin/ (no path separators).
#   The script's own exit status is this invocation's status. The pinned ref is
#   master and nothing else: there is deliberately no knob to fetch another
#   branch, because a tree that runs an arbitrary branch would be the same trust
#   hole one level down (t_6941e56d review R3 measured `--ref refs/heads/feature`
#   running that branch's code from a "pinned" tree).
#
# Exit: the script's status, or 2 usage, 3 the tree is missing/unusable (then
#       nothing ran and the message says what to do about it).
#
# Knobs (env):
#   CRON_TREE_ROOT    pinned tree          (default /c/Users/hkhan/evalops-cron)
#   CRON_TREE_REMOTE  remote to refresh    (default origin)
#   CRON_TREE_STATE   one-line ledger      (default: hermes cache, see below)
#   CRON_TREE_DEPTH   re-exec guard; set by this script for the child
set -uo pipefail

ROOT="${CRON_TREE_ROOT:-/c/Users/hkhan/evalops-cron}"
REMOTE="${CRON_TREE_REMOTE:-origin}"
BRANCH="refs/heads/master"
PIN_REF="refs/remotes/$REMOTE/master"
STATE="${CRON_TREE_STATE:-C:/Users/hkhan/AppData/Local/hermes/cache/benchy-cron-tree.state}"
DRY=0
SCRIPT=""

usage() {
  printf 'usage: %s [--tree DIR] [--ref REF] [--dry-run] -- <script> [args...]\n' "${0##*/}"
  printf '       <script> is a bare name under the pinned tree'"'"'s ops/bin/ (e.g. watchdog.sh)\n'
  exit 2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --tree) [ "$#" -ge 2 ] || usage; ROOT="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --) shift; [ "$#" -ge 1 ] || usage; SCRIPT="$1"; shift; break ;;
    -h|--help) usage ;;
    *) usage ;;
  esac
done
[ -n "$SCRIPT" ] || usage
case "$SCRIPT" in
  */*|.|..) printf 'cron-tree: <%s> must be a bare name under ops/bin/ (no path).\n' "$SCRIPT"; exit 2 ;;
esac

# One line per distinct condition. A refresh failure that repeats every tick is
# the same condition; a second, different failure is not.
report_once() {
  local key="$1"; shift
  [ "$(cat "$STATE" 2>/dev/null)" = "$key" ] && return 0
  mkdir -p "${STATE%/*}" 2>/dev/null
  printf '%s' "$key" >"$STATE" 2>/dev/null
  printf '%s\n' "$*"
}
# Recovered: say it once, then keep the tick silent again.
report_clear() {
  [ -s "$STATE" ] || return 0
  rm -f "$STATE" 2>/dev/null
  printf 'Pinned cron tree is current again: %s (running %s).\n' "$ROOT" "$1"
}

if [ ! -d "$ROOT/.git" ]; then
  printf 'Pinned cron tree is missing at %s, so nothing ran. Create it once with:\n' "$ROOT"
  printf '  git clone https://github.com/KhandelwalChirag/evalops.git %s\n' "$ROOT"
  printf 'The cron must never fall back to a human checkout (POLICY §Pinned cron tree).\n'
  exit 3
fi

head_sha() { git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || printf 'none'; }

# 1. Refresh. stderr is captured (and kept to one line) so a network failure is
#    named in the message instead of vanishing into the cron log.
fetch_err=""
if ! fetch_err=$(git -C "$ROOT" fetch --quiet --prune "$REMOTE" "+$BRANCH:$PIN_REF" 2>&1 >/dev/null); then
  fetch_err=$(printf '%s' "$fetch_err" | head -1)
fi
target=$(git -C "$ROOT" rev-parse --verify --quiet "$PIN_REF" 2>/dev/null)

if [ "$DRY" = 1 ]; then
  printf 'tree=%s head=%s target=%s script=%s/%s\n' "$ROOT" "$(head_sha)" "${target:0:7}" "$ROOT/ops/bin" "$SCRIPT"
  [ -n "${fetch_err:-}" ] && printf 'refresh=failed %s\n' "$fetch_err"
  [ "${target:-}" = "$(git -C "$ROOT" rev-parse HEAD 2>/dev/null)" ] && printf 'refresh=current\n' || printf 'refresh=pending\n'
  exit 0
fi

# 2. Uncommitted paths in the pinned tree are an invariant break: nothing is
#    supposed to write here (the entrypoints keep their state elsewhere). Stash
#    rather than discard, so an operator can still recover whatever it was, and
#    never run the edited copy — an edited cron script is exactly the trust hole
#    this tree exists to close.
dirty=$(git -C "$ROOT" status --porcelain 2>/dev/null | wc -l | tr -d ' ')
if [ "${dirty:-0}" -gt 0 ]; then
  stash_ref=$(git -C "$ROOT" stash push --include-untracked --quiet \
      -m "cron-tree: unauthorized edits stashed $(date -Is)" 2>/dev/null && \
    git -C "$ROOT" rev-parse --short refs/stash 2>/dev/null)
  report_once "dirty:${stash_ref:-none}:$(head_sha)" \
    "Pinned cron tree had $dirty uncommitted path(s); stashed as ${stash_ref:-<failed>} and pinned it back to $REMOTE/master. Cards must never edit $ROOT — the cron runs what is on master (POLICY §Pinned cron tree)."
fi

# 3. Pin.
if [ -n "${target:-}" ]; then
  if [ "$(git -C "$ROOT" rev-parse HEAD 2>/dev/null)" != "$target" ]; then
    if ! git -C "$ROOT" reset --quiet --hard "$target" 2>/dev/null; then
      report_once "reset:$target:$(head_sha)" \
        "Pinned cron tree could not be moved to ${target:0:7}; running $(head_sha) (last known good)."
    fi
  fi
fi
sha=$(head_sha)

# 4. Say when we are running stale code, once per distinct condition.
if [ -n "${fetch_err:-}" ]; then
  report_once "stale:fetch:$sha:${fetch_err:0:80}" \
    "Pinned cron tree could not refresh from $REMOTE ($fetch_err); running $sha (last known good) — merges are NOT live."
elif [ -n "${target:-}" ] && [ "$(git -C "$ROOT" rev-parse HEAD 2>/dev/null)" != "$target" ]; then
  report_once "stale:pin:$sha:$target" \
    "Pinned cron tree is at $sha, not ${target:0:7} (reset failed); merges are NOT live."
else
  report_clear "$sha"
fi

# 5. Exec from the tree. The depth guard makes a loop (an entrypoint that
#    re-enters this script) fail loudly instead of recursing until the cron
#    kills the tick.
if [ "${CRON_TREE_DEPTH:-0}" -ge 1 ]; then
  printf 'cron-tree: refusing to re-enter the pinned tree (CRON_TREE_DEPTH=%s).\n' "$CRON_TREE_DEPTH"
  exit 3
fi
entry="$ROOT/ops/bin/$SCRIPT"
if [ ! -f "$entry" ]; then
  printf 'Pinned cron tree has no ops/bin/%s at %s; nothing ran.\n' "$SCRIPT" "$sha"
  exit 3
fi
CRON_TREE_ROOT="$ROOT" CRON_TREE_SHA="$sha" CRON_TREE_DEPTH=$((${CRON_TREE_DEPTH:-0} + 1)) \
  exec bash "$entry" "$@"
