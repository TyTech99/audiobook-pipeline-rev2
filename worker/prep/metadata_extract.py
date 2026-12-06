"""Metadata extraction from scanned title pages (issue #85).

Embedded metadata (PDF/EPUB) carries title/author only when the source
file has it; scanned ABBYY books ship ``title: None, author: None``. This
module reads the raw page text — and the ABBYY bounding-box typography —
to recover them.

The standard academic title-page pattern: title lines, then BY, then the
author block. Title lines print large, so the ABBYY bounding-box height
(b - t) identifies them before text heuristics run; without ABBYY data the
text heuristics (lines before BY, lines after BY) carry the load.
"""

from __future__ import annotations

import re

BY_RE = re.compile(r"^\s*by\s*$", re.IGNORECASE)

# Title lines print large: a line whose bounding-box height is at least
# this multiple of the page's median line height is a title line.
TITLE_SIZE_RATIO = 1.5

# Frontmatter is expected in the first N pages (mirrors frontmatter.py).
FRONTMATTER_MAX_PAGE = 15


def _abbyy_line_heights(words: list[dict]) -> list[tuple[float, float]]:
    """Group ABBYY words into lines by top coordinate; return (t, height)."""
    groups: list[list[float]] = []
    for w in words:
        t = float(w.get("t", 0))
        h = float(w.get("b", 0)) - t
        if h <= 0:
            continue
        if groups and abs(t - groups[-1][0]) <= 5:
            groups[-1][1] = max(groups[-1][1], h)
        else:
            groups.append([t, h])
    return [(t, h) for t, h in groups]


def extract_title_author(
    pages: list[dict],
    abbyy_pages: dict[int, list[dict]] | None = None,
    max_page: int = FRONTMATTER_MAX_PAGE,
) -> dict:
    """Extract title and author from a scanned title page.

    Args:
        pages: page dicts with 'page' (1-based) and 'text' keys.
        abbyy_pages: optional per-page ABBYY word records (bounding boxes).
        max_page: only scan pages at or below this number.

    Returns:
        {"title": str | None, "author": str | None}.
    """
    for page in pages:
        page_num = page.get("page")
        if not isinstance(page_num, int) or page_num > max_page:
            continue
        text = page.get("text", "")
        lines = [l.strip() for l in text.split("\n") if l.strip()]
        if not lines:
            continue
        by_idx = next((i for i, l in enumerate(lines) if BY_RE.match(l)), None)
        if by_idx is None:
            continue
        title_lines = lines[:by_idx]
        author_lines = lines[by_idx + 1:]
        if not title_lines or not author_lines:
            continue

        # Font-size signal: title lines print large. When ABBYY word
        # records are available and line counts match, pick the large-font
        # lines as the title; otherwise fall back to all lines before BY.
        words = (abbyy_pages or {}).get(page_num) or []
        if words:
            line_heights = _abbyy_line_heights(words)
            if line_heights and len(line_heights) == len(lines):
                heights = [h for _, h in line_heights]
                median = sorted(heights)[len(heights) // 2]
                if median > 0:
                    title_idx = {
                        i for i, h in enumerate(heights) if h >= TITLE_SIZE_RATIO * median
                    }
                    large = [lines[i] for i in sorted(title_idx) if i < by_idx]
                    if large:
                        title_lines = large

        title = " ".join(title_lines).strip() or None
        author = " ".join(author_lines).strip() or None
        if title or author:
            return {"title": title, "author": author}
    return {"title": None, "author": None}
