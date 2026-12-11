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
#   1. pick one candidate: oldest head commit, not draft, DIRTY, `needs-human`,
#      or from a fork. The queue key is the head's commit date, NOT `updatedAt`:
#      GitHub bumps `updatedAt` on any comment, so a bot review demoted the PR it
#      had just reviewed (t_0735cf2c). A DIRTY head is picked too, so the pass
#      can say so on the PR instead of dropping it silently (t_63768a91);
#   2. if its head is BEHIND -- decided by `git merge-base --is-ancestor
#      origin/master <head>`, never by the asynchronous `mergeStateStatus` enum
#      (t_96bf89e5) -- `gh pr update-branch` and treat the NEW head as the
#      candidate: never gate a head that is already BEHIND;
#   3. gate that head while this pass holds the lock;
#   4. on green, merge immediately and end the pass: a second gate in the same
#      pass would be staled by the first green's own merge;
#   5. if the head falls BEHIND between gate start and green, discard the result
#      (`stale-green discarded <sha>`) and never merge it, then retry the same
#      PR from step 2 inside this pass -- LOCAL_CI_MAX_ATTEMPTS, default 2 --
#      while the lock is still held. The retry re-gates the NEW head, so a green
#      measured before the update is never the one that merges. A staled green
#      is never reported as "waiting on CI" -- that is what hid the deadlock.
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
#   LOCAL_CI_BOARD_DB                board DB read for card-note review evidence
#                                    (default: HERMES_KANBAN_DB, then the benchy
#                                    board at the spelling that exists on this
#                                    host -- see review-gate.sh)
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

# POLICY rules 2 and 3 (t_fa41aa62), in code and shared with the other merge
# paths. A green head with no review of record is not a mergeable head; before
# this the rules were prose and this sweep merged unreviewed greens. The review
# of record is a verdict comment (`ops/bin/review-sign`), because GitHub refuses
# a formal approval on the author's own PR -- `reviewDecision` is never read.
REVIEW_LIB="$SELF_DIR/review-gate.sh"
[ -f "$REVIEW_LIB" ] || REVIEW_LIB="$ROOT/ops/bin/review-gate.sh"
# shellcheck source=review-gate.sh
. "$REVIEW_LIB" 2>/dev/null || { echo "local-ci-sweep: cannot load $REVIEW_LIB" >&2; exit 2; }
RG_BOARD_DB="${LOCAL_CI_BOARD_DB:-${RG_BOARD_DB:-}}"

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

# refresh_base: bring origin/master up to date once per pass, before any head is
# judged against it. Best-effort on purpose: a failed fetch leaves the previous
# ref, and a stale base can only make a head look MORE current than it is -- the
# direction that does not update-branch, i.e. it costs a pass, never a wrong
# update.
refresh_base() {
  # Explicit source:destination, not a bare `fetch origin master`, so the
  # tracking ref is updated on every git version and whatever refspec the
  # checkout's config carries (the same explicit form local-ci.sh uses for a PR
  # head). A bare refspec only guarantees FETCH_HEAD on some versions.
  git fetch -q origin "+refs/heads/master:refs/remotes/origin/master" \
    >/dev/null 2>&1 || true
}

# behind_by_ancestry <pr> <sha>: does this head contain master?
#   0 = behind (the head does not contain origin/master) -> update-branch first
#   1 = current (the head contains master)               -> never update-branch
#   2 = cannot tell (no origin/master, head unfetchable, git error) -> fall back
#
# Asked of the object graph, never of `mergeStateStatus`. GitHub's enum is a
# cache and it is asynchronous: on 2026-12-09 PRs #127 #119 #116 #115 #113 sat at
# UNKNOWN while every head was several commits behind master, so the BEHIND arm
# below never fired. Their `local-ci: failure` is terminal by design (a red head
# is waiting on its author), so nothing could move them for nine hours even
# though master had already fixed that red in 1e3de35 (t_96bf89e5).
#
# git's exit codes must not collapse: 1 is the answer "no", 128 is "I do not
# know". Reading the latter as behind would update-branch every PR in a checkout
# that cannot answer -- a host-time sink, not a gate.
behind_by_ancestry() {
  local pr="$1" sha="$2" rc
  git rev-parse --verify --quiet "origin/master^{commit}" >/dev/null 2>&1 || return 2
  if ! git cat-file -e "${sha}^{commit}" 2>/dev/null; then
    # A head this checkout has never fetched (this pass fetches a PR head only
    # when it gates one). The PR namespace is the cheapest way to get exactly it.
    git fetch -q origin "+refs/pull/${pr}/head:refs/remotes/origin/pr/${pr}" \
      >/dev/null 2>&1 || true
    git cat-file -e "${sha}^{commit}" 2>/dev/null || return 2
  fi
  git merge-base --is-ancestor origin/master "$sha" 2>/dev/null
  rc=$?
  case "$rc" in
    0) return 1 ;;
    1) return 0 ;;
  esac
  return 2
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
#
# Returns 0 merged; 2 the green is stale (the head moved, or the branch is
# DIRTY: never merged, and not ours to retry); 5 the base moved (the head is
# still this SHA but BEHIND -- re-update and re-gate); 6 no review of record on
# this head (POLICY rules 2/3: the caller drains to the next candidate instead
# of merging, and the log says what is missing); 1 every pre-check passed
# and GitHub still refused the merge -- under `strict` protection the ordinary
# outcome for a head that was current a moment ago -- and 4 not ours to retry
# (the hosted gate refused). The caller re-updates and re-gates on 1 or 5, so a
# green that cannot merge is not a dead end (t_00d8fef7).
merge_pr() {
  local pr="$1" sha="$2" view got gstate err rrc
  view=$(view_pr "$pr"); got=${view%% *}; gstate=${view#* }
  if [ "$got" != "$sha" ]; then
    log "stale-green discarded $sha"
    return 2
  fi
  if [ "$gstate" = BEHIND ]; then
    log "stale-green discarded $sha"
    return 5
  fi
  if [ "$gstate" = DIRTY ]; then
    log "stale-green discarded $sha"
    return 2
  fi
  # POLICY rules 2/3 (t_fa41aa62). Green is not mergeable on its own: the head
  # must carry a review of record, and the check is cheap, so it runs before the
  # hosted read. Neither `reviewDecision` nor an approval of an earlier head can
  # stand in for it.
  review_verdict "$pr" "$sha"; rrc=$?
  if [ "$rrc" != 0 ]; then
    log "review missing: PR #$pr at ${sha:0:12}: $review_why; not merging"
    return 6
  fi
  log "review ok: PR #$pr at ${sha:0:12}; authorised by $review_why"
  if ! hosted_authorises "$pr" "$sha"; then return 4; fi
  # gh's own words decide what a refusal means. Exit 1 is also what a review
  # requirement, a protection race, a secondary rate limit and a network blip
  # return; retrying those spends a second full gate on a cause that is not the
  # base and logs the opposite of what happened (t_00d8fef7, lead review of #172).
  err=$(gh pr merge "$pr" --squash --delete-branch --match-head-commit "$sha" 2>&1 >/dev/null)
  if [ -z "$err" ]; then
    log "merged PR #$pr at ${sha:0:12} -- authorised by $HOSTED_WHY"
    return 0
  fi
  err=$(printf '%s' "$err" | tr '\n' ' ')
  case "$err" in
    *"Base branch was modified"*|*"out of date"*)
      log "merge refused for PR #$pr at ${sha:0:12} (the base moved: $err); retrying under the base update"
      return 1 ;;
    *)
      log "merge refused for PR #$pr at ${sha:0:12}; not the base, not retrying: $err"
      return 2 ;;
  esac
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

# One fetch before the candidate list, and one at the top of every attempt
# (`attempt_pr`), so an "is this head behind" answer is made against the base
# the head is about to be judged on -- a pass can be two attempts long, and a
# merge can land on master between them.
refresh_base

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
  --json number,createdAt,headRefOid,mergeStateStatus,isDraft,isCrossRepository,labels 2>/dev/null) || exit 0
# The filters are deliberately unchanged -- t_0735cf2c is an ordering bug, not a
# selection bug. `createdAt` and `headRefOid` ride along in the same call because
# the queue key below is derived from them.
# Fields are joined with 0x1f (unit separator), NOT a tab: tab is IFS
# *whitespace*, so `read` collapses an empty field and every later field shifts
# left -- an empty `createdAt` would silently turn the head SHA into the sort
# key (t_0735cf2c review, defect 1). 0x1f is not whitespace, so an empty field
# stays empty.
ELIGIBLE=$(printf '%s' "$CANDIDATES" | python3 -c '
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
for r in rows:
    print("\x1f".join([str(r.get("number")),
                       r.get("createdAt") or "",
                       r.get("headRefOid") or ""]))' 2>/dev/null) || exit 0
# A Windows python under MSYS writes CRLF; a trailing \r in the head SHA makes
# every commit read 404 and the queue would silently degrade to `createdAt`
# ordering (still comment-immune, but a push would no longer re-queue).
ELIGIBLE=${ELIGIBLE//$'\r'/}

# head_key <createdAt> <head sha>: when this head landed, which is the only
# ordering input a bot cannot move. Keying the queue on `updatedAt` inverted the
# incentive it exists for: GitHub bumps that field on ANY comment, including a
# bot review, so reviewing a PR pushed it to the BACK of the queue it had just
# earned its way to the front of (2026-12-09 22:30: approving #153, #158, #145
# and requesting changes on #127 demoted all four). A comment must not reorder
# the queue; a push must -- a new head is new work and goes behind older heads.
# A failed commit read falls back to `createdAt` (immutable, never comment-bumped)
# and never to `updatedAt`; an unreadable PR with no `createdAt` either gets the
# sentinel "~", which sorts last under the `LC_ALL=C` pin on the sort below, so
# it waits at the back instead of jumping the queue on a failed read.
head_key() {
  local created="$1" sha="$2" key=""
  if [ -n "$sha" ]; then
    # `tr -d '\r'`: a native gh on Windows writes CRLF, and a trailing \r fails
    # the shape check below, silently degrading the queue to `createdAt`.
    key=$(gh api "repos/$REPO/commits/$sha" --jq '.commit.committer.date' 2>/dev/null | tr -d '\r')
    case "$key" in
      [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T*Z) ;;
      *) key="" ;;
    esac
  fi
  printf '%s\n' "${key:-${created:-~}}"
}

# "<key>\t<pr>" per eligible PR, then one stable ascending sort: oldest head
# first, PR number breaking ties so two identical keys still order predictably.
# 0x1f is the field separator upstream, so it must not be IFS whitespace here.
KEYED=$(
  while IFS=$'\x1f' read -r NUM CREATED SHA; do
    [ -n "${NUM:-}" ] || continue
    printf '%s\t%s\n' "$(head_key "$CREATED" "$SHA")" "$NUM"
  done <<< "$ELIGIBLE"
)
ORDERED=""
# LC_ALL=C pins the collation: under en_US.UTF-8 `~` sorts FIRST, which would
# put an unreadable PR at the front of the queue. The property this ordering
# claims ("~" last) has to hold in the caller's shell too, not just in mine.
[ -n "$KEYED" ] && ORDERED=$(printf '%s' "$KEYED" | LC_ALL=C sort -s -k1,1 -k2,2n)
PICKS=$(printf '%s\n' "$ORDERED" | cut -f2)
# Logged so the next "why did the queue reorder" question is answered from
# sweep.log rather than inferred from whoever's PR moved.
if [ -n "$ORDERED" ]; then
  log "queue order: $(printf '%s' "$ORDERED" \
    | awk -F'\t' 'NF { printf "%sPR #%d key=%s", sep, $2, $1; sep = ", " }')"
fi

# How many times one pass may re-run the update -> gate -> merge sequence for
# the SAME PR when the base moves under a gate it just paid for.
#
# Why a bounded retry and not discard-and-re-pick (t_00d8fef7): `master`
# requires an up-to-date branch (strict), a gate takes 15-23 min on this host and
# master moves every ~20-30 min, so a head that was current when its gate
# started is routinely BEHIND when the gate ends. The old path logged
# `stale-green discarded`, ended the pass, and the next pass re-picked whatever
# was oldest -- usually a different PR -- so the head that had just paid for a
# full suite lost its turn and a nightly report PR needed a human to run
# `gh api update-branch` by hand. Retrying under the lock the pass already holds
# costs one more gate and keeps the measured green in play; the merge itself
# still re-reads the head, so a green from before an update is never merged.
MAX_ATTEMPTS="${LOCAL_CI_MAX_ATTEMPTS:-2}"
case "$MAX_ATTEMPTS" in
  ''|*[!0-9]*|0) MAX_ATTEMPTS=2 ;;
esac

# attempt_pr <pr> <attempt>: one locked run of update -> gate -> merge for one
# candidate. Returns
#   0 = the pass is over (merged, or the head is the author's to fix),
#   4 = this PR is not actionable in this pass (the caller tries the next one),
#   3 = the head was re-staled under a green we measured; the caller re-runs
#       this PR (bounded) while the pass still holds the lock,
#   other = infra error; the caller exits with it.
attempt_pr() {
  local PR="$1" attempt="$2"
  local VIEW SHA MSTATE STATE out rc NEW NEWSHA GOT GSTATE mrc forced=0
  local ANC_RC BEHIND_WHY
  VIEW=$(view_pr "$PR"); SHA=${VIEW%% *}; MSTATE=${VIEW#* }
  # Empty or malformed answer: do not guess a SHA.
  if [ -z "$SHA" ] || [ "$SHA" = "$VIEW" ]; then return 4; fi

  # A DIRTY head cannot merge however green it gets (merge_pr refuses it), so
  # gating it spends the pass and then throws the result away. Classify it BEFORE
  # the gate and before any base update, say why on the PR, and move on to the
  # next candidate: this is the classification t_63768a91 asked for, and it comes
  # before the BEHIND/forced arm because update-branch cannot clear a conflict.
  if [ "$MSTATE" = DIRTY ]; then
    log "PR #$PR head ${SHA:0:12} is DIRTY (conflicts with master); needs a rebase, not a gate"
    conflict_note "$PR" "$SHA"
    return 4
  fi

  refresh_base
  # Step 2: never gate a head that does not contain master -- its green dies the
  # moment anything merges. Update first, then gate the head GitHub made.
  # Ancestry decides; `mergeStateStatus` only answers when the object graph
  # cannot (t_96bf89e5: five heads cached as UNKNOWN while several commits
  # behind, which is the direction that deadlocks the queue, not the safe one).
  BEHIND_WHY=""
  behind_by_ancestry "$PR" "$SHA"; ANC_RC=$?
  if [ "$ANC_RC" = 0 ]; then
    BEHIND_WHY="ancestry: head does not contain origin/master"
  elif [ "$ANC_RC" = 2 ] && [ "$MSTATE" = BEHIND ]; then
    BEHIND_WHY="mergeStateStatus BEHIND (ancestry unavailable)"
  fi
  # A retry forces that update whenever the object graph will not vouch for the
  # head being current: the first attempt ended on a green that could not merge,
  # and the enum that produced the dead end is a cache, so it is not asked again.
  # refresh_base above is per attempt for the same reason -- between two attempts
  # a merge can land on master, and the retry must be judged against the base it
  # is about to land on, not the one the pass started with.
  if [ "$attempt" -gt 1 ] && [ "$ANC_RC" != 1 ]; then forced=1; fi
  if [ -n "$BEHIND_WHY" ] || [ "$forced" = 1 ]; then
    if [ "$forced" = 1 ]; then
      log "PR #$PR head ${SHA:0:12}: retry $attempt/$MAX_ATTEMPTS forces the base update (${BEHIND_WHY:-ancestry unavailable})"
    else
      log "PR #$PR head ${SHA:0:12} is BEHIND ($BEHIND_WHY); update-branch first"
    fi
    if ! gh pr update-branch "$PR" >/dev/null 2>&1; then
      log "PR #$PR update-branch failed; re-pick next pass"
      return 0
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
      return 0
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
      return 4 ;;
    # Two `error` runs on one SHA means re-gating loops: stop retrying and
    # leave the head for a human/agent (t_33fbea74).
    gate-error-loop)
      log "PR #$PR head ${SHA:0:12} gate-error-loop: 2 consecutive errors; not gating"
      return 4 ;;
  esac

  if [ "$STATE" = success ]; then
    log "PR #$PR head ${SHA:0:12} already green; merging"
    merge_pr "$PR" "$SHA"; mrc=$?
    case "$mrc" in
      0) return 0 ;;
      # GitHub refused a merge whose pre-checks passed, or the head is BEHIND at
      # merge time: that green can never merge where it stands. Re-update and
      # re-gate in this pass instead of logging "re-pick next pass" and
      # repeating the same refusal on every tick (t_00d8fef7). A head that moved
      # or conflicts is the author's, not the base's: end the pass (#91).
      1|5) log "PR #$PR head ${SHA:0:12}: green unusable (merge rc=$mrc); retrying under the base update"
           return 3 ;;
      # No review of record: re-gating would not change that, so drain to the
      # next candidate instead of letting an unreviewed green hold the pass.
      6) return 4 ;;
      *) return 0 ;;
    esac
  fi

  # POLICY rules 2/3 are preconditions of the gate, not a postscript to it: a
  # head nobody reviewed must not spend ~15 minutes of the host (t_fa41aa62).
  if ! review_verdict "$PR" "$SHA"; then
    log "review missing: PR #$PR at ${SHA:0:12}: $review_why; not gating"
    return 4
  fi

  # A head whose hosted run is red in a way the exception does not cover cannot
  # merge even if this gate goes green, so refuse it before spending ~15 minutes
  # of host time (t_cb33cb6e). The merge itself re-decides on the head it merges.
  if hosted_red_refusal "$PR" "$SHA"; then return 4; fi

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
    return 0
  fi
  # A red suite is a RESULT, not a crash: local-ci.sh has already recorded it as
  # a `local-ci` commit status on the head SHA and written the log. Exiting 1
  # made the cron wrapper report "Cron failed" for a normal red PR
  # (2026-12-02, PR #41), which #46 removed and this branch must not bring back.
  # The pass still ends here: a red head is not merged, and the next tick skips
  # it because the recorded status is `failure`.
  if [ "$rc" = 1 ]; then
    log "PR #$PR RED on ${SHA:0:12}; result recorded, not merging"
    return 0
  fi
  # rc=3 is "head moved during the run" -- a race with whoever pushed, not an
  # infra fault. The gate already wrote the truth on the head it ran; record the
  # race and end the pass, and the next tick will gate the new head. Propagating
  # 3 made the cron report "Script exited with code 3" for a normal race.
  if [ "$rc" = 3 ]; then
    log "PR #$PR head moved during the gate; re-pick next pass"
    return 0
  fi
  if [ "$rc" != 0 ]; then
    log "PR #$PR gate failed (rc=$rc); not merging"
    return "$rc"
  fi
  # Step 5: the green is only usable if the head did not move and is not BEHIND
  # now -- another actor's merge re-stales it while the gate runs. A head that
  # moved because its author pushed is a race with that author (#91: end the
  # pass), but a head that is still this SHA and BEHIND lost only its base, and
  # that is exactly the case a locked retry can still land (t_00d8fef7).
  VIEW=$(view_pr "$PR"); GOT=${VIEW%% *}; GSTATE=${VIEW#* }
  if [ "$GOT" != "$SHA" ]; then
    log "stale-green discarded $SHA"
    return 0
  fi
  if [ "$GSTATE" = BEHIND ]; then
    log "stale-green discarded $SHA"
    return 3
  fi
  merge_pr "$PR" "$SHA"; mrc=$?
  case "$mrc" in
    0) return 0 ;;
    1|5) log "PR #$PR head ${SHA:0:12}: green unusable (merge rc=$mrc); retrying under the base update"
         return 3 ;;
    # The head lost its review of record (or never had one): the next candidate
    # is this pass's business, not another re-gate of this head.
    6) return 4 ;;
    *) return 0 ;;
  esac
}

# Drive the pass: one candidate at a time, and a bounded number of locked
# attempts at that candidate when the base moves under a green we measured.
for PR in $PICKS; do
  ATTEMPT=1
  while [ "$ATTEMPT" -le "$MAX_ATTEMPTS" ]; do
    attempt_pr "$PR" "$ATTEMPT"; rc=$?
    case "$rc" in
      0) exit 0 ;;
      4) break ;;
      3)
        if [ "$ATTEMPT" -ge "$MAX_ATTEMPTS" ]; then
          log "PR #$PR: ${ATTEMPT} locked attempt(s) each ended on a head that could not merge; re-pick next pass"
          exit 0
        fi
        log "PR #$PR: attempt $ATTEMPT/$MAX_ATTEMPTS ended on a green that could not merge; updating and re-gating in this pass (lock held)"
        ATTEMPT=$((ATTEMPT + 1)) ;;
      *) exit "$rc" ;;
    esac
  done
done
  # Idle ticks are the common case (drafts only, or everything freshly gated).
  # Record it but keep it off the chat: a 10-minute cron announcing "nothing to do"
  # every tick trains everyone to ignore the channel.
  printf '%s %s
' "$(date -Is)" "local-ci: no actionable PR" >> "$SWEEP_LOG" 2>/dev/null || true
exit 0
