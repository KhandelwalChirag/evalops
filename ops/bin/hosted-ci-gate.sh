#!/usr/bin/env bash
# hosted-ci-gate.sh — POLICY rule 1's hosted half, shared by both merge paths.
#
# ops/POLICY.md §1 has required, since t_6764707c, that the hosted `ci` workflow
# be green on the exact head SHA. No code read it: `merge_pr` gated on the
# `local-ci` commit status alone, so PR #95 merged with `docker` red on its head
# while the policy claimed otherwise (t_cb33cb6e). The rule and the tool are now
# the same code, and `ops/bin/lead-sweep --merge` reads it too.
#
# `hosted_verdict <sha>` is the API. One line on stdout:
#   green        the newest completed run is success, and every job in it is
#                success (or a nightly-only job that skipped by design)
#   pending      a run for that SHA is queued or in progress: wait
#   absent       no run exists for that SHA yet: missing is not a pass
#   red:<jobs>   a completed run failed, was cancelled, timed out or skipped a
#                required job; <jobs> is a `;`-separated `job:conclusion` list
#   ?            the API read failed: not a pass
#
# The bootstrap exception (`ops/ci/hosted-gate-exceptions`) can only excuse a job
# that master's newest completed run fails too. That is what makes it safe: it
# can never excuse a failure the head introduced, and it retires by itself --
# once master is green no listed job matches anything, so the file is inert.
#
# A refusal owes a remedy (t_828f7c3c). `hcg_retry_red` re-runs this head's
# failed hosted jobs once, on the same code, because an *inherited* red -- one
# the base carried before the fix merged -- is indistinguishable at run level
# from a red this diff introduced, and PR #132 sat behind a refusal that implied
# no next step at all. A second attempt on unchanged code separates a flake from
# a real failure; a re-run that stays red is a real red, and then the refusal
# comment names the jobs and what would clear them. The marker comment is the
# record of the attempt, so the sweep stays stateless across passes and does not
# re-run a red head every tick.
#
# Knobs (env): HCG_GH (gh binary), HCG_REPO (owner/repo),
#   HCG_EXCEPTIONS (exception file), HCG_NIGHTLY (jobs that skip on PRs).
#
# Acceptance suite: ops/bin/test-hosted-ci-gate (run by ops/bin/local-ci.sh).

HCG_GH="${HCG_GH:-gh}"
HCG_REPO="${HCG_REPO:-KhandelwalChirag/evalops}"
HCG_NIGHTLY="${HCG_NIGHTLY:-provider agent-eval harness-matrix}"

# Runs for one commit / for master. Both read `ci` only: another workflow's red
# is a different gate and mixing them is how a green here stops meaning one
# thing.
hcg_runs_for_commit() {  # <sha> -> JSON array of runs, rc!=0 when unreadable
  "$HCG_GH" run list --workflow ci --repo "$HCG_REPO" --commit "$1" --limit 20 \
    --json databaseId,status,conclusion,headSha,createdAt 2>/dev/null
}

hcg_runs_for_master() {
  "$HCG_GH" run list --workflow ci --repo "$HCG_REPO" --branch master --limit 20 \
    --json databaseId,status,conclusion 2>/dev/null
}

# hcg_bad_jobs <run-id>: the jobs that are not a pass, as `job:conclusion`.
# Job level, not run level: a job that skipped still leaves the run's own
# conclusion at `success`, and a skipped required check is a bug, never a pass
# (POLICY §1). A nightly-only job skipping on a PR is the one by-design skip.
hcg_bad_jobs() {
  local jobs
  jobs=$("$HCG_GH" run view "$1" --repo "$HCG_REPO" --json jobs 2>/dev/null) || return 1
  printf '%s' "$jobs" | HCG_NIGHTLY="$HCG_NIGHTLY" python3 -c '
import json, os, sys
nightly = set(os.environ.get("HCG_NIGHTLY", "").split())
try:
    jobs = (json.load(sys.stdin) or {}).get("jobs") or []
except Exception:
    raise SystemExit(1)
out = []
for j in jobs:
    name = (j.get("name") or "?").strip()
    concl = j.get("conclusion") or j.get("status") or "unknown"
    if concl == "success":
        continue
    if concl == "skipped" and name in nightly:
        continue
    out.append("%s:%s" % (name, concl))
print("\n".join(out))
'
}

# hcg_pick <sha>: run-level state only, no job reads. `red` carries the run ids
# so the caller can name the jobs that actually failed.
hcg_pick() {
  local runs
  runs=$(hcg_runs_for_commit "$1") || { echo '?'; return 0; }
  printf '%s' "$runs" | python3 -c '
import json, sys
sha = sys.argv[1]
try:
    rows = [r for r in (json.load(sys.stdin) or []) if (r.get("headSha") or "") == sha]
except Exception:
    print("?"); raise SystemExit
if not rows:
    print("absent"); raise SystemExit
rows.sort(key=lambda r: (r.get("createdAt") or "", r.get("databaseId") or 0))
done = [r for r in rows if (r.get("status") or "") == "completed"]
red = [r for r in done if (r.get("conclusion") or "") != "success"]
if red:
    print("red " + " ".join(str(r.get("databaseId")) for r in red[-3:])); raise SystemExit
if len(done) != len(rows):
    print("pending"); raise SystemExit
if not done:
    print("absent"); raise SystemExit
print("green %s" % done[-1].get("databaseId"))
' "$1" 2>/dev/null || echo '?'
}

# hosted_verdict <sha>: the one function the merge paths call.
hosted_verdict() {
  local sha="$1" pick id bad names tmp
  pick=$(hcg_pick "$sha")
  case "$pick" in
    green\ *)
      if ! bad=$(hcg_bad_jobs "${pick#green }"); then echo '?'; return 0; fi
      if [ -z "$bad" ]; then echo green; else echo "red:$(printf '%s' "$bad" | paste -sd ';' -)"; fi
      ;;
    red\ *)
      tmp=$(mktemp "${TMPDIR:-/tmp}/hcg.XXXXXX") || { echo '?'; return 0; }
      for id in ${pick#red }; do
        if bad=$(hcg_bad_jobs "$id"); then
          if [ -n "$bad" ]; then printf '%s\n' "$bad" >>"$tmp"; fi
        else
          printf 'run-%s:unreadable\n' "$id" >>"$tmp"
        fi
      done
      names=$(sort -u "$tmp" | paste -sd ';' -)
      rm -f "$tmp"
      [ -n "$names" ] || names="run-failed"
      echo "red:$names"
      ;;
    *) echo "$pick" ;;
  esac
}

# The newest completed `ci` run on master, and the jobs it failed. Skipped
# pending runs rather than waiting: master is mid-run for ~20 minutes after
# every merge, and the exception must still be answerable in that window.
hcg_master_red_jobs() {
  local runs id jobs
  runs=$(hcg_runs_for_master) || return 0
  id=$(printf '%s' "$runs" | python3 -c '
import json, sys
try:
    rows = json.load(sys.stdin) or []
except Exception:
    raise SystemExit(0)
done = [r for r in rows if (r.get("status") or "") == "completed"]
if done:
    print(done[0].get("databaseId"))
' 2>/dev/null) || return 0
  [ -n "$id" ] || return 0
  jobs=$(hcg_bad_jobs "$id" 2>/dev/null) || return 0
  printf '%s' "$jobs" | sed 's/:.*$//' | sed '/^$/d'
}

# hcg_excused <jobs>: "<job> → <card>; " for every red job that is both listed
# in the exception file and red on master too. Empty output means no job on the
# head is excused.
hcg_excused() {
  local jobs="$1" f job card reason master out=""
  f="${HCG_EXCEPTIONS:-}"
  [ -n "$f" ] && [ -f "$f" ] || return 0
  master=$(hcg_master_red_jobs)
  [ -n "$master" ] || return 0
  while IFS='|' read -r job card reason; do
    case "${job:-}" in ''|\#*) continue ;; esac
    printf '%s\n' "$master" | grep -qxF -- "$job" || continue
    printf '%s' "$jobs" | tr ';' '\n' | sed 's/:.*$//' | grep -qxF -- "$job" || continue
    out="${out}${job} → ${card}; "
  done <"$f"
  printf '%s' "$out"
}

# hcg_unexcused <jobs> <excused>: the red jobs the exception does not cover.
# Non-empty output is a refusal: a red job is unexcused unless master fails the
# same job and a card owns that red.
hcg_unexcused() {
  local jobs="$1" excused="$2" j n
  # `printf '%s\n'` matters: without the terminator the last job is an
  # unterminated line, `read` returns non-zero on it, and the loop silently
  # drops the final red -- i.e. it would excuse a red by forgetting it.
  printf '%s\n' "$jobs" | tr ';' '\n' | while IFS= read -r j; do
    [ -z "$j" ] && continue
    n=${j%%:*}
    case "$excused" in *"$n → "*) continue ;; esac
    printf '%s\n' "$j"
  done
}

# hcg_marker_seen <pr> <marker>: 0 when a comment carrying <marker> is already on
# the PR. A failed read counts as seen: the merge is refused either way, and
# guessing "not seen" is what spams a thread the sweep re-reads every tick.
hcg_marker_seen() {
  local pr="$1" marker="$2"
  "$HCG_GH" pr view "$pr" --repo "$HCG_REPO" --json comments 2>/dev/null \
    | HCG_MARKER="$marker" python3 -c '
import json, os, sys
try:
    rows = (json.load(sys.stdin) or {}).get("comments") or []
except Exception:
    print("seen"); raise SystemExit
m = os.environ["HCG_MARKER"]
print("seen" if any(m in (c.get("body") or "") for c in rows) else "no")
' 2>/dev/null | grep -qx seen
}

# hcg_comment <pr> <body-file>: post, never fail the caller. The comment is the
# audit trail, not the gate; a publish error must not swallow the decision.
hcg_comment() {
  "$HCG_GH" pr comment "$1" --repo "$HCG_REPO" --body-file "$2" >/dev/null 2>&1 || true
}

# hcg_red_runs <sha>: the ids of this head's completed red `ci` runs. Empty
# output means there is nothing a `--failed` re-run could help: no run at all, a
# run still going, or a red that is job-level only (a required job that skipped
# inside a `success` run -- no failed job to re-run, and the refusal comment is
# the right answer).
hcg_red_runs() {
  local pick
  pick=$(hcg_pick "$1")
  case "$pick" in red\ *) printf '%s\n' "${pick#red }" ;; esac
}

# hcg_retry_red <pr> <sha> <jobs>: the remedy a hosted-red refusal owes
# (t_828f7c3c). Re-runs the failed hosted jobs on the *same* head, so the code
# under test does not change: a red that is older than the fix that cleared it
# on master, and a flake, both come back green here; a red this diff introduced
# comes back red, and the next pass refuses it with the job names.
#
# 0 = a re-run was triggered and HCG_REMEDY says what; the caller must not gate
# or merge this pass -- the run it would have decided on is now in flight, and
# the next pass re-decides on the new verdict. 1 = no re-run happened and
# HCG_REMEDY says why (an attempt on this head already exists, there was no
# failed run to re-run, or the API refused), so the caller refuses and names the
# jobs in a comment. Once per head, keyed by the marker comment: the sweep is
# stateless across passes and must never re-run a red head every tick.
hcg_retry_red() {
  local pr="$1" sha="$2" jobs="$3" marker ids id rerun="" body
  marker="hosted-ci remedy: rerun ${sha:0:12}"
  if hcg_marker_seen "$pr" "$marker"; then
    HCG_REMEDY="the re-run on this head was already tried"
    return 1
  fi
  ids=$(hcg_red_runs "$sha")
  if [ -z "$ids" ]; then
    HCG_REMEDY="no failed hosted run to re-run"
    return 1
  fi
  for id in $ids; do
    # `--failed` only: the jobs that passed stay passed, so the run's own
    # conclusion turns success only if the red was not real.
    if "$HCG_GH" run rerun "$id" --repo "$HCG_REPO" --failed >/dev/null 2>&1; then
      rerun="${rerun}${rerun:+,}$id"
    fi
  done
  if [ -z "$rerun" ]; then
    HCG_REMEDY="the re-run was refused by the API"
    return 1
  fi
  HCG_REMEDY="re-ran the failed hosted jobs (run $rerun) on the same head"
  body=$(mktemp "${TMPDIR:-/tmp}/hcgretry.XXXXXX") && {
    {
      echo "hosted-ci remedy: re-ran the failed hosted jobs on ${sha:0:12}."
      echo
      echo "Red on this head:"
      printf '%s' "$jobs" | tr ';' '\n' | sed 's/^/- /'
      echo
      echo "The re-run is the same code on the same head, so it separates a flake -- or a red inherited from a base that was red before the fix landed -- from a failure this diff introduced. If it comes back red the failure is real here, and the next pass refuses with the job names above. Push the fix, or \`gh pr update-branch\` to pick up the master that fixed it."
      echo
      echo "<!-- $marker -->"
    } >"$body"
    hcg_comment "$pr" "$body"
    rm -f "$body"
  }
  return 0
}

# hcg_comment_refusal <pr> <sha> <jobs> [why]: say why on the PR, once per head.
# The sweep re-reads every tick, so a head that stays red must not storm the
# thread; the marker is the dedupe and a failed read counts as "already said".
# <why> is the remedy already spent on this head, so the thread records that the
# red outlived an unchanged re-run instead of reading like a first-pass guess.
hcg_comment_refusal() {
  local pr="$1" sha="$2" jobs="$3" why="${4:-}" marker body
  marker="hosted-ci gate: ${sha:0:12}"
  hcg_marker_seen "$pr" "$marker" && return 0
  body=$(mktemp "${TMPDIR:-/tmp}/hcgres.XXXXXX") || return 0
  {
    echo "hosted-ci gate: refusing to merge ${sha:0:12}."
    echo
    echo "Failing on this head:"
    printf '%s' "$jobs" | tr ';' '\n' | sed 's/^/- /'
    echo
    if [ -n "$why" ]; then
      echo "Already tried on this head: ${why}. The red is still there, so no later sweep pass will clear it on its own. Push the fix, or \`gh pr update-branch\` to pick up the master that fixed it; the next pass reads the new head."
    else
      echo "Push the fix, or \`gh pr update-branch\` to pick up a fixed master; the next pass reads the new head."
    fi
    echo
    echo "ops/POLICY.md rule 1 requires the hosted \`ci\` workflow to be green on the exact head SHA. A red, cancelled, skipped or missing job blocks the merge exactly as a red \`local-ci\` does."
    echo
    echo "<!-- $marker -->"
  } >"$body"
  hcg_comment "$pr" "$body"
  rm -f "$body"
}
