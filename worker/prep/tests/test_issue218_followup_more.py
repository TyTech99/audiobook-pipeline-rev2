

# ---------------------------------------------------------------------------
# Reopened evidence: clean TOC, clean body, no doubled heading
# ---------------------------------------------------------------------------


def test_heading_title_keeps_clean_lines_and_drops_spaced_letter_lines():
    from worker.prep.structure import heading_title

    assert heading_title([
        "HOW THIS", "BOOK CAME", "TO BE", "H E N W E", "A S K E D T H E",
    ]) == "How This Book Came to Be"


def test_detected_section_title_is_not_the_partial_label():
    """The real p.15 heading must not become the TOC label 'Book Came'."""
    from worker.prep.pdf_parser import detect_chapters

    lines = [
        "^", "Preface ^", "HOW THIS", "BOOK CAME", "TO BE",
        "H E N W E", "A S K E D T H E", "R E A D E R S",
        "o f the French organic gardening magazine Les Quatre Saisons",
        "du Jardinage (Four-season Gardening) to share their secrets.",
    ]
    page = {"page": 15, "text": "\n".join(lines), "action": "kept", "reason": "body text"}
    chapters = detect_chapters([page])
    assert chapters
    assert chapters[0]["title"] != "Book Came"
    assert chapters[0].get("label") != "Book Came"
    assert chapters[0]["title"] == "How This Book Came to Be"


def test_normalize_pages_removes_spaced_letter_debris_from_body():
    from worker.prep.cleanup import normalize_pages

    page = {
        "page": 1,
        "text": (
            "A method of preservation has advantages and disadvantages.\n\n"
            "G A M and N A R were left in the body by the scan.\n"
        ),
    }
    normalized, _ = normalize_pages([page])
    text = normalized[0]["text"]
    assert "G A M" not in text
    assert "N A R" not in text
    assert "A method of preservation" in text


def test_text_layer_footer_with_ocr_debris_is_removed():
    """The live normalize_pages path must drop the '^ / viii J ?' footer."""
    from worker.prep import pageparts
    from worker.prep.cleanup import normalize_pages

    lines = [
        "Or, consider how simple is it to wrap tomatoes in paper to extend their pre-",
        "^",
        "viii J ?",
    ]
    zone = pageparts.footer_roman_zone(lines)
    assert zone == (1, 3, "viii")

    normalized, notes = normalize_pages([{"page": 10, "text": "\n".join(lines)}])
    text = normalized[0]["text"]
    assert "viii" not in text and "^" not in text and "J ?" not in text
    assert "extend their pre-" in text
    assert any(n[0] == "page-number-removed" for n in notes)


def test_short_uppercase_spaced_fragments_are_removed():
    """'O R .' and 'F R .' are two-letter OCR debris, not prose."""
    from worker.prep.cleanup import drop_scanner_debris

    text = "O R . exceptions, these seem to be our only choices. F R . next sentence follows."
    cleaned = drop_scanner_debris(text)
    assert cleaned.startswith("exceptions,")
    assert "O R" not in cleaned
    assert "F R" not in cleaned
    assert "next sentence follows." in cleaned


def test_strip_heading_lines_removes_repeated_running_headers():
    """Page 11's 'Foreword to the First Edition' is a header, not narration."""
    from worker.prep.cleanup import strip_heading_lines

    raw = [{
        "page": 11,
        "text": "\n".join([
            "Foreword", "to", "the", "First", "Edition",
            "cious season where frosts come early. This is a book I turn to when I find",
        ]),
    }]
    chapters = [{
        "number": 1, "title": "Foreword", "label": "Foreword", "section": "section-foreword",
        "start_page": 10, "end_page": 14, "pages": [10, 11, 12, 13, 14],
        "heading_page": 10, "heading_line": 0, "heading_end_line": 5,
    }]
    cleaned, _ = strip_heading_lines(raw, chapters)
    assert cleaned[0]["text"].startswith("cious season")


def test_scanner_debris_removes_caret_footnote_markers():
    from worker.prep.cleanup import drop_scanner_debris

    text = ("microbes cannot multiply. ^ xviii\nHere's to good food and good health! ^\n"
            "^ Chapter 1 PRESERVING IN THE GROUND\nAnne-Marie Bauhelier, Clermont-Ferrand ^L 4 J ?")
    cleaned = drop_scanner_debris(text)
    assert "^" not in cleaned
    assert "PRESERVING IN THE GROUND" not in cleaned
    assert "microbes cannot multiply." in cleaned
    assert cleaned.endswith("Anne-Marie Bauhelier, Clermont-Ferrand")


def test_strip_heading_lines_removes_the_whole_heading_block():
    """'Foreword' plus 'to the New Edition' are one heading, not body text."""
    from worker.prep.cleanup import strip_heading_lines

    raw = [{
        "page": 10,
        "text": "\n".join([
            "Foreword", "to", "the", "New", "Edition",
            "It's good to know how people have preserved their food.",
        ]),
    }]
    chapters = [{
        "number": 1, "title": "Foreword", "label": "Foreword", "section": "section-foreword",
        "start_page": 10, "end_page": 10, "pages": [10],
        "heading_page": 10, "heading_line": 0, "heading_end_line": 5,
    }]
    cleaned, notes = strip_heading_lines(raw, chapters)
    assert cleaned[0]["text"].startswith("It's good to know")
    assert any(n[0] == "heading-removed" for n in notes)
