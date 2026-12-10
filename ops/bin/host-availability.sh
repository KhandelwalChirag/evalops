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
# Usage:
#   ops/bin/host-availability.sh                  # = --report <today>
#   ops/bin/host-availability.sh --report <day>   # (re)write the day's section
#   ops/bin/host-availability.sh --print <day>    # print the day's lines, write nothing
#
# A gap belongs to the day it WOKE on: that is the day that lost the runs.
#
# Env (all optional, all used by the acceptance suite):
#   HOSTAVAIL_MIN_GAP     seconds, default 7200 (2 h)
#   HOSTAVAIL_WEVTUTIL    command that reads the System log; default wevtutil
#   HOSTAVAIL_OPS_ROOT    repo root holding ops/reports/daily (else derived)
#   HOSTAVAIL_MAX_EVENTS  how many wake events to read, default 50
#
# Contract: exit 0 whenever the answer is "no gap" or "cannot read the log" -
# an unreadable event log is not a crash, and this runs from cron every tick.
# Acceptance test: ops/bin/test-watchdog-host.
set -uo pipefail

MIN_GAP="${HOSTAVAIL_MIN_GAP:-7200}"
WEVTUTIL_CMD="${HOSTAVAIL_WEVTUTIL:-wevtutil}"
MAX_EVENTS="${HOSTAVAIL_MAX_EVENTS:-50}"
MODE=report
DAY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --print)  MODE=print ;;
    --report) MODE=report ;;
    --day)    shift; DAY="${1:-}" ;;
    --print=*)  MODE=print;  DAY="${1#*=}" ;;
    --report=*) MODE=report; DAY="${1#*=}" ;;
    # A bare YYYY-MM-DD is the day, so `--print 2026-12-10` reads the way the
    # usage block does. Anything else is a typo worth failing loudly: this runs
    # from cron, and a silently-ignored argument would write the wrong day.
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) DAY="$1" ;;
    *) printf 'host-availability: unknown argument %s (try --print|--report [day])\n' "$1" >&2; exit 2 ;;
  esac
  shift
done
[ -n "$DAY" ] || DAY=$(date +%F)

case "$MIN_GAP" in ''|*[!0-9]*) MIN_GAP=7200 ;; esac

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

# One bullet per gap that WOKE on the requested day, as plain text (the caller
# adds the markdown). RFC3339 UTC in, local human time out: the report is read in
# the host's own timezone, and the UTC values stay in the line so an entry can be
# cross-checked against the event log without converting anything.
#
# Sets EVENT_COUNT (pairs read) and returns 3 when the log could not be read, so
# the caller can stay silent instead of recording a gap-free day it never saw.
EVENT_COUNT=0
gap_lines() {
  local want="${1:-}" pairs s w se we gap wd h m
  EVENT_COUNT=0
  pairs=$(event_pairs) || return 3
  [ -n "$pairs" ] || return 0
  while IFS=$'\t' read -r s w; do
    [ -n "${s:-}" ] && [ -n "${w:-}" ] || continue
    se=$(date -u -d "$s" +%s 2>/dev/null) || continue
    we=$(date -u -d "$w" +%s 2>/dev/null) || continue
    [ -n "${se:-}" ] && [ -n "${we:-}" ] || continue
    EVENT_COUNT=$((EVENT_COUNT + 1))
    gap=$((we - se))
    [ "$gap" -gt "$MIN_GAP" ] || continue
    wd=$(date -d "@$we" +%F 2>/dev/null) || continue
    [ "$wd" = "$want" ] || continue
    h=$((gap / 3600)); m=$(((gap % 3600) / 60))
    printf -- '- Host asleep %s -> %s %s (%dh %02dm): no cron fire could run in that window (Power-Troubleshooter id 1; sleep %s, wake %s).\n' \
      "$(date -d "@$se" '+%Y-%m-%d %H:%M')" "$(date -d "@$we" '+%Y-%m-%d %H:%M')" \
      "$TZNAME" "$h" "$m" "$s" "$w"
  done <<<"$pairs"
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
# subshell and lose that - so the bullets go through a temp file instead.
GAPS=$(mktemp 2>/dev/null) || exit 0
if ! gap_lines "$DAY" >"$GAPS"; then
  rm -f "$GAPS"
  exit 0                     # log unreadable: say nothing, record nothing
fi
READ=$EVENT_COUNT
LINES=$(cat "$GAPS")
rm -f "$GAPS"

if [ "$MODE" = print ]; then
  [ -n "$LINES" ] || exit 0
  printf '%s\n' "$LINES"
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
  printf '\n%s\n' "$END"
} >"$BLOCK"

if [ -f "$REPORT" ]; then
  write_section "$BLOCK"
else
  # No report yet: print the gap so the caller can carry it (the watchdog says it
  # in its own message, chief-morning quotes it in the brief it is about to
  # write). Silence here would be the bug this script exists to remove.
  [ -n "$LINES" ] && printf '%s\n' "$LINES"
fi
rm -f "$BLOCK"
exit 0
