#!/usr/bin/env python3
"""Decide whether a PR head has review evidence on record (POLICY section 2/3).

Reads `gh pr view <n> --json title,body,files,reviews` on stdin and prints
"<verdict>\\t<detail>":

  ok              approving PR review by <login>
  ok              card note <task>/<comment-id> by <author>
  ok              qa sign-off: <evidence>
  missing-qa      <comma-separated trust-sensitive paths>
  missing-review  <why> (diagnostic: no approval, a refusal, or unreadable input)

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
  c) a *verdict comment* on the PR: a review whose body carries the marker
     `review-verdict: reviewer=<role> verdict=approve|changes-requested
     head=<sha>`. GitHub refuses a formal APPROVED review on a PR the
     authenticated account authored, and every PR here is authored by that one
     account -- `gh pr review <n> --approve` answers "Can not approve your own
     pull request" (t_fa41aa62) -- so `reviewDecision` is permanently empty and
     is never evidence: nothing here reads it. The marker names the head it
     reviewed, so one naming an earlier head authorises nothing, and the newest
     marker at this head governs, so a later changes-requested revokes an
     earlier approve. The heading qa wrote before the marker existed
     (`## qa delta sign -- verdict APPROVE at head <sha>`) is read too: it names
     its own role and is the same claim. `ops/bin/review-sign` posts the marker.

The *newest verdict on the head* governs: a later request-changes revokes an
earlier approval, and an approval that follows one is the rework sign-off,
because the head that follows a refusal has not been reviewed. A *card note* is
not bound to a revision, so it only decides when the head carries no verdict of
its own -- read first, round 1's "request changes: rebase" vetoed every rebased
head that followed, and no marker could clear it (PR #169, t_fa41aa62).

A verdict is not inferred from vocabulary. A comment counts only when it states
the outcome: the approval verb ("approve"/"approved", never the noun "approval")
in a heading (`## Review ...: APPROVED`), in a
`Verdict:`/`Decision:`/`Outcome:`/`Sign-off:` line, or in a sentence the
reviewer opens with ("Reviewed the diff and approved it"). A refusal is stated
the same way -- a hold phrase in a heading, in a verdict line, or opening a
refusal sentence ("I request changes: ...") -- so an approval that mentions the
previous round ("the changes requested in round 1 are addressed") is not read as
a refusal. An ordinary handoff -- "implemented the fix, the acceptance criteria
are covered, the approved path is exercised" -- mentions the words and states no
verdict, so it is neither evidence nor a veto; neither is a comment that merely
*quotes* this rule, and a comment that disclaims being a review ("nothing here is
a review of this head") is never evidence. Fenced code blocks are ignored, so
quoting an earlier approval does not re-approve a head. That is the difference
between a review and a comment about a review.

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
    "benchy/guardian.py",
    "benchy/http_security.py",
    "benchy/network_policy.py",
    "benchy/verification.py",
    "benchy/artifacts.py",
    "benchy/hashing.py",
    "benchy/secrets.py",
    "benchy/signing.py",
    "benchy/execution/",
    "benchy/fixtures/",
    "evalops/core/evidence.py",
    "evalops/core/hashing.py",
    "evalops/core/secretstore.py",
    "evalops/gateway/",
    "evalops/orchestrator/verify.py",
    "evalops/orchestrator/artifact_verify.py",
    "scripts/security_audit.py",
    "tests/benchy/test_benchy_auth.py",
    "tests/benchy/test_benchy_cost.py",
    "tests/benchy/test_benchy_evidence.py",
    "tests/benchy/test_benchy_gateway.py",
    "tests/benchy/test_benchy_hashing.py",
    "tests/test_gateway.py",
    "tests/test_trust.py",
    "ops/POLICY.md",
    "ops/bin/landing-pass.sh",
    "ops/bin/lead-sweep",
    "ops/bin/local-ci-lock.sh",
    "ops/bin/local-ci-sweep.sh",
    "ops/bin/review-evidence.py",
    "ops/bin/review-gate.sh",
    "ops/bin/review-sign",
    "ops/bin/test-local-ci-sweep",
)

CARD_ID = re.compile(r"\bt_[0-9a-f]{8}\b")
# The approval VERB only. The noun "approval" is what a comment *about* the rule
# uses ("the gate requires an approval word", "approval should stay manual"), and
# that must never authorise a merge.
APPROVE = re.compile(r"\bapprov(?:e|ed)\b", re.I)
CRITERIA = re.compile(
    r"acceptance[\s-]*(?:criteria|criterion|mapping|check|test|case)", re.I
)
# A comment can contain a hold phrase and still approve the change ("the changes
# requested in round 1 are all addressed"). HOLD is vocabulary; verdict_refuses()
# decides whether the refusal is actually *stated*.
HOLD = re.compile(
    r"request(?:ed|ing)?\s+changes|changes\s+(?:are\s+)?requested|not\s+approv"
    r"|no\s+approval|withheld|withholding|withhold\s+approval",
    re.I,
)
# A disclaimer: the comment says of itself that it is not a review. It is never
# evidence, whatever else it contains.
NOT_A_REVIEW = re.compile(
    r"\b(?:not|never)\s+(?:a|an)\s+review\b"
    r"|nothing\s+(?:here|below)\s+is\s+a\s+review"
    r"|no\s+review\s+of\s+(?:this|the)\b"
    r"|\bnot\s+reviewed\b",
    re.I,
)
# A verdict is stated, not implied: in a heading, in one of these labelled lines,
# or in a sentence saying the change was reviewed and approved. Everything else
# is prose *about* a review -- a handoff, a status note -- and is ignored.
HEADING = re.compile(r"^\s{0,3}#{1,6}\s")
# A labelled line must start with the label, optionally qualified by the
# reviewer or "final"/"overall": "QA sign-off: APPROVED" and "Final verdict:" are
# verdict lines; "labelled verdict line" in prose about this rule is not.
VERDICT = re.compile(
    r"^\s*(?:[-*+]\s*)?(?:\*\*)?\s*"
    r"(?:(?:qa|lead|dev[12]|chief|final|overall)\s+)?"
    r"(verdict|decision|outcome|sign[\s-]?off|recommendation)\b",
    re.I,
)
REVIEWED_APPROVED = re.compile(
    r"^\s*(?:[-*+]\s*)?(?:I\s+(?:have\s+)?)?reviewed\b[^\n]{0,160}?\bapproved\b", re.I
)
# A refusal must open its own sentence/line; mentioning the previous round's
# "changes requested" in prose is not a refusal of this head.
REFUSAL = re.compile(
    r"^\s*(?:[-*+]\s*)?(?:\*\*)?\s*(?:I\s+)?(?:hereby\s+|must\s+|will\s+|would\s+|am\s+)?"
    r"(?:request(?:ing)?\s+changes|changes\s+(?:are\s+)?requested"
    r"|not\s+approv|do\s+not\s+approve|withhold(?:ing)?\s+(?:my\s+)?approval"
    r"|withheld\s+(?:my\s+)?approval|send(?:ing)?\s+(?:this|it)\s+back"
    r"|sent\s+(?:this|it)\s+back)\b",
    re.I,
)
FENCE = re.compile(r"^```[^\n]*\n.*?^```[ \t]*$", re.S | re.M)
# The review of record (t_fa41aa62). A formal APPROVED/CHANGES_REQUESTED review
# is impossible here -- every PR is authored by the one account the fleet
# authenticates as, so GitHub answers "Review Can not approve your own pull
# request" -- which leaves `reviewDecision` permanently empty. The verdict is
# therefore posted as a review COMMENT carrying this line, and the head it
# names is what makes it a review of *that* revision.
MARKER = re.compile(
    r"review-verdict:\s*reviewer=(?P<reviewer>[a-z0-9_-]+)\s+"
    r"verdict=(?P<verdict>approve|changes-requested)\s+"
    r"head=(?P<head>[0-9a-f]{7,40})",
    re.I,
)
# The heading qa wrote before the marker existed --
# "## qa delta sign -- verdict APPROVE at head `e36fb4d...`" -- so sign-offs
# already on open PRs keep their meaning instead of silently expiring when the
# gate starts reading them. It names its own role, so it is the same claim.
LEGACY = re.compile(
    r"^\s{0,3}#{0,6}\s*(?P<reviewer>qa|lead)\b[^\n]*?\bverdict\s+"
    r"(?P<verdict>approve|approved|changes[\s-]requested)\b"
    r"[^\n]*?\bhead\s+`?(?P<head>[0-9a-f]{7,40})`?",
    re.I,
)


def emit(verdict, detail):
    print("%s\t%s" % (verdict, detail))
    return {"ok": 0, "missing-qa": 2}.get(verdict, 1)


def prose(body):
    """Drop fenced code blocks: a quoted approval is not a verdict on this head."""
    return FENCE.sub("", body or "")


def verdict_approves(text):
    """Does any single line state an approval *as a verdict*?

    The approval must be the verb ("approve"/"approved") in a heading or a
    labelled verdict line, or a sentence opened with "Reviewed ... approved".
    The noun "approval" is vocabulary used by comments *about* the rule -- "the
    gate requires an approval word", "approval should stay a manual step" -- and
    is not an approval of anything.
    """
    for line in text.splitlines():
        if not APPROVE.search(line):
            continue
        if HEADING.search(line) or VERDICT.search(line) or REVIEWED_APPROVED.search(line):
            return True
    return False


def verdict_refuses(text):
    """Does any single line state a refusal *as a verdict*?

    A hold phrase anywhere in prose is not a refusal: an approval that says "the
    changes requested in round 1 are all addressed" still approves this head.
    The refusal has to sit in a heading, a labelled verdict line, or open its own
    sentence ("I request changes: ...").
    """
    for line in text.splitlines():
        if not HOLD.search(line):
            continue
        if HEADING.search(line) or VERDICT.search(line) or REFUSAL.search(line):
            return True
    return False


def verdict_shape(author, body):
    """Is this reviewer comment a verdict on the change?

    Shape, not approval: a later refusal must displace an earlier approval, so
    every verdict-shaped comment is kept and the newest one decides. A comment
    that merely mentions "review" or "acceptance criteria" is a handoff, not a
    verdict: it neither authorises nor vetoes a merge.
    """
    if author not in REVIEWERS:
        return False
    text = prose(body)
    return verdict_refuses(text) or verdict_approves(text)


def is_approval(author, body):
    text = prose(body)
    if not verdict_shape(author, body):
        return False
    if NOT_A_REVIEW.search(text):
        return False
    if verdict_refuses(text):
        return False
    if not CRITERIA.search(text):
        return False
    return verdict_approves(text)


def linked_card(pr):
    for text in (pr.get("title") or "", pr.get("body") or ""):
        m = CARD_ID.search(text)
        if m:
            return m.group(0)
    return ""


def review_markers(pr, sha):
    """Verdict comments on *this* head, oldest first: [{order, reviewer, verdict}].

    A marker naming another head is a review of that revision and authorises
    nothing here, so it is dropped rather than counted as stale evidence: the
    head that follows a review has not been reviewed. `order` is the review's
    position in the PR, so a marker can be interleaved with formal reviews in
    the order a reader sees them.
    """
    found = []
    for i, review in enumerate(pr.get("reviews") or []):
        for line in prose(review.get("body") or "").splitlines():
            m = MARKER.search(line) or LEGACY.search(line)
            if not m:
                continue
            reviewer = (m.group("reviewer") or "").strip().lower()
            if reviewer not in REVIEWERS:
                continue
            head = (m.group("head") or "").strip().lower()
            if not (sha or "").lower().startswith(head):
                continue
            word = (m.group("verdict") or "").strip().lower()
            found.append(
                {
                    "order": i,
                    "reviewer": reviewer,
                    "verdict": "approve" if word.startswith("approv") else "changes-requested",
                }
            )
    return found


def head_verdicts(pr, sha):
    """Verdicts bound to *this* revision, oldest first: [(order, by, kind, form)].

    Only two forms name a commit: a decisive formal review (APPROVED /
    CHANGES_REQUESTED) whose `commit.oid` is this head, and a verdict comment
    whose marker names it. They are what a reviewer who actually looked at this
    tree said. A card note is not bound to a revision at all -- which is why it
    only decides when the head carries no verdict of its own. Reading it first
    let an old "request changes: rebase" veto every rebased head that followed,
    with no marker able to clear it (t_fa41aa62, PR #169).
    """
    reviews = pr.get("reviews") or []
    events = []
    # A login's last decisive review is that login's state; an approval it later
    # withdrew is not an approval. The state still only counts for this head.
    last_index = {}
    for i, review in enumerate(reviews):
        state = (review.get("state") or "").upper()
        login = ((review.get("author") or {}).get("login") or "").strip()
        if state in ("APPROVED", "CHANGES_REQUESTED") and login:
            last_index[login] = i
    for login, i in last_index.items():
        review = reviews[i]
        oid = ((review.get("commit") or {}).get("oid") or "").lower()
        if oid != (sha or "").lower():
            continue
        kind = "approve" if (review.get("state") or "").upper() == "APPROVED" else "changes-requested"
        events.append((i, login, kind, "review"))
    for marker in review_markers(pr, sha):
        events.append((marker["order"], marker["reviewer"], marker["verdict"], "comment"))
    events.sort(key=lambda e: e[0])
    return events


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
    """Verdict-shaped card comments, newest first (highest id first)."""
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
    return [row for row in rows if verdict_shape(row[1], row[2])]


def main():
    sha = sys.argv[1]
    db_path = sys.argv[2] if len(sys.argv) > 2 else ""
    try:
        pr = json.load(sys.stdin)
    except Exception:
        return emit("missing-review", "unreadable PR record")

    files = []
    for entry in pr.get("files") or []:
        if isinstance(entry, dict):
            files.append(entry.get("path") or "")
    trust = [p for p in files if p.startswith(TRUST_PREFIXES) or "sandbox" in p.lower()]
    card = linked_card(pr)
    notes = card_notes(db_path, card)
    newest_note = notes[0] if notes else None
    verds = head_verdicts(pr, sha)
    newest = verds[-1] if verds else None

    # A verdict bound to this head governs first: it is the only evidence that
    # names the tree being merged, so the newest one decides -- an approve after
    # a changes-requested is the rework sign-off, and a changes-requested after
    # an approve revokes it. Card notes only decide when the head carries no
    # verdict of its own, because a note is not bound to a revision: read first,
    # round 1's "request changes: rebase" vetoed every rebased head after it,
    # and no marker could clear it (PR #169).
    if newest is not None and newest[2] != "approve":
        return emit(
            "missing-review",
            "newest verdict on this head (%s, by %s) requests changes at %s"
            % (newest[3], newest[1], sha[:12]),
        )

    if trust:
        qa_bound = [v for v in verds if v[1].lower().split("-")[0] == "qa"]
        qa_bound_latest = qa_bound[-1] if qa_bound else None
        # qa's own newest verdict on this head wins over anyone else's: an
        # approve from lead does not replace a qa changes-requested, and a lead
        # approve is not evidence for the paths rule 3 names.
        if qa_bound_latest is not None and qa_bound_latest[2] != "approve":
            return emit("missing-qa", ",".join(trust))
        if qa_bound_latest is not None:
            if qa_bound_latest[3] == "review":
                return emit("ok", "qa sign-off: approving PR review by %s" % qa_bound_latest[1])
            return emit(
                "ok", "qa sign-off: review verdict comment by qa at %s" % sha[:12]
            )
        # No head-bound qa verdict: a qa card note is the remaining form, and it
        # is only evidence while it is the newest thing qa said.
        qa_note = next((n for n in notes if n[1] == "qa"), None)
        if qa_note is not None and is_approval(qa_note[1], qa_note[2]):
            return emit("ok", "qa sign-off: card note %s/%s by qa" % (card, qa_note[0]))
        return emit("missing-qa", ",".join(trust))

    if verds:
        last = verds[-1]
        if last[3] == "review":
            return emit("ok", "approving PR review by %s" % last[1])
        return emit("ok", "review verdict comment by %s at %s" % (last[1], sha[:12]))

    # No verdict on this head: fall back to the card's newest verdict, which is
    # also where a refusal comes from when nothing on the PR names a revision.
    if newest_note is not None and not is_approval(newest_note[1], newest_note[2]):
        return emit(
            "missing-review",
            "newest card verdict %s/%s by %s is not an approval"
            % (card, newest_note[0], newest_note[1]),
        )
    if newest_note is not None:
        return emit("ok", "card note %s/%s by %s" % (card, newest_note[0], newest_note[1]))
    if not card:
        return emit("missing-review", "no linked card id in the PR title or body")
    return emit(
        "missing-review",
        "no approving PR review on this head and no approving verdict on card %s" % card,
    )


if __name__ == "__main__":
    sys.exit(main())
