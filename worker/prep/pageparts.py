"""Recognize the non-text parts of a page: running header, page number, figure caption."""
import re
from difflib import SequenceMatcher

CAPTION_RE = re.compile(r"^\s*(LEFT|RIGHT|ABOVE|BELOW|OPPOSITE|FACING)\s*:\s*([A-Z][A-Z .,'\-]+?)\s*$")
_NUM_LEAD = re.compile(r"^\s*(\d{1,3})\s+(\S.*)$")
_NUM_TRAIL = re.compile(r"^(.*\S)\s+(\d{1,3})\s*$")
_NUM_ONLY = re.compile(r"^\s*(\d{1,3})\s*$")
# A lone lower-case roman page number (front matter: 'vii', 'viii'). Only well-formed numerals up to 399.
_ROMAN_ONLY = re.compile(r"^\s*((?=[ivxlc])c{0,3}(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3}))\s*$")
# Roman numerals in headers (upper case, 1-399): XI, XII, XIII, etc.
_ROMAN_NUM = r"(?=[IVXLC])(?:C{0,3}(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3}))"
_ROMAN_LEAD = re.compile(r"^\s*(" + _ROMAN_NUM + r")\s+(\S.*)$", re.IGNORECASE)
_ROMAN_TRAIL = re.compile(r"^(.*\S)\s+(" + _ROMAN_NUM + r")\s*$", re.IGNORECASE)
_ROMAN_ONLY_LINE = re.compile(r"^\s*(" + _ROMAN_NUM + r")\s*$", re.IGNORECASE)
# A line of ornaments only ('*       *       *'): a scene break, not text and not part of a running header.
ORNAMENT_RE = re.compile(r"^\s*(?:[*\u2022\u00b7\u2042~]\s*){3,}$")


def norm(text):
    return re.sub(r"[^a-z]", "", text.lower())


def similar(a, b):
    return SequenceMatcher(None, norm(a), norm(b)).ratio()


def _mostly_upper(text):
    letters = [c for c in text if c.isalpha()]
    return (not letters) or sum(c.isupper() for c in letters) / len(letters) > 0.7


def header_zone(lines, title, extra_titles=(), similarity_threshold=0.9):
    """The running header at the top of a unit.
    Returns (first_line, last_line_exclusive, page_number or None) or None.
    The header starts at the first non-empty line and runs over the following lines while they are
    upper case (at most 3 lines in all), whether or not a blank line separates it from the text.
    A line with no letter or digit (an ornament line, '* * *') never belongs to it.
    It is a header if it carries a page number next to uppercase text, or reads as the book title or as
    the chapter title (extra_titles: the right-hand page repeats the chapter title, and its page number
    may be misread by the scan as a letter, so no number is found)."""
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines):
        return None
    j = i + 1
    while j < len(lines) and lines[j].strip() and j - i < 3 and _mostly_upper(lines[j]) and re.search(r"[A-Za-z0-9]", lines[j]):
        j += 1
    zone = lines[i:j]
    number, rest = None, []
    for ln in zone:
        m = _NUM_LEAD.match(ln) or None
        if m and number is None:
            number, rest = int(m.group(1)), rest + [m.group(2)]
            continue
        m = _NUM_TRAIL.match(ln)
        if m and number is None:
            number, rest = int(m.group(2)), rest + [m.group(1)]
            continue
        m = _NUM_ONLY.match(ln)
        if m and number is None:
            number = int(m.group(1))
            continue
        # Roman numeral page numbers (front matter headers: 'XI UNFINISHED VICTORY', 'HISTORIAN'S TESTAMENT XI')
        m = _ROMAN_LEAD.match(ln)
        if m and number is None:
            number, rest = m.group(1).upper(), rest + [m.group(2)]
            continue
        m = _ROMAN_TRAIL.match(ln)
        if m and number is None:
            number, rest = m.group(2).upper(), rest + [m.group(1)]
            continue
        m = _ROMAN_ONLY_LINE.match(ln)
        if m and number is None:
            number = m.group(1).upper()
            continue
        rest.append(ln)
    text = " ".join(rest)
    if number is not None and _mostly_upper(text) and len(zone) <= 3:
        return i, j, number
    for t in (title,) + tuple(extra_titles):
        if t and similar(text, t) >= similarity_threshold:
            return i, j, None
    if j > i + 1:                          # the header line alone, followed by an upper-case line of the text (a subheading)
        for t in (title,) + tuple(extra_titles):
            if t and similar(lines[i], t) >= similarity_threshold:
                return i, i + 1, None
    return None


def _body_size(unit):
    """The page's body text size, or None when the unit carries no usable
    geometry (COS ask A32, #175).

    A running header is set SMALLER than the body text -- that is what makes it
    a header. So the body size is the largest line size on the page: a chapter
    title set larger than the body would over-report the body size, which only
    makes the header test more conservative (a line must be clearly below the
    largest size to count as a header). Ties go to the larger size."""
    geom = unit.get("geom")
    if not geom:
        return None
    sizes = [g["size"] for g in geom if g and g.get("size")]
    if not sizes:
        return None
    return max(sizes)


def _line_geom(unit, line_text, line_index=0):
    """The geometry entry of one line of a unit, or None.

    Matching order: the geom list is not positionally parallel to
    text.split('\\n') (the parser sorts it by y), so first try to match on
    text content. Only when the geom entries carry no text at all (hand-built
    fixtures, other producers) fall back to the line's index in the geom list:
    an index match against entries that DO carry text could pair a body line
    with a header's geometry after an OCR cleanup changed the line count, and
    that would strip prose.
    """
    geom = unit.get("geom")
    if not geom:
        return None
    want = norm(line_text)
    for g in geom:
        if g and norm(g.get("text", "")) == want:
            return g
    if any(g and (g.get("text") or "").strip() for g in geom):
        return None
    if 0 <= line_index < len(geom):
        return geom[line_index]
    return None


def running_lines(units, min_units=3, max_words=12, title_case_min_units=None,
                  header_top_band_pt=90.0, header_body_size_ratio=0.9):
    """Lines that open at least `min_units` pages: running headers that are neither upper case nor numbered
    (for example the full book title in mixed case, which may differ from the title the book is filed under).
    Only the first non-empty line of each unit counts, and only if it is short. Returned as texts for header_zone.
    Leading and trailing roman numerals are stripped before comparison so that 'XI UNFINISHED VICTORY' and
    'XII UNFINISHED VICTORY' (and 'HISTORIAN'S TESTAMENT XI' / 'XII') are recognized as the same running header.

    title_case_min_units: an optional lower floor for header-shaped lines -- short lines without terminal
    sentence punctuation. Issue #175: a title-case running header on fewer than `min_units` pages (a 20-page
    excerpt where the header opens only 2 pages) escaped both header_zone() and this repeat rule and was
    narrated as body text. The floor alone is not enough evidence: a two-page verse refrain or an in-chapter
    section title also opens two pages, and in plain text the two are identical (COS ask A32). So the floor is
    decided on the page geometry the parser carries (unit['geom']). When the units that open the line carry
    geometry, the line opens a header only when, on every one of them, the line sits in the top band of the
    page (header_top_band_pt from the page top) at a size clearly below the page's body text (smaller than
    header_body_size_ratio x the largest line size on the page). This is independent of run adjacency and of
    the punctuation of the page before the run, so a real header is still caught when it skips a
    chapter-opening page or follows a front-matter page, while a refrain or section title sitting in the body
    block at body size is kept. Units without geometry (the pdftotext path, plain page dicts, page records
    written before the parser carried it) fall back to the text-shape evidence in
    _text_only_header_evidence: a consecutive run at the same line position, the unit before the run ending
    at a sentence boundary, a line that does not close a thought, materially shorter than the typeset body
    lines beneath it, and substantial body text below. Any missing sign means the line is narrated."""
    seen = {}
    for idx, u in enumerate(units):
        lines = u["text"].split("\n")
        for pos, ln in enumerate(lines):
            if ln.strip():
                # Strip leading and trailing roman numerals for comparison key
                key_text = re.sub(r"^\s*" + _ROMAN_NUM + r"\s+", "", ln, flags=re.IGNORECASE)
                key_text = re.sub(r"\s+" + _ROMAN_NUM + r"\s*$", "", key_text, flags=re.IGNORECASE)
                k = norm(key_text)
                if len(k) >= 4 and len(ln.split()) <= max_words:
                    entry = seen.setdefault(k, [0, ln.strip(), []])
                    entry[0] += 1
                    entry[2].append((idx, pos, u))
                break

    out = []
    for n, t, openings in seen.values():
        if n >= min_units:
            out.append(t)
            continue
        if title_case_min_units is None or n < title_case_min_units:
            continue
        # Geometry evidence (COS ask A32): when every unit that opens the line
        # carries geometry, the decision is made on the page geometry alone --
        # a line is a header when it sits in the top band of the page at a size
        # clearly below the body text. This is independent of run adjacency and
        # of the punctuation of the page before the run, so a real running
        # header is still caught when it skips a chapter-opening page (D2) or
        # follows a front-matter page (D3), while a refrain or section title
        # sitting in the body block at body size is kept (GATE-A/GATE-B).
        if all(u.get("geom") for _idx, _pos, u in openings):
            geometric = True
            for idx, pos, u in openings:
                line = u["text"].split("\n")[pos]
                g = _line_geom(u, line, pos)
                body = _body_size(u)
                if not g or not g.get("size") or not body or g["size"] >= body * header_body_size_ratio:
                    geometric = False
                    break
                if g["y"] > header_top_band_pt:
                    geometric = False
                    break
            if geometric:
                out.append(t)
            continue
        # Text-shape fallback (pdftotext path, plain page dicts, page records
        # written before the parser carried geometry): without geometry the
        # evidence is thin -- in plain text a running header, a verse refrain
        # and an in-chapter section title can read identically (COS ask A33,
        # #175) -- so strip only when every independent sign agrees. When in
        # doubt, narrate it: a stray header is recoverable, deleted prose is
        # not.
        if _text_only_header_evidence(units, openings):
            out.append(t)
    return tuple(out)


# A typeset body line is a line of a printed page (roughly 60-100
# characters). A much longer "line" is a synthetic or merged line, not a
# typeset one, and cannot be compared with a header typographically.
_MAX_TYPESET_LINE_CHARS = 120
# "Materially shorter": a running header is set well below body measure --
# at most 70% of the shortest typeset body line beneath it.
_HEADER_MAX_BODY_LINE_RATIO = 0.7
# "Substantial text below": at least a short sentence's worth of body text,
# so the line is not a page's only content.
_MIN_BODY_TEXT_BELOW_CHARS = 20


def _text_only_header_evidence(units, openings):
    """Does the plain text alone justify stripping the repeated opening line
    as a running header (COS ask A33, #175)?

    True only when all of these hold; any missing sign means ``narrate``:

    1. the line repeats verbatim at the same position (same line index) on
       every page of the run — a header occupies the same place on the page;
    2. the run is consecutive pages;
    3. the page before the run ends at a sentence boundary, i.e. the line
       interrupts the body rather than continuing a thought;
    4. the line does not close a thought itself (no terminal ``. ! ?``) and
       does not trail off (no ``, ; :`` or dash) — those are prose endings,
       not headers;
    5. it is materially shorter than the typeset body lines beneath it on
       every page of the run;
    6. that body text is substantial (a header sits above a body block).
    """
    positions = {pos for _idx, pos, _u in openings}
    if len(positions) != 1:
        return False
    pos = positions.pop()
    raw_texts = {u["text"].split("\n")[pos].strip() for _idx, _pos, u in openings}
    if len(raw_texts) != 1:
        return False
    line = raw_texts.pop()
    if not line or line.rstrip().endswith((".", "!", "?", ",", ";", ":", "\u2014", "\u2013")):
        return False

    idxs = [idx for idx, _pos, _u in openings]
    if idxs != list(range(idxs[0], idxs[0] + len(idxs))):
        return False
    if idxs[0] > 0:
        prev_last = ""
        for ln in reversed(units[idxs[0] - 1]["text"].split("\n")):
            if ln.strip():
                prev_last = ln.strip()
                break
        if prev_last and not prev_last.endswith((".", "!", "?")):
            return False

    for _idx, page_pos, unit in openings:
        below = [ln.strip() for ln in unit["text"].split("\n")[page_pos + 1:] if ln.strip()]
        if sum(len(ln) for ln in below) < _MIN_BODY_TEXT_BELOW_CHARS:
            return False
        typeset = [ln for ln in below if len(ln) <= _MAX_TYPESET_LINE_CHARS]
        if not typeset:
            return False
        if len(line) > _HEADER_MAX_BODY_LINE_RATIO * min(len(ln) for ln in typeset):
            return False
    return True


def footer_number(lines):
    """A lone page number as the last non-empty line. Returns (line_index, number) or None."""
    k = len(lines) - 1
    while k >= 0 and not lines[k].strip():
        k -= 1
    if k >= 0 and _NUM_ONLY.match(lines[k]):
        return k, int(lines[k])
    return None


def footer_roman(lines):
    """A lone lower-case roman page number ('vii') as the last non-empty line. Returns (line_index, numeral) or None."""
    k = len(lines) - 1
    while k >= 0 and not lines[k].strip():
        k -= 1
    if k >= 0:
        m = _ROMAN_ONLY.match(lines[k])
        if m:
            return k, m.group(1)
    return None
