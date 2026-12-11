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
#   CRON_TREE_ROOT    pinned tree          (default C:/Users/hkhan/evalops-cron)
#   CRON_TREE_REMOTE  remote to refresh    (default origin)
#   CRON_TREE_URL     origin URL that tree must fetch from (default: canonical)
#   CRON_TREE_STATE   one-line ledger      (default: hermes cache, see below)
#   CRON_TREE_DEPTH   re-exec guard; set by this script for the child
set -uo pipefail

# The default is the wrapper's native spelling on purpose. This host disables
# MSYS argument conversion, so `git -C /c/...` is handed to git.exe unchanged and
# cannot be opened; a default that git cannot read is worse than no default,
# because the missing-tree check passes in bash (/c/... IS that directory) and
# the failure then shows up as a refresh error (t_6941e56d review observation
# F2). The deployed wrapper always passes --tree, so this only matters to a human
# running the script by hand — and it must work there. In WSL the same tree is
# /mnt/c/Users/hkhan/evalops-cron: the default is the Windows-side spelling
# because the cron itself runs host-side, and a WSL caller passes --tree.
ROOT="${CRON_TREE_ROOT:-C:/Users/hkhan/evalops-cron}"
REMOTE="${CRON_TREE_REMOTE:-origin}"
CANON_URL="${CRON_TREE_URL:-https://github.com/KhandelwalChirag/evalops.git}"
BRANCH="refs/heads/master"
PIN_REF="refs/remotes/$REMOTE/master"
STATE="${CRON_TREE_STATE:-C:/Users/hkhan/AppData/Local/hermes/cache/benchy-cron-tree.state}"
DRY=0
SCRIPT=""

usage() {
  printf 'usage: %s [--tree DIR] [--dry-run] -- <script> [args...]\n' "${0##*/}"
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

# 0a. The tree must fetch from the canonical repository, and this is checked
#     before anything is stashed, fetched or reset. Anyone who can write to the
#     tree can repoint `remote.origin.url`; `git status --porcelain` stays empty
#     for a config edit, so the dirty check never fires, the fetch "succeeds", the
#     reset pins to the attacker's master and the next tick execs it under a
#     normal-looking `ops @<sha>` stamp — the one stealthy path left once edited
#     files are stashed and local commits are reset (t_6941e56d review observation
#     F3). A refusal is not reported once: it repeats until an operator fixes it,
#     because unlike a refresh failure nothing ran and no pin is being kept warm.
origin_url=$(git -C "$ROOT" config --get remote.origin.url 2>/dev/null)
if [ "$origin_url" != "$CANON_URL" ]; then
  printf 'Pinned cron tree at %s fetches from %s, not %s; refusing to run it.\n' \
    "$ROOT" "${origin_url:-<no origin URL>}" "$CANON_URL"
  printf 'Nothing ran. A swapped origin is how edited code would ride in as a normal pin (POLICY §Pinned cron tree). Fix it once with:\n'
  printf '  git -C %s remote set-url origin %s\n' "$ROOT" "$CANON_URL"
  exit 3
fi

head_sha() { git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || printf 'none'; }

# 0. Re-entrancy, before anything is written: a call that re-enters this script
#    must not stash, report or pin on its way out. (Review observation, 12-11:
#    the guard used to sit after the tree mutations it was meant to prevent.)
if [ "${CRON_TREE_DEPTH:-0}" -ge 1 ]; then
  printf 'cron-tree: refusing to re-enter the pinned tree (CRON_TREE_DEPTH=%s).\n' "$CRON_TREE_DEPTH"
  exit 3
fi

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
  # current/pending are claims about two SHAs. When either is missing there is
  # nothing to compare, and comparing two empty strings used to print
  # `refresh=current` for a tree git could not even open — the class of bug this
  # script exists to prevent (t_6941e56d review observation F2).
  cur=$(git -C "$ROOT" rev-parse --verify --quiet HEAD 2>/dev/null)
  if [ -z "${target:-}" ]; then
    printf 'refresh=unknown (no %s in %s)\n' "$PIN_REF" "$ROOT"
  elif [ -z "${cur:-}" ]; then
    printf 'refresh=unknown (%s has no resolvable HEAD)\n' "$ROOT"
  elif [ "$target" = "$cur" ]; then
    printf 'refresh=current\n'
  else
    printf 'refresh=pending\n'
  fi
  exit 0
fi

# Whatever is reported below was caused THIS tick, so the recovery line must wait
# for a later one — a tick that says "had uncommitted paths, stashed them" and
# "is current again" in the same breath reads as if nothing happened.
REPORTED=0

# 2. Uncommitted paths in the pinned tree are an invariant break: nothing is
#    supposed to write here (the entrypoints keep their state elsewhere). Stash
#    rather than discard, so an operator can still recover whatever it was, and
#    never run the edited copy — an edited cron script is exactly the trust hole
#    this tree exists to close. If the stash itself fails there is no safe
#    version to run, so the run is refused instead of resetting over the edits.
dirty=$(git -C "$ROOT" status --porcelain 2>/dev/null | wc -l | tr -d ' ')
if [ "${dirty:-0}" -gt 0 ]; then
  if stash_err=$(git -C "$ROOT" stash push --include-untracked --quiet \
      -m "cron-tree: unauthorized edits stashed $(date -Is)" 2>&1); then
    stash_ref=$(git -C "$ROOT" rev-parse --short refs/stash 2>/dev/null)
    report_once "dirty:${stash_ref:-none}:$(head_sha)" \
      "Pinned cron tree had $dirty uncommitted path(s); stashed as ${stash_ref:-unknown} and pinned it back to $REMOTE/master. Cards must never edit $ROOT — the cron runs what is on master (POLICY §Pinned cron tree)."
  else
    report_once "dirty-unstashable:$dirty:$(head_sha)" \
      "Pinned cron tree has $dirty uncommitted path(s) that could not be stashed ($(printf '%s' "$stash_err" | head -1)); refusing to run it — an edited cron script is the trust hole this tree exists to close. Move the edits out of $ROOT (POLICY §Pinned cron tree)."
    exit 3
  fi
  REPORTED=1
fi

# 3. Pin. A commit made IN the tree (not just an edited file) is reported too:
#    reset --hard drops it, and the next thing that runs is master's code, so
#    without a line the only trace is the reflog.
if [ -n "${target:-}" ]; then
  if [ "$(git -C "$ROOT" rev-parse HEAD 2>/dev/null)" != "$target" ]; then
    ahead=$(git -C "$ROOT" rev-list --count "$target..HEAD" 2>/dev/null || printf 0)
    if [ "${ahead:-0}" -gt 0 ]; then
      report_once "local-commits:$ahead:$(head_sha):$target" \
        "Pinned cron tree carried $ahead local commit(s) ($(head_sha) -> ${target:0:7}); reset to $REMOTE/master. Cards must never commit in $ROOT — recover them with 'git -C $ROOT reflog' (POLICY §Pinned cron tree)."
      REPORTED=1
    fi
    if ! git -C "$ROOT" reset --quiet --hard "$target" 2>/dev/null; then
      report_once "reset:$target:$(head_sha)" \
        "Pinned cron tree could not be moved to ${target:0:7}; running $(head_sha) (last known good)."
      REPORTED=1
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
elif [ "$REPORTED" = 0 ]; then
  report_clear "$sha"
fi

# 5. Exec from the tree.
entry="$ROOT/ops/bin/$SCRIPT"
if [ ! -f "$entry" ]; then
  printf 'Pinned cron tree has no ops/bin/%s at %s; nothing ran.\n' "$SCRIPT" "$sha"
  exit 3
fi
CRON_TREE_ROOT="$ROOT" CRON_TREE_SHA="$sha" CRON_TREE_DEPTH=$((${CRON_TREE_DEPTH:-0} + 1)) \
  exec bash "$entry" "$@"
