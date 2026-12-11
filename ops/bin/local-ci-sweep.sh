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
#   2. read the `local-ci` verdict on its head *before* touching the branch. A
#      green is decided here: merge it when the head is up to date, carry it
#      onto a base-only update when only the base moved and the rule allows it,
#      re-gate it otherwise (t_3df12f39);
#   3. otherwise, if its head is BEHIND, `gh pr update-branch` and gate the NEW
#      head -- never gate a head that is already BEHIND;
#   4. gate that head while this pass holds the lock;
#   5. on green, merge immediately and end the pass: a second gate in the same
#      pass would be staled by the first green's own merge;
#   6. if the base moved between gate start and green, the green goes through
#      the same rule as step 2 (`stale-green discarded <sha> (rule ...)`), not
#      an automatic discard. A green is never reported as "waiting on CI" --
#      that is what hid the deadlock.
#
# The rule (LOCAL_CI_STALE_RULE, t_3df12f39). "stale-green" originally meant a
# head that moved mid-gate (PR #91). It was also firing for a green whose head
# never moved and whose *base* moved, and discarding that is what capped the
# queue at one merge per full pass: every merge re-stales every other green, and
# with 20 open PRs (17 of them never gated at all) the drain rate was the pass
# time, not the review rate. A `local-ci` green is a measurement of one commit;
# when only the base moved the measurement still covers the PR's own diff:
#   scoped (default) -- carry the green onto the base-only update only when the
#        PR's own diff is prose: `docs/**`, root `*.md`, `ops/*.md`,
#        `ops/reports/**`, `ops/marketing/**`. Everything else -- verifier,
#        tests, product code, the gates themselves, prompts -- is re-gated. A
#        docs PR has not become unsafe because a POLICY file merged; a verifier
#        PR has.
#   batch  -- carry it for any diff. Only defensible while the whole queue is
#        prose, and it trusts GitHub's mergeability check alone.
#   strict -- discard every green whose base moved (the pre-t_3df12f39 rule).
# A carry is never a blind re-post. The branch is updated first, and the new
# head must be the gated head plus exactly that base merge (the new commit lists
# the gated SHA as a parent) or nothing is carried; the carried status names the
# SHA that was measured; and POLICY rule 1 still has to be satisfied on the head
# that is merged, so a hosted `ci` run is required for the new head too. A head
# that moved is refused under every rule: there is no green for a head nobody
# measured.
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
#   LOCAL_CI_STALE_RULE              what a green on a moved base is worth:
#                                    scoped (default) | batch | strict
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
GATE="${LOCAL_CI_GATE:-$ROOT/ops/bin/local-ci.sh}"
# Fail closed: an unknown value behaves like the strictest rule, never like a
# permissive one, and says so once in the sweep log rather than silently.
STALE_RULE="${LOCAL_CI_STALE_RULE:-scoped}"
case "$STALE_RULE" in
  scoped|batch|strict) ;;
  *) STALE_RULE=strict ;;
esac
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

# path_class <pr>: `docs-ops` when every file the PR changes is prose, else
# `strict`. The allowlist is deliberately a list of what is PROVEN safe to carry
# a measurement across a base move, not a list of what is dangerous: docs/**,
# root-level *.md, ops/*.md, ops/reports/**, ops/marketing/**. Anything else --
# evalops/ (verifier, gold, exclusions), benchy/ (gateway, auth, cost, sandbox),
# tests/, scripts/, ops/bin/ (these gates), ops/git-hooks/, ops/prompts/,
# .github/ -- is trust-sensitive and re-gated.
#
# Fail closed on anything unprovable: a failed or empty read, or a file list at
# the API's 100-file page cap (a sample is not the diff), is `strict`.
DOCS_OPS_RE='^(docs/|ops/(reports|marketing)/|ops/[^/]+\.md$|[^/]+\.md$)'
path_class() {
  local pr="$1" files n
  files=$(gh pr view "$pr" --json files --jq '.files[].path' 2>/dev/null) || { echo strict; return 0; }
  n=$(printf '%s\n' "$files" | grep -c .)
  if [ "$n" -eq 0 ] || [ "$n" -gt 99 ]; then echo strict; return 0; fi
  if printf '%s\n' "$files" | grep -qvE "$DOCS_OPS_RE"; then
    echo strict
  else
    echo docs-ops
  fi
}

# merge_rule <pr>: what a green measured on a head whose BASE moved is worth.
# Prints "<allow|refuse> <label>"; the label is what the sweep log records per
# merge, so a merge on a carried green is never indistinguishable from one on a
# green measured against the current base.
merge_rule() {
  local pr="$1" cls
  case "$STALE_RULE" in
    strict) printf 'refuse strict\n'; return 0 ;;
    batch)  printf 'allow batch-base-only\n'; return 0 ;;
  esac
  cls=$(path_class "$pr")
  if [ "$cls" = docs-ops ]; then
    printf 'allow %s\n' "scoped:docs-ops"
  else
    printf 'refuse %s\n' "scoped:strict"
  fi
}

# carry_green <pr> <gated-sha> <label>: update the branch and carry the measured
# green onto the head GitHub creates, but only after proving that head is the
# gated head plus exactly that one base merge. Returns 0 with CARRY_SHA set to
# the new head (a global, not stdout: `log` tees to stdout and would poison a
# `$( )` caller), 1 on refusal, with the reason in the sweep log.
#
# The proof is the new commit's parent list: `gh pr update-branch` merges the
# base into the PR branch, so the merge commit names the gated head as a parent
# (verified on a real update, PR #134 -> b303f11: parents = [caa6e70, 2f30b01]).
# A force-push or a new commit on the branch does not contain that parent, and
# the measurement no longer covers the head -- so it is not carried.
#
# The status is posted with the measured SHA in its description: a reader of the
# new head's checks sees where the green came from. It does not replace POLICY
# rule 1 -- merge_pr still requires a green hosted `ci` run for the new head,
# which GitHub starts on its own for the updated branch.
carry_green() {
  local pr="$1" old="$2" label="$3" view new nstate parents
  CARRY_SHA=""
  if ! gh pr update-branch "$pr" >/dev/null 2>&1; then
    log "PR #$pr ${old:0:12}: update-branch failed; green not carried (rule $label)"
    return 1
  fi
  # update-branch is queued server-side; wait for the head it creates instead of
  # reading the old one again.
  new=""
  for _ in $(seq 1 30); do
    view=$(view_pr "$pr"); new=${view%% *}
    [ -n "$new" ] && [ "$new" != "$old" ] && break
    new=""; sleep 1
  done
  if [ -z "$new" ]; then
    log "PR #$pr ${old:0:12}: update-branch produced no new head; green not carried (rule $label)"
    return 1
  fi
  nstate=${view#* }
  case "$nstate" in
    DIRTY|CONFLICTING)
      log "PR #$pr ${new:0:12}: base-only update is $nstate; green not carried (rule $label: a conflict is not a pass)"
      return 1 ;;
  esac
  parents=$(gh api "repos/$REPO/commits/$new" --jq '.parents|map(.sha)|join(" ")' 2>/dev/null) || parents=""
  case " $parents " in
    *" $old "*) ;;
    *) log "PR #$pr ${new:0:12}: new head is not ${old:0:12} plus the base merge; green not carried (rule $label)"
       return 1 ;;
  esac
  if ! gh api -X POST "repos/$REPO/statuses/$new" \
      -f state=success -f context=local-ci \
      -f description="carried green from ${old:0:12}; diff unchanged, base moved (rule $label)" \
      -f target_url="https://github.com/$REPO/pull/$pr" >/dev/null 2>&1; then
    log "PR #$pr ${new:0:12}: could not record the carried green; not merging (rule $label)"
    return 1
  fi
  log "PR #$pr ${new:0:12}: carried the green measured on ${old:0:12} (rule $label)"
  CARRY_SHA="$new"
  return 0
}

# merge_pr <pr> <gated-sha>: merge only a green that is green on **both** gates
# and for which the head/base race is settled by the rule.
#
# Returns 0 when the pass is done with this PR (merged, or nothing safe to do
# now) and 1 only when the rule refused a green whose base moved and the caller
# can re-gate the current head in this same pass. --match-head-commit closes the
# last microsecond of the head race; hosted_authorises closes the one that
# mattered (t_cb33cb6e: PR #95 merged on `local-ci` alone while its hosted
# `docker` job was red, which ops/POLICY.md rule 1 has forbidden since
# t_6764707c).
merge_pr() {
  local pr="$1" sha="$2" view got gstate decision verdict label
  label=strict
  view=$(view_pr "$pr"); got=${view%% *}; gstate=${view#* }
  # A head that moved has no measurement at all: this is the race #91 built the
  # discard for, and no rule relaxes it.
  if [ "$got" != "$sha" ]; then
    log "stale-green discarded $sha (rule strict: head moved to ${got:0:12})"
    return 0
  fi
  case "$gstate" in
    DIRTY|CONFLICTING)
      log "stale-green discarded $sha (rule strict: merge state $gstate)"
      return 0 ;;
    BEHIND)
      decision=$(merge_rule "$pr"); verdict=${decision%% *}; label=${decision#* }
      if [ "$verdict" = refuse ]; then
        log "stale-green discarded $sha (rule $label: base moved, the diff is not prose)"
        # `strict` is option A: discard and end the pass (the next one updates
        # and re-gates). The scoped refusal re-gates now, because the head is
        # still the reviewed one and only the base has to catch up.
        [ "$label" = strict ] && return 0
        return 1
      fi
      if ! carry_green "$pr" "$sha" "$label"; then
        log "stale-green discarded $sha (rule $label: carry refused)"
        return 0
      fi
      sha=$CARRY_SHA ;;
  esac
  if ! hosted_authorises "$pr" "$sha"; then return 0; fi
  if gh pr merge "$pr" --squash --delete-branch --match-head-commit "$sha" >/dev/null 2>&1; then
    log "merged PR #$pr at ${sha:0:12} (rule $label) -- authorised by $HOSTED_WHY"
  else
    log "merge failed for PR #$pr at ${sha:0:12} (rule $label); re-pick next pass"
  fi
  return 0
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

  # A green is a result measured on THIS head, so it is decided before the
  # branch is touched (t_3df12f39). Updating first -- which is what this loop
  # used to do -- threw the measurement away and paid the whole ~15-minute suite
  # again, so every merge re-staled every other green and the queue could not
  # drain faster than one PR per pass.
  if [ "$STATE" = success ]; then
    log "PR #$PR head ${SHA:0:12} already green ($MSTATE); deciding the merge"
    if merge_pr "$PR" "$SHA"; then exit 0; fi
    # The rule refused a base-only carry: the green stops covering the head once
    # the base catches up, so the suite has to run again on the updated head.
    log "PR #$PR green on ${SHA:0:12} refused for a base move; re-gating the current head"
    STATE=none
  fi

  # Step 3: never gate a BEHIND head -- its green dies the moment anything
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
  # Step 6: the green is only usable if the head did not move. The base moving
  # while the suite ran is not a discard (t_3df12f39): merge_pr applies the rule,
  # carrying this measurement onto the base-only update when the diff is prose
  # and refusing (re-gate next pass) when it is not.
  VIEW=$(view_pr "$PR"); GOT=${VIEW%% *}
  if [ "$GOT" != "$SHA" ]; then
    log "stale-green discarded $SHA (rule strict: head moved during the gate to ${GOT:0:12})"
    exit 0
  fi
  if ! merge_pr "$PR" "$SHA"; then
    log "PR #$PR green on ${SHA:0:12} refused for a base move; re-gated next pass"
  fi
  exit 0
done
  # Idle ticks are the common case (drafts only, or everything freshly gated).
  # Record it but keep it off the chat: a 10-minute cron announcing "nothing to do"
  # every tick trains everyone to ignore the channel.
  printf '%s %s
' "$(date -Is)" "local-ci: no actionable PR" >> "$SWEEP_LOG" 2>/dev/null || true
exit 0
