#!/usr/bin/env bash
# Print the store-side provenance of the PASSes `ops/NORTH_STAR.md` counts.
#
# The number in NORTH_STAR is only a measurement if it can be re-derived from the
# run store. This prints, for every completed run with a non-excluded PASS trial
# on a real model: the task, the attempts, how the run was started
# (`run.queued` reason), and the bundle digest. `produced_by` is `handoff` only
# when the store says `handoff evaluate`; everything else is `manual`.
# Fixture-model runs (`fixture-model`, `fake://benchy`) are tallied but never
# counted: they are a harness self-test, not a capability measurement.
#
# Usage:  bash ops/bin/north-star-provenance.sh [run_id ...]
#         (no arguments = every real-model PASS run in the store)
set -uo pipefail

if ! command -v wsl >/dev/null 2>&1; then
  echo "north-star-provenance: this host has no 'wsl'; the live store is read on the Linux side" >&2
  exit 1
fi

home="${BENCHY_HOME:-/home/devstop/.benchy}"

wsl bash -lc "BENCHY_HOME_OVERRIDE='$home' python3 -" <<'PY'
import json
import os
import sqlite3
import sys

home = os.environ.get("BENCHY_HOME_OVERRIDE") or os.environ.get("BENCHY_HOME") or os.path.expanduser("~/.benchy")
db_path = os.path.join(home, "benchy.db")
if not os.path.exists(db_path):
    print("north-star-provenance: no store at %s" % db_path, file=sys.stderr)
    sys.exit(1)

db = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
db.row_factory = sqlite3.Row

wanted = set(sys.argv[1:])
sql = """
select t.run_id, t.task_id, t.verdict, t.excluded, t.attempts, t.model_id, r.status,
       (select json_extract(e.data_json, '$.reason') from events e
         where e.run_id = t.run_id and e.kind = 'run.queued' limit 1) as reason
  from trials t join runs r on r.run_id = t.run_id
 where t.verdict = 'PASS' and t.excluded = 0 and r.status = 'COMPLETED'
 order by r.started_at, t.run_id
"""
rows = [dict(r) for r in db.execute(sql)]
real = [r for r in rows if "fixture" not in (r["model_id"] or "")]
fixture = [r for r in rows if "fixture" in (r["model_id"] or "")]
if wanted:
    real = [r for r in real if r["run_id"] in wanted]

print("store: %s" % db_path)
print()
print("| run_id | task | model | attempts | produced_by | run.queued reason | bundle_digest |")
print("|---|---|---|---|---|---|---|")
handoff = 0
tasks = set()
for r in real:
    digest = ""
    mpath = os.path.join(home, "runs", r["run_id"], "bundle", "manifest.json")
    if os.path.exists(mpath):
        try:
            digest = json.load(open(mpath)).get("digest", "")
        except (OSError, ValueError):
            digest = "unreadable"
    reason = r["reason"] or ""
    produced = "handoff" if reason == "handoff evaluate" else "manual"
    handoff += produced == "handoff"
    tasks.add(r["task_id"])
    print("| %s | %s | %s | %s | %s | %s | %s |" % (
        r["run_id"], r["task_id"], r["model_id"], r["attempts"], produced, reason, digest))

print()
print("Real-agent PASS = %d distinct healthy tasks, %d PASS runs (handoff: %d of %d)"
      % (len(tasks), len(real), handoff, len(real)))
print("not counted: %d PASS runs on a fixture model (harness self-test, not a capability measurement)" % len(fixture))
if not wanted:
    tally = db.execute(
        "select json_extract(data_json, '$.reason') as reason, count(*) as c "
        "from events where kind = 'run.queued' group by reason order by c desc"
    ).fetchall()
    print("run.queued reasons: " + " · ".join("%s %d" % (t["reason"], t["c"]) for t in tally))
PY
