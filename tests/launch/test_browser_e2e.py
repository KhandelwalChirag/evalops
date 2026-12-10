"""Real browser E2E: guided setup -> run -> evidence (Playwright).

The test is intentionally self-contained: it starts ``benchy up`` on a free
port with a throwaway home and the deterministic fixture harness, then drives
the actual SPA in Chromium. It skips with an explicit install hint when
Playwright or a browser binary is unavailable; CI installs the ``e2e`` extra and
``playwright install --with-deps chromium`` so this is a real gate there.

Run locally:
    .venv/bin/pip install -e ".[dev,e2e]"
    .venv/bin/playwright install chromium
    .venv/bin/pytest tests/launch/test_browser_e2e.py -q
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

playwright_api = pytest.importorskip(
    "playwright.sync_api",
    reason=(
        "browser E2E needs Playwright: pip install -e '.[dev,e2e]' "
        "&& playwright install chromium"
    ),
)
from playwright.sync_api import Error as PlaywrightError  # noqa: E402
from playwright.sync_api import expect, sync_playwright  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SETUP_TIMEOUT_MS = 180_000


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(base_url: str, timeout_s: float = 60.0) -> None:
    deadline = time.time() + timeout_s
    last: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/v1/health", timeout=2) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
        time.sleep(0.25)
    raise AssertionError(f"benchy up did not become healthy in {timeout_s}s: {last}")


@contextlib.contextmanager
def _benchy_up(home: Path, label: str = "benchy-up"):
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    log_path = home.parent / f"{label}-{port}.log"
    env = dict(os.environ)
    env.update(
        {
            "BENCHY_HOME": str(home),
            "BENCHY_RUNTIME": "simulated",
            "BENCHY_SIM_DELAY": "0",
            "BENCHY_WORKER_POLL_S": "0.02",
            "BENCHY_AUTO_WORKER": "true",
            "BENCHY_HOST": "127.0.0.1",
            "BENCHY_PORT": str(port),
            "BENCHY_PUBLIC_URL": base_url,
        }
    )
    log = log_path.open("wb")
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "benchy",
            "up",
            "--home",
            str(home),
            "--port",
            str(port),
            "--host",
            "127.0.0.1",
            "--log-level",
            "warning",
        ],
        cwd=ROOT,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        try:
            _wait_for_health(base_url)
        except AssertionError:
            raise AssertionError(
                f"server did not start; log:\n{log_path.read_text(errors='replace')[-4000:]}"
            )
        yield {"base_url": base_url, "home": home, "log_path": log_path}
    finally:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)
        log.close()


@pytest.fixture(scope="module")
def live_server(tmp_path_factory):
    home = tmp_path_factory.mktemp("browser-e2e-home")
    with _benchy_up(home) as served:
        yield served


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        try:
            instance = playwright.chromium.launch(headless=True)
        except PlaywrightError as exc:
            pytest.skip(
                "Playwright is installed but Chromium is unavailable: "
                f"run `playwright install chromium` ({exc})"
            )
        try:
            yield instance
        finally:
            instance.close()


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    try:
        yield page
    finally:
        context.close()


# The run-detail page reconstructs its tabs from a forward window
# (`events?limit=2000` pages from seq 0). A run longer than that window used to
# leave the snapshot headline without its own `run.finished`, so a COMPLETED run
# painted mid-flight activity as current until live events caught up.
LONG_RUN_EVENTS = 2100


def _seed_long_completed_run(home: Path) -> str:
    """Build a COMPLETED run whose own `run.finished` sits past seq 2000.

    The padding is appended while the run is still queued, so the run genuinely
    finishes afterwards: `run.finished` is the run's own event, not one appended
    after the fact. Seeding happens before `benchy up` starts, so the served
    home has no worker racing the padding.
    """
    from benchy.config import Settings
    from benchy.context import AppContext
    from benchy.demo import start_demo_run

    settings = Settings.load(home)
    settings.runtime = "simulated"
    settings.sim_delay = 0.0
    settings.worker_poll_s = 0.02
    settings.auto_worker = False
    context = AppContext.create(settings, runtime="simulated", start_worker=False)
    try:
        run = start_demo_run(context, inject_oom=False)
        for _ in range(LONG_RUN_EVENTS):
            context.store.append_event(
                run.run_id, "trial.state", {"from": "READY", "to": "RUNNING"}, mirror=False
            )
        context.worker.drain(timeout_s=180)
        assert context.store.get_run(run.run_id).status.value == "COMPLETED"
        finished = context.store.list_events(run.run_id, kind="run.finished", limit=1)[-1]
        assert finished.seq > 2000, f"fixture finish at seq {finished.seq}, not past 2000"
    finally:
        context.close()
    return run.run_id


@pytest.fixture(scope="module")
def long_run_server(tmp_path_factory):
    home = tmp_path_factory.mktemp("browser-long-run-home")
    run_id = _seed_long_completed_run(home)
    with _benchy_up(home, label="benchy-up-long-run") as served:
        served["run_id"] = run_id
        yield served


def _advance(page, title: str) -> None:
    """Assert the wizard is showing ``title``, then click Next.

    The guided setup is a five-panel wizard (Repository -> Benchmark and scope
    -> Model and provider -> Assistant harness -> Review and start). Every panel
    except the last has a Next button, so the caller must name the panel that is
    currently on screen -- not the one it wants to reach.
    """
    panel_title = page.locator("#setup-panel-title")
    panel_title.wait_for(state="visible", timeout=SETUP_TIMEOUT_MS)
    expect(panel_title).to_have_text(title, timeout=20_000)
    page.locator("[data-setup-next]").click()


def test_guided_run_reaches_verified_evidence(live_server, page):
    base = live_server["base_url"]
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.goto(f"{base}/#/setup", wait_until="domcontentloaded")
    page.locator("#setup-repo").wait_for(state="visible", timeout=30_000)

    # Deterministic model of the CI flake (run 46887227606 attempt 1): the run
    # detail poll can land after the status flips to COMPLETED but before
    # finalize() exports and verifies the evidence bundle. Strip the bundle
    # from every terminal run-detail response for FINALIZE_WINDOW_S after the
    # first one, so the page must keep polling instead of freezing on a
    # terminal page with no "evidence verified" badge. Stripping only one
    # response is not enough: the 350 ms SSE refresh that is already scheduled
    # would carry the bundle and the test would pass even with the finalize
    # poll loop removed (t_2fd8af97).
    FINALIZE_WINDOW_S = 3.0
    race = {"stripped": 0, "first_terminal_at": None}
    run_detail = re.compile(r"/api/v1/runs/run_[0-9a-f]+$")

    def strip_bundle_while_finalizing(route):
        response = route.fetch()
        payload = response.json()
        terminal = payload.get("status") in {"COMPLETED", "FAILED", "CANCELLED"}
        if terminal and payload.get("bundle"):
            if race["first_terminal_at"] is None:
                race["first_terminal_at"] = time.monotonic()
            if time.monotonic() - race["first_terminal_at"] < FINALIZE_WINDOW_S:
                payload["bundle"] = None
                race["stripped"] += 1
                route.fulfill(response=response, json=payload)
                return
        route.fulfill(response=response)

    page.route(run_detail, strip_bundle_while_finalizing)

    page.locator("#setup-repo").fill("fixture://demo-harness")
    # Step 1 is the Repository panel: assert it, then advance through every
    # remaining panel in order. The last click lands on Review and start.
    _advance(page, "Repository")
    _advance(page, "Benchmark and scope")
    _advance(page, "Model and provider")
    _advance(page, "Assistant harness")

    # The review must name the fixture model and a concrete scope before start.
    expect(page.locator("#setup-panel-title")).to_have_text("Review and start", timeout=20_000)
    expect(page.locator(".review-grid")).to_contain_text("fixture-model")
    page.locator("[data-setup-start]").click()

    page.wait_for_url(re.compile(r"#/runs/run_[0-9a-f]+"), timeout=SETUP_TIMEOUT_MS)
    run_id = page.url.rsplit("/", 1)[-1]
    assert run_id.startswith("run_")

    # The live run page reaches the terminal state and shows the verified bundle.
    expect(page.locator(".run-id")).to_have_text(run_id, timeout=30_000)
    expect(page.locator("body")).to_contain_text("COMPLETED", timeout=SETUP_TIMEOUT_MS)
    expect(page.locator("body")).to_contain_text("2/2", timeout=30_000)
    # The badge is its own element, and it is the evidence verdict: wait on the
    # badge, not on the whole body text, so a re-render can never satisfy this
    # with unrelated copy.
    verified_badge = page.locator("[data-run-verified]")
    expect(verified_badge).to_be_visible(timeout=30_000)
    expect(verified_badge).to_have_text("evidence verified")
    assert race["stripped"] >= 1, (
        f"race probe never saw a terminal run page without its bundle: {race}"
    )

    # Evidence tab: the bundle paths, digest, and content-addressed artifacts
    # come from the API, not from a static placeholder.
    page.locator('[data-tab="evidence"]').click()
    expect(page.locator("body")).to_contain_text("Bundle verified", timeout=30_000)
    artifacts = page.locator(".evidence-grid .artifact")
    expect(artifacts.first).to_be_visible(timeout=30_000)
    assert artifacts.count() >= 4
    hashes = page.locator(".evidence-grid .artifact .sha").all_inner_texts()
    assert hashes and all(re.fullmatch(r"[0-9a-f]{64}", value.strip()) for value in hashes)

    # Report tab: the generated report is rendered from the persisted run.
    page.locator('[data-tab="report"]').click()
    expect(page.locator("body")).to_contain_text("Final report", timeout=30_000)
    expect(page.locator("body")).to_contain_text("Repeats per scored trial", timeout=30_000)

    # Cross-check the same run through the API the duplicate of the UI would use.
    report = page.request.get(f"{base}/api/v1/runs/{run_id}/report?format=json")
    assert report.ok, report.text()
    payload = report.json()
    assert payload["denominator"]["passed"] == 2
    assert payload["denominator"]["scored"] == 2
    assert payload["verification"]["repeats_per_trial"] == 2
    assert page_errors == [], page_errors


def test_keyboard_focus_and_skip_link_in_a_real_browser(live_server, page):
    page.goto(f"{live_server['base_url']}/#/runs", wait_until="domcontentloaded")
    page.locator("h1").first.wait_for(state="visible", timeout=30_000)
    page.keyboard.press("Tab")
    focused = page.evaluate("() => ({tag: document.activeElement.tagName, cls: document.activeElement.className, text: document.activeElement.textContent.trim()})")
    assert focused["tag"] == "A", focused
    assert "skip-link" in focused["cls"], focused
    assert "Skip to content" in focused["text"]
    page.keyboard.press("Enter")
    assert page.evaluate("() => document.activeElement.id") == "app"

    # Escape closes the navigation disclosure and the mobile menu state.
    page.locator("#nav-more summary").click()
    assert page.evaluate("() => document.querySelector('#nav-more').open") is True
    page.keyboard.press("Escape")
    assert page.evaluate("() => document.querySelector('#nav-more').open") is False


def test_reduced_motion_in_a_real_browser(live_server, browser):
    context = browser.new_context(reduced_motion="reduce")
    page = context.new_page()
    try:
        page.goto(f"{live_server['base_url']}/", wait_until="domcontentloaded")
        page.locator("h1").first.wait_for(state="visible", timeout=30_000)
        assert page.evaluate(
            "() => matchMedia('(prefers-reduced-motion: reduce)').matches"
        ) is True
        duration = page.evaluate(
            """() => {
              const el = document.createElement('span');
              el.className = 'spinner';
              document.body.appendChild(el);
              const value = getComputedStyle(el).animationDuration;
              el.remove();
              return value;
            }"""
        )
        seconds = float(duration.rstrip("s")) if duration.endswith("s") else float(duration)
        assert seconds <= 0.001, f"reduced motion left animation at {duration}"
    finally:
        context.close()


def test_long_run_snapshot_line_reports_the_run_finish(long_run_server, browser):
    """A run long enough to overflow the tabs' window still names its own finish.

    The snapshot headline must be right from the page's own fetch. The live
    stream is blocked here on purpose: the SSE catch-up replays the tail within
    a second, and letting it through would let a stale first paint pass by being
    papered over instead of fixed (card t_183a89c1).
    """
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    stream_blocked: list[str] = []

    def block_stream(route):
        stream_blocked.append(route.request.url)
        route.abort()

    try:
        page.route(
            lambda url: url.split("?")[0].endswith("/stream") and "/api/v1/runs/" in url,
            block_stream,
        )
        page.goto(
            f"{long_run_server['base_url']}/#/runs/{long_run_server['run_id']}",
            wait_until="domcontentloaded",
        )
        activity = page.locator(".snapshot-activity")
        activity.wait_for(state="visible", timeout=30_000)
        assert stream_blocked, "the live stream was not blocked; the check would not isolate the first paint"
        headline = activity.inner_text().strip()
        assert "run.finished" in headline, headline
        assert "COMPLETED" in headline, headline
        assert "trial.state" not in headline, headline
        assert page_errors == [], page_errors
    finally:
        context.close()
