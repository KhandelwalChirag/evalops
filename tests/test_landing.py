"""The landing page is a design contract, not a free-for-all.

The page is one file with inline CSS and a small IIFE. These tests pin the
parts that make it what it is: pure black before first paint, self-hosted
fonts, no network dependencies, no video, the specified layer order, the
entrance choreography, and a working menu.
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
    assert 'name="theme-color" content="#000000"' in html


def test_black_is_forced_before_first_paint(html: str):
    # The very first rule, the body attribute, and a second rule with the
    # token fallback. Any one of them could have been dropped by accident.
    assert "html, body { background: #000000 !important; color: #ffffff; }" in html
    assert '<body style="background:#000;color:#fff">' in html
    assert (
        "html, body { background: #000000; background: var(--bg, #000000); "
        "color: #ffffff; color: var(--text, #ffffff); }" in html
    )


def test_fonts_are_self_hosted(html: str):
    assert '@font-face' in html
    assert 'font-family: "Inter"' in html
    assert "font-weight: 100 900" in html
    assert 'url("fonts/inter.woff2") format("woff2")' in html
    assert 'font-family: "Instrument Serif"' in html
    assert "font-style: italic" in html
    assert 'url("fonts/instrument-serif-italic.woff2") format("woff2")' in html
    # the fonts themselves must exist next to the page
    assert (LANDING.parent / "fonts" / "inter.woff2").exists()
    assert (LANDING.parent / "fonts" / "instrument-serif-italic.woff2").exists()


def test_no_network_dependencies(html: str):
    """Nothing is fetched from a CDN: the page works offline, on a laptop."""
    external = re.findall(r'(?:src|href)\s*=\s*["\'](https?://[^"\']+)', html)
    assert not external, f"external references: {external}"
    assert "fonts.googleapis.com" not in html
    assert "cloudfront.net" not in html
    # only the inline data-URI favicon and the grain texture
    assert 'rel="icon" href="data:image/svg+xml' in html


def test_no_video_or_heavy_graphics(html: str):
    for banned in ("<video", "three.js", "THREE.", "lottie", "webgl", "WebGL"):
        assert banned not in html, f"{banned} must not appear"


def test_layer_order(html: str):
    grain = html.index('class="grain"')
    photo = html.index('class="hero-photo"')
    page = html.index('class="page"')
    header = html.index('class="header"')
    hero = html.index('class="hero"')
    stats = html.index('class="stats"')
    assert grain < photo < page < header < hero < stats


def test_tokens_are_present(html: str):
    for token in (
        "--bg: #000000",
        "--text: #ffffff",
        "--muted: #9a9a9a",
        "--stat: #d8d8d8",
        "--logo: 15.5px",
        "--h1: 48px",
        "--copy-max: 860px",
        "--lede-max: 470px",
    ):
        assert token in html, token


def test_navigation_and_stats(html: str):
    assert 'id="site-nav"' in html
    assert html.count("appear--scale") >= 4
    assert html.count("appear--soft") >= 3
    # exactly three stats
    assert html.count('class="stat appear appear--stat"') == 3
    # the burger is present for small screens
    assert 'id="burger"' in html
    assert 'aria-controls="site-nav"' in html
    assert 'aria-expanded="false"' in html


def test_entrance_choreography(html: str):
    for keyframe in (
        "@keyframes in-scale",
        "@keyframes in-soft",
        "@keyframes in-mask",
        "@keyframes in-pop",
        "@keyframes in-btn",
        "@keyframes in-side",
        "@keyframes in-stat",
        "@keyframes in-star",
        "@keyframes in-em",
    ):
        assert keyframe in html, keyframe
    # the resting state is visible: a failed animation must not blank the page
    assert ".appear {\n    opacity: 1;" in html
    assert "animation-fill-mode: both" in html
    assert "prefers-reduced-motion: reduce" in html


def test_responsive_breakpoints(html: str):
    for query in (
        "@media (min-width: 1600px)",
        "@media (min-width: 1920px)",
        "@media (min-width: 2560px)",
        "@media (min-width: 1280px) and (max-width: 1599px)",
        "@media (min-width: 901px) and (max-width: 1279px)",
        "@media (min-width: 901px) and (max-height: 850px)",
        "@media (min-width: 901px) and (max-height: 720px)",
        "@media (max-width: 900px)",
        "@media (max-width: 560px)",
    ):
        assert query in html, query


def test_script_behaviour(html: str):
    assert "requestAnimationFrame" in html
    assert "animationend" in html
    assert "menu-open" in html
    assert 'classList.add("is-in")' in html
    assert "Escape" in html
    assert "(min-width: 901px)" in html
    # a single IIFE, no globals leaked
    assert html.count("<script>") == 1
    assert '"use strict"' in html


def test_content_is_about_this_product(html: str):
    assert "AI agents" in html
    assert "Instrument Serif" in html
    # the H1 words are the only serif run
    assert html.count("<em>") == 1
    assert "dashboard.html" in html
