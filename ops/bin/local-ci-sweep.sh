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
#      the deadlock.
#
# POLICY rule 1 requires BOTH gates on the exact head: `local-ci` success and
# the hosted `ci` workflow success. Branch protection enforces only `local-ci`,
# so every merge is also conditional on the hosted run (see `hosted_ci`). A
# queued/in_progress hosted run defers the green to the next pass; a red,
# cancelled, neutral or absent one blocks the head exactly as a red local-ci
# does. Merging on the local gate alone is the failure this guard prevents
# (t_bbf205de).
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

# status_of <sha>: the `local-ci` verdict on that commit, or "none" when the
# head is re-gateable. A `pending` older than PENDING_STALE_MIN is an abandoned
# run (killed cron, timeout) and counts as none -- treating it as "already
# checked" would skip that PR forever. "?" means the read failed, which is not
# the same as none.
#
# `error` is NOT a result (t_33fbea74). It is what a killed/bounded run posts
# ("interrupted by signal", "cannot create worktree", "head moved"), and a
# crash is not a measurement -- the same principle as VERIFIER_UNSTABLE (AGENTS
# trust invariant 3). The head stays re-gateable, but bounded: 2 consecutive
# `error` runs on one SHA is a loop, reported as `gate-error-loop` and left for
# a human/agent instead of being retried forever. `failure` remains terminal: a
# red suite is a result and re-running it is the opposite of what the queue
# needs (PR #46).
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
def age(r):
    try:
        ts = datetime.strptime(r["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        return time.time() - ts
    except Exception:
        return 0.0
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
    print("pending" if age(newest) < stale else "none")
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
    print(state)' "$PENDING_STALE_MIN" 2>/dev/null
}

# hosted_ci <sha>: the verdict of the hosted `ci` workflow on that exact
# commit. Read by SHA, not by branch: `--commit` alone answered `[]` for a SHA
# whose run GitHub had created seconds earlier, so the rows are filtered on
# headSha and a row for another commit is not this head's result.
# Prints one of:
#   success        completed / success
#   wait:<status>  queued, in_progress, requested, pending -- come back later
#   <conclusion>   completed but failure, cancelled, neutral, skipped, ...
#   missing        no run on this SHA (a missing check is not a pass)
#   ?              the read itself failed (not a result)
hosted_ci() {
  local rows rc out
  rows=$(gh run list --workflow ci --commit "$1" --json headSha,status,conclusion 2>/dev/null); rc=$?
  [ "$rc" = 0 ] || { echo "?"; return 0; }
  out=$(printf '%s' "$rows" | python3 -c '
import json, sys
sha = sys.argv[1]
try:
    rows = json.load(sys.stdin)
except Exception:
    print("?"); raise SystemExit
rows = [r for r in (rows or []) if isinstance(r, dict)]
mine = [r for r in rows if (r.get("headSha") or "") == sha]
if not mine:
    print("missing"); raise SystemExit
def st(r):
    return (r.get("status") or "").strip().lower()
def con(r):
    return (r.get("conclusion") or "").strip().lower()
# A re-run can leave several rows on one SHA: any completed green is the green
# for the head; a still-running re-run is a wait; else the newest conclusion.
if any(st(r) == "completed" and con(r) == "success" for r in mine):
    print("success"); raise SystemExit
running = [r for r in mine if st(r) != "completed"]
if running:
    print("wait:" + (st(running[0]) or "unknown")); raise SystemExit
print(con(mine[0]) or "unknown")' "$1" 2>/dev/null)
  printf '%s' "${out:-?}"
}

# require_hosted_green <pr> <sha>: POLICY rule 1's second bell. THE hosted `ci`
# workflow must be success on this exact SHA before anything merges; branch
# protection enforces `local-ci` only, so nothing else stands in for it.
# Returns 0 = may merge; 1 = blocked head (skip, keep draining the queue);
# 2 = the hosted run is still queued/in_progress: leave the head unmerged and
# END the pass (the local green stays good; spending the pass on a second gate
# would burn 14 minutes on a head whose second gate is not finished yet).
# A missing run is a missing check, not a pass (POLICY rule 1).
require_hosted_green() {
  local pr="$1" sha="$2" hstate
  hstate=$(hosted_ci "$sha")
  case "$hstate" in
    success) return 0 ;;
    wait:*)
      log "PR #$pr head ${sha:0:12}: hosted ci is ${hstate#wait:} on $sha; local green deferred, not merging"
      return 2 ;;
    missing)
      log "PR #$pr head ${sha:0:12}: hosted ci is missing on $sha; a missing check is not a pass"
      return 1 ;;
    '?')
      log "PR #$pr head ${sha:0:12}: hosted ci could not be read; not merging"
      return 1 ;;
    *)
      log "PR #$pr head ${sha:0:12}: hosted ci is $hstate on $sha; not merging"
      return 1 ;;
  esac
}

# merge_pr <pr> <gated-sha>: merge only a green that is still the head and not
# BEHIND. --match-head-commit closes the last microsecond of that race.
merge_pr() {
  local pr="$1" sha="$2" view got gstate
  view=$(view_pr "$pr"); got=${view%% *}; gstate=${view#* }
  if [ "$got" != "$sha" ] || [ "$gstate" = BEHIND ] || [ "$gstate" = DIRTY ]; then
    log "stale-green discarded $sha"
    return 0
  fi
  if gh pr merge "$pr" --squash --delete-branch --match-head-commit "$sha" >/dev/null 2>&1; then
    log "merged PR #$pr at ${sha:0:12}"
  else
    log "merge failed for PR #$pr at ${sha:0:12}; re-pick next pass"
  fi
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
    # gated, so neither is ours to act on now. A read failure is not a result
    # either. Skipping them (rather than ending the pass) keeps the queue
    # draining behind them. `error` is deliberately absent: a killed/crashed
    # run is not a measurement, so that head falls through and is re-gated.
    pending|failure|'?')
      log "PR #$PR head ${SHA:0:12}: local-ci is $STATE; not gating"
      continue ;;
    # Two `error` runs on one SHA means re-gating loops: stop retrying and
    # leave the head for a human/agent (t_33fbea74).
    gate-error-loop)
      log "PR #$PR head ${SHA:0:12} gate-error-loop: 2 consecutive errors; not gating"
      continue ;;
  esac

  if [ "$STATE" = success ]; then
    log "PR #$PR head ${SHA:0:12} local-ci is green; checking hosted ci"
    require_hosted_green "$PR" "$SHA"; hrc=$?
    [ "$hrc" = 0 ] || { [ "$hrc" = 2 ] && exit 0; continue; }
    merge_pr "$PR" "$SHA"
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
  # POLICY rule 1: the local gate is only half the merge. This pass just spent
  # ~14 minutes on it, so a hosted run that is still going ends the pass here
  # (the local green is durable); a red/missing one blocks the head.
  require_hosted_green "$PR" "$SHA"; hrc=$?
  if [ "$hrc" != 0 ]; then
    exit 0
  fi
  merge_pr "$PR" "$SHA"
  exit 0
done
  # Idle ticks are the common case (drafts only, or everything freshly gated).
  # Record it but keep it off the chat: a 10-minute cron announcing "nothing to do"
  # every tick trains everyone to ignore the channel.
  printf '%s %s
' "$(date -Is)" "local-ci: no actionable PR" >> "$SWEEP_LOG" 2>/dev/null || true
exit 0
