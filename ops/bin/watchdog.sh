#!/usr/bin/env bash
# Benchy watchdog: silent when healthy, prints only state changes.
set -uo pipefail

# The shared toolchain lives at the repo root; WATCHDOG_ROOT is overridable so
# ops/bin/test-watchdog-venv can drive the probe against scratch roots.
WATCHDOG_ROOT="${WATCHDOG_ROOT:-/mnt/c/Users/hkhan/evalops}"
VENV_BROKEN='Shared .venv is broken (no working .venv/bin/python); rebuild it only from a dedicated ops task (POLICY §Shared toolchain) — cards must not delete or --clear it.'

# Run a snippet against the shared venv on whichever side of the Windows/WSL
# boundary this script was started from: cron runs it in git-bash, where the
# Linux interpreter has to be reached through wsl.
venv_sh() {
  if [ -n "${WSL_DISTRO_NAME:-}" ] || [ -d /mnt/c ]; then bash -c "$1"
  else wsl bash -lc "$1"; fi
}

# Healthy means the editable install works, not just that the directory shape
# exists: the 2026-12-02 breakage had pyvenv.cfg and no bin/ at all, and a
# half-rebuilt venv can have a python that cannot `import benchy`. Detect only:
# this function never writes inside the venv (POLICY §Shared toolchain).
venv_probe() {
  local py="$WATCHDOG_ROOT/.venv/bin/python"
  venv_sh "test -x '$py' && '$py' -c 'import benchy'" >/dev/null 2>&1
}

# `--probe-only` runs just the venv check and reports it; ops/bin/test-watchdog-venv
# drives this so no docker/gh/dispatch side effect fires during the test.
if [ "${1:-}" = "--probe-only" ]; then
  if venv_probe; then exit 0; fi
  printf '%s\n' "$VENV_BROKEN"
  exit 1
fi

# Sourced by a test: expose the helpers above and run no checks.
if [ "${BASH_SOURCE[0]}" != "$0" ]; then return 0; fi

msg=""
add() { msg="${msg}$1"$'\n'; }

# Benchy API/worker: start it after a reboot or crash. Health is cheap; the
# nohup/setsid child must outlive this WSL invocation.
api_check() {
  if ! wsl bash -lc 'cd /mnt/c/Users/hkhan/evalops && .venv/bin/benchy health --json >/dev/null 2>&1'; then
    wsl bash -lc 'cd /mnt/c/Users/hkhan/evalops && setsid nohup .venv/bin/benchy up >/tmp/benchy-up.log 2>&1 < /dev/null &' >/dev/null 2>&1
    sleep 4
    if wsl bash -lc 'cd /mnt/c/Users/hkhan/evalops && .venv/bin/benchy health --json >/dev/null 2>&1'; then
      add "Benchy API was down; started it."
    else
      add "Benchy API is down and did not start (see /tmp/benchy-up.log)."
    fi
  fi
}

# `--api-only` runs just the API check and prints the messages it would add;
# ops/bin/test-watchdog-venv drives it with a stub `wsl` earlier on PATH, so the
# suite touches no real Docker, WSL venv, state file or live API. It sits above
# the git-bash `cd` so the suite can drive it from inside WSL.
if [ "${1:-}" = "--api-only" ]; then
  api_check
  printf '%s' "$msg"
  exit 0
fi

cd /c/Users/hkhan/evalops 2>/dev/null || exit 0
[ -f ops/STOP ] && exit 0

STATE="${WATCHDOG_STATE:-C:/Users/hkhan/AppData/Local/hermes/cache/benchy-watchdog.state}"

# Report a broken venv instead of letting every interpreter-backed check
# misread it (a missing python used to surface as "Benchy API is down").
venv_ok=0
if venv_probe; then venv_ok=1; else add "$VENV_BROKEN"; fi

# Docker Desktop / WSL daemon. Skipped while the venv is broken: `benchy up`
# runs from that interpreter, so starting Docker would only hard-fail.
if [ "$venv_ok" = 1 ] && ! wsl bash -lc 'docker version >/dev/null 2>&1'; then
  cmd.exe /c start "" "C:\Program Files\Docker\Docker\Docker Desktop.exe" >/dev/null 2>&1
  ok=0
  for _ in $(seq 1 30); do
    sleep 3
    if wsl bash -lc 'docker version >/dev/null 2>&1'; then ok=1; break; fi
  done
  if [ "$ok" = 1 ]; then add "Docker was down; started it."; else add "Docker is down and did not start within 90s."; fi
fi

# Benchy API/worker. Skipped while the venv is broken: a missing interpreter
# used to surface as "Benchy API is down", which is misleading.
if [ "$venv_ok" = 1 ]; then api_check; fi

# Latest master CI, distinguished three ways: not run yet, cannot run (billing or
# workflow startup), or a real failure. Reporting all three as "red" sent the chief
# chasing the 2026-12-02 billing wall as if it were a test regression.
git fetch -q origin master 2>/dev/null || true
head_short=$(git rev-parse --short origin/master 2>/dev/null || git rev-parse --short HEAD 2>/dev/null || echo "")
# A disabled workflow explains "no run on the current head" far better than the
# run list does: on 2026-12-02 the ci workflow sat in `disabled_manually` while
# every agent assumed the billing wall was the only reason nothing ran.
wf_state=$(gh api repos/KhandelwalChirag/evalops/actions/workflows   --jq '[.workflows[] | select(.path == ".github/workflows/ci.yml") | .state][0] // "unknown"' 2>/dev/null)
ci=$(gh run list --branch master --limit 1 \
  --json databaseId,status,conclusion,displayTitle,headSha \
  --jq '.[0] | "\(.databaseId)|\(.status)|\(.conclusion // "-")|\(.headSha[0:7])|\(.displayTitle)"' 2>/dev/null)
if [ -n "${wf_state:-}" ] && [ "$wf_state" != "active" ]; then
  add "master CI workflow is ${wf_state} - no run can start ('gh workflow enable ci.yml')"
elif [ -n "${ci:-}" ]; then
  IFS='|' read -r run_id run_status run_conc run_sha run_title <<< "$ci"
  if [ -n "${run_sha:-}" ] && [ -n "${head_short:-}" ] && [ "$run_sha" != "$head_short" ]; then
    add "master CI has not run on the current head ($head_short); latest run is $run_sha ($run_status/$run_conc)"
  elif [ "${run_conc:-}" = "failure" ]; then
    jobs_started=$(gh run view "$run_id" --json jobs --jq '[.jobs[] | (.steps | length)] | add' 2>/dev/null)
    if [ "${jobs_started:-1}" = "0" ]; then
      add "master CI cannot run: no job started on $run_sha (billing or workflow startup) - $run_title"
    else
      add "master CI is red: $run_sha $run_title"
    fi
  fi
fi

# Orphaned task worktrees block the dispatcher. `git worktree add <dir>` refuses
# when <dir> already exists, the worker retries, and after two failures the card
# auto-blocks (t_3eec7ff3 and t_d7eba5a1 both died this way on 2026-12-04). A dir
# whose .git file does not resolve cannot be a live worktree -- git itself refuses
# to operate on it -- so move it aside rather than delete it, and let the next
# dispatch recreate it.
if [ -d .worktrees ]; then
  moved=0
  for d in .worktrees/*/; do
    [ -e "$d/.git" ] || continue
    if ! git -C "$d" rev-parse --git-dir >/dev/null 2>&1; then
      dest=".worktrees/.stale-$(basename "$d")-$(date +%Y%m%d-%H%M%S)"
      mv "$d" "$dest" 2>/dev/null && moved=$((moved + 1))
    fi
  done
  [ "$moved" -gt 0 ] && add "Moved ${moved} orphaned task worktree(s) aside (.git does not resolve)"
fi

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
