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
# board DB read for card notes), RG_PY (python3).

RG_GH="${RG_GH:-gh}"
RG_PY="${RG_PY:-python3}"
RG_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)
RG_HELPER="${RG_HELPER:-$RG_DIR/review-evidence.py}"
# Same board as the kanban tooling and the watchdog read; overridable for tests,
# which point it at a scratch database (or at nothing at all).
RG_BOARD_DB="${RG_BOARD_DB:-${HERMES_KANBAN_DB:-C:/Users/hkhan/AppData/Local/hermes/kanban/boards/benchy/kanban.db}}"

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
