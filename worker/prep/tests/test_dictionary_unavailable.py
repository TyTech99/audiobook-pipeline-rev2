"""Issue #228: every dictionary-consumer site raises the named error.

A missing, unreadable, or unsupported word list fails prep with
DictionaryUnavailableError and page/fragment context. No raw PermissionError
or FileNotFoundError reaches the job failure record, and a readable
dictionary keeps the normal joined/skipped decisions.
"""
from __future__ import annotations

import pytest

from test_prep import _make_image_only_pdf, _stub_prep_worker


def _unreadable(lang):
    raise PermissionError("Permission denied: /usr/share/dict/american-english-large")


def _missing(lang):
    raise FileNotFoundError("word list for eng not found at /usr/share/dict/american-english-large")


def _two_page_pdf(pages_lines: list[list[str]]) -> bytes:
    import fitz

    doc = fitz.open()
    for lines in pages_lines:
        page = doc.new_page()
        y = 72
        for line in lines:
            page.insert_text((72, y), line, fontsize=12)
            y += 18
    data = doc.tobytes()
    doc.close()
    return data


def test_unreadable_dictionary_quality_gate_raises_named_error(monkeypatch):
    from worker.prep import dicts
    from worker.prep.cleanup import DictionaryUnavailableError
    from worker.prep.ocr_cleanup import OcrQualitySettings, judge_ocr_quality

    monkeypatch.setattr(dicts, "words", _unreadable)
    settings = OcrQualitySettings(min_confidence=0.0)
    with pytest.raises(DictionaryUnavailableError, match="OCR text fragment.*dictionary unavailable"):
        judge_ocr_quality({"text": "the book of war", "confidence": 96.0}, settings)


def test_missing_dictionary_quality_gate_raises_named_error(monkeypatch):
    from worker.prep import dicts
    from worker.prep.cleanup import DictionaryUnavailableError
    from worker.prep.ocr_cleanup import OcrQualitySettings, judge_ocr_quality

    monkeypatch.setattr(dicts, "words", _missing)
    settings = OcrQualitySettings(min_confidence=0.0)
    with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable"):
        judge_ocr_quality({"text": "the book of war", "confidence": 96.0}, settings)


def test_unreadable_dictionary_declare_page_words_names_page(monkeypatch):
    from worker.prep import dicts
    from worker.prep.cleanup import DictionaryUnavailableError
    from worker.prep.ocr_cleanup import declare_page_words

    monkeypatch.setattr(dicts, "words", _unreadable)
    with pytest.raises(DictionaryUnavailableError, match="page 8.*dictionary unavailable"):
        declare_page_words(8, "any text at all", "eng")


def test_unreadable_dictionary_fragment_repair_names_page_and_fragment(monkeypatch):
    from worker.prep import dicts
    from worker.prep.cleanup import DictionaryUnavailableError
    from worker.prep.ocr_cleanup import repair_fragment_completions

    monkeypatch.setattr(dicts, "words", _unreadable)
    pages = [{"page": 4, "text": "an almos mistake on the page", "ocr_quality": {"passed": False}}]
    with pytest.raises(DictionaryUnavailableError, match=r"page 4 fragment 'almos'.*dictionary unavailable"):
        repair_fragment_completions(pages, "eng")


def test_unreadable_dictionary_joined_word_repair_names_page_and_fragment(monkeypatch):
    from worker.prep import dicts
    from worker.prep.cleanup import DictionaryUnavailableError
    from worker.prep.ocr_cleanup import repair_joined_words

    monkeypatch.setattr(dicts, "words", _unreadable)
    pages = [{"page": 5, "text": "didso anend himnoharm", "ocr_quality": {"passed": False}}]
    with pytest.raises(DictionaryUnavailableError, match=r"page 5 fragment 'didso'.*dictionary unavailable"):
        repair_joined_words(pages, "eng")


def test_unreadable_dictionary_ocr_page_names_page_and_fragment(monkeypatch):
    from worker.prep import dicts
    from worker.prep import ocr as ocr_mod
    from worker.prep.cleanup import DictionaryUnavailableError
    from worker.prep.pdf_parser import parse_pdf

    monkeypatch.setattr(dicts, "words", _unreadable)
    monkeypatch.setattr(
        ocr_mod,
        "ocr_page",
        lambda page, dpi=300, language="eng": {
            "text": "Chapter 1\n\nThis is OCR text for the scanned page.",
            "confidence": 90.0,
            "words": [],
            "low_conf_words": 0,
        },
    )
    with pytest.raises(DictionaryUnavailableError, match="page 1.*OCR text fragment.*dictionary unavailable"):
        parse_pdf(_make_image_only_pdf(), use_ocr=True)


def test_process_job_unreadable_dictionary_names_page_and_fragment(tmp_path, monkeypatch):
    from worker.prep import dicts
    from worker.prep.cleanup import DictionaryUnavailableError

    monkeypatch.setattr(dicts, "words", _unreadable)
    calls = []

    class RecordingHttp:
        def post(self, url, headers=None, json=None, timeout=None):
            calls.append(url)
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def get(self, url, headers=None, timeout=None, stream=None):
            return type("R", (), {
                "status_code": 200,
                "content": b"",
                "raise_for_status": lambda self=None: None,
                "json": lambda self=None: {"status": "submitted"},
            })()

        def delete(self, url, headers=None):
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

    out = tmp_path / "out"
    out.mkdir()
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(_two_page_pdf([
        ["This is the first page of the book and the sentence ends in a hyphenated pre-"],
        ["cious season begins here and continues the story with more text."],
    ]))
    worker = _stub_prep_worker(tmp_path, out, http=RecordingHttp())
    with pytest.raises(DictionaryUnavailableError) as excinfo:
        worker.process_job({
            "job_id": "j-228-unreadable",
            "input_format": "pdf",
            "input_url": f"file://{pdf}",
            "metadata": {"title": "A Real Title", "author": "A Real Author"},
        })
    message = str(excinfo.value)
    assert "page 1" in message, message
    assert "fragment 'pre-' + 'cious'" in message, message
    assert "dictionary unavailable" in message, message
    assert not (out / "manifest.json").exists()
    assert not any("/complete" in url for url in calls)
