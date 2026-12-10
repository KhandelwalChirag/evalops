#!/usr/bin/env bash
# evening-section: own the ONE "## Evening sync <HH:MM>" section of a daily report.
#
# Why this exists (t_b04e16d6): `chief-evening` fired once a day with
# `catch_up: false`, so a host asleep at 18:00 simply lost the evening sync
# (2026-12-08: three days booked `missed (skipped, catch-up off)`). Giving the
# job a second daily attempt is only safe if a second run cannot write a second
# evening: `ops/prompts/chief-evening.md` step 5 used to say "update the report
# with an Evening section" - an append - so the 21:00 run would have added a
# second `## Evening sync` heading beside the 18:00 one and the day would carry
# two contradictory evenings.
#
# So the section is owned mechanically instead of by prompt prose. This script
# replaces an existing evening section IN PLACE, appends one only when the report
# has none, collapses duplicates if it ever finds them, and touches nothing else:
# every other byte of the report is copied through unchanged and the
# machine-owned `## Host availability` block (`ops/bin/host-availability.sh`,
# marker-delimited) never falls inside the replaced range and is verified
# byte-identical before anything is written.
#
# What it deliberately does NOT do: it never creates the report. POLICY
# "Host availability" item 2 says nothing but the brief may create
# ops/reports/daily/<day>.md - `chief-morning` step 0 treats an existing report
# as "already written" and stops, and the watchdog's dead-man switch reads its
# absence as "no digest today", so a machine-created stub would silently cancel
# that day's brief. When the report is missing this exits 3 and writes nothing.
#
# Usage:
#   ops/bin/evening-section.sh --report ops/reports/daily/2026-12-10.md \
#       --time 18:28 --body /tmp/evening.md
#   ... | ops/bin/evening-section.sh --report <path>     # body on stdin
#
# The body is the section CONTENT only, without the heading: `###` and lower are
# fine, a line starting with `## ` is refused (it would end the section and make
# the next run's replace ambiguous), and so is anything carrying the
# host-availability markers.
#
# Exit: 0 written (or already identical), 2 usage, 3 report missing (never
# created), 4 body refused, 5 verification failed (report left untouched).
# Acceptance test: ops/bin/test-evening-section.
set -uo pipefail

PROG=evening-section
HOST_BEGIN='<!-- host-availability:begin'
HOST_END='<!-- host-availability:end'

die() { local code="$1"; shift; printf '%s: %s\n' "$PROG" "$*" >&2; exit "$code"; }

REPORT=""
TIME=""
BODY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --report)  shift; REPORT="${1:-}" ;;
    --report=*) REPORT="${1#*=}" ;;
    --time)    shift; TIME="${1:-}" ;;
    --time=*)  TIME="${1#*=}" ;;
    --body)    shift; BODY="${1:-}" ;;
    --body=*)  BODY="${1#*=}" ;;
    -h|--help) sed -n '1,50p' "$0"; exit 0 ;;
    *) die 2 "unknown argument: $1" ;;
  esac
  shift
done

[ -n "$REPORT" ] || die 2 "--report <path> is required"
if [ -z "$TIME" ]; then TIME=$(date +%H:%M); fi
printf '%s' "$TIME" | grep -Eq '^([01][0-9]|2[0-3]):[0-5][0-9]$' ||
  die 2 "--time must be HH:MM, got [$TIME]"
if [ ! -e "$REPORT" ]; then
  die 3 "report not found: $REPORT - this script never creates it (POLICY 'Host availability' item 2: only the brief may create that file)"
fi
[ -f "$REPORT" ] || die 3 "not a regular file: $REPORT"

TMPD=$(mktemp -d "${TMPDIR:-/tmp}/evensect.XXXXXX") || die 5 "mktemp failed"
# Native spelling before a native tool reads it: under git-bash the MSYS mount
# /tmp is not spelled the same way to every binary in the pipeline.
if command -v cygpath >/dev/null 2>&1; then NT=$(cygpath -m "$TMPD"); else NT=$TMPD; fi
trap 'rm -rf "$TMPD"' EXIT

BODY_RAW="$NT/body.raw"
if [ -n "$BODY" ]; then
  [ -f "$BODY" ] || die 4 "body file not found: $BODY"
  cat "$BODY" >"$BODY_RAW" || die 4 "cannot read body file: $BODY"
else
  cat >"$BODY_RAW" || die 4 "cannot read body from stdin"
fi
if [ ! -s "$BODY_RAW" ]; then die 4 "body is empty - an evening section with no content is not worth writing"; fi

# The body may not carry anything this script owns: a top-level heading would be
# mistaken for the end of the section on the next run, and the host-availability
# markers below belong to host-availability.sh.
BAD=$(awk -v hb="$HOST_BEGIN" -v he="$HOST_END" '
  $0 ~ /^## / { print "a top-level heading: " $0; exit }
  index($0, hb) == 1 { print "the host-availability begin marker: " $0; exit }
  index($0, he) == 1 { print "the host-availability end marker: " $0; exit }
' "$BODY_RAW")
[ -z "$BAD" ] || die 4 "body carries a line this script owns: $BAD (use ### or lower; the heading and the host-availability block are not yours)"

# The block: heading, one blank line, the body, one blank line - so the next
# section heading in the report stays separated by exactly one blank line.
BLOCK="$NT/block"
awk -v time="$TIME" '
  { L[++n] = $0 }
  END {
    while (n > 0 && L[n] ~ /^[[:space:]]*$/) n--
    if (n == 0) exit 9
    printf "## Evening sync %s\n\n", time
    for (i = 1; i <= n; i++) print L[i]
    printf "\n"
  }
' "$BODY_RAW" >"$BLOCK" || die 4 "body has no content lines"

OUT="$NT/out"
STAT="$NT/stat"
awk -v blockfile="$BLOCK" -v hostbegin="$HOST_BEGIN" -v statfile="$STAT" '
  BEGIN { bn = 0; while ((getline line < blockfile) > 0) B[++bn] = line; close(blockfile) }
  { L[++n] = $0 }
  END {
    out = 0; done = 0; dropped = 0; i = 1
    while (i <= n) {
      if (L[i] ~ /^## Evening sync( |$)/) {
        # Replace the first evening section with our block; drop any duplicate
        # outright. Either way the range stops at the next top-level heading or
        # at the host-availability marker, so the machine-owned block is never
        # swallowed.
        if (!done) { for (k = 1; k <= bn; k++) O[++out] = B[k]; done = 1 }
        i++
        while (i <= n) {
          if (L[i] ~ /^## / && L[i] !~ /^## Evening sync( |$)/) break
          if (index(L[i], hostbegin) == 1) break
          dropped++
          i++
        }
        continue
      }
      O[++out] = L[i]
      i++
    }
    if (!done) {
      while (out > 0 && O[out] ~ /^[[:space:]]*$/) out--
      if (out > 0) O[++out] = ""
      for (k = 1; k <= bn; k++) O[++out] = B[k]
    }
    for (j = 1; j <= out; j++) print O[j]
    printf "%d %d\n", done, dropped > statfile
  }
' "$REPORT" >"$OUT" || die 5 "transform failed - report untouched"

read -r REPLACED DROPPED <"$STAT" 2>/dev/null || { REPLACED=0; DROPPED=0; }

# Verify before installing: exactly one evening heading, and the
# host-availability block byte-identical. A near-miss here is a report nobody
# can audit, so the original wins.
SECTIONS=$(grep -c '^## Evening sync' "$OUT" 2>/dev/null)
[ "$SECTIONS" = "1" ] || die 5 "refusing to write: output carries $SECTIONS evening sections (report untouched)"

extract_ha() {
  awk -v b="$HOST_BEGIN" -v e="$HOST_END" '
    index($0, b) == 1 { f = 1 }
    f { print }
    f && index($0, e) == 1 { f = 0 }
  ' "$1"
}
HA_BEFORE=$(extract_ha "$REPORT" | sha256sum | cut -d" " -f1)
HA_AFTER=$(extract_ha "$OUT" | sha256sum | cut -d" " -f1)
[ "$HA_BEFORE" = "$HA_AFTER" ] ||
  die 5 "refusing to write: the host-availability block would change ($HA_BEFORE -> $HA_AFTER)"

if cmp -s "$REPORT" "$OUT"; then
  ACTION=unchanged
else
  ACTION=replaced
  [ "$REPLACED" = "1" ] || ACTION=appended
  cat "$OUT" >"$REPORT" || die 5 "write failed: $REPORT"
fi

printf '%s: %s report=%s time=%s sections=1 dropped=%s\n' \
  "$PROG" "$ACTION" "$REPORT" "$TIME" "$DROPPED"
