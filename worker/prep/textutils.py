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


def has_spaced_letter_debris(text, min_letters=4):
    """True when text still carries a spaced-letter OCR run (issue #218).

    The package gate rejects residual debris of at least `min_letters`
    space-separated single letters (default 4) in shipped XHTML text.
    """
    if not text or min_letters < 2:
        return False
    pattern = re.compile(r"(?<![A-Za-z])(?:[A-Za-z][ \t]+){%d,}[A-Za-z](?![A-Za-z])" % (min_letters - 1))
    return bool(pattern.search(text))


def title_case(text):
    small = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to"}
    words = text.lower().split()
    out = []
    for i, w in enumerate(words):
        out.append(w if (w in small and 0 < i < len(words) - 1) else w[:1].upper() + w[1:])
    return " ".join(out)


# Common function words used to segment a single-spaced letterspaced run
# ("m e t h o d s o f" -> "methods of") when no dictionary is installed.
_COMMON_WORDS = frozenset(
    """the be to of and a in that have i it for not on with he as you do at this but his by from
    they we say her she or an will my one all would there their what so up out if about who get
    which go me when make can like time no just him know take people into year your good some
    could them see other than then now look only come its over think also back after use two how
    our work first well way even new want because any these give day most us asked said""".split()
)

# A run of 3+ single letters separated by whitespace: OCR tracked-out text.
_SPACED_RUN_RE = re.compile(r"(?<![A-Za-z])(?:[A-Za-z][ \t]+){2,}[A-Za-z](?![A-Za-z])")


def _is_known(word, is_word=None):
    if word.lower() in _COMMON_WORDS:
        return True
    return bool(is_word and is_word(word))


def _segment_letters(letters, is_word=None):
    """Segment a single-spaced letterspaced stream by cutting known words off.

    Walks from the end: at each step take the longest suffix that is a known
    word (`is_word` oracle or the small common-word list); whatever remains
    when no suffix is known becomes one unsplit chunk. Returns None when the
    stream cannot be split into >=2 pieces and is not a known word itself
    (so a garbage run is never glued into one unpronounceable blob).
    """
    parts = []
    end = len(letters)
    while end > 0:
        cut = None
        for start in range(0, end - 1):        # chunk length >= 2
            if _is_known(letters[start:end], is_word):
                cut = start
                break
        if cut is None:
            parts.append(letters[:end])
            break
        parts.append(letters[cut:end])
        end = cut
    parts.reverse()
    if len(parts) == 1 and not _is_known(parts[0], is_word):
        return None
    return parts


def _collapse_chunk(word, is_word=None):
    if len(word) <= 1:
        return word
    if len(word) <= 4:
        return word          # short debris ('G A M') joins; too short to segment
    parts = _segment_letters(word, is_word)
    if parts:
        return " ".join(parts)
    return None


def collapse_spaced_letters(text, is_word=None):
    """Collapse OCR tracked-out letters into words (issue #218).

    Handles both 'E H E N' and 'm e t h o d s'. Double-space (or wider)
    gaps are kept as word boundaries when present; a single-spaced run is
    segmented by `is_word` plus a small common-word list, and left alone if
    it cannot be split (never glued into one unpronounceable blob).
    """
    if not text:
        return text

    def repl(match):
        run = match.group(0)
        tokens = re.split(r"(\s+)", run)
        letters = tokens[0::2]
        seps = tokens[1::2]
        chunks = [[letters[0]]]
        for sep, letter in zip(seps, letters[1:]):
            if sep == " ":
                chunks[-1].append(letter)
            else:
                chunks.append([letter])
        if len(chunks) > 1:
            return " ".join("".join(chunk) for chunk in chunks)
        word = "".join(chunks[0])
        collapsed = _collapse_chunk(word, is_word)
        return run if collapsed is None else collapsed

    return _SPACED_RUN_RE.sub(repl, text)