"""Tests for the scanned-title-page metadata extractor (issue #85)."""

from __future__ import annotations


def _word(text, l, t, r, b):
    return {
        "text": text,
        "confidence": 90,
        "min_confidence": 90,
        "suspicious": False,
        "from_dictionary": True,
        "numeric": False,
        "identifier": False,
        "l": l,
        "t": t,
        "r": r,
        "b": b,
    }


def test_extract_title_author_beyond_page_2_with_abbyy_typography():
    # The bug scenario: title page on page 5 (beyond _is_title_page's
    # page > 2 limit), title lines print large, BY, then author block.
    from worker.prep.metadata_extract import extract_title_author

    pages = [{"page": 5, "text": "THE ABILITIES OF MAN\n\nBY\n\nC. SPEAJRMAN"}]
    abbyy = {
        5: [
            _word("THE", 100, 100, 160, 130),
            _word("ABILITIES", 170, 100, 300, 130),
            _word("OF", 310, 100, 340, 130),
            _word("MAN", 350, 100, 400, 130),
            _word("BY", 100, 200, 130, 215),
            _word("C.", 100, 250, 130, 265),
            _word("SPEAJRMAN", 140, 250, 260, 265),
        ]
    }
    result = extract_title_author(pages, abbyy)
    assert result["title"] == "THE ABILITIES OF MAN"
    assert result["author"] == "C. SPEAJRMAN"


def test_extract_title_author_without_abbyy_falls_back_to_text_heuristics():
    from worker.prep.metadata_extract import extract_title_author

    pages = [{"page": 5, "text": "THE ABILITIES OF MAN\n\nBY\n\nC. SPEAJRMAN"}]
    result = extract_title_author(pages)
    assert result["title"] == "THE ABILITIES OF MAN"
    assert result["author"] == "C. SPEAJRMAN"


def test_extract_title_author_no_by_line_returns_none():
    from worker.prep.metadata_extract import extract_title_author

    pages = [{"page": 5, "text": "THE ABILITIES OF MAN\n\nC. SPEAJRMAN"}]
    result = extract_title_author(pages)
    assert result["title"] is None
    assert result["author"] is None


def test_extract_title_author_ignores_pages_beyond_frontmatter_range():
    from worker.prep.metadata_extract import extract_title_author

    pages = [{"page": 20, "text": "THE ABILITIES OF MAN\n\nBY\n\nC. SPEAJRMAN"}]
    result = extract_title_author(pages)
    assert result["title"] is None
    assert result["author"] is None


def test_extract_title_author_uses_font_size_signal_for_title_lines():
    # A page whose title is NOT the first line: the font-size signal must
    # pick the large-font line, not the first line.
    from worker.prep.metadata_extract import extract_title_author

    pages = [{"page": 5, "text": "A STUDY\n\nTHE ABILITIES OF MAN\n\nBY\n\nC. SPEAJRMAN"}]
    abbyy = {
        5: [
            _word("A", 100, 100, 120, 115),
            _word("STUDY", 130, 100, 200, 115),
            _word("THE", 100, 160, 160, 190),
            _word("ABILITIES", 170, 160, 300, 190),
            _word("OF", 310, 160, 340, 190),
            _word("MAN", 350, 160, 400, 190),
            _word("BY", 100, 240, 130, 255),
            _word("C.", 100, 290, 130, 305),
            _word("SPEAJRMAN", 140, 290, 260, 305),
        ]
    }
    result = extract_title_author(pages, abbyy)
    assert result["title"] == "THE ABILITIES OF MAN"
    assert result["author"] == "C. SPEAJRMAN"


def test_extract_title_author_multiple_title_lines_joined():
    from worker.prep.metadata_extract import extract_title_author

    pages = [{"page": 5, "text": "THE ABILITIES\nOF MAN\n\nBY\n\nC. SPEAJRMAN"}]
    abbyy = {
        5: [
            _word("THE", 100, 100, 160, 130),
            _word("ABILITIES", 170, 100, 300, 130),
            _word("OF", 100, 150, 130, 180),
            _word("MAN", 140, 150, 190, 180),
            _word("BY", 100, 220, 130, 235),
            _word("C.", 100, 270, 130, 285),
            _word("SPEAJRMAN", 140, 270, 260, 285),
        ]
    }
    result = extract_title_author(pages, abbyy)
    assert result["title"] == "THE ABILITIES OF MAN"
    assert result["author"] == "C. SPEAJRMAN"
