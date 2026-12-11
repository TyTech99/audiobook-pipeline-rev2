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


# Defaults for the title-case floor (issue #175, round 4). Neither the plain
# text nor the page geometry can separate a running header from a verse
# refrain or a section title on its own: on a scanned page an OCR "size" is
# the tallest word box, so the same 11pt line measures 7.4 or 9.8 depending
# only on whether it contains a descender, and without geometry the shapes
# are identical. So the default strips only a narrow, well-attested class and
# narrates everything else: a running header that escapes is cosmetic,
# deleted prose is not.
_HEADER_MAX_CHARS = 60
_HEADER_MIN_BODY_CHARS = 120
# The candidate must measure at least this fraction of the body's size. Below
# it the line is a smaller line -- a header set smaller than the body, a
# caption, or the descender-less OCR artifact -- and is narrated.
_HEADER_SIZE_FLOOR_RATIO = 0.9
# Two pages put a line in the same vertical band when their y differ by at
# most this much (OCR positions vary by ~3pt; one line of type is ~11-13pt).
_HEADER_BAND_TOLERANCE_PT = 12.0
# End marks that say a line is prose: a thought that closes or trails off.
_SENTENCE_FINAL = (".", "!", "?", ",", ";", ":", "\u2014", "\u2013", "\u2026")
_TRAILING_CLOSERS = "\"'\u201d\u2019)]}\u00bb"


def running_lines(units, min_units=3, max_words=12, title_case_min_units=None,
                  header_band_tolerance_pt=_HEADER_BAND_TOLERANCE_PT,
                  header_body_size_ratio=_HEADER_SIZE_FLOOR_RATIO,
                  header_max_chars=_HEADER_MAX_CHARS,
                  header_min_body_chars=_HEADER_MIN_BODY_CHARS):
    """Lines that open `min_units` or more pages: running headers that are neither upper case nor numbered
    (for example the full book title in mixed case, which may differ from the title the book is filed under).
    Only the first non-empty line of each unit counts, and only if it is short. Returned as texts for header_zone.
    Leading and trailing roman numerals are stripped before comparison so that 'XI UNFINISHED VICTORY' and
    'XII UNFINISHED VICTORY' (and 'HISTORIAN'S TESTAMENT XI' / 'XII') are recognized as the same running header.

    title_case_min_units: an optional lower floor for header-shaped lines -- short lines without terminal
    sentence punctuation. Issue #175: a title-case running header on fewer than `min_units` pages (a 20-page
    excerpt where the header opens only 2 pages) escaped both header_zone() and the repeat rule and was
    narrated as body text. A refrain or a section title also opens two pages, so the floor is not evidence by
    itself; every check of _is_header_candidate must hold too, and a check that cannot be evaluated (no
    geometry, no page position, no box height) keeps the line. Unknown is not evidence."""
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
        if _is_header_candidate(openings, header_band_tolerance_pt,
                                header_body_size_ratio, header_max_chars,
                                header_min_body_chars):
            out.append(t)
    return tuple(out)


def _closes_thought(line):
    """True when a line ends like prose (a sentence or a trailing clause)."""
    s = line.rstrip().rstrip(_TRAILING_CLOSERS).rstrip()
    return s.endswith(_SENTENCE_FINAL)


def _opening_geometry(unit, line, pos):
    """(entry, body_size) for one opening line, or (None, None).

    body_size is the median of the measured sizes of the lines below the
    candidate on that page -- the body around it, not the page's largest
    line, so one display heading cannot widen the comparison.
    """
    geom = unit.get("geom")
    if not geom:
        return None, None
    entry = _line_geom(unit, line, pos)
    if not entry or not entry.get("size") or entry.get("y") is None:
        return None, None
    k = next((i for i, g in enumerate(geom) if g is entry), None)
    if k is None:
        return entry, None
    sizes = sorted(g["size"] for g in geom[k + 1:] if g and g.get("size"))
    if not sizes:
        return entry, None
    return entry, sizes[len(sizes) // 2]


def _is_header_candidate(openings, band_tolerance_pt, body_size_ratio,
                         max_chars, min_body_chars):
    """Does this run of repeated opening lines satisfy every default check?

    True only when every one of these holds on every page of the run:

    1. the line is the first line of the page's text block;
    2. the identical normalised text opens at least two pages;
    3. those pages put the line in the same vertical band;
    4. the line is at most ``max_chars`` characters;
    5. it carries no sentence-final punctuation;
    6. at least ``min_body_chars`` characters of body follow it on the page;
    7. its measured size is not smaller than the body text around it.

    A check that cannot be evaluated -- no geometry, no page position, no box
    height -- fails the rule. Unknown is not evidence: when in doubt, narrate.
    """
    if len(openings) < 2:
        return False
    ys = []
    for _idx, pos, unit in openings:
        lines = unit["text"].split("\n")
        first = next((k for k, ln in enumerate(lines) if ln.strip()), None)
        if first != pos:
            return False
        line = lines[pos].strip()
        if not line or len(line) > max_chars:
            return False
        if _closes_thought(line):
            return False
        below = [ln.strip() for ln in lines[pos + 1:] if ln.strip()]
        if sum(len(ln) for ln in below) < min_body_chars:
            return False
        entry, body_size = _opening_geometry(unit, line, pos)
        if not entry or not body_size:
            return False
        if entry["size"] < body_size * body_size_ratio:
            return False
        ys.append(entry["y"])
    return max(ys) - min(ys) <= band_tolerance_pt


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
