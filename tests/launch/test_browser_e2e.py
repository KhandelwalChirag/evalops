"""Real browser E2E: guided setup -> run -> evidence (Playwright).

The test is intentionally self-contained: it starts ``benchy up`` on a free
port with a throwaway home and the deterministic fixture harness, then drives
the actual SPA in Chromium. It skips with an explicit install hint when
Playwright, the driver or a browser binary is unavailable -- including a driver
that cannot even start because a host library is missing, which Playwright
reports as a plain ``Exception`` rather than a ``PlaywrightError``; CI installs
the ``e2e`` extra and ``playwright install --with-deps chromium`` so this is a
real gate there.

Run locally:
    .venv/bin/pip install -e ".[dev,e2e]"
    .venv/bin/playwright install --with-deps chromium
    .venv/bin/pytest tests/launch/test_browser_e2e.py -q
"""

from __future__ import annotations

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
from typing import NoReturn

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


@pytest.fixture(scope="module")
def live_server(tmp_path_factory):
    home = tmp_path_factory.mktemp("browser-e2e-home")
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    log_path = home.parent / "benchy-up.log"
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


INSTALL_HINT = (
    "browser E2E needs a launchable Playwright browser: "
    "pip install -e '.[dev,e2e]' && playwright install --with-deps chromium"
)

# A driver that cannot start is an unavailable browser, not a product failure.
# Playwright reports the commonest shape -- its bundled ``node`` failing to load
# because a host library is missing, e.g. ``libatomic.so.1: cannot open shared
# object file`` on a host without ``libatomic1`` -- as a *plain* ``Exception``
# from the driver transport, so the message is what identifies it.
# ``PlaywrightError`` covers the driver and browser binaries Playwright itself
# refuses to find.
_UNAVAILABLE_BROWSER = re.compile(
    r"Connection closed while reading from the driver"
    r"|Cannot launch Node\.js executable"
    r"|does not include Node\.js"
    r"|Executable doesn't exist"
    r"|Host system is missing dependencies"
    r"|error while loading shared libraries",
    re.IGNORECASE,
)


def _skip_if_browser_unavailable(exc: Exception) -> NoReturn:
    """Skip the arm when the browser stack cannot start; re-raise anything else.

    A broken driver, a missing browser binary and a missing host library are all
    "the browser is unavailable", which this module promises to skip with an
    install hint. Any other exception is a real failure and must stay one.
    """
    if isinstance(exc, PlaywrightError) or _UNAVAILABLE_BROWSER.search(str(exc)):
        pytest.skip(f"{INSTALL_HINT} (browser could not start: {exc})")
    raise exc


@pytest.fixture(scope="module")
def browser():
    manager = sync_playwright()
    try:
        playwright = manager.__enter__()
    except Exception as exc:  # the driver process could not start at all
        _skip_if_browser_unavailable(exc)
    try:
        try:
            instance = playwright.chromium.launch(headless=True)
        except PlaywrightError as exc:
            _skip_if_browser_unavailable(exc)
        try:
            yield instance
        finally:
            instance.close()
    finally:
        manager.__exit__(None, None, None)


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    try:
        yield page
    finally:
        context.close()


class _DeadDriver:
    """A ``sync_playwright()`` whose driver dies the way a missing host lib does.

    Playwright 1.65 raises a plain ``Exception`` from its driver transport when
    the bundled ``node`` cannot load -- on this host ``libatomic.so.1`` is
    missing, so every fixture that enters the driver errored instead of
    skipping and the nightly gate read as a product failure (t_f356483c).
    """

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error or Exception("Connection closed while reading from the driver")

    def __enter__(self):
        raise self.error

    def __exit__(self, *exc_info) -> bool:
        return False


def test_browser_fixture_skips_when_the_driver_cannot_start(monkeypatch):
    """An unavailable driver is an unavailable browser: skip, never error.

    The module promises to skip with an install hint when Playwright or a
    browser binary is unavailable, and a driver that cannot start is exactly
    that. Without the guard this raises the transport's exception and the
    session errors.
    """
    monkeypatch.setattr(sys.modules[__name__], "sync_playwright", _DeadDriver)
    with pytest.raises(pytest.skip.Exception, match="playwright install"):
        next(getattr(browser, "__wrapped__")())


def test_browser_fixture_still_fails_on_an_unexpected_driver_exception(monkeypatch):
    """The skip is narrow: a bug that is not an unavailable browser must raise.

    Without this, the guard could quietly turn any broken fixture into a skip
    and the arm would report green while testing nothing.
    """
    monkeypatch.setattr(
        sys.modules[__name__],
        "sync_playwright",
        lambda: _DeadDriver(RuntimeError("fixture bug, not an unavailable browser")),
    )
    with pytest.raises(RuntimeError, match="fixture bug"):
        next(getattr(browser, "__wrapped__")())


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
    # Step 3 must not pre-select the fixture arm: on this fixture-only host the
    # model select starts empty, so Continue is refused until the operator
    # chooses the fixture explicitly (card t_f93c3d33).
    expect(page.locator("#setup-model-select")).to_have_value("")
    page.locator("#setup-model-select").select_option("mep_benchy_fake::fixture-model")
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
