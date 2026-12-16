"""PDF parsing: PyMuPDF extraction + OCR fallback + old pipeline's unit-based structure detection.

The new pipeline uses PyMuPDF for text extraction. If a page has no text layer
(scanned PDF), it falls back to Tesseract OCR. The old pipeline's structure
detection works on "units" (pages with layout text and geometry). We convert
PyMuPDF pages into units so the old structure.py, pageparts.py, and treatise.py
can work without modification.
"""

from __future__ import annotations

import json as _json
import logging
import os as _os
import pathlib as _pathlib
import re

import fitz  # PyMuPDF

logger = logging.getLogger(__name__)


# Landscape aspect ratio threshold for detecting 2-up (double-page spread) scans.
# Standard US Letter 2-up (11"x8.5" = 792x612 pt) has ratio 1.294.
_TWO_UP_ASPECT_RATIO = 1.15

# Embedded-text quality thresholds for detecting corrupted scanner OCR layers.
# Clean English prose typically scores >= 0.92 dictionary share and < 0.02 junk tokens.
# Because re-OCR only replaces embedded text when the new OCR scores better,
# triggering at < 0.88 catches degraded scanner layers (0.73-0.87) safely.
_GARBLED_DICT_SHARE_THRESHOLD = 0.88
_GARBLED_JUNK_RATIO_THRESHOLD = 0.05
_GARBLED_SHORT_LINE_RATIO_THRESHOLD = 0.35
_GARBLED_MIN_TOKENS = 15

# Tokens with OCR symbol corruption inside/touching letters (e.g. "$ho", "tha{", "Universil]"),
# digit/letter collisions (e.g. "responsibili4t", "t4t", "wu1"), or mid-word case switches
# (e.g. "CoPYRICHT", "ertetLsion").
_OCR_SYMBOL_CORRUPTION_RE = re.compile(r"[A-Za-z][\[\]{}\\|$~^`_]|[\[\]{}\\|$~^`_][A-Za-z]")
_OCR_DIGIT_LETTER_RE = re.compile(r"(?=\w*\d)(?=\w*[A-Za-z])\w+")
_OCR_MID_CASE_RE = re.compile(r"[a-z][A-Z][a-z]|[A-Z]{2,}[a-z][A-Z]")


def _junk_token_ratio(text: str) -> float:
    """Fraction of whitespace tokens showing clear OCR character corruption."""
    tokens = text.split()
    if not tokens:
        return 0.0
    junk = 0
    for tok in tokens:
        if (
            _OCR_SYMBOL_CORRUPTION_RE.search(tok)
            or _OCR_DIGIT_LETTER_RE.fullmatch(tok.strip(".,;:!?\"'()"))
            or _OCR_MID_CASE_RE.search(tok)
        ):
            junk += 1
    return junk / len(tokens)


def _short_line_ratio(text: str) -> float:
    """Fraction of non-empty lines that are 1-4 chars (vertical margin/gutter OCR fragmentation)."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 10:
        return 0.0
    short = sum(1 for ln in lines if len(ln) <= 4)
    return short / len(lines)


def is_garbled_embedded_text(text: str, language: str = "eng") -> bool:
    """Return True if an embedded PDF text layer looks like severely corrupted OCR.

    Used only on pages that also carry scanned raster images so born-digital
    PDFs with technical jargon or equations are never falsely re-OCR'd.
    """
    tokens = text.split()
    if len(tokens) < _GARBLED_MIN_TOKENS:
        return False

    if _junk_token_ratio(text) >= _GARBLED_JUNK_RATIO_THRESHOLD:
        return True

    if _short_line_ratio(text) >= _GARBLED_SHORT_LINE_RATIO_THRESHOLD:
        return True

    from worker.prep import dicts

    try:
        share = dicts.share(text, language)
    except (FileNotFoundError, ValueError, PermissionError, OSError):
        return False
    return share < _GARBLED_DICT_SHARE_THRESHOLD


def _is_better_text(candidate: str, original: str, language: str = "eng") -> bool:
    """Return True if candidate OCR text is higher quality than original embedded text."""
    if not candidate.strip():
        return False
    from worker.prep import dicts

    try:
        cand_share = dicts.share(candidate, language)
        orig_share = dicts.share(original, language)
        if abs(cand_share - orig_share) >= 0.03:
            return cand_share > orig_share
    except (FileNotFoundError, ValueError, PermissionError, OSError):
        pass
    return _junk_token_ratio(candidate) < _junk_token_ratio(original)


def _is_2up_document(doc, start_idx: int, end_idx: int) -> bool:
    """Return True if the page range is predominantly landscape 2-up spreads."""
    count = end_idx - start_idx
    if count <= 0:
        return False
    landscape = 0
    for idx in range(start_idx, end_idx):
        rect = doc[idx].rect
        if rect.height > 0 and (rect.width / rect.height) >= _TWO_UP_ASPECT_RATIO:
            landscape += 1
    return (landscape / count) >= 0.5


def _page_is_2up_spread(page, is_2up_doc: bool) -> bool:
    """Return True if this individual page should be split into left/right halves."""
    if not is_2up_doc:
        return False
    rect = page.rect
    if rect.height <= 0 or (rect.width / rect.height) < _TWO_UP_ASPECT_RATIO:
        return False
    # Scanned 2-up spread: has an embedded image spanning the landscape page.
    if page.get_images(full=True):
        return True
    # Digital 2-up spread: text blocks on both left and right halves, few crossing center.
    mid = (rect.x0 + rect.x1) / 2.0
    margin = rect.width * 0.04
    left_blocks = 0
    right_blocks = 0
    crossing_blocks = 0
    for b in page.get_text("blocks"):
        if len(b) >= 7 and b[6] == 0 and str(b[4]).strip():
            x0, x1 = b[0], b[2]
            if x1 <= mid + margin:
                left_blocks += 1
            elif x0 >= mid - margin:
                right_blocks += 1
            else:
                crossing_blocks += 1
    return left_blocks >= 1 and right_blocks >= 1 and crossing_blocks <= max(1, (left_blocks + right_blocks) // 4)


def _page_slices(doc, start_idx: int, end_idx: int) -> list[tuple[int, str | None, fitz.Rect | None]]:
    """Build the ordered list of logical page slices (pdf_idx, side, clip_rect)."""
    is_2up_doc = _is_2up_document(doc, start_idx, end_idx)
    slices: list[tuple[int, str | None, fitz.Rect | None]] = []
    for idx in range(start_idx, end_idx):
        page = doc[idx]
        if _page_is_2up_spread(page, is_2up_doc):
            r = page.rect
            mid = (r.x0 + r.x1) / 2.0
            slices.append((idx, "left", fitz.Rect(r.x0, r.y0, mid, r.y1)))
            slices.append((idx, "right", fitz.Rect(mid, r.y0, r.x1, r.y1)))
        else:
            slices.append((idx, None, None))
    return slices


def _page_line_geom(page, clip=None) -> list[dict] | None:
    """Per-line geometry from PyMuPDF's dict extraction (COS ask A32, #175).

    Returns a list parallel to the page's text lines: each entry is
    ``{"x", "y", "size", "text"}`` — the line's left edge, top edge, the
    largest span size on the line, and the line's text — or ``None`` when the
    page has no extractable text layer. ``get_text("text")`` alone discards
    font size and vertical position, which is exactly what separates a running
    header (small, repeated top y-band) from body content (body size, body
    block). Returns ``None`` on any extraction error so callers fall back to
    the text-only path.
    """
    try:
        d = page.get_text("dict", clip=clip) if clip is not None else page.get_text("dict")
    except Exception:  # noqa: BLE001 - geometry is best-effort; never break parsing
        return None
    x_offset = clip.x0 if clip is not None else 0.0
    lines = []
    for block in d.get("blocks", []):
        if block.get("type") != 0:  # 0 = text block
            continue
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            if not spans:
                continue
            text = "".join(s.get("text", "") for s in spans)
            if not text.strip():
                continue
            xs = [s["bbox"][0] - x_offset for s in spans if s.get("bbox")]
            ys = [s["bbox"][1] for s in spans if s.get("bbox")]
            sizes = [s.get("size", 0) for s in spans]
            if not xs or not ys:
                continue
            lines.append({
                "x": min(xs),
                "y": min(ys),
                "size": max(sizes) if sizes else 0,
                "text": text,
            })
    if not lines:
        return None
    lines.sort(key=lambda ln: (ln["y"], ln["x"]))
    return lines


def parse_pdf(data: bytes, use_ocr: bool = True, ocr_dpi: int = 300, progress_callback=None, llm_client=None, language: str = "eng", ocr_settings=None, checkpoint_dir: str | None = None, start_page: int | None = None, end_page: int | None = None) -> dict:
    """Parse PDF bytes into a structured document representation.

    Args:
        data: PDF file bytes.
        use_ocr: If True, use Tesseract OCR for pages with no text layer.
        ocr_dpi: Resolution for OCR rendering.
        progress_callback: Optional callable(page_num, total_pages) for progress updates.
        llm_client: Optional LLM client for cleaning up low-quality OCR pages.
        language: Language code for OCR and dictionary checking.
        ocr_settings: Optional OcrQualitySettings from config.
        checkpoint_dir: Optional directory for per-page OCR checkpoints. If set,
            completed pages are saved as page-{N}.json and skipped on restart.
        start_page: Optional 1-based start page (inclusive). Defaults to 1.
        end_page: Optional 1-based end page (inclusive). Defaults to last page.
    """
    from worker.prep.ocr_cleanup import OcrQualitySettings

    if ocr_settings is None:
        ocr_settings = OcrQualitySettings()
    # The gate's dictionary language must follow the job's actual OCR
    # language, not just the static config default (#48).
    ocr_settings.language = language

    doc = fitz.open(stream=data, filetype="pdf")
    pages = []
    ocr_count = 0
    llm_cleanup_count = 0
    total_pages = len(doc)

    # Apply page range (1-based, inclusive)
    start_idx = (start_page or 1) - 1
    end_idx = end_page if end_page else total_pages
    start_idx = max(0, min(start_idx, total_pages))
    end_idx = max(start_idx + 1, min(end_idx, total_pages))
    page_count = end_idx - start_idx
    if page_count != total_pages:
        logger.info("Processing page range %d-%d of %d", start_idx + 1, end_idx, total_pages)

    # Load existing checkpoints
    checkpoints: dict[int, dict] = {}
    if checkpoint_dir:
        cp_path = _pathlib.Path(checkpoint_dir)
        cp_path.mkdir(parents=True, exist_ok=True)
        for f in cp_path.glob("page-*.json"):
            try:
                page_num = int(f.stem.split("-")[1])
                with open(f) as fh:
                    checkpoints[page_num] = _json.load(fh)
            except (ValueError, _json.JSONDecodeError, OSError):
                continue
        if checkpoints:
            logger.info("Loaded %d page checkpoints from %s", len(checkpoints), checkpoint_dir)

    def save_checkpoint(page_num: int, page_data: dict) -> None:
        if checkpoint_dir:
            cp_path = _pathlib.Path(checkpoint_dir)
            cp_file = cp_path / f"page-{page_num}.json"
            tmp_file = cp_file.with_suffix(".tmp")
            tmp_file.write_text(_json.dumps(page_data))
            tmp_file.rename(cp_file)

    slices = _page_slices(doc, start_idx, end_idx)
    logical_count = len(slices)
    has_spreads = any(side is not None for _, side, _ in slices)
    if has_spreads:
        logger.info(
            "Detected 2-up spread PDF: splitting %d PDF pages into %d logical pages",
            page_count,
            logical_count,
        )

    for logical_idx, (pdf_idx, side, clip) in enumerate(slices):
        checkpoint_key = logical_idx if has_spreads else pdf_idx
        logical_page_num = (logical_idx + 1) if has_spreads else (pdf_idx + 1)

        # Check if this page has a valid checkpoint
        if checkpoint_key in checkpoints:
            page_data = checkpoints[checkpoint_key]
            pages.append(page_data)
            # A resumed job must still report that OCR ran: the counter is
            # rebuilt from the checkpointed page records (#126 ocr_used).
            if page_data.get("ocr_quality"):
                ocr_count += 1
            logger.debug("Page %d loaded from checkpoint", logical_page_num)
            if progress_callback:
                progress_callback(logical_idx + 1, logical_count)
            continue

        page = doc[pdf_idx]
        text = (page.get_text("text", clip=clip) if clip is not None else page.get_text("text")).strip()
        # COS ask A32 (#175): carry per-line geometry so normalize_pages can
        # decide headers on font size and vertical position. get_text("text")
        # alone throws both away; get_text("dict") gives spans with bbox+size.
        geom = _page_line_geom(page, clip=clip) if text else None
        images = page.get_images(full=True)
        ocr_quality = None
        ocr_result = None
        cleanup_record = None

        # Detect scanned PDFs with a severely corrupted embedded OCR layer
        # (e.g. old Canon scanner text layers) so we re-OCR from the image
        # instead of blindly shipping gibberish.
        garbled_embedded = bool(
            text and images and use_ocr and is_garbled_embedded_text(text, language)
        )
        if garbled_embedded:
            logger.info(
                "Page %d%s embedded text appears garbled (junk=%.2f); attempting re-OCR",
                pdf_idx + 1,
                f" ({side})" if side else "",
                _junk_token_ratio(text),
            )

        # If no text layer (or garbled scanner text layer) and OCR is enabled, try OCR
        if (not text or garbled_embedded) and use_ocr:
            from worker.prep import ocr
            from worker.prep import ocr_cleanup

            candidate = ocr.ocr_page(page, dpi=ocr_dpi, language=language, clip=clip)
            cand_text = candidate["text"]
            use_candidate = bool(cand_text) and (
                not garbled_embedded or _is_better_text(cand_text, text, language)
            )
            if use_candidate:
                ocr_result = candidate
                text = cand_text
                # COS ask A33 (#175): an OCR'd page carries no embedded text
                # layer, so _page_line_geom has nothing to read. Its word boxes
                # DO have position and size; ocr_page turns them into the same
                # per-line geometry shape, so the header decision gets one
                # code path for scanned and born-digital pages alike.
                geom = ocr_result.get("geom")

                ocr_count += 1
                ocr_quality = ocr_cleanup.judge_ocr_quality(ocr_result, ocr_settings)

                # If quality is poor and we have an LLM client, try cleanup
                if not ocr_quality["passed"] and llm_client and ocr_settings.llm_cleanup_enabled:
                    logger.info(
                        "Page %d OCR quality poor (%s), attempting LLM cleanup",
                        logical_page_num,
                        ", ".join(ocr_quality["reasons"]),
                    )
                    import asyncio

                    try:
                        cleaned = asyncio.run(
                            ocr_cleanup.cleanup_page_with_llm(
                                llm_client, logical_page_num, text, ocr_quality, ocr_settings
                            )
                        )
                        # Verify-and-revert (#65): accept only defect-attributed
                        # repairs; every other change returns to the OCR text.
                        cleaned, cleanup_record = ocr_cleanup.verify_cleanup(
                            logical_page_num, text, cleaned, ocr_settings
                        )
                        if cleanup_record.get("kept"):
                            logger.info(
                                "Page %d cleanup verified: %d kept, %d reverted%s",
                                logical_page_num,
                                len(cleanup_record["kept"]),
                                len(cleanup_record["reverted"]),
                                " (structural revert)" if cleanup_record.get("structural_revert") else "",
                            )
                        if cleaned != text:
                            text = cleaned
                            llm_cleanup_count += 1
                            logger.info("Page %d LLM cleanup applied", logical_page_num)
                    except Exception as e:
                        logger.warning("Page %d LLM cleanup failed: %s", logical_page_num, e)

                logger.info(
                    "OCR used for page %d: %d chars, conf=%.1f, dict_share=%.2f%s",
                    logical_page_num,
                    len(text),
                    ocr_quality["confidence"],
                    ocr_quality["dict_share"],
                    " (LLM cleaned)" if llm_cleanup_count > 0 else "",
                )
            elif garbled_embedded:
                logger.warning(
                    "Re-OCR for garbled page %d%s did not improve on embedded text; keeping embedded text",
                    pdf_idx + 1,
                    f" ({side})" if side else "",
                )

        page_data = {
            "page": logical_page_num,
            "text": text,
            "images": len(images),
            "ocr_quality": ocr_quality,
            "cleanup": cleanup_record,
            "low_conf_words": (ocr_result or {}).get("low_conf_words", 0),
            # COS ask A32 (#175): per-line geometry for header decisions.
            "geom": geom,
        }
        if side is not None:
            page_data["source_pdf_page"] = pdf_idx + 1
            page_data["spread_side"] = side
        pages.append(page_data)

        # Save checkpoint for this page
        save_checkpoint(checkpoint_key, page_data)

        # Report progress every page (callback decides whether to actually report)
        if progress_callback:
            progress_callback(logical_idx + 1, logical_count)

    metadata = doc.metadata or {}
    doc.close()

    if ocr_count > 0:
        logger.info("OCR used for %d of %d pages (%d LLM cleaned)", ocr_count, len(pages), llm_cleanup_count)

    # Deterministic fragment-completion repairs (#70) and joined-word
    # repairs (#72): consume the non-dictionary declarations as repair
    # input, now that every page is parsed and the full book corpus is
    # available for the witness check.
    from worker.prep import ocr_cleanup

    fragment_repairs = ocr_cleanup.repair_fragment_completions(pages, language)
    joined_repairs = ocr_cleanup.repair_joined_words(pages, language)
    if fragment_repairs or joined_repairs:
        logger.info(
            "Deterministic repairs: %d fragment completions, %d joined words",
            len(fragment_repairs),
            len(joined_repairs),
        )

    return {
        "format": "pdf",
        "pages": pages,
        "total_pages": len(pages),
        # Pages whose text came from OCR rather than an embedded text layer.
        # Drives the package contract's validation.ocr_used flag (#126).
        "ocr_count": ocr_count,
        "metadata": {
            "title": metadata.get("title") or "",
            "author": metadata.get("author") or "",
            "subject": metadata.get("subject") or "",
            "creator": metadata.get("creator") or "",
        },
    }


def pages_to_units(pages: list[dict]) -> list[dict]:
    """Convert PyMuPDF pages into the old pipeline's unit format.

    Each unit is a dict with:
      - pdf_page: 1-based page number
      - half: None (we don't split landscape pages yet)
      - text: the page text (layout preserved by PyMuPDF)
      - geom: the page's per-line geometry when the parser has it (embedded
        text layer or OCR word boxes), else None
      - normalized: {}

    The old structure.py and pageparts.py work with units. They use
    unit["text"].split("\\n") for line-based analysis and unit["geom"]
    for line positions (optional — they handle None).
    """
    units = []
    for p in pages:
        units.append({
            "pdf_page": p["page"],
            "half": p.get("spread_side"),
            "text": p["text"],
            "geom": p.get("geom"),
            "normalized": {},
        })
    return units


def classify_page(page: dict) -> tuple[str, str]:
    """Classify a single page. Returns (action, reason).

    Thin wrapper over page_types.classify_text_page — the canonical
    classifier shared with the EPUB path (issue #42).
    """
    from worker.prep.page_types import classify_text_page

    return classify_text_page(page["text"], page.get("images", 0))


def detect_chapters(pages: list[dict], fm_sections: dict[int, str] | None = None) -> list[dict]:
    """Detect chapter boundaries using the old pipeline's structure detection.

    Pages classified as a printed table of contents are excluded from the
    scan: their 'CHAPTER N' entry lines would otherwise be read as real
    chapter headings (Unfinished Victory p.4 yields a bogus 'Chapter 1'
    from its CONTENTS page).

    Falls back to the naive regex if the old pipeline's detection fails
    (e.g., no units available).

    fm_sections: precomputed frontmatter classification (from
    frontmatter.classify_frontmatter); computed here when omitted. Pass
    it in when the caller already ran classify_frontmatter for the page
    ledger, so the job computes it once (issue #42).
    """
    from worker.prep import frontmatter as fm
    from worker.prep import structure

    fm_map = fm_sections if fm_sections is not None else fm.classify_frontmatter(pages)
    toc_pages = [p for p in pages if fm_map.get(p["page"]) == "frontmatter-toc"]
    if not toc_pages:
        # Fallback: detect printed TOC pages in the opening frontmatter window by
        # dot-leader density even when the heading ('Contents') had OCR noise (#39).
        fm_limit = min(20, max(5, len(pages) // 5))
        toc_pages = [
            p for p in pages[:fm_limit]
            if sum(1 for ln in (p.get("text") or "").split("\n") if structure.TOC_ENTRY_RE.match(ln)) >= 3
        ]
    toc_page_nums = {p["page"] for p in toc_pages}
    scan_pages = [p for p in pages if p["page"] not in toc_page_nums]
    toc_entries = structure.parse_toc_entries(toc_pages) if toc_pages else []

    units = pages_to_units(scan_pages)
    try:
        heads = structure.find_headings(units, toc_entries=toc_entries)
        if heads:
            chapters = []
            for k, h in enumerate(heads):
                if k + 1 < len(heads):
                    nh = heads[k + 1]
                    last_unit = max(h["unit"], nh["unit"] - 1)
                else:
                    last_unit = len(units) - 1
                title = h.get("title") or f"Chapter {h['number']}"
                if h.get("label"):
                    # An unnumbered section (Introduction, Part I, ...) keeps
                    # its printed name as the section id.
                    slug = re.sub(r"[^a-z0-9]+", "-", h["label"].lower()).strip("-")
                    section = f"section-{slug}"
                else:
                    section = f"chapter-{h['number']}"
                ch = {
                    "number": h["number"],
                    "title": title,
                    "section": section,
                    "start_page": units[h["unit"]]["pdf_page"],
                    "end_page": units[last_unit]["pdf_page"],
                    "pages": [units[i]["pdf_page"] for i in range(h["unit"], last_unit + 1)],
                    # Exact heading lines on the opening page. The spoken
                    # header is added by the script, so these lines must be
                    # removed from the shipped text (#218 reopened).
                    "heading_page": units[h["unit"]]["pdf_page"],
                    "heading_line": h.get("line", -1),
                    "heading_end_line": h.get("title_end", 0),
                }
                if h.get("label"):
                    ch["label"] = h["label"]
                if h.get("synthetic"):
                    ch["synthetic"] = True
                chapters.append(ch)
            if chapters:
                return chapters
    except Exception:
        pass

    # Fallback: naive regex detection (TOC pages excluded here too)
    return _detect_chapters_naive(scan_pages)


def _detect_chapters_naive(pages: list[dict]) -> list[dict]:
    """Naive chapter detection (original implementation)."""
    from worker.prep.page_types import NUMBERED_HEADING_LINE_RE

    chapters = []
    current_chapter = None
    chapter_re = NUMBERED_HEADING_LINE_RE

    for page in pages:
        text = page["text"].strip()
        first_line = text.split("\n")[0].strip() if text else ""
        match = chapter_re.match(first_line)
        if match:
            if current_chapter:
                chapters.append(current_chapter)
            title = match.group(3).strip() or f"Chapter {match.group(2)}"
            current_chapter = {
                "number": len(chapters) + 1,
                "title": title,
                "section": f"chapter-{len(chapters) + 1}",
                "start_page": page["page"],
                "end_page": page["page"],
                "pages": [page["page"]],
            }
        elif current_chapter:
            current_chapter["end_page"] = page["page"]
            current_chapter["pages"].append(page["page"])

    if current_chapter:
        chapters.append(current_chapter)

    if not chapters:
        chapters = [
            {
                "number": 1,
                "title": "Main Content",
                "section": "chapter-1",
                "start_page": pages[0]["page"] if pages else 1,
                "end_page": pages[-1]["page"] if pages else 1,
                "pages": [p["page"] for p in pages],
            }
        ]

    return chapters
