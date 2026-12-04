#!/usr/bin/env python3
"""Decide whether a PR head has review evidence on record (POLICY section 2/3).

Reads `gh pr view <n> --json title,body,files,reviews` on stdin and prints
"<verdict>\\t<detail>":

  ok              approving PR review by <login>
  ok              card note <task>/<comment-id> by <author>
  ok              qa sign-off: <evidence>
  missing-qa      <comma-separated trust-sensitive paths>
  missing-review  (empty detail)

Exit status: 0 for ok, 1 for missing-review, 2 for missing-qa. Every verdict
still prints its line, so a caller that parses stdout is unaffected, and a
plain `if helper ...` gets the same answer as a string comparison. A refusal is
a normal answer here, not a crash: the sweep treats any non-zero as "do not
merge", which is why an uncaught exception also fails closed.

Why this exists (t_3eec7ff3): the sweep merged PR #67 -- a `scripts/` + `tests/`
change -- with no approving review on the PR. POLICY section 2 was satisfied only
because a card comment happened to record the review the night before; nothing in
the merger required it. Autonomy is fine, unrecorded autonomy is not, so the
record is now a precondition and the evidence that satisfied it is logged.

Evidence forms, in the order they are preferred:

  a) an APPROVED review on the PR whose `commit.oid` is *this* head. A review of
     an earlier revision does not authorise a later push. The last APPROVED /
     CHANGES_REQUESTED review by each login decides that login's state, so an
     approval followed by a request-changes on the same head is a refusal.
  b) a comment on the PR's linked card -- the `t_xxxxxxxx` id in the PR title or
     body -- written by a reviewer profile (lead, qa, dev1, dev2, chief) that
     says the change is approved and that the acceptance criteria were checked.
     The comment's author is the reviewer the log names.

The *newest* review-shaped comment on the card governs: a later request-changes
note revokes an earlier approval, because the head that follows a refusal has not
been reviewed. Filtering to approvals first and taking the newest of those would
merge the rework head -- the normal send-back cycle -- on the stale approval.

Trust-sensitive paths (verifier, evidence, gateway, auth, cost, sandbox, and the
merger's own enforcement surface) need `qa` evidence on top: an approving qa
review on the head or a qa card note that approves, and the newest qa note must
be that approval. A lead/dev note alone is refused and the refusal names the
missing sign-off, so a lead-reviewed PR cannot delete the gate that checks it.

Card notes are read from the Kanban board DB read-only, so a wrong path can never
create an empty database. Every read failure (gh down, DB moved) degrades to
"missing-review": this gate fails closed, and a merge blocked by an unreadable
record is visible in the sweep log instead of silent.
"""
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile

REVIEWERS = ("lead", "qa", "dev1", "dev2", "chief")

# POLICY section 3's trust-sensitive surface, as it exists in this tree. A path
# prefix match keeps the list honest: `benchy/auth.py` is covered, a new
# `benchy/authz.py` is not silently claimed to be. Any path naming a sandbox is
# treated as trust-sensitive too.
#
# Three families, one entry each: verifier/gold isolation (secretstore, auth,
# gateway, verification, orchestrator), evidence integrity (hashing, artifacts,
# signing, the evidence stores), and secret handling. The last group is the
# merger itself -- a lead-only note must not authorise deleting or weakening the
# review gate, its lock, its tests, or the policy it enforces.
TRUST_PREFIXES = (
    "benchy/auth.py",
    "benchy/costing.py",
    "benchy/gateway.py",
    "benchy/verification.py",
    "benchy/artifacts.py",
    "benchy/hashing.py",
    "benchy/secrets.py",
    "benchy/signing.py",
    "evalops/core/evidence.py",
    "evalops/core/hashing.py",
    "evalops/core/secretstore.py",
    "evalops/gateway/",
    "evalops/orchestrator/verify.py",
    "evalops/orchestrator/artifact_verify.py",
    "tests/benchy/test_benchy_auth.py",
    "tests/benchy/test_benchy_cost.py",
    "tests/benchy/test_benchy_evidence.py",
    "tests/benchy/test_benchy_gateway.py",
    "tests/benchy/test_benchy_hashing.py",
    "tests/test_gateway.py",
    "tests/test_trust.py",
    "ops/POLICY.md",
    "ops/bin/local-ci-lock.sh",
    "ops/bin/local-ci-sweep.sh",
    "ops/bin/review-evidence.py",
    "ops/bin/test-local-ci-sweep",
)

CARD_ID = re.compile(r"\bt_[0-9a-f]{8}\b")
APPROVE = re.compile(r"\bapprov(?:e|ed|es|al)\b", re.I)
CRITERIA = re.compile(
    r"acceptance[\s-]*(?:criteria|criterion|mapping|check|test|case)", re.I
)
REVIEW = re.compile(r"\breview", re.I)
# A comment can contain "approve" and still refuse the change ("not approved",
# "request changes"). Those never count as evidence, and as the newest
# review-shaped comment they veto an older approval.
HOLD = re.compile(
    r"request(?:ed|ing)?\s+changes|changes\s+requested|not\s+approv|no\s+approval"
    r"|withheld|withholding|withhold\s+approval|approve\s+after",
    re.I,
)


def emit(verdict, detail):
    print("%s\t%s" % (verdict, detail))
    return {"ok": 0, "missing-qa": 2}.get(verdict, 1)


def review_shape(author, body):
    """Is this reviewer comment about the change at all?

    Shape, not approval: a later refusal must displace an earlier approval, so
    every comment that talks like a review is kept and the newest one decides.
    """
    body = body or ""
    if author not in REVIEWERS:
        return False
    return any(rx.search(body) for rx in (REVIEW, APPROVE, CRITERIA, HOLD))


def is_approval(author, body):
    body = body or ""
    if not review_shape(author, body):
        return False
    if not (APPROVE.search(body) and CRITERIA.search(body)):
        return False
    return HOLD.search(body) is None


def linked_card(pr):
    for text in (pr.get("title") or "", pr.get("body") or ""):
        m = CARD_ID.search(text)
        if m:
            return m.group(0)
    return ""


def approving_logins(pr, sha):
    """Logins whose last decisive PR review approves *this* head.

    COMMENTED reviews do not change an approval state, so they are ignored; the
    last APPROVED / CHANGES_REQUESTED review per login is that login's verdict.
    """
    last = {}
    for review in pr.get("reviews") or []:
        state = (review.get("state") or "").upper()
        if state not in ("APPROVED", "CHANGES_REQUESTED"):
            continue
        login = ((review.get("author") or {}).get("login") or "").strip()
        if login:
            last[login] = review
    logins = []
    for login, review in last.items():
        if (review.get("state") or "").upper() != "APPROVED":
            continue
        oid = (review.get("commit") or {}).get("oid") or ""
        if oid == sha:
            logins.append(login)
    return logins


def _snapshot(db_path):
    """Copy the board DB and its WAL into a private temp directory.

    The board lives on a Windows mount (`/mnt/c/...`) when the sweep runs under
    WSL, and opening it there fails with "disk I/O error": SQLite's locking does
    not work over 9p, and `immutable=1` would ignore the WAL and hide a review
    written minutes ago. A private copy answers both: the WAL is replayed
    locally, and nothing ever writes to the live board.

    Returns (temp_dir, db_copy). The caller removes temp_dir.
    """
    tmp = tempfile.mkdtemp(prefix="benchy-kb.")
    copy = os.path.join(tmp, "kanban.db")
    shutil.copyfile(db_path, copy)
    wal = db_path + "-wal"
    if os.path.exists(wal):
        shutil.copyfile(wal, copy + "-wal")
    return tmp, copy


def card_notes(db_path, card):
    """Review-shaped card comments, newest first (highest id first)."""
    if not card or not db_path or not os.path.exists(db_path):
        return []
    try:
        tmp, copy = _snapshot(db_path)
    except Exception:
        return []
    try:
        con = sqlite3.connect(copy)
        try:
            rows = con.execute(
                "select id, author, body from task_comments where task_id = ? order by id desc",
                (card,),
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return [row for row in rows if review_shape(row[1], row[2])]


def main():
    sha = sys.argv[1]
    db_path = sys.argv[2] if len(sys.argv) > 2 else ""
    try:
        pr = json.load(sys.stdin)
    except Exception:
        return emit("missing-review", "")

    files = []
    for entry in pr.get("files") or []:
        if isinstance(entry, dict):
            files.append(entry.get("path") or "")
    trust = [p for p in files if p.startswith(TRUST_PREFIXES) or "sandbox" in p.lower()]
    card = linked_card(pr)
    approvals = approving_logins(pr, sha)
    notes = card_notes(db_path, card)
    newest = notes[0] if notes else None

    # The newest review-shaped comment governs, whoever wrote it: a refusal
    # after an approval is a refusal, not a stale pass.
    if newest is not None and not is_approval(newest[1], newest[2]):
        return emit("missing-review", "")

    if trust:
        qa_latest = next((n for n in notes if n[1] == "qa"), None)
        qa_note = qa_latest if qa_latest and is_approval(qa_latest[1], qa_latest[2]) else None
        qa_login = next((l for l in approvals if l.lower().split("-")[0] == "qa"), "")
        if qa_login:
            return emit("ok", "qa sign-off: approving PR review by %s" % qa_login)
        if qa_note:
            return emit("ok", "qa sign-off: card note %s/%s by qa" % (card, qa_note[0]))
        return emit("missing-qa", ",".join(trust))

    if approvals:
        return emit("ok", "approving PR review by %s" % approvals[-1])
    if newest is not None:
        return emit("ok", "card note %s/%s by %s" % (card, newest[0], newest[1]))
    return emit("missing-review", "")


if __name__ == "__main__":
    sys.exit(main())
