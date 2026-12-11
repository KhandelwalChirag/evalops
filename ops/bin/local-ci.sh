#!/usr/bin/env bash
# Local CI gate: run the required checks on a PR head and post a `local-ci`
# commit status. The fast, offline merge gate; the hosted `ci` workflow is the
# independent second opinion (see ops/POLICY.md rule 1).
#
# Usage: ops/bin/local-ci.sh <pr-number>
# Exit: 0 success, 1 failed, 2 usage/lock/infra, 3 head moved during the run.
#
# Single-flight contract (t_9a1c2d36): the lock directory is the mutual
# exclusion and `$LOCK/owner` carries a per-run identity plus a heartbeat. This
# run may remove the lock only while it is still that identity's owner, and the
# sweep may reclaim it only once the heartbeat has been quiet for
# LOCAL_CI_STALE_MINUTES. Both rules exist because on 2026-12-02 two full suites
# ran at once: one run's cleanup() removed a newer run's lock, and the sweep
# reclaimed a live lock whose pid was not visible in its own namespace.
#
# Knobs (env):
#   LOCAL_CI_ROOT               repo checkout (default /mnt/c/Users/hkhan/evalops)
#   LOCAL_CI_LOCK               lock directory (default /tmp/benchy-local-ci.lock)
#   LOCAL_CI_HEARTBEAT_SECONDS  owner heartbeat interval (default 60)
#   LOCAL_CI_GH                 gh binary (default: gh)
#   LOCAL_CI_LOCK_LIB           lock helpers (default: sibling local-ci-lock.sh)
#   LOCAL_CI_LOCK_OWNER         run id of a lock the caller already holds (sweep)
#   LOCAL_CI_PYTEST_TIMEOUT     bound on `pytest -q` in seconds (default 2700).
#                               124 (TERM stopped it) and 137 (the SIGKILL
#                               backstop had to) are a bound, not a red test:
#                               both are recorded as a `failure` status, never
#                               left `pending` (t_34f22cb3, t_ae7736eb).
set -uo pipefail
export PATH="$HOME/.local/bin:$PATH"

OWNER_REPO="KhandelwalChirag/evalops"
ROOT="${LOCAL_CI_ROOT:-/mnt/c/Users/hkhan/evalops}"
PR="${1:-}"
LOG_DIR="$ROOT/ops/reports/ci"
LOCK="${LOCAL_CI_LOCK:-/tmp/benchy-local-ci.lock}"
GH_BIN="${LOCAL_CI_GH:-gh}"
HEARTBEAT_SECONDS="${LOCAL_CI_HEARTBEAT_SECONDS:-60}"
PYTEST_TIMEOUT="${LOCAL_CI_PYTEST_TIMEOUT:-2700}"
# `timeout` sends TERM and then waits: a suite that ignores TERM, or cannot act
# on it (blocked in a C-level call), used to hold the bound open until the cron
# job's own kill an hour later -- the PR sat on `pending` all day (t_ae7736eb).
# -k SIGKILLs the tree 30 s after the bound so the pass always ends itself.
PYTEST_KILL_AFTER=30
# Tests never get the product's default port or the operator's live home
# (t_64ffb812). 127.0.0.1:8787 is the console a stranger opens after the launch
# post; a suite that binds it, or a gate that lets a test inherit it, puts
# whatever is serving there at the mercy of the tests. A distinct free port and
# a scratch home are pinned for the pytest step below and written to the log, so
# "no test used the product default" is a fact a run can be audited for.
DEFAULT_PRODUCT_PORT="${BENCHY_DEFAULT_PORT:-8787}"

SELF_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)
LOCK_LIB="${LOCAL_CI_LOCK_LIB:-$SELF_DIR/local-ci-lock.sh}"
# A copied script (e.g. /tmp/qa-local-ci.sh, used to gate a head without
# touching the checkout) has no sibling library: fall back to the repo copy.
[ -f "$LOCK_LIB" ] || LOCK_LIB="$ROOT/ops/bin/local-ci-lock.sh"
# shellcheck source=local-ci-lock.sh
. "$LOCK_LIB" 2>/dev/null || { echo "local-ci: cannot load lock helpers from $LOCK_LIB" >&2; exit 2; }

if [ -z "$PR" ]; then echo "usage: local-ci.sh <pr-number>" >&2; exit 2; fi
# The sweep owns the lock for its whole pass (gate + merge is one atomic step,
# t_b61b5219) and hands that identity down. Then this run must not acquire a
# second lock under the same path -- it would always fail -- and must not
# release the caller's lock on exit. It only checks that the identity it was
# given still owns the lock.
INHERITED_LOCK="${LOCAL_CI_LOCK_OWNER:-}"
if [ -n "$INHERITED_LOCK" ]; then
  LOCK_RUN="$INHERITED_LOCK"
  LC_SINCE="${LOCAL_CI_LOCK_SINCE:-$(lc_now)}"
  LC_HOST="${LOCAL_CI_LOCK_HOST:-$(hostname 2>/dev/null || echo unknown)}"
  if ! lc_owns "$LOCK" "$LOCK_RUN"; then
    echo "local-ci: inherited lock $LOCK is not owned by $LOCK_RUN" >&2
    exit 2
  fi
else
  if ! lc_acquire "$LOCK"; then
    echo "local-ci is already running (lock $LOCK)" >&2
    exit 2
  fi
  # Remember the identity: cleanup() may only release the lock this run acquired.
  LOCK_RUN="$LC_RUN"
fi

# One EXIT trap, installed before the first exit path after acquiring: a second
# `trap ... EXIT` would replace this one and leak the lock. It must come this
# early — a failing `gh pr view` exits 2, and with the trap installed later that
# path left the lock held with nothing to release it.
cleanup() {
  # Stop the heartbeat first: it must not rewrite the owner file of a lock this
  # run no longer owns (it also stops by itself once the parent pid is gone).
  if [ -n "${LOCK_BEAT_PID:-}" ]; then kill "$LOCK_BEAT_PID" 2>/dev/null || true; fi
  if [ -n "${WT:-}" ]; then
    git -C "$ROOT" worktree remove --force "$WT" >/dev/null 2>&1 || true
    rm -rf "$WT" 2>/dev/null || true
  fi
  # lc_release removes the lock only while $LOCK/owner still names this run. A
  # run whose lock was replaced (or stolen by a bad reclaim) must not delete the
  # new owner's lock — that is how two suites ended up running at once on
  # 2026-12-02. An inherited lock belongs to the sweep that is waiting on us:
  # releasing it here would let a second gate in before the sweep merges.
  if [ -z "${INHERITED_LOCK:-}" ] && [ -n "${LOCK_RUN:-}" ]; then
    lc_release "$LOCK" "$LOCK_RUN" || true
  fi
}
trap cleanup EXIT

# The inherited owner heartbeats the lock for the whole pass, including this
# run; a second heartbeat would only race it for the owner file.
if [ -z "$INHERITED_LOCK" ]; then
  lc_heartbeat_loop "$LOCK" "$LOCK_RUN" "$HEARTBEAT_SECONDS" "$$" "$LC_SINCE" "$LC_HOST" &
  LOCK_BEAT_PID=$!
fi

mkdir -p "$LOG_DIR"
cd "$ROOT" || exit 2

META=$("$GH_BIN" pr view "$PR" --json headRefOid,headRefName,baseRefName,isCrossRepository,url 2>/dev/null) || {
  echo "cannot read PR #$PR" >&2; exit 2;
}
SHA=$(printf '%s' "$META" | python3 -c 'import sys,json; print(json.load(sys.stdin)["headRefOid"])')
BRANCH=$(printf '%s' "$META" | python3 -c 'import sys,json; print(json.load(sys.stdin)["headRefName"])')
BASE=$(printf '%s' "$META" | python3 -c 'import sys,json; print(json.load(sys.stdin)["baseRefName"])')
CROSS=$(printf '%s' "$META" | python3 -c 'import sys,json; print(json.load(sys.stdin)["isCrossRepository"])')
URL=$(printf '%s' "$META" | python3 -c 'import sys,json; print(json.load(sys.stdin)["url"])')

if [ "$CROSS" = "True" ]; then
  echo "PR #$PR is from a fork; local CI cannot guarantee the head. Skipping." >&2
  exit 2
fi

LOG="$LOG_DIR/pr-${PR}-${SHA:0:12}.log"
WT="$ROOT/.worktrees/ci-pr-${PR}"
STATUS_API="repos/${OWNER_REPO}/statuses/${SHA}"

# The status that authorises a merge must say when a stage measured a tree other
# than the head's (run_suite's gate-checkout fallback) or ran nothing at all (the
# both-trees-absent skip). The log names every stage; this is the short form that
# rides the verdict, because the verdict is what a reader checks afterwards -- a
# green that was measured on a different tree has to be distinguishable from one
# that was measured on the head (t_63768a91, lead ask on #158).
GATE_RAN_FROM_CHECKOUT=""
GATE_RAN_COUNT=0
GATE_SKIPPED=""

gate_notes() {
  local parts=""
  if [ "$GATE_RAN_COUNT" = 1 ]; then
    parts="gate: $GATE_RAN_FROM_CHECKOUT ran from checkout"
  elif [ "$GATE_RAN_COUNT" -gt 1 ]; then
    parts="gate: $GATE_RAN_COUNT ran from checkout"
  fi
  if [ -n "$GATE_SKIPPED" ]; then
    parts="${parts:+$parts, }skipped: $GATE_SKIPPED"
  fi
  printf '%s' "${parts:+; $parts}"
}

# GitHub rejects a commit-status description over 140 characters outright and
# `post_status` swallows the failure, so an over-long description would leave the
# head on `pending` forever. Trim the tail instead of losing the verdict.
fit_description() {
  local d="$1"
  if [ "${#d}" -gt 140 ]; then d="${d:0:137}..."; fi
  printf '%s' "$d"
}

post_status() {
  local state="$1" desc="$2"
  desc=$(fit_description "$desc")
  "$GH_BIN" api -X POST "$STATUS_API" \
    -f state="$state" -f context="local-ci" \
    -f description="$desc" -f target_url="$URL" >/dev/null 2>&1 || true
}

# A terminate (cron/runner bound, `kill -TERM`) must not strand the PR on the
# `pending` posted below. Bash defers a trap while a foreground child runs, so
# the gates are launched in the background and reaped with `wait`, which a
# signal does interrupt. Resolve the status before exiting; the EXIT trap then
# releases the lock as for any other path.
#
# `error`, never `failure` (t_33fbea74): a killed run is not a measurement --
# the same principle as VERIFIER_UNSTABLE (AGENTS trust invariant 3). A
# `failure` here is indistinguishable from a red suite, so local-ci-sweep
# treated the head as measured and never gated it again; PR #91's head was
# pinned that way. `error` is "this run did not finish", which the sweep
# re-gates on the next pass (bounded: 2 consecutive errors -> gate-error-loop).
GATE_PID=""
interrupted() {
  if [ -n "${GATE_PID:-}" ]; then kill "$GATE_PID" 2>/dev/null || true; fi
  if [ -n "${SHA:-}" ]; then
    echo "interrupted by signal before the verdict" >>"$LOG"
    post_status error "local gates interrupted by signal (${SHA:0:12})"
    echo "INTERRUPTED PR #$PR $SHA"
  fi
  exit 143
}
trap interrupted TERM INT HUP

post_status pending "local gates running on ${SHA:0:12}"

# Fresh worktree, LF checkout. Never use core.autocrlf=true here: it breaks
# shell scripts (see t_b34d83f7).
git fetch -q origin "+refs/pull/${PR}/head:refs/remotes/origin/pr/${PR}" || {
  post_status error "cannot fetch PR head"
  echo "fetch failed" >&2; exit 2;
}
git -c core.autocrlf=false worktree add --detach "$WT" "origin/pr/${PR}" >/dev/null 2>&1 || {
  post_status error "cannot create worktree"
  echo "worktree failed" >&2; exit 2;
}

cd "$WT" || exit 2
export UV_CACHE_DIR="${UV_CACHE_DIR:-$ROOT/.uv-cache}"
export UV_PROJECT_ENVIRONMENT="$WT/.venv"

# Private scratch for the lead-sweep acceptance suite. Its cases must not see
# the caller's TMPDIR, and must never fall back to the real
# <state>/lead-sweep.lock that a live sweep may be holding. Inside $WT so the
# worktree cleanup removes it with everything else.
SWEEP_SELFTEST_DIR="$WT/.sweepselftest"
mkdir -p "$SWEEP_SELFTEST_DIR/tmp" "$SWEEP_SELFTEST_DIR/state" 2>/dev/null || true

# The port and home the suite runs against (t_64ffb812). The port is free and
# never the product default; the home is scratch inside the worktree, so a test
# that starts a server cannot write the operator's ~/.benchy. Both are chosen
# once per run and recorded in the log below.
TEST_HOME="$WT/.benchy-test-home"
TEST_PORT=$(python3 - "$DEFAULT_PRODUCT_PORT" <<'PY'
import socket, sys

default = int(sys.argv[1])


def free(port: int) -> bool:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


for candidate in range(default + 14, default + 63):  # 8801..8849 for 8787
    if candidate != default and free(candidate):
        print(candidate)
        break
else:  # no free port in the band: an ephemeral one is still not the default
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        print(sock.getsockname()[1])
PY
)
# A gate that cannot name a distinct test port must not run the suite at all:
# an empty BENCHY_PORT would silently hand the tests the product default, which
# is the failure this line exists to prevent (t_64ffb812).
case "$TEST_PORT" in
  ''|*[!0-9]*) echo "local-ci: cannot pick a test port (python3 missing?)" >&2; exit 2 ;;
esac
if [ "$TEST_PORT" = "$DEFAULT_PRODUCT_PORT" ]; then
  echo "local-ci: test port $TEST_PORT is the product default; refusing" >&2
  exit 2
fi

run_gate() {
  local name="$1"; shift
  echo "=== $name ===" >>"$LOG"
  # Background + wait, not a foreground call: a signal interrupts `wait`, so
  # interrupted() runs mid-suite instead of after a hung child finishes.
  "$@" >>"$LOG" 2>&1 &
  GATE_PID=$!
  wait "$GATE_PID"
  local rc=$?
  GATE_PID=""
  echo "=== $name exit=$rc ===" >>"$LOG"
  return $rc
}

# Gate-owned acceptance suites test this gate's own tooling, and the stages run
# them from the PR's worktree. That is a hazard the moment a stage is newer than
# the head under test: PR #106's head predates ops/bin/test-hosted-ci-gate, so
# `bash ops/bin/test-hosted-ci-gate` died with exit 127 two minutes in and the
# verdict read it as the PR's red. The same mistake one step earlier was
# `fireselftest`, which reddened every candidate on a helper the fake worktrees
# did not carry (t_3e220b56, t_63768a91).
#
# So a stage may only require a file from the PR's tree when its absence is
# safe. Absence is safe here: a head cut before the suite existed cannot have
# broken it, and this checkout still holds a copy that tests the gate's own
# wiring. Run that copy, and name the reason in the log *and* in the status that
# authorises the merge (gate_notes), so a green is never silently a different
# check than the stage claims.
#
# The one unsafe absence is a head that HAD the suite and dropped it. That is
# not an absence, it is a gate weakening -- the suite is what reds a PR for
# breaking the gate -- so it reds here, with the reason in the log.
run_suite() {  # run_suite <stage> <suite path relative to the repo> [env args...]
  local stage="$1" rel="$2" path
  shift 2
  if [ -f "$WT/$rel" ]; then
    path="$WT/$rel"
  elif git -C "$WT" log -1 --format=%H -- "$rel" 2>/dev/null | grep -q .; then
    echo "=== $stage ===" >>"$LOG"
    echo "$rel is missing from this head but in its history: a head may not delete a gate suite" >>"$LOG"
    echo "=== $stage exit=1 ===" >>"$LOG"
    return 1
  elif [ -f "$ROOT/$rel" ]; then
    path="$ROOT/$rel"
    GATE_RAN_FROM_CHECKOUT="$stage"
    GATE_RAN_COUNT=$((GATE_RAN_COUNT + 1))
    echo "=== $stage: $rel is absent on this head (cut before it existed); running the gate's own copy ===" >>"$LOG"
  else
    # Nothing to run anywhere. That is this checkout's problem, not the PR's:
    # skip with the reason instead of a 127 the verdict would blame on the head.
    GATE_SKIPPED="${GATE_SKIPPED:+$GATE_SKIPPED,}$stage"
    echo "=== $stage skipped: $rel is absent on this head and in the gate checkout ($ROOT) ===" >>"$LOG"
    return 0
  fi
  run_gate "$stage" env "$@" bash "$path"
}

FAILED=""
TIMED_OUT=""
{
  echo "PR #$PR  $URL"
  echo "head $SHA  base $BASE  branch $BRANCH"
  echo "started $(date -Is)"
  # The audit line for t_64ffb812: what the suite was allowed to use, and the
  # product default it was not. A run whose tests bound 8787 cannot hide it here.
  echo "test env: BENCHY_PORT=$TEST_PORT (product default $DEFAULT_PRODUCT_PORT is reserved for the live console) BENCHY_HOME=$TEST_HOME"
} >"$LOG"

if ! run_gate "venv" uv venv --python 3.12; then
  FAILED="venv"
# Install the `e2e` extra too: with ".[dev]" alone the browser arm skipped as a
# single `importorskip` entry, so a green local-ci said nothing about it
# (t_d190e2d2). Playwright's browser and driver are host state (`playwright
# install --with-deps chromium`, libatomic1 -- see docs/LAUNCH-TEST-GATE.md
# section 4), so the gate never downloads them itself: a host without the stack
# records the named skip in this log, which is a recorded gap, never a pass. The
# hosted `browser-e2e` job remains the independent proof.
elif ! run_gate "install" uv pip install -e ".[dev,e2e]"; then
  FAILED="install"
elif ! run_suite "lockselftest" ops/bin/test-local-ci-sweep \
    -u LOCAL_CI_LOCK -u LOCAL_CI_LOCK_OWNER \
    -u LOCAL_CI_LOCK_SINCE -u LOCAL_CI_LOCK_HOST -u LOCAL_CI_ROOT \
    -u LOCAL_CI_SWEEP_LOG -u LOCAL_CI_MAX_ATTEMPTS \
    -u LOCAL_CI_SKIP_STATE -u LOCAL_CI_SKIP_MARKER \
    -u LOCAL_CI_SKIP_ALARM; then
  # The lock/sweep suite asserts the lock-identity and bound rules this gate
  # itself depends on, so a regression has to cost the PR its green, not wait
  # for an operator to run it by hand (t_d33e630c). It runs the worktree's own
  # copies (resolved from the test file's dir) and takes ~35 s, so it comes
  # before the 12-minute suite. The env scrub matters: the sweep hands its pass
  # identity to this gate as LOCAL_CI_LOCK_OWNER/..., and the suite's nested
  # local-ci runs would inherit it, skip their own acquire and fail 28 cases.
  # Its cases use mktemp with a private LOCAL_CI_LOCK/LOCAL_CI_ROOT, so the
  # real lock and sweep.log stay untouched.
  FAILED="lockselftest"
elif ! run_suite "hostedselftest" ops/bin/test-hosted-ci-gate \
    -u HCG_GH -u HCG_REPO -u HCG_EXCEPTIONS -u HCG_NIGHTLY; then
  # ops/bin/test-hosted-ci-gate is the acceptance suite for POLICY rule 1's
  # hosted half (t_cb33cb6e). merge_pr used to gate on `local-ci` alone while
  # the policy required the hosted `ci` workflow too, and nothing tested that
  # the two agreed: a PR could delete the hosted check and still go green. It
  # stubs `gh`, never touches the network, and runs in ~1 s, so it comes right
  # after the lock suite and before the 12-minute one.
  FAILED="hostedselftest"
elif ! run_suite "landingselftest" ops/bin/test-landing-pass \
    -u LANDING_ROOT -u LANDING_LOCK -u LANDING_GATE \
    -u LANDING_GH -u LANDING_HOSTED_LIB -u LANDING_PENDING_STALE_MIN \
    -u LOCAL_CI_PENDING_STALE_MINUTES; then
  # ops/bin/test-landing-pass is the acceptance suite for the local-ci status
  # rule of the sanctioned landing order (t_94e77611): a `pending` left by an
  # abandoned run must be re-gated under the lock, not read as "a suite is
  # running" forever. Treating any pending as live declined that PR silently
  # with exit 0, i.e. the same no-op class this gate exists to keep out of the
  # merge path. It stubs gh/hosted/gate, needs no network, and takes ~2 s.
  FAILED="landingselftest"
elif ! run_suite "sweepselftest" ops/bin/test-lead-sweep \
    -u LEAD_SWEEP_STATE -u LEAD_SWEEP_HOLD -u LEAD_SWEEP_REPO -u LEAD_SWEEP_PROFILE \
    -u LEAD_SWEEP_PROMPT -u LEAD_SWEEP_HERMES -u LEAD_SWEEP_STALE_MINUTES \
    TMPDIR="$SWEEP_SELFTEST_DIR/tmp" LEAD_SWEEP_STATE="$SWEEP_SELFTEST_DIR/state"; then
  # ops/bin/test-lead-sweep is the acceptance suite for the lead review sweep:
  # it pins that ops/prompts/lead-review.md does not run this gate (the
  # regression that had the 2-hourly lead cron killed twice by its own timeout)
  # and that lead-sweep --plan/--merge keep their contracts. Nothing invoked it,
  # so a PR could break either and still go green (t_59e508a6). ~15 s, no
  # network, no gh (the suite stubs it on PATH), no Docker. A suite that runs
  # and fails is a red gate, never a skip -- a skipped check is the bug; only a
  # suite absent from the head AND from this checkout skips, because then no
  # measurement exists to blame on the PR (run_suite, t_63768a91). The env
  # scrub keeps a caller's LEAD_SWEEP_* out of the suite, and the private
  # TMPDIR/state keep it off the real <state>/lead-sweep.lock a live sweep holds.
  FAILED="sweepselftest"
elif ! run_suite "watchdogselftest" ops/bin/test-watchdog-worktrees \
    -u WATCHDOG_KANBAN_DB; then
  # ops/bin/test-watchdog-worktrees is the acceptance suite for the watchdog's
  # orphan-worktree sweep (t_0bb4615b). That sweep runs from cron every ~10
  # minutes against the LIVE board: a regression there moves real worktrees, not
  # a fixture, so it is the worst place to find one. Nothing invoked the suite,
  # so a PR could delete worktree_sweep -- or make it move a live worktree --
  # and still go green (t_14614c93, same hole as t_d33e630c/t_59e508a6). It runs
  # the worktree's own copy, needs no network, no repo and no live board (every
  # case is a mktemp scratch root with a fake kanban.db), and takes seconds, so
  # it comes before the 12-minute pytest gate: a red here must not cost that
  # suite. A suite that runs and fails is a red gate, never a skip; only one
  # absent from the head and from this checkout skips, naming that reason
  # (run_suite, t_63768a91). Each case scrubs
  # HERMES_KANBAN_DB/WATCHDOG_ROOT and sets its own WATCHDOG_KANBAN_DB; the -u
  # is belt-and-braces against an inherited one. A green here is one case fewer
  # than on git-bash: case (k) needs a native Windows pid and skips by design on
  # the WSL gate host.
  FAILED="watchdogselftest"
elif ! run_suite "watchdogvenvselftest" ops/bin/test-watchdog-venv \
    -u BENCHY_SERVICE_ROOT -u BENCHY_SERVICE_DIR -u BENCHY_SHARED_CHECKOUT \
    -u BENCHY_UP_LOG -u WATCHDOG_KANBAN_DB; then
  # ops/bin/test-watchdog-venv is the acceptance suite for the watchdog's
  # shared-.venv probe AND for its API service-root/restart path (t_9c0f2582).
  # Nothing invoked it: a PR could delete `api_check`, the resolver or
  # `venv_probe` and still go green: the same unpinned-suite hole t_d33e630c /
  # t_59e508a6 / t_14614c93 / t_7fa29503 closed for the other suites. Every
  # case is a mktemp scratch root with a stub interpreter and a stub `benchy`,
  # so it needs no network, no repo and no live API/WSL, and it takes seconds
  # -- it belongs with the other self-tests, before the 12-minute pytest gate.
  # The env scrub matters: a live caller's BENCHY_SERVICE_ROOT/DIR would point
  # the prose cases at the real service checkout, and WATCHDOG_KANBAN_DB at the
  # live board. A suite that runs and fails is a red gate, never a skip; only
  # one absent from the head and from this checkout skips (run_suite,
  # t_63768a91).
  FAILED="watchdogvenvselftest"
elif ! run_suite "guardselftest" ops/bin/test-shared-checkout-guard \
    -u BENCHY_SHARED_CHECKOUT -u BENCHY_ALLOW_SHARED_COMMIT; then
  # ops/bin/test-shared-checkout-guard is the acceptance suite for the
  # shared-checkout commit guard (ops/git-hooks/pre-commit plus its
  # pre-merge-commit/pre-rebase installs). Nothing invoked it, so a hook edit
  # could regress silently and agents would start committing into
  # C:/Users/hkhan/evalops again (t_55713fc8). It throws away its own repos,
  # takes seconds and needs no network. The env scrub matters: the suite must
  # measure the real block, not an inherited BENCHY_ALLOW_SHARED_COMMIT=1 that
  # would turn its "blocked" cases red for the wrong reason.
  FAILED="guardselftest"
elif ! run_suite "fireselftest" ops/bin/test-cron-fire-guard \
    -u CRON_GUARD_HERMES_HOME -u CRON_GUARD_DEFAULT_CAP \
    -u CRON_GUARD_CAPS -u CRON_GUARD_QA_JOBS -u CRON_GUARD_OPS_ROOT -u CRON_GUARD_STATE; then
  # ops/bin/test-cron-fire-guard is the acceptance suite for the cron wall-clock
  # cap (t_7fa29503: a qa-nightly fire spent 6.9 h in one model call because the
  # cron guard is an INACTIVITY limit that the agent's own stream heartbeat keeps
  # resetting). Like the worktree sweep, the guard runs unattended against LIVE
  # ledgers: a regression would either fail to stop a runaway fire or cancel a
  # healthy one. Every case is a mktemp Hermes home and a mktemp ops root, so it
  # needs no network, no repo and no live cron state, and it takes seconds --
  # it goes before the 12-minute pytest gate. A suite that runs and fails is a
  # red gate, never a skip; only one absent from the head and from this
  # checkout skips, naming that reason (run_suite, t_63768a91).
  FAILED="fireselftest"
elif ! run_suite "hostselftest" ops/bin/test-watchdog-host \
    -u HOSTAVAIL_OPS_ROOT -u HOSTAVAIL_WEVTUTIL \
    -u HOSTAVAIL_MIN_GAP -u HOSTAVAIL_MAX_EVENTS -u WATCHDOG_HOSTAVAIL \
    -u HOSTAVAIL_MIN_SCHED_GAP -u HOSTAVAIL_HERMES_HOME -u HOSTAVAIL_LOOKBACK_DAYS \
    -u HOSTAVAIL_NOW -u WATCHDOG_SCHED_STATE \
    -u WATCHDOG_HERMES_HOME -u WATCHDOG_DELIVERY_STALE_MIN; then
  # ops/bin/test-watchdog-host is the acceptance suite for the host-availability
  # and delivery-queue hooks (t_4d1721bc: an 18 h sleep took three briefs, every
  # lead-sweep tick and one qa-nightly, and nothing said so). Both hooks edit
  # things outside the repo - one writes a section into the day's report, the
  # other reads every profile's cron store - and both run from cron unattended,
  # so a regression writes to the record of record or reports a healthy queue as
  # stuck. Every case is a mktemp repo, a mktemp Hermes home and a stub event
  # log: no network, no live event log, no live report, and it takes seconds, so
  # it comes before the 12-minute pytest gate. A suite that runs and fails is a
  # red gate, never a skip; only one absent from the head and from this checkout
  # skips, naming that reason (run_suite, t_63768a91). The env scrub keeps a
  # caller's own HOSTAVAIL_*/WATCHDOG_*
  # out of the suite, which sets every one of them per case.
  FAILED="hostselftest"
elif ! run_suite "crontreeselftest" ops/bin/test-cron-tree \
    -u CRON_TREE_ROOT -u CRON_TREE_REMOTE -u CRON_TREE_STATE -u CRON_TREE_DEPTH; then
  # ops/bin/test-cron-tree is the acceptance suite for the pinned cron tree
  # (t_6941e56d): the cron executes the entrypoint from a tree refreshed to
  # origin/master, and a dirty human checkout is never in the execution path.
  # The regression it pins was measured, not imagined — the wrapper exec'd the
  # human checkout 95 commits behind master, so #199's merge was correct on
  # master and absent from the process that runs, and the false "shared .venv is
  # broken" alarm kept firing. Nothing invoked any test of that path before this
  # suite existed, so a PR could break the refresh and still go green. Every case
  # is a mktemp bare origin plus clones: no network, no real repo, no live cron
  # state, seconds to run, so it comes before the 12-minute pytest gate. The env
  # scrub keeps a caller's CRON_TREE_* out of the suite, which sets them per case.
  # run_suite (t_63768a91) is the right arm: a head cut before this suite existed
  # runs the gate checkout's copy, and a head that deletes an existing suite is a
  # red rather than a silent gap. First gate of this very PR died on a fixture
  # 127, which is why the six sweep fixtures stub this suite too.
  FAILED="crontreeselftest"
elif ! run_suite "eveningselftest" ops/bin/test-evening-section; then
  # ops/bin/test-evening-section is the acceptance suite for the evening-section
  # owner (t_b04e16d6). `chief-evening` now fires at 18:00 and 21:00 with
  # catch_up:true, and before this script its step 5 APPENDED "## Evening sync",
  # so the second run would have left the day with two contradictory evenings.
  # The suite pins the replacement contract the prompt depends on: one section
  # per day, the rest of the report byte-identical, the machine-owned
  # `## Host availability` block untouched, and the report never created. Every
  # case is a mktemp scratch report, so it needs no network, no repo and no live
  # report, and it takes seconds - it comes after hostselftest and before the
  # 12-minute pytest gate. A suite that runs and fails is a red gate, never a
  # skip; only one absent from the head and from this checkout skips, naming
  # that reason (run_suite, t_63768a91).
  FAILED="eveningselftest"
else
  # The gate host must be able to build the harness image, so a missing Docker
  # daemon is a failure here, not a skip (t_0d2a5ec1). `env` scopes the flag to
  # this gate's process tree (timeout -> uv -> pytest), so the security gate
  # below, and a bare `pytest` in the checkout, keep skip-not-fail. The gate
  # still runs inside run_gate under the bound: exit 124 keeps its failure
  # verdict and the TERM trap still interrupts `wait` (t_48169610). -k 30 is the
  # SIGKILL backstop, so a suite that ignores TERM cannot outlive the bound.
  if run_gate "pytest" env BENCHY_REQUIRE_DOCKER=1 \
      BENCHY_PORT="$TEST_PORT" BENCHY_HOME="$TEST_HOME" \
      timeout -k "$PYTEST_KILL_AFTER" "$PYTEST_TIMEOUT" uv run pytest -q; then
    if ! run_gate "security" uv run python scripts/security_audit.py; then
      FAILED="security"
    fi
  else
    rc=$?
    FAILED="pytest"
    # 124 is `timeout` stopping a hung suite, 137 is the -k backstop having to
    # SIGKILL it: both are a bound, not a red test. Record the bound as a
    # failure verdict so the head never sits on `pending`. 137 needs the note:
    # `timeout` is the process-group leader it kills, so the backstop ends
    # `timeout` itself and the shell reports SIGKILL (t_ae7736eb).
    case "$rc" in
      124) TIMED_OUT="$PYTEST_TIMEOUT" ;;
      137) TIMED_OUT="$PYTEST_TIMEOUT"; SIGKILLED=1 ;;
    esac
  fi
fi
if [ -n "$TIMED_OUT" ]; then
  echo "gates timed out after ${TIMED_OUT}s in $FAILED" >>"$LOG"
  [ "${SIGKILLED:-}" = 1 ] && \
    echo "the suite ignored TERM; SIGKILL backstop ${PYTEST_KILL_AFTER}s later" >>"$LOG"
fi

echo "finished $(date -Is)" >>"$LOG"

# $SHA was read before the ~12-minute run. If the PR head moved (a push, a
# rebase, a merge of master), the result belongs to a head nobody can merge on,
# while the new head would carry no status at all. Re-read the head *before any
# verdict* and void the run instead: an `error` on the old head, nothing on the
# new one. A failed re-read must not fail an otherwise good run, so an empty
# answer falls through to the normal verdict.
NEW_META=$("$GH_BIN" pr view "$PR" --json headRefOid 2>/dev/null) || true
NEW_SHA=$(printf '%s' "$NEW_META" | python3 -c 'import sys,json; print(json.load(sys.stdin)["headRefOid"])' 2>/dev/null) || true
if [ -n "$NEW_SHA" ] && [ "$NEW_SHA" != "$SHA" ]; then
  MOVED="head moved during run (${SHA:0:12} -> ${NEW_SHA:0:12}); re-run the gate"
  echo "$MOVED" >>"$LOG"
  post_status error "$MOVED"
  echo "STALE PR #$PR $SHA -> $NEW_SHA"
  exit 3
fi

if [ -n "$TIMED_OUT" ]; then
  # The suite hit its bound. Post a real verdict (a failure) so the head does
  # not keep `pending` for the rest of the day; the log names the bound.
  post_status failure "gates timed out after ${TIMED_OUT}s (${SHA:0:12})"
  TAIL=$(tail -n 30 "$LOG" 2>/dev/null | sed 's/`/\\`/g')
  "$GH_BIN" pr comment "$PR" --body "## [bot:local-ci] red — timed out

\`${SHA:0:12}\` hit the **${TIMED_OUT}s** bound in **$FAILED**; the suite was stopped.
Full log: \`${LOG#/mnt/c/Users/hkhan/evalops/}\`

\`\`\`text
$TAIL
\`\`\`" >/dev/null 2>&1 || true
  echo "TIMEOUT PR #$PR $SHA after ${TIMED_OUT}s in $FAILED"
  exit 1
elif [ -z "$FAILED" ]; then
  post_status success "local gates: suites + pytest + security passed (${SHA:0:12})$(gate_notes)"
  "$GH_BIN" pr comment "$PR" --body "## [bot:local-ci] green

\`local-ci\` passed on \`${SHA:0:12}\`: suite self-tests (lock, sweep, guard) + full \`pytest -q\` + \`scripts/security_audit.py\`.
Log: \`${LOG#/mnt/c/Users/hkhan/evalops/}\`" >/dev/null 2>&1 || true
  echo "GREEN PR #$PR $SHA"
  exit 0
else
  post_status failure "local gates failed: $FAILED (${SHA:0:12})$(gate_notes)"
  TAIL=$(tail -n 30 "$LOG" 2>/dev/null | sed 's/`/\\`/g')
  "$GH_BIN" pr comment "$PR" --body "## [bot:local-ci] red — $FAILED

\`${SHA:0:12}\` failed at **$FAILED**. Full log: \`${LOG#/mnt/c/Users/hkhan/evalops/}\`

\`\`\`text
$TAIL
\`\`\`" >/dev/null 2>&1 || true
  echo "RED PR #$PR $SHA at $FAILED"
  exit 1
fi
