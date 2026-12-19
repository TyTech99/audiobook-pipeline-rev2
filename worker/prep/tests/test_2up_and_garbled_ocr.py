"""Regression tests for 2-up spread splitting and garbled embedded OCR re-OCR."""

from __future__ import annotations

import io
from unittest.mock import patch

import fitz
from PIL import Image

from worker.prep.pdf_parser import is_garbled_embedded_text, parse_pdf


def _make_2up_digital_pdf() -> bytes:
    """Create a 2-page landscape (792x612) PDF with distinct left and right columns."""
    doc = fitz.open()
    for i in range(2):
        page = doc.new_page(width=792, height=612)
        page.insert_text((50, 100), f"Left page {i * 2 + 1} heading", fontsize=14)
        page.insert_text((50, 140), "This is clean body prose on the left half of the spread.", fontsize=11)
        page.insert_text((440, 100), f"Right page {i * 2 + 2} heading", fontsize=14)
        page.insert_text((440, 140), "This is clean body prose on the right half of the spread.", fontsize=11)
    data = doc.tobytes()
    doc.close()
    return data


def _make_portrait_pdf() -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 100), "Chapter One", fontsize=16)
    page.insert_text((72, 140), "Normal portrait page with clean embedded text.", fontsize=12)
    data = doc.tobytes()
    doc.close()
    return data


def _make_scanned_pdf_with_garbled_text(garbled: str, with_image: bool = True) -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    if with_image:
        img = Image.new("RGB", (200, 260), (255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        page.insert_image(fitz.Rect(0, 0, 612, 792), stream=buf.getvalue())
    page.insert_textbox(fitz.Rect(40, 40, 560, 740), garbled, fontsize=11)
    data = doc.tobytes()
    doc.close()
    return data


GARBLED_CANON_SAMPLE = (
    "beyond the illusion of motion. nor do those $ho belie\\ e tha{ "
    "thcy can gain knowledge of the secrets ol this vast nrake-believe "
    "universe e\\en faintl! comprchend the unrealit\\ ol this mirage. "
    "CoPYRICHT 1953 by The Universil] of Science and Philosoph! "
    "t4t) Knowledge alone ttill letd man to responsibili4t wu1."
)

CLEAN_PROSE_SAMPLE = (
    "Beyond the illusion of motion, nor do those who believe that they "
    "can gain knowledge of the secrets of this vast make-believe universe "
    "even faintly comprehend the unreality of this mirage of polarized light "
    "in motion which they so firmly believe is real."
)


def test_2up_landscape_spread_splits_left_and_right():
    parsed = parse_pdf(_make_2up_digital_pdf(), use_ocr=False)
    assert parsed["total_pages"] == 4
    assert len(parsed["pages"]) == 4

    assert [p["page"] for p in parsed["pages"]] == [1, 2, 3, 4]
    assert [p["spread_side"] for p in parsed["pages"]] == ["left", "right", "left", "right"]
    assert [p["source_pdf_page"] for p in parsed["pages"]] == [1, 1, 2, 2]

    assert "Left page 1" in parsed["pages"][0]["text"]
    assert "Right page 2" not in parsed["pages"][0]["text"]
    assert "Right page 2" in parsed["pages"][1]["text"]
    assert "Left page 1" not in parsed["pages"][1]["text"]

    # Right half x-coordinates must be normalized relative to the half's left edge (~44 vs ~440).
    right_xs = [ln["x"] for ln in parsed["pages"][1]["geom"]]
    assert all(x < 150 for x in right_xs)


def test_portrait_pdf_is_not_split():
    parsed = parse_pdf(_make_portrait_pdf(), use_ocr=False)
    assert parsed["total_pages"] == 1
    assert "spread_side" not in parsed["pages"][0]
    assert "Normal portrait page" in parsed["pages"][0]["text"]


def test_garbled_embedded_text_detection():
    assert is_garbled_embedded_text(GARBLED_CANON_SAMPLE) is True
    assert is_garbled_embedded_text(CLEAN_PROSE_SAMPLE) is False
    assert is_garbled_embedded_text("Short title.") is False


def test_garbled_scanned_page_triggers_reocr_and_replaces_when_better():
    pdf_bytes = _make_scanned_pdf_with_garbled_text(GARBLED_CANON_SAMPLE, with_image=True)
    fake_ocr = {
        "text": CLEAN_PROSE_SAMPLE,
        "confidence": 94.0,
        "words": len(CLEAN_PROSE_SAMPLE.split()),
        "low_conf_words": 0,
        "geom": [{"x": 40.0, "y": 40.0, "size": 11.0, "text": CLEAN_PROSE_SAMPLE}],
    }
    with patch("worker.prep.ocr.ocr_page", return_value=fake_ocr) as mock_ocr:
        parsed = parse_pdf(pdf_bytes, use_ocr=True)

    mock_ocr.assert_called_once()
    assert parsed["ocr_count"] == 1
    assert parsed["pages"][0]["text"] == CLEAN_PROSE_SAMPLE


def test_garbled_scanned_page_keeps_embedded_text_when_ocr_unavailable():
    pdf_bytes = _make_scanned_pdf_with_garbled_text(GARBLED_CANON_SAMPLE, with_image=True)
    empty_ocr = {"text": "", "confidence": 0.0, "words": 0, "low_conf_words": 0, "geom": None}
    with patch("worker.prep.ocr.ocr_page", return_value=empty_ocr):
        parsed = parse_pdf(pdf_bytes, use_ocr=True)

    assert parsed["ocr_count"] == 0
    assert "$ho" in parsed["pages"][0]["text"]


def test_born_digital_pdf_without_images_never_reocrs():
    pdf_bytes = _make_scanned_pdf_with_garbled_text(GARBLED_CANON_SAMPLE, with_image=False)
    with patch("worker.prep.ocr.ocr_page") as mock_ocr:
        parsed = parse_pdf(pdf_bytes, use_ocr=True)

    mock_ocr.assert_not_called()
    assert parsed["ocr_count"] == 0
