#!/usr/bin/env bash
# close-superseded — close a PR only after proving its change is on master.
#
# On 2026-12-10 PR #199 was closed as "superseded by the batch" five minutes
# after it opened, with no merge and no comment, while master still carried the
# unpatched file (t_550dddd9). Closing is an action that changes state; it was
# taken on a guess where a merge has to prove a green head. This is the proof
# step a close-as-superseded must go through.
#
# It closes only when every file the PR changes is already on the target branch,
# and it comments which commit carried each file. When it cannot prove that, it
# comments the files it could not find on the target and leaves the PR open.
# "Superseded by the batch" is not evidence; the patch on master is.
#
# Usage:
#   ops/bin/close-superseded.sh <pr> [--dry-run]
#
# Two proofs, either of which settles a file:
#   1. ancestry — the PR head is an ancestor of the target, so the exact commits
#      are in its history (a merge commit or a fast-forward carried them);
#   2. containment — the PR's patch for that file reverse-applies cleanly to the
#      target's tree, i.e. every line the PR adds is present there and every
#      line it removes is gone. Identical blobs are the fast path.
# A file that satisfies neither is named in a refusal comment. The PR stays
# open and exits 1: an unproven close is the incident this script exists for.
#
# Exit: 0 closed, or already closed/merged (nothing to do);
#       1 refused — the change is not proven on the target;
#       2 usage, or the repo/gh/target/head could not be read at all.
#
# Acceptance tests: ops/bin/test-close-superseded
#
# Knobs (env):
#   CS_ROOT    checkout to read (default: this script's repo root)
#   CS_GH      gh binary (default: gh on PATH)
#   CS_TARGET  target ref (default: origin/master)
#   CS_FETCH   fetch the target and the PR head before deciding (default: 1;
#              0 reads only the refs already in the checkout)
#   CS_AGENT   name in the `[bot:<name>]` comment prefix (default: lead)
set -uo pipefail

ROOT_DEFAULT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
ROOT="${CS_ROOT:-$ROOT_DEFAULT}"
TARGET="${CS_TARGET:-origin/master}"
GH_BIN="${CS_GH:-gh}"
FETCH="${CS_FETCH:-1}"
AGENT="${CS_AGENT:-lead}"

PR=""
DRY_RUN=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
      # The leading comment block above is the help text.
      awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' \
        "${BASH_SOURCE[0]}"
      exit 0 ;;
    --*)
      echo "close-superseded: unknown argument: $1" >&2
      exit 2 ;;
    *)
      if [ -n "$PR" ]; then
        echo "close-superseded: one PR per invocation" >&2
        exit 2
      fi
      PR="$1" ;;
  esac
  shift
done
case "$PR" in
  ''|*[!0-9]*)
    echo "usage: close-superseded.sh <pr-number> [--dry-run]" >&2
    exit 2 ;;
esac

cd "$ROOT" 2>/dev/null || {
  echo "close-superseded: no checkout at $ROOT" >&2
  exit 2
}
git rev-parse --git-dir >/dev/null 2>&1 || {
  echo "close-superseded: $ROOT is not a git checkout" >&2
  exit 2
}

# ---------------------------------------------------------------- the PR
META=$("$GH_BIN" pr view "$PR" \
  --json number,state,headRefOid,headRefName,url,mergedAt,files 2>/dev/null) || {
  echo "close-superseded: cannot read PR #$PR with $GH_BIN" >&2
  exit 2
}
# The PR's file list comes from GitHub, not from `git diff` against the target:
# an already-merged head has no merge-base left to diff against, and the list
# GitHub shows on the PR is the change being claimed as superseded.
META_TEXT=$(printf '%s' "$META" | python3 -c '
import sys, json
d = json.load(sys.stdin)
head = d.get("headRefOid") or ""
print("%s\t%s" % (d.get("state") or "", head))
for f in d.get("files") or []:
    path = (f or {}).get("path") or ""
    if path:
        print(path)
' 2>/dev/null) || { echo "close-superseded: cannot parse the PR metadata" >&2; exit 2; }
FIRST_LINE=$(printf '%s\n' "$META_TEXT" | head -1)
STATE=$(printf '%s' "$FIRST_LINE" | cut -f1 | tr -d '\r')
HEAD=$(printf '%s' "$FIRST_LINE" | cut -f2 | tr -d '\r')
FILES=$(printf '%s\n' "$META_TEXT" | tail -n +2 | tr -d '\r')

case "$STATE" in
  MERGED)
    echo "PR #$PR is already merged: its commits are on $(git rev-parse --short "$TARGET" 2>/dev/null || echo "$TARGET")"
    exit 0 ;;
  CLOSED)
    echo "PR #$PR is already closed; nothing to do"
    exit 0 ;;
esac
[ -n "${HEAD:-}" ] || { echo "close-superseded: PR #$PR has no readable head" >&2; exit 2; }

# Refuse nothing before the proof machinery is loaded: a failure here must not
# read as a verdict about the change.
IDX=$(mktemp "${TMPDIR:-/tmp}/close-superseded.XXXXXX") || exit 2
rm -f "$IDX"
trap 'rm -f "$IDX"' EXIT

post_comment() {  # post_comment <body>
  if [ "$DRY_RUN" = 1 ]; then
    printf '%s\n' "$1"
    return 0
  fi
  "$GH_BIN" pr comment "$PR" --body "$1" >/dev/null 2>&1
}

refuse() {  # refuse <body> — comment if we can, leave the PR open, exit 1
  if ! post_comment "$1"; then
    echo "close-superseded: refused PR #$PR, and could not post the reason (it stays open)" >&2
    exit 2
  fi
  echo "REFUSED PR #$PR: the change is not proven on $TARGET"
  exit 1
}

# ------------------------------------------------------- resolve both ends
# A stale target only ever causes a refusal, never a false close, but fetching
# makes the proof about what the branch is now. The PR head is fetched by its
# pull ref, which resolves same-repo branches and forks alike and moves nothing
# in the checkout.
TARGET_REMOTE=""
TARGET_BRANCH="$TARGET"
case "$TARGET" in
  */*) TARGET_REMOTE="${TARGET%%/*}"
       TARGET_BRANCH="${TARGET#*/}" ;;
esac
if [ "$FETCH" != 0 ] && [ -n "$TARGET_REMOTE" ] && \
   git remote 2>/dev/null | grep -qx -- "$TARGET_REMOTE"; then
  git fetch --quiet --no-tags "$TARGET_REMOTE" \
    "+refs/heads/$TARGET_BRANCH:refs/remotes/$TARGET_REMOTE/$TARGET_BRANCH" \
    >/dev/null 2>&1 || true
  git fetch --quiet --no-tags "$TARGET_REMOTE" \
    "+refs/pull/$PR/head:refs/close-superseded/pr-$PR" >/dev/null 2>&1 || true
fi

git rev-parse --verify --quiet "$TARGET^{commit}" >/dev/null || {
  echo "close-superseded: cannot resolve target $TARGET in $ROOT" >&2
  exit 2
}
if ! git cat-file -e "$HEAD^{commit}" 2>/dev/null; then
  # The gh-reported head is not in this checkout. The pull ref may be (just
  # fetched, or present from an earlier gate run); it names the same commit.
  if git rev-parse --verify --quiet "refs/close-superseded/pr-$PR^{commit}" >/dev/null; then
    HEAD=$(git rev-parse "refs/close-superseded/pr-$PR")
  else
    refuse "## [bot:$AGENT] not closed as superseded — the head is not readable here

Refusing to close #$PR as superseded: head \`${HEAD:0:12}\` is not in this
checkout and \`refs/pull/$PR/head\` could not be fetched, so no file can be
checked against \`$TARGET\`. A close without that check is what put #199 down
while its patch was missing from master.

Merge the PR (or re-run this from a checkout that can fetch), then run
\`ops/bin/close-superseded.sh $PR\` again."
  fi
fi

HEAD=$(git rev-parse "$HEAD^{commit}")
TARGET_SHA=$(git rev-parse "$TARGET^{commit}")
HEAD_SHORT=$(git rev-parse --short "$HEAD")
TARGET_SHORT=$(git rev-parse --short "$TARGET_SHA")

describe() { git log -1 --format='%h %s' "$1" 2>/dev/null; }

# ------------------------------------------------------------- the proof
MB=$(git merge-base "$HEAD" "$TARGET_SHA" 2>/dev/null) || MB=""
[ -n "$MB" ] || refuse "## [bot:$AGENT] not closed as superseded — no common history

Refusing to close #$PR: head \`$HEAD_SHORT\` and \`$TARGET\` have no common
ancestor, so nothing can be proven to be on master. Merge the PR, then run
\`ops/bin/close-superseded.sh $PR\` again."

PROVEN=""       # one line per proven file: "<file>\t<carrier>"
MISSING=""      # one line per unproven file: "<file>\t<then what>"

# The target tree in a throwaway index: `git apply --cached --check` answers
# "is this patch already in the target" without a checkout, a worktree, or a
# write anywhere but the temp index.
GIT_INDEX_FILE="$IDX" git read-tree "$TARGET_SHA" || {
  echo "close-superseded: cannot read $TARGET into a scratch index" >&2
  exit 2
}

prove_file() {  # prove_file <path>; 0 when the file's change is on the target
  local f="$1"
  if ! git cat-file -e "$HEAD:$f" 2>/dev/null; then
    # Deleted by the PR: proven only when the target does not have it either.
    git cat-file -e "$TARGET_SHA:$f" 2>/dev/null && return 1
    return 0
  fi
  # Fast path: the head's whole version of the file is what the target has.
  if git diff --quiet "$HEAD" "$TARGET_SHA" -- "$f" 2>/dev/null; then
    return 0
  fi
  # Containment: the PR's hunk set is already in the target's version. This is
  # what catches a batch that carried the change under a different commit id
  # (a squash, a cherry-pick, a hand-resolved merge).
  git diff "$MB" "$HEAD" -- "$f" \
    | GIT_INDEX_FILE="$IDX" git apply --cached --reverse --check - >/dev/null 2>&1
}

if git merge-base --is-ancestor "$HEAD" "$TARGET_SHA" 2>/dev/null; then
  # The exact commits are on the target's history: every file is proven, and
  # the carrier is the first commit on the path that took them in (the merge
  # commit, or the fast-forward destination).
  CARRIER=$(git rev-list --reverse --ancestry-path "$HEAD..$TARGET_SHA" 2>/dev/null | head -1)
  [ -n "$CARRIER" ] || CARRIER="$HEAD"
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    PROVEN="$PROVEN$f"$'\t'"$(describe "$CARRIER")"$'\n'
  done <<<"$FILES"
  PROVEN_BY="head \`$HEAD_SHORT\` is an ancestor of \`$TARGET\` (\`$TARGET_SHORT\`); the carrier is $(describe "$CARRIER")"
else
  # A PR against this repo may have no readable file list from gh only if the
  # API returned none; the local diff is then the fallback, never the default.
  [ -n "$FILES" ] || FILES=$(git diff --name-only --no-renames "$MB" "$HEAD")
  PROVEN_BY="head \`$HEAD_SHORT\` is not an ancestor of \`$TARGET\`; each file below was checked for containment"
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    if prove_file "$f"; then
      PROVEN="$PROVEN$f"$'\t'"$(git log -1 --format='%h %s' "$TARGET_SHA" -- "$f" 2>/dev/null)"$'\n'
    else
      MISSING="$MISSING$f"$'\t'"$(git log -1 --format='last change on the target is %h %s' "$TARGET_SHA" -- "$f" 2>/dev/null)"$'\n'
    fi
  done <<<"$FILES"
fi

if [ -n "$MISSING" ]; then
  NAMES=$(printf '%s' "$MISSING" | awk -F'\t' 'NF { printf "- `%s` — %s\n", $1, $2 }')
  refuse "## [bot:$AGENT] not closed as superseded — the change is not on master

Refusing to close #$PR. These files change here and are **not** proven on
\`$TARGET\` (\`$TARGET_SHORT\`), so closing would drop them:

$NAMES

$PROVEN_BY.

Merge the PR, or merge the batch that really contains it, then run
\`ops/bin/close-superseded.sh $PR\` again. If the change is genuinely dead,
close it with the reason \`wontfix\` — never as superseded."
fi

if [ -z "$PROVEN" ]; then
  refuse "## [bot:$AGENT] not closed as superseded — nothing to prove

Refusing to close #$PR: it changes no files against \`$TARGET\` (\`$TARGET_SHORT\`),
so there is no superseding change to point at. Close it with the reason that
actually applies."
fi

BODY="## [bot:$AGENT] closed as superseded — the change is on master

Every file this PR changes is already on \`$TARGET\` (\`$TARGET_SHORT\`).

$(printf '%s' "$PROVEN" | awk -F'\t' 'NF { printf "- `%s` — carried by `%s`\n", $1, $2 }')

$PROVEN_BY. Nothing unique is lost, so the PR is closed rather than merged."

if ! post_comment "$BODY"; then
  echo "close-superseded: the proof passed but the comment did not post; PR #$PR left open" >&2
  exit 2
fi
if [ "$DRY_RUN" = 1 ]; then
  echo "WOULD CLOSE PR #$PR: every changed file is proven on $TARGET ($TARGET_SHORT)"
  exit 0
fi
if ! "$GH_BIN" pr close "$PR" >/dev/null 2>&1; then
  echo "close-superseded: the proof passed and the comment is on the PR, but close failed" >&2
  exit 2
fi
echo "CLOSED PR #$PR as superseded: every changed file is proven on $TARGET ($TARGET_SHORT)"
exit 0
