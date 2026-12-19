"""Tests for prep worker pure functions."""

import io
import json
import logging
import posixpath
import struct
import zipfile

import pytest

from worker.prep.epub_builder import build_epub
from worker.prep.epub_parser import classify_epub_item, parse_epub
from worker.prep.narrator_script import build_narrator_script, validate_script
from worker.prep.page_ledger import build_page_ledger, validate_page_ledger
from worker.prep.pdf_parser import classify_page, detect_chapters, parse_pdf


def make_test_pdf() -> bytes:
    """Create a minimal valid PDF with 3 pages using PyMuPDF."""
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_textbox(fitz.Rect(50, 50, 500, 700), "Chapter 1\n\nThis is the first page of the book. It has some content to read.", fontsize=12)
    page = doc.new_page()
    page.insert_textbox(fitz.Rect(50, 50, 500, 700), "This is the second page. It continues the story with more text.", fontsize=12)
    page = doc.new_page()
    page.insert_textbox(fitz.Rect(50, 50, 500, 700), "Chapter 2\n\nThis is the second chapter. It starts here.", fontsize=12)
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    return buf.getvalue()


def make_test_epub() -> bytes:
    """Create a minimal valid EPUB with 2 chapters."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">test</dc:identifier>
    <dc:title>Test Book</dc:title>
    <dc:creator>Test Author</dc:creator>
    <dc:language>en</dc:language>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="ch2" href="ch2.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine><itemref idref="ch1"/><itemref idref="ch2"/></spine>
</package>""",
        )
        zf.writestr(
            "OEBPS/nav.xhtml",
            '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>Nav</title></head><body><nav><h1>TOC</h1><ol><li><a href="ch1.xhtml">Ch 1</a></li><li><a href="ch2.xhtml">Ch 2</a></li></ol></nav></body></html>',
        )
        zf.writestr(
            "OEBPS/ch1.xhtml",
            '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>Ch 1</title></head><body><h1>Chapter 1</h1><p>This is the first chapter. It has content.</p></body></html>',
        )
        zf.writestr(
            "OEBPS/ch2.xhtml",
            '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>Ch 2</title></head><body><h1>Chapter 2</h1><p>This is the second chapter. More content here.</p></body></html>',
        )
    return buf.getvalue()


def make_epub_149(opf_dir: str = "OEBPS", chapters: list[dict] | None = None) -> bytes:
    """Synthetic EPUB for the issue #149 regression tests.

    The OPF lives at <opf_dir>/content.opf and manifest hrefs are written
    verbatim, so tests can exercise OPF-relative hrefs, percent-encoded
    hrefs, and hrefs that do not resolve. Each chapter dict accepts:
      href      manifest href (default "ch<i>.xhtml")
      zip_path  where the XHTML is stored (default "<opf_dir>/<href basename>")
      text      chapter body text (default "Chapter <i> has real text in it.")
      write     False = chapter stays in the manifest but its file is never
                written to the zip (unresolvable href)
    """
    if chapters is None:
        chapters = [{}]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            f'<rootfiles><rootfile full-path="{opf_dir}/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        manifest = []
        spine = []
        for i, ch in enumerate(chapters, 1):
            href = ch.get("href", f"ch{i}.xhtml")
            item_id = f"ch{i}"
            manifest.append(
                f'<item id="{item_id}" href="{href}" media-type="application/xhtml+xml"/>'
            )
            spine.append(f'<itemref idref="{item_id}"/>')
            if ch.get("write", True):
                zip_path = ch.get("zip_path") or posixpath.join(
                    opf_dir, posixpath.basename(href)
                )
                text = ch.get("text", f"Chapter {i} has real text in it.")
                zf.writestr(
                    zip_path,
                    '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                    f"<head><title>Ch {i}</title></head><body><p>{text}</p></body></html>",
                )
        zf.writestr(
            f"{opf_dir}/content.opf",
            '<?xml version="1.0"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">\n'
            '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
            '    <dc:identifier id="id">test-149</dc:identifier>\n'
            "    <dc:title>149 Test Book</dc:title>\n"
            "    <dc:creator>149 Test Author</dc:creator>\n"
            "    <dc:language>en</dc:language>\n"
            "  </metadata>\n"
            "  <manifest>\n" + "\n".join(manifest) + "\n  </manifest>\n"
            f"  <spine>{''.join(spine)}</spine>\n"
            "</package>",
        )
    return buf.getvalue()


def test_parse_pdf():
    data = make_test_pdf()
    doc = parse_pdf(data)
    assert doc["format"] == "pdf"
    assert doc["total_pages"] == 3
    assert len(doc["pages"]) == 3
    assert doc["pages"][0]["page"] == 1
    assert "Chapter 1" in doc["pages"][0]["text"]


def test_parse_pdf_page_range():
    data = make_test_pdf()
    doc = parse_pdf(data, start_page=2, end_page=3)
    assert doc["total_pages"] == 2
    assert len(doc["pages"]) == 2
    assert doc["pages"][0]["page"] == 2
    assert doc["pages"][1]["page"] == 3


def test_parse_pdf_page_range_single_page():
    data = make_test_pdf()
    doc = parse_pdf(data, start_page=1, end_page=1)
    assert doc["total_pages"] == 1
    assert len(doc["pages"]) == 1
    assert doc["pages"][0]["page"] == 1


def test_classify_page():
    blank = {"page": 1, "text": "", "images": 0}
    assert classify_page(blank) == ("skipped", "blank")

    illustration = {"page": 2, "text": "", "images": 3}
    assert classify_page(illustration) == ("skipped", "illustration only")

    body = {"page": 3, "text": "This is a normal paragraph of body text in the book.", "images": 0}
    assert classify_page(body) == ("kept", "body text")

    copyright_page = {"page": 4, "text": "Copyright 2026. All rights reserved. ISBN 123-456.", "images": 0}
    assert classify_page(copyright_page) == ("kept", "copyright")


def test_detect_chapters():
    pages = [
        {"page": 1, "text": "Chapter 1\n\nFirst page content.", "images": 0},
        {"page": 2, "text": "More content on page two.", "images": 0},
        {"page": 3, "text": "Chapter 2\n\nSecond chapter starts.", "images": 0},
    ]
    chapters = detect_chapters(pages)
    assert len(chapters) == 2
    assert chapters[0]["title"] == "Chapter 1"
    assert chapters[0]["pages"] == [1, 2]
    assert chapters[1]["title"] == "Chapter 2"
    assert chapters[1]["pages"] == [3]


def test_build_page_ledger_pdf():
    pages = [
        {"page": 1, "text": "Chapter 1\n\nContent.", "images": 0, "action": "kept", "reason": "chapter heading"},
        {"page": 2, "text": "More content.", "images": 0, "action": "kept", "reason": "body text"},
        {"page": 3, "text": "", "images": 0, "action": "skipped", "reason": "blank"},
    ]
    chapters = [
        {"number": 1, "title": "Chapter 1", "section": "chapter-1", "start_page": 1, "end_page": 3, "pages": [1, 2, 3]},
    ]
    ledger = build_page_ledger("pdf", "test.pdf", pages, chapters)
    assert ledger["source_format"] == "pdf"
    assert ledger["total_pages"] == 3
    assert len(ledger["pages"]) == 3
    assert ledger["summary"]["total"] == 3
    assert ledger["summary"]["kept"] == 2
    assert ledger["summary"]["skipped"] == 1

    errors = validate_page_ledger(ledger, 3)
    assert errors == []


def test_validate_page_ledger_catches_gaps():
    ledger = {
        "source_format": "pdf",
        "source_file": "test.pdf",
        "total_pages": 3,
        "pages": [
            {"page": 1, "action": "kept", "reason": "body", "section": "chapter-1"},
            {"page": 3, "action": "kept", "reason": "body", "section": "chapter-1"},
        ],
        "structure": [],
        "summary": {"total": 2, "kept": 2, "skipped": 0, "skipped_breakdown": {}},
    }
    errors = validate_page_ledger(ledger, 3)
    assert any("gaps" in e for e in errors)


def _range_ledger(pages):
    return {
        "source_format": "pdf",
        "source_file": "test.pdf",
        "total_pages": len(pages),
        "pages": [
            {"page": p, "action": "kept", "reason": "body text", "section": "chapter-1"}
            for p in pages
        ],
        "structure": [],
        "summary": {"total": len(pages), "kept": len(pages), "skipped": 0, "skipped_breakdown": {}},
    }


def test_validate_page_ledger_accepts_mid_book_range():
    # #55: a contiguous range that does not start at 1 is valid —
    # mid-book sampling and skip-past-junk workflows.
    assert validate_page_ledger(_range_ledger([3, 4]), 2) == []


def test_validate_page_ledger_catches_gap_inside_range():
    errors = validate_page_ledger(_range_ledger([3, 5]), 2)
    assert any("gaps" in e for e in errors)


def test_validate_page_ledger_catches_duplicates():
    errors = validate_page_ledger(_range_ledger([3, 3]), 2)
    assert any("gaps" in e for e in errors)  # duplicates break the run too


def test_build_narrator_script():
    pages = [
        {"page": 1, "text": "Chapter 1\n\nThis is the first sentence. This is the second sentence.", "images": 0, "action": "kept", "reason": "body text"},
        {"page": 2, "text": "This continues on page two. Another sentence here.", "images": 0, "action": "kept", "reason": "body text"},
    ]
    chapters = [
        {"number": 1, "title": "Chapter 1", "section": "chapter-1", "start_page": 1, "end_page": 2, "pages": [1, 2]},
    ]
    script = build_narrator_script("job-1", "pdf", "test.pdf", "Test", "Author", "en", pages, chapters)
    assert script["title"] == "Test"
    assert script["author"] == "Author"
    assert len(script["chapters"]) == 1
    assert len(script["chapters"][0]["segments"]) >= 2
    assert script["metadata"]["total_segments"] == len(script["chapters"][0]["segments"])

    ledger = build_page_ledger("pdf", "test.pdf", pages, chapters)
    errors = validate_script(script, ledger)
    assert errors == []


def test_build_epub():
    pages = [
        {"page": 1, "text": "Chapter 1\n\nFirst page content.", "images": 0},
        {"page": 2, "text": "More content.", "images": 0},
    ]
    chapters = [
        {"number": 1, "title": "Chapter 1", "section": "chapter-1", "start_page": 1, "end_page": 2, "pages": [1, 2]},
    ]
    data = build_epub("Test Book", "Test Author", "en", pages, chapters)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        assert "mimetype" in names
        assert "META-INF/container.xml" in names
        assert "OEBPS/content.opf" in names
        assert "OEBPS/nav.xhtml" in names
        assert "OEBPS/toc.ncx" in names
        assert "OEBPS/chapter-1.xhtml" in names
        assert zf.read("mimetype") == b"application/epub+zip"
        # NCX: EPUB 2 toc for Kindle compat, one navPoint per chapter.
        ncx = zf.read("OEBPS/toc.ncx").decode()
        assert '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"' in ncx
        assert ncx.count("<navPoint ") == 1
        assert "chapter-1.xhtml" in ncx
        # OPF: ncx manifest item + spine toc ref + dcterms:modified.
        opf = zf.read("OEBPS/content.opf").decode()
        assert 'id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"' in opf
        assert '<spine toc="ncx">' in opf
        assert "dcterms:modified" in opf
        # Chapter content must declare the epub: prefix it uses.
        chapter = zf.read("OEBPS/chapter-1.xhtml").decode()
        assert 'xmlns:epub="http://www.idpf.org/2007/ops"' in chapter


def test_extract_cover_grayscale_scan_pdf():
    # Issue #79: grayscale scan images crashed the RGB-only frombytes
    # path ("not enough image data" at pix.n == 1). Extraction now decodes
    # the stream with PIL, which handles any colorspace.
    import io as _io

    import fitz
    from PIL import Image as _Image

    from worker.prep.cover import extract_cover_from_pdf

    gray = _Image.new("L", (60, 90), color=128)
    buf = _io.BytesIO()
    gray.save(buf, format="PNG")
    doc = fitz.Document()
    page = doc.new_page(width=200, height=300)
    page.insert_image(fitz.Rect(0, 0, 200, 300), stream=buf.getvalue())
    pdf_bytes = doc.tobytes()
    doc.close()
    cover = extract_cover_from_pdf(pdf_bytes)
    assert cover is not None
    img = _Image.open(_io.BytesIO(cover))
    assert img.format == "JPEG" and img.mode == "RGB"


def test_extract_cover_failure_never_crashes_the_job():
    # Issue #79 containment: any extraction failure returns None so
    # get_cover's fallback chain (OpenLibrary search -> placeholder)
    # can run; no PDF may fail a job over cover art.
    import io as _io

    from PIL import Image as _Image

    from worker.prep.cover import extract_cover_from_pdf, get_cover

    assert extract_cover_from_pdf(b"not a pdf at all") is None

    class _NoSearch:
        def get(self, *args, **kwargs):
            raise RuntimeError("network down")

    cover, source = get_cover(b"not a pdf at all", "pdf", "Some Title", "Some Author", http=_NoSearch())  # type: ignore[arg]
    assert source == "placeholder"
    img = _Image.open(_io.BytesIO(cover))
    assert img.format == "JPEG"


def test_build_epub_embeds_cover():
    pages = [{"page": 1, "text": "Body text.", "images": 0}]
    chapters = [
        {"number": 1, "title": "Chapter 1", "section": "chapter-1", "start_page": 1, "end_page": 1, "pages": [1]},
    ]
    cover = b"\xff\xd8\xff\xe0FAKEJPEGDATA"
    data = build_epub("Test Book", "Test Author", "en", pages, chapters, cover=cover)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        assert "OEBPS/cover.jpg" in names
        assert "OEBPS/cover.xhtml" in names
        assert zf.read("OEBPS/cover.jpg") == cover
        opf = zf.read("OEBPS/content.opf").decode()
        assert 'id="cover-image" href="cover.jpg" media-type="image/jpeg" properties="cover-image"' in opf
        assert '<meta name="cover" content="cover-image"/>' in opf
        # Cover is the first spine entry.
        spine_start = opf.index("<spine")
        assert opf.index('idref="cover"', spine_start) < opf.index('idref="ch-1"', spine_start)


def test_build_epub_without_cover_has_no_cover_items():
    data = build_epub(
        "Test Book", "Test Author", "en",
        [{"page": 1, "text": "Body text.", "images": 0}],
        [{"number": 1, "title": "Chapter 1", "section": "chapter-1", "start_page": 1, "end_page": 1, "pages": [1]}],
    )
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        assert "OEBPS/cover.jpg" not in names
        opf = zf.read("OEBPS/content.opf").decode()
        assert "cover-image" not in opf


def test_analyze_chapters_summarizes_and_skips_stubs():
    from worker.prep.llm.analyzer import LLMAnalyzer
    from worker.common.llm_client import LLMClient, LLMSettings

    calls = []

    class FakeClient(LLMClient):
        def __init__(self):
            super().__init__(LLMSettings(base_url="http://x/v1", api_key="k", model="m"))

        def chat_json(self, *, system, user, temperature=None, max_tokens=None):
            calls.append(user)
            assert system.startswith("You analyze one chapter")
            return {"summary": "A summary of the chapter.", "tone_note": "measured, elegiac"}

    pages = [{"page": 1, "text": "word " * 200}]  # >500 chars: worth summarizing
    stub_pages = [{"page": 2, "text": "Only a title."}]  # frontmatter stub
    chapters = [
        {"section": "chapter-1", "title": "The Pound of Flesh", "start_page": 1, "pages": [1]},
        {"section": "frontmatter-dedication", "title": "Dedication", "start_page": 2, "pages": [2]},
    ]
    analyzer = LLMAnalyzer(FakeClient(), required=False)
    results = analyzer.analyze_chapters(
        title="Unfinished Victory", author="Arthur Bryant", language="en",
        pages=pages + stub_pages, chapters=chapters,
    )
    # The dedication stub was skipped; the real chapter was summarized.
    assert len(calls) == 1
    assert len(results) == 1
    assert results[0]["section"] == "chapter-1"
    assert results[0]["title"] == "The Pound of Flesh"
    assert results[0]["summary"] == "A summary of the chapter."
    assert results[0]["tone_note"] == "measured, elegiac"
    assert "The Pound of Flesh" in calls[0]


def test_analyze_chapters_never_raises_on_client_error():
    from worker.prep.llm.analyzer import LLMAnalyzer
    from worker.common.llm_client import LLMClient, LLMSettings

    class BrokenClient(LLMClient):
        def __init__(self):
            super().__init__(LLMSettings(base_url="http://x/v1", api_key="k", model="m"))

        def chat_json(self, *, system, user, temperature=None, max_tokens=None):
            raise RuntimeError("LLM down")

    pages = [{"page": 1, "text": "word " * 200}]
    chapters = [{"section": "chapter-1", "title": "Ch 1", "start_page": 1, "pages": [1]}]
    analyzer = LLMAnalyzer(BrokenClient(), required=False)
    assert analyzer.analyze_chapters(
        title="T", author="A", language="en", pages=pages, chapters=chapters,
    ) == []


def test_parse_epub():
    data = make_test_epub()
    doc = parse_epub(data)
    assert doc["format"] == "epub"
    assert doc["total_pages"] == 2
    assert doc["metadata"]["title"] == "Test Book"
    assert doc["metadata"]["author"] == "Test Author"


def test_parse_epub_resolves_href_relative_to_opf_dir():
    """Issue #149: OCF hrefs are relative to the OPF file's directory, not
    the zip root. A standard EPUB with the OPF under OEBPS/ must yield the
    chapter text instead of silently empty pages."""
    doc = parse_epub(make_epub_149())
    assert doc["total_pages"] == 1
    assert "Chapter 1 has real text in it." in doc["pages"][0]["text"]


def test_parse_epub_resolves_href_under_text_dir():
    """Same regression with the Text/ OPF layout used by many production
    EPUBs."""
    doc = parse_epub(make_epub_149(opf_dir="Text"))
    assert "Chapter 1 has real text in it." in doc["pages"][0]["text"]


def test_parse_epub_unquotes_percent_encoded_href():
    """Percent-encoded manifest hrefs resolve to the decoded zip entry."""
    doc = parse_epub(
        make_epub_149(chapters=[{"href": "ch%201.xhtml", "zip_path": "OEBPS/ch 1.xhtml"}])
    )
    assert "Chapter 1 has real text in it." in doc["pages"][0]["text"]


def test_parse_epub_logs_unresolvable_href(caplog):
    """A chapter whose file is missing is logged with its href instead of
    being silently swallowed (issue #149). Other chapters still parse."""
    data = make_epub_149(chapters=[{}, {"href": "missing.xhtml", "write": False}])
    with caplog.at_level(logging.WARNING):
        doc = parse_epub(data)
    assert "Chapter 1 has real text in it." in doc["pages"][0]["text"]
    assert doc["pages"][1]["text"] == ""
    assert any("missing.xhtml" in rec.getMessage() for rec in caplog.records)


def test_parse_epub_raises_when_no_page_has_text():
    """Fail loudly at parse time when no page yielded text, so the LLM
    analyzer never degrades to an empty sample (issue #149)."""
    data = make_epub_149(chapters=[{"href": "missing.xhtml", "write": False}])
    with pytest.raises(ValueError, match="no text"):
        parse_epub(data)


def test_classify_epub_item():
    blank = {"page": 1, "item": "blank.xhtml", "text": "", "images": 0, "media_type": "application/xhtml+xml"}
    assert classify_epub_item(blank) == ("skipped", "blank")

    body = {"page": 2, "item": "ch1.xhtml", "text": "This is a normal paragraph of body text.", "images": 0, "media_type": "application/xhtml+xml"}
    assert classify_epub_item(body) == ("kept", "body text")


def test_llm_analyzer_normalizes_response():
    from worker.common.llm_client import LLMClient, LLMSettings
    from worker.prep.llm.analyzer import LLMAnalyzer

    class FakeHttp:
        def post(self, url, headers=None, json=None, timeout=None):
            body = {
                "choices": [
                    {
                        "message": {
                            "content": """{
                              "subject_summary": "A castle mystery.",
                              "author_tone": "Dark and slow.",
                              "narration_style_recommendations": [
                                {"style": "noir-mystery", "reason": "Dark tone", "confidence": "high"},
                                {"style": "literary-fiction", "reason": "Prose", "confidence": "medium"},
                                {"style": "neutral", "reason": "Broad", "confidence": "medium"}
                              ],
                              "suggested_voice_recipes": [
                                {"recipe": "narrator-deep-male-v2", "style": "noir-mystery", "reason": "Fits"}
                              ]
                            }"""
                        }
                    }
                ]
            }
            return type(
                "R",
                (),
                {
                    "status_code": 200,
                    "text": "",
                    "json": lambda self=None: body,
                },
            )()

    analyzer = LLMAnalyzer(
        LLMClient(
            LLMSettings(base_url="http://llm/v1", api_key="k", model="m"),
            http=FakeHttp(),
        )
    )
    result = analyzer.analyze(
        title="The Castle",
        author="Jane",
        language="en",
        pages=[{"text": "Chapter 1. The night was long and cold."}],
    )
    assert result["subject_summary"].startswith("A castle")
    assert len(result["narration_style_recommendations"]) == 3
    assert result["suggested_voice_recipes"][0]["recipe"] == "narrator-deep-male-v2"


def test_llm_required_without_endpoint_raises():
    from worker.common.llm_client import LLMError
    from worker.prep.llm.analyzer import analyzer_from_settings

    analyzer = analyzer_from_settings({"llm": {"base_url": "", "required": True}})
    try:
        analyzer.analyze(title="t", author="a", language="en", pages=[{"text": "hi"}])
        assert False, "expected LLMError"
    except LLMError as exc:
        assert "base_url" in str(exc)


def test_prep_worker_llm_timeout_not_inherited_from_coordinator_client():
    """#126 D8: the analyzer's LLM client must honor the configured LLM
    timeout (default 120s) instead of inheriting the 30s coordinator-API
    client, which cut Fable off at exactly 30s mid-generation."""
    import httpx

    from worker.prep.worker import PrepWorker

    settings = {
        "node_id": "n",
        "coordinator_url": "http://c/api/v1",
        "api_key": "k",
        "redis_host": "localhost",
        "redis_port": 6379,
        "llm": {"base_url": "http://llm/v1", "model": "m", "timeout_seconds": 120},
    }
    worker = PrepWorker(settings)
    llm_http = getattr(worker.analyzer, "client").http
    assert worker.http.timeout == httpx.Timeout(30)
    assert llm_http is not worker.http
    assert llm_http.timeout == httpx.Timeout(120)

    # A flat llm_timeout_seconds setting is honored the same way.
    worker_flat = PrepWorker(dict(settings, llm_timeout_seconds=240))
    assert getattr(worker_flat.analyzer, "client").http.timeout == httpx.Timeout(240)
    assert worker_flat.http.timeout == httpx.Timeout(30)


def test_llm_client_chat_text_plain_completion():
    # Issue #48: the OCR cleanup path needs a plain-text completion.
    # chat_json forces response_format json_object; chat_text must not,
    # and must return the raw content string.
    from worker.common.llm_client import LLMClient, LLMSettings

    captured = {}

    class FakeHttp:
        def post(self, url, headers=None, json=None, timeout=None):
            captured["body"] = json
            return type("R", (), {
                "status_code": 200,
                "json": lambda self=None: {"choices": [{"message": {"content": "cleaned text"}}]},
            })()

    client = LLMClient(LLMSettings(base_url="http://llm/v1", api_key="k", model="m"), http=FakeHttp())
    out = client.chat_text(system="sys", user="usr", temperature=0.1, max_tokens=99)
    assert out == "cleaned text"
    assert captured["body"]["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "usr"},
    ]
    assert captured["body"]["max_tokens"] == 99
    assert "response_format" not in captured["body"]  # plain text, not JSON mode


def test_cleanup_page_with_llm_preserves_indent_and_uses_chat_text():
    # Issue #48: the cleanup call must go through chat_text (the old code
    # awaited a nonexistent .chat and failed silently on every page), and
    # the prompt must demand preservation of leading spaces.
    import asyncio
    from worker.prep.ocr_cleanup import OcrQualitySettings, cleanup_page_with_llm

    captured = {}

    class FakeClient:
        def chat_text(self, *, system, user, temperature, max_tokens):
            captured["user"] = user
            return "   But a terrible shock was administered\nrest of the page text here."

    raw = "   But a terrible shock was administered\nrest of the page text here."
    settings = OcrQualitySettings()
    quality = {"reasons": ["mid_line_lower_restart (1 > 0)"], "confidence": 94.9, "dict_share": 0.99}
    out = asyncio.run(cleanup_page_with_llm(FakeClient(), 22, raw, quality, settings))
    assert out.startswith("   But a terrible shock")  # leading spaces survive
    assert "leading spaces" in captured["user"]
    assert "preserve each line" in captured["user"].lower()


def test_cleanup_prompt_carries_targeted_repair_instructions():
    # Issue #50: gate reasons are translated into concrete repair
    # instructions. A generic 'fix obvious OCR errors' leaves the damage
    # untouched even at 27B; naming the damage class engages the model
    # (verified live on the real p.22 damage).
    import asyncio
    from worker.prep.ocr_cleanup import OcrQualitySettings, cleanup_page_with_llm

    captured = {}

    class FakeClient:
        def chat_text(self, *, system, user, temperature, max_tokens):
            captured["user"] = user
            captured["temperature"] = temperature
            return "text"

    settings = OcrQualitySettings()
    quality = {"reasons": ["mid_line_lower_restart (1 > 0)", "digit_letter_token (2 > 0)"],
               "confidence": 94.9, "dict_share": 0.989}
    asyncio.run(cleanup_page_with_llm(FakeClient(), 22, "text", quality, settings))

    user = captured["user"]
    # The damage classes are described concretely...
    assert "clipped by the" in user and "reconstruct the missing opening word" in user
    assert "'no' read as '10'" in user
    # ...not left as bare gate reason strings
    assert "mid_line_lower_restart (1 > 0)" not in user
    assert "digit_letter_token (2 > 0)" not in user
    # Study-optimal default temperature.
    assert settings.llm_cleanup_temperature == 0.26
    assert captured["temperature"] == 0.26

    # Unknown reasons produce no bogus instructions, and the prompt still builds.
    quality2 = {"reasons": ["too_few_chars (5 < 10)"], "confidence": 0.0, "dict_share": 0.0}
    asyncio.run(cleanup_page_with_llm(FakeClient(), 7, "text", quality2, settings))
    assert "specific damage" not in captured["user"]


def test_verify_cleanup_keeps_only_defect_attributed_repairs():
    # Issue #65: default-revert. A change survives only when it repairs a
    # site with a deterministic damage signature.
    from worker.prep.ocr_cleanup import OcrQualitySettings, verify_cleanup

    settings = OcrQualitySettings()

    # digit-letter misread: '1x' (mixed digit+letter junk) -> 'no' — kept.
    # A bare all-digit token ('10') is deliberately NOT attributable: text
    # alone cannot tell it from a real numeral ('1940') — that class waits
    # for the image-verification pass (#66).
    text, record = verify_cleanup(22, "He said 1x other things.", "He said no other things.", settings)
    assert text == "He said no other things."
    assert [c["class"] for c in record["kept"]] == ["digit_letter"]
    assert record["reverted"] == []

    # clipped-line reconstruction: 'ry did not' -> 'Germany did not' — kept.
    text, record = verify_cleanup(
        22, "a victory. ry did not know", "a victory. Germany did not know", settings
    )
    assert text == "a victory. Germany did not know"
    assert [c["class"] for c in record["kept"]] == ["clipped_line"]

    # period-spelling 'fix': no damage signature — reverted whole.
    text, record = verify_cleanup(31, "He slaid down his pen.", "He laid down his pen.", settings)
    assert text == "He slaid down his pen."
    assert record["kept"] == []
    assert record["reverted"] and record["reverted"][0]["class"] == "replace"

    # invented word: sameness -> sameliness — reverted.
    text, record = verify_cleanup(28, "the sameness of it all", "the sameliness of it all", settings)
    assert text == "the sameness of it all"
    assert record["kept"] == []

    # inserted word jitter ('a her close on a million') — reverted.
    text, record = verify_cleanup(30, "her close on a million", "a her close on a million", settings)
    assert text == "her close on a million"
    assert record["kept"] == []

    # Punctuated junk keeps its attribution ('IQI4.' is digit-letter damage
    # with a sentence period glued on) — the gate's findall sees it; the
    # word-level test must strip punctuation the same way.
    text, record = verify_cleanup(41, "the year IQI4. was one", "the year 1914. was one", settings)
    assert text == "the year 1914. was one"
    assert [c["class"] for c in record["kept"]] == ["digit_letter"]

    # Comma-glued junk likewise: '1g19,' -> '1919,'.
    text, record = verify_cleanup(41, "in 1g19, the war ended", "in 1919, the war ended", settings)
    assert text == "in 1919, the war ended"
    assert [c["class"] for c in record["kept"]] == ["digit_letter"]

    # Pure digits stay unattributable even punctuated — numeral ambiguity (#66).
    text, record = verify_cleanup(41, "he said 10. other", "he said no. other", settings)
    assert text == "he said 10. other"
    assert record["kept"] == []


def test_declare_page_words_flags_non_dictionary_words(tmp_path, monkeypatch):
    # Issue #68: page-gate-blind misreads ('almos') and the author's rare
    # words ('slaid') are DECLARED — counted in the fidelity report, never
    # silently shipped, never repaired here (#66 adjudicates).
    from worker.prep.ocr_cleanup import declare_page_words

    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    (dictdir / "american-english-large").write_text(
        "there\nare\nsome\nwho\nfaced\nby\nsecond\nworld\nwar\nin\n"
        "generation\nfeel\nthat\nit\nmight\nhave\nbeen\nbetter\nthe\nof\n"
        "author\naccount\nwas\nalmost\ncomplete\n"
    )
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))

    text = (
        "There are some who, faced by a second world war in a generation, almos feel "
        "that it might have been better. The author's account of 1940 was almost complete."
    )
    sites = declare_page_words(8, text, "eng")
    words = {s["word"]: s for s in sites}
    assert "almos" in words
    assert words["almos"]["page"] == 8
    assert words["almos"]["count"] == 1
    assert "almos" in words["almos"]["excerpt"]
    # Dictionary words, the apostrophe word ('author's' via its stem), and
    # pure-number tokens ('1940' — dicts.py's WORD_RE requires letters) are
    # never declared.
    assert "author's" not in words
    assert "1940" not in words
    assert "almost" not in words
    # Most-frequent first: a word appearing twice sorts ahead.
    (dictdir / "american-english-large").write_text(
        "the\nof\nwar\npeace\nworld\nsecond\ngeneration\nsome\nwho\nfaced\n"
        "almos\nfeel\nthat\nit\nmight\nhave\nbeen\nbetter\nthere\nare\n"
        "author\naccount\nwas\nalmost\ncomplete\n"
    )
    text2 = "Slaid aside, slaid again: the slaid sword of 1940." \
            " There are some who, faced by a second world war in a generation, almos feel peace."
    sites2 = declare_page_words(8, text2, "eng")
    assert sites2[0]["word"] == "slaid" and sites2[0]["count"] == 3
    assert any(s["word"] == "almos" for s in sites2)


def test_declare_page_words_names_missing_word_list(tmp_path, monkeypatch):
    from worker.prep.cleanup import DictionaryUnavailableError
    from worker.prep.ocr_cleanup import declare_page_words

    empty = tmp_path / "no-dicts"
    empty.mkdir()
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(empty))
    with pytest.raises(DictionaryUnavailableError, match="page 8.*dictionary unavailable"):
        declare_page_words(8, "any text at all", "eng")


def test_repair_fragment_completions_unique_witnessed(tmp_path, monkeypatch):
    # Issue #70: almos -> almost is applied deterministically when the
    # completion is dictionary-unique and book-witnessed; ambiguous 'scon'
    # stays; text-layer pages are never touched.
    from worker.prep.ocr_cleanup import repair_fragment_completions

    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    (dictdir / "american-english-large").write_text(
        "the\nof\na\nin\nit\nwar\nfeel\nwho\nsome\nfaced\nby\nsecond\nworld\ngeneration\n"
        "there\nare\ntwice\nthey\nmight\nhave\nknown\nbetter\nremains\ntext\nlayer\npage\nwith\naside\n"
        "almost\npeace\nsconce\nscone\nsoon\nslaid\nimp\n"
    )
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))

    pages = [
        {
            "page": 8,
            "ocr_quality": {"passed": True},
            "text": "There are some who, faced by a second world war in a generation, almos feel it. Almos twice.",
        },
        {"page": 9, "ocr_quality": {"passed": True}, "text": "they might almost have known better. the scon remains."},
        {"page": 10, "text": "a text layer page with almos aside"},
    ]
    records = repair_fragment_completions(pages, "eng")
    assert records == [
        {"page": 8, "word": "almos", "completion": "almost", "count": 2},
    ]
    assert pages[0]["text"] == (
        "There are some who, faced by a second world war in a generation, almost feel it. Almost twice."
    )
    assert pages[0]["fragment_repairs"] == records
    # ambiguity means no repair, ever — the print said 'soon'
    assert "the scon remains." in pages[1]["text"]
    assert pages[1].get("fragment_repairs") in (None, [])
    # text-layer pages are the book's own typeset text — never repaired
    assert "almos" in pages[2]["text"]


def test_repair_fragment_completions_requires_book_witness(tmp_path, monkeypatch):
    from worker.prep.ocr_cleanup import repair_fragment_completions

    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    (dictdir / "american-english-large").write_text("the\nof\npeace\nworld\n")
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    # 'peac' has a unique dictionary completion 'peace', but the author
    # never uses 'peace' anywhere in the parsed text — no witness, no repair.
    pages = [{"page": 1, "ocr_quality": {"passed": True}, "text": "the peac of the world"}]
    assert repair_fragment_completions(pages, "eng") == []
    assert "peac" in pages[0]["text"]


def test_repair_fragment_completions_min_length_guard(tmp_path, monkeypatch):
    from worker.prep.ocr_cleanup import repair_fragment_completions

    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    (dictdir / "american-english-large").write_text("the\nan\nit\nof\nappeared\nimp\n")
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    # 'im' is a unique dictionary completion of... itself? 'im' has a unique
    # longer completion 'imp', witnessed — but two-letter fragments are
    # excluded by the minimum-length guard.
    pages = [
        {"page": 1, "ocr_quality": {"passed": True}, "text": "the im of it"},
        {"page": 2, "ocr_quality": {"passed": True}, "text": "an imp appeared"},
    ]
    assert repair_fragment_completions(pages, "eng") == []
    assert "the im of it" == pages[0]["text"]


def test_repair_joined_words_unique_decomposition(tmp_path, monkeypatch):
    # Issue #72: joined dictionary words repair deterministically when the
    # decomposition is unique and every segment is book-witnessed; ambiguity
    # refuses; text-layer pages are never touched.
    from worker.prep.ocr_cleanup import repair_joined_words

    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    (dictdir / "american-english-large").write_text(
        "they\nmight\nhave\nbetter\nwill\none\nday\ncome\nto\nand\nknew\nit\n"
        "did\nso\nan\nend\nhim\nno\nharm\ntext\nlayer\npage\nwith\naside\n"
        "for\nmore\nform\nore\n"
        # junk fragments that real word-lists carry: dictionary-present but
        # never book-witnessed — they must NOT veto the true splits
        # (regression: the pre-witness-pruning rule refused anend/himnoharm
        # on exactly these garbage decompositions)
        "hi\nmn\noh\narm\nane\nnd\nha\nrm\nnoh\nof\nwas\nthem\n"
        # prefix-guard fixture words (#72 disposition): 'un'-led coinages
        # are author intent until proven otherwise and must ship solid
        "un\ngladly\n"
        # 1045b864 regression set: segments + the longer dictionary words
        # that contain the fragment-class tokens (substring guard evidence)
        "side\nration\nreconsideration\n"
        "ex\nterm\nin\nina\nexterminators\npredeterminate\n"
        "de\nliver\ned\nredelivered\n"
        "hard\nie\nfoolhardier\n"
        "xx\nvil\n"
        "civil\nis\n"
        "hun\nland\n"
    )
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))

    pages = [
        # A corpus page that witnesses every repair segment as the author's
        # own usage — the witness requirement is part of the rule — and
        # witnesses the ambiguity words so 'formore' is refused by
        # AMBIGUITY, not by missing witnesses.
        {
            "page": 5,
            "ocr_quality": {"passed": True},
            "text": "so did an end come with no harm to him. the form of ore was more for them. un gladly he accepted. each side had a ration of ex term in de ina; the liver ed man, hard ie foolhardier, kept civil is ed and saw the xx vil of hun land.",
        },
        {"page": 18, "ocr_quality": {"passed": True}, "text": "they might have didso. better."},
        {"page": 6, "ocr_quality": {"passed": True}, "text": "will one day come to anend."},
        {"page": 21, "ocr_quality": {"passed": True}, "text": "they did himnoharm. and knew it."},
        {"page": 22, "ocr_quality": {"passed": True}, "text": "they formore it."},
        # The prefix-guard case (#72 disposition, resolved 2026-11-20):
        # 'ungladly' is human-confirmed author intent — the unique
        # decomposition un|gladly is refused and the word ships solid.
        {"page": 24, "ocr_quality": {"passed": True}, "text": "they came ungladly to the work."},
        {"page": 23, "text": "a text layer page with didso aside"},
        # The 1045b864 regression set, one site page carrying every token
        # the live Bryant run falsely split (or must refuse to split).
        {
            "page": 25,
            "ocr_quality": {"passed": True},
            "text": "they sideration extermin determina livered hardie xxvil civilised hunland.",
        },
    ]
    records = repair_joined_words(pages, "eng")
    by_word = {r["word"]: r for r in records}
    # the three proven true joins, plus the two KNOWN RESIDUALS (see the
    # pinned asserts below: 'civilised' British spelling, 'hunland'
    # author coinage — no deterministic text guard yet).
    assert set(by_word) == {"didso", "anend", "himnoharm", "civilised", "hunland"}
    assert by_word["didso"]["words"] == ["did", "so"]
    assert by_word["himnoharm"]["words"] == ["him", "no", "harm"]
    assert pages[1]["text"] == "they might have did so. better."
    assert pages[2]["text"] == "will one day come to an end."
    assert pages[3]["text"] == "they did him no harm. and knew it."
    # 'formore' has TWO valid decompositions (for|more, form|ore) — refused.
    assert "they formore it." == pages[4]["text"]
    # The prefix guard: 'ungladly' decomposes uniquely to un|gladly with
    # both halves witnessed — and is refused anyway, because 'un' is a
    # productive prefix and the coinage is author intent.
    assert "they came ungladly to the work." == pages[5]["text"]
    assert pages[5].get("joined_repairs") in (None, [])
    # text-layer pages are the book's own typeset text — never repaired.
    assert "didso" in pages[6]["text"]
    # The proven true joins keep their leading segments outside the
    # prefix set — the guard must never reach them.
    from worker.prep.ocr_cleanup import _PRODUCTIVE_PREFIXES

    assert not ({"did", "an", "him"} & _PRODUCTIVE_PREFIXES)
    # The 1045b864 regression set: fragment-class tokens refuse (substring
    # guard: each is contained in a longer dictionary word) and the folio
    # refuses (roman-shape guard) — all ship solid, declared.
    regression = pages[7]["text"]
    for solid in ("sideration", "extermin", "determina", "livered", "hardie", "xxvil"):
        assert solid in regression, solid
    # KNOWN RESIDUAL, pinned deliberately: 'civilised' (British spelling,
    # absent from the American list — British-exemption PR owns it) and
    # 'hunland' (probable author coinage — phase-2/vision adjudication
    # owns it) still split today. These asserts flip when those land.
    assert "civil is ed" in regression
    assert "hun land" in regression
    # three-way join on a capitalized occurrence keeps its capital
    (dictdir / "american-english-large").write_text(
        "they\nmight\nhave\nbetter\nwill\none\nday\ncome\nto\nand\nknew\nit\n"
        "did\nso\nan\nend\nhim\nno\nharm\ntext\nlayer\npage\nwith\naside\n"
        "for\nmore\nform\nore\n"
        "hi\nmn\noh\narm\nane\nnd\nha\nrm\nnoh\nof\nwas\nthem\n"
    )
    pages2 = [
        {"page": 5, "ocr_quality": {"passed": True}, "text": "so did an end come with no harm to him."},
        {"page": 21, "ocr_quality": {"passed": True}, "text": "Himnoharm. they knew."},
    ]
    records2 = repair_joined_words(pages2, "eng")
    assert pages2[1]["text"] == "Him no harm. they knew."
    assert records2[0]["words"] == ["him", "no", "harm"]


def test_repair_joined_words_requires_book_witness(tmp_path, monkeypatch):
    from worker.prep.ocr_cleanup import repair_joined_words

    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    # 'sooth' decomposes uniquely into so|oth — but 'oth' never occurs in
    # the book's parsed text, so no witness and no repair.
    (dictdir / "american-english-large").write_text("the\nof\nso\noth\nwar\n")
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    pages = [{"page": 1, "ocr_quality": {"passed": True}, "text": "the sooth of war"}]
    assert repair_joined_words(pages, "eng") == []
    assert "sooth" in pages[0]["text"]


def test_verify_cleanup_reverts_structural_damage():
    # Issue #65: the line sequence is the paragraph witness.
    from worker.prep.ocr_cleanup import OcrQualitySettings, verify_cleanup

    settings = OcrQualitySettings()

    # com-modities rupture: a line inserted at the hyphen — whole page reverts.
    orig = "trade in com-\nmodities and goods"
    ruptured = "trade in com-\nmodities and goods\nextra line appeared"
    text, record = verify_cleanup(35, orig, ruptured, settings)
    assert text == orig
    assert record["structural_revert"] is True

    # indent-only edit: paragraph structure changed — whole page reverts.
    orig = "   first line\nsecond line"
    indented = "       first line\nsecond line"
    text, record = verify_cleanup(35, orig, indented, settings)
    assert text == orig
    assert record["structural_revert"] is True

    # hyphen merge (2 lines -> 1): owned downstream by join_hyphen — reverted.
    text, record = verify_cleanup(
        35, "trade in com-\nmodities and goods", "trade in commodities and goods", settings
    )
    assert text == "trade in com-\nmodities and goods"
    assert record["kept"] == []

    # whole-line deletion (header removal): no damage signature — line kept.
    orig = "UNFINISHED VICTORY\nthe body text of the page"
    trimmed = "the body text of the page"
    text, record = verify_cleanup(35, orig, trimmed, settings)
    assert text == orig
    assert any(c["class"] == "line_deleted" for c in record["reverted"])


def test_verify_cleanup_flag_off_restores_verbatim_acceptance():
    from worker.prep.ocr_cleanup import OcrQualitySettings, verify_cleanup

    settings = OcrQualitySettings(llm_cleanup_verify=False)
    cleaned = "He laid down his pen."
    text, record = verify_cleanup(31, "He slaid down his pen.", cleaned, settings)
    assert text == cleaned
    assert record.get("verify") is False


def test_verify_cleanup_mixed_changes_keep_only_the_attributed_one():
    # A span mixing a genuine junk-token repair with an unattributed verb
    # substitution reverts as a unit — no partial trust. The refused unit is
    # recorded; the image-verification pass (#66) can recover such sites.
    from worker.prep.ocr_cleanup import OcrQualitySettings, verify_cleanup

    settings = OcrQualitySettings()
    orig = "He said 1x other things."
    cleaned = "He stated no other things."
    text, record = verify_cleanup(22, orig, cleaned, settings)
    assert text == "He said 1x other things."
    assert record["kept"] == []
    assert record["reverted"] and record["reverted"][0]["class"] == "replace"

    # A pure junk span repairs cleanly even with neighbors untouched.
    text, record = verify_cleanup(22, "He said 1x and 2y tokens.", "He said no and 2y tokens.", settings)
    assert text == "He said no and 2y tokens."
    assert [c["class"] for c in record["kept"]] == ["digit_letter"]


def test_prep_worker_uses_analyzer(tmp_path):
    from worker.prep.worker import PrepWorker

    class StubAnalyzer:
        def analyze(self, **kwargs):
            return {
                "subject_summary": "summary",
                "author_tone": "tone",
                "narration_style_recommendations": [
                    {"style": "neutral", "reason": "r1", "confidence": "high"},
                    {"style": "noir-mystery", "reason": "r2", "confidence": "medium"},
                    {"style": "literary-fiction", "reason": "r3", "confidence": "low"},
                ],
                "suggested_voice_recipes": [],
            }

        def analyze_chapters(self, **kwargs):
            return []

    class FakeRedis:
        def blmove(self, src, dst, timeout=30, src_end=None, dst_end=None):
            return None

        def hset(self, name, key, value):
            return 1

        def hdel(self, name, key):
            return 1

        def lrem(self, name, count, value):
            return 0

        def exists(self, name):
            return 0

        def delete(self, name):
            return 1

    class FakeHttp:
        def post(self, url, headers=None, json=None, timeout=None):
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def delete(self, url, headers=None):
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def get(self, url, headers=None, timeout=None):
            return type("R", (), {
                "status_code": 200,
                "content": b"",
                "raise_for_status": lambda self=None: None,
                "json": lambda self=None: {"status": "submitted"},
            })()

    pdf = make_test_pdf()
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(pdf)
    out = tmp_path / "out"
    out.mkdir()
    worker = PrepWorker(
        {
            "node_id": "n",
            "coordinator_url": "http://c/api/v1",
            "api_key": "k",
            "redis_host": "localhost",
            "redis_port": 6379,
            "output_prefix": str(out) + "/",
        },
        http=FakeHttp(),
        redis_client=FakeRedis(),
        analyzer=StubAnalyzer(),
    )
    package = worker.process_job(
        {
            "job_id": "j1",
            "input_format": "pdf",
            "input_url": f"file://{pdf_path}",
            "metadata": {"title": "T", "author": "A"},
        }
    )
    assert package["llm_analysis"]["subject_summary"] == "summary"
    assert (out / "llm-analysis.json").exists()
    assert (out / "cover.jpg").exists()
    cover_data = (out / "cover.jpg").read_bytes()
    assert cover_data[:2] == b"\xff\xd8"


def test_storage_download_upload_roundtrip(tmp_path):
    from worker.common.storage import download_bytes, upload_package_dir, download_dir, upload_dir

    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("hello")
    (src / "b.bin").write_bytes(b"\x00\x01\x02")

    dest = tmp_path / "dest"
    download_dir(str(src), dest)
    assert (dest / "a.txt").read_text() == "hello"
    assert (dest / "b.bin").read_bytes() == b"\x00\x01\x02"

    out_prefix = tmp_path / "out" / "pkg"
    upload_package_dir(str(out_prefix), {"x.json": '{"k": 1}', "y.bin": b"raw"})
    assert (out_prefix / "x.json").read_text() == '{"k": 1}'
    assert (out_prefix / "y.bin").read_bytes() == b"raw"

    data = download_bytes(f"file://{src}/a.txt")
    assert data == b"hello"

    up_out = tmp_path / "up_out"
    result = upload_dir(src, str(up_out))
    assert result.endswith("/")
    assert (up_out / "a.txt").read_text() == "hello"


def test_storage_s3_raises():
    from worker.common.storage import download_bytes

    with pytest.raises(ValueError, match="s3://"):
        download_bytes("s3://bucket/key")


def test_cover_placeholder_produces_jpeg():
    from worker.prep.cover import generate_placeholder

    data = generate_placeholder("Test Book Title", "Test Author")
    assert data[:2] == b"\xff\xd8"
    assert data[-2:] == b"\xff\xd9"


def test_isbn_regex_finds_isbn():
    from worker.prep.metadata_enrich import find_isbn_in_text

    text = "Published by Test Press. ISBN 978-0-306-40615-7. Copyright 2026."
    assert find_isbn_in_text(text) == "9780306406157"

    text2 = "ISBN-10: 0-306-40615-2"
    assert find_isbn_in_text(text2) == "0306406152"

    text3 = "No isbn here at all."
    assert find_isbn_in_text(text3) is None


def test_scan_pages_for_isbn():
    from worker.prep.metadata_enrich import scan_pages_for_isbn

    pages = [
        {"text": "Chapter 1"},
        {"text": "ISBN 978-0-306-40615-7"},
    ]
    assert scan_pages_for_isbn(pages) == "9780306406157"


def test_job_cancelled_exception():
    from worker.prep.worker import JobCancelled

    exc = JobCancelled("test-job-123")
    assert exc.job_id == "test-job-123"
    assert "test-job-123" in str(exc)


def test_check_cancelled_raises_when_flag_set():
    import redis
    from unittest.mock import MagicMock
    from worker.prep.worker import PrepWorker, JobCancelled

    mock_redis = MagicMock()
    mock_redis.exists.return_value = 1
    mock_redis.delete.return_value = 1

    worker = PrepWorker.__new__(PrepWorker)
    worker.redis = mock_redis

    with pytest.raises(JobCancelled):
        worker.check_cancelled("test-job")

    mock_redis.exists.assert_called_once_with("job:cancel:test-job")
    mock_redis.delete.assert_called_once_with("job:cancel:test-job")


def test_check_cancelled_noop_when_flag_not_set():
    import redis
    from unittest.mock import MagicMock
    from worker.prep.worker import PrepWorker, JobCancelled

    mock_redis = MagicMock()
    mock_redis.exists.return_value = 0

    worker = PrepWorker.__new__(PrepWorker)
    worker.redis = mock_redis

    # Should not raise
    worker.check_cancelled("test-job")

    mock_redis.exists.assert_called_once_with("job:cancel:test-job")
    mock_redis.delete.assert_not_called()


# --- Frontmatter detector tests ---

def test_frontmatter_title_page():
    from worker.prep.frontmatter import classify_frontmatter

    pages = [
        {"page": 1, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH\n\nLONDON\nPUBLISHER"},
        {"page": 2, "text": "Chapter 1\n\nThis is the first chapter with a lot of body text that makes it clearly not a title page. " * 5},
    ]
    result = classify_frontmatter(pages)
    assert result.get(1) == "frontmatter-title"
    assert 2 not in result


def test_frontmatter_copyright_page():
    from worker.prep.frontmatter import classify_frontmatter

    pages = [
        {"page": 1, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH"},
        {"page": 2, "text": "Copyright 2026 by John Smith.\nAll rights reserved.\nISBN 978-0-306-40615-7.\nPrinted in Great Britain."},
    ]
    result = classify_frontmatter(pages)
    assert result.get(1) == "frontmatter-title"
    assert result.get(2) == "frontmatter-copyright"


def test_frontmatter_toc_page():
    from worker.prep.frontmatter import classify_frontmatter

    pages = [
        {"page": 1, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH"},
        {"page": 2, "text": "CONTENTS\n\nIntroduction ............ 5\nChapter One ........... 10\nChapter Two ........... 25\nChapter Three ......... 40"},
    ]
    result = classify_frontmatter(pages)
    assert result.get(2) == "frontmatter-toc"


def test_frontmatter_dedication():
    from worker.prep.frontmatter import classify_frontmatter

    pages = [
        {"page": 1, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH"},
        {"page": 2, "text": "For my wife, who understood"},
    ]
    result = classify_frontmatter(pages)
    assert result.get(2) == "frontmatter-dedication"


def test_frontmatter_preface():
    # Preface pages are section boundaries now, not a frontmatter page type:
    # structure.py's unnumbered-section detection spans the whole preface,
    # so classify_frontmatter must not label only the heading page.
    from worker.prep.frontmatter import classify_frontmatter

    pages = [
        {"page": 1, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH"},
        {"page": 2, "text": "PREFACE\n\nI wrote this book because I wanted to share my story with the world. " * 5},
    ]
    result = classify_frontmatter(pages)
    assert result.get(1) == "frontmatter-title"
    assert 2 not in result


def test_frontmatter_title_page_with_year():
    # The publication year on a title page ("1940") is not a page number.
    from worker.prep.frontmatter import classify_frontmatter

    pages = [
        {"page": 1, "text": "UNFINISHED\nVICTORY\nb\nARTHUR BRYANT\nLONDON\nMACMILLAN & CO. LTD\n1940"},
        {"page": 2, "text": "Chapter 1\n\nBody text. " * 20},
    ]
    result = classify_frontmatter(pages)
    assert result.get(1) == "frontmatter-title"
    assert 2 not in result


def test_frontmatter_epigraph():
    from worker.prep.frontmatter import classify_frontmatter

    pages = [
        {"page": 1, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH"},
        {"page": 2, "text": "For my wife, who understood"},
        {"page": 3, "text": "\u201c History is philosophy learned from examples.\u201d\nTHUCYDIDES"},
    ]
    result = classify_frontmatter(pages)
    assert result.get(2) == "frontmatter-dedication"
    assert result.get(3) == "frontmatter-epigraph"


def test_frontmatter_not_detected_in_body():
    from worker.prep.frontmatter import classify_frontmatter

    pages = [
        {"page": 1, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH"},
        {"page": 2, "text": "Chapter 1\n\nThis is body text. " * 20},
        {"page": 3, "text": "Chapter 2\n\nMore body text. " * 20},
    ]
    result = classify_frontmatter(pages)
    assert result.get(1) == "frontmatter-title"
    assert 2 not in result
    assert 3 not in result


def test_backmatter_index():
    from worker.prep.frontmatter import classify_frontmatter

    pages = [
        {"page": 1, "text": "Chapter 1\n\nBody text. " * 20},
        {"page": 2, "text": "Chapter 2\n\nMore body text. " * 20},
        {"page": 3, "text": "INDEX\n\nSmith, John ......... 1\nAdventure, The .... 5"},
    ]
    result = classify_frontmatter(pages)
    assert result.get(3) == "backmatter-index"


def test_backmatter_bibliography():
    from worker.prep.frontmatter import classify_frontmatter

    pages = [
        {"page": 1, "text": "Chapter 1\n\nBody text. " * 20},
        {"page": 2, "text": "BIBLIOGRAPHY\n\nSmith, J. (2020). The Great Adventure. Publisher."},
    ]
    result = classify_frontmatter(pages)
    assert result.get(2) == "backmatter-bibliography"


def test_page_ledger_with_frontmatter():
    from worker.prep.page_ledger import build_page_ledger

    pages = [
        {"page": 1, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH", "action": "kept", "reason": "body text"},
        {"page": 2, "text": "Copyright 2026. All rights reserved.", "action": "kept", "reason": "body text"},
        {"page": 3, "text": "Chapter 1\n\nBody text.", "action": "kept", "reason": "body text"},
    ]
    chapters = [
        {"number": 1, "title": "Chapter 1", "section": "chapter-1", "start_page": 1, "end_page": 3, "pages": [1, 2, 3]},
    ]
    ledger = build_page_ledger("pdf", "test.pdf", pages, chapters)

    # Page 1 should be title page, not chapter-1
    assert ledger["pages"][0]["section"] == "frontmatter-title"
    assert ledger["pages"][0]["reason"] == "title page"

    # Page 2 should be copyright, not chapter-1
    assert ledger["pages"][1]["section"] == "frontmatter-copyright"
    assert ledger["pages"][1]["reason"] == "copyright"

    # Page 3 should be chapter-1
    assert ledger["pages"][2]["section"] == "chapter-1"

    # Structure should include frontmatter sections
    sections = [s["section"] for s in ledger["structure"]]
    assert "frontmatter-title" in sections
    assert "frontmatter-copyright" in sections
    assert "chapter-1" in sections


def test_unnumbered_section_detection():
    # Real-book shape (Unfinished Victory p.5): the section heading, an
    # ALL-CAPS subtitle, then mixed-case body text. The subtitle is the
    # title; the body line must NOT be swallowed into it.
    from worker.prep.structure import find_headings

    units = [
        {"pdf_page": 1, "half": None, "text": "INTRODUCTION\n\nHISTORIAN\u2019S TESTAMENT\n\nTHIS book, which is based upon a larger work now slaid aside, was written before the war. I wrote it as an historian\u2019s attempt to retell the story.", "geom": None, "normalized": {}},
        {"pdf_page": 2, "half": None, "text": "More introduction text here.", "geom": None, "normalized": {}},
        {"pdf_page": 3, "half": None, "text": "CHAPTER ONE\n\nTHE TREATY OF VERSAILLES\n\nThe peace which ended the Great War.", "geom": None, "normalized": {}},
        {"pdf_page": 4, "half": None, "text": "PART II\n\nTHE WAR YEARS\n\nThe war began in 1939.", "geom": None, "normalized": {}},
        {"pdf_page": 5, "half": None, "text": "More war text.", "geom": None, "normalized": {}},
        {"pdf_page": 6, "half": None, "text": "EPILOGUE\n\nTHE AFTERMATH\n\nThe war ended in 1945.", "geom": None, "normalized": {}},
    ]
    heads = find_headings(units)
    assert len(heads) == 4
    assert heads[0]["label"] == "Introduction"
    assert heads[0]["title"] == "Historian\u2019s Testament"
    assert heads[1]["title"] == "The Treaty of Versailles"
    assert heads[2]["label"] == "Part II"
    assert heads[2]["title"] == "The War Years"
    assert heads[3]["label"] == "Epilogue"
    assert heads[3]["title"] == "The Aftermath"


def test_unnumbered_section_with_chapters():
    from worker.prep.structure import find_headings

    units = [
        {"pdf_page": 1, "half": None, "text": "PROLOGUE\n\nTHE BEGINNING\n\nIt started on a cold winter night.", "geom": None, "normalized": {}},
        {"pdf_page": 2, "half": None, "text": "CHAPTER 1\n\nTHE FIRST DAY\n\nThe sun rose over the hills.", "geom": None, "normalized": {}},
        {"pdf_page": 3, "half": None, "text": "CHAPTER 2\n\nTHE SECOND DAY\n\nThe journey continued.", "geom": None, "normalized": {}},
        {"pdf_page": 4, "half": None, "text": "AFTERWORD\n\nREFLECTIONS\n\nLooking back on the journey.", "geom": None, "normalized": {}},
    ]
    heads = find_headings(units)
    assert len(heads) == 4
    assert heads[0]["label"] == "Prologue"
    assert heads[0]["title"] == "The Beginning"
    assert heads[1]["title"] == "The First Day"
    assert heads[2]["title"] == "The Second Day"
    assert heads[3]["label"] == "Afterword"
    assert heads[3]["title"] == "Reflections"


def test_detect_chapters_excludes_toc_page():
    # The CONTENTS page's 'CHAPTER 1' entry lines are not real headings;
    # detect_chapters must skip frontmatter-toc pages when scanning.
    from worker.prep.pdf_parser import detect_chapters

    pages = [
        {"page": 1, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH", "images": 0},
        {"page": 2, "text": "CONTENTS\n\nCHAPTER 1 ......... 9\nCHAPTER 2 ......... 20", "images": 0},
        {"page": 3, "text": "CHAPTER 1\n\nTHE TREATY\n\nBody text of the first chapter follows here.", "images": 0},
        {"page": 4, "text": "More body text of chapter one.", "images": 0},
    ]
    chapters = detect_chapters(pages)
    assert len(chapters) == 1
    assert chapters[0]["section"] == "chapter-1"
    assert chapters[0]["start_page"] == 3
    assert chapters[0]["pages"] == [3, 4]


def test_detect_chapters_unnumbered_section_slug():
    from worker.prep.pdf_parser import detect_chapters

    pages = [
        {"page": 1, "text": "INTRODUCTION\n\nHISTORIAN\u2019S TESTAMENT\n\nTHIS book, which is based upon a larger work now slaid aside, was written before the war.", "images": 0},
        {"page": 2, "text": "More introduction text here.", "images": 0},
    ]
    chapters = detect_chapters(pages)
    assert len(chapters) == 1
    assert chapters[0]["section"] == "section-introduction"
    assert chapters[0]["label"] == "Introduction"
    assert chapters[0]["title"] == "Historian\u2019s Testament"
    assert chapters[0]["pages"] == [1, 2]


def test_detect_chapters_academic_front_matter():
    # Issue #84 (The Abilities of Man, job cdc650ce): academic front matter
    # breaks the chapter detector three ways, all reproduced from the real
    # PyMuPDF text layer of the book:
    # 1. a running header ('vi' + 'FOREWORD') re-triggers the Foreword section;
    # 2. a part page ('PART I' + title + 'CHAPTER' + 'I') merges the part and
    #    the chapter into one heading;
    # 3. 'CHAPTER' and its number arrive on separate lines, so chapters II
    #    and III are missed entirely.
    from worker.prep.pdf_parser import detect_chapters

    pages = [
        {"page": 9, "text": "FOREWORD\n\nTHIS work is the product of many hands and much patience.\n\nFurther body text of the foreword.", "images": 0},
        {"page": 10, "text": "vi\nFOREWORD\nstimulating comments on\nthe\ntext, and further thanks must be rendered for several remarks that have been useful.", "images": 0},
        {"page": 13, "text": "PART I\nTHE RIVAL DOCTRINES\nCHAPTER\nI\nTHE PROBLEM\nTo begin with, a few lines may be useful to mark out the ground of our inquiry.", "images": 0},
        {"page": 16, "text": "CHAPTER\nII\nMONARCHIC DOCTRINE\n:\n\" INTELLIGENCE.\nPRESENT DOMINANCE OF THIS DOCTRINE.\nUniversal Acceptance in Popular Usage.", "images": 0},
        {"page": 38, "text": "CHAPTER\nIII\nOLIGARCHIC DOCTRINE\n: FORMAL FACULTIES.\nGENERAL NATURE OF THE DOCTRINE.\nAssumption of a Few Great Powers.", "images": 0},
        {"page": 53, "text": "CHAPTER IV\nOLIGARCHIC DOCTRINE\n: TYPES\nCURRENT ADVOCACY.\nGeneral Nature of the Doctrine.\nThe Trait of Perseveration.", "images": 0},
    ]
    chapters = detect_chapters(pages)
    sections = [ch["section"] for ch in chapters]
    # (a) the repeated 'Foreword' running header must not create a second section
    assert sections.count("section-foreword") == 1
    # (b) part and chapter are distinct levels: Part I keeps its own title and
    #     chapter I is detected separately
    assert "section-part-i" in sections
    assert "chapter-1" in sections
    # (3) chapters II and III are detected despite the split 'CHAPTER' + number lines
    assert "chapter-2" in sections
    assert "chapter-3" in sections
    assert "chapter-4" in sections
    by_section = {ch["section"]: ch for ch in chapters}
    # boundaries: each chapter starts on its own page
    assert by_section["chapter-1"]["start_page"] == 13
    assert by_section["chapter-2"]["start_page"] == 16
    assert by_section["chapter-3"]["start_page"] == 38
    assert by_section["chapter-4"]["start_page"] == 53
    # the part heading keeps its own title (not merged with the chapter title)
    assert by_section["section-part-i"]["title"] == "The Rival Doctrines"
    assert by_section["chapter-1"]["title"] == "The Problem"


def test_pdf_and_epub_classifiers_agree():
    # Issue #42: classify_page and classify_epub_item are wrappers over
    # one classifier. Every input must classify identically on both
    # paths — including the cases where the old twins had drifted
    # (acknowledgments and backmatter rules existed only on the PDF side).
    from worker.prep.epub_parser import classify_epub_item
    from worker.prep.pdf_parser import classify_page

    cases = [
        # (text, images)
        ("", 3),                                   # illustration only
        ("", 0),                                   # blank
        ("Copyright 2026 by A. Author. All rights reserved.", 0),
        ("CONTENTS\n\nCHAPTER 1 ......... 9\nCHAPTER 2 ......... 20", 0),  # case-insensitive heading
        ("DEDICATION\n\nFor my wife, who understood", 0),
        ("Body text. For events outstripped me. And more words here to fill it out.", 0),  # mid-page 'For ...'
        ("ACKNOWLEDGMENTS\n\nThanks to everyone who helped with this book over the years.", 0),
        ("INDEX\n\nSmith, John ......... 1\nAdventure, The .... 5", 0),
        ("Chapter 1\n\nThis is the first chapter with plenty of body text to read.", 0),
        ("This is plain body text of an ordinary chapter, long enough to classify.", 0),
    ]
    for text, images in cases:
        page = {"page": 1, "text": text, "images": images}
        item = {"page": 1, "item": "x.xhtml", "text": text, "images": images, "media_type": "application/xhtml+xml"}
        assert classify_page(page) == classify_epub_item(item), (
            f"classifiers disagree on {text[:40]!r}: {classify_page(page)} vs {classify_epub_item(item)}"
        )


def test_classification_keyword_tables_defined_once():
    # Issue #42 guard: the keyword tables must come from page_types, not
    # be re-declared in the consuming files.
    import worker.prep.epub_parser as epub_parser
    import worker.prep.frontmatter as fm_mod
    import worker.prep.page_types as page_types
    import worker.prep.pdf_parser as pdf_parser
    import worker.prep.structure as structure_mod

    # No classifier body left in the wrappers (no 'body text' returns inline)
    src_pdf = open(pdf_parser.__file__).read()
    src_epub = open(epub_parser.__file__).read()
    assert 'return "kept", "body text"' not in src_pdf.split("def classify_page")[1].split("def ")[0]
    assert 'return "kept", "body text"' not in src_epub.split("def classify_epub_item")[1].split("def ")[0]
    # Backmatter tables are the page_types objects, not copies
    assert structure_mod.BACK_MATTER_RE is page_types.BACKMATTER_EXCLUSION_RE
    assert fm_mod.BACKMATTER_RE is page_types.BACKMATTER_LABEL_RES


def test_build_page_ledger_uses_passed_fm_sections():
    # fm_sections passed in must be used verbatim, not recomputed.
    from worker.prep.page_ledger import build_page_ledger

    pages = [
        # Text that would NOT classify as frontmatter on its own
        {"page": 1, "text": "Just some plain body text here, long enough to count as text.", "action": "kept", "reason": "body text"},
        {"page": 2, "text": "More plain body text here, also long enough to count.", "action": "kept", "reason": "body text"},
    ]
    chapters = [
        {"number": 1, "title": "Chapter 1", "section": "chapter-1", "start_page": 1, "end_page": 2, "pages": [1, 2]},
    ]
    fm_sections = {1: "frontmatter-title"}  # externally supplied
    ledger = build_page_ledger("pdf", "test.pdf", pages, chapters, fm_sections=fm_sections)
    assert ledger["pages"][0]["section"] == "frontmatter-title"
    assert ledger["pages"][0]["reason"] == "title page"
    assert ledger["pages"][1]["section"] == "chapter-1"


def test_build_page_ledger_epub_chapter_structure_items():
    # Issue #139: chapters carry page numbers (ints), not page dicts. The
    # epub structure builder must map them to items, not call .get on ints.
    from worker.prep.page_ledger import build_page_ledger

    pages = [
        {"page": 1, "item": "ch1.xhtml", "text": "Chapter 1\n\nBody text.", "action": "kept", "reason": "body text"},
        {"page": 2, "item": "ch2.xhtml", "text": "More content.", "action": "kept", "reason": "body text"},
    ]
    chapters = [
        {"number": 1, "title": "Chapter 1", "section": "chapter-1", "start_page": 1, "end_page": 2, "pages": [1, 2]},
    ]
    ledger = build_page_ledger("epub", "test.epub", pages, chapters)
    chapter_section = next(s for s in ledger["structure"] if s["section"] == "chapter-1")
    assert chapter_section["items"] == ["ch1.xhtml", "ch2.xhtml"]


def test_detect_chapters_uses_passed_fm_sections():
    # A page marked as TOC via passed-in fm_sections must be excluded
    # from the heading scan even when its text lacks TOC heuristics.
    from worker.prep.pdf_parser import detect_chapters

    pages = [
        {"page": 1, "text": "CHAPTER 1\n\nTHE TREATY\n\nBody text of the first chapter follows here.", "images": 0},
        {"page": 2, "text": "CHAPTER 1\n\nTHE REAL ONE\n\nBody text that goes on and on here for a while.", "images": 0},
    ]
    fm_sections = {1: "frontmatter-toc"}
    chapters = detect_chapters(pages, fm_sections=fm_sections)
    assert len(chapters) == 1
    assert chapters[0]["start_page"] == 2


def test_chapter_title_stops_at_epigraph_quote():
    # Issue #44: Unfinished Victory ch.2 — the title collection must stop
    # at the epigraph line that opens with a quotation mark. Chapter 1
    # previously escaped only via the >100-char fallback; ch.2's short
    # epigraph was swallowed into its title.
    from worker.prep.structure import find_headings

    units = [
        {"pdf_page": 33, "half": None, "text": "CHAPTER I\nFAMINE OVER EUROPE\n\u2018\u201cT saw in vision the worm in the wheat\nAnd in the shops nothing for people to eat ;\nRALPH HODGSON\nIN the middle of the war famine came to central Europe.", "geom": None, "normalized": {}},
        {"pdf_page": 60, "half": None, "text": "CHAPTER 2\nTHE POUND OF FLESH\n\u201cWhen we\u2019ve wound up the watch on the Rhine,\nO Keir Hardie no doubt will repine !\n\u2018Hurrah !\u2019 we\u2019ll cry,", "geom": None, "normalized": {}},
    ]
    heads = find_headings(units)
    assert len(heads) == 2
    assert heads[0]["title"] == "Famine Over Europe"
    assert heads[1]["title"] == "The Pound of Flesh"


def test_ocr_artifact_and_indent_helpers():
    # Issue #46: pipe glyphs are page scratches, not prose; paragraph
    # indentation survives OCR as leading spaces.
    from worker.prep.ocr import _drop_artifact_words, _indent_spaces, _page_margin_and_char_px

    words = [
        {"text": "complete", "left": 100, "width": 200},
        {"text": "|", "left": 400, "width": 8},
        {"text": "confidence", "left": 500, "width": 240},
    ]
    kept = _drop_artifact_words(words)
    assert [w["text"] for w in kept] == ["complete", "confidence"]

    # p.22 numbers: 'But a terrible shock' first word at left=470,
    # page margin ~357, char width ~23px -> 4 leading spaces.
    assert _indent_spaces(470, 357, 23.0) == 4
    # Letter-bearing jitter (T vs I) rounds to nothing.
    assert _indent_spaces(373, 357, 23.0) == 0
    # Centered display lines are capped.
    assert _indent_spaces(2000, 357, 23.0) == 12
    # Left of the margin and missing margin are safe.
    assert _indent_spaces(300, 357, 23.0) == 0
    assert _indent_spaces(470, None, 23.0) == 0

    lines = [
        {"words": [{"left": 354, "text": "a", "width": 46}]},
        {"words": [{"left": 355, "text": "bb", "width": 46}, {"left": 600, "text": "ccc", "width": 69}]},
        {"words": [{"left": 470, "text": "dd", "width": 46}]},
        {"words": [{"left": 357, "text": "eee", "width": 69}]},
    ]
    margin, char_px = _page_margin_and_char_px(lines)
    assert margin == 357          # median of first-word lefts [354,355,357,470]
    assert char_px == 23.0        # median of word width / char count

    # Too few lines: no margin estimate, no indentation applied.
    assert _page_margin_and_char_px(lines[:2]) == (None, 0.0)


def test_ocr_quality_gate_structural_triggers(tmp_path, monkeypatch):
    # Issue #48: the gate must flag pages carrying junk that the old stub
    # dictionary check (always 1.0) and the mean confidence could not see.
    import os

    from worker.prep.ocr_cleanup import OcrQualitySettings, judge_ocr_quality, _dictionary_share

    # Fixture dictionary so the tests do not depend on host word lists.
    dict_dir = tmp_path / "dict"
    dict_dir.mkdir()
    (dict_dir / "american-english-large").write_text(
        "book\nwar\nbritish\npeople\nprepared\nfight\nthe\nof\nand\nwas\npublished\nin\nby\n"
    )
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dict_dir))

    settings = OcrQualitySettings(min_confidence=0.0)

    # Clean page: passes.
    clean = {"text": "the book of war and the people was prepared", "confidence": 96.0}
    result = judge_ocr_quality(clean, settings)
    assert result["passed"], result["reasons"]
    assert result["dict_share"] == 1.0

    # Real dictionary measure: junk words lower the share (the old stub
    # returned 1.0 for anything alphabetic).
    assert _dictionary_share("the book of gobbleyx") == 0.75
    junky = {"text": "the book of gobbleyx and frumious bandersnatch", "confidence": 96.0}
    result = judge_ocr_quality(junky, settings)
    assert not result["passed"]
    assert any(r.startswith("low_dict_share") for r in result["reasons"])

    # Scan-edge clipped line: lowercase fragment after terminal punctuation
    # mid-line ('fight. ry did not' — Unfinished Victory p.22).
    clipped = {"text": "the British people were prepared to fight. ry did not", "confidence": 96.0}
    result = judge_ocr_quality(clipped, settings)
    assert not result["passed"]
    assert any(r.startswith("mid_line_lower_restart") for r in result["reasons"]), result["reasons"]

    # Digit+letter junk token ('1x' — misread roman-numeral footer).
    mixed = {"text": "the book of war 1x and the people", "confidence": 96.0}
    result = judge_ocr_quality(mixed, settings)
    assert any(r.startswith("digit_letter_token") for r in result["reasons"]), result["reasons"]

    # Real numbers ('1940') carry no letters and do not trip the trigger.
    dated = {"text": "the book of war published in 1940 by the people", "confidence": 96.0}
    result = judge_ocr_quality(dated, settings)
    assert result["passed"], result["reasons"]

    # Missing word list: the gate fails with the named error (#227/#228)
    # instead of silently passing the dictionary check.
    from worker.prep.cleanup import DictionaryUnavailableError

    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(tmp_path / "nowhere"))
    clipped2 = {"text": "the British people were prepared to fight. ry did not", "confidence": 96.0}
    with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable"):
        judge_ocr_quality(clipped2, settings)


def _abbyy_fixture() -> str:
    """A minimal ABBYY FineReader XML: two pages, wordStart-delimited
    charParams, per-char confidence/suspicious — the real archive schema
    (no spaces are stored; words are wordStart runs)."""
    def ch(text, conf, start=False, suspicious=False, dictionary=True, l=0):
        return (
            f'<charParams l="{l}" t="10" r="{l + 4}" b="20" '
            f'wordStart="{"true" if start else "false"}" '
            f'suspicious="{"true" if suspicious else "false"}" '
            f'wordFromDictionary="{"true" if dictionary else "false"}" '
            f'wordNormal="true" wordNumeric="false" wordIdentifier="false" '
            f'charConfidence="{conf}">{text}</charParams>'
        )

    speajrman = "".join(
        ch(c, conf, start=(i == 0), suspicious=susp, dictionary=False, l=10 + 4 * i)
        for i, (c, conf, susp) in enumerate(
            [("S", 55, False), ("P", 55, False), ("E", 55, True), ("A", 53, True),
             ("J", 55, True), ("R", 30, True), ("M", 55, False), ("A", 54, False),
             ("N", 55, False)]
        )
    )
    page1 = (
        '<page width="100" height="100"><block blockType="Text"><text><par><line>'
        '<formatting lang="EnglishUnitedStates" ff="Arial" fs="22.5">'
        + ch("T", 95, start=True) + ch("H", 95) + ch("E", 95)
        + speajrman
        + "</formatting></line></par></text></block></page>"
    )
    page2 = (
        '<page width="100" height="100"><block blockType="Text"><text><par><line>'
        '<formatting lang="EnglishUnitedStates" ff="Times" fs="10">'
        + "".join(ch(c, 98, start=(i == 0)) for i, c in enumerate("holzinger"))
        + "</formatting></line></par></text></block></page>"
    )
    return f"<document>{page1}{page2}</document>"


def test_parse_abbyy_words_assembles_wordstart_runs(tmp_path):
    from worker.prep.abbyy_xml import parse_abbyy_words

    path = tmp_path / "abbyy.xml"
    path.write_text(_abbyy_fixture())
    pages = parse_abbyy_words(str(path))
    assert sorted(pages) == [1, 2]
    words1 = pages[1]
    assert [w["text"] for w in words1] == ["THE", "SPEAJRMAN"]
    spear = words1[1]
    assert spear["confidence"] == 52  # mean of the char confidences
    assert spear["min_confidence"] == 30
    assert spear["suspicious"] is True
    assert spear["from_dictionary"] is False
    assert [w["text"] for w in pages[2]] == ["holzinger"]
    assert pages[2][0]["from_dictionary"] is True


def test_annotate_declared_sites_engine_signal_split(tmp_path):
    from worker.prep.abbyy_xml import annotate_declared_sites, parse_abbyy_words, page_summaries

    path = tmp_path / "abbyy.xml"
    path.write_text(_abbyy_fixture())
    pages = parse_abbyy_words(str(path))
    sites = [
        {"page": 1, "word": "speajrman", "count": 1},
        {"page": 2, "word": "holzinger", "count": 1},
        {"page": 9, "word": "unmatched", "count": 1},
    ]
    annotate_declared_sites(sites, pages)
    assert sites[0]["engine_confidence"] == 52
    assert sites[0]["engine_suspicious"] is True
    assert sites[0]["engine_flagged"] is True  # damage side of the split
    assert sites[1]["engine_confidence"] == 98
    assert sites[1]["engine_flagged"] is False  # engine-confident author word
    assert "engine_confidence" not in sites[2]  # no signal is not a signal
    summaries = page_summaries(pages, [1, 2])
    assert summaries[0]["flagged_words"] == 1
    assert summaries[1]["flagged_words"] == 0


def test_fetch_abbyy_xml_verifies_manifest(tmp_path):
    import gzip
    import hashlib as _hl

    from worker.prep import abbyy_xml

    gz = gzip.compress(b"<document><page></page></document>")
    gz_sha1 = _hl.sha1(gz).hexdigest()
    xml_sha1 = _hl.sha1(gzip.decompress(gz)).hexdigest()

    class _Resp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

        @property
        def content(self):
            return self._payload

    class _Client:
        def __init__(self, pdf_sha1):
            self.pdf_sha1 = pdf_sha1

        def get(self, url, **kwargs):
            if "metadata" in url:
                return _Resp({"files": [
                    {"name": "item.pdf", "sha1": self.pdf_sha1},
                    {"name": "item_abbyy.gz", "sha1": gz_sha1},
                ]})
            return _Resp(gz)

    cache = str(tmp_path / "cache" / "abbyy.xml")
    entry = abbyy_xml.fetch_abbyy_xml(
        "item", cache, http=_Client("a" * 40), pdf_sha1="a" * 40  # type: ignore[arg]
    )
    assert entry["name"] == "item_abbyy.gz"
    assert open(cache, "rb").read() == gzip.decompress(gz)

    # a re-derived item (manifest pdf sha1 != our input) refuses ingestion
    import pytest

    with pytest.raises(ValueError):
        abbyy_xml.fetch_abbyy_xml(
            "item", cache, http=_Client("b" * 40), pdf_sha1="a" * 40  # type: ignore[arg]
        )
    # a corrupt download (sha1 mismatch) refuses too
    class _BadClient(_Client):
        def get(self, url, **kwargs):
            resp = super().get(url, **kwargs)
            return _Resp(b"corrupt bytes") if "download" in url else resp

    with pytest.raises(ValueError):
        abbyy_xml.fetch_abbyy_xml(
            "item", cache, http=_BadClient("a" * 40), pdf_sha1="a" * 40  # type: ignore[arg]
        )


def _make_image_only_pdf() -> bytes:
    """One-page PDF with no text layer (forces the OCR path when enabled)."""
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    # A solid rectangle is enough for an image page; no insert_textbox.
    page.draw_rect(fitz.Rect(40, 40, 200, 200), color=(0, 0, 0), fill=(0.2, 0.2, 0.2))
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    return buf.getvalue()


def _stub_prep_worker(tmp_path, out, http=None):
    """Minimal PrepWorker with stub analyzer/redis/http for process_job tests."""
    from worker.prep.worker import PrepWorker

    class StubAnalyzer:
        def analyze(self, **kwargs):
            return {
                "subject_summary": "summary",
                "author_tone": "tone",
                "narration_style_recommendations": [
                    {"style": "neutral", "reason": "r1", "confidence": "high"},
                    {"style": "noir-mystery", "reason": "r2", "confidence": "medium"},
                    {"style": "literary-fiction", "reason": "r3", "confidence": "low"},
                ],
                "suggested_voice_recipes": [],
            }

        def analyze_chapters(self, **kwargs):
            return []

    class FakeRedis:
        def blmove(self, src, dst, timeout=30, src_end=None, dst_end=None):
            return None

        def hset(self, name, key, value):
            return 1

        def hdel(self, name, key):
            return 1

        def lrem(self, name, count, value):
            return 0

        def exists(self, name):
            return 0

        def delete(self, name):
            return 1

    class FakeHttp:
        def post(self, url, headers=None, json=None, timeout=None):
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def delete(self, url, headers=None):
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def get(self, url, headers=None, timeout=None, stream=None):
            return type(
                "R",
                (),
                {
                    "status_code": 200,
                    "content": b"",
                    "raise_for_status": lambda self=None: None,
                    "json": lambda self=None: {"status": "submitted"},
                },
            )()

    return PrepWorker(
        {
            "node_id": "n",
            "coordinator_url": "http://c/api/v1",
            "api_key": "k",
            "redis_host": "localhost",
            "redis_port": 6379,
            "output_prefix": str(out) + "/",
        },
        http=http or FakeHttp(),
        redis_client=FakeRedis(),
        analyzer=StubAnalyzer(),
    )


def test_parse_pdf_returns_ocr_count_zero_for_born_digital():
    """Born-digital PDFs never OCR; ocr_count stays 0 (#126)."""
    doc = parse_pdf(make_test_pdf(), use_ocr=True)
    assert doc["ocr_count"] == 0


def test_parse_pdf_returns_ocr_count_when_ocr_runs(monkeypatch):
    """Image-only PDF with a stubbed ocr_page increments ocr_count (#126)."""
    from worker.prep import ocr as ocr_mod
    from worker.prep import ocr_cleanup

    def fake_ocr_page(page, dpi=300, language="eng"):
        return {
            "text": "Chapter 1\n\nThis is OCR text for the scanned page.",
            "confidence": 90.0,
            "words": [{"text": "Chapter", "conf": 90}],
            "low_conf_words": 0,
        }

    monkeypatch.setattr(ocr_mod, "ocr_page", fake_ocr_page)
    # Keep the quality gate from depending on the host dictionary.
    monkeypatch.setattr(
        ocr_cleanup,
        "judge_ocr_quality",
        lambda result, settings: {
            "passed": True,
            "confidence": 90.0,
            "dict_share": 1.0,
            "reasons": [],
        },
    )
    doc = parse_pdf(_make_image_only_pdf(), use_ocr=True)
    assert doc["ocr_count"] == 1
    assert doc["pages"][0]["ocr_quality"] is not None


def test_prep_manifest_ocr_used_false_for_born_digital(tmp_path):
    """Born-digital PDF leaves validation.ocr_used False by design (#126)."""
    out = tmp_path / "out"
    out.mkdir()
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(make_test_pdf())
    worker = _stub_prep_worker(tmp_path, out)
    package = worker.process_job(
        {
            "job_id": "j-born",
            "input_format": "pdf",
            "input_url": f"file://{pdf_path}",
            "metadata": {"title": "T", "author": "A"},
        }
    )
    assert package["manifest"]["validation"]["ocr_used"] is False
    assert package["manifest"]["validation"]["abbyy_used"] is False


def test_prep_manifest_ocr_used_true_when_ocr_runs(tmp_path, monkeypatch):
    """Image-only PDF with stubbed ocr_page sets validation.ocr_used True (#126)."""
    from worker.prep import ocr as ocr_mod
    from worker.prep import ocr_cleanup

    def fake_ocr_page(page, dpi=300, language="eng"):
        return {
            "text": "Chapter 1\n\nScanned body text long enough for the ledger.",
            "confidence": 92.0,
            "words": [{"text": "Chapter", "conf": 92}],
            "low_conf_words": 0,
        }

    monkeypatch.setattr(ocr_mod, "ocr_page", fake_ocr_page)
    monkeypatch.setattr(
        ocr_cleanup,
        "judge_ocr_quality",
        lambda result, settings: {
            "passed": True,
            "confidence": 92.0,
            "dict_share": 1.0,
            "reasons": [],
        },
    )
    out = tmp_path / "out"
    out.mkdir()
    pdf_path = tmp_path / "scan.pdf"
    pdf_path.write_bytes(_make_image_only_pdf())
    worker = _stub_prep_worker(tmp_path, out)
    package = worker.process_job(
        {
            "job_id": "j-ocr",
            "input_format": "pdf",
            "input_url": f"file://{pdf_path}",
            "metadata": {"title": "Scan", "author": "A"},
        }
    )
    assert package["manifest"]["validation"]["ocr_used"] is True
    # Conditional class demands ocr-quality.json when the flag is true.
    assert (out / "ocr-quality.json").exists()


def test_prep_manifest_abbyy_used_true_on_successful_fetch(tmp_path, monkeypatch):
    """Mocked successful ABBYY fetch+parse sets validation.abbyy_used True (#126)."""
    from worker.prep import abbyy_xml

    def fake_fetch(identifier, dest_path, http=None, pdf_sha1=None):
        # Minimal ABBYY XML with one page / one word so parse succeeds.
        xml = (
            '<?xml version="1.0"?>'
            "<document>"
            '<page width="100" height="100">'
            "<block><text><par><line>"
            '<formatting><charParams l="1" t="1" r="10" b="10" '
            'charConfidence="95" wordStart="true">H</charParams>'
            '<charParams l="10" t="1" r="20" b="10" charConfidence="95">'
            "i</charParams>"
            "</formatting></line></par></text></block>"
            "</page></document>"
        )
        open(dest_path, "w").write(xml)
        return {"name": "item_abbyy.gz"}

    monkeypatch.setattr(abbyy_xml, "fetch_abbyy_xml", fake_fetch)
    out = tmp_path / "out"
    out.mkdir()
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(make_test_pdf())
    worker = _stub_prep_worker(tmp_path, out)
    package = worker.process_job(
        {
            "job_id": "j-abbyy",
            "input_format": "pdf",
            "input_url": f"file://{pdf_path}",
            "metadata": {
                "title": "T",
                "author": "A",
                "archive_identifier": "test-item",
            },
        }
    )
    assert package["manifest"]["validation"]["abbyy_used"] is True
    assert (out / "abbyy-quality.json").exists()


# --- Issue #175, round 4: the default rule ------------------------------
#
# The rule no longer infers a header from font size. A candidate line is
# stripped only when every one of these holds: it is the first line of the
# page's text block; the identical normalised text opens at least two pages;
# those pages put it in the same vertical band; it is at most 60 characters;
# it carries no sentence-final punctuation; at least 120 characters of body
# follow it on the page; and its measured size is not smaller than the body
# text around it. A check that cannot be evaluated -- no geometry, no page
# position, no box height -- keeps the line. Unknown is not evidence.
#
# The tradeoff is deliberate: a running header that escapes the rule is
# narrated (cosmetic); real prose is never deleted.

_B175_BODY = (
    "The campaign opened in the spring of nineteen forty.",
    "The column moved north along the river road before dawn.",
    "The bridge held only water where the mill once stood.",
    "The garrison withdrew on the third day of the month.",
    "The commission closed its file in the autumn of that year.",
)


def _page_body(n):
    """Three body lines for page n: the first is unique to the page (so it is
    never itself a repeated opening line) and the three total over 120 chars."""
    return [f"Page {n}. {_B175_BODY[n % 5]}",
            _B175_BODY[(n + 1) % 5], _B175_BODY[(n + 2) % 5]]


def _text_pages(count, opening=None, opening_pages=(2, 3)):
    """Pages as plain dicts with no geometry (EPUB, ABBYY, old page records)."""
    pages = []
    for n in range(1, count + 1):
        lines = _page_body(n)
        if opening is not None and n in opening_pages:
            lines = [opening] + lines
        pages.append({"page": n, "text": "\n".join(lines), "images": 0})
    return pages


def _script_segments(pages, title="Unfinished Victory"):
    """normalize_pages + build_narrator_script for a single-chapter fixture; returns segments."""
    from worker.prep.cleanup import normalize_pages

    normalized, _notes = normalize_pages(pages, title=title)
    chapters = [
        {
            "number": 1,
            "title": "The Campaign",
            "section": "chapter-1",
            "start_page": 1,
            "end_page": len(pages),
            "pages": list(range(1, len(pages) + 1)),
        },
    ]
    script = build_narrator_script(
        "job-175", "pdf", "book.pdf", title, "Arthur Bryant",
        "en", normalized, chapters,
    )
    return [seg for ch in script["chapters"] for seg in ch["segments"]]


def _segments_with(segments, needle):
    return [seg for seg in segments if needle in seg["text"]]


def test_title_case_running_header_never_becomes_script_segment():
    """Issue #175: a title-case running header must not be narrated. Round 5
    uses persistence as the evidence: this header opens pages 2, 3 and 4 of a
    six-page excerpt, sits at the same y on all three, opens the text block,
    and has more than 120 characters of body below -- so every check holds
    and it strips."""
    import fitz

    from worker.prep.cleanup import normalize_pages

    header = "The Complete Text"
    doc = fitz.open()
    for n in range(1, 7):
        page = doc.new_page(width=612, height=792)
        if n in (2, 3, 4):
            page.insert_text((72, 40), header, fontsize=11, fontname="tiro")
        for i, ln in enumerate(_page_body(n)):
            page.insert_text((72, 100 + 18 * i), ln, fontsize=11, fontname="tiro")
    pdf = doc.tobytes()
    doc.close()

    pages = parse_pdf(pdf, use_ocr=False)["pages"]
    normalized, notes = normalize_pages(pages, title="Unfinished Victory")
    chapters = [
        {
            "number": 1,
            "title": "The Campaign",
            "section": "chapter-1",
            "start_page": 1,
            "end_page": 6,
            "pages": [1, 2, 3, 4, 5, 6],
        },
    ]
    script = build_narrator_script(
        "job-175", "pdf", "book.pdf", "Unfinished Victory", "Arthur Bryant",
        "en", normalized, chapters,
    )
    segments = [seg for ch in script["chapters"] for seg in ch["segments"]]
    assert segments, "fixture must produce at least one segment"
    assert any(note[0] == "header-removed" for note in notes), (
        f"a header persisting over three pages must strip; notes: {notes}"
    )
    for seg in segments:
        assert header not in seg["text"], (
            f"running header leaked into segment {seg['id']}: {seg['text']!r}"
        )


def test_two_page_running_header_is_narrated():
    """Round 5's tradeoff, stated plainly: a title-case header that opens only
    two pages is not stripped, because two pages is exactly what a refrain and
    a section title do. It is narrated; that is the accepted cost."""
    import fitz

    from worker.prep.cleanup import normalize_pages

    header = "The Complete Text"
    doc = fitz.open()
    for n in range(1, 6):
        page = doc.new_page(width=612, height=792)
        if n in (2, 3):
            page.insert_text((72, 40), header, fontsize=11, fontname="tiro")
        for i, ln in enumerate(_page_body(n)):
            page.insert_text((72, 100 + 18 * i), ln, fontsize=11, fontname="tiro")
    pdf = doc.tobytes()
    doc.close()

    pages = parse_pdf(pdf, use_ocr=False)["pages"]
    normalized, _notes = normalize_pages(pages, title="Unfinished Victory")
    assert header in normalized[1]["text"] and header in normalized[2]["text"], (
        "a header on two pages is narrated by the round-5 default, not stripped"
    )


def test_two_page_verse_refrain_survives_as_segment():
    """A verse refrain opening two pages is not a running header. Without page
    geometry the default rule cannot evaluate the page position or the size,
    and unknown is not evidence, so the refrain is narrated."""
    refrain = "I remember the river"
    segments = _script_segments(_text_pages(5, opening=refrain))
    assert _segments_with(segments, refrain), (
        f"the two-page verse refrain was deleted; it must survive as segments "
        f"(segments: {[seg['text'] for seg in segments]})"
    )


def test_two_page_section_title_survives_as_segment():
    """A section title opening two pages is not a running header: without
    geometry the page position and size are unknown, so the title is
    narrated."""
    section = "The Storm"
    segments = _script_segments(_text_pages(5, opening=section))
    assert _segments_with(segments, section), (
        f"the two-page section title was deleted; it must survive as segments "
        f"(segments: {[seg['text'] for seg in segments]})"
    )


def test_geometryless_page_never_strips_a_repeated_opening_line():
    """The default on a page with no geometry at all: strip nothing. A short
    title-case line that opens two pages would also fail the three-page
    persistence check, but the rule refuses already because the page position
    cannot be evaluated: unknown is not evidence."""
    from worker.prep.cleanup import normalize_pages

    opening = "The Complete Text"
    normalized, _notes = normalize_pages(_text_pages(5, opening=opening), title="Unfinished Victory")
    for page in normalized:
        if page["page"] in (2, 3):
            assert opening in page["text"], (
                f"a geometry-less page must strip nothing; page {page['page']}: {page['text']!r}"
            )


# --- Issue #175: the header decision on page geometry -------------------
#
# A born-digital page carries true point sizes. A running header set at body
# size is caught by the default rule (first line, repeat, same band, length,
# body below, size); one set smaller than the body is narrated by design --
# the smaller size cannot be told apart from the descender-less OCR artifact
# that deleted prose in round 3, and narrating a stray header is cosmetic.


def _geom_line(text, x, y, size):
    return {"text": text, "x": x, "y": y, "size": size}


def _geom_unit(n, lines):
    """A page dict with per-line geometry, in the shape normalize_pages consumes."""
    text = "".join(ln["text"] + "\n" for ln in lines)
    geom = [{"x": ln["x"], "y": ln["y"], "size": ln["size"], "text": ln["text"]} for ln in lines]
    return {"page": n, "text": text, "images": 0, "geom": geom}


def _bd_units(count, header=None, header_pages=(2, 3, 4), header_y=40,
              header_size=11, body_size=11):
    """Born-digital pages: an optional header line plus three body lines."""
    pages = []
    for n in range(1, count + 1):
        lines = []
        if header is not None and n in header_pages:
            lines.append(_geom_line(header, 72, header_y, header_size))
        lines += [_geom_line(ln, 72, 100 + 18 * i, body_size)
                  for i, ln in enumerate(_page_body(n))]
        pages.append(_geom_unit(n, lines))
    return pages


def test_geometry_top_band_header_strips_on_three_pages():
    """The #175 shape with geometry: a title-case line, first in the text
    block, repeated at the same y on three pages, with over 120 characters of
    body below. Every check holds, so it strips."""
    from worker.prep.cleanup import normalize_pages

    header = "The Complete Text"
    pages = _bd_units(6, header=header)
    normalized, notes = normalize_pages(pages, title="Unfinished Victory")
    assert any(note[0] == "header-removed" for note in notes), (
        f"top-band header must strip on three pages; notes: {notes}"
    )
    for page in normalized:
        assert header not in page["text"], (
            f"header leaked into page {page['page']}: {page['text']!r}"
        )


def test_geometry_header_non_consecutive_pages_strips():
    """A running header on three pages separated by chapter-opening pages is
    not a consecutive run, but the rule does not ask for adjacency: the pages
    put the line in the same band, so it strips."""
    from worker.prep.cleanup import normalize_pages

    header = "The Complete Text"
    pages = _bd_units(9, header=header, header_pages=(4, 6, 8))
    normalized, notes = normalize_pages(pages, title="Unfinished Victory")
    assert any(note[0] == "header-removed" for note in notes), (
        f"non-consecutive top-band header must strip; notes: {notes}"
    )
    for page in normalized:
        assert header not in page["text"], (
            f"header leaked into page {page['page']}: {page['text']!r}"
        )


def test_geometry_header_after_front_matter_strips():
    """A running header on pages 2-4 after a front-matter page still strips:
    the rule does not judge the punctuation of the page before the run."""
    from worker.prep.cleanup import normalize_pages

    header = "The Complete Text"
    pages = [_geom_unit(1, [_geom_line("Unfinished Victory", 72, 400, 14)])]
    for n in range(2, 7):
        lines = []
        if n in (2, 3, 4):
            lines.append(_geom_line(header, 72, 40, 11))
        lines += [_geom_line(ln, 72, 100 + 18 * i, 11)
                  for i, ln in enumerate(_page_body(n))]
        pages.append(_geom_unit(n, lines))

    normalized, notes = normalize_pages(pages, title="Unfinished Victory")
    assert any(note[0] == "header-removed" for note in notes), (
        f"header after front matter must strip; notes: {notes}"
    )
    for page in normalized:
        assert header not in page["text"], (
            f"header leaked into page {page['page']}: {page['text']!r}"
        )


def test_section_title_opening_one_page_survives():
    """A section title appears once, so it never reaches the two-page repeat
    check; the same text on two pages is what marks a running header."""
    from worker.prep.cleanup import normalize_pages

    section = "The Storm"
    pages = _bd_units(5, header=section, header_pages=(3,), header_y=60)
    normalized, _notes = normalize_pages(pages, title="Unfinished Victory")
    assert section in normalized[2]["text"], (
        f"a section title on one page must survive; page 3: {normalized[2]['text']!r}"
    )


def test_parser_carries_line_geometry(tmp_path):
    """parse_pdf must attach per-line geometry (x, y, size) to each page so
    normalize_pages can decide headers on font size and vertical position
    (COS ask A32). get_text('text') alone cannot distinguish an 8pt top-band
    header from an 11pt body line; get_text('dict') can."""
    import fitz
    from worker.prep.pdf_parser import parse_pdf

    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 40), "The Complete Text", fontsize=8, fontname="helv")
    page.insert_textbox(fitz.Rect(72, 100, 540, 400), _B175_BODY[0], fontsize=11, fontname="helv")
    pdf_bytes = doc.tobytes()
    doc.close()

    result = parse_pdf(pdf_bytes, use_ocr=False)
    p1 = result["pages"][0]
    geom = p1.get("geom")
    assert geom, f"parsed page must carry line geometry; keys: {sorted(p1.keys())}"
    # The header line must be identifiable: small size, near the top
    header_geom = [g for g in geom if g and "The Complete Text" in (g.get("text") or "")]
    assert header_geom, f"header line geometry missing; geom: {geom}"
    assert header_geom[0]["size"] < 10, f"header size should be 8pt; got {header_geom[0]['size']}"
    assert header_geom[0]["y"] < 60, f"header should be near the top; y={header_geom[0]['y']}"
    # Body lines must be at body size
    body_geom = [g for g in geom if g and "campaign" in (g.get("text") or "")]
    assert body_geom, f"body line geometry missing; geom: {geom}"
    assert body_geom[0]["size"] >= 10, f"body size should be 11pt; got {body_geom[0]['size']}"


# --- Issue #175: OCR word-box geometry (COS ask A33) ---
#
# The cert at a6a4ac3: pdf_parser set `geom = _page_line_geom(page) if text
# else None`, so a page whose text came from OCR carried no geometry and took
# the text-shape fallback, which still deleted two real shapes: a body-block
# refrain ("I remember the river") opening pages 6-7 and an in-chapter section
# title ("The Storm") opening pages 7-8.
#
# OCR word boxes do carry position and size, so the fix is one code path:
# ocr_page turns Tesseract's word boxes into the same per-line geometry that
# _page_line_geom builds from an embedded text layer (pixels -> points at
# 72/dpi), parse_pdf attaches it to the page, and normalize_pages decides the
# two-page title-case floor on geometry for scanned and born-digital pages
# alike. The no-geometry fallback refuses thin evidence.


# --- Issue #175: real OCR pages (word-box sizes are not point sizes) ----
#
# On a scanned page the measured "size" is the tallest word box on the line.
# Two lines set in the same 11pt type read ~7.4 (no descender) and ~9.8 (with
# one), so the size check keeps a body-size title or refrain that has no
# descender and strips a body-size header that has one. These fixtures are
# rendered to images and OCR'd for real; nothing here is hand-built geometry.


def _scanned_pages(specs, dpi=300):
    """Render text specs to image-only pages and OCR them through parse_pdf."""
    import fitz

    src = fitz.open()
    for spec in specs:
        page = src.new_page(width=612, height=792)
        for text, x, y, size in spec:
            page.insert_text((x, y), text, fontsize=size, fontname="tiro")
    out = fitz.open()
    for i in range(len(specs)):
        pix = src[i].get_pixmap(dpi=dpi)
        page = out.new_page(width=612, height=792)
        page.insert_image(page.rect, stream=pix.tobytes("png"))
    data = out.tobytes()
    src.close()
    out.close()
    return parse_pdf(data, use_ocr=True)["pages"]


def _ocr_body_specs(count, opening=None, opening_pages=(2, 3), opening_y=72, body_top=90):
    """[(text, x, y, size), ...] per page: an optional opening line plus the
    page's three body lines."""
    specs = []
    for n in range(1, count + 1):
        spec = []
        if opening is not None and n in opening_pages:
            spec.append((opening, 72, opening_y, 11))
        spec += [(ln, 72, body_top + 18 * i, 11) for i, ln in enumerate(_page_body(n))]
        specs.append(spec)
    return specs


def test_ocr_page_returns_line_geometry():
    """ocr_page must return per-line geometry from the OCR word boxes: x/y in
    points (72/dpi), size in points from the word-box height, and the line's
    text, parallel to text.split("\n"). Without it an OCR'd page carries no
    geometry and the header decision falls to the text-shape fallback."""
    import fitz

    from worker.prep.ocr import ocr_page

    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 40), "The Complete Text", fontsize=8, fontname="helv")
    page.insert_text((72, 100), "The campaign opened in the spring of nineteen forty,", fontsize=11,
                     fontname="helv")
    pix = page.get_pixmap(dpi=300)
    doc.close()

    # The same rendering as an image-only page: no text layer to fall back on.
    doc2 = fitz.open()
    p2 = doc2.new_page(width=612, height=792)
    p2.insert_image(p2.rect, stream=pix.tobytes("png"))
    assert not p2.get_text("text").strip(), "fixture page must have no text layer"

    result = ocr_page(p2, dpi=300)
    doc2.close()

    geom = result.get("geom")
    assert geom, f"ocr_page must return per-line geometry; keys: {sorted(result.keys())}"
    text_lines = [ln for ln in result["text"].split("\n")]
    assert len(geom) == len(text_lines), (
        f"geometry must be parallel to the text lines; {len(geom)} geom vs {len(text_lines)} lines"
    )
    for g, line in zip(geom, text_lines):
        assert {"x", "y", "size", "text"} <= set(g), f"geom entry must carry x/y/size/text; got {g}"
        assert g["text"] == line.strip(), f"geom text must be the line's text; {g['text']!r} vs {line!r}"
        # Points, not pixels: a 612pt-wide page at 300dpi renders 2550px wide.
        assert 0 <= g["x"] < 612 and 0 <= g["y"] < 792, f"geom must be in points; got {g}"
        assert 0 < g["size"] < 72, f"size must be a plausible pt height; got {g}"

    header = geom[0]
    body = geom[1]
    assert "Complete Text" in header["text"], f"first line must be the header; geom: {geom}"
    assert header["size"] < body["size"], (
        f"an 8pt header must come out smaller than an 11pt body line; {header['size']} vs {body['size']}"
    )
    assert header["y"] < 90 and body["y"] > 90, (
        f"header must sit in the top band and the body below it; y: {header['y']} / {body['y']}"
    )


def test_parse_pdf_attaches_ocr_geometry(monkeypatch):
    """parse_pdf must attach the OCR result's geometry to the page dict: a
    scanned page has no embedded geometry, so without this the two-page
    title-case floor still falls to the text-shape fallback."""
    from worker.prep import ocr as ocr_mod
    from worker.prep import ocr_cleanup

    ocr_geom = [
        {"x": 72.0, "y": 40.0, "size": 8.0, "text": "The Complete Text"},
        {"x": 72.0, "y": 100.0, "size": 11.0, "text": "Scanned body text for the geometry path."},
    ]

    def fake_ocr_page(page, dpi=300, language="eng"):
        return {
            "text": "The Complete Text\nScanned body text for the geometry path.",
            "confidence": 90.0,
            "words": 8,
            "low_conf_words": 0,
            "geom": ocr_geom,
        }

    monkeypatch.setattr(ocr_mod, "ocr_page", fake_ocr_page)
    monkeypatch.setattr(
        ocr_cleanup,
        "judge_ocr_quality",
        lambda result, settings: {
            "passed": True,
            "confidence": 90.0,
            "dict_share": 1.0,
            "reasons": [],
        },
    )
    doc = parse_pdf(_make_image_only_pdf(), use_ocr=True)
    p1 = doc["pages"][0]
    assert p1.get("geom") == ocr_geom, (
        f"OCR'd page must carry the OCR line geometry; geom={p1.get('geom')!r}"
    )


def test_pages_to_units_carries_geometry():
    """pages_to_units must pass the parser's geometry through (one code path):
    chapter detection reads the same units as the header decision, and a unit
    with geom=None would lose the page's geometry evidence."""
    from worker.prep.pdf_parser import pages_to_units

    geom = [{"x": 72, "y": 40, "size": 8, "text": "The Complete Text"}]
    units = pages_to_units([{"page": 1, "text": "The Complete Text", "images": 0, "geom": geom}])
    assert units[0]["geom"] == geom, f"unit must carry the page geometry; got {units[0]['geom']!r}"


def test_ocr_page_opening_refrain_survives():
    """The refrain sits at the top of the scanned text block on pages 2-3.
    It opens two pages, which is exactly what a refrain does and what a
    running header does not (it persists), so it is narrated."""
    refrain = "I remember the river"
    pages = _scanned_pages(_ocr_body_specs(3, opening=refrain))
    segments = _script_segments(pages)
    assert _segments_with(segments, refrain), (
        f"the scanned refrain was deleted; segments: {[seg['text'] for seg in segments]}"
    )


def test_ocr_page_opening_section_title_survives():
    """The section title sits at the top of the scanned text block on pages
    2-3. A section title opens one or two pages; the running header rule
    needs three, so it is narrated."""
    section = "The Storm"
    pages = _scanned_pages(_ocr_body_specs(3, opening=section))
    segments = _script_segments(pages)
    assert _segments_with(segments, section), (
        f"the scanned section title was deleted; segments: {[seg['text'] for seg in segments]}"
    )


# Verse with no descenders: at 11pt every word box reads ~7.4, so the
# candidate and the body beneath it measure the same and no size comparison
# can tell them apart. This is the round-4 certification fixture.
_VERSE = (
    "the calm moon rose above the hill",
    "a silent wind came off the moor",
    "the dark branch held its shadow still",
    "and the cold air held no word at all",
)


def _verse_specs(count, opening=None, opening_pages=(2, 3)):
    specs = []
    for n in range(1, count + 1):
        spec = []
        if opening is not None and n in opening_pages:
            spec.append((opening, 72, 72, 11))
        spec += [(ln, 72, 90 + 18 * i, 11) for i, ln in enumerate(_VERSE)]
        specs.append(spec)
    return specs


def test_ocr_equal_height_verse_keeps_refrain():
    """The round-4 cert fixture: a real 300-dpi scan whose refrain and body
    are both set in 11pt verse with no descenders, so both word boxes read
    ~7.4. Round 4's size check saw equal sizes, passed, and stripped the
    refrain; the round-5 rule has no size check and the refrain opens two
    pages, so it is narrated."""
    refrain = "I remember the river"
    pages = _scanned_pages(_verse_specs(3, opening=refrain))
    segments = _script_segments(pages)
    assert _segments_with(segments, refrain), (
        f"the equal-height refrain was deleted; segments: {[seg['text'] for seg in segments]}"
    )


def test_ocr_equal_height_verse_keeps_section_title():
    """The same fixture with the section title. 'The Storm' reads ~7.7 and the
    verse ~7.4, which round 4 called 'not smaller' and stripped; round 5 has
    no size check, and two pages is not persistence, so it is narrated."""
    section = "The Storm"
    pages = _scanned_pages(_verse_specs(3, opening=section))
    segments = _script_segments(pages)
    assert _segments_with(segments, section), (
        f"the equal-height section title was deleted; segments: {[seg['text'] for seg in segments]}"
    )


def test_ocr_geometry_top_band_header_strips():
    """A title-case running header that persists over three scanned pages
    still strips: 'The Complete Text' opens pages 2, 3 and 4 at the same y,
    first in the text block, with over 120 characters of body below."""
    from worker.prep.cleanup import normalize_pages

    header = "The Complete Text"
    pages = _scanned_pages(_ocr_body_specs(6, opening=header, opening_pages=(2, 3, 4),
                                           opening_y=40, body_top=100))
    normalized, notes = normalize_pages(pages, title="Unfinished Victory")
    assert any(note[0] == "header-removed" for note in notes), (
        f"three-page OCR header must strip; notes: {notes}"
    )
    for page in normalized:
        assert header not in page["text"], (
            f"header leaked into OCR page {page['page']}: {page['text']!r}"
        )


# --- The predicate's checks, one at a time ------------------------------


def _cand(lines, sizes, ys):
    """One page unit with per-line geometry, parallel lists."""
    return {"text": "".join(ln + "\n" for ln in lines),
            "geom": [{"x": 72, "y": y, "size": s, "text": ln}
                     for ln, s, y in zip(lines, sizes, ys)]}


def test_header_candidate_requires_every_check():
    """The rule strips only when every check holds on every page: three-page
    persistence, first line of the text block, same band, short, no
    sentence-final punctuation, enough body below. One failing check at a
    time, with the rest of the shape unchanged. Measured size is not a check:
    equal box heights must still pass the predicate."""
    from worker.prep.pageparts import _is_header_candidate

    opening = "The Complete Text"
    body = list(_B175_BODY[:3])
    sizes = [11.0, 11.0, 11.0, 11.0]
    ys = [40.0, 100.0, 118.0, 136.0]

    def units(y=(40.0, 40.0, 40.0), first_sizes=sizes):
        return [(i, 0, _cand([opening] + body, first_sizes, [y[i]] + ys[1:])) for i in range(3)]

    assert _is_header_candidate(units(), 12.0, 60, 120, 3), "the shape itself must pass"
    assert not _is_header_candidate(units()[:2], 12.0, 60, 120, 3), "two pages is not persistence"
    assert not _is_header_candidate(units(y=(40.0, 200.0, 60.0)), 12.0, 60, 120, 3), "different bands"
    # measured size is not evidence: equal word boxes are not a veto
    assert _is_header_candidate(units(first_sizes=[7.4, 7.4, 7.4, 7.4]), 12.0, 60, 120, 3), (
        "size is not a check"
    )
    # length
    long_line = "The Complete Text of the Book"
    units_long = [(i, 0, _cand([long_line] + body, sizes, ys)) for i in range(3)]
    assert not _is_header_candidate(units_long, 12.0, 20, 120, 3), "over max chars"
    # sentence-final punctuation
    units_dot = [(i, 0, _cand(["The Complete Text."] + body, sizes, ys)) for i in range(3)]
    assert not _is_header_candidate(units_dot, 12.0, 60, 120, 3), "a thought that closes"
    # body below
    units_thin = [(i, 0, _cand([opening, "and the night fell."], [11.0, 11.0], [40.0, 100.0]))
                  for i in range(3)]
    assert not _is_header_candidate(units_thin, 12.0, 60, 120, 3), "too little body below"
    # unknown is not evidence: no geometry at all
    no_geom = [(i, 0, {"text": opening + "\n" + "\n".join(body) + "\n"}) for i in range(3)]
    assert not _is_header_candidate(no_geom, 12.0, 60, 120, 3), "no geometry, no strip"
    # the line must be the first line of the text block
    not_first_lines = ["Page 1. " + body[0], opening] + body
    not_first = [(i, 1, _cand(not_first_lines, sizes + [11.0], ys + [154.0])) for i in range(3)]
    assert not _is_header_candidate(not_first, 12.0, 60, 120, 3), "not the first line"


def test_line_geom_refuses_index_match_when_geom_has_text():
    """_line_geom must not pair a line with another line's geometry by index
    when the geom entries carry text: after an OCR cleanup changed the line
    count, an index match could give a body line the header's top-band 8pt
    geometry and strip prose."""
    from worker.prep.pageparts import _line_geom

    unit = {
        "text": "The Complete Text\nThe campaign opened in the spring of nineteen forty.\n",
        "geom": [{"x": 72, "y": 40, "size": 8, "text": "The Complete Text"}],
    }
    assert _line_geom(unit, "The Complete Text", 0)["size"] == 8
    assert _line_geom(unit, "The campaign opened in the spring of nineteen forty.", 1) is None, (
        "a line with no geometry match must get None, not the header's geometry"
    )
    # Without text in the geom entries the index fallback still applies
    # (hand-built fixtures, other producers).
    unit_no_text = {"text": "a\nb\n", "geom": [{"x": 72, "y": 40, "size": 8}]}
    assert _line_geom(unit_no_text, "b", 0)["y"] == 40
