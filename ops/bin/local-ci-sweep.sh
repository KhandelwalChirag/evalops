#!/usr/bin/env bash
# Serialized gate-then-merge sweep. One PR per pass; a pass ends as soon as a
# gate starts or a merge lands.
#
# Why (t_b61b5219, 2026-12-03): `master` requires an up-to-date branch
# (required_status_checks.strict) and the only required check is this ~15-minute
# local suite. So a green on a head that is BEHIND is unusable -- the next merge
# anywhere re-stales it in the same instant. A pass that gates one PR per tick
# therefore never converges: at 14:34 there were 11 open PRs and zero usable
# greens, every one of them BEHIND after a single merge.
#
# One pass is one atomic step:
#   1. pick one candidate: oldest updatedAt, not draft, DIRTY, `needs-human`,
#      or from a fork;
#   2. if its head is BEHIND, `gh pr update-branch` and treat the NEW head as
#      the candidate -- never gate a head that is already BEHIND;
#   3. gate that head while this pass holds the lock;
#   4. on green, merge immediately and end the pass: a second gate in the same
#      pass would be staled by the first green's own merge;
#   5. if the head falls BEHIND between gate start and green, discard the result
#      (`stale-green discarded <sha>`), do not merge, and re-pick next pass.
#      A staled green is never reported as "waiting on CI" -- that is what hid
#      the deadlock;
#   6. a green with no review on record is not merged. POLICY section 2 requires
#      a review against the card's acceptance criteria and section 3 adds the qa
#      sign-off on trust-sensitive paths, so `merge_pr` refuses with
#      `review missing: ...` and the pass drains the next candidate instead of
#      re-picking the same PR on every tick. See review-evidence.py.
#
# The suite takes ~15 min, longer than this 10-min cron, so an overlapping tick
# is normal and must be a silent no-op: the cron wrapper reports any non-zero
# exit as a failed job. (2026-12-02 21:40: a healthy run on PR #40 made the next
# tick exit 2 with "local-ci is already running" and paged the chief.)
#
# Exit: 0 = ran, nothing to do, or another sweep holds the lock; 2 = infra error.
# --probe reports lock state without taking it or running anything.
#
# Knobs (env):
#   LOCAL_CI_LOCK                    lock directory (default /tmp/benchy-local-ci.lock)
#   LOCAL_CI_STALE_MINUTES           heartbeat silence that makes a lock reclaimable (45)
#   LOCAL_CI_PENDING_STALE_MINUTES   a pending status older than this is abandoned (20)
#   LOCAL_CI_HEARTBEAT_SECONDS       pass heartbeat interval (60)
#   LOCAL_CI_ROOT                    repo checkout (default /mnt/c/Users/hkhan/evalops)
#   LOCAL_CI_SWEEP_LOG               skip/merge/stale log (default <root>/ops/reports/ci/sweep.log)
#   LOCAL_CI_GATE                    gate to run (default <root>/ops/bin/local-ci.sh)
#   LOCAL_CI_LOCK_LIB                lock helpers (default: sibling local-ci-lock.sh)
#   LOCAL_CI_REVIEW_EVIDENCE         review gate helper (default: sibling review-evidence.py)
#   LOCAL_CI_KANBAN_DB               board DB read for card review notes (default
#                                    /mnt/c/Users/hkhan/AppData/Local/hermes/kanban/boards/benchy/kanban.db)
set -uo pipefail
export PATH="$HOME/.local/bin:$PATH"
ROOT="${LOCAL_CI_ROOT:-/mnt/c/Users/hkhan/evalops}"
REPO="KhandelwalChirag/evalops"
cd "$ROOT" || exit 0

LOCK="${LOCAL_CI_LOCK:-/tmp/benchy-local-ci.lock}"
STALE_MIN="${LOCAL_CI_STALE_MINUTES:-45}"
PENDING_STALE_MIN="${LOCAL_CI_PENDING_STALE_MINUTES:-20}"
HEARTBEAT_SECONDS="${LOCAL_CI_HEARTBEAT_SECONDS:-60}"
SWEEP_LOG="${LOCAL_CI_SWEEP_LOG:-$ROOT/ops/reports/ci/sweep.log}"
GATE="${LOCAL_CI_GATE:-$ROOT/ops/bin/local-ci.sh}"
MODE=run
[ "${1:-}" = "--probe" ] && MODE=probe

SELF_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)
LOCK_LIB="${LOCAL_CI_LOCK_LIB:-$SELF_DIR/local-ci-lock.sh}"
[ -f "$LOCK_LIB" ] || LOCK_LIB="$ROOT/ops/bin/local-ci-lock.sh"
REVIEW_HELPER="${LOCAL_CI_REVIEW_EVIDENCE:-$SELF_DIR/review-evidence.py}"
[ -f "$REVIEW_HELPER" ] || REVIEW_HELPER="$ROOT/ops/bin/review-evidence.py"
KANBAN_DB="${LOCAL_CI_KANBAN_DB:-/mnt/c/Users/hkhan/AppData/Local/hermes/kanban/boards/benchy/kanban.db}"
# shellcheck source=local-ci-lock.sh
. "$LOCK_LIB" 2>/dev/null || { echo "local-ci-sweep: cannot load $LOCK_LIB" >&2; exit 2; }

# free | held | stale. Staleness is aged from the owner's heartbeat, not from
# `kill -0`: a run started in another pid namespace is alive there but invisible
# here, and reclaiming its lock is what let two suites run at once (t_9a1c2d36).
lock_state() { lc_state "$LOCK" "$STALE_MIN"; }

log() {
  mkdir -p "$(dirname "$SWEEP_LOG")" 2>/dev/null || true
  printf '%s %s\n' "$(date -Is)" "$*" | tee -a "$SWEEP_LOG" 2>/dev/null || true
}

state=$(lock_state)
if [ "$MODE" = probe ]; then echo "lock: $state"; exit 0; fi
case "$state" in
  held)
    # A skip must not page: the suite is 15 minutes and this cron is 10, so an
    # overlap happens on roughly half the ticks. Keep the reason in a log. The
    # line is rendered from $LOCK/owner at this moment, so a skip always names
    # the run that actually holds the lock -- identity included, which is what
    # made the 2026-12-02 log ambiguous (foreign `host=test` pids from tests and
    # real runs were indistinguishable).
    mkdir -p "$(dirname "$SWEEP_LOG")" 2>/dev/null || true
    printf '%s skipped - already running: %s\n' "$(date -Is)" "$(lc_owner_line "$LOCK")" \
      >> "$SWEEP_LOG" 2>/dev/null || true
    exit 0 ;;
  stale)
    echo "local-ci: reclaiming stale lock ($(lc_owner_line "$LOCK"))"
    # Re-read immediately before removing: a heartbeat that landed since
    # lock_state() must not cost a live run its lock. Two suites at once is the
    # failure mode this whole path exists to prevent, so err towards waiting.
    if [ "$(lock_state)" != stale ]; then
      echo "local-ci: owner heartbeat is live again; not reclaiming"
      exit 0
    fi
    printf '%s reclaimed stale lock: %s\n' "$(date -Is)" "$(lc_owner_line "$LOCK")" \
      >> "$SWEEP_LOG" 2>/dev/null || true
    rm -rf "$LOCK" ;;
esac

# The pass owns the lock from before the gate until after the merge: that is
# what makes gate-then-merge one atomic step. A tick that lands after the gate
# but before the merge skips, instead of starting a gate whose green this pass
# would stale with its own merge.
PASS_RUN=""
cleanup_pass() {
  if [ -n "${PASS_BEAT:-}" ]; then kill "$PASS_BEAT" 2>/dev/null || true; fi
  if [ -n "$PASS_RUN" ]; then lc_release "$LOCK" "$PASS_RUN" || true; fi
}
if ! lc_acquire "$LOCK"; then
  printf '%s skipped - already running: %s\n' "$(date -Is)" "$(lc_owner_line "$LOCK")" \
    >> "$SWEEP_LOG" 2>/dev/null || true
  exit 0
fi
PASS_RUN="$LC_RUN"
# EXIT-only on purpose: bash runs an EXIT trap on an untrapped SIGTERM, so a
# killed pass still releases the lock. Installing a TERM trap here would instead
# DEFER it until the (possibly hung) gate child finishes -- the opposite of the
# bound this pass now relies on.
trap cleanup_pass EXIT
# Redirected: a background child that inherits stdout keeps a `$( )` caller
# waiting for EOF long after the pass has finished (the heartbeat sleeps 60 s).
lc_heartbeat_loop "$LOCK" "$PASS_RUN" "$HEARTBEAT_SECONDS" "$$" "$LC_SINCE" "$LC_HOST" >/dev/null 2>&1 &
PASS_BEAT=$!

# view_pr <n>: "<head sha> <merge state>" as GitHub sees the PR right now.
view_pr() {
  gh pr view "$1" --json headRefOid,mergeStateStatus 2>/dev/null \
    | python3 -c 'import json, sys
d = json.load(sys.stdin)
print(d["headRefOid"], d.get("mergeStateStatus") or "UNKNOWN")' 2>/dev/null
}

# status_of <sha>: newest `local-ci` state on that commit, or "none". A
# `pending` older than PENDING_STALE_MIN is an abandoned run (killed cron,
# timeout) and counts as none -- treating it as "already checked" would skip
# that PR forever. "?" means the read failed, which is not the same as none.
status_of() {
  local rows rc
  rows=$(gh api "repos/$REPO/commits/$1/statuses?per_page=100" 2>/dev/null); rc=$?
  [ "$rc" = 0 ] || { echo "?"; return 0; }
  printf '%s' "$rows" | python3 -c '
import json, sys, time
from datetime import datetime, timezone
stale = int(sys.argv[1]) * 60
try:
    rows = json.load(sys.stdin) or []
except Exception:
    rows = []
rows = [r for r in rows if (r.get("context") or "") == "local-ci"]
if not rows:
    print("none"); raise SystemExit
rows.sort(key=lambda r: r.get("created_at") or "")
r = rows[-1]
state = r.get("state") or "none"
try:
    ts = datetime.strptime(r["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    if state == "pending" and time.time() - ts >= stale:
        state = "none"
except Exception:
    pass
print(state)' "$PENDING_STALE_MIN" 2>/dev/null
}

# review_evidence <pr> <sha>: what review backs this exact head?
# POLICY section 2 requires a review against the card's acceptance criteria and
# section 3 adds a qa sign-off on trust-sensitive paths. Both are decided by
# review-evidence.py; this function only feeds it the PR (title/body/files/
# reviews) and the board DB, and normalises any failure to "missing-review":
# an unreadable record must block a merge, not wave it through.
# Prints "<verdict><TAB><detail>"; verdict is ok, missing-review or missing-qa.
review_evidence() {
  local pr="$1" sha="$2" json ev
  json=$(gh pr view "$pr" --json title,body,files,reviews 2>/dev/null) || json=""
  ev=$(printf '%s' "$json" | python3 "$REVIEW_HELPER" "$sha" "$KANBAN_DB" 2>/dev/null)
  case "$ev" in
    ok|ok$'\t'*|missing-qa$'\t'*|missing-review|missing-review$'\t'*)
      printf '%s\n' "$ev" ;;
    *) printf 'missing-review\tunreadable review record\n' ;;
  esac
}

# merge_pr <pr> <gated-sha>: merge only a green that is still the head, not
# BEHIND, and backed by a recorded review. --match-head-commit closes the last
# microsecond of that race.
# Returns 0 when merged, when the merge was attempted, or when the green was
# stale; 3 when the only thing missing is the review record, so a caller that has
# not started a gate can move on to the next candidate instead of ending the pass
# on a PR that would be re-picked first on every tick.
merge_pr() {
  local pr="$1" sha="$2" view got gstate ev verdict detail
  view=$(view_pr "$pr"); got=${view%% *}; gstate=${view#* }
  if [ "$got" != "$sha" ] || [ "$gstate" = BEHIND ] || [ "$gstate" = DIRTY ]; then
    log "stale-green discarded $sha"
    return 0
  fi
  ev=$(review_evidence "$pr" "$sha")
  verdict=${ev%%$'\t'*}
  detail=${ev#*$'\t'}
  case "$verdict" in
    ok)
      log "review ok: PR #$pr at ${sha:0:12}; authorised by $detail" ;;
    missing-qa)
      log "review missing: PR #$pr green at $sha, no qa sign-off for trust-sensitive paths ($detail)"
      return 3 ;;
    *)
      log "review missing: PR #$pr green at $sha, no review on record${detail:+ ($detail)}"
      return 3 ;;
  esac
  if gh pr merge "$pr" --squash --delete-branch --match-head-commit "$sha" >/dev/null 2>&1; then
    log "merged PR #$pr at ${sha:0:12}"
  else
    log "merge failed for PR #$pr at ${sha:0:12}; re-pick next pass"
  fi
  return 0
}

CANDIDATES=$(gh pr list --state open --limit 100 \
  --json number,updatedAt,mergeStateStatus,isDraft,isCrossRepository,labels 2>/dev/null) || exit 0
PICKS=$(printf '%s' "$CANDIDATES" | python3 -c '
import json, sys
rows = json.load(sys.stdin) or []
def named(pr, name):
    return any((l or {}).get("name") == name for l in (pr.get("labels") or []))
rows = [r for r in rows
        if not r.get("isDraft") and not r.get("isCrossRepository")
        and (r.get("mergeStateStatus") or "") != "DIRTY"
        and not named(r, "needs-human")]
rows.sort(key=lambda r: r.get("updatedAt") or "")
print("\n".join(str(r.get("number")) for r in rows))' 2>/dev/null) || exit 0

for PR in $PICKS; do
  VIEW=$(view_pr "$PR"); SHA=${VIEW%% *}; MSTATE=${VIEW#* }
  # Empty or malformed answer: do not guess a SHA.
  if [ -z "$SHA" ] || [ "$SHA" = "$VIEW" ]; then continue; fi

  # Step 2: never gate a BEHIND head -- its green dies the moment anything
  # merges. Update first, then gate the head GitHub made.
  if [ "$MSTATE" = BEHIND ]; then
    log "PR #$PR head ${SHA:0:12} is BEHIND; update-branch first"
    if ! gh pr update-branch "$PR" >/dev/null 2>&1; then
      log "PR #$PR update-branch failed; re-pick next pass"
      exit 0
    fi
    # update-branch is queued server-side; wait for the new head instead of
    # gating the stale one out of impatience.
    NEW=""
    for _ in $(seq 1 30); do
      NEW=$(view_pr "$PR")
      [ -n "$NEW" ] && [ "${NEW%% *}" != "$SHA" ] && break
      sleep 1
    done
    NEWSHA=${NEW%% *}
    if [ -z "$NEWSHA" ] || [ "$NEWSHA" = "$SHA" ]; then
      log "PR #$PR update-branch produced no new head; re-pick next pass"
      exit 0
    fi
    log "PR #$PR updated ${SHA:0:12} -> ${NEWSHA:0:12}"
    SHA=$NEWSHA; MSTATE=${NEW#* }
  fi

  STATE=$(status_of "$SHA")
  case "$STATE" in
    # A red head is waiting on its author and a live pending is already being
    # gated, so neither is ours to act on now. Skipping them (rather than ending
    # the pass) keeps the queue draining behind them.
    pending|failure|error|'?')
      log "PR #$PR head ${SHA:0:12}: local-ci is $STATE; not gating"
      continue ;;
  esac

  if [ "$STATE" = success ]; then
    log "PR #$PR head ${SHA:0:12} already green; merging"
    merge_pr "$PR" "$SHA"; mrc=$?
    # Review missing is not this PR's turn to hold the pass: no gate was started,
    # so draining the next candidate is still one atomic step. Ending here would
    # let an unreviewed green monopolise every tick (it sorts oldest first).
    [ "$mrc" = 3 ] && continue
    exit 0
  fi

  # Step 3+4: gate under this pass's lock, then merge in the same pass.
  log "PR #$PR head ${SHA:0:12} has no usable local-ci status; gating"
  out=$(LOCAL_CI_LOCK="$LOCK" LOCAL_CI_LOCK_OWNER="$PASS_RUN" \
        LOCAL_CI_LOCK_SINCE="$LC_SINCE" LOCAL_CI_LOCK_HOST="$LC_HOST" \
        bash "$GATE" "$PR" 2>&1); rc=$?
  printf '%s\n' "$out"
  # Lost a race to another sweep: a skip, not a failure. Match the message, not
  # the exit code alone -- rc=2 also covers usage and fork PRs.
  if [ "$rc" = 2 ] && printf '%s' "$out" | grep -q "already running"; then
    echo "local-ci: another sweep holds the lock; skipping"
    exit 0
  fi
  # A red suite is a RESULT, not a crash: local-ci.sh has already recorded it as
  # a `local-ci` commit status on the head SHA and written the log. Exiting 1
  # made the cron wrapper report "Cron failed" for a normal red PR
  # (2026-12-02, PR #41), which #46 removed and this branch must not bring back.
  # The pass still ends here: a red head is not merged, and the next tick skips
  # it because the recorded status is `failure`.
  if [ "$rc" = 1 ]; then
    log "PR #$PR RED on ${SHA:0:12}; result recorded, not merging"
    exit 0
  fi
  if [ "$rc" != 0 ]; then
    log "PR #$PR gate failed (rc=$rc); not merging"
    exit "$rc"
  fi
  # Step 5: the green is only usable if the head did not move and is not BEHIND
  # now -- another actor's merge re-stales it while the gate runs.
  VIEW=$(view_pr "$PR"); GOT=${VIEW%% *}; GSTATE=${VIEW#* }
  if [ "$GOT" != "$SHA" ] || [ "$GSTATE" = BEHIND ]; then
    log "stale-green discarded $SHA"
    exit 0
  fi
  # A green that loses its review at the last step (rc=3) ends the pass on
  # purpose: the 15-minute gate was already spent and the status is recorded, so
  # the next tick takes the already-green branch above instead of gating again.
  merge_pr "$PR" "$SHA"
  exit 0
done
  # Idle ticks are the common case (drafts only, or everything freshly gated).
  # Record it but keep it off the chat: a 10-minute cron announcing "nothing to do"
  # every tick trains everyone to ignore the channel.
  printf '%s %s
' "$(date -Is)" "local-ci: no actionable PR" >> "$SWEEP_LOG" 2>/dev/null || true
exit 0
