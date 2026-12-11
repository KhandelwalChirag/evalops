#!/usr/bin/env bash
# landing-pass.sh — the one sanctioned landing sequence (t_94e77611).
#
# Why this file exists. A landing pass used to be written per session, in an
# agent scratch dir, as
#
#   lock -> update-branch -> blob/numstat proof -> hosted green -> gate
#        -> merge --match-head-commit -> read back
#
# i.e. it took the single-flight lock BEFORE the hosted `ci` wait and held it
# for that wait (20-30 minutes on this host) plus the ~16-minute local suite.
# The 10-minute `local-ci-sweep` cron — the designated gate owner — then skipped
# every tick: on 2026-12-09, 15 ticks in a row logged `skipped - already
# running` against a live holder and nothing was gated for four hours
# (ops/reports/ci/sweep.log). The queue could only be served by yet another
# hand pass, which starved it the same way. The per-session scripts are not in
# the repo, so the order has to be enforced by a reviewed file: this one.
#
# The lock protects the local SUITE. It must not cover a hosted wait. Order
# (ops/POLICY.md -> Single flight):
#
#   1. read the head; `gh pr update-branch` first if it is BEHIND — a head whose
#      green dies with the next merge is not worth a suite (t_b61b5219);
#   2. read the review of record on that head (POLICY rules 2/3, t_fa41aa62) —
#      refused before the wait, because an unreviewed head should cost neither
#      a 45-minute hosted wait nor a 16-minute suite;
#   3. wait for the hosted `ci` run to be green on that exact SHA — NO LOCK;
#   4. take the lock, then re-read the head SHA and its BEHIND state: master may
#      have moved while we waited. A moved/behind head releases the lock and
#      re-picks on the next pass instead of merging a green nobody can use;
#   5. gate the head under the lock — the only thing the lock covers;
#   6. `merge --match-head-commit <sha>` while it is still held, then release.
#
# Rule 1's hosted half is satisfied by step 3: the verdict is read on the exact
# head SHA, which is immutable, and step 4 proves the head did not move before
# the merge. An already-green `local-ci` status on that SHA is reused (the cron
# did the work); only a head with no usable status is gated here. "Usable" uses
# the same staleness rule as local-ci-sweep.sh: a `pending` older than
# PENDING_STALE_MIN has no live run behind it and is re-gated, not treated as a
# suite in flight. Without that rule a `pending` abandoned by a killed run made
# this pass decline the PR forever with a false reason and exit 0 -- the same
# silent no-op class the reordering exists to remove.
#
# Usage: ops/bin/landing-pass.sh <pr-number> [--dry-run]
#
# Exit: 0 merged, or nothing to do (lock held by another pass, head moved, head
#       already green, no run yet) ; 1 refused (draft/fork/closed, DIRTY,
#       hosted red or not green before the deadline, red local suite) ;
#       2 usage or infra error.
#
# Knobs (env):
#   LANDING_ROOT             repo checkout (default /mnt/c/Users/hkhan/evalops)
#   LANDING_LOCK             lock dir (default /tmp/benchy-local-ci.lock)
#   LANDING_GATE             local gate (default <root>/ops/bin/local-ci.sh)
#   LANDING_GH               gh binary (default gh)
#   LANDING_HOSTED_LIB       hosted half of POLICY rule 1 (default sibling
#                            hosted-ci-gate.sh)
#   LANDING_HOSTED_EXCEPTIONS bootstrap exception file (default
#                            <repo>/ops/ci/hosted-gate-exceptions)
#   LANDING_REVIEW_LIB       POLICY rules 2/3 (default sibling review-gate.sh)
#   LANDING_BOARD_DB         board DB read for card-note review evidence
#                            (default HERMES_KANBAN_DB, then the benchy board at
#                            the spelling that exists on this host -- see
#                            review-gate.sh)
#   LANDING_HOSTED_POLL      seconds between hosted polls (default 30)
#   LANDING_HOSTED_TIMEOUT   seconds to wait for a hosted green (default 2700)
#   LANDING_HEARTBEAT_SECONDS lock heartbeat while the pass holds it (default 60)
#   LANDING_PENDING_STALE_MIN a `local-ci` pending older than this minutes has
#                            no live run behind it and is re-gated (default
#                            LOCAL_CI_PENDING_STALE_MINUTES, then 20 -- the
#                            sweep's knob and default)
#   LANDING_LOG              audit log (default <root>/ops/reports/ci/landing.log)
#
# Acceptance tests: ops/bin/test-local-ci-sweep case 31
# (test-lock-does-not-cover-hosted-wait, the reordering) and
# ops/bin/test-landing-pass (test-pending-staleness, the status rule).
set -uo pipefail
export PATH="$HOME/.local/bin:$PATH"

REPO="KhandelwalChirag/evalops"
ROOT="${LANDING_ROOT:-/mnt/c/Users/hkhan/evalops}"
GH_BIN="${LANDING_GH:-gh}"
LOCK="${LANDING_LOCK:-/tmp/benchy-local-ci.lock}"
GATE="${LANDING_GATE:-$ROOT/ops/bin/local-ci.sh}"
LOG="${LANDING_LOG:-$ROOT/ops/reports/ci/landing.log}"
POLL="${LANDING_HOSTED_POLL:-30}"
TIMEOUT="${LANDING_HOSTED_TIMEOUT:-2700}"
PENDING_STALE_MIN="${LANDING_PENDING_STALE_MIN:-${LOCAL_CI_PENDING_STALE_MINUTES:-20}}"
HEARTBEAT_SECONDS="${LANDING_HEARTBEAT_SECONDS:-60}"
DRY_RUN=0
PR=""

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
      awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "${BASH_SOURCE[0]}"
      exit 0 ;;
    *)
      case "$1" in
        ''|*[!0-9]*) echo "landing-pass: not a PR number: $1" >&2; exit 2 ;;
      esac
      PR="$1" ;;
  esac
  shift
done
[ -n "$PR" ] || { echo "usage: landing-pass.sh <pr-number> [--dry-run]" >&2; exit 2; }
for n in "$POLL" "$TIMEOUT"; do
  case "$n" in ''|*[!0-9]*|0) echo "landing-pass: poll/timeout must be positive, got '$n'" >&2; exit 2 ;; esac
done
case "$PENDING_STALE_MIN" in
  ''|*[!0-9]*|0)
    echo "landing-pass: LANDING_PENDING_STALE_MIN must be positive, got '$PENDING_STALE_MIN'" >&2
    exit 2 ;;
esac

SELF_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)
# A copied script (e.g. /tmp/qa-landing.sh) has no sibling libraries: fall back
# to the repo copies, exactly as ops/bin/local-ci.sh does.
LOCK_LIB="${LOCAL_CI_LOCK_LIB:-$SELF_DIR/local-ci-lock.sh}"
[ -f "$LOCK_LIB" ] || LOCK_LIB="$ROOT/ops/bin/local-ci-lock.sh"
# shellcheck source=local-ci-lock.sh
. "$LOCK_LIB" 2>/dev/null || { echo "landing-pass: cannot load $LOCK_LIB" >&2; exit 2; }
HOSTED_LIB="${LANDING_HOSTED_LIB:-$SELF_DIR/hosted-ci-gate.sh}"
[ -f "$HOSTED_LIB" ] || HOSTED_LIB="$ROOT/ops/bin/hosted-ci-gate.sh"
HCG_GH="$GH_BIN"
HCG_REPO="$REPO"
HCG_EXCEPTIONS="${LANDING_HOSTED_EXCEPTIONS:-$(cd "$(dirname "$HOSTED_LIB")/.." 2>/dev/null && pwd)/ci/hosted-gate-exceptions}"
# shellcheck source=hosted-ci-gate.sh
. "$HOSTED_LIB" 2>/dev/null || { echo "landing-pass: cannot load $HOSTED_LIB" >&2; exit 2; }
# POLICY rules 2/3 (t_fa41aa62), the same library the sweep and lead-sweep read.
# The review of record is a verdict comment (`ops/bin/review-sign`); a formal
# approval is impossible on the author's own PR, so `reviewDecision` is never read.
REVIEW_LIB="${LANDING_REVIEW_LIB:-$SELF_DIR/review-gate.sh}"
[ -f "$REVIEW_LIB" ] || REVIEW_LIB="$ROOT/ops/bin/review-gate.sh"
RG_GH="$GH_BIN"
RG_BOARD_DB="${LANDING_BOARD_DB:-${RG_BOARD_DB:-}}"
# shellcheck source=review-gate.sh
. "$REVIEW_LIB" 2>/dev/null || { echo "landing-pass: cannot load $REVIEW_LIB" >&2; exit 2; }

mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
cd "$ROOT" || exit 2

log() {
  printf '%s landing[%s] %s\n' "$(date -Is)" "$$" "$*" | tee -a "$LOG" 2>/dev/null || true
}

# read_head: sets H_SHA, H_STATE (mergeStateStatus) and H_FLAGS (draft/fork/
# closed) from GitHub. Returns 1 when the PR cannot be read: an unreadable head
# is never a reason to merge.
read_head() {
  local j
  # Reset first: a failed read must never leave the previous head in place, or
  # "the head did not move" would be a stale answer rather than no answer.
  H_SHA=""; H_STATE=""; H_FLAGS=""
  j=$("$GH_BIN" pr view "$PR" --json headRefOid,mergeStateStatus,isDraft,isCrossRepository,state 2>/dev/null) || return 1
  read -r H_SHA H_STATE H_FLAGS <<<"$(printf '%s' "$j" | python3 -c '
import sys, json
try:
    d = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)
flags = []
if d.get("isDraft"): flags.append("draft")
if d.get("isCrossRepository"): flags.append("fork")
if (d.get("state") or "OPEN") != "OPEN": flags.append("closed")
print("%s\t%s\t%s" % (d.get("headRefOid") or "", d.get("mergeStateStatus") or "UNKNOWN",
                      ",".join(flags)))
' 2>/dev/null)"
  [ -n "${H_SHA:-}" ] || return 1
  H_STATE="${H_STATE:-UNKNOWN}"
  H_FLAGS="${H_FLAGS:-}"
  return 0
}

# local_ci_state <sha>: the newest `local-ci` verdict on that commit, with the
# same staleness rule as local-ci-sweep.sh's status_of(). Returning "pending"
# for ANY pending was a silent permanent refusal: a status left behind by an
# abandoned run (killed cron, timeout -- t_34f22cb3, t_ae7736eb) has no live
# suite behind it, so the pass declined that PR forever, logged a false reason
# and exited 0 with nothing to alarm.
#   success          -> reuse it (the cron already spent the suite)
#   pending (fresh)  -> a suite is running; do not start a second one
#   pending (stale)  -> none: no live run, gate it under the lock
#   failure          -> red is terminal (PR #46)
#   error            -> no measurement, gate it -- but two consecutive errors on
#                       one SHA is a retry loop, reported as `gate-error-loop`
#   none/other       -> no usable measurement, gate it
local_ci_state() {
  local rows rc
  rows=$("$GH_BIN" api "repos/$REPO/commits/$1/statuses?per_page=100" 2>/dev/null); rc=$?
  [ "$rc" = 0 ] || { echo '?'; return 0; }
  printf '%s' "$rows" | python3 -c '
import json, sys, time
from datetime import datetime, timezone
stale = int(sys.argv[1]) * 60
try:
    rows = json.load(sys.stdin) or []
except Exception:
    print("?"); raise SystemExit
def order(r):
    try:
        return datetime.strptime(r["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return 0.0
rows = [r for r in rows if (r.get("context") or "") == "local-ci"]
if not rows:
    print("none"); raise SystemExit
rows.sort(key=order)
newest = rows[-1]
if (newest.get("state") or "") == "pending":
    # A fresh pending is a run happening now; an abandoned one is re-gateable.
    print("pending" if (time.time() - order(newest)) < stale else "none")
    raise SystemExit
term = [r for r in rows if (r.get("state") or "") != "pending"]
if not term:
    print("none"); raise SystemExit
state = term[-1].get("state") or "none"
if state == "error":
    errors = 0
    for r in reversed(term):
        if (r.get("state") or "") == "error":
            errors += 1
        else:
            break
    print("gate-error-loop" if errors >= 2 else "none")
else:
    print(state)
' "$PENDING_STALE_MIN" 2>/dev/null || echo '?'
}

# ---------------------------------------------------------------- 1. the head
read_head || { log "PR #$PR: cannot read the PR; not landing"; exit 2; }
case "$H_FLAGS" in
  *draft*) log "PR #$PR head ${H_SHA:0:12}: still a draft; author must mark it ready"; exit 1 ;;
  *fork*)  log "PR #$PR is from a fork; local CI cannot guarantee the head"; exit 1 ;;
  *closed*) log "PR #$PR is not open; nothing to land"; exit 1 ;;
esac
case "$H_STATE" in
  DIRTY) log "PR #$PR head ${H_SHA:0:12} conflicts with master; author must rebase"; exit 1 ;;
esac

if [ "$H_STATE" = BEHIND ]; then
  log "PR #$PR head ${H_SHA:0:12} is BEHIND; update-branch first"
  if ! "$GH_BIN" pr update-branch "$PR" >/dev/null 2>&1; then
    log "PR #$PR update-branch failed; re-pick next pass"; exit 1
  fi
  OLD_SHA="$H_SHA"; NEW_SHA=""
  for _ in $(seq 1 30); do
    if read_head && [ "$H_SHA" != "$OLD_SHA" ]; then NEW_SHA="$H_SHA"; break; fi
    sleep 1
  done
  if [ -z "$NEW_SHA" ]; then
    log "PR #$PR update-branch produced no new head; re-pick next pass"; exit 0
  fi
  log "PR #$PR updated ${OLD_SHA:0:12} -> ${NEW_SHA:0:12}"
fi

# ------------------------------------------- 2. hosted green, OUTSIDE the lock
# This is the wait that must not hold the lock: 20-30 minutes on this host,
# longer than the gate cron's whole period.
LAND_SHA="$H_SHA"
HOSTED_WHY=""
WAITED=0
# POLICY rules 2/3 (t_fa41aa62), checked on the head this pass will land and
# before the wait: a head with no review of record is not landable, and the
# check is cheap, so an unreviewed PR must not sit out a 45-minute hosted wait
# or a 16-minute suite. `review-gate.sh` reads the verdict comment the reviewer
# posted (`ops/bin/review-sign`), an APPROVED review if a separate reviewer
# credential ever exists, or an approving card note. It never reads
# `reviewDecision`: GitHub refuses a formal approval on the author's own PR, so
# that field is permanently empty and trusting it would refuse every review.
if ! review_verdict "$PR" "$LAND_SHA"; then
  log "PR #$PR head ${LAND_SHA:0:12}: review missing -- $review_why; not landing (record it: ops/bin/review-sign $PR --reviewer <lead|qa> --verdict approve --body-file <file>)"
  exit 1
fi
log "PR #$PR head ${LAND_SHA:0:12}: review ok -- $review_why"
while :; do
  verdict=$(hosted_verdict "$LAND_SHA")
  case "$verdict" in
    green)
      HOSTED_WHY="hosted ci green on ${LAND_SHA:0:12} (read before the lock)"
      break ;;
    red:*)
      jobs=${verdict#red:}
      excused=$(hcg_excused "$jobs")
      unexcused=$(hcg_unexcused "$jobs" "$excused")
      if [ -n "$unexcused" ]; then
        log "PR #$PR head ${LAND_SHA:0:12}: hosted ci RED ($(printf '%s' "$unexcused" | paste -sd ',' -)); not landing"
        hcg_comment_refusal "$PR" "$LAND_SHA" "$unexcused"
        exit 1
      fi
      HOSTED_WHY="hosted exception ($excused) on ${LAND_SHA:0:12} (read before the lock)"
      log "PR #$PR head ${LAND_SHA:0:12}: hosted ci RED but excused -- $excused"
      break ;;
    *)
      # pending / absent / ? : wait, do not guess. A missing run is not a pass.
      if [ "$WAITED" -ge "$TIMEOUT" ]; then
        log "PR #$PR head ${LAND_SHA:0:12}: hosted ci is $verdict after ${WAITED}s of waiting; not landing (missing is not a pass)"
        exit 1
      fi
      sleep "$POLL"; WAITED=$((WAITED + POLL)) ;;
  esac
done
log "PR #$PR head ${LAND_SHA:0:12}: $HOSTED_WHY"

LC_STATE=$(local_ci_state "$LAND_SHA")
log "PR #$PR head ${LAND_SHA:0:12}: local-ci is $LC_STATE"
case "$LC_STATE" in
  pending) log "PR #$PR head ${LAND_SHA:0:12}: local-ci is pending (fresh: a suite is running); not landing this pass"; exit 0 ;;
  gate-error-loop) log "PR #$PR head ${LAND_SHA:0:12}: local-ci is gate-error-loop (2 consecutive errors on one SHA); not landing this pass, needs a human"; exit 0 ;;
  failure) log "PR #$PR head ${LAND_SHA:0:12}: local-ci is failure (a result, not a race); not landing"; exit 1 ;;
esac

if [ "$DRY_RUN" = 1 ]; then
  log "would land PR #$PR at ${LAND_SHA:0:12} ($HOSTED_WHY; local-ci=$LC_STATE)"
  exit 0
fi

# ----------------------------- 3. the lock: from here on, only the local suite
PASS_RUN=""
PASS_BEAT=""
cleanup_pass() {
  if [ -n "${PASS_BEAT:-}" ]; then kill "$PASS_BEAT" 2>/dev/null || true; fi
  if [ -n "$PASS_RUN" ]; then lc_release "$LOCK" "$PASS_RUN" || true; fi
}
if ! lc_acquire "$LOCK"; then
  log "skipped - already running: $(lc_owner_line "$LOCK")"
  exit 0
fi
PASS_RUN="$LC_RUN"
trap cleanup_pass EXIT
# Redirected: a background child that inherits stdout keeps a `$( )` caller
# waiting for EOF long after the pass has finished.
lc_heartbeat_loop "$LOCK" "$PASS_RUN" "$HEARTBEAT_SECONDS" "$$" "$LC_SINCE" "$LC_HOST" >/dev/null 2>&1 &
PASS_BEAT=$!
log "PR #$PR head ${LAND_SHA:0:12}: lock acquired; re-checking head and ancestry"

# Re-check the head SHA and its BEHIND state: master may have moved during the
# hosted wait, which would make this green unusable (BEHIND is GitHub's signal
# that master is not an ancestor of the head — the ancestry check). A moved
# head means the hosted verdict above belongs to a SHA nobody can merge on.
if ! read_head; then
  log "PR #$PR: cannot re-read the head after the hosted wait; releasing"; exit 2
fi
if [ "$H_SHA" != "$LAND_SHA" ]; then
  log "PR #$PR head moved during the hosted wait (${LAND_SHA:0:12} -> ${H_SHA:0:12}); not landing this pass"
  exit 0
fi
case "$H_STATE" in
  BEHIND)
    log "PR #$PR head ${LAND_SHA:0:12} is BEHIND after the wait (master moved); not landing this pass"
    exit 0 ;;
  DIRTY)
    log "PR #$PR head ${LAND_SHA:0:12} is DIRTY after the wait; author must rebase"; exit 1 ;;
esac
log "PR #$PR head ${LAND_SHA:0:12}: ancestry ok (master is an ancestor of the head)"

# ------------------------------------------------- 4. the suite, under the lock
if [ "$LC_STATE" = success ]; then
  log "PR #$PR head ${LAND_SHA:0:12}: already carries a local-ci success; not re-gating"
else
  log "PR #$PR head ${LAND_SHA:0:12}: gating under the lock"
  out=$(LOCAL_CI_LOCK="$LOCK" LOCAL_CI_LOCK_OWNER="$PASS_RUN" \
        LOCAL_CI_LOCK_SINCE="$LC_SINCE" LOCAL_CI_LOCK_HOST="$LC_HOST" \
        LOCAL_CI_GH="$GH_BIN" bash "$GATE" "$PR" 2>&1); rc=$?
  printf '%s\n' "$out"
  if [ "$rc" = 2 ] && printf '%s' "$out" | grep -q "already running"; then
    log "skipped - already running (gate): $(lc_owner_line "$LOCK")"; exit 0
  fi
  if [ "$rc" = 1 ]; then
    log "PR #$PR RED on ${LAND_SHA:0:12}; result recorded, not landing"; exit 1
  fi
  if [ "$rc" = 3 ]; then
    log "PR #$PR head moved during the gate; not landing this pass"; exit 0
  fi
  if [ "$rc" != 0 ]; then
    log "PR #$PR gate failed (rc=$rc); not landing"; exit "$rc"
  fi
  # The green is only usable on the head it ran against.
  if ! read_head || [ "$H_SHA" != "$LAND_SHA" ] || [ "$H_STATE" = BEHIND ]; then
    log "stale-green discarded $LAND_SHA"; exit 0
  fi
fi

# ------------------------------------ 5. merge while the lock is still held
if "$GH_BIN" pr merge "$PR" --squash --delete-branch --match-head-commit "$LAND_SHA" >/dev/null 2>&1; then
  log "merged PR #$PR at ${LAND_SHA:0:12} -- authorised by local-ci + $HOSTED_WHY"
  exit 0
fi
log "merge failed for PR #$PR at ${LAND_SHA:0:12} (the head moved, or the branch is protected); re-pick next pass"
exit 0
