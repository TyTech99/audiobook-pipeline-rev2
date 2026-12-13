"""Cross-page hyphen repair: deterministic, dictionary-gated, decision-logged."""

from __future__ import annotations

import hashlib
import io
import os
import zipfile
from html import unescape

import pytest

from test_prep import _stub_prep_worker

SOURCE_PDF = "/home/ty/.hermes/profiles/audiobook-pipeline-dev-2/cache/scratch/w35/source.pdf"
SOURCE_MD5 = "86922a056a147e437e7198681263253f"


def test_cross_page_hyphen_joins_only_dictionary_words(monkeypatch):
    from worker.prep import cleanup

    monkeypatch.setattr(cleanup, "is_dictionary_word", lambda word, lang="eng": word == "precious")
    pages = [
        {"page": 10, "text": "wrap tomatoes in paper to extend their pre-"},
        {"page": 11, "text": "cious season where frosts come early."},
        {"page": 12, "text": "another zz-"},
        {"page": 13, "text": "qq remains a separate word."},
    ]
    joined, notes = cleanup.join_cross_page_hyphens(pages)
    assert "precious season" in joined[0]["text"]
    assert "cious season" not in joined[1]["text"]
    assert any(n[0] == "cross-page-hyphen-joined" for n in notes)
    assert any(n[0] == "cross-page-hyphen-skipped" for n in notes)
    assert joined[0]["cross_page_notes"] and joined[1]["cross_page_notes"]


@pytest.mark.skipif(not os.path.exists(SOURCE_PDF), reason="UAT source PDF not present")
def test_source_pdf_ships_precious_season(tmp_path, monkeypatch):
    from worker.prep import cleanup

    data = open(SOURCE_PDF, "rb").read()
    assert hashlib.md5(data).hexdigest() == SOURCE_MD5
    monkeypatch.setattr(cleanup, "is_dictionary_word", lambda word, lang="eng": word == "precious")

    out = tmp_path / "out"
    out.mkdir()
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(data)
    worker = _stub_prep_worker(tmp_path, out)
    package = worker.process_job({
        "job_id": "j-226-hyphen",
        "input_format": "pdf",
        "input_url": f"file://{pdf}",
        "metadata": {"title": "A Real Title", "author": "A Real Author"},
    })

    with zipfile.ZipFile(io.BytesIO(package["epub"])) as zf:
        text = unescape(zf.read("OEBPS/section-foreword.xhtml").decode())
    assert "precious season" in text
    assert "pre-</p><p>cious" not in text
    assert any(
        "precious" in str(r) for r in package["cleanup_log"]
    ), "page decision log must record the join"
