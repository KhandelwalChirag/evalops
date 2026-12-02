#!/usr/bin/env bash
# Run local CI for the first open PR that has no `local-ci` status on its head.
# Designed for a Hermes no-agent cron every 10 minutes. One PR per pass.
set -uo pipefail
export PATH="$HOME/.local/bin:$PATH"
ROOT="/mnt/c/Users/hkhan/evalops"
REPO="KhandelwalChirag/evalops"
cd "$ROOT" || exit 0

# The suite takes ~11 min, longer than this 10-min cron, so an overlapping tick is
# normal and must be a silent no-op: the cron wrapper reports any non-zero exit as
# a failed job. (2026-12-02 21:40: a healthy run on PR #40 made the next tick exit
# 2 with "local-ci is already running" and paged the chief.)
#
# Exit: 0 = ran, nothing to do, or another sweep holds the lock; 2 = infra error.
# --probe reports lock state without taking it or running anything.
LOCK="${LOCAL_CI_LOCK:-/tmp/benchy-local-ci.lock}"
STALE_MIN="${LOCAL_CI_STALE_MINUTES:-45}"
PENDING_STALE_MIN="${LOCAL_CI_PENDING_STALE_MINUTES:-20}"
MODE=run
[ "${1:-}" = "--probe" ] && MODE=probe

lock_state() {
  [ -d "$LOCK" ] || { echo free; return; }
  local now since age pid
  now=$(date +%s)
  # Field-based parse: an empty "pid=" must not swallow the rest of the line.
  since=$(awk '{for(i=1;i<=NF;i++) if ($i ~ /^since=/) print substr($i,7)}' "$LOCK/owner" 2>/dev/null | head -1)
  pid=$(awk '{for(i=1;i<=NF;i++) if ($i ~ /^pid=/) print substr($i,5)}' "$LOCK/owner" 2>/dev/null | head -1)
  [ -n "${since:-}" ] || since=$(stat -c %Y "$LOCK" 2>/dev/null || echo "$now")
  age=$(( now - since ))
  # Owner metadata is authoritative: a live pid is a real run, a dead pid is an
  # orphan. Never key on "some local-ci process exists" — another run for a
  # different lock path would then masquerade as the holder.
  if [ -n "${pid:-}" ]; then
    if kill -0 "$pid" 2>/dev/null; then echo held; else echo stale; fi
    return
  fi
  # No owner file (lock written by an older local-ci.sh): the only signal is
  # whether some local-ci.sh is alive. Waiting out the 45-minute window here
  # would stall the merge gate — a killed run left exactly such a lock at 21:31
  # today — so a lock with no owner and no live process is stale.
  # Exclude this process and its parent: their command lines contain the
  # pattern when the sweep is invoked through a shell wrapper.
  if ps -eo pid=,ppid=,cmd= 2>/dev/null | awk -v me=$$ -v dad=$PPID \
      '($1 != me && $1 != dad) && /[o]ps\/bin\/local-ci\.sh/ { f = 1 } END { exit(f ? 0 : 1) }'; then
    echo held
  else
    echo stale
  fi
}

state=$(lock_state)
if [ "$MODE" = probe ]; then echo "lock: $state"; exit 0; fi
case "$state" in
  held)
    # A skip must not page: the suite is 11 minutes and this cron is 10, so an
    # overlap happens on roughly half the ticks. Keep the reason in a log.
    mkdir -p "$ROOT/ops/reports/ci" 2>/dev/null || true
    printf '%s skipped - already running: %s\n' "$(date -Is)" \
      "$(cat "$LOCK/owner" 2>/dev/null | tr '\n' ' ')" \
      >> "$ROOT/ops/reports/ci/sweep.log" 2>/dev/null || true
    exit 0 ;;
  stale)
    echo "local-ci: reclaiming stale lock ($(cat "$LOCK/owner" 2>/dev/null | tr '\n' ' '))"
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
