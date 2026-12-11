#!/usr/bin/env bash
# Ops-plane reaper for benchy sandbox containers a killed gate left `Up`.
#
# The gate runs the suite under `timeout -k`, so a slow suite is SIGTERMed and
# then SIGKILLed: no Python teardown can run, and the trial containers stay `Up`
# (each ~300 MB plus a harness exec'd onto a dead gateway). Only
# `factory.gc() -> reconcile(run_id)` removes them, and only when a later run
# re-drives the same run id; `benchy clean --containers` refuses running
# containers by design. A run id that is never re-driven therefore leaked its
# sandboxes forever, which is what this script owns.
#
# It is deliberately narrow: a container is selected only when ALL hold --
# name starts `benchy-`, `benchy.managed=true`, `benchy.run` present and not
# `none` (that is a human judgement), it is running, and it is at least
# `--older-than` old (default 60m). The age gate is the safety property: a live
# gate bounds only its pytest step (`timeout -k` at PYTEST_TIMEOUT + 30 s in
# ops/bin/local-ci.sh, 45.5 min today) and its preamble suites are not bounded
# at all, so a managed container younger than the floor may still belong to a
# gate that is running. The floor therefore sits a whole hour out -- the
# smallest round value strictly above that bound -- and `test-container-reap`
# reads PYTEST_TIMEOUT/PYTEST_KILL_AFTER back out of local-ci.sh and fails if
# the floor ever drops below their sum. `--run run_<id> --yes` is the operator
# override for a named dead run.
#
# Default is a PLAN (`id name run trial age selected|skipped: <reason>`), and
# nothing durable records a reap, so stdout plus the gate log are the audit
# trail. Acceptance test: ops/bin/test-container-reap (fake docker).
set -uo pipefail

OLDER_THAN=60m
APPLY=0
RUN_FILTER=""

usage() {
  cat <<'EOF'
usage: container-reap.sh [--older-than DUR] [--run RUN_ID] [--yes]

  --older-than DUR  select managed sandboxes at least DUR old (default 60m;
                    90s/30m/12h/7d/2w or plain seconds)
  --run RUN_ID      select this run's sandboxes regardless of age
  --yes             remove what the plan selects (default: plan only)
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --older-than) OLDER_THAN="${2:-}"; shift 2 ;;
    --run)        RUN_FILTER="${2:-}"; shift 2 ;;
    --yes)        APPLY=1; shift ;;
    -h|--help)    usage; exit 0 ;;
    *) echo "container-reap: unknown argument '$1'" >&2; usage >&2; exit 2 ;;
  esac
done

# Same duration syntax as `benchy clean --older-than`. The numeric part must be
# digits only: `-30m` used to parse to `-1800`, and a negative floor makes every
# age comparison true, so `--older-than -30m --yes` removed a 12-second-old
# sandbox (probe-confirmed). A negative or empty window is a usage error.
duration_seconds() {
  local num unit
  case "$1" in
    *[0-9]s) num="${1%s}"; unit=1 ;;
    *[0-9]m) num="${1%m}"; unit=60 ;;
    *[0-9]h) num="${1%h}"; unit=3600 ;;
    *[0-9]d) num="${1%d}"; unit=86400 ;;
    *[0-9]w) num="${1%w}"; unit=604800 ;;
    *[0-9])  num="$1"; unit=1 ;;
    *) return 1 ;;
  esac
  case "$num" in
    ''|*[!0-9]*) return 1 ;;
  esac
  echo "$(( num * unit ))"
}
LIMIT=$(duration_seconds "$OLDER_THAN") || {
  echo "container-reap: bad --older-than '$OLDER_THAN' (use a positive 90s/30m/12h/7d)" >&2
  exit 2
}

human_age() {
  local s="$1"
  if [ "$s" -ge 86400 ]; then printf '%dd%dh' "$((s / 86400))" "$(((s % 86400) / 3600))"
  elif [ "$s" -ge 3600 ]; then printf '%dh%dm' "$((s / 3600))" "$(((s % 3600) / 60))"
  elif [ "$s" -ge 60 ]; then printf '%dm' "$((s / 60))"
  else printf '%ds' "$s"
  fi
}

# A daemon that is absent or unreachable is not an error: the gate calls this
# after its verdict and a reaper failure must never change that verdict.
if ! command -v docker >/dev/null 2>&1; then
  echo "container-reap: docker not found; nothing to reap"
  exit 0
fi
LIST=$(docker ps -a --format '{{.ID}}|{{.Names}}|{{.State}}|{{.CreatedAt}}|{{.Label "benchy.managed"}}|{{.Label "benchy.run"}}|{{.Label "benchy.trial"}}' 2>/dev/null) || {
  echo "container-reap: docker daemon unreachable; nothing to reap"
  exit 0
}

NOW=$(date +%s)
SELECTED=0
FAILED=0
# `docker ps -a`, filtered here rather than with `--filter label=`: the plan has
# to show WHY an unlabelled or `benchy.run=none` container is skipped, and a
# daemon-side filter would hide exactly the cases a human needs to see.
while IFS= read -r row; do
  [ -n "$row" ] || continue
  IFS='|' read -r cid cname cstate ccreated cmanaged crun ctrial <<<"$row"

  created_epoch=$(date -d "${ccreated% *}" +%s 2>/dev/null) || created_epoch=""
  if [ -n "$created_epoch" ]; then
    cage=$((NOW - created_epoch))
    [ "$cage" -lt 0 ] && cage=0
    cage_h=$(human_age "$cage")
  else
    cage=""
    cage_h="unknown"
  fi

  reason=""
  case "$cname" in
    benchy-*) ;;
    *) reason="name does not start with benchy-" ;;
  esac
  if [ -z "$reason" ] && [ "$cmanaged" != "true" ]; then
    reason="benchy.managed is not true"
  fi
  if [ -z "$reason" ]; then
    case "$crun" in
      "")   reason="benchy.run is missing" ;;
      none) reason="benchy.run is none" ;;
    esac
  fi
  if [ -z "$reason" ] && [ -n "$RUN_FILTER" ] && [ "$crun" != "$RUN_FILTER" ]; then
    reason="benchy.run is not $RUN_FILTER"
  fi
  # Named-run selection is the operator saying "this run is dead"; only the
  # default path applies the live-gate safety gates.
  if [ -z "$reason" ] && [ -z "$RUN_FILTER" ]; then
    [ "$cstate" = "running" ] || reason="not running ($cstate)"
    if [ -z "$reason" ] && [ -z "$cage" ]; then reason="age unknown"; fi
    if [ -z "$reason" ] && [ "$cage" -lt "$LIMIT" ]; then
      reason="younger than the live-gate window (age $cage_h < $OLDER_THAN)"
    fi
  fi

  if [ -n "$reason" ]; then
    printf '%-13s %-52s %-22s %-24s %-7s skipped: %s\n' \
      "$cid" "$cname" "$crun" "${ctrial:-none}" "$cage_h" "$reason"
    continue
  fi
  printf '%-13s %-52s %-22s %-24s %-7s selected\n' \
    "$cid" "$cname" "$crun" "${ctrial:-none}" "$cage_h"
  SELECTED=$((SELECTED + 1))
  [ "$APPLY" = 1 ] || continue
  if docker rm -f "$cid" >/dev/null 2>&1; then
    printf 'reaped %s %s %s %s\n' "$cid" "$cname" "$crun" "$cage_h"
  else
    echo "container-reap: failed to remove $cid ($cname)" >&2
    FAILED=$((FAILED + 1))
  fi
done <<<"$LIST"

if [ "$SELECTED" -eq 0 ]; then
  echo "container-reap: nothing to reap"
  exit 0
fi
if [ "$APPLY" = 1 ]; then
  echo "container-reap: reaped $((SELECTED - FAILED)) of $SELECTED selected container(s)"
  # A partial removal is worth a non-zero exit for a human; the gate ignores it.
  [ "$FAILED" -eq 0 ] && exit 0
  exit 1
fi
echo "container-reap: plan only; $SELECTED selected (re-run with --yes to remove)"
exit 0
