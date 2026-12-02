#!/usr/bin/env bash
# One-screen state for the chief: board, CI, Docker, gateway, cron.
set -uo pipefail
cd /c/Users/hkhan/evalops || exit 1

echo "## board"
hermes kanban stats 2>&1 | head -30

echo
echo "## ci (latest 6)"
gh run list --limit 6 2>&1 | head -8

echo
echo "## open prs"
gh pr list --state open --limit 10 2>&1 | head -12

echo
echo "## docker"
wsl bash -lc 'docker version --format "{{.Server.Version}}" 2>&1 | head -1'

echo
echo "## gateway"
hermes gateway status 2>&1 | head -4

echo
echo "## cron"
hermes cron list 2>&1 | head -30

echo
echo "## stop switch"
if [ -f ops/STOP ]; then echo "STOP file present — agents must not start work"; else echo "clear"; fi
