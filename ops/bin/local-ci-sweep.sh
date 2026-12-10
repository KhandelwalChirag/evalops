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
#   1. pick one candidate: oldest updatedAt, not draft, `needs-human`, or from a
#      fork. A DIRTY head is picked too, so the pass can say so on the PR
#      instead of dropping it silently (t_63768a91);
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
#   LOCAL_CI_SKIP_STATE              consecutive-skip counter (default /tmp/benchy-local-ci.skips)
#   LOCAL_CI_SKIP_MARKER             starvation marker (default /tmp/benchy-local-ci.starved)
#   LOCAL_CI_SKIP_ALARM              consecutive skips that make it loud (default 3)
#   LOCAL_CI_GATE                    gate to run (default <root>/ops/bin/local-ci.sh)
#   LOCAL_CI_LOCK_LIB                lock helpers (default: sibling local-ci-lock.sh)
#   LOCAL_CI_HOSTED_EXCEPTIONS       bootstrap exception file for the hosted gate
#                                    (default: sibling ../ci/hosted-gate-exceptions)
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
SKIP_STATE="${LOCAL_CI_SKIP_STATE:-/tmp/benchy-local-ci.skips}"
SKIP_MARKER="${LOCAL_CI_SKIP_MARKER:-/tmp/benchy-local-ci.starved}"
SKIP_ALARM="${LOCAL_CI_SKIP_ALARM:-3}"
case "$SKIP_ALARM" in ''|*[!0-9]*|0) SKIP_ALARM=3 ;; esac
GATE="${LOCAL_CI_GATE:-$ROOT/ops/bin/local-ci.sh}"
MODE=run
[ "${1:-}" = "--probe" ] && MODE=probe

SELF_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)
LOCK_LIB="${LOCAL_CI_LOCK_LIB:-$SELF_DIR/local-ci-lock.sh}"
[ -f "$LOCK_LIB" ] || LOCK_LIB="$ROOT/ops/bin/local-ci-lock.sh"
# shellcheck source=local-ci-lock.sh
. "$LOCK_LIB" 2>/dev/null || { echo "local-ci-sweep: cannot load $LOCK_LIB" >&2; exit 2; }

# POLICY rule 1's hosted half (t_cb33cb6e). The rule lived in prose only:
# `merge_pr` gated on the `local-ci` commit status and never asked the hosted
# `ci` workflow, so PR #95 merged with `docker` red on its head. Both merge
# paths source this file, so the rule and the tool cannot drift apart again.
# A missing library is an infra error, not a reason to merge on one gate.
HOSTED_LIB="$SELF_DIR/hosted-ci-gate.sh"
[ -f "$HOSTED_LIB" ] || HOSTED_LIB="$ROOT/ops/bin/hosted-ci-gate.sh"
# shellcheck source=hosted-ci-gate.sh
. "$HOSTED_LIB" 2>/dev/null || { echo "local-ci-sweep: cannot load $HOSTED_LIB" >&2; exit 2; }
HCG_REPO="$REPO"
HCG_EXCEPTIONS="${LOCAL_CI_HOSTED_EXCEPTIONS:-$(cd "$(dirname "$HOSTED_LIB")/.." && pwd)/ci/hosted-gate-exceptions}"

# free | held | stale. Staleness is aged from the owner's heartbeat, not from
# `kill -0`: a run started in another pid namespace is alive there but invisible
# here, and reclaiming its lock is what let two suites run at once (t_9a1c2d36).
lock_state() { lc_state "$LOCK" "$STALE_MIN"; }

log() {
  mkdir -p "$(dirname "$SWEEP_LOG")" 2>/dev/null || true
  printf '%s %s\n' "$(date -Is)" "$*" | tee -a "$SWEEP_LOG" 2>/dev/null || true
}

# A single skip is normal -- the suite is 15 minutes and this cron is 10 -- but a
# RUN of them is not, and silence is how it hid. On 2026-12-09 a landing pass
# held the lock across its hosted-CI wait, so 15 consecutive ticks logged
# `skipped - already running` against a live holder and nothing was gated for
# four hours (t_94e77611). The count is durable (one file, one line), the
# SKIP_ALARM-th consecutive skip is loud on stdout and in the log, and the
# marker file names it for whoever looks at /tmp. Still exit 0: being locked out
# is a normal no-op for the cron wrapper, not a failed job.
record_skip() {
  local n pid age msg
  n=$(cat "$SKIP_STATE" 2>/dev/null || echo 0)
  case "$n" in ''|*[!0-9]*) n=0 ;; esac
  n=$((n + 1))
  printf '%s\n' "$n" > "$SKIP_STATE" 2>/dev/null || true
  [ "$n" -ge "$SKIP_ALARM" ] || return 0
  pid=$(lc_owner_get "$LOCK" pid)
  age=$(lc_owner_age "$LOCK")
  msg="WARNING: $n consecutive gate skips; holder pid=${pid:-unknown} age=${age}s; the gate cron is not being served"
  printf '%s\n' "$msg"
  mkdir -p "$(dirname "$SWEEP_LOG")" 2>/dev/null || true
  printf '%s %s\n' "$(date -Is)" "$msg" >> "$SWEEP_LOG" 2>/dev/null || true
  printf '%s %s\n' "$(date -Is)" "$msg" > "$SKIP_MARKER" 2>/dev/null || true
}

# A tick that gets the lock ends the starvation: the queue can be served again,
# so the counter restarts and the marker goes. Whatever the pass then does with
# the head is its own result.
clear_skips() {
  if [ -f "$SKIP_MARKER" ]; then log "starvation cleared: this tick got the gate lock"; fi
  rm -f "$SKIP_MARKER" 2>/dev/null || true
  printf '0\n' > "$SKIP_STATE" 2>/dev/null || true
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
    record_skip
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
  record_skip
  exit 0
fi
PASS_RUN="$LC_RUN"
clear_skips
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

# merge_pr <pr> <gated-sha>: merge only a green that is still the head, not
# BEHIND, and green on **both** gates. --match-head-commit closes the last
# microsecond of the head race; hosted_authorises closes the one that mattered
# (t_cb33cb6e: PR #95 merged on `local-ci` alone while its hosted `docker` job
# was red, which ops/POLICY.md rule 1 has forbidden since t_6764707c).
merge_pr() {
  local pr="$1" sha="$2" view got gstate
  view=$(view_pr "$pr"); got=${view%% *}; gstate=${view#* }
  if [ "$got" != "$sha" ] || [ "$gstate" = BEHIND ] || [ "$gstate" = DIRTY ]; then
    log "stale-green discarded $sha"
    return 0
  fi
  if ! hosted_authorises "$pr" "$sha"; then return 0; fi
  if gh pr merge "$pr" --squash --delete-branch --match-head-commit "$sha" >/dev/null 2>&1; then
    log "merged PR #$pr at ${sha:0:12} -- authorised by $HOSTED_WHY"
  else
    log "merge failed for PR #$pr at ${sha:0:12}; re-pick next pass"
  fi
}

# hosted_refusal <pr> <sha> <jobs> <verb>: the refusal POLICY rule 1 owes, and
# the remedy it owes *with* it (t_828f7c3c). A block that names no next step is
# a silencer: PR #132 carried a docker red inherited from a base that was red
# before the fix merged, so the sweep refused it on every pass and nothing moved
# its head. Every refusal now either triggers a re-run of the failed jobs on the
# same head (logged like a gate authorisation) or, once that attempt is spent,
# names the jobs in a comment and says what would clear them.
hosted_refusal() {
  local pr="$1" sha="$2" jobs="$3" verb="$4" names
  names=$(printf '%s' "$jobs" | paste -sd ',' -)
  if hcg_retry_red "$pr" "$sha" "$jobs"; then
    log "PR #$pr head ${sha:0:12}: hosted ci RED ($names); remedy: $HCG_REMEDY -- not $verb this pass, re-deciding next pass"
    return 0
  fi
  log "PR #$pr head ${sha:0:12}: hosted ci RED ($names); not $verb -- $HCG_REMEDY"
  hcg_comment_refusal "$pr" "$sha" "$jobs" "$HCG_REMEDY"
  return 0
}

# hosted_authorises <pr> <sha>: POLICY rule 1's hosted half. 0 authorises the
# merge and sets HOSTED_WHY to the gate that did it (the merge log must say
# which one, so a merge on the bootstrap exception is never indistinguishable
# from a clean both-gates merge). A red that master fails too, and that a card
# owns, is the only exception; everything else -- red, pending, absent,
# unreadable -- is a refusal.
hosted_authorises() {
  local pr="$1" sha="$2" verdict jobs excused unexcused
  HOSTED_WHY=""
  verdict=$(hosted_verdict "$sha")
  case "$verdict" in
    green)
      HOSTED_WHY="local-ci + hosted ci (both green on the head SHA)"
      return 0 ;;
    pending|absent|'?')
      log "PR #$pr ${sha:0:12}: hosted ci is $verdict; not merging (missing is not a pass)"
      return 1 ;;
    red:*)
      jobs=${verdict#red:}
      excused=$(hcg_excused "$jobs")
      unexcused=$(hcg_unexcused "$jobs" "$excused")
      if [ -n "$unexcused" ]; then
        hosted_refusal "$pr" "$sha" "$unexcused" merging
        return 1
      fi
      HOSTED_WHY="local-ci + hosted exception ($excused listed in ops/ci/hosted-gate-exceptions, red on master too)"
      log "PR #$pr ${sha:0:12}: hosted ci RED but excused -- $excused"
      return 0 ;;
    *)
      log "PR #$pr ${sha:0:12}: hosted ci verdict '$verdict' is unusable; not merging"
      return 1 ;;
  esac
}

# hosted_red_refusal <pr> <sha>: 0 only for a red the exception does not cover.
# Step 3 is ~15 minutes of host time, and a head the hosted gate will refuse is
# not worth a suite; the merge itself still re-decides on the head it merges.
# A pending run is deliberately not a refusal here: the gate and the hosted run
# should overlap, or every merge would wait for one and then the other.
# The refusal carries its remedy (`hosted_refusal`): the failed jobs are re-run
# once on this head, and only a red that survives that is called real.
hosted_red_refusal() {
  local pr="$1" sha="$2" verdict jobs excused unexcused
  verdict=$(hosted_verdict "$sha")
  case "$verdict" in
    red:*) ;;
    *) return 1 ;;
  esac
  jobs=${verdict#red:}
  excused=$(hcg_excused "$jobs")
  unexcused=$(hcg_unexcused "$jobs" "$excused")
  [ -n "$unexcused" ] || return 1
  hosted_refusal "$pr" "$sha" "$unexcused" gating
  return 0
}

# conflict_note <pr> <sha>: say on the PR, once per head, that the head is not
# being gated because it cannot merge. A DIRTY head was either dropped at pick
# time with no trace at all, or (when GitHub still answered UNKNOWN at pick time
# and DIRTY by the time the pass read it) gated anyway -- 15 minutes of host
# time for a green nobody could merge, whose eventual failure showed up as
# whatever stage tripped on the head (t_63768a91: `hostedselftest exit=127` on
# #106, a conflict with nothing to do with the self-test). `update-branch`
# cannot clear a conflict, so the note names the one thing that can: a rebase.
# The marker is the dedupe and the sweep stays stateless across passes; a
# rebased head is a new SHA and therefore a new note.
conflict_note() {
  local pr="$1" sha="$2" marker body
  marker="conflicts with master: ${sha:0:12}"
  hcg_marker_seen "$pr" "$marker" && return 0
  body=$(mktemp "${TMPDIR:-/tmp}/lcdirty.XXXXXX") || return 0
  {
    echo "not gated: ${sha:0:12} conflicts with \`master\`."
    echo
    echo "GitHub reports \`mergeStateStatus: DIRTY\` for this head, so it cannot be merged however green the gate goes. \`gh pr update-branch\` cannot clear a conflict either -- the branch needs a real rebase onto \`master\`."
    echo
    echo "The gate has not run on this head, and this is not a test failure: no stage was started. Rebase, push, and the next pass gates the new head."
    echo
    echo "<!-- $marker -->"
  } >"$body"
  hcg_comment "$pr" "$body"
  rm -f "$body"
  log "PR #$pr ${sha:0:12}: commented 'conflicts with master; needs a rebase'"
}

CANDIDATES=$(gh pr list --state open --limit 100 \
  --json number,updatedAt,mergeStateStatus,isDraft,isCrossRepository,labels 2>/dev/null) || exit 0
PICKS=$(printf '%s' "$CANDIDATES" | python3 -c '
import json, sys
rows = json.load(sys.stdin) or []
def named(pr, name):
    return any((l or {}).get("name") == name for l in (pr.get("labels") or []))
# DIRTY is NOT filtered here: GitHub answers UNKNOWN until it has computed the
# mergeability, so a pick-time filter misses the head that turns DIRTY by the
# time the pass reads it -- and a filtered head gets no explanation at all. The
# loop classifies it (conflict_note) and moves on to the next candidate.
rows = [r for r in rows
        if not r.get("isDraft") and not r.get("isCrossRepository")
        and not named(r, "needs-human")]
rows.sort(key=lambda r: r.get("updatedAt") or "")
print("\n".join(str(r.get("number")) for r in rows))' 2>/dev/null) || exit 0

for PR in $PICKS; do
  VIEW=$(view_pr "$PR"); SHA=${VIEW%% *}; MSTATE=${VIEW#* }
  # Empty or malformed answer: do not guess a SHA.
  if [ -z "$SHA" ] || [ "$SHA" = "$VIEW" ]; then continue; fi

  # A DIRTY head cannot merge however green it gets (merge_pr refuses it), so
  # gating it spends the pass and then throws the result away. Classify it BEFORE
  # the gate, say why on the PR, and move on: this is the classification
  # t_63768a91 asked for, and it comes before the BEHIND arm because
  # update-branch cannot clear a conflict.
  if [ "$MSTATE" = DIRTY ]; then
    log "PR #$PR head ${SHA:0:12} is DIRTY (conflicts with master); needs a rebase, not a gate"
    conflict_note "$PR" "$SHA"
    continue
  fi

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
    log "PR #$PR head ${SHA:0:12} already green; merging"
    merge_pr "$PR" "$SHA"
    exit 0
  fi

  # A head whose hosted run is red in a way the exception does not cover cannot
  # merge even if this gate goes green, so refuse it before spending ~15 minutes
  # of host time (t_cb33cb6e). The merge itself re-decides on the head it merges.
  if hosted_red_refusal "$PR" "$SHA"; then continue; fi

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
  # rc=3 is "head moved during the run" -- a race with whoever pushed, not an
  # infra fault. The gate already wrote the truth on the head it ran; record the
  # race and end the pass, and the next tick will gate the new head. Propagating
  # 3 made the cron report "Script exited with code 3" for a normal race.
  if [ "$rc" = 3 ]; then
    log "PR #$PR head moved during the gate; re-pick next pass"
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
  merge_pr "$PR" "$SHA"
  exit 0
done
  # Idle ticks are the common case (drafts only, or everything freshly gated).
  # Record it but keep it off the chat: a 10-minute cron announcing "nothing to do"
  # every tick trains everyone to ignore the channel.
  printf '%s %s
' "$(date -Is)" "local-ci: no actionable PR" >> "$SWEEP_LOG" 2>/dev/null || true
exit 0
