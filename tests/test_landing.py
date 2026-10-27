"""The landing page is a design contract, not a free-for-all.

The page is one file with inline CSS and a small IIFE. These tests pin the
parts that make it what it is: pure black before first paint, self-hosted
fonts, no network dependencies, no video, the specified layer order, the
entrance choreography, and a working live-run console.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

LANDING = Path(__file__).parent.parent / "evalops" / "web" / "index.html"


@pytest.fixture(scope="module")
def html() -> str:
    return LANDING.read_text(encoding="utf-8")


def test_document_shape(html: str):
    assert html.lstrip().lower().startswith("<!doctype html>")
    assert '<html lang="en">' in html
    assert "<title>evalops" in html
    assert 'name="viewport"' in html
    assert 'name="theme-color" content="#050607"' in html
    assert 'name="description"' in html


def test_black_is_forced_before_first_paint(html: str):
    assert "html, body { background: #050607 !important; color: #f3f6f4; }" in html
    assert '<body style="background:#050607;color:#f3f6f4">' in html
    assert "--bg: #050607" in html


def test_fonts_are_self_hosted(html: str):
    assert "@font-face" in html
    assert 'font-family: "Inter"' in html
    assert "font-weight: 100 900" in html
    assert 'url("fonts/inter.woff2") format("woff2")' in html
    assert 'font-family: "Instrument Serif"' in html
    assert "font-style: italic" in html
    assert 'url("fonts/instrument-serif-italic.woff2") format("woff2")' in html
    assert (LANDING.parent / "fonts" / "inter.woff2").exists()
    assert (LANDING.parent / "fonts" / "instrument-serif-italic.woff2").exists()


def test_no_network_dependencies(html: str):
    """Nothing is fetched from a CDN: the page works offline, on a laptop."""
    external = re.findall(r'(?:src|href)\s*=\s*["\'](https?://[^"\']+)', html)
    assert not external, f"external references: {external}"
    assert "fonts.googleapis.com" not in html
    assert "cloudfront.net" not in html
    assert 'rel="icon" href="data:image/svg+xml' in html


def test_no_video_or_heavy_graphics(html: str):
    for banned in ("<video", "three.js", "THREE.", "lottie", "webgl", "WebGL"):
        assert banned not in html, f"{banned} must not appear"


def test_layer_order(html: str):
    grain = html.index('class="grain"')
    glow = html.index('class="cursor-glow"')
    bg = html.index('class="page-bg"')
    nav = html.index('class="nav"')
    hero = html.index('class="hero"')
    console = html.index('id="runConsole"')
    why = html.index('id="why"')
    assert grain < glow < bg < nav < hero < console < why


def test_tokens_are_present(html: str):
    for token in (
        "--bg: #050607",
        "--text: #f3f6f4",
        "--muted: #b4beb8",
        "--mint: #7cf5c7",
        "--font: \"Inter\"",
        "--serif: \"Instrument Serif\"",
        "--max: 1200px",
    ):
        assert token in html, token


def test_navigation_and_hero(html: str):
    assert 'id="nav"' in html
    assert 'class="nav-links"' in html
    assert 'href="dashboard.html"' in html
    assert 'href="docs.html"' in html
    assert 'href="how-it-works.html"' in html
    assert 'id="menuBtn"' in html
    assert 'aria-controls="mobileMenu"' in html
    assert 'aria-expanded="false"' in html
    assert "Benchmark" in html
    assert "AI agents" in html
    assert html.count('class="stat"') == 3
    assert "97/97" in html
    assert 'data-count="14"' in html
    assert "retries-until-green" in html


def test_live_run_console(html: str):
    assert 'id="runConsole"' in html
    assert 'id="pipeline"' in html
    assert html.count('data-node="') == 5
    assert 'id="terminal"' in html
    assert 'id="scoreRing"' in html
    assert 'id="pauseBtn"' in html
    assert 'id="replayBtn"' in html
    assert 'id="speedBtn"' in html
    assert "bundle sealed" in html
    assert "sha256:" in html


def test_product_sections(html: str):
    for anchor in ("why", "how", "evidence", "models", "trust", "start"):
        assert f'id="{anchor}"' in html, anchor
    assert "The agent's workspace cannot influence a verdict." in html
    assert "Infrastructure failures are never model failures." in html
    assert "14 guarantees" in html
    assert "Denominator integrity" in html or "denominator" in html.lower()
    assert 'id="gateCard"' in html
    assert 'id="bundleCard"' in html
    assert 'id="board"' in html


def test_entrance_choreography(html: str):
    for keyframe in (
        "@keyframes rise",
        "@keyframes console-in",
        "@keyframes marquee",
        "@keyframes ping",
        "@keyframes line-in",
        "@keyframes dotpulse",
        "@keyframes scan",
        "@keyframes grain",
    ):
        assert keyframe in html, keyframe
    assert ".js .reveal" in html
    assert "prefers-reduced-motion: reduce" in html
    assert "animation: none !important" in html


def test_responsive_breakpoints(html: str):
    for query in (
        "@media (max-width: 1100px)",
        "@media (max-width: 860px)",
        "@media (max-width: 560px)",
        "@media (prefers-reduced-motion: reduce)",
    ):
        assert query in html, query
    assert ".hero-grid > * { min-width: 0; }" in html


def test_script_behaviour(html: str):
    assert "requestAnimationFrame" in html
    assert "IntersectionObserver" in html
    assert "menu-open" in html
    assert "Escape" in html
    assert "playRun" in html
    assert "runToken" in html
    assert "prefers-reduced-motion" in html
    # a single IIFE, no globals leaked
    assert html.count("<script>") == 1
    assert '"use strict"' in html


def test_content_is_about_this_product(html: str):
    assert "Benchmark" in html
    assert "coding agents" in html
    assert "Instrument Serif" in html
    assert html.count('class="serif"') >= 2
    assert "dashboard.html" in html
    assert "Replay of a real run" in html
