#!/usr/bin/env bash
# host-availability: name a host sleep/wake gap in the day's report, mechanically.
#
# Why this exists (t_4d1721bc): on 2026-12-09 23:28 IST this host went down until
# 2026-12-10 17:36 IST - 18 h 08 m, a lid close / hibernate, not a power-plan
# drift (idle standby is already 0 on AC and DC, so no repo or cron setting could
# have prevented it). Three `chief-morning` fires were booked `missed`, every
# `lead-sweep` tick between 22:06 and 17:37 never happened, and `qa-nightly` did
# not run. The day's digest said so only because a human read the
# Power-Troubleshooter log by hand; the day before, the same shape cost the
# morning brief with nobody noticing at all.
#
# So the gap is measured, not remembered: this script reads the wake events from
# the System log, keeps the ones longer than HOSTAVAIL_MIN_GAP, and writes them
# into that day's report under a marker-delimited section that it alone owns.
# The watchdog runs it every tick and `ops/prompts/chief-morning.md` runs it
# before writing the brief, so a blackout that swallowed the schedule is named
# in the report by the next thing that runs, never by a human investigation.
#
# What it deliberately does NOT do: it never creates
# ops/reports/daily/<day>.md. chief-morning step 0 treats an existing report as
# "the brief is already written" and stops, and the watchdog's dead-man switch
# uses the same file's absence as "no digest today" - a machine-created stub
# would silently cancel that day's brief. When the report is missing, the lines
# are printed to stdout instead and the caller decides what to do with them.
#
# The same section names the OTHER way a day loses its schedule, which the sleep
# detector is blind to by construction: a reboot that nobody logs into. Measured
# on 2026-12-11 (t_33fb43ef): the OS booted at 03:11:35 and no scheduled job ran
# until 11:08:21 - 8 h 03 m with the host up, no Power-Troubleshooter event to
# explain it, and 96 `cron-fire-guard` fires booked `missed`. The gateway is
# started by a logon Startup item (`%APPDATA%\...\Startup\Hermes_Gateway.vbs` ->
# `~/.hermes/gateway-service/Hermes_Gateway.vbs`), so the schedule begins when a
# human logs in, not when the box comes back. This script therefore compares the
# OS-up windows against every profile's execution ledger and names "scheduler
# absent" instead of reporting a gap-free day.
#
# Usage:
#   ops/bin/host-availability.sh                  # = --report <today>
#   ops/bin/host-availability.sh --report <day>   # (re)write the day's section
#   ops/bin/host-availability.sh --print <day>    # print the day's lines, write nothing
#   ops/bin/host-availability.sh --print-scheduler <day>   # scheduler lines only
#
# A gap belongs to the day it ENDED on: that is the day that lost the runs (a
# sleep reports the day it woke on; an absence reports the day the schedule
# came back).
#
# Env (all optional, all used by the acceptance suite):
#   HOSTAVAIL_MIN_GAP         seconds, default 7200 (2 h): shortest sleep to name
#   HOSTAVAIL_MIN_SCHED_GAP   seconds, default 1800 (30 m): shortest scheduler
#                             absence with the OS up that is named
#   HOSTAVAIL_HERMES_HOME     Hermes home holding gateway.pid and the cron
#                             ledgers; default $HERMES_HOME, else the stock path
#   HOSTAVAIL_LOOKBACK_DAYS   how far back the ledger read reaches, default 7
#   HOSTAVAIL_WEVTUTIL        command that reads the System log; default wevtutil
#   HOSTAVAIL_OPS_ROOT        repo root holding ops/reports/daily (else derived)
#   HOSTAVAIL_MAX_EVENTS      how many wake events to read, default 50
#
# Contract: exit 0 whenever the answer is "no gap" or "cannot read the log" -
# an unreadable event log is not a crash, and this runs from cron every tick.
# Acceptance test: ops/bin/test-watchdog-host.
set -uo pipefail

MIN_GAP="${HOSTAVAIL_MIN_GAP:-7200}"
MIN_SCHED_GAP="${HOSTAVAIL_MIN_SCHED_GAP:-1800}"
LOOKBACK_DAYS="${HOSTAVAIL_LOOKBACK_DAYS:-7}"
HERMES_HOME_DIR="${HOSTAVAIL_HERMES_HOME:-${HERMES_HOME:-C:/Users/hkhan/AppData/Local/hermes}}"
# Normalise to forward slashes: HERMES_HOME is set by the agent with Windows
# backslashes, and under bash a backslash is a glob escape - `$home/profiles/*`
# then matches nothing and every ledger silently disappears. The native form a
# tool needs is applied per call by host_path.
HERMES_HOME_DIR=$(printf '%s' "$HERMES_HOME_DIR" | tr '\\' '/')
# The ROOT home, not the profile home: this script runs inside the agent for a
# profile, so HERMES_HOME points at <root>/profiles/<name> - and the ledgers of
# every job live beside it, one per profile. Reading only the profile home would
# have measured 12 rows of chief's ledger and called an 8-hour blackout a
# 30-minute one.
case "$HERMES_HOME_DIR" in
  */profiles/*) HERMES_ROOT="${HERMES_HOME_DIR%/profiles/*}" ;;
  *)            HERMES_ROOT="$HERMES_HOME_DIR" ;;
esac
WEVTUTIL_CMD="${HOSTAVAIL_WEVTUTIL:-wevtutil}"
MAX_EVENTS="${HOSTAVAIL_MAX_EVENTS:-50}"
MODE=report
DAY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --print)  MODE=print ;;
    --print-scheduler) MODE=printsched ;;
    --report) MODE=report ;;
    --day)    shift; DAY="${1:-}" ;;
    --print=*)  MODE=print;  DAY="${1#*=}" ;;
    --print-scheduler=*) MODE=printsched; DAY="${1#*=}" ;;
    --report=*) MODE=report; DAY="${1#*=}" ;;
    # A bare YYYY-MM-DD is the day, so `--print 2026-12-10` reads the way the
    # usage block does. Anything else is a typo worth failing loudly: this runs
    # from cron, and a silently-ignored argument would write the wrong day.
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) DAY="$1" ;;
    *) printf 'host-availability: unknown argument %s (try --print|--print-scheduler|--report [day])\n' "$1" >&2; exit 2 ;;
  esac
  shift
done
[ -n "$DAY" ] || DAY=$(date +%F)

case "$MIN_GAP" in ''|*[!0-9]*) MIN_GAP=7200 ;; esac
case "$MIN_SCHED_GAP" in ''|*[!0-9]*) MIN_SCHED_GAP=1800 ;; esac
case "$LOOKBACK_DAYS" in ''|*[!0-9]*) LOOKBACK_DAYS=7 ;; esac

# The repo root that owns ops/reports/daily. Derived from this file's own
# location (ops/bin/x -> ../..) so a worktree run writes that worktree's reports;
# HOSTAVAIL_OPS_ROOT overrides it (the acceptance suite always sets it).
ops_root() {
  local here
  if [ -n "${HOSTAVAIL_OPS_ROOT:-}" ]; then printf '%s' "$HOSTAVAIL_OPS_ROOT"; return 0; fi
  here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." 2>/dev/null && pwd) || here="$PWD"
  printf '%s' "$here"
}

REPORT_DIR="$(ops_root)/ops/reports/daily"
REPORT="$REPORT_DIR/$DAY.md"
BEGIN='<!-- host-availability:begin - written by ops/bin/host-availability.sh, do not edit by hand -->'
END='<!-- host-availability:end -->'
TZNAME=$(date +%Z 2>/dev/null || printf 'local')

# Wake events, as "<sleep-iso>\t<wake-iso>", newest first.
#
# The XML export is the only machine-readable form: /f:text renders the
# timestamps with the console code page's separators ("?2026?-?12?-?09T...") and
# its Description carries stray NULs. Each event's EventData holds SleepTime then
# WakeTime, so a two-state pass over the tag stream pairs them; a WakeTime with no
# SleepTime in front of it was cut off by MAX_EVENTS and is skipped rather than
# guessed. `sed 's/></>\n</g'` is load-bearing: wevtutil prints one event after
# another with no separator between them.
event_pairs() {
  command -v "${WEVTUTIL_CMD%% *}" >/dev/null 2>&1 || return 3
  local raw rc
  # Captured, not piped: the exit status of `wevtutil` has to survive to the
  # caller, because "the log could not be read" and "the log says there was no
  # sleep" are different answers and only one of them belongs in a report.
  # shellcheck disable=SC2086
  raw=$($WEVTUTIL_CMD qe System \
    "/q:*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and (EventID=1)]]" \
    /f:xml /c:"$MAX_EVENTS" /rd:true 2>/dev/null)
  rc=$?
  [ "$rc" = 0 ] || return 3
  printf '%s' "$raw" | tr -d '\r\000' | sed 's/></>\n</g' | awk '
        /Data Name=.SleepTime./ {
          s = $0; sub(/.*Data Name=.SleepTime.>/, "", s); sub(/<.*/, "", s); next
        }
        /Data Name=.WakeTime./ {
          w = $0; sub(/.*Data Name=.WakeTime.>/, "", w); sub(/<.*/, "", w)
          if (s != "" && w != "") print s "\t" w
          s = ""
        }
      '
}

# ISO-8601 (UTC, trailing Z) -> epoch seconds, in awk.
#
# `date -d` costs ~36 ms a call on this host and the System log holds ~50 boots
# and ~50 sleep/wake pairs, so converting them one subprocess at a time made a
# single watchdog tick take 20 s (measured). The arithmetic is identical; the
# strings always come from wevtutil's XML export, which is UTC with a trailing Z.
AWK_ISO_EPOCH='
function civil_days(y, m, d,   era, yoe, doy, doe) {
  if (m <= 2) y--
  era = int(y / 400); yoe = y - era * 400
  doy = int((153 * (m + (m > 2 ? -3 : 9)) + 2) / 5) + d - 1
  doe = yoe * 365 + int(yoe / 4) - int(yoe / 100) + doy
  return era * 146097 + doe - 719468
}
function iso_epoch(s,   y, m, d, hh, mm, ss) {
  if (length(s) < 19) return 0
  y = substr(s, 1, 4) + 0; m = substr(s, 6, 2) + 0; d = substr(s, 9, 2) + 0
  hh = substr(s, 12, 2) + 0; mm = substr(s, 15, 2) + 0; ss = substr(s, 18, 2) + 0
  return civil_days(y, m, d) * 86400 + hh * 3600 + mm * 60 + ss
}'

# The same pairs as event_pairs, as "<sleep-epoch>\t<wake-epoch>", one awk pass.
sleep_pairs_epochs() {
  local pairs
  pairs=$(event_pairs) || return 3
  [ -n "$pairs" ] || return 0
  printf '%s\n' "$pairs" | awk -F'\t' "$AWK_ISO_EPOCH"'
    { se = iso_epoch($1); we = iso_epoch($2)
      if (se > 0 && we > 0) printf "%d\t%d\n", se, we }'
}

# One bullet per gap that WOKE on the requested day, as plain text (the caller
# adds the markdown). Epoch seconds in, local human time out: the report is read
# in the host's own timezone, and the UTC values stay in the line so an entry can
# be cross-checked against the event log without converting anything.
#
# Sets EVENT_COUNT (pairs read) and returns 3 when the log could not be read, so
# the caller can stay silent instead of recording a gap-free day it never saw.
EVENT_COUNT=0
gap_lines() {
  local want="${1:-}" pairs se we gap wd h m
  EVENT_COUNT=0
  pairs=$(sleep_pairs_epochs) || return 3
  [ -n "$pairs" ] || return 0
  while IFS=$'\t' read -r se we; do
    [ -n "${se:-}" ] && [ -n "${we:-}" ] || continue
    EVENT_COUNT=$((EVENT_COUNT + 1))
    gap=$((we - se))
    [ "$gap" -gt "$MIN_GAP" ] || continue
    wd=$(date -d "@$we" +%F 2>/dev/null) || continue
    [ "$wd" = "$want" ] || continue
    h=$((gap / 3600)); m=$(((gap % 3600) / 60))
    printf -- '- Host asleep %s -> %s %s (%dh %02dm): no cron fire could run in that window (Power-Troubleshooter id 1; sleep %s, wake %s).\n' \
      "$(date -d "@$se" '+%Y-%m-%d %H:%M')" "$(date -d "@$we" '+%Y-%m-%d %H:%M')" \
      "$TZNAME" "$h" "$m" \
      "$(date -u -d "@$se" '+%Y-%m-%dT%H:%M:%SZ')" "$(date -u -d "@$we" '+%Y-%m-%dT%H:%M:%SZ')"
  done <<<"$pairs"
}

# ---------------------------------------------------------------------------
# Scheduler absence (t_33fb43ef): the reboot that nobody logs into.
#
# The sleep detector above answers "was the host awake?". It cannot answer "was
# the SCHEDULER alive?", and on 2026-12-11 those two differed by 8 hours: the OS
# was up from 03:11:35, nothing scheduled ran until 11:08:21, and the ledger had
# no Power-Troubleshooter event to show for it. The gateway is started by a logon
# Startup item, so the schedule begins at the human's logon, not at boot - a
# distinction no sleep detector can see and no catch-up policy can hide.
#
# So the same block also measures the other side: it takes the OS-up windows
# (boot time from Kernel-General 12, minus measured sleeps and minus the time the
# box was actually off), compares them against every profile's execution ledger,
# and names the window as "scheduler absent" when more than HOSTAVAIL_MIN_SCHED_GAP
# of OS-up time carries no execution at all.
#
# The measurement is deliberately conditional: a window is named only when the
# boot time is known, because "the scheduler was absent" and "the box was off"
# are the same shape in a ledger and only the event log separates them.

# Which side of the Windows/WSL boundary is this shell? $MSYSTEM / uname, never
# `[ -d /mnt/c ]`: git-bash on this host ships a bare /mnt directory, so that
# test answers "we are in WSL" from MSYS and every path below is then wrong.
in_wsl() {
  [ -n "${WSL_DISTRO_NAME:-}" ] && return 0
  [ "$(uname -s 2>/dev/null)" = "Linux" ]
}

# The spelling a native tool in THIS shell can open. sqlite3 and python3 are
# native on git-bash (C:/Users/...) and live in the distro on WSL (/mnt/c/...),
# and neither understands the other's form.
host_path() {
  local p="${1:-}"
  if in_wsl; then
    case "$p" in
      [A-Za-z]:/*) printf '/mnt/%s/%s' "$(printf '%s' "${p:0:1}" | tr 'A-Z' 'a-z')" "${p:3}" ;;
      *) printf '%s' "$p" ;;
    esac
  else
    if command -v cygpath >/dev/null 2>&1; then cygpath -m "$p" 2>/dev/null || printf '%s' "$p"
    else printf '%s' "$p"; fi
  fi
}

# Kernel-General 12 (OS started) / 13 (shut down), oldest first, as "<id> <epoch>".
# /f:xml is the only usable form: /f:text renders the timestamp in LOCAL time and
# still prints a trailing Z (measured: an 11:11 IST event printed 11:11Z while
# the clock read 06:00Z), which would shift every window by the UTC offset.
kg_events() {
  command -v "${WEVTUTIL_CMD%% *}" >/dev/null 2>&1 || return 3
  local raw rc
  # shellcheck disable=SC2086
  raw=$($WEVTUTIL_CMD qe System \
    "/q:*[System[Provider[@Name='Microsoft-Windows-Kernel-General'] and (EventID=12 or EventID=13)]]" \
    /f:xml /c:"$MAX_EVENTS" /rd:true 2>/dev/null)
  rc=$?
  [ "$rc" = 0 ] || return 3
  printf '%s' "$raw" | tr -d '\r\000' | sed 's/></>\n</g' | awk "$AWK_ISO_EPOCH"'
    /<EventID>/ { id = $0; gsub(/.*<EventID>|<\/EventID>.*/, "", id) }
    /TimeCreated SystemTime=/ {
      t = $0; sub(/.*SystemTime=./, "", t); sub(/["'"'"'].*/, "", t)
      e = iso_epoch(t)
      if ((id == "12" || id == "13") && e > 0) printf "%s %d\n", id, e
      id = ""
    }
  ' | sort -k2 -n
}

# Emits "B <epoch>" for the newest boot and "D <start> <end>" for every interval
# the OS was off (a shutdown event followed by the next start). Returns 3 when
# the log cannot be read: a caller that cannot tell "off" from "absent" must stay
# silent rather than guess.
host_windows() {
  local rows id epoch last12="" pend13="" ivals=""
  rows=$(kg_events) || return 3
  [ -n "${rows:-}" ] || return 3
  while read -r id epoch; do
    case "${epoch:-}" in ''|*[!0-9]*) continue ;; esac
    case "$id" in
      12) [ -n "$pend13" ] && ivals="${ivals}${pend13} ${epoch}"$'\n'
          pend13=""; last12="$epoch" ;;
      13) pend13="$epoch" ;;
    esac
  done <<<"$rows"
  [ -n "$last12" ] || return 3
  printf 'B %s\n' "$last12"
  [ -n "$ivals" ] && printf '%s' "$ivals" | while read -r s e; do
    [ -n "${s:-}" ] && printf 'D %s %s\n' "$s" "$e"
  done
  return 0
}

# Every cron execution ledger under one Hermes home, default profile included.
ledger_dbs() {
  local home="${1:-}" d
  [ -n "$home" ] && [ -d "$home" ] || return 0
  [ -f "$home/cron/executions.db" ] && printf '%s\n' "$home/cron/executions.db"
  for d in "$home"/profiles/*/cron/executions.db; do
    [ -f "$d" ] && printf '%s\n' "$d"
  done
  return 0
}

# Execution instants from one ledger as UTC epochs, oldest first.
#
# Every row counts, `missed` included: a `missed` row is written by a LIVE
# scheduler (the 96 booked at 11:08:21 on 2026-12-11 are the coordinator noticing
# its own downtime), so it ends an absence but can never start one - the window
# still begins at the last real execution. Excluding them would push the measured
# end 2 minutes late, to the first claim after the catch-up, and disagree with
# every other record of the incident. One statement, no window functions; the
# conversion is done by sqlite so no shell date parsing enters the hot path, and
# the read is bounded to LOOKBACK_DAYS so a 5-minute cron stays cheap.
ledger_activity() {
  local db bin sql
  db=$(host_path "${1:-}")
  sql="select cast(strftime('%s', coalesce(finished_at, started_at, claimed_at)) as integer)
from executions
where cast(strftime('%s', claimed_at) as integer) >= cast(strftime('%s', 'now') as integer) - $((LOOKBACK_DAYS * 86400))
order by 1;"
  bin=$(command -v sqlite3 2>/dev/null)
  if [ -n "${bin:-}" ]; then
    "$bin" -readonly -noheader "$db" "$sql" 2>/dev/null </dev/null | tr -d '\r'
    return 0
  fi
  command -v python3 >/dev/null 2>&1 || return 3
  python3 - "$db" "$((LOOKBACK_DAYS * 86400))" <<'PY' 2>/dev/null || return 3
import sqlite3, sys, time
db, lookback = sys.argv[1], int(sys.argv[2])
q = ("select cast(strftime('%s', coalesce(finished_at, started_at, claimed_at)) as integer) "
     "from executions where cast(strftime('%s', claimed_at) as integer) >= ? order by 1")
con = sqlite3.connect(db)
try:
    for (v,) in con.execute(q, (int(time.time()) - lookback,)):
        if v is not None:
            print(int(v))
finally:
    con.close()
PY
}

# When the running gateway started, from its own pid file (`start_time` is
# epoch centiseconds). Empty when there is no pid file or it cannot be read -
# the absence is still a fact without it, it just cannot be told apart from a
# gateway that was up and idle.
gateway_start() {
  local pidf v
  # The root home first: the pid file records the gateway process, which is one
  # per host, not one per profile.
  for pidf in "$HERMES_ROOT/gateway.pid" "$HERMES_HOME_DIR/gateway.pid"; do
    [ -f "$pidf" ] || continue
    v=$(tr -d '\r\n' <"$pidf" 2>/dev/null | sed -n 's/.*"start_time"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p')
    case "${v:-}" in ''|*[!0-9]*) continue ;; esac
    printf '%s' "$((v / 100))"
    return 0
  done
  return 0
}

# Sleep/wake pairs as "<start-epoch> <wake-epoch>" (S records). Same parser as
# gap_lines, different output shape: the absence measurement subtracts these from
# an OS-up window, so it needs epochs, not formatted lines.
sleep_epochs() {
  local pairs se we
  pairs=$(sleep_pairs_epochs) || return 3
  [ -n "$pairs" ] || return 0
  while IFS=$'\t' read -r se we; do
    [ -n "${se:-}" ] && [ -n "${we:-}" ] || continue
    printf 'S %s %s\n' "$se" "$we"
  done <<<"$pairs"
}

# Scheduler-absence bullets for one day, as plain text.
#
# Sets SCHED_READ (execution rows read), SCHED_DBS (ledgers read) and SCHED_NOTE
# (why nothing could be measured, empty when it could). Returns 0 always: this
# runs from cron every tick, so "could not look" is a recorded answer, not a
# nonzero exit.
SCHED_READ=0
SCHED_DBS=0
SCHED_NOTE=""
sched_gaps() {
  local want="${1:-}" windows homes db raw act in f gaps boot gw now_epoch
  SCHED_READ=0; SCHED_DBS=0; SCHED_NOTE=""
  now_epoch="${HOSTAVAIL_NOW:-}"
  case "$now_epoch" in ''|*[!0-9]*) now_epoch=$(date +%s) ;; esac
  in=$(mktemp 2>/dev/null) || { SCHED_NOTE="mktemp failed"; return 0; }
  act=$(mktemp 2>/dev/null) || { rm -f "$in"; SCHED_NOTE="mktemp failed"; return 0; }
  homes=$(ledger_dbs "$HERMES_ROOT")
  if [ -z "${homes:-}" ]; then
    SCHED_NOTE="no cron execution ledger under $HERMES_ROOT"
    rm -f "$in" "$act"; return 0
  fi
  while read -r db; do
    [ -n "${db:-}" ] || continue
    SCHED_DBS=$((SCHED_DBS + 1))
    raw=$(ledger_activity "$db") || { SCHED_NOTE="the execution ledger could not be read"; rm -f "$in" "$act"; return 0; }
    [ -n "${raw:-}" ] && printf '%s\n' "$raw" >>"$act"
  done <<<"$homes"
  SCHED_READ=$(grep -c . "$act" 2>/dev/null || printf '0')
  case "${SCHED_READ:-0}" in ''|*[!0-9]*) SCHED_READ=0 ;; esac
  if ! windows=$(host_windows); then
    SCHED_NOTE="no Kernel-General start event in the System log, so an absence cannot be told apart from the box being off"
    rm -f "$in" "$act"; return 0
  fi
  printf '%s\n' "$windows" >"$in"
  boot=$(printf '%s\n' "$windows" | awk '$1=="B" {print $2; exit}')
  if ! sleep_epochs >>"$in"; then
    SCHED_NOTE="the sleep/wake event log could not be read, so OS-up time cannot be computed"
    rm -f "$in" "$act"; return 0
  fi
  sort -n -u "$act" 2>/dev/null | awk '{print "A " $1}' >>"$in"
  gw=$(gateway_start)
  [ -n "${gw:-}" ] || gw=0
  printf 'G %s\n' "$gw" >>"$in"
  printf 'N %s\n' "$now_epoch" >>"$in"
  gaps=$(awk -v min="$MIN_SCHED_GAP" '
    $1 == "B" { boot = $2 + 0; next }
    $1 == "S" { ns++; ss[ns] = $2 + 0; se[ns] = $3 + 0; next }
    $1 == "D" { nd++; ds[nd] = $2 + 0; de[nd] = $3 + 0; next }
    $1 == "G" { gw = $2 + 0; next }
    $1 == "N" { now = $2 + 0; next }
    $1 == "A" { na++; act[na] = $2 + 0; next }
    END {
      # Candidate windows: every run of consecutive executions further apart than
      # the floor, plus boot -> first execution after it (which is the whole point:
      # after a reboot the previous execution can be hours older than the boot).
      m = 0
      for (i = 2; i <= na; i++)
        if (act[i] - act[i-1] > min) { m++; ws[m] = act[i-1]; we[m] = act[i] }
      if (boot > 0) {
        for (i = 1; i <= na; i++) if (act[i] > boot) {
          if (act[i] - boot > min) { m++; ws[m] = boot; we[m] = act[i] }
          break
        }
      }
      # Merge overlaps, so a window is never reported twice.
      for (i = 2; i <= m; i++) {
        v = ws[i]; w = we[i]
        for (j = i - 1; j >= 1 && ws[j] > v; j--) { ws[j+1] = ws[j]; we[j+1] = we[j] }
        ws[j+1] = v; we[j+1] = w
      }
      k = 0
      for (i = 1; i <= m; i++) {
        # Overlap, not just containment: a boot->first window usually sits inside
        # the last-execution->first window, and comparing starts alone reports
        # that absence twice (measured: the 8-hour blackout printed as 8h04m and
        # as 7h58m in the same block).
        if (k > 0 && ws[i] <= wr[k]) { if (we[i] > wr[k]) wr[k] = we[i] }
        else { k++; wl[k] = ws[i]; wr[k] = we[i] }
      }
      # A gap that has NOT closed: nothing has run for longer than the floor and
      # nothing followed it. It is marked live so the caller words it as "absent
      # now, since HH:MM" and re-reports it on every tick - a closed gap is
      # announced once and then stays in the report, which is the difference
      # between a pager and the noise it was built to replace.
      if (na > 0 && now > 0 && now - act[na] > min) {
        k++; wl[k] = act[na]; wr[k] = now; live[k] = 1
      }
      # OS-up time inside each window: length minus the measured sleeps and the
      # time the box was off. A window that is all sleep or all downtime is the
      # other detector is job - it must not be named here as a scheduler fault.
      for (i = 1; i <= k; i++) {
        up = wr[i] - wl[i]
        for (j = 1; j <= ns; j++) { o = (wr[i] < se[j] ? wr[i] : se[j]) - (wl[i] > ss[j] ? wl[i] : ss[j]); if (o > 0) up -= o }
        for (j = 1; j <= nd; j++) { o = (wr[i] < de[j] ? wr[i] : de[j]) - (wl[i] > ds[j] ? wl[i] : ds[j]); if (o > 0) up -= o }
        if (up > min) printf "%d %d %d %d %d\n", wl[i], wr[i], up, boot, (live[i] == 1 ? 1 : 0)
      }
    }
  ' "$in")
  rm -f "$in" "$act"
  [ -n "${gaps:-}" ] || return 0
  local s e up b live
  while read -r s e up b live; do
    [ -n "${e:-}" ] || continue
    if [ "${live:-0}" = 1 ] && [ "$want" = "$(date -d "@$now_epoch" +%F 2>/dev/null)" ]; then
      # A gap that is still open: reported on every tick with a duration that
      # grows, so it cannot be mistaken for the once-per-gap line below.
      printf -- '- Scheduler absent NOW since %s %s (%s and counting, %s of it with the OS up): no execution row in any profile ledger since then.\n' \
        "$(date -d "@$s" '+%Y-%m-%d %H:%M')" "$TZNAME" \
        "$(printf '%dh %02dm' $(((now_epoch - s) / 3600)) $((((now_epoch - s) % 3600) / 60)))" \
        "$(printf '%dh %02dm' $((up / 3600)) $(((up % 3600) / 60)))"
      continue
    fi
    [ "$(date -d "@$e" +%F 2>/dev/null)" = "$want" ] || continue
    printf -- '- Scheduler absent %s -> %s %s (%s with the OS up and no execution in any profile'"'"'s ledger, and no sleep event covers it).\n' \
      "$(date -d "@$s" '+%Y-%m-%d %H:%M')" "$(date -d "@$e" '+%Y-%m-%d %H:%M')" "$TZNAME" \
      "$(printf '%dh %02dm' $((up / 3600)) $(((up % 3600) / 60)))"
    # Name the mechanism when the gateway itself is the late arrival: that is the
    # difference between a scheduler fault and a host nobody logged into.
    if [ -n "${gw:-}" ] && [ "$gw" -gt 0 ] && [ "$gw" -ge "$s" ] && [ "$gw" -le "$e" ] && [ "$b" -gt 0 ]; then
      printf -- '- The gateway started %s, %s after the host booted at %s: this host starts it from a logon Startup item, so a reboot that nobody logs into idles the whole schedule until someone does (see POLICY "Host availability").\n' \
        "$(date -d "@$gw" '+%Y-%m-%d %H:%M:%S')" \
        "$(printf '%dh %02dm' $(((gw - b) / 3600)) $((((gw - b) % 3600) / 60)))" \
        "$(date -d "@$b" '+%Y-%m-%d %H:%M:%S')"
    fi
  done <<<"$gaps"
  return 0
}

# The negative half: "nothing was named" must carry its denominator, and
# "could not look" must be a different answer entirely.
sched_negative() {
  local day="${1:-}"
  if [ -n "$SCHED_NOTE" ]; then
    printf -- '- Scheduler absence not measured for %s: %s (%s execution row(s) read from %s ledger(s)).\n' \
      "$day" "$SCHED_NOTE" "$SCHED_READ" "$SCHED_DBS"
  else
    printf -- '- No scheduler absence longer than %s ended on %s (%s execution row(s) read from %s ledger(s); the OS was up for the rest).\n' \
      "$(printf '%dm' $((MIN_SCHED_GAP / 60)))" "$day" "$SCHED_READ" "$SCHED_DBS"
  fi
}

# Rewrite the section in place, or do nothing when it is already byte-identical
# (so a 15-minute watchdog tick does not churn the file's mtime), or append it
# when the report predates this mechanism.
write_section() {
  local block="$1" tmp
  [ -f "$REPORT" ] || return 1
  grep -qF -- "$BEGIN" "$REPORT" || {
    { printf '\n'; cat "$block"; } >>"$REPORT"
    return 0
  }
  tmp=$(mktemp 2>/dev/null) || return 1
  if awk -v b="$BEGIN" -v e="$END" -v blk="$block" '
       $0 == b { while ((getline l < blk) > 0) print l; close(blk); skip = 1; next }
       skip && $0 == e { skip = 0; next }
       skip { next }
       { print }
     ' "$REPORT" >"$tmp" && ! cmp -s "$tmp" "$REPORT"; then
    cat "$tmp" >"$REPORT"
  fi
  rm -f "$tmp"
}

# gap_lines sets EVENT_COUNT, and a command substitution would run it in a
# subshell and lose that - so the bullets go through a temp file instead. The
# sleep half is skipped for --print-scheduler: it costs two `date` calls per gap
# to format lines nobody asked for, and the watchdog runs both modes every tick.
GAPS=""
LINES=""
READ=0
if [ "$MODE" != printsched ]; then
  GAPS=$(mktemp 2>/dev/null) || exit 0
  if ! gap_lines "$DAY" >"$GAPS"; then
    rm -f "$GAPS"
    exit 0                     # log unreadable: say nothing, record nothing
  fi
  READ=$EVENT_COUNT
  LINES=$(cat "$GAPS")
  rm -f "$GAPS"
fi

# The scheduler half. Run in this shell with a redirect (not `$(...)`): sched_gaps
# sets SCHED_READ/SCHED_DBS/SCHED_NOTE, and a subshell would throw them away and
# leave the negative line claiming it read nothing.
SCHED_LINES=""
SCHEDOUT=$(mktemp 2>/dev/null) || SCHEDOUT=""
if [ -n "$SCHEDOUT" ]; then
  sched_gaps "$DAY" >"$SCHEDOUT"
  SCHED_LINES=$(cat "$SCHEDOUT")
  rm -f "$SCHEDOUT"
else
  SCHED_NOTE="mktemp failed"
fi
SCHED_NEG=$(sched_negative "$DAY")

if [ "$MODE" = printsched ]; then
  [ -n "$SCHED_LINES" ] || exit 0
  printf '%s\n' "$SCHED_LINES"
  exit 0
fi

if [ "$MODE" = print ]; then
  [ -n "$LINES" ] && printf '%s\n' "$LINES"
  [ -n "$SCHED_LINES" ] && printf '%s\n' "$SCHED_LINES"
  exit 0
fi

# --report: the machine section. It always exists once a report does, so "no gap
# today" is an auditable result rather than indistinguishable from "nobody
# checked"; the count of events actually read is what lets tomorrow's reader
# trust that silence.
mkdir -p "$REPORT_DIR" 2>/dev/null || true
BLOCK=$(mktemp 2>/dev/null) || exit 0
{
  printf '%s\n' "$BEGIN"
  printf '## Host availability\n\n'
  if [ -n "$LINES" ]; then
    printf '%s\n' "$LINES"
  elif [ "$READ" -gt 0 ]; then
    printf -- '- No host sleep longer than %s woke on %s (%s sleep/wake event(s) read from the System log).\n' \
      "$(printf '%dh' $((MIN_GAP / 3600)))" "$DAY" "$READ"
  else
    printf -- '- No Power-Troubleshooter wake event in the System log (0 read), so %s has no measured gap.\n' "$DAY"
  fi
  if [ -n "$SCHED_LINES" ]; then
    printf '%s\n' "$SCHED_LINES"
  else
    printf '%s\n' "$SCHED_NEG"
  fi
  printf '\n%s\n' "$END"
} >"$BLOCK"

if [ -f "$REPORT" ]; then
  write_section "$BLOCK"
else
  # No report yet: print the gap so the caller can carry it (the watchdog says it
  # in its own message, chief-morning quotes it in the brief it is about to
  # write). Silence here would be the bug this script exists to remove.
  [ -n "$LINES" ] && printf '%s\n' "$LINES"
  [ -n "$SCHED_LINES" ] && printf '%s\n' "$SCHED_LINES"
fi
rm -f "$BLOCK"
exit 0
