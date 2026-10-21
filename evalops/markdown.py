"""A very small Markdown renderer.

Enough for the project's own documentation — headings, paragraphs, lists, code
fences, tables, blockquotes, and the inline bits (code, bold, links) — and
nothing more. It exists so `evalops site` can publish the docs that explain
the trust guarantees, without pulling in a dependency or trusting a file to
render itself.

Everything is escaped first. The renderer never emits raw HTML from the
source, so a document cannot smuggle markup into the page.
"""

from __future__ import annotations

import html
import re
from typing import Optional

_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_FENCE = re.compile(r"^```(\w*)\s*$")
_TABLE_SEP = re.compile(r"^\|?[\s:\-|]+\|[\s:\-|]*$")


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9\s-]", "", text.lower())
    slug = re.sub(r"[\s-]+", "-", slug.strip())
    return slug or "section"


def _inline(text: str) -> str:
    """Escape, then re-introduce a few safe inline constructs."""
    out = html.escape(text, quote=False)
    # `code`
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    # **bold**
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
    # *italic*
    out = re.sub(r"(?<![*\w])\*([^*\n]+)\*(?!\w)", r"<em>\1</em>", out)
    # [text](url) — only http(s), relative paths and #anchors
    def _link(match: re.Match) -> str:
        label, url = match.group(1), match.group(2)
        if not re.match(r"^(https?://|/|#|\./|\.\./|[a-zA-Z0-9_\-./]+\.(md|html|json|txt|py)$)", url):
            return label
        return f'<a href="{html.escape(url, quote=True)}">{label}</a>'

    out = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _link, out)
    return out


def render_markdown(text: str) -> str:
    """Render Markdown to a self-contained HTML fragment."""
    lines = text.splitlines()
    html_parts: list[str] = []
    i = 0
    list_stack: list[str] = []

    def close_lists() -> None:
        while list_stack:
            html_parts.append(f"</{list_stack.pop()}>")

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # fenced code
        fence = _FENCE.match(stripped)
        if fence:
            close_lists()
            lang = fence.group(1)
            i += 1
            code: list[str] = []
            while i < len(lines) and not _FENCE.match(lines[i].strip()):
                code.append(lines[i])
                i += 1
            i += 1
            cls = f' class="lang-{html.escape(lang, quote=True)}"' if lang else ""
            html_parts.append(f"<pre><code{cls}>{html.escape(chr(10).join(code))}</code></pre>")
            continue

        # heading
        heading = _HEADING.match(stripped)
        if heading:
            close_lists()
            level = len(heading.group(1))
            text_only = re.sub(r"[`*_]", "", heading.group(2)).strip()
            anchor = slugify(text_only)
            html_parts.append(
                f'<h{level} id="{html.escape(anchor, quote=True)}">{_inline(heading.group(2))}</h{level}>'
            )
            i += 1
            continue

        # table
        if "|" in line and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1].strip()):
            close_lists()
            header = [c.strip() for c in line.strip().strip("|").split("|")]
            i += 2
            rows: list[list[str]] = []
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            head = "".join(f"<th>{_inline(c)}</th>" for c in header)
            body = "".join(
                "<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in row) + "</tr>" for row in rows
            )
            html_parts.append(f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>")
            continue

        # blockquote
        if stripped.startswith(">"):
            close_lists()
            quote: list[str] = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote.append(lines[i].strip().lstrip(">").strip())
                i += 1
            html_parts.append(f"<blockquote>{_inline(' '.join(quote))}</blockquote>")
            continue

        # lists
        bullet = re.match(r"^[-*]\s+(.*)$", stripped)
        numbered = re.match(r"^\d+[.)]\s+(.*)$", stripped)
        if bullet or numbered:
            wanted = "ul" if bullet else "ol"
            if not list_stack or list_stack[-1] != wanted:
                close_lists()
                list_stack.append(wanted)
                html_parts.append(f"<{wanted}>")
            content = (bullet or numbered).group(1)
            html_parts.append(f"<li>{_inline(content)}</li>")
            i += 1
            continue

        # blank line
        if not stripped:
            close_lists()
            i += 1
            continue

        # paragraph
        close_lists()
        paragraph: list[str] = []
        while i < len(lines):
            candidate = lines[i].strip()
            if (
                not candidate
                or _HEADING.match(candidate)
                or _FENCE.match(candidate)
                or candidate.startswith(">")
                or re.match(r"^[-*]\s+", candidate)
                or re.match(r"^\d+[.)]\s+", candidate)
            ):
                break
            paragraph.append(candidate)
            i += 1
        if paragraph:
            html_parts.append(f"<p>{_inline(' '.join(paragraph))}</p>")

    close_lists()
    return "\n".join(html_parts)


def headings(text: str) -> list[tuple[int, str, str]]:
    """(level, title, anchor) for every heading, for a table of contents."""
    found: list[tuple[int, str, str]] = []
    for line in text.splitlines():
        match = _HEADING.match(line.strip())
        if not match:
            continue
        level = len(match.group(1))
        title = re.sub(r"[`*_]", "", match.group(2)).strip()
        found.append((level, title, slugify(title)))
    return found
