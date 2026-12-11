#!/usr/bin/env bash
# Benchy watchdog: silent when healthy, prints only state changes.
# Acceptance tests: ops/bin/test-watchdog-probes (the four-probe evidence/retry
# contract, including the MSYS context), ops/bin/test-watchdog-venv (the shared
# venv), ops/bin/test-watchdog-host (host availability + delivery queue) and
# ops/bin/test-watchdog-worktrees (the orphan sweep) — each drives this file
# through its own --*-only entrypoint and touches no live state.
set -uo pipefail

# The shared toolchain lives at the repo root; WATCHDOG_ROOT is overridable so
# ops/bin/test-watchdog-venv can drive the probe against scratch roots.
WATCHDOG_ROOT="${WATCHDOG_ROOT:-/mnt/c/Users/hkhan/evalops}"
VENV_BROKEN='Shared .venv is broken (no working .venv/bin/python); rebuild it only from a dedicated ops task (POLICY §Shared toolchain) — cards must not delete or --clear it.'

# Run a snippet on the Linux side of the Windows/WSL boundary. This is NOT
# decided by testing `/mnt/c`: MSYS maps that path to a real directory, so
# `[ -d /mnt/c ]` is TRUE in git-bash on this host and the old test sent every
# probe through MSYS bash with a Linux path. `/mnt/c/.../.venv/bin/python` is a
# Linux ELF symlink there, so `test -x` fails deterministically and a healthy
# venv was reported broken on every tick (2026-12-10 21:33, root-caused by chief:
# same two lines, different worlds -- MSYS "No such file or directory", WSL
# "Python 3.12.15"). Detect the SHELL, and print the branch with every verdict.
watchdog_host() {
  case "${MSYSTEM:-}" in
    ?*) printf 'msys'; return 0 ;;
  esac
  if [ -n "${WSL_DISTRO_NAME:-}" ]; then printf 'wsl'; return 0; fi
  case "$(uname -s 2>/dev/null)" in
    MSYS*|MINGW*|CYGWIN*) printf 'msys' ;;
    Linux) if grep -qi microsoft /proc/version 2>/dev/null; then printf 'wsl'; else printf 'linux'; fi ;;
    *) printf 'unknown' ;;
  esac
}
WATCHDOG_HOST=$(watchdog_host)

linux_sh() {
  case "$WATCHDOG_HOST" in
    msys) wsl bash -lc "$1" ;;
    *)    bash -c "$1" ;;
  esac
}

# A path spelled the way the Linux side can open it. From MSYS one file has three
# names -- /tmp/x, C:/Users/.../Temp/x, /mnt/c/Users/.../Temp/x -- and only the
# last exists inside WSL. Handing the bridge an MSYS spelling produced
# "missing: no executable at /tmp/..." for a venv that is perfectly healthy: the
# 2026-12-10 wrong-world verdict again, one spelling further in (t_7d947e71).
# /mnt paths are already right and must not be touched (cygpath reads /mnt as a
# relative path and returns ".../git-2.56.1+1-win32-x64/mnt/c/..."), so only a
# c:/... or other MSYS spelling is converted, and never by guessing.
wsl_path() {
  local p="$1" d
  [ "$WATCHDOG_HOST" = msys ] || { printf '%s' "$p"; return 0; }
  case "$p" in /mnt/*) printf '%s' "$p"; return 0 ;; esac
  if command -v cygpath >/dev/null 2>&1; then
    d=$(cygpath -m "$p" 2>/dev/null) && [ -n "$d" ] && p="$d"
  fi
  case "$p" in
    [A-Za-z]:/*)
      d=$(printf '%s' "${p%%:*}" | tr '[:upper:]' '[:lower:]')
      printf '/mnt/%s/%s' "$d" "${p#?:/}" ;;
    *) printf '%s' "$p" ;;
  esac
}

# The root as the Linux side spells it: what a bridged probe opens, and what its
# verdict prints, so "where did it look" is answerable from the log alone.
WATCHDOG_ROOT_LINUX=$(wsl_path "$WATCHDOG_ROOT")

# The same root, with this shell's spelling when the two differ -- a reader in
# git-bash sees "/mnt/c/... (= /tmp/... in this shell)" and can tell at a glance
# whether the probe crossed the bridge or looked beside them.
root_note() {
  if [ "$WATCHDOG_ROOT_LINUX" = "$WATCHDOG_ROOT" ]; then
    printf '%s' "$WATCHDOG_ROOT"
  else
    printf '%s (= %s in this shell)' "$WATCHDOG_ROOT_LINUX" "$WATCHDOG_ROOT"
  fi
}

# The name the probes and the docs used before the MSYS/WSL split was named.
venv_sh() { linux_sh "$1"; }

msg=""
add() { msg="${msg}$1"$'\n'; }

# ---- Probe evidence ---------------------------------------------------------
# Four alarms on 2026-12-10 shared one shape: a probe printed a verdict without
# printing the check behind it, so a reader could not tell a real fault from a
# probe that had looked in the wrong place (t_7d947e71). Three sent the chief
# into the wrong subsystem; the fourth cost a restart. Every probe here owes the
# reader four things:
#   * the command it ran and the first line of what it got -- never a verdict alone;
#   * one retry after a short sleep before it may declare a fault, because gates
#     and cards rebuild the shared venv and restart the suite constantly;
#   * the root (and, where there is one, the store) it looked at, spelled out, so
#     "it looked in the worktree" is visible without opening this file;
#   * a distinct message for "could not determine": an unreadable state is its own
#     answer -- never a red verdict, and never silence.
PROBE_RETRY_SLEEP="${WATCHDOG_PROBE_RETRY_SLEEP:-3}"
PROBE_CMD="" PROBE_OUT="" PROBE_RC=0 PROBE_TRIES=0 PROBE_VIA=""

# The branch a probe took, in words, so a reader never has to guess which world
# the path was resolved in.
probe_via() {
  case "$WATCHDOG_HOST" in
    msys) printf 'wsl bash -lc (MSYS -> WSL bridge)' ;;
    *)    printf 'bash -c in place (%s)' "$WATCHDOG_HOST" ;;
  esac
}
PROBE_VIA=$(probe_via)

# One line, CRs stripped (Windows CLIs end their lines with CRLF), 160 chars.
first_line() {
  local l
  l=$(printf '%s\n' "${1:-}" | tr -d '\r' | sed -n '1p')
  if [ -z "$l" ]; then printf '(no output)'; else printf '%s' "${l:0:160}"; fi
}

# verdict <line> [root] [store]: print a finding WITH the evidence behind it.
# The line itself carries the judgement (fault vs "could not determine"); this
# only attaches what the probe ran, which shell branch resolved it, where it
# looked, and what came back.
verdict() {
  local show="${PROBE_CMD:-}" saw tries=""
  [ ${#show} -gt 200 ] && show="${show:0:200}..."
  saw=$(first_line "${PROBE_OUT:-}")
  [ "${PROBE_TRIES:-1}" -gt 1 ] 2>/dev/null && tries=" (attempts: $PROBE_TRIES)"
  add "$1"
  [ -n "$show" ] && add "  probe: $show"
  [ -n "${PROBE_VIA:-}" ] && add "  via:   $PROBE_VIA"
  [ -n "${2:-}" ] && add "  root:  $2"
  [ -n "${3:-}" ] && add "  store: $3"
  add "  saw:   ${saw}${tries}"
  return 0
}

# local_evidence <command-shown> <output> [attempts]: evidence for a probe that
# runs in this shell (a ledger read, a file test, df) rather than through a
# bridge, so verdict() does not claim a shell branch it never used.
local_evidence() {
  PROBE_CMD="$1"; PROBE_OUT="$2"; PROBE_TRIES="${3:-1}"
  PROBE_VIA="in this shell ($WATCHDOG_HOST)"
}

# probe_run <command-as-shown> <snippet> [local]
# Runs the snippet on the Linux side (linux_sh), and retries ONCE after
# PROBE_RETRY_SLEEP when the first look fails -- gates and cards rebuild the
# shared venv under it. `local` runs it in this shell instead, for probes whose
# tool (gh, git) lives on whichever side the watchdog itself runs on: pushing
# them through `wsl` made `gh run list` inherit a MSYS-spelled worktree and fail
# with "not a git repository" (caught by running the probe from this worktree).
# Sets PROBE_CMD/PROBE_OUT/PROBE_RC/PROBE_TRIES/PROBE_VIA for verdict().
probe_run() {
  local shown="$1" snippet="$2" where="${3:-}" n=0
  PROBE_CMD="$shown"
  if [ "$where" = "local" ]; then
    PROBE_VIA="bash -c in this shell ($WATCHDOG_HOST)"
  else
    PROBE_VIA=$(probe_via)
  fi
  while :; do
    n=$((n + 1))
    if [ "$where" = "local" ]; then
      PROBE_OUT=$(bash -c "$snippet" 2>&1)
    else
      PROBE_OUT=$(linux_sh "$snippet" 2>&1)
    fi
    PROBE_RC=$?
    [ "$PROBE_RC" -eq 0 ] && break
    [ "$n" -ge 2 ] && break
    sleep "$PROBE_RETRY_SLEEP"
  done
  PROBE_TRIES=$n
  return "$PROBE_RC"
}

# Healthy means the editable install works, not just that the directory shape
# exists: the 2026-12-02 breakage had pyvenv.cfg and no bin/ at all, and a
# half-rebuilt venv can have a python that cannot `import benchy`. Detect only:
# this function never writes inside the venv (POLICY §Shared toolchain).
# The snippet names the stage that failed and, when the interpreter is reachable,
# the version it reported, so the fault verdict can quote it instead of leaving
# the reader with a bare exit status.
venv_probe() {
  local py="$WATCHDOG_ROOT_LINUX/.venv/bin/python" snip
  snip="test -x '$py' || { echo 'missing: no executable at $py'; exit 3; }; '$py' -c 'import benchy' || { rc=\$?; echo \"import benchy failed (rc \$rc) on \$('$py' -V 2>&1)\"; exit 4; }"
  probe_run "$py: test -x && import benchy" "$snip"
}

# `--probe-only` runs just the venv check and reports it; ops/bin/test-watchdog-venv
# drives this so no docker/gh/dispatch side effect fires during the test.
if [ "${1:-}" = "--probe-only" ]; then
  if venv_probe; then exit 0; fi
  verdict "$VENV_BROKEN" "$(root_note)"
  printf '%s' "$msg"
  exit 1
fi

# ---- Orphaned task worktree sweep -------------------------------------------
# `git worktree add <dir>` refuses when <dir> already exists, the worker retries,
# and after two failures the card auto-blocks (t_3eec7ff3 and t_d7eba5a1 both
# died this way on 2026-12-04). A dir whose .git file does not resolve cannot be
# a live worktree -- git itself refuses to operate on it -- so move it aside
# rather than delete it, and let the next dispatch recreate it.
#
# "Admin dir is gone" is NOT "the card is dead": on 2026-12-04 a WSL-side
# `git worktree prune` deleted .git/worktrees/t_3eec7ff3 while qa's run 187 was
# still executing inside that directory (open cwd, uncommitted probe files).
# Moving it would have destroyed that work, so every candidate is resolved to its
# card first and only evidence-backed "nobody is here" may be moved.
WORKTREE_STALE_MIN="${WATCHDOG_WORKTREE_STALE_MIN:-60}"
KANBAN_DB="${WATCHDOG_KANBAN_DB:-${HERMES_KANBAN_DB:-C:/Users/hkhan/AppData/Local/hermes/kanban/boards/benchy/kanban.db}}"

# Compare worktree paths by shape, not spelling: the board stores C:\Users\...,
# git-bash walks /c/Users/... and WSL /mnt/c/Users/..., and any of them may
# arrive with a trailing slash or in a different case (Windows paths are
# case-insensitive).
path_key() {
  local p="$1"
  p="${p//\\//}"
  case "$p" in
    /mnt/[A-Za-z]/*) p="${p#/mnt/}"; p="${p:0:1}:/${p:2}" ;;
    /[A-Za-z]/*)     p="${p:1}";     p="${p:0:1}:/${p:2}" ;;
  esac
  while [ "${p%/}" != "$p" ]; do p="${p%/}"; done
  printf '%s' "$p" | tr '[:upper:]' '[:lower:]'
}

# A recorded worker_pid lives in whichever pid namespace spawned it, and the
# watchdog does not necessarily share it: git-bash's `kill` cannot even see a
# native Windows pid (verified 2026-12-04: `kill -0 <explorer.exe winpid>`
# answers "No such process"), while a WSL worker is invisible from Windows. All
# three probes are tried, and the bias is deliberate: a false "alive" only costs
# a skipped sweep (the next pass retries), while a false "dead" moves a running
# worker's directory out from under it.
pid_alive() {
  local pid="${1:-}"
  case "$pid" in ''|*[!0-9]*) return 1 ;; esac
  [ "$pid" -gt 0 ] || return 1
  # `</dev/null` on the external probes is not cosmetic: this function is called
  # from a loop over board rows, and on git-bash `wsl.exe` reads and drains the
  # loop's stdin, which silently swallowed every remaining row (t_6cd6a4eb,
  # found in review). The caller also snapshots its rows first; both guards stay,
  # because either one alone would let a future caller reintroduce the drain.
  kill -0 "$pid" 2>/dev/null && return 0
  ps -W 2>/dev/null </dev/null | awk -v p="$pid" 'NR > 1 && $4 == p { found = 1 } END { exit !found }' && return 0
  command -v wsl >/dev/null 2>&1 && wsl bash -c "kill -0 $pid" </dev/null >/dev/null 2>&1 && return 0
  return 1
}

# Read worktree ownership straight from the board: kanban_query runs one SQL
# statement; task_row maps a directory to "id|status|worker_pid|claim_lock|claim_expires",
# one line per row that names it, or empty when the DB is unreadable or has no
# row for this directory. Reading the DB directly beats asking `hermes kanban`,
# which would put a Python start-up inside a cron job whose contract is to stay
# cheap and silent.
#
# The two ledger backends (sqlite3 CLI on git-bash, python3 on WSL) live in
# db_rows above, shared with the delivery audit. `tr -d '\r'` there is not
# cosmetic -- the Windows sqlite3 CLI ends its rows with CRLF, and a trailing CR
# on claim_expires makes the integer compare silently false, which is exactly
# the "card looks dead" bug this sweep exists to avoid.
# One statement per database, read whichever ledger backend this side of the
# Windows/WSL boundary has (git-bash ships the sqlite3 CLI, WSL does not but has
# python3). -readonly and </dev/null for the same reasons as task_row's loop:
# stdin is never inherited and nothing can write to a live ledger.
db_rows() {
  local db="${1:-}" sql="${2:-}" bin c err="${WD_DB_ERR:-/dev/null}"
  [ -f "$db" ] || return 1
  bin=$(command -v sqlite3 2>/dev/null)
  if [ -z "${bin:-}" ]; then
    for c in /c/msys64/mingw64/bin/sqlite3 /mingw64/bin/sqlite3 /usr/bin/sqlite3; do
      [ -x "$c" ] && { bin="$c"; break; }
    done
  fi
  if [ -n "${bin:-}" ]; then
    "$bin" -readonly -noheader -separator '|' "$db" "$sql" 2>>"$err" </dev/null | tr -d '\r'
  elif command -v python3 >/dev/null 2>&1; then
    WD_DB="$db" WD_SQL="$sql" python3 - 2>>"$err" <<'PY'
import os, sqlite3
con = sqlite3.connect("file:" + os.environ["WD_DB"].replace("?", "%3f") + "?mode=ro", uri=True)
for row in con.execute(os.environ["WD_SQL"]):
    print("|".join("" if v is None else str(v) for v in row))
PY
  else
    return 1
  fi
}

kanban_query() {
  db_rows "$KANBAN_DB" "$1"
}

task_row() {
  local key alt1 alt2
  [ -f "$KANBAN_DB" ] || return 0
  key=$(path_key "$1")
  # The board stores whichever spelling its host used, so the same directory is
  # matched as c:/x, /mnt/c/x and /c/x.
  alt1="/mnt/${key:0:1}${key:2}"
  alt2="/${key:0:1}${key:2}"
  # EVERY matching row, not one (t_6cd6a4eb). `workspace_path` carries no unique
  # index and kanban_create takes an explicit path, so one directory can be named
  # by several rows: a retry, or a hand-inserted duplicate. With a bare `limit 1`
  # the answer was whatever rowid order gave back, so a dead row stored first
  # moved a live card's worktree out from under it. Liveness (pid, claim expiry)
  # can only be judged in the shell, so the winner cannot be picked in SQL: the
  # caller judges every row. The order below only makes the FIRST line the one
  # worth naming when nothing is live.
  kanban_query "select id||'|'||status||'|'||ifnull(worker_pid,'')||'|'||ifnull(claim_lock,'')||'|'||ifnull(claim_expires,'')
                   from tasks
                  where lower(rtrim(replace(workspace_path,'\\','/'),'/'))
                        in ('${key//\'/''}','$alt1','$alt2')
                  order by case status when 'running' then 0
                                      when 'review'  then 1
                                      else 2 end,
                           id;"
}

# Native spelling for a path handed to git.exe: under git-bash `/c/...` is an MSYS
# mount that native git cannot chdir to when path translation is off, while WSL
# has no cygpath and needs the POSIX spelling unchanged.
native_path() {
  if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi
}

# ---- Cross-OS prune guard ---------------------------------------------------
# A registration records its worktree's path in the spelling of whichever binary
# created it: Windows git writes `gitdir: C:/...`, WSL git writes
# `gitdir: /mnt/c/...`, and neither binary can resolve the other's spelling.
# `git worktree prune` then reads a LIVE registration as "gitdir file points to
# non-existent location" and deletes it on the spot -- the expiry grace does not
# apply to a broken gitfile (reproduced 2026-12-08 on git 2.56.1 and 2.34.1;
# `worktree add`, `gc`, `status`, `fetch` and `worktree remove` do NOT prune, so
# only an explicit `prune` can do this).
#
# That is what took seven live card worktrees on 2026-12-08: one WSL-side prune
# removed every Windows-created admin dir in a single pass (a `--dry-run` from
# WSL still lists all eleven of them), and a Windows-side prune removes the
# WSL-created `ci-pr-*` registrations the other way around. `git worktree lock`
# is the one git-native defence: prune skips a locked registration whatever
# spelling it carries. Locking costs a live card nothing -- git operates
# normally inside a locked worktree, and it is the sweep below that moves a tree
# aside, not git -- so reclaim is unaffected.
GUARD_REASON="${WATCHDOG_GUARD_REASON:-benchy: cross-OS prune guard (ops/bin/watchdog.sh owns this lock)}"

# Is the card that owns this directory still being worked? Keyed on the
# directory's own name, never on workspace_path: a card can carry a scratch
# workspace while its `.worktrees/<id>` tree is the one a worker is editing, and
# t_163b10a5, t_1f72cba7 and t_bbf205de were all in exactly that shape when
# they were pruned.
task_live_by_id() {
  local id="${1//\'/''}" status
  status=$(kanban_query "select status from tasks where id='$id' limit 1;")
  case "$status" in running|review) return 0 ;; *) return 1 ;; esac
}

# Lock every worktree that could still lose work, and unlock the ones that
# provably cannot: a registration nobody protects is one prune away from
# stranding the card, while a lock nobody releases keeps a dead tree's admin
# entry forever. "Could lose work" = the card is running/review, the tree holds
# changes that exist nowhere else, or its HEAD carries commits origin/master
# does not. A finished, clean, fully merged tree is unlockable: prune drops only
# the registration, and the branch itself lives in the main repo.
worktree_lock_guard() {
  local root dirty live merged locked=0 unlocked=0 d id adm
  root=$(native_path "${1:-$PWD}")
  [ -d "$root/.worktrees" ] || return 0
  for d in "$root"/.worktrees/t_*/; do
    d="${d%/}"
    id=$(basename "$d")
    [ -e "$d/.git" ] || continue
    adm=$(git -C "$d" rev-parse --absolute-git-dir 2>/dev/null) || continue
    live=0; task_live_by_id "$id" && live=1
    dirty=0
    [ -n "$(git -C "$d" status --porcelain 2>/dev/null | head -1)" ] && dirty=1
    # Commits the shared history does not have yet are work to preserve too, even
    # when the tree itself is clean (t_163b10a5's tree was clean and its branch
    # unmerged when it was pruned).
    merged=0
    git -C "$d" merge-base --is-ancestor HEAD origin/master >/dev/null 2>&1 && merged=1
    if [ "$live" = 1 ] || [ "$dirty" = 1 ] || [ "$merged" = 0 ]; then
      [ -f "$adm/locked" ] && continue
      git -C "$root" worktree lock --reason "$GUARD_REASON" "$d" >/dev/null 2>&1 \
        && locked=$((locked + 1))
    else
      [ -f "$adm/locked" ] || continue
      git -C "$root" worktree unlock "$d" >/dev/null 2>&1 \
        && unlocked=$((unlocked + 1))
    fi
  done
  if [ "$locked" -gt 0 ]; then
    add "Locked ${locked} worktree(s) against a cross-OS 'git worktree prune'."
  fi
  if [ "$unlocked" -gt 0 ]; then
    add "Unlocked ${unlocked} finished, clean worktree(s) so they can be reclaimed."
  fi
}

# The registration a worktree directory claims (`gitdir:` line of its .git file),
# or nothing when the file is absent/unreadable. Used only to drop a registration
# whose tree the sweep is moving aside.
admin_of() {
  local d="$1" gid
  gid=$(sed -n 's/^gitdir:[[:space:]]*//p' "$d/.git" 2>/dev/null | head -1 | tr -d '\r')
  [ -n "$gid" ] || return 1
  gid="${gid%/.git}"
  case "$gid" in */worktrees/*) printf '%s' "$gid" ;; *) return 1 ;; esac
}

# Move the worktrees in <root>/.worktrees whose git admin dir is gone, skipping
# any whose card is still live, and report what happened in one line.
worktree_sweep() {
  local root d base rows line id now skip
  local rid rstatus rpid rlock rexp moved=0 listed="" skipped="" adm
  local -a rowlines
  root=$(native_path "${1:-$PWD}")
  now=$(date +%s)
  [ -d "$root/.worktrees" ] || return 0
  for d in "$root"/.worktrees/*/; do
    d="${d%/}"
    [ -e "$d/.git" ] || continue
    # Healthy worktree: git resolves its admin dir, so there is nothing to do.
    git -C "$d" rev-parse --git-dir >/dev/null 2>&1 && continue
    base=$(basename "$d")
    id="" skip=""
    rows=$(task_row "$d")
    if [ -n "$rows" ]; then
      # Every row that names this directory gets a vote, and ONE live row is
      # enough to keep it: a stale duplicate of the path must never move the
      # directory out from under the card that is still using it (t_6cd6a4eb).
      #
      # Snapshot the rows into an array BEFORE judging any of them. A loop that
      # reads the rows from its own stdin (`while … done <<<"$rows"`) loses every
      # remaining row the moment a probe consumes stdin: on git-bash `wsl.exe`
      # drains it, so a dead row processed first hid the live row and the live
      # card's worktree was still moved. pid_alive also closes its probes' stdin;
      # both guards stay because either alone breaks if the other changes.
      rowlines=()
      while IFS= read -r line; do
        [ -n "$line" ] && rowlines+=("$line")
      done <<<"$rows"
      for line in "${rowlines[@]}"; do
        IFS='|' read -r rid rstatus rpid rlock rexp <<<"$line"
        [ -n "$id" ] || id="$rid"
        case "$rstatus" in
          running|review)
            if { [ -n "$rpid" ] && pid_alive "$rpid"; } ||
               { [ -n "$rlock" ] && { [ "${rexp:-0}" -gt "$now" ] 2>/dev/null; }; }; then
              id="$rid" skip="$rstatus"
              break
            fi ;;
        esac
      done
    else
      # No row names this directory. Absence of a card is not evidence that the
      # directory is unused: keep it while anything under it was touched inside
      # the stale window, so the "nobody is here" claim rests on a census.
      id="$base"
      if [ -n "$(find "$d" -mmin -"$WORKTREE_STALE_MIN" -print -quit 2>/dev/null)" ]; then
        skip="recent activity"
      fi
    fi
    if [ -n "$skip" ]; then
      skipped="${skipped:+$skipped, }$id ($skip, skipped)"
      continue
    fi
    # The destination MUST stay dot-prefixed: the loop above globs
    # `.worktrees/*/`, which never matches a leading dot, so a moved directory
    # cannot be seen -- and moved again -- by a later pass. Renaming `.stale-*`
    # to a plain name would start exactly that cascade.
    # A registration still pointing at the directory we are about to move would
    # make the next dispatch's `git worktree add` fail with "already registered
    # worktree" -- the t_3eec7ff3 auto-block. Drop it together with the move, and
    # release the prune guard first so the tree is reclaimable at all.
    adm=$(admin_of "$d" || true)
    [ -n "$adm" ] && [ -f "$adm/locked" ] && \
      git -C "$root" worktree unlock "$d" >/dev/null 2>&1
    if mv "$d" "$root/.worktrees/.stale-${base}-$(date +%Y%m%d-%H%M%S)" 2>/dev/null; then
      moved=$((moved + 1))
      listed="${listed:+$listed, }$id"
      if [ -n "$adm" ] && [ -d "$adm" ] && [ "$(basename "$adm")" = "$base" ]; then
        rm -rf "$adm"
      fi
    fi
  done
  [ "$moved" -gt 0 ] || return 0
  add "Moved ${moved} orphaned task worktree(s) aside (.git does not resolve): ${listed}${skipped:+, }${skipped}"
}

# `--worktrees-only` runs just the orphan sweep and prints the message it would
# add; ops/bin/test-watchdog-worktrees drives it against a scratch root and a
# fake board DB, so the suite never reads the live board or touches the real
# .worktrees/.
if [ "${1:-}" = "--worktrees-only" ]; then
  # WATCHDOG_ROOT is the repo root under WSL; under git-bash /mnt/c does not
  # exist, so fall back to the cwd when it is the checked-out repo.
  sweep_root="$WATCHDOG_ROOT"
  [ -d "$sweep_root/.worktrees" ] || sweep_root="$PWD"
  worktree_sweep "$sweep_root"
  printf '%s' "$msg"
  exit 0
fi

# `--lock-only` runs just the cross-OS prune guard. ops/bin/test-watchdog-worktrees
# drives it against a scratch repo and a fake board, so the suite neither locks
# the real .worktrees/ nor reads the live board.
if [ "${1:-}" = "--lock-only" ]; then
  guard_root="$WATCHDOG_ROOT"
  [ -d "$guard_root/.worktrees" ] || guard_root="$PWD"
  worktree_lock_guard "$guard_root"
  printf '%s' "$msg"
  exit 0
fi

# ---- Host availability ------------------------------------------------------
# Nothing in the repo runs while the host is asleep: 2026-12-09 23:28 -> 2026-12-10
# 17:36 IST (18 h 08 m, lid close/hibernate) took three `chief-morning` fires,
# every `lead-sweep` tick and one `qa-nightly`, and the digest only said so
# because a human read the Power-Troubleshooter log by hand. The day before, the
# same shape cost the morning brief with nobody noticing at all.
#
# ops/bin/host-availability.sh measures the gap from that event log and owns a
# marker-delimited section in the day's report; this hook is what runs it without
# a human. It never creates the report on purpose (chief-morning treats an
# existing report as "the brief is already written", and the dead-man switch
# below treats its absence as "no digest today"), so when the report is missing
# the helper prints the gap and it is reported here instead.
WATCHDOG_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)
HOSTAVAIL_BIN="${WATCHDOG_HOSTAVAIL:-$WATCHDOG_DIR/host-availability.sh}"

host_availability() {
  local day out line
  [ -x "${HOSTAVAIL_BIN:-}" ] || return 0
  day=$(date +%F)
  out=$("$HOSTAVAIL_BIN" --report "$day" 2>/dev/null) || return 0
  [ -n "${out:-}" ] || return 0
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    add "Host availability: ${line#- } - and $day's report does not exist yet, so this gap is recorded nowhere else."
  done <<<"$out"
}

# ---- Scheduler absence ------------------------------------------------------
# 2026-12-11 (t_33fb43ef): the host booted at 03:11:35 and nothing scheduled ran
# until 11:08:21 - 8 h 03 m with the OS up. There was no Power-Troubleshooter
# event to explain it (the box never slept) because the gateway is started by a
# logon Startup item and nobody logged in until 11:06, so `host_availability`
# above measured "no gap" for a day that lost 96 `cron-fire-guard` fires, 48
# `local-ci-sweep` fires and the 06:00 brief.
#
# The same script measures the scheduler side (boot time from Kernel-General,
# minus sleeps and minus the time the box was off, against every profile's
# execution ledger). This hook decides what reaches the chat, and the rule is
# "once per gap, not once per tick" (t_33fb43ef review, 12:17): a gap that has
# CLOSED is announced exactly once and then lives in the day's report, because a
# finished outage repeated every 15 minutes is the noise this detector was built
# to replace. A gap that is still OPEN is a different message - "absent now,
# since HH:MM" - and it is announced on every tick, which is what an alarm is
# for. The announced lines are kept in SCHED_STATE so a restart of the gateway
# does not re-announce the day's history.
SCHED_STATE="${WATCHDOG_SCHED_STATE:-C:/Users/hkhan/AppData/Local/hermes/cache/benchy-watchdog.scheduler-absence}"

scheduler_absence() {
  local day out line
  [ -x "${HOSTAVAIL_BIN:-}" ] || return 0
  day=$(date +%F)
  out=$("$HOSTAVAIL_BIN" --print-scheduler "$day" 2>/dev/null) || return 0
  [ -n "${out:-}" ] || return 0
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    case "$line" in
      *"Scheduler absent NOW"*)
        add "Scheduler absence: ${line#- }"
        continue ;;
    esac
    if grep -Fxq -- "$line" "$SCHED_STATE" 2>/dev/null; then continue; fi
    printf '%s\n' "$line" >>"$SCHED_STATE" 2>/dev/null
    if [ "$(wc -l <"$SCHED_STATE" 2>/dev/null || printf 0)" -gt 80 ]; then
      tail -n 60 "$SCHED_STATE" >"$SCHED_STATE.tmp" 2>/dev/null && mv "$SCHED_STATE.tmp" "$SCHED_STATE"
    fi
    add "Scheduler absence: ${line#- }"
  done <<<"$out"
}

# ---- Delivery queue audit ---------------------------------------------------
# A send handed to the durable delivery queue that never settles leaves the job's
# last_status at `delivery_queued`: `hermes cron list` says "Delivery still in
# progress" and the digest's arrival can never be confirmed from the job record.
# Two shapes are reported, because the failure has two halves:
#   * a row still `pending`/`delivering` in <home>/cron/deliveries.db more than
#     DELIVERY_STALE_MIN old - the live queue is stuck, the send goes nowhere;
#   * a `last_delivery_queued` marker in <home>/cron/jobs.json whose run ended
#     more than DELIVERY_STALE_MIN ago - the marker never cleared.
# The second is the shape this host actually had on 2026-12-10: chief-evening
# carried a marker from 2026-12-09 18:26 for 23 h 34 m, lead-shift and qa-nightly
# from 22:45/22:52 the same night (the fires the 18 h blackout suspended). Their
# ledger rows were `delivered` within a second of the fire, so the marker is a
# bookkeeping leak, NOT a lost send: the field is cleared only when a later run's
# bookkeeping sees it, and a job whose next fire never came keeps it forever. Nor
# does it block anything - the 18:00 fire of 2026-12-10 ran on time with its
# marker still set. What it costs is that the job record no longer says whether
# its last send landed, so it is reported and not "repaired": the scheduler owns
# that field, and a watchdog that cleared it would erase the only trace there is.
DELIVERY_STALE_MIN="${WATCHDOG_DELIVERY_STALE_MIN:-120}"
WATCHDOG_HERMES="${WATCHDOG_HERMES_HOME:-C:/Users/hkhan/AppData/Local/hermes}"

humantime() { date -d "$1" '+%Y-%m-%d %H:%M' 2>/dev/null || printf '%s' "$1"; }

home_label() {
  case "$1" in
    "$WATCHDOG_HERMES") printf 'default' ;;
    *) basename -- "$1" ;;
  esac
}

# One statement per database; the two-backend reader (sqlite3 CLI on git-bash,
# python3 on WSL) is db_rows above, shared with the board query.
#
# Every read below is a probe, so it carries the evidence contract at the top of
# this file: one retry, the store it looked at, the first line of what came back,
# and a separate answer for "could not determine". On 2026-12-10 the marker alarm
# was literally true ("the outcome cannot be read from the job record") and
# practically misleading: the ledger row had been consumed, so the answer was
# "0 rows, it went fine" -- three investigations away. The verdict now prints the
# ledger's own count beside the marker, and a ledger that exists but cannot be
# read is reported as unreadable instead of passing as "nothing is stuck".
LEDGER_ERR_FILE="${WD_LEDGER_ERR:-${TMPDIR:-/tmp}/benchy-watchdog-ledger.$$}"

# ledger_rows <db> <sql>: one ledger read, retried once, keeping the reader's own
# error text for the "could not determine" message.
# rc 0 -> LEDGER_ROWS holds the rows; rc 2 -> LEDGER_ERR holds what went wrong.
ledger_rows() {
  local db="$1" sql="$2" n=0
  LEDGER_ROWS="" LEDGER_ERR="" LEDGER_TRIES=0
  while :; do
    n=$((n + 1))
    : >"$LEDGER_ERR_FILE" 2>/dev/null
    if LEDGER_ROWS=$(WD_DB_ERR="$LEDGER_ERR_FILE" db_rows "$db" "$sql" 2>&1); then
      LEDGER_TRIES=$n
      return 0
    fi
    LEDGER_ERR=$(cat "$LEDGER_ERR_FILE" 2>/dev/null)
    [ -n "$LEDGER_ERR" ] || LEDGER_ERR="(reader exited non-zero with no message)"
    [ "$n" -ge 2 ] && { LEDGER_TRIES=$n; return 2; }
    sleep "$PROBE_RETRY_SLEEP"
  done
}

# jobs_rows <jobs.json>: the marker half needs a JSON reader. A file that exists
# but cannot be parsed is "could not determine", never silence -- silence reads
# as "no stuck marker", which is the conflation this card forbids.
# rc 0 -> JOBS_ROWS holds "name|last_run_at|job_id"; rc 2 -> JOBS_ERR.
# Rows are "name|last_run_at|job_id".
jobs_rows() {
  local db="$1" n=0 out rc
  JOBS_ROWS="" JOBS_ERR="" JOBS_TRIES=0
  while :; do
    n=$((n + 1))
    out=$(python3 - "$db" <<'PY' 2>&1
import json, sys
try:
    doc = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception as e:
    print("jobs.json unreadable: %s" % e)
    sys.exit(2)
jobs = doc if isinstance(doc, list) else doc.get("jobs", doc)
if isinstance(jobs, dict):
    jobs = list(jobs.values())
for j in jobs:
    if not isinstance(j, dict) or not j.get("last_delivery_queued"):
        continue
    print("%s|%s|%s" % (j.get("name") or j.get("id") or "?", j.get("last_run_at") or "",
                        j.get("id") or "?"))
PY
)
    rc=$?
    if [ "$rc" -eq 0 ]; then JOBS_ROWS="$out"; JOBS_TRIES=$n; return 0; fi
    JOBS_ERR="$out"
    [ "$n" -ge 2 ] && { JOBS_TRIES=$n; return 2; }
    sleep "$PROBE_RETRY_SLEEP"
  done
}

# ledger_note <cron home>: how many sends the ledger still holds unsettled. One
# line, so a stale marker cannot be read as "a send is stuck" without the reader
# also seeing whether the queue agrees.
ledger_note() {
  local db="$1/deliveries.db" n
  if [ ! -f "$db" ]; then
    add "  ledger: $db -> no file (no queued send can exist)"
    return 0
  fi
  if n=$(db_rows "$db" "select count(*) from deliveries where status in ('pending','delivering');" 2>/dev/null); then
    add "  ledger: $db -> ${n:-0} pending/delivering row(s)"
  else
    add "  ledger: $db -> unreadable (queue state cannot be confirmed from it)"
  fi
  return 0
}

delivery_audit() {
  local home label db rows status created name since age age_h age_m
  [ -d "$WATCHDOG_HERMES" ] || return 0
  for home in "$WATCHDOG_HERMES" "$WATCHDOG_HERMES"/profiles/*/; do
    home="${home%/}"
    label=$(home_label "$home")

    db="$home/cron/deliveries.db"
    if [ -f "$db" ]; then
      if ledger_rows "$db" "select status, created_at from deliveries
                             where status in ('pending','delivering')
                               and (julianday('now') - julianday(created_at)) * 1440 > $DELIVERY_STALE_MIN
                             order by created_at limit 3;"; then
        rows="$LEDGER_ROWS"
        while IFS='|' read -r status created; do
          [ -n "${status:-}" ] || continue
          local_evidence "read $db (deliveries: pending/delivering older than ${DELIVERY_STALE_MIN}m)" "$status|$created" "$LEDGER_TRIES"
          verdict "Stuck delivery queue: $label has a send still '${status}' since $(humantime "$created") (over ${DELIVERY_STALE_MIN}m) - an unsettled send is never replayed, so this one is lost." "$home/cron" "$db"
          ledger_note "$home/cron"
        done <<<"${rows:-}"
      else
        local_evidence "read $db (deliveries: pending/delivering older than ${DELIVERY_STALE_MIN}m)" "$LEDGER_ERR" "$LEDGER_TRIES"
        verdict "Could not determine the delivery queue for $label: the ledger exists but could not be read - state unreadable, not a stuck send." "$home/cron" "$db"
      fi
    fi

    # The jobs.json half needs a JSON reader; without python3 the deliveries.db
    # half above still reports a live stuck queue, so this degrades rather than
    # lying. Rows are "name|last_run_at|job_id".
    db="$home/cron/jobs.json"
    if [ -f "$db" ] && command -v python3 >/dev/null 2>&1; then
      if jobs_rows "$db"; then
        while IFS='|' read -r name since _jid; do
          [ -n "${name:-}" ] && [ -n "${since:-}" ] || continue
          age=$(( $(date +%s) - $(date -d "$since" +%s 2>/dev/null || date +%s) ))
          [ "$age" -gt $((DELIVERY_STALE_MIN * 60)) ] || continue
          age_h=$((age / 3600)); age_m=$((age % 3600 / 60))
          local_evidence "python3 read $db (jobs.json: last_delivery_queued)" "$name|$since|$_jid" "$JOBS_TRIES"
          verdict "Stuck delivery queue: $name ($label) still carries a queued-delivery marker from $(humantime "$since") (${age_h}h ${age_m}m) - it never cleared, so the send's outcome cannot be read from the job record." "$home/cron" "$db"
          ledger_note "$home/cron"
        done <<<"${JOBS_ROWS:-}"
      else
        local_evidence "python3 read $db (jobs.json: last_delivery_queued)" "$JOBS_ERR" "$JOBS_TRIES"
        verdict "Could not determine the delivery markers for $label: jobs.json exists but could not be parsed - state unreadable, not a stuck queue." "$home/cron" "$db"
      fi
    fi
  done
  rm -f "$LEDGER_ERR_FILE" 2>/dev/null
  return 0
}

# `--host-only` / `--deliveries-only` run one hook each and print what it would
# add; ops/bin/test-watchdog-host drives them against scratch roots and a stub
# event log, so the suite never reads this host's report or live cron state.
if [ "${1:-}" = "--host-only" ]; then
  host_availability
  scheduler_absence
  printf '%s' "$msg"
  exit 0
fi
if [ "${1:-}" = "--deliveries-only" ]; then
  delivery_audit
  printf '%s' "$msg"
  exit 0
fi

# Sourced by a test: expose the helpers above and run no checks.
if [ "${BASH_SOURCE[0]}" != "$0" ]; then return 0; fi

# Benchy API/worker: start it after a reboot or crash. Health is cheap; the
# nohup/setsid child must outlive this WSL invocation.
#
# Every path is spelled from WATCHDOG_ROOT, and the root is printed with every
# verdict. On 2026-12-10 the restart ran `.venv/bin/benchy` out of the cron
# worktree, which has no venv by design, and the alarm blamed a healthy API for
# the missing binary: "no such file" is now its own message, and nothing is
# restarted on the strength of it.
api_check() {
  local root="$WATCHDOG_ROOT_LINUX"
  local health="cd '$root' && .venv/bin/benchy health --json"
  local up="cd '$root' && setsid nohup .venv/bin/benchy up >/tmp/benchy-up.log 2>&1 < /dev/null &"

  # One look, then one retry (probe_run does the retry): a gate or a card
  # rebuilding the shared venv is not a down API.
  probe_run "$health" "$health" && return 0

  case "$PROBE_OUT" in
    *"No such file or directory"*|*"command not found"*|*": not found"*)
      verdict "Could not determine Benchy API state: '$root/.venv/bin/benchy' is not runnable (probe looked at root $root) - a missing binary, not a down API; not restarting." "$(root_note)"
      return 0 ;;
  esac

  probe_run "$up" "$up" >/dev/null 2>&1
  sleep 4
  if probe_run "$health" "$health"; then
    verdict "Benchy API was down; started it." "$(root_note)"
  else
    verdict "Benchy API is down and did not start (see /tmp/benchy-up.log)." "$(root_note)"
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

# Latest master CI, distinguished four ways: not run yet, cannot run (billing or
# workflow startup), a real failure, and "could not read". Reporting all of them
# as "red" sent the chief chasing the 2026-12-02 billing wall as if it were a
# test regression, and silence on a head with no run yet was the fourth alarm of
# 2026-12-10 (t_7d947e71): the reader could not tell "nothing failed" from
# "nobody looked". A read that fails is retried once, then reported as itself.
CI_REPO="${WATCHDOG_CI_REPO:-KhandelwalChirag/evalops}"
ci_check() {
  local head_short wf_state ci run_id run_status run_conc run_sha run_title
  local jobs_started jobs_failed
  git fetch -q origin master 2>/dev/null || true
  head_short=$(git rev-parse --short origin/master 2>/dev/null || git rev-parse --short HEAD 2>/dev/null || echo "")

  # A disabled workflow explains "no run on the current head" far better than the
  # run list does: on 2026-12-02 the ci workflow sat in `disabled_manually` while
  # every agent assumed the billing wall was the only reason nothing ran.
  wf_state=$(gh api "repos/$CI_REPO/actions/workflows" \
    --jq '[.workflows[] | select(.path == ".github/workflows/ci.yml") | .state][0] // "unknown"' 2>/dev/null)
  if [ -n "${wf_state:-}" ] && [ "$wf_state" != "active" ]; then
    local_evidence "gh api repos/$CI_REPO/actions/workflows (ci.yml state)" "$wf_state" 1
    verdict "master CI workflow is ${wf_state} - no run can start ('gh workflow enable ci.yml')"
    return 0
  fi

  local jq_prog='.[0] | "\(.databaseId)|\(.status)|\(.conclusion // "-")|\(.headSha[0:7])|\(.displayTitle)"'
  local list_cmd="gh run list --branch master --limit 1 --json databaseId,status,conclusion,displayTitle,headSha --jq '$jq_prog'"
  if ! probe_run "$list_cmd" "$list_cmd" local; then
    verdict "Could not determine master CI: 'gh run list --branch master' failed - state unreadable, not red."
    return 0
  fi
  ci="$PROBE_OUT"
  PROBE_OUT="$ci"
  if [ -z "${ci//[[:space:]]/}" ]; then
    verdict "Could not determine master CI: 'gh run list --branch master' returned no run at all (head ${head_short:-unknown}) - not red, just unread."
    return 0
  fi
  IFS='|' read -r run_id run_status run_conc run_sha run_title <<< "$ci"
  if [ -n "${run_sha:-}" ] && [ -n "${head_short:-}" ] && [ "$run_sha" != "$head_short" ]; then
    verdict "master CI has not run on the current head ($head_short); latest run is $run_sha ($run_status/$run_conc)"
  elif [ "${run_conc:-}" = "failure" ]; then
    jobs_started=$(gh run view "$run_id" --json jobs --jq '[.jobs[] | (.steps | length)] | add' 2>/dev/null)
    if [ "${jobs_started:-1}" = "0" ]; then
      verdict "master CI cannot run: no job started on $run_sha (billing or workflow startup) - $run_title"
    else
      jobs_failed=$(gh run view "$run_id" --json jobs \
        --jq '[.jobs[] | select(.conclusion == "failure") | .name] | join(", ")' 2>/dev/null)
      verdict "master CI is red: $run_sha $run_title${jobs_failed:+ (failed: $jobs_failed)}"
    fi
  fi
}

# `--ci-only` runs just the master-CI read; ops/bin/test-watchdog-probes drives
# it with stub `gh`/`git` earlier on PATH, so the suite reads no live run and
# touches no network. It sits above the git-bash `cd` like --api-only.
if [ "${1:-}" = "--ci-only" ]; then
  ci_check
  printf '%s' "$msg"
  exit 0
fi

cd /c/Users/hkhan/evalops 2>/dev/null || exit 0
[ -f ops/STOP ] && exit 0

STATE="${WATCHDOG_STATE:-C:/Users/hkhan/AppData/Local/hermes/cache/benchy-watchdog.state}"

# Report a broken venv instead of letting every interpreter-backed check
# misread it (a missing python used to surface as "Benchy API is down"). The
# probe retried once: gates and cards rebuild this venv under it.
venv_ok=0
if venv_probe; then venv_ok=1; else verdict "$VENV_BROKEN" "$(root_note)"; fi

# Docker Desktop / WSL daemon. Skipped while the venv is broken: `benchy up`
# runs from that interpreter, so starting Docker would only hard-fail. The 30
# tries below ARE this probe's retries, so a single failed look never reaches a
# verdict; the verdict quotes the last real output instead.
if [ "$venv_ok" = 1 ] && ! linux_sh 'docker version >/dev/null 2>&1'; then
  cmd.exe /c start "" "C:\Program Files\Docker\Docker\Docker Desktop.exe" >/dev/null 2>&1
  ok=0
  for _ in $(seq 1 30); do
    sleep 3
    if linux_sh 'docker version >/dev/null 2>&1'; then ok=1; break; fi
  done
  if [ "$ok" = 1 ]; then
    add "Docker was down; started it."
  else
    PROBE_CMD="docker version (30 tries, 3s apart)"
    PROBE_OUT=$(linux_sh 'docker version' 2>&1)
    PROBE_TRIES=1
    PROBE_VIA=$(probe_via)
    verdict "Docker is down and did not start within 90s."
  fi
fi

# Benchy API/worker. Skipped while the venv is broken: a missing interpreter
# used to surface as "Benchy API is down", which is misleading.
if [ "$venv_ok" = 1 ]; then api_check; fi

# Latest master CI via ci_check() above: it distinguishes "has not run on this
# head", "cannot run", "red" (naming the failed jobs), and "could not read".
ci_check

# Orphaned task worktrees block the dispatcher (see worktree_sweep above for the
# full history): move aside the ones whose git admin dir is gone, never one whose
# card still has a live worker or an unexpired claim. Lock the live ones first:
# a registration that a cross-OS `git worktree prune` can delete is the very way
# a worktree becomes an orphan while its worker is still running (2026-12-08).
worktree_lock_guard "$PWD"
worktree_sweep "$PWD"

# Queue pump — respect the running cap from ops/BUDGET.md (5 running cards).
# --max passes the remaining headroom: without it a single pass spawns every
# ready card at once, so completing one parent can burst the board from 3 to 7
# (observed 19:03 when t_1abbc407 completed and released three children).
# An unreadable board is NOT an empty board, but `hermes kanban list` gives no
# stable exit status to separate the two from here, and guessing wrong would stop
# the pump for good -- so this stays a count, not a verdict (see t_7d947e71's
# scope note: the four probed subsystems are venv, API, delivery queue, CI).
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
  local_evidence "test -f ops/reports/daily/${day}.md" "absent: no file at $PWD/ops/reports/daily/${day}.md" 1
  verdict "Daily digest missing for ${day}."
fi

# A sleep/wake gap longer than 2 h is written into that day's report here (see
# host_availability above), so the next digest does not depend on somebody
# reading the event log. Runs after the dead-man switch on purpose: the gap is
# only attached once there is a report to attach it to.
host_availability

# The other half of "why did nothing run": the host was up and the scheduler was
# not (a reboot nobody logged into). Named in the chat on the first tick after
# the gap, and written into the day's report by host_availability above.
scheduler_absence

# A delivery that never settles silently outlives the run that produced it (see
# delivery_audit above).
delivery_audit

# Disk headroom
avail_kb=$(df -Pk /c 2>/dev/null | awk 'NR==2 {print $4}')
if [ -n "${avail_kb:-}" ] && [ "$avail_kb" -lt 5242880 ]; then
  local_evidence "df -Pk /c" "$(df -Pk /c 2>/dev/null | sed -n 2p)" 1
  verdict "Low disk: $((avail_kb / 1024 / 1024)) GB free on C:."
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
