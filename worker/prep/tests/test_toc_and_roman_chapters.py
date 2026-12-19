"""Unit and regression tests for bare Roman-numeral and TOC-driven chapter detection (#39)."""

from __future__ import annotations

from worker.prep.pdf_parser import detect_chapters
from worker.prep.structure import find_headings, find_roman_headings, parse_toc_entries


def _page(num: int, text: str) -> dict:
    return {"page": num, "text": text, "images": 0, "geom": None}


def test_parse_toc_entries_extracts_dot_leader_titles():
    toc_pages = [
        _page(
            2,
            "Contents\n"
            "Basic Misconceptions of Science ....... 3\n"
            "II The Divided Light .................. 13\n"
            "IV The Coulomb Law Misconception ...... 18\n"
            "Epilogue by Lao Russell ............... 141\n",
        )
    ]
    entries = parse_toc_entries(toc_pages)
    titles = [e["title"] for e in entries]
    assert titles == [
        "Basic Misconceptions of Science",
        "The Divided Light",
        "The Coulomb Law Misconception",
        "Epilogue by Lao Russell",
    ]
    assert [e["page"] for e in entries] == [3, 13, 18, 141]


def test_bare_roman_numeral_midpage_headings_detected():
    units = [
        {"pdf_page": 1, "half": None, "text": "Introductory prose.\n\nII\nTHE DIVIDED LIGHT\nBody text starts here.", "geom": None, "normalized": {}},
        {"pdf_page": 2, "half": None, "text": "More prose from chapter two.\n\nVI\nTHE DUALITY OF ELECTRIC EFFECT\nNext chapter prose.", "geom": None, "normalized": {}},
        {"pdf_page": 3, "half": None, "text": "Continuing prose.\n\nXXXX\nTHE SECRET OF MAN'S POWER\nFinal chapter prose.", "geom": None, "normalized": {}},
    ]
    heads = find_roman_headings(units)
    assert [h["title"] for h in heads] == [
        "The Divided Light",
        "The Duality of Electric Effect",
        "The Secret of Man's Power",
    ]
    assert [h["unit"] for h in heads] == [0, 1, 2]


def test_single_stray_roman_numeral_does_not_trigger_splitting():
    units = [
        {"pdf_page": 1, "half": None, "text": "I\nTHIS IS JUST AN EPIGRAPH\nShort essay prose.", "geom": None, "normalized": {}},
        {"pdf_page": 2, "half": None, "text": "More short essay prose without any headings.", "geom": None, "normalized": {}},
    ]
    assert find_roman_headings(units) == []


def test_detect_chapters_combines_toc_and_roman_headings_without_duplicating_titles():
    pages = [
        _page(1, "Title Page\nA New Concept of the Universe\nWalter Russell"),
        _page(
            2,
            ": Contents\n"
            "Basic Misconceptions of Science ....... 3\n"
            "The Undivided Light ................... 12\n"
            "The Divided Light ..................... 13\n"
            "The Coulomb Law Misconception ......... 18\n",
        ),
        _page(3, "PREFACE\nSome preface prose here."),
        _page(4, "Basic Misconceptions of Science\nBody prose explaining misconceptions."),
        _page(5, "The Undivided Light\nBody prose about undivided light."),
        _page(6, "Body continuation.\n\nII\nTHE DIVIDED LIGHT\nBody prose about divided light."),
        _page(7, "IV\nTHE COULOMB LAW MISCONCEPT!\nBody prose about Coulomb."),
    ]
    chapters = detect_chapters(pages)
    titles = [c["title"] for c in chapters]
    assert titles == [
        "Preface",
        "Basic Misconceptions of Science",
        "The Undivided Light",
        "The Divided Light",
        "The Coulomb Law Misconception",
    ]
    assert [c["start_page"] for c in chapters] == [3, 4, 5, 6, 7]


def test_explicit_chapter_headings_not_overridden_by_roman_fallback():
    units = [
        {"pdf_page": 1, "half": None, "text": "CHAPTER I\nTHE BEGINNING\nSome story text.", "geom": None, "normalized": {}},
        {"pdf_page": 2, "half": None, "text": "CHAPTER II\nTHE MIDDLE\nMore story text.\n\nIII\nAN ALL CAPS QUOTE\nBody continues.", "geom": None, "normalized": {}},
    ]
    heads = find_headings(units)
    assert len(heads) == 2
    assert [h["title"] for h in heads] == ["The Beginning", "The Middle"]
