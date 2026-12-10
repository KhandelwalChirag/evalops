#!/usr/bin/env bash
# Benchy watchdog: silent when healthy, prints only state changes.
# Acceptance tests: ops/bin/test-watchdog-venv (venv + API probes) and
# ops/bin/test-watchdog-worktrees (the orphan sweep) — both drive this file
# through their own --*-only entrypoint and touch no live state.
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

msg=""
add() { msg="${msg}$1"$'\n'; }

# `--probe-only` runs just the venv check and reports it; ops/bin/test-watchdog-venv
# drives this so no docker/gh/dispatch side effect fires during the test.
if [ "${1:-}" = "--probe-only" ]; then
  if venv_probe; then exit 0; fi
  printf '%s\n' "$VENV_BROKEN"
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
  local db="${1:-}" sql="${2:-}" bin c
  [ -f "$db" ] || return 1
  bin=$(command -v sqlite3 2>/dev/null)
  if [ -z "${bin:-}" ]; then
    for c in /c/msys64/mingw64/bin/sqlite3 /mingw64/bin/sqlite3 /usr/bin/sqlite3; do
      [ -x "$c" ] && { bin="$c"; break; }
    done
  fi
  if [ -n "${bin:-}" ]; then
    "$bin" -readonly -noheader -separator '|' "$db" "$sql" 2>/dev/null </dev/null | tr -d '\r'
  elif command -v python3 >/dev/null 2>&1; then
    WD_DB="$db" WD_SQL="$sql" python3 - <<'PY' 2>/dev/null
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

# ---- Delivery queue audit ---------------------------------------------------
# A send handed to the durable delivery queue that never settles leaves the job's
# last_status at `delivery_queued`: `hermes cron list` says "Delivery still in
# progress" and the digest's arrival can never be confirmed from the job record.
# Two shapes are reported, because the failure has two halves:
#   * a row still `pending`/`delivering` in <home>/cron/deliveries.db more than
#     DELIVERY_STALE_MIN old - the live queue is stuck, the send goes nowhere;
#   * a `last_delivery_queued` marker in <home>/cron/jobs.json whose run ended
#     more than DELIVERY_STALE_MIN ago - a marker that never cleared.
# The marker alone is not evidence of a lost send, which is what 2026-12-10
# taught: chief-morning, chief-evening, lead-shift, marketeer-scan and qa-nightly
# all carried one while their briefs had already arrived, because the marker is
# cleared only by a LATER run's bookkeeping and a job whose next fire is far away
# keeps it. Reporting it as a stuck send sent a human to the job record, then the
# gateway, then a restart to learn "0 rows, it went fine". So the marker is
# cross-checked against the store that owns its send before anything is reported:
#   * canonical lane (`execution_id`) -> <home>/cron/deliveries.db, then a
#     <home>/cron/deliveries.db `delivery_tombstones` row, which is what a
#     consumed delivery leaves behind;
#   * bot-chat lane (`delivery_id`) -> <target home>/runtime/bot_live_delivery/
#     <id>.json receipt (target home = profiles/<name> for `bot-chat:<name>`),
#     then <home>/cron/bot_chat_pending/<id>.json for a send a stopped owner has
#     not admitted yet.
# Still pending/delivering/failed there: a real stuck delivery, and the alarm
# names the store consulted plus the status it gave. In none of them: the send
# was consumed and only the marker is stale, so it is cleared in place - the same
# edit the scheduler's own bookkeeping makes - and nothing is reported, because
# there is nothing wrong with the delivery to report.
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
delivery_audit() {
  local home label db rows status created name since age age_h age_m channel key store
  [ -d "$WATCHDOG_HERMES" ] || return 0
  for home in "$WATCHDOG_HERMES" "$WATCHDOG_HERMES"/profiles/*/; do
    home="${home%/}"
    label=$(home_label "$home")

    db="$home/cron/deliveries.db"
    if [ -f "$db" ]; then
      rows=$(db_rows "$db" "select status, created_at from deliveries
                             where status in ('pending','delivering')
                               and (julianday('now') - julianday(created_at)) * 1440 > $DELIVERY_STALE_MIN
                             order by created_at limit 3;")
      while IFS='|' read -r status created; do
        [ -n "${status:-}" ] || continue
        add "Stuck delivery queue: $label has a send still '${status}' since $(humantime "$created") (over ${DELIVERY_STALE_MIN}m) - an unsettled send is never replayed, so this one is lost."
      done <<<"${rows:-}"
    fi

    # The jobs.json half needs a JSON reader; without python3 the deliveries.db
    # half above still reports a live stuck queue, so this degrades rather than
    # lying. Output rows are "name|last_run_at|channel|id|store|status", one per
    # STUCK send only: a marker whose id resolves in no store is cleared in place
    # and prints nothing.
    db="$home/cron/jobs.json"
    if [ -f "$db" ] && command -v python3 >/dev/null 2>&1; then
      rows=$(WD_JOBS="$db" WD_HOME="$home" WD_HERMES="$WATCHDOG_HERMES" \
             WD_STALE_MIN="$DELIVERY_STALE_MIN" python3 - <<'PY' 2>/dev/null
import datetime, json, os, sqlite3, sys

jobs_file = os.environ["WD_JOBS"]
home = os.environ["WD_HOME"]
hermes = os.environ["WD_HERMES"]
stale_min = float(os.environ["WD_STALE_MIN"])

# A row or tombstone that says the send landed; anything else in these stores is
# an unsettled send. Receipts say `settled` once the target admitted the turn.
RESOLVED_DB = {"delivered", "suppressed"}
RESOLVED_SEND = {"settled", "suppressed"}


def read_json(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def stamp(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def db_cell(db, sql, key):
    """(status, readable). `readable` is False when the file exists but cannot be read."""
    if not os.path.isfile(db):
        return (None, True)
    try:
        con = sqlite3.connect("file:" + db.replace("?", "%3f") + "?mode=ro", uri=True)
    except sqlite3.Error:
        return (None, False)
    try:
        row = con.execute(sql, (key,)).fetchone()
    except sqlite3.Error as exc:
        # An older ledger with no tombstones table is empty, not unreadable.
        return (None, "no such table" in str(exc).lower())
    finally:
        con.close()
    return (None if row is None or row[0] is None else str(row[0]), True)


def verdict(key, channel):
    """(state, store consulted, status it reported) for one delivery id.

    state is `resolved` (the send landed or was consumed), `stuck` (a store says
    it never settled) or `unknown` (a store exists but cannot be read). Unknown
    keeps the marker: a watchdog that writes must never read a broken ledger as
    "it went fine".
    """
    db = os.path.join(home, "cron", "deliveries.db")
    status, readable = db_cell(db, "select status from deliveries where execution_id = ?", key)
    if not readable:
        return ("unknown", "cron/deliveries.db", "unreadable")
    if status is not None:
        return ("resolved" if status in RESOLVED_DB else "stuck", "cron/deliveries.db", status)
    status, readable = db_cell(db, "select terminal_status from delivery_tombstones where execution_id = ?", key)
    if not readable:
        return ("unknown", "cron/deliveries.db", "unreadable")
    if status is not None:
        return ("resolved" if status in RESOLVED_DB else "stuck", "cron/deliveries.db tombstone", status)
    target = home
    if channel.startswith("bot-chat:"):
        name = channel.split(":", 1)[1].strip()
        if name:
            candidate = os.path.join(hermes, "profiles", name)
            if os.path.isdir(candidate):
                target = candidate
        path = os.path.join(target, "runtime", "bot_live_delivery", key + ".json")
        receipt = read_json(path)
        if receipt is not None and receipt.get("status"):
            status = str(receipt["status"])
            return ("resolved" if status in RESOLVED_SEND else "stuck",
                    "runtime/bot_live_delivery receipt", status)
        if os.path.isfile(path):
            return ("unknown", "runtime/bot_live_delivery receipt", "unreadable")
    path = os.path.join(home, "cron", "bot_chat_pending", key + ".json")
    pending = read_json(path)
    if pending is not None and pending.get("status"):
        status = str(pending["status"])
        if status == "transferred":
            status = str(pending.get("receipt_status") or "transferred")
        return ("resolved" if status in RESOLVED_SEND else "stuck", "cron/bot_chat_pending record", status)
    if os.path.isfile(path):
        return ("unknown", "cron/bot_chat_pending record", "unreadable")
    # No store has it: the send was consumed and only the marker is stale.
    return ("resolved", "no record", "consumed")


before = stamp(jobs_file)
doc = read_json(jobs_file)
if doc is None:
    sys.exit(0)
jobs = doc.get("jobs")
if isinstance(jobs, dict):
    jobs = list(jobs.values())
if not isinstance(jobs, list):
    sys.exit(0)

now = datetime.datetime.now(datetime.timezone.utc)
stale = datetime.timedelta(minutes=stale_min)
changed = False
for job in jobs:
    if not isinstance(job, dict):
        continue
    marker = job.get("last_delivery_queued")
    if not isinstance(marker, dict) or not marker:
        continue
    since = None
    try:
        since = datetime.datetime.fromisoformat(str(job.get("last_run_at") or "").replace("Z", "+00:00"))
    except ValueError:
        pass
    if since is None:
        continue
    if since.tzinfo is None:
        since = since.replace(tzinfo=datetime.timezone.utc)
    if now - since <= stale:
        continue  # fresh: this send's own bookkeeping has not landed yet
    name = job.get("name") or job.get("id") or "?"
    keep = {}
    for channel, entry in marker.items():
        key = None
        if isinstance(entry, dict):
            for field in ("execution_id", "delivery_id"):
                value = entry.get(field)
                if (isinstance(value, str) and value
                        and value == os.path.basename(value) and value not in (".", "..")):
                    key = value
                    break
        if key is None:
            keep[channel] = entry  # unknown shape: never guess, never clear
            continue
        state, store, status = verdict(key, str(channel))
        if state == "stuck":
            keep[channel] = entry
            print("%s|%s|%s|%s|%s|%s" % (name, since.isoformat(), channel, key, store, status))
        elif state == "unknown":
            keep[channel] = entry  # a store nobody can read proves nothing either way
    if keep == marker:
        continue
    job["last_delivery_queued"] = keep or None
    changed = True

# Lone-writer guard: only replace a jobs.json nothing touched since we read it,
# so a scheduler save that landed in between keeps its own copy and the next tick
# retries. The payload matches cron/jobs.py's own save shape byte for byte.
if not changed or not isinstance(doc.get("jobs"), list) or stamp(jobs_file) != before:
    sys.exit(0)
tmp = jobs_file + ".watchdog.tmp"
payload = {"jobs": jobs, "updated_at": datetime.datetime.now().astimezone().isoformat()}
try:
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, jobs_file)
except OSError:
    try:
        os.unlink(tmp)
    except OSError:
        pass
PY
)
      # The Windows python ends its rows with CRLF; a trailing CR would ride into
      # the last field and make the status read 'pending\r'.
      rows="${rows//$'\r'/}"
      while IFS='|' read -r name since channel key store status; do
        [ -n "${name:-}" ] && [ -n "${since:-}" ] || continue
        age=$(( $(date +%s) - $(date -d "$since" +%s 2>/dev/null || date +%s) ))
        age_h=$((age / 3600)); age_m=$((age % 3600 / 60))
        add "Stuck delivery queue: $name ($label) carries a queued-delivery marker from $(humantime "$since") (${age_h}h ${age_m}m) for $channel: $store reports '${status}' for delivery ${key:0:12} - the send never settled."
      done <<<"${rows:-}"
    fi
  done
}

# `--host-only` / `--deliveries-only` run one hook each and print what it would
# add; ops/bin/test-watchdog-host drives them against scratch roots and a stub
# event log, so the suite never reads this host's report or live cron state.
if [ "${1:-}" = "--host-only" ]; then
  host_availability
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

# A sleep/wake gap longer than 2 h is written into that day's report here (see
# host_availability above), so the next digest does not depend on somebody
# reading the event log. Runs after the dead-man switch on purpose: the gap is
# only attached once there is a report to attach it to.
host_availability

# A delivery that never settles silently outlives the run that produced it (see
# delivery_audit above).
delivery_audit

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
