#!/usr/bin/env bash
# Lock helpers for the local-ci gate. Sourced, never executed:
#   ops/bin/local-ci.sh        acquires the lock, heartbeats it, releases it
#   ops/bin/local-ci-sweep.sh  decides free/held/stale and reclaims
#   ops/bin/test-local-ci-sweep  drives these functions directly
#
# Why a run identity and a heartbeat, not a bare pid (t_9a1c2d36, 2026-12-02):
# two full suites ran at the same time with only one of them holding the lock.
#   1. cleanup() ended with an unconditional `rm -rf "$LOCK"`, so a run that had
#      already lost the lock (or whose lock had been replaced by a newer run)
#      deleted the NEWER run's lock on exit. A run now releases only a lock it
#      still owns.
#   2. Liveness was `kill -0 <pid>`. A live run started in another pid namespace
#      looks dead there, so a sweep reclaimed a live lock and a second suite
#      started. Staleness is now aged from a heartbeat timestamp, which works
#      across namespaces; `kill -0` can only keep a lock held, never reclaim it.
#
# Owner file (`$LOCK/owner`), one line, space separated, parsed by field name:
#   pid=<pid> run=<run-id> since=<epoch> beat=<epoch> host=<host>
#   pid    the run's pid, for operators and for a local liveness check
#   run    unique per acquire (pid.start.random); the identity a release must
#          match before it may delete the directory
#   since  when the lock was taken
#   beat   refreshed every LOCAL_CI_HEARTBEAT_SECONDS by the owner, so a live
#          run never ages out and a dead or foreign one goes stale after
#          LOCAL_CI_STALE_MINUTES

lc_now() { date +%s; }

# lc_owner_get <lock-dir> <field>: value of "<field>=" in the owner file, or "".
# Field-based so a malformed or empty field cannot swallow the rest of the line.
lc_owner_get() {
  local dir="$1" field="$2="
  [ -f "$dir/owner" ] || return 0
  awk -v f="$field" '
    BEGIN { n = length(f) }
    { for (i = 1; i <= NF; i++) if (substr($i, 1, n) == f) { print substr($i, n + 1); exit } }
  ' "$dir/owner" 2>/dev/null
}

# lc_owner_line <lock-dir>: the owner file as a single line, for logs.
lc_owner_line() {
  if [ ! -f "$1/owner" ]; then echo "(no owner file)"; return 0; fi
  tr '\n' ' ' < "$1/owner" 2>/dev/null | sed 's/[[:space:]]*$//'
}

# lc_owner_age <lock-dir>: seconds since the owner's newest heartbeat (`beat=`,
# or `since=` for an older owner file, or the directory mtime for an ownerless
# lock). 0 when nothing is knowable. Clamped at 0 because this host's wall clock
# steps backwards (t_4ae7c5ea), and a negative age in a WARNING line is worse
# than none. Read by local-ci-sweep.sh's consecutive-skip alarm.
lc_owner_age() {
  local dir="$1" ref now age
  now=$(lc_now)
  ref=$(lc_owner_get "$dir" beat)
  [ -n "$ref" ] || ref=$(lc_owner_get "$dir" since)
  [ -n "$ref" ] || ref=$(stat -c %Y "$dir" 2>/dev/null || echo "$now")
  case "$ref" in ''|*[!0-9]*) ref="$now" ;; esac
  age=$(( now - ref ))
  [ "$age" -lt 0 ] && age=0
  echo "$age"
}

# lc_write_owner <lock-dir> <line>: replace the owner file atomically, so a
# concurrent reader never sees a half-written heartbeat.
lc_write_owner() {
  local dir="$1" line="$2" tmp="$1/.owner.$$"
  if printf '%s\n' "$line" > "$tmp" 2>/dev/null && mv -f "$tmp" "$dir/owner" 2>/dev/null; then
    return 0
  fi
  rm -f "$tmp" 2>/dev/null
  return 1
}

lc_run_id() {
  printf '%s.%s.%s' "$$" "$(lc_now)" \
    "$(od -An -N4 -tu4 /dev/urandom 2>/dev/null | tr -d ' ')"
}

# lc_acquire <lock-dir>: mkdir is the atomic step. On success sets LC_RUN,
# LC_SINCE, LC_HOST and writes the owner file; returns 1 when the lock is taken.
lc_acquire() {
  local dir="$1"
  mkdir "$dir" 2>/dev/null || return 1
  LC_RUN=$(lc_run_id)
  LC_SINCE=$(lc_now)
  LC_HOST=$(hostname 2>/dev/null || echo unknown)
  # A run that cannot write its owner still runs: the lock window covers it.
  lc_write_owner "$dir" "pid=$$ run=$LC_RUN since=$LC_SINCE beat=$LC_SINCE host=$LC_HOST" || true
  return 0
}

# lc_owns <lock-dir> <run-id>: is this run id the lock's current owner?
# An empty id never matches, so an unset identity cannot delete a live lock.
lc_owns() {
  [ -n "${2:-}" ] || return 1
  [ "$(lc_owner_get "$1" run)" = "$2" ]
}

# lc_release <lock-dir> <run-id>: remove the lock only while we still own it.
# Returns 0 released, 3 not ours (left in place), 1 already gone / failed.
lc_release() {
  local dir="$1" run="${2:-}"
  local owner_pid
  [ -d "$dir" ] || return 1
  if ! lc_owns "$dir" "$run"; then
    owner_pid=$(lc_owner_get "$dir" pid)
    echo "local-ci: lock owned by ${owner_pid:-unknown}, not releasing (our run=${run:-none})" >&2
    return 3
  fi
  rm -rf "$dir" 2>/dev/null || return 1
  return 0
}

# lc_heartbeat_loop <lock> <run> <interval> <pid> <since> <host>
# Run in the background by the owner. It stops the moment the lock is no longer
# ours, so an old owner can never resurrect a lock that has been replaced.
lc_heartbeat_loop() {
  local dir="$1" run="$2" interval="$3" pid="$4" since="$5" host="$6"
  while sleep "$interval"; do
    # A killed runner leaves this child behind; without this check it would keep
    # refreshing `beat` for a lock nobody owns and the gate would never reclaim
    # it. The heartbeat shares its parent's pid namespace, so kill -0 is exact.
    kill -0 "$pid" 2>/dev/null || return 0
    [ -d "$dir" ] || return 0
    lc_owns "$dir" "$run" || return 0
    lc_write_owner "$dir" "pid=$pid run=$run since=$since beat=$(lc_now) host=$host" || return 0
  done
}

# lc_state <lock-dir> <stale-minutes>: free | held | stale
#
# Staleness is aged from the newest heartbeat (or `since`, for owner files
# written by older local-ci.sh versions), so it works across pid namespaces:
# a foreign-but-live run stays held while its heartbeat is fresh and goes stale
# once it stops, instead of reading as "dead" forever. `kill -0` can only keep a
# lock held -- a pid that answers is proof of life -- it never forces a reclaim.
lc_state() {
  local dir="$1" min="$2" now ref pid age
  [ -d "$dir" ] || { echo free; return 0; }
  now=$(lc_now)
  ref=$(lc_owner_get "$dir" beat)
  [ -n "$ref" ] || ref=$(lc_owner_get "$dir" since)
  if [ -z "$ref" ]; then
    # No owner metadata: either the creator is between `mkdir` and its owner
    # write (microseconds), or a crashed run left an ownerless lock. The
    # directory mtime is the only clock; inside the window it counts as held,
    # because two suites at once is the failure this lock exists to prevent.
    ref=$(stat -c %Y "$dir" 2>/dev/null || echo "$now")
  fi
  case "$ref" in ''|*[!0-9]*) ref="$now" ;; esac
  age=$(( now - ref ))
  [ "$age" -le $(( min * 60 )) ] && { echo held; return 0; }
  pid=$(lc_owner_get "$dir" pid)
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && { echo held; return 0; }
  echo stale
}
