"""Issue #218 reopened RED tests: the shipped EPUB itself must be clean."""

from __future__ import annotations

import io
import re
import zipfile

import pytest
from PIL import Image, ImageStat

from worker.prep import cover as cover_mod
from worker.prep import epub_builder


def _dark_cover() -> bytes:
    """A scanned-looking cover with crushed dark panels and no readable text."""
    img = Image.new("RGB", (600, 900), (0, 0, 0))
    for y in range(120, 620):
        for x in range(40, 560):
            img.putpixel((x, y), (18, 18, 22))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_get_cover_wiring_outputs_a_legible_cover_band(monkeypatch):
    """get_cover (not just enhance_cover_legibility) must ship readable text."""
    monkeypatch.setattr(cover_mod, "extract_cover_from_pdf", lambda data: _dark_cover())
    result_bytes, source = cover_mod.get_cover(
        b"pdf bytes", "pdf", "Preserving Food", "The Gardeners & Farmers", http=None
    )
    assert source == "extracted"

    image = Image.open(io.BytesIO(result_bytes)).convert("L")
    band = image.crop((0, int(image.height * 0.74), image.width, image.height))
    histogram = band.histogram()
    bright = sum(histogram[220:])
    dark = sum(histogram[:61])
    assert bright > 400, f"cover band has no legible light text ({bright} bright pixels)"
    assert dark > band.width * band.height * 0.3, "cover band has no dark backing for the text"
    assert ImageStat.Stat(band).stddev[0] > 30


def test_epub_identifier_is_a_real_uuid():
    pages = [{"page": 1, "text": "Body text long enough to narrate here.", "paragraphs": ["Body text long enough to narrate here."]}]
    chapters = [{"number": 1, "title": "Chapter", "section": "chapter-1",
                 "start_page": 1, "end_page": 1, "pages": [1]}]
    epub = epub_builder.build_epub("A Title", "An Author", "en", pages, chapters)
    with zipfile.ZipFile(io.BytesIO(epub)) as zf:
        opf = zf.read("OEBPS/content.opf").decode()
    match = re.search(r"<dc:identifier[^>]*>([^<]+)</dc:identifier>", opf)
    assert match is not None
    identifier = match.group(1)
    uuid = identifier.removeprefix("urn:uuid:")
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", uuid), identifier
