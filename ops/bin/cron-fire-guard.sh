#!/usr/bin/env bash
# cron-fire-guard: stop a cron fire that has run past its WALL-CLOCK cap.
#
# Why this exists (t_7fa29503): Hermes' cron guard is an INACTIVITY limit
# (`HERMES_CRON_TIMEOUT`, default 600s), not a wall-clock cap, and the agent
# re-stamps its own activity clock while it waits on the provider
# ("waiting for stream response (Ns, ...)" every 30s in
# agent/chat_completion_stream_monitor.py). A model call that never returns
# therefore looks like a busy agent forever: the 2026-12-08 22:00 qa-nightly
# fire spent 6.9h inside one API attempt, kept stamping progress every minute,
# and only ended because the host went to sleep. Nothing in the profile config
# could have stopped it - there is no per-fire wall-clock limit to set.
#
# So the cap lives OUTSIDE the run it guards. This script reads the cron
# execution ledger of every profile and, for any 'claimed'/'running' attempt
# older than its cap, writes the scheduler's own cancel marker
# (<profile>/cron/cancels/<execution-id>.cancel) - the exact transport
# `hermes cron cancel` uses (cron/cancellation.py), polled by the live run, which
# interrupts the agent and books the attempt with this reason. No process is
# killed by PID (the cron owner is the gateway), so nothing else can be hit.
#
# Contract, because a cron job runs this every 5 minutes:
#   * silent, exit 0 when no fire is over its cap;
#   * exactly one stdout line per fire it actually stopped - that line is the page;
#   * non-zero ONLY for infra (no sqlite3 AND no python3, or every ledger
#     unreadable). A negative result is not a crash.
#
# What an interrupted fire leaves behind:
#   * the ledger row (`hermes cron runs`): status 'cancelled' with this reason -
#     the scheduler's stop vocabulary, not a 'failed' row, because nobody can
#     claim the fire raised its own error;
#   * <home>/cron/output/<job>/<timestamp>-interrupted.md: the cron output record
#     the scheduler does NOT write for a cancelled attempt, quoting the per-gate
#     progress lines the fire had already written
#     (ops/reports/qa/raw/<date>/progress.log);
#   * ops/reports/incidents/cron-fire-guard.log, plus
#     ops/reports/qa/raw/<date>/guard.log for a job listed in CRON_GUARD_QA_JOBS.
#
# Known limit, measured 2026-12-09: an AGENT fire is interrupted 4-7s after the
# marker lands (its run loop polls every 5s) - that is what this guards, and
# qa-nightly is an agent fire. A no_agent SCRIPT fire is not interrupted mid-child
# by the same marker in this build: the marker is read once the script returns, so
# it books 'cancelled' late. Script jobs already carry their own per-script
# timeout, so a late script cancel is not this guard failing.
#
# Usage:
#   ops/bin/cron-fire-guard.sh            # enforce
#   ops/bin/cron-fire-guard.sh --probe    # report what it would stop, change nothing
#
# Env:
#   CRON_GUARD_HERMES_HOME  Hermes home holding cron/ and profiles/ (default below)
#   CRON_GUARD_DEFAULT_CAP  seconds, default 5400 (90 min)
#   CRON_GUARD_CAPS         "job-id=secs,job-id=secs" per-job overrides
#   CRON_GUARD_QA_JOBS      job ids whose evidence also goes to ops/reports/qa/raw/<date>/
#   CRON_GUARD_OPS_ROOT     repo root for evidence files (else resolved)
#   CRON_GUARD_STATE        append-only machine log
#
# Acceptance test: ops/bin/test-cron-fire-guard (scratch ledgers, no live state).
set -uo pipefail

HERMES_ROOT="${CRON_GUARD_HERMES_HOME:-C:/Users/hkhan/AppData/Local/hermes}"
DEFAULT_CAP="${CRON_GUARD_DEFAULT_CAP:-5400}"
# qa-nightly gets 2h: its slowest healthy fire in the 2026-12 ledger is 68 min
# (12-03 22:00 -> 23:08) and the usual one is 40-55 min, so 7200 keeps ~75%
# headroom over a real run while still bounding the 6.9h failure to one evening.
CAPS="${CRON_GUARD_CAPS-47400005d997=7200}"
QA_JOBS="${CRON_GUARD_QA_JOBS-47400005d997}"
STATE="${CRON_GUARD_STATE:-$HERMES_ROOT/cache/benchy-cron-fire-guard.log}"
PROBE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --probe|--dry-run) PROBE=1 ;;
    *) printf 'cron-fire-guard: unknown argument %s (try --probe)\n' "$1" >&2; exit 2 ;;
  esac
  shift
done

# One statement, read-only, whichever ledger backend exists on this side of the
# Windows/WSL boundary (git-bash has the sqlite3 CLI, WSL has python3 only).
# Rows are snapshotted by the caller before anything else runs: a subprocess
# reading stdin inside a `while read` loop silently swallows the remaining rows.
ledger() {  # ledger <db> <sql>
  local db="$1" sql="$2"
  if command -v sqlite3 >/dev/null 2>&1; then
    sqlite3 -readonly -noheader -separator '|' "$db" "$sql" 2>/dev/null </dev/null | tr -d '\r'
  elif command -v python3 >/dev/null 2>&1; then
    GUARD_DB="$db" GUARD_SQL="$sql" python3 - <<'PY'
import os, sqlite3
con = sqlite3.connect("file:" + os.environ["GUARD_DB"].replace("?", "%3f") + "?mode=ro", uri=True)
for row in con.execute(os.environ["GUARD_SQL"]):
    print("|".join("" if v is None else str(v) for v in row))
PY
  else
    return 3
  fi
}

cap_for() {  # cap_for <job-id> -> seconds
  local job="$1" entry
  for entry in ${CAPS//,/ }; do
    case "$entry" in
      "$job="*) printf '%s' "${entry#*=}"; return 0 ;;
    esac
  done
  printf '%s' "$DEFAULT_CAP"
}

ops_root() {
  local c
  if [ -n "${CRON_GUARD_OPS_ROOT:-}" ]; then printf '%s' "$CRON_GUARD_OPS_ROOT"; return 0; fi
  for c in /c/Users/hkhan/evalops /mnt/c/Users/hkhan/evalops C:/Users/hkhan/evalops; do
    [ -d "$c/ops/reports" ] && { printf '%s' "$c"; return 0; }
  done
  printf '%s' "$PWD"
}

# Every profile that owns a cron ledger: the default home first, then each
# profiles/<name>/. A multiplexed gateway keeps one ledger per home.
profiles="$HERMES_ROOT"
for d in "$HERMES_ROOT"/profiles/*/; do
  profiles="$profiles"$'\n'"${d%/}"
done

now=$(date +%s)
seen=0 readable=0 errors=0 stopped=0
root=""; root_resolved=0

while IFS= read -r home; do
  [ -n "$home" ] || continue
  db="$home/cron/executions.db"
  [ -f "$db" ] || continue
  seen=$((seen + 1))
  rows=$(ledger "$db" "select id, job_id, status, coalesce(started_at, claimed_at), coalesce(progress_at, '') from executions where status in ('claimed','running');")
  rc=$?
  if [ "$rc" = 3 ]; then
    printf 'cron-fire-guard: no sqlite3 and no python3 to read %s\n' "$db" >&2
    exit 2
  fi
  if [ "$rc" != 0 ]; then
    # Locked/transient ledger: say nothing on stdout (that would page every
    # 5 minutes), keep the trace in the machine log.
    errors=$((errors + 1))
    mkdir -p "$(dirname "$STATE")" 2>/dev/null
    printf '%s ledger-unreadable db=%s rc=%s\n' "$(date -Is)" "$db" "$rc" >>"$STATE" 2>/dev/null
    continue
  fi
  readable=$((readable + 1))
  [ -n "$rows" ] || continue
  while IFS='|' read -r exec_id job_id status t0 progress_at; do
    [ -n "$exec_id" ] || continue
    t0s=$(date -d "$t0" +%s 2>/dev/null) || continue
    [ -n "$t0s" ] || continue
    age=$((now - t0s))
    cap=$(cap_for "$job_id")
    case "$cap" in ''|*[!0-9]*) cap="$DEFAULT_CAP" ;; esac
    [ "$age" -gt "$cap" ] || continue
    # Re-read the row: an attempt can finish between the snapshot and here, and
    # a marker for a finished run would be read by nobody (ledger TTL only).
    live=$(ledger "$db" "select status from executions where id = '$exec_id' limit 1;")
    case "$live" in claimed|running) ;; *) continue ;; esac
    marker="$home/cron/cancels/$exec_id.cancel"
    [ -e "$marker" ] && continue   # already asked: the line was printed last tick
    reason="cron-fire-guard: wall-clock cap ${cap}s exceeded (ran ${age}s) - fire stopped by ops/bin/cron-fire-guard.sh"
    if [ "$root_resolved" = 0 ]; then root=$(ops_root); root_resolved=1; fi
    day=$(date -d "$t0" +%F 2>/dev/null) || day=$(date +%F)
    evidence="$root/ops/reports/incidents/cron-fire-guard.log"
    mkdir -p "$(dirname "$evidence")" 2>/dev/null
    if [ "$PROBE" = 1 ]; then
      printf 'cron-fire-guard: would stop %s exec %s (ran %ss > cap %ss, %s)\n' \
        "$job_id" "$exec_id" "$age" "$cap" "$home"
      continue
    fi
    if ! mkdir -p "$(dirname "$marker")" 2>/dev/null; then
      printf 'cron-fire-guard: cannot create %s\n' "$(dirname "$marker")" >&2
      errors=$((errors + 1)); continue
    fi
    printf '%s' "$reason" >"$marker" || { errors=$((errors + 1)); continue; }
    stopped=$((stopped + 1))
    qa_raw="$root/ops/reports/qa/raw/$day/progress.log"
    # The run will not produce its own cron output doc: a cancelled attempt is
    # booked in the ledger only (`hermes cron runs`), so the output directory
    # would otherwise hold nothing that says how far the fire got. Write that
    # record here, quoting whatever per-gate progress the fire had written.
    job_name=$(python3 - "$home/cron/jobs.json" "$job_id" <<'PY' 2>/dev/null
import json, sys
try:
    jobs = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    sys.exit(0)
jobs = jobs if isinstance(jobs, list) else jobs.get("jobs", jobs)
if isinstance(jobs, dict):
    jobs = list(jobs.values())
for j in jobs:
    if str(j.get("id")) == sys.argv[2]:
        print(j.get("name") or sys.argv[2]); break
PY
)
    [ -n "$job_name" ] || job_name="$job_id"
    out_dir="$home/cron/output/$job_id"
    mkdir -p "$out_dir" 2>/dev/null
    doc="$out_dir/$(date '+%Y-%m-%d_%H-%M-%S')-interrupted.md"
    {
      printf '# Cron Job: %s (INTERRUPTED - wall-clock cap)\n\n' "$job_name"
      printf '**Job ID:** %s\n' "$job_id"
      printf '**Execution:** %s\n' "$exec_id"
      printf '**Run Time:** %s\n' "$(date -Is)"
      printf '**Fired:** %s (ran %ss)\n' "$t0" "$age"
      printf '**Cap:** %ss\n\n' "$cap"
      printf '## Error\n\n%s\n\n' "$reason"
      printf '## Progress recorded before the cap\n\n'
      if [ -s "$qa_raw" ]; then
        tail -n 40 "$qa_raw"
      else
        printf '(no per-gate progress line was written before the cap; see ops/reports/qa/raw/%s/)\n' "$day"
      fi
      printf '\n'
    } >"$doc" 2>/dev/null || doc=""
    printf '%s job=%s exec=%s ran=%ss cap=%ss age_since_progress=%s\n' \
      "$(date -Is)" "$job_id" "$exec_id" "$age" "$cap" "$progress_at" >>"$evidence" 2>/dev/null
    note="$evidence"
    [ -n "$doc" ] && note="$note and $doc"
    mkdir -p "$(dirname "$STATE")" 2>/dev/null
    printf '%s stopped job=%s exec=%s ran=%ss cap=%ss profile=%s\n' \
      "$(date -Is)" "$job_id" "$exec_id" "$age" "$cap" "$home" >>"$STATE" 2>/dev/null
    # The nightly's own evidence directory is where an interrupted fire must
    # leave trace, not only the incidents log (the ask on t_7fa29503).
    case ",$QA_JOBS," in
      *",$job_id,"*)
        qa_dir="$root/ops/reports/qa/raw/$day"
        mkdir -p "$qa_dir" 2>/dev/null
        printf '%s cap-exceeded job=%s exec=%s ran=%ss cap=%ss action=cancel-requested\n' \
          "$(date -Is)" "$job_id" "$exec_id" "$age" "$cap" >>"$qa_dir/guard.log" 2>/dev/null
        note="$note and $qa_dir/guard.log" ;;
    esac
    printf 'Cron fire over its wall-clock cap: %s (exec %s) ran %ss > cap %ss on %s - cancel requested. Evidence: %s\n' \
      "$job_id" "$exec_id" "$age" "$cap" "$home" "$note"
  done <<<"$rows"
done <<<"$profiles"

if [ "$seen" -gt 0 ] && [ "$readable" = 0 ]; then
  printf 'cron-fire-guard: no readable cron ledger under %s (%s unreadable)\n' "$HERMES_ROOT" "$errors" >&2
  exit 2
fi
exit 0
