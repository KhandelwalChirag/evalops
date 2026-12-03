#!/usr/bin/env bash
# Run local CI for the first open PR that has no `local-ci` status on its head.
# Designed for a Hermes no-agent cron every 10 minutes. One PR per pass.
set -uo pipefail
export PATH="$HOME/.local/bin:$PATH"
ROOT="${LOCAL_CI_ROOT:-/mnt/c/Users/hkhan/evalops}"
REPO="KhandelwalChirag/evalops"
cd "$ROOT" || exit 0

# The suite takes ~11 min, longer than this 10-min cron, so an overlapping tick is
# normal and must be a silent no-op: the cron wrapper reports any non-zero exit as
# a failed job. (2026-12-02 21:40: a healthy run on PR #40 made the next tick exit
# 2 with "local-ci is already running" and paged the chief.)
#
# Exit: 0 = ran, nothing to do, or another sweep holds the lock; 2 = infra error.
# --probe reports lock state without taking it or running anything.
#
# Knobs (env):
#   LOCAL_CI_LOCK                    lock directory (default /tmp/benchy-local-ci.lock)
#   LOCAL_CI_STALE_MINUTES           heartbeat silence that makes a lock reclaimable (45)
#   LOCAL_CI_PENDING_STALE_MINUTES   a pending status older than this is abandoned (20)
#   LOCAL_CI_ROOT                    repo checkout (default /mnt/c/Users/hkhan/evalops)
#   LOCAL_CI_SWEEP_LOG               skip/reclaim log (default <root>/ops/reports/ci/sweep.log)
#   LOCAL_CI_LOCK_LIB                lock helpers (default: sibling local-ci-lock.sh)
LOCK="${LOCAL_CI_LOCK:-/tmp/benchy-local-ci.lock}"
STALE_MIN="${LOCAL_CI_STALE_MINUTES:-45}"
PENDING_STALE_MIN="${LOCAL_CI_PENDING_STALE_MINUTES:-20}"
SWEEP_LOG="${LOCAL_CI_SWEEP_LOG:-$ROOT/ops/reports/ci/sweep.log}"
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

state=$(lock_state)
if [ "$MODE" = probe ]; then echo "lock: $state"; exit 0; fi
case "$state" in
  held)
    # A skip must not page: the suite is 11 minutes and this cron is 10, so an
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
PRS=$(gh pr list --state open --json number --jq '.[].number' 2>/dev/null) || exit 0
for PR in $PRS; do
  SHA=$(gh pr view "$PR" --json headRefOid --jq .headRefOid 2>/dev/null) || continue
  STATUSES=$(gh api "repos/$REPO/commits/$SHA/statuses?per_page=100" \
    --jq '[.[] | select(.context=="local-ci") | {state, created_at}]' 2>/dev/null) || continue
  # A `pending` status with no live run behind it is an abandoned run (killed
  # cron, timeout, crashed shell). Treating it as "already checked" would skip
  # that PR forever, so a pending older than PENDING_STALE_MIN does not count.
  LIVE=$(printf '%s' "$STATUSES" | python3 -c '
import sys, json, time
from datetime import datetime, timezone
stale = int(sys.argv[1]) * 60
now = time.time()
try:
    rows = json.load(sys.stdin) or []
except Exception:
    rows = []
def age(r):
    try:
        ts = datetime.strptime(r["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        return now - ts
    except Exception:
        return 0.0
print(len([r for r in rows if r.get("state") != "pending" or age(r) < stale]))
' "$PENDING_STALE_MIN" 2>/dev/null)
  if [ "${LIVE:-0}" = "0" ]; then
    echo "local-ci: PR #$PR head ${SHA:0:12} has no local-ci status; running"
    out=$(bash "${LOCAL_CI_BIN:-$ROOT/ops/bin/local-ci.sh}" "$PR" 2>&1); rc=$?
    printf '%s\n' "$out"
    # Lost a race to another sweep: a skip, not a failure. Match the message, not
    # the exit code alone — rc=2 also covers usage and fork PRs.
    if [ "$rc" = 2 ] && printf '%s' "$out" | grep -q "already running"; then
      echo "local-ci: another sweep holds the lock; skipping"
      exit 0
    fi
    # A red suite is a RESULT, not a crash: the outcome is already recorded as a
    # `local-ci` commit status on the head SHA and in the log. Exiting 1 made the
    # cron wrapper report "Cron failed" for a normal red PR (2026-12-02, PR #41).
    if [ "$rc" = 1 ]; then
      echo "local-ci: PR #$PR RED on ${SHA:0:12} - result recorded on the PR; log ops/reports/ci/pr-${PR}-${SHA:0:12}.log"
      exit 0
    fi
    exit $rc
  fi
done
exit 0
