"""Small text helpers shared by the stages."""

import re


# OCR spaced-letter debris: "To Be H E N W E a S K E D T H E" (issue #218).
# Three or more consecutive single letters separated by spaces are never a
# readable spoken label; keeping one ships garbage into the TOC and credits.
_SPACED_LETTERS_RE = re.compile(r"\b(?:[A-Za-z]\s+){2,}[A-Za-z]\b")


def label_from_heading_line(line):
    """Normalized spoken label from a raw heading line, or None if unreadable."""
    if not line:
        return None
    label = re.sub(r"\s+", " ", line.strip()).rstrip(".:")
    if not label or _SPACED_LETTERS_RE.search(label):
        return None
    return label


def has_spaced_letters(text):
    """True when OCR split a word into single spaced letters."""
    return bool(_SPACED_LETTERS_RE.search(text or ""))


def title_case(text):
    small = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to"}
    words = text.lower().split()
    out = []
    for i, w in enumerate(words):
        out.append(w if (w in small and 0 < i < len(words) - 1) else w[:1].upper() + w[1:])
    return " ".join(out)