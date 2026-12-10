"""The console "what is happening now" line must show the run's newest event.

`GET /runs/{id}/events?limit=N` pages **forward** from `after_seq`, so asking it
for the latest event returns the oldest N instead. The console asked exactly
that way (`app.js`, home page), so on any run longer than the window the
headline froze near the start — a COMPLETED 2/2 PASS run reported a mid-flight
`PROVISIONING` transition (dogfood 2026-12-10, card t_8fbee4bd).

The fix adds an explicit tail mode to the endpoint (`tail=1` selects the newest
N events, still returned oldest-first) and the console asks for it. These tests
pin both halves: the endpoint's tail window and the console requesting it, using
`latestEventText`'s own quiet-list so the render contract cannot drift.
"""

from __future__ import annotations

import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[2] / "benchy" / "web"
APP = (WEB / "assets" / "app.js").read_text(encoding="utf-8")


def _quiet_kinds() -> set[str]:
    """The kinds app.js renders as noise, read from the source it renders with."""
    match = re.search(r"const quiet = new Set\(\[(.*?)\]\);", APP, re.S)
    assert match, "app.js no longer declares the quiet-event set"
    return set(re.findall(r'"([a-z0-9_.]+)"', match.group(1)))


def _ended_statuses() -> set[str]:
    """The run statuses app.js treats as finished, read from its source."""
    match = re.search(r"const RUN_ENDED = new Set\(\[(.*?)\]\);", APP, re.S)
    assert match, "app.js no longer declares the ended-run status set"
    return set(re.findall(r'"([A-Z_]+)"', match.group(1)))


def _now_line(events: list[dict], status: str) -> dict:
    """Mirror of `latestEventText`: newest non-quiet event, else newest log.

    A run that has ended prefers its `run.finished` event, because teardown
    events are appended after it.
    """
    quiet = _quiet_kinds()
    newest = next((event for event in reversed(events) if event["kind"] not in quiet), None)
    if newest is None:
        newest = next((event for event in reversed(events) if event["kind"] != "sandbox.log"), None)
    if status in _ended_statuses():
        newest = next((event for event in reversed(events) if event["kind"] == "run.finished"), newest)
    assert newest is not None, "the console always has a line to render"
    return newest


def _completed_run(api_client, context, run_factory) -> str:
    run = run_factory(tasks=["write-greeting", "add-two-numbers"])
    context.worker.drain(timeout_s=60)
    assert api_client.get(f"/api/v1/runs/{run.run_id}").json()["status"] == "COMPLETED"
    return run.run_id


def test_completed_run_reports_its_own_finish_as_current(api_client, context, run_factory):
    run_id = _completed_run(api_client, context, run_factory)

    head = api_client.get(f"/api/v1/runs/{run_id}/events?limit=40").json()
    assert head["last_seq"] > 40, "fixture must be longer than the console window"
    # Forward paging is unchanged: `limit` alone still means "the first N".
    assert [event["seq"] for event in head["items"]] == list(range(1, 41))
    assert head["next_cursor"] == "40"
    # This is the bug the card reports: the first window cannot see the finish.
    assert _now_line(head["items"], "COMPLETED")["kind"] != "run.finished"

    tail = api_client.get(f"/api/v1/runs/{run_id}/events?limit=40&tail=1").json()
    seqs = [event["seq"] for event in tail["items"]]
    assert seqs == list(range(head["last_seq"] - 39, head["last_seq"] + 1))
    assert seqs == sorted(seqs), "tail window must stay oldest-first for the timeline"
    assert tail["last_seq"] == head["last_seq"]
    # A COMPLETED run never renders a mid-flight state as current.
    current = _now_line(tail["items"], "COMPLETED")
    assert current is not None
    assert current["kind"] == "run.finished"
    assert current["data"]["status"] == "COMPLETED"


def test_completed_run_ignores_teardown_appended_after_the_finish(
    api_client, context, run_factory
):
    run_id = _completed_run(api_client, context, run_factory)
    # `benchy demo` really does this: sandbox.destroyed, lease.released and
    # checkpoint.accepted are appended *after* run.finished, so the newest event
    # in the window is teardown, not the ending.
    context.store.append_event(run_id, "sandbox.destroyed", {"group_id": "grp_teardown"})
    context.store.append_event(run_id, "checkpoint.accepted", {"checkpoint_id": "ckpt_teardown"})

    tail = api_client.get(f"/api/v1/runs/{run_id}/events?limit=20&tail=1").json()
    assert tail["items"][-1]["kind"] == "checkpoint.accepted"
    assert _now_line(tail["items"], "COMPLETED")["kind"] == "run.finished"
    # The preference is status-scoped: a still-running view of the same window
    # keeps reporting the newest activity.
    assert _now_line(tail["items"], "RUNNING")["kind"] == "sandbox.destroyed"


def test_tail_window_composes_with_filters(api_client, context, run_factory):
    run_id = _completed_run(api_client, context, run_factory)

    body = api_client.get(
        f"/api/v1/runs/{run_id}/events?limit=3&tail=1&kind=trial.state"
    ).json()
    states = [event["data"].get("to") for event in body["items"]]
    seqs = [event["seq"] for event in body["items"]]
    assert len(states) == 3
    assert seqs == sorted(seqs)
    assert states[-1] == "VERDICT", states
    assert all(event["kind"] == "trial.state" for event in body["items"])

    single = api_client.get(f"/api/v1/runs/{run_id}/events?limit=1&tail=1").json()
    assert [event["seq"] for event in single["items"]] == [body["last_seq"]]


def test_console_now_line_reads_the_event_tail():
    # The home page asks for the newest events, not the first window...
    assert "/events?limit=40&tail=1" in APP
    # ...renders them through `latestEventText`, and tells it whether the run
    # already ended so a finished run reports its finish, not its teardown.
    assert "latestEventText(focusEvents, focus.status)" in APP


# The run-detail tabs reconstruct from a forward window (`app.js` asks for
# `events?limit=2000`, which pages from seq 0), so a run longer than that window
# carries no `run.finished` in the list the console holds. The snapshot headline
# therefore reads its own tail window; these tests pin both halves on a run
# whose finish really is past seq 2000.
LONG_RUN_PADDING = 2100  # above the run-detail forward window (limit=2000)


def _long_completed_run(context, run_factory) -> tuple[str, int]:
    """A COMPLETED run whose own `run.finished` sits past seq 2000.

    The padding is appended while the run is still queued, so the run finishes
    itself afterwards: `run.finished` is the run's own event, not a synthetic
    one bolted on after the fact. That is the shape of a long run (many trials,
    retries, logs) the console has to render.
    """
    run = run_factory(tasks=["write-greeting", "add-two-numbers"], start=False)
    for _ in range(LONG_RUN_PADDING):
        context.store.append_event(
            run.run_id, "trial.state", {"from": "READY", "to": "RUNNING"}, mirror=False
        )
    context.runs.start(run.run_id)
    context.worker.drain(timeout_s=120)
    finished = context.store.list_events(run.run_id, kind="run.finished", limit=1)[-1]
    return run.run_id, finished.seq


def test_run_detail_headline_survives_a_run_longer_than_the_forward_window(
    api_client, context, run_factory
):
    run_id, finished_seq = _long_completed_run(context, run_factory)
    assert finished_seq > LONG_RUN_PADDING > 2000
    assert api_client.get(f"/api/v1/runs/{run_id}").json()["status"] == "COMPLETED"

    head = api_client.get(f"/api/v1/runs/{run_id}/events?limit=2000").json()
    seqs = [event["seq"] for event in head["items"]]
    assert seqs == list(range(1, 2001)), "forward paging is unchanged"
    assert head["last_seq"] >= finished_seq
    # The defect this card reports: bound to that window, a COMPLETED run has no
    # `run.finished` to report and renders mid-flight activity as current.
    assert _now_line(head["items"], "COMPLETED")["kind"] != "run.finished"

    # The window the run-detail headline asks for sees the run's own ending.
    tail = api_client.get(f"/api/v1/runs/{run_id}/events?limit=40&tail=1").json()
    current = _now_line(tail["items"], "COMPLETED")
    assert current["kind"] == "run.finished"
    assert current["data"]["status"] == "COMPLETED"
    assert current["seq"] == finished_seq


def _function_body(name: str) -> str:
    match = re.search(rf"(?:async )?function {name}\(.*?\n\}}", APP, re.S)
    assert match, f"app.js no longer declares {name}()"
    return match.group(0)


def test_run_detail_asks_for_the_event_tail():
    render_run = _function_body("renderRun")
    # The tabs keep the forward window (cursor paging from seq 0)...
    assert "/events?limit=2000" in render_run
    # ...while the snapshot headline gets its own tail window.
    assert "&tail=1" in render_run
    # The shell renders the headline from that tail list, not the tabs' window.
    shell = _function_body("renderRunShell")
    assert "latestEventText(state.headlineEvents" in shell
    # The live stream keeps both lists current, so an in-flight run still ticks.
    assert "state.headlineEvents.push(event)" in APP
