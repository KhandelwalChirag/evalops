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
#                               A step killed by any OTHER signal (143 SIGTERM,
#                               139 SEGV, 130 INT, ...) is not a bound either
#                               and not a red test: it is recorded as `error`
#                               with the signal and the elapsed time, because a
#                               murdered run must stay re-gateable
#                               (t_5974efed; PR #115/7801bd0b, 2026-12-10).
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

post_status() {
  local state="$1" desc="$2"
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
  local t0 t1 rc
  # /proc/uptime is monotonic; `date` is not. This host steps CLOCK_REALTIME
  # every ~30 s (systemd-resolved logs "Clock change detected" in pairs), so a
  # wall-clock elapsed can be short or negative -- an elapsed bound read off it
  # is a coin flip (t_53b11509).
  t0=$(cut -d' ' -f1 /proc/uptime 2>/dev/null || echo 0)
  # Background + wait, not a foreground call: a signal interrupts `wait`, so
  # interrupted() runs mid-suite instead of after a hung child finishes.
  "$@" >>"$LOG" 2>&1 &
  GATE_PID=$!
  wait "$GATE_PID"
  rc=$?
  GATE_PID=""
  t1=$(cut -d' ' -f1 /proc/uptime 2>/dev/null || echo 0)
  STEP_ELAPSED=$(awk -v a="$t0" -v b="$t1" 'BEGIN { d = b - a; printf "%d", (d < 0 ? 0 : d) }')
  # A step that dies from a signal was KILLED, not failed: bash reports
  # 128+signo for a child killed by a signal, and no suite here exits on
  # 129/130/131/143 of its own accord. 124/137 are deliberately absent -- those
  # are this gate's own pytest bound, mapped to a verdict below (t_34f22cb3,
  # t_ae7736eb). Nothing in /proc records who sent the signal, so what is
  # recorded here is the signal and the elapsed time; kill_diagnostics() adds
  # the host shape at that moment.
  STEP_SIGNAL=""
  case "$rc" in
    129) STEP_SIGNAL=HUP ;;
    130) STEP_SIGNAL=INT ;;
    131) STEP_SIGNAL=QUIT ;;
    134) STEP_SIGNAL=ABRT ;;
    135) STEP_SIGNAL=BUS ;;
    136) STEP_SIGNAL=FPE ;;
    139) STEP_SIGNAL=SEGV ;;
    141) STEP_SIGNAL=PIPE ;;
    143) STEP_SIGNAL=TERM ;;
  esac
  echo "=== $name exit=$rc ===" >>"$LOG"
  return $rc
}

# Report the shape of the host when a step was killed. A killed step is the one
# failure a reader cannot judge from the log today: on 2026-12-10 PR #115's gate
# printed `=== pytest exit=143 ===` at 58% and the gate posted `failure: local
# gates failed: pytest`, which is indistinguishable from a red suite, so the
# head was re-gated blind and cost a 20-minute pass each time. Bounded output,
# no network, no repo state.
kill_diagnostics() {
  echo "kill-diagnostics: loadavg $(cut -d' ' -f1-3 /proc/loadavg 2>/dev/null) nproc $(nproc 2>/dev/null || echo '?')"
  echo "kill-diagnostics: this gate's own tree (pid ppid pgid stat args):"
  ps -eo pid,ppid,pgid,stat,args --no-headers 2>/dev/null | awk -v me="$$" '$1 == me || $2 == me' | head -12
  echo "kill-diagnostics: other pytest / local-ci processes on this host (pid pgid etime args):"
  ps -eo pid,pgid,etime,args --no-headers 2>/dev/null \
    | grep -E 'pytest|local-ci\.sh|timeout -k' | grep -v grep | head -12
}

# The bound that applies to a step, for the verdict text: a killed run must say
# which limit did NOT stop it, so nobody "fixes" this by raising a timeout that
# was never reached.
step_bound() {
  case "$1" in
    pytest) printf '%ss' "$PYTEST_TIMEOUT" ;;
    *)      printf 'no bound' ;;
  esac
}

FAILED=""
TIMED_OUT=""
KILLED_STEP=""
KILLED_SIG=""
KILLED_SECS=""
STEP_SIGNAL=""
STEP_ELAPSED=0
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
elif ! run_gate "install" uv pip install -e ".[dev]"; then
  FAILED="install"
elif ! run_gate "lockselftest" env -u LOCAL_CI_LOCK -u LOCAL_CI_LOCK_OWNER \
    -u LOCAL_CI_LOCK_SINCE -u LOCAL_CI_LOCK_HOST -u LOCAL_CI_ROOT \
    -u LOCAL_CI_SWEEP_LOG bash ops/bin/test-local-ci-sweep; then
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
elif ! run_gate "hostedselftest" env -u HCG_GH -u HCG_REPO -u HCG_EXCEPTIONS \
    -u HCG_NIGHTLY bash ops/bin/test-hosted-ci-gate; then
  # ops/bin/test-hosted-ci-gate is the acceptance suite for POLICY rule 1's
  # hosted half (t_cb33cb6e). merge_pr used to gate on `local-ci` alone while
  # the policy required the hosted `ci` workflow too, and nothing tested that
  # the two agreed: a PR could delete the hosted check and still go green. It
  # stubs `gh`, never touches the network, and runs in ~1 s, so it comes right
  # after the lock suite and before the 12-minute one.
  FAILED="hostedselftest"
elif ! run_gate "sweepselftest" env -u LEAD_SWEEP_STATE -u LEAD_SWEEP_HOLD \
    -u LEAD_SWEEP_REPO -u LEAD_SWEEP_PROFILE -u LEAD_SWEEP_PROMPT \
    -u LEAD_SWEEP_HERMES -u LEAD_SWEEP_STALE_MINUTES \
    TMPDIR="$SWEEP_SELFTEST_DIR/tmp" LEAD_SWEEP_STATE="$SWEEP_SELFTEST_DIR/state" \
    bash ops/bin/test-lead-sweep; then
  # ops/bin/test-lead-sweep is the acceptance suite for the lead review sweep:
  # it pins that ops/prompts/lead-review.md does not run this gate (the
  # regression that had the 2-hourly lead cron killed twice by its own timeout)
  # and that lead-sweep --plan/--merge keep their contracts. Nothing invoked it,
  # so a PR could break either and still go green (t_59e508a6). ~15 s, no
  # network, no gh (the suite stubs it on PATH), no Docker. An unavailable
  # suite is a red gate, never a skip -- a skipped check is the bug. The env
  # scrub keeps a caller's LEAD_SWEEP_* out of the suite, and the private
  # TMPDIR/state keep it off the real <state>/lead-sweep.lock a live sweep holds.
  FAILED="sweepselftest"
elif ! run_gate "watchdogselftest" env -u WATCHDOG_KANBAN_DB \
    bash ops/bin/test-watchdog-worktrees; then
  # ops/bin/test-watchdog-worktrees is the acceptance suite for the watchdog's
  # orphan-worktree sweep (t_0bb4615b). That sweep runs from cron every ~10
  # minutes against the LIVE board: a regression there moves real worktrees, not
  # a fixture, so it is the worst place to find one. Nothing invoked the suite,
  # so a PR could delete worktree_sweep -- or make it move a live worktree --
  # and still go green (t_14614c93, same hole as t_d33e630c/t_59e508a6). It runs
  # the worktree's own copy, needs no network, no repo and no live board (every
  # case is a mktemp scratch root with a fake kanban.db), and takes seconds, so
  # it comes before the 12-minute pytest gate: a red here must not cost that
  # suite. An unavailable suite is a red gate, never a skip. Each case scrubs
  # HERMES_KANBAN_DB/WATCHDOG_ROOT and sets its own WATCHDOG_KANBAN_DB; the -u
  # is belt-and-braces against an inherited one. A green here is one case fewer
  # than on git-bash: case (k) needs a native Windows pid and skips by design on
  # the WSL gate host.
  FAILED="watchdogselftest"
elif ! run_gate "guardselftest" env -u BENCHY_SHARED_CHECKOUT -u BENCHY_ALLOW_SHARED_COMMIT \
    bash ops/bin/test-shared-checkout-guard; then
  # ops/bin/test-shared-checkout-guard is the acceptance suite for the
  # shared-checkout commit guard (ops/git-hooks/pre-commit plus its
  # pre-merge-commit/pre-rebase installs). Nothing invoked it, so a hook edit
  # could regress silently and agents would start committing into
  # C:/Users/hkhan/evalops again (t_55713fc8). It throws away its own repos,
  # takes seconds and needs no network. The env scrub matters: the suite must
  # measure the real block, not an inherited BENCHY_ALLOW_SHARED_COMMIT=1 that
  # would turn its "blocked" cases red for the wrong reason.
  FAILED="guardselftest"
elif ! run_gate "fireselftest" env -u CRON_GUARD_HERMES_HOME -u CRON_GUARD_DEFAULT_CAP \
    -u CRON_GUARD_CAPS -u CRON_GUARD_QA_JOBS -u CRON_GUARD_OPS_ROOT -u CRON_GUARD_STATE \
    bash ops/bin/test-cron-fire-guard; then
  # ops/bin/test-cron-fire-guard is the acceptance suite for the cron wall-clock
  # cap (t_7fa29503: a qa-nightly fire spent 6.9 h in one model call because the
  # cron guard is an INACTIVITY limit that the agent's own stream heartbeat keeps
  # resetting). Like the worktree sweep, the guard runs unattended against LIVE
  # ledgers: a regression would either fail to stop a runaway fire or cancel a
  # healthy one. Every case is a mktemp Hermes home and a mktemp ops root, so it
  # needs no network, no repo and no live cron state, and it takes seconds --
  # it goes before the 12-minute pytest gate. An unavailable suite is a red gate,
  # never a skip.
  FAILED="fireselftest"
elif ! run_gate "hostselftest" env -u HOSTAVAIL_OPS_ROOT -u HOSTAVAIL_WEVTUTIL \
    -u HOSTAVAIL_MIN_GAP -u HOSTAVAIL_MAX_EVENTS -u WATCHDOG_HOSTAVAIL \
    -u WATCHDOG_HERMES_HOME -u WATCHDOG_DELIVERY_STALE_MIN \
    bash ops/bin/test-watchdog-host; then
  # ops/bin/test-watchdog-host is the acceptance suite for the host-availability
  # and delivery-queue hooks (t_4d1721bc: an 18 h sleep took three briefs, every
  # lead-sweep tick and one qa-nightly, and nothing said so). Both hooks edit
  # things outside the repo - one writes a section into the day's report, the
  # other reads every profile's cron store - and both run from cron unattended,
  # so a regression writes to the record of record or reports a healthy queue as
  # stuck. Every case is a mktemp repo, a mktemp Hermes home and a stub event
  # log: no network, no live event log, no live report, and it takes seconds, so
  # it comes before the 12-minute pytest gate. An unavailable suite is a red
  # gate, never a skip. The env scrub keeps a caller's own HOSTAVAIL_*/WATCHDOG_*
  # out of the suite, which sets every one of them per case.
  FAILED="hostselftest"
elif ! run_gate "eveningselftest" bash ops/bin/test-evening-section; then
  # ops/bin/test-evening-section is the acceptance suite for the evening-section
  # owner (t_b04e16d6). `chief-evening` now fires at 18:00 and 21:00 with
  # catch_up:true, and before this script its step 5 APPENDED "## Evening sync",
  # so the second run would have left the day with two contradictory evenings.
  # The suite pins the replacement contract the prompt depends on: one section
  # per day, the rest of the report byte-identical, the machine-owned
  # `## Host availability` block untouched, and the report never created. Every
  # case is a mktemp scratch report, so it needs no network, no repo and no live
  # report, and it takes seconds - it comes after hostselftest and before the
  # 12-minute pytest gate. An unavailable suite is a red gate, never a skip.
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

# A step that died from a signal is not a verdict from that step (AGENTS trust
# invariant 3 -- the same principle as VERIFIER_UNSTABLE: a disagreement is not
# a loss). Only the step that set $FAILED matters, and the last run_gate() call
# is always that step: every failure arm goes straight to the verdict without
# running another gate. 124/137 never reach here (TIMED_OUT took them).
if [ -n "$FAILED" ] && [ -z "$TIMED_OUT" ] && [ -n "${STEP_SIGNAL:-}" ]; then
  KILLED_STEP="$FAILED"
  KILLED_SIG="$STEP_SIGNAL"
  KILLED_SECS="$STEP_ELAPSED"
  echo "killed: step $KILLED_STEP died from SIG$KILLED_SIG after ${KILLED_SECS}s" >>"$LOG"
  echo "killed: that is not a test result; the gate's own bound for $KILLED_STEP is $(step_bound "$KILLED_STEP") and was never reached" >>"$LOG"
  kill_diagnostics >>"$LOG"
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
elif [ -n "$KILLED_STEP" ]; then
  # Killed, not failed: `error`, never `failure` (t_33fbea74). A `failure` here
  # is indistinguishable from a red suite; the sweeper treats any terminal
  # status as a measured result, so the head is never re-gated and the PR parks
  # forever with a log that says "gates failed" for a run that never failed a
  # test (PR #91 was pinned that way; PR #115's head 7801bd0b on 2026-12-10 read
  # `=== pytest exit=143 ===` at 58% and posted `local gates failed: pytest`).
  # `error` means "this run did not finish", which the sweep re-gates (bounded:
  # 2 consecutive errors -> gate-error-loop), so a murdered run gets one honest
  # retry instead of costing a human a 20-minute re-gate by hand.
  KILL_BOUND=$(step_bound "$KILLED_STEP")
  post_status error "killed by SIG${KILLED_SIG} in ${KILLED_STEP} after ${KILLED_SECS}s - not a test red (${SHA:0:12})"
  TAIL=$(tail -n 30 "$LOG" 2>/dev/null | sed 's/`/\\`/g')
  "$GH_BIN" pr comment "$PR" --body "## [bot:local-ci] error — killed, not measured

\`${SHA:0:12}\` did not fail a test. The **$KILLED_STEP** step was killed by **SIG$KILLED_SIG** after **${KILLED_SECS}s**, so it never produced a verdict.
The gate's own bound for that step is **$KILL_BOUND** and was never reached — this is not a timeout, and it is not a red suite.

Posted as \`error\`, not \`failure\`: a killed run is not a measurement (AGENTS trust invariant 3), so the head stays re-gateable instead of being parked as if the code were broken.
Full log: \`${LOG#/mnt/c/Users/hkhan/evalops/}\`

\`\`\`text
$TAIL
\`\`\`" >/dev/null 2>&1 || true
  echo "KILLED PR #$PR $SHA at $KILLED_STEP SIG$KILLED_SIG after ${KILLED_SECS}s"
  exit 1
elif [ -z "$FAILED" ]; then
  post_status success "local gates: suites + pytest + security passed (${SHA:0:12})"
  "$GH_BIN" pr comment "$PR" --body "## [bot:local-ci] green

\`local-ci\` passed on \`${SHA:0:12}\`: suite self-tests (lock, sweep, guard) + full \`pytest -q\` + \`scripts/security_audit.py\`.
Log: \`${LOG#/mnt/c/Users/hkhan/evalops/}\`" >/dev/null 2>&1 || true
  echo "GREEN PR #$PR $SHA"
  exit 0
else
  post_status failure "local gates failed: $FAILED (${SHA:0:12})"
  TAIL=$(tail -n 30 "$LOG" 2>/dev/null | sed 's/`/\\`/g')
  "$GH_BIN" pr comment "$PR" --body "## [bot:local-ci] red — $FAILED

\`${SHA:0:12}\` failed at **$FAILED**. Full log: \`${LOG#/mnt/c/Users/hkhan/evalops/}\`

\`\`\`text
$TAIL
\`\`\`" >/dev/null 2>&1 || true
  echo "RED PR #$PR $SHA at $FAILED"
  exit 1
fi
