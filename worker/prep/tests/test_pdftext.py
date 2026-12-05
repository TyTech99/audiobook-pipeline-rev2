"""Pinning tests for worker.prep.pdftext — the pure (no-poppler) half of the PDF text module (issue #94).

Characterized against the pre-migration pdftext module; the values below are its
exact behavior, so the migration cannot change it silently. The poppler-dependent
functions (page_geometry, page_lines, units, images) are exercised end-to-end by
the prep worker, not here.
"""
from worker.prep.pdftext import (
    CHAR_MAP,
    SOFT_HYPHEN,
    align,
    halves,
    layout_text,
    normalize_chars,
)


def test_char_map_and_soft_hyphen():
    assert CHAR_MAP == {"\u2010": "-", "\u2011": "-", "\ufeff": "", "\u00ad": ""}
    assert SOFT_HYPHEN == "\u00ad"


def test_normalize_chars_maps_typesetting_characters():
    text = "a\u2010b\u00ad\ufeffc\u00ad d"   # hyphen, soft hyphens, BOM
    out, changed = normalize_chars(text)
    assert out == "a-bc d"
    assert changed == {"\u2010": 1, "\ufeff": 1, "\u00ad": 2}


def test_normalize_chars_protects_line_end_soft_hyphen():
    # A soft hyphen at a line end marks where clean-up may join the word halves:
    # it is counted but kept in place.
    out, changed = normalize_chars("well\u00ad\nnext line")
    assert out == "well\u00ad\nnext line"
    assert changed == {"\u00ad": 1}


def test_halves_portrait_page_is_one_unit():
    assert halves(100, 100) == [(None, 0, 100)]


def test_halves_landscape_page_is_two_units():
    assert halves(250, 100) == [("L", 0, 125.0), ("R", 125.0, 125.0)]


def test_layout_text_indents_by_distance_from_left():
    lines = [
        {"x": 72.0, "y": 100.0, "x2": 200.0, "y2": 112.0, "text": "first line here"},
        {"x": 72.0, "y": 130.0, "x2": 180.0, "y2": 142.0, "text": "second line"},
    ]
    text, geom = layout_text(lines)
    assert text == "first line here\nsecond line\n"
    # geom is parallel to text.split('\n'): one box per line plus the trailing None
    assert [g is not None for g in geom] == [True, True, False]


def test_align_matches_lines_one_to_one():
    boxes = [
        {"text": "first line here", "x": 72.0},
        {"text": "second line", "x": 72.0},
    ]
    assert align(["first line here", "second line"], boxes) == boxes