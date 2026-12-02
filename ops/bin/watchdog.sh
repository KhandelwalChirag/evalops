#!/usr/bin/env bash
# Benchy watchdog: silent when healthy, prints only state changes.
set -uo pipefail
cd /c/Users/hkhan/evalops 2>/dev/null || exit 0
[ -f ops/STOP ] && exit 0

STATE="C:/Users/hkhan/AppData/Local/hermes/cache/benchy-watchdog.state"
msg=""
add() { msg="${msg}$1"$'\n'; }

# Docker Desktop / WSL daemon
if ! wsl bash -lc 'docker version >/dev/null 2>&1'; then
  cmd.exe /c start "" "C:\Program Files\Docker\Docker\Docker Desktop.exe" >/dev/null 2>&1
  ok=0
  for _ in $(seq 1 30); do
    sleep 3
    if wsl bash -lc 'docker version >/dev/null 2>&1'; then ok=1; break; fi
  done
  if [ "$ok" = 1 ]; then add "Docker was down; started it."; else add "Docker is down and did not start within 90s."; fi
fi

# Latest master CI
ci=$(gh run list --branch master --limit 1 --json status,conclusion,displayTitle --jq '.[0] | "\(.status) \(.conclusion // "-") \(.displayTitle)"' 2>/dev/null)
case "$ci" in
  *"completed failure"*) add "master CI is red: ${ci}" ;;
esac

# Queue pump — respect the running cap from ops/BUDGET.md (5 running cards).
# --max passes the remaining headroom: without it a single pass spawns every
# ready card at once, so completing one parent can burst the board from 3 to 7
# (observed 19:03 when t_1abbc407 completed and released three children).
running=$(hermes kanban list --status running 2>/dev/null | grep -c '^●')
running=${running:-0}
if [ "$running" -lt 5 ]; then
  spawned=$(hermes kanban dispatch --max "$((5 - running))" 2>/dev/null | awk '/^Spawned:/ {print $2}')
  if [ "${spawned:-0}" != "0" ]; then add "Dispatched ${spawned} queued card(s)."; fi
fi

# Daily digest dead-man switch
hour=$(date +%H)
day=$(date +%F)
if [ "$((10#$hour))" -ge 7 ] && [ ! -f "ops/reports/daily/${day}.md" ]; then
  add "Daily digest missing for ${day}."
fi

# Disk headroom
avail_kb=$(df -Pk /c 2>/dev/null | awk 'NR==2 {print $4}')
if [ -n "${avail_kb:-}" ] && [ "$avail_kb" -lt 5242880 ]; then
  add "Low disk: $((avail_kb / 1024 / 1024)) GB free on C:."
fi

if [ -n "$msg" ]; then
  # Signature without trailing newlines, so it compares equal to $(cat ...).
  sig="$(printf '%s' "$msg")"
  if [ "$(cat "$STATE" 2>/dev/null)" != "$sig" ]; then
    printf '%s' "$sig" > "$STATE"
    # State dedupe uses the bare message; the printed copy is dated so a delivery
    # that queues behind a busy chat is readable as "this is what it was at 17:16".
    printf '%s\n(checked %s)\n' "${msg%$'\n'}" "$(date '+%Y-%m-%d %H:%M')"
  fi
else
  rm -f "$STATE"
fi
