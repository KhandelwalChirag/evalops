"""Accessibility smoke: labels, keyboard, focus, live regions, reduced motion.

This is a static gate. The web console is a dependency-free ES-module SPA, so
the DOM contract lives in ``index.html`` and the render functions in
``app.js``. The checks below parse those templates and fail when a control loses
its label, when an interactive element becomes a non-focusable div, when the
focus/reduced-motion CSS disappears, or when an inline handler bypasses the
keyboard event model. The Playwright gate additionally exercises Tab, Escape,
focus placement, and ``prefers-reduced-motion`` in a real browser.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

WEB = Path(__file__).resolve().parents[2] / "benchy" / "web"
INDEX = (WEB / "index.html").read_text(encoding="utf-8")
APP = (WEB / "assets" / "app.js").read_text(encoding="utf-8")
CSS = (WEB / "assets" / "styles.css").read_text(encoding="utf-8")

CONTROL_RE = re.compile(r"<(input|select|textarea)\b[^>]*>", re.IGNORECASE)


class _ShellParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str]]] = []
        self.order: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: (value or "") for key, value in attrs}
        self.tags.append((tag, values))
        self.order.append(tag)


def _shell() -> _ShellParser:
    parser = _ShellParser()
    parser.feed(INDEX)
    return parser


def _control_label_problems(source: str, name: str) -> list[str]:
    problems: list[str] = []
    for match in CONTROL_RE.finditer(source):
        tag = match.group(0)
        control = match.group(1).lower()
        if re.search(r"\baria-label(?:ledby)?=", tag):
            continue
        id_match = re.search(r'\bid="([^"]+)"', tag)
        if id_match:
            control_id = id_match.group(1)
            if re.search(r'<label[^>]*\bfor="' + re.escape(control_id) + r'"', source):
                continue
        # Implicit label: <label class="check"><input ...></label>
        before = source[: match.start()]
        if before.rfind("<label") > before.rfind("</label>"):
            continue
        problems.append(f"{name}: <{control}> has no accessible label (id={id_match.group(1) if id_match else 'none'})")
    return problems


def test_every_rendered_form_control_has_an_accessible_label():
    problems = _control_label_problems(INDEX, "index.html") + _control_label_problems(APP, "app.js")
    assert not problems, "\n".join(problems)
    # No bare <label> that is not associated with a control by for= or nesting.
    for match in re.finditer(r"<label\b([^>]*)>", APP):
        attrs = match.group(1)
        if "for=" in attrs:
            continue
        after = APP[match.end():]
        closing = after.find("</label>")
        nested = after.find("<input") if closing >= 0 else after.find("<input")
        assert nested >= 0 and (closing < 0 or nested < closing), (
            f"app.js: <label{attrs}> has no for= and no nested control"
        )


def test_keyboard_operability_contract():
    shell = _shell()
    tags = shell.tags
    by_attr = lambda key, value: [attrs for tag, attrs in tags if tag == "a" and attrs.get(key) == value]

    assert not re.search(r"\bonclick=", INDEX + APP), "inline onclick bypasses the shared keyboard handler"
    assert any(tag == "main" and attrs.get("id") == "app" and attrs.get("tabindex") == "-1"
               for tag, attrs in tags), "main content must be a programmatic focus target"
    assert any(tag == "a" and attrs.get("data-skip-link") == "" and attrs.get("href") == "#app"
               for tag, attrs in tags), "a skip link must be the first focusable control"
    assert shell.order.index("a") < shell.order.index("header"), "skip link must precede the header"
    assert by_attr("data-nav", "setup"), "primary navigation must be real links"
    assert any(tag == "nav" and attrs.get("aria-label") == "Main navigation" for tag, attrs in tags)
    assert any(tag == "button" and attrs.get("id") == "menu-btn" and attrs.get("aria-label")
               for tag, attrs in tags)

    # Shared handlers: Escape closes overlays; "/" is a shortcut but never steals
    # typing from a form control.
    assert 'if (e.key === "Escape")' in APP
    assert '"INPUT", "TEXTAREA", "SELECT"' in APP
    assert 'setAttribute("aria-expanded"' in APP
    assert 'data-skip-link' in APP and '$("#app")?.focus()' in APP
    # Overlays and async status are announced, not just painted.
    assert 'role="dialog"' in APP and 'aria-modal="true"' in APP
    assert 'role="alert"' in APP
    assert 'role="tablist"' in APP and 'role="tab"' in APP
    assert 'aria-current="step"' in APP


def test_focus_is_managed_and_visible():
    assert ":focus-visible { outline: 2px solid" in CSS
    assert "input:focus-visible, select:focus-visible, textarea:focus-visible" in CSS
    # Client-side route changes move focus to the new page's main landmark.
    assert "app.focus({ preventScroll: true })" in APP
    # Modals and setup steps move focus to the first useful control/heading.
    assert '$("#modal-reason", root) || $("#confirm-focus", root) || $("#modal-confirm", root)' in APP
    assert 'requestAnimationFrame(() => $("#setup-panel-title")?.focus())' in APP
    # Drawer close is a named button, not an unlabeled glyph.
    assert 'class="drawer-close" data-close aria-label="Close"' in APP


def test_reduced_motion_is_honoured():
    reduced = re.search(r"@media \(prefers-reduced-motion: reduce\)\s*\{(?P<body>.*?)\n\}", CSS, re.S)
    assert reduced, "styles.css must include a prefers-reduced-motion block"
    body = reduced.group("body")
    assert "animation-duration: 0.01ms" in body
    assert "animation-iteration-count: 1" in body
    assert "transition-duration: 0.01ms" in body
    assert "scroll-behavior: auto" in body
    # Programmatic scrolls are instant rather than animated.
    assert 'window.scrollTo({ top: 0, behavior: "instant" })' in APP


def test_live_regions_and_semantic_shell():
    shell = _shell()
    assert any(tag == "html" and attrs.get("lang") == "en" for tag, attrs in shell.tags)
    assert any(tag == "div" and attrs.get("id") == "toast-stack" and attrs.get("aria-live") == "polite"
               for tag, attrs in shell.tags)
    assert any(tag == "header" for tag, attrs in shell.tags)
    assert any(tag == "footer" for tag, attrs in shell.tags)
    assert "aria-hidden=\"true\"" in INDEX
    # Status is text as well as colour.
    assert "esc(label)" in APP and "badge(" in APP
    assert 'aria-label="Toggle navigation"' in INDEX
