"""Static contracts for the dependency-free web app.

Issue #16 was a client-side race: ``closeOverlay`` removed the drawer root and
then a delayed callback wrote ``drawer.parentElement.innerHTML`` after the
parent was gone. A real browser test needs Playwright, which is not a project
dependency, so this module asserts the defensive contracts that prevent the
regression and pins the v2 handoff/checkpoint/proposal surfaces.

Manual reproduction for #16 (with a browser and ``benchy up``):

1. Open ``/#/runs`` and click a trial cell to open the drawer.
2. Immediately click ``Overview`` in the main nav, then press Escape twice
   while the trial request is still in flight.
3. Re-open a drawer and close it twice within ~180 ms.
4. Assert DevTools shows no ``Cannot set properties of null`` page error and
   the new route is not overwritten by the old drawer/run render.
"""

from __future__ import annotations

from pathlib import Path

WEB = Path(__file__).resolve().parents[2] / "benchy" / "web"
APP = (WEB / "assets" / "app.js").read_text(encoding="utf-8")
INDEX = (WEB / "index.html").read_text(encoding="utf-8")


def test_web_has_handoff_route_and_entry():
    assert 'data-nav="handoff"' in INDEX
    assert 'href="#/handoff"' in INDEX
    assert 'r.page === "handoff"' in APP
    assert "async function renderHandoff" in APP
    assert 'api("/handoff/evaluate"' in APP
    assert "benchmark_family" in APP
    assert "handoff/runs/" in APP
    # Model checkboxes submit endpoint refs (mep_...), never bare model ids.
    # The handoff default is the shared `defaultModelRefs()` helper (t_f93c3d33:
    # it must never pre-select the fixture arm, so the old fixture-first default
    # that this line used to pin is gone), and it still yields endpoint refs.
    assert "h.models = defaultModelRefs(state.models)" in APP
    assert "function defaultModelRefs(models)" in APP
    assert "return real.length ? [real[0].ref] : [];" in APP


def test_web_exposes_checkpoints_and_repair():
    assert "/checkpoints" in APP
    assert "handoff/runs/${encodeURIComponent(runId)}/checkpoints" in APP
    assert "/restore`" in APP
    assert "Preview restore" in APP
    assert ":repair" in APP
    assert 'data-run-act="repair"' in APP
    assert "data-drawer-repair" in APP
    assert "data-cp-preview" in APP


def test_web_exposes_proposal_review_and_honest_agents_copy():
    assert "/agents/proposals/" in APP
    assert ":${decision}" in APP
    assert '"approve"' in APP and '"reject"' in APP
    assert "data-proposal-approve" in APP
    assert "data-proposal-reject" in APP
    # The old copy promised repair/reporting agents that do not exist as agent runs.
    assert "Onboarding, repair, and reporting agents" not in APP
    assert "bounded deterministic onboarding agent" in APP
    assert "deterministic guardian" in APP


def test_async_renders_are_generation_guarded():
    assert "generation: 0" in APP
    assert "drawerGeneration: 0" in APP
    assert "const isCurrent = (gen) => gen === state.generation" in APP
    assert "const pageHost = (gen) =>" in APP
    # SSE refreshes capture the route generation and re-check the run id.
    assert "gen !== state.generation || state.run?.run_id !== runId" in APP
    for name in (
        "renderHome",
        "renderRuns",
        "renderRun",
        "renderBenchmarks",
        "renderModels",
        "renderHarnesses",
        "renderAgents",
        "renderSettings",
        "renderCompare",
        "renderNewRun",
    ):
        start = APP.index(f"async function {name}(")
        segment = APP[start : start + 900]
        assert "const gen = state.generation" in segment, name
        assert "pageHost(gen)" in segment, name


def test_drawer_close_does_not_dereference_a_removed_parent():
    assert "drawer.parentElement.innerHTML" not in APP
    assert 'if (root.isConnected && $(".drawer", root) === drawer) root.innerHTML = ""' in APP
    assert "drawerGen === state.drawerGeneration && drawer.isConnected" in APP
    assert "const current = () => drawerGen === state.drawerGeneration" in APP
