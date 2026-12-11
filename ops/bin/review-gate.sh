#!/usr/bin/env bash
# review-gate.sh — POLICY merge rules 2 and 3, in code, shared by every merge
# path (t_fa41aa62).
#
# The rules read well and nothing enforced them. `review-evidence.py` (t_3eec7ff3)
# decides what review evidence a head carries, but its wiring half never landed,
# so `local-ci-sweep.sh`, `lead-sweep --merge` and `landing-pass.sh` merged a
# green head with no review on record. This file is the single place they ask,
# the way `hosted-ci-gate.sh` is the single place they ask about rule 1.
#
# It also settles what the evidence *is*, because GitHub cannot hold the formal
# kind here: every PR is authored by the one account the fleet authenticates as,
# so
#
#   $ gh pr review 169 --approve
#   failed to create review: GraphQL: Review Can not approve your own pull request
#
# `--request-changes` fails the same way, `reviewDecision` is permanently empty,
# and nothing may read it. The review of record is a review COMMENT carrying
#
#   review-verdict: reviewer=qa verdict=approve head=<sha>
#
# posted by `ops/bin/review-sign`; `review-evidence.py` reads that marker, a
# formal APPROVED review if a separate reviewer credential ever exists, and an
# approving card note, and requires qa's for rule 3's trust-sensitive paths.
#
# review_verdict <pr> <sha> -> 0 review ok
#                              1 no review of record on this head
#                              2 review present, rule 3's qa sign-off missing
#                              3 the record could not be read (fails closed)
# `$review_why` names the evidence, or why there is none; a merge path logs it so
# a refusal is visible instead of silent.
#
# Knobs: RG_GH (gh binary), RG_HELPER (review-evidence.py), RG_BOARD_DB (the
# board DB read for card notes), RG_BOARD_DB_DEFAULT (where the board lives when
# nothing names it), RG_BOARD_DB_MNT (the Windows drive mount root), RG_PY
# (python3).

RG_GH="${RG_GH:-gh}"
RG_PY="${RG_PY:-python3}"
RG_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)
RG_HELPER="${RG_HELPER:-$RG_DIR/review-evidence.py}"

# The board DB is the same one the kanban tooling and the watchdog read; the
# knobs exist so a test can point it at a scratch database (or at nothing).
#
# The default is a Windows path because the board is a Windows artifact, but
# every merge path runs inside WSL, where `C:/...` is not a path at all. That is
# not a cosmetic mismatch: `review-evidence.py`'s card_notes() found no board,
# returned nothing, and POLICY's card-note form of the record silently vanished
# on the host that merges -- five of 28 open PRs (#216 #190 #188 #181 #153) were
# refused for a review they carried, with a log line reading "no approving
# verdict on card t_...". The suite missed it because every case passes
# LOCAL_CI_BOARD_DB/RG_BOARD_DB explicitly: a green suite and a broken default
# (t_f8165e23).
#
# So a path is resolved to the *spelling that exists on this host* before it is
# used: `C:/x` is tried as given, then as `$RG_BOARD_DB_MNT/c/x` (WSL) and
# `/c/x` (Git for Windows), and the given spelling is kept when neither exists.
# The knob that names the board still decides *which* board: a knob pointing at
# a path that does not exist means "no board", exactly as the tests that point
# it at nothing require, and never falls back to the live one.
#
# `landing-pass.sh` had the sharper form of the same bug: it assigned
# RG_BOARD_DB from LANDING_BOARD_DB *before* sourcing this file, so with neither
# knob set `set -u` killed the pass at startup ("RG_BOARD_DB: unbound
# variable") -- the landing path could not run at all. The call sites use
# `${X:-${RG_BOARD_DB:-}}` and let the default decide here.
RG_BOARD_DB_DEFAULT="${RG_BOARD_DB_DEFAULT:-C:/Users/hkhan/AppData/Local/hermes/kanban/boards/benchy/kanban.db}"
# The drive mount root is a knob so the spelling rule is exercisable on a host
# with no /mnt at all (the Ubuntu CI runner), where the WSL arm would otherwise
# be untested code.
RG_BOARD_DB_MNT="${RG_BOARD_DB_MNT:-/mnt}"

# rg_board_db_path <path> -> the spelling of <path> this host can read. Nothing
# is written; existence is the whole test. Empty in, empty out.
rg_board_db_path() {
  local c="${1:-}" rest drive alt
  [ -n "$c" ] || { printf ''; return 0; }
  [ -e "$c" ] && { printf '%s' "$c"; return 0; }
  case "$c" in
    [A-Za-z]:/*)
      drive=$(printf '%s' "${c%%:*}" | tr 'A-Z' 'a-z')
      rest=${c#?:}
      for alt in "$RG_BOARD_DB_MNT/$drive$rest" "/$drive$rest"; do
        [ -e "$alt" ] && { printf '%s' "$alt"; return 0; }
      done ;;
  esac
  printf '%s' "$c"
}
# RG_BOARD_DB > HERMES_KANBAN_DB > the compiled-in default; the first one that
# is set names the board, and only its spelling is resolved.
RG_BOARD_DB=$(rg_board_db_path "${RG_BOARD_DB:-${HERMES_KANBAN_DB:-$RG_BOARD_DB_DEFAULT}}")

review_why=""

review_verdict() {  # <pr-number> <head-sha>
  local pr="${1:-}" sha="${2:-}" rec out rc
  review_why=""
  if [ -z "$pr" ] || [ -z "$sha" ]; then
    review_why="no PR and head to check"
    return 3
  fi
  # `files` is what decides whether rule 3 applies, so it is read with the
  # reviews in one call: a reviewer of the diff and a reviewer of the title are
  # not the same evidence.
  rec=$("$RG_GH" pr view "$pr" --json title,body,files,reviews 2>/dev/null) || {
    review_why="the PR record could not be read"
    return 3
  }
  out=$(printf '%s' "$rec" | "$RG_PY" "$RG_HELPER" "$sha" "$RG_BOARD_DB" 2>/dev/null)
  rc=$?
  review_why=${out#*$'	'}
  if [ -z "$out" ]; then
    review_why="the review-evidence helper produced no verdict"
    return 3
  fi
  return "$rc"
}
