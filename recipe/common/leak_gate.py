"""Shared prompt-leak gate (#184).

The engine is fed prompt text every synthesis call — CosyVoice's
``You are a helpful assistant.<|endofprompt|>`` + the reference transcript,
and (instruct2 / IndexTTS emo_text) the style line and the per-segment
direction.  When the engine continues that text into the take, the listener
hears the prompt narrated as if it were the book.

This module is the JUDGEMENT only, and it is pure: it takes a transcript and
the needles built from the strings the run actually used, and says whether
the transcript narrates them.  Transcription is I/O and stays in the recipe
(``transcribe(path)`` in run.py) so the gate is testable without whisper, a
GPU or audio.  A transcriber error is the caller's to handle and must fail
the job closed — "we could not look" is never "no leak" (#184).

The old gate (#114) was a four-phrase constant matched against the first 60
seconds of the retail sample, failing open on any whisper error, blind to the
title/author and to every style but the two templates it was written against
(#175 shipped through it).  Needles here come from THIS run's strings, and
the whole chapter audio is gated, not just the front of the book.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

__all__ = [
    "CREDIT_RATIO",
    "GateFailure",
    "IDENTITY_CLASSES",
    "MIN_CONTAINMENT_WORDS",
    "MIN_WORDS",
    "MIN_WORDS_PER_SECOND",
    "MIN_WORDS_WITHOUT_DURATION",
    "VERIFICATION_RULE",
    "NEEDLE_CLASSES",
    "Needle",
    "REFERENCE_PROXIMITY_WORDS",
    "WINDOW_RATIO",
    "WINDOW_WORDS",
    "build_needles",
    "build_report_block",
    "check_transcript",
    "coverage_block",
    "filter_needles_for_source",
    "judge",
    "judge_credit",
    "needle_counts",
    "sample_windows",
    "without_identity",
]

WORD_RE = re.compile(r"[a-z0-9]+(?:'[a-z0-9]+)*")

#: Needle classes.  Every needle is tagged with the kind of string it came
#: from, so a hit can be read as "the engine continued the system prompt"
#: (a real leak) rather than an anonymous phrase.
NEEDLE_CLASSES = ("system", "style", "direction", "title", "author", "reference")

#: Strings that legitimately appear in narration: a book may name itself, and
#: the opening credits exist to say the title and author.  Audio that says
#: them by design is gated with `without_identity()`; their correctness is
#: `judge_credit`'s job.
IDENTITY_CLASSES = ("title", "author")

#: A `reference` needle is the voice reference's verbatim transcript — a real
#: sentence from a real book, so a book that quotes it would be a false
#: positive.  It only counts when a `system` needle matched within this many
#: words: the prompt-continuation signature from #114 (the engine keeps
#: reading the prompt instead of the book).
REFERENCE_PROXIMITY_WORDS = 40

#: A needle of at least this many words matches on contiguous-gram
#: containment; anything shorter (or as a tolerance fallback) matches when
#: WINDOW_RATIO of its words appear inside a WINDOW_WORDS window.  Whisper
#: drops and garbles words, so exact-phrase matching is not enough.
MIN_CONTAINMENT_WORDS = 5
WINDOW_WORDS = 12
WINDOW_RATIO = 0.8

#: Fraction of a title's / author's significant words that must be heard in
#: the opening credits.  Conservative on purpose: a correct take read with a
#: breath in the middle passes; "Tradoop Try and High T.A.S.T.A.M. T.A.S."
#: (#175) does not.
CREDIT_RATIO = 0.6
MIN_TOKEN_LEN = 3

_STOPWORDS = frozenset(
    """
    a an the and or but if of to in on at by for with from as is are was were
    be been being it its this that these those his her their our your my not
    no nor so than then there here what which who whom whose when where why
    how
    """.split()
)

#: Minimum words a style/direction needle must have.  One- or two-word
#: fragments ("Even pace") are not distinctive enough to accuse a take of
#: narrating them.
MIN_NEEDLE_WORDS = 3

#: Verification floors (#184 cert findings).  A transcript with NO words means
#: nobody heard anything: whisper failed, the take is silent, or the audio is
#: corrupt — and an unverified chapter must never read as clean.
#:
#: With a known duration the density floor is the anchor: narration runs about
#: 2.5-3 words per second, so 0.1 words/s is 25x below it.  Silence or a
#: broken take fails, while a genuine short unit such as "The End." over three
#: seconds (0.67 words/s) verifies; a flat word count would fail that real
#: closing unit (cert regression).
#:
#: When the duration is unknown the density rule cannot run; words alone
#: decide, and a one- or two-word result is not enough to call a unit heard,
#: so at least MIN_WORDS_WITHOUT_DURATION words are required in that case.
MIN_WORDS = 1
MIN_WORDS_PER_SECOND = 0.1
MIN_WORDS_WITHOUT_DURATION = 3
VERIFICATION_RULE = (
    "a chapter is verified when whisper returned at least "
    f"{MIN_WORDS} word and either at least {MIN_WORDS_PER_SECOND} words per "
    "second of the audio the gate heard, or — when the duration is unknown — "
    f"at least {MIN_WORDS_WITHOUT_DURATION} words; an empty transcript, or "
    "one too short for its audio, fails the job as unverified"
)


@dataclass(frozen=True)
class Needle:
    """One string this run fed the engine (or shipped as its own title)."""

    text: str
    klass: str


class GateFailure(Exception):
    """The gate says this job must not ship.

    ``block`` is the measured QC report block; ``verdict`` is ``"leak"`` (the
    audio narrates prompt text, or the credits garble the title/author) or
    ``"error"`` (transcription could not run — fail closed, #184).
    """

    def __init__(self, block: dict[str, Any], message: str):
        super().__init__(message)
        self.block = block

    @property
    def verdict(self) -> str:
        return str(self.block.get("verdict") or "")


# ---------------------------------------------------------------------------
# Text normalisation
# ---------------------------------------------------------------------------


def words_of(text: str | None) -> list[str]:
    """Lowercase word cores of `text` — punctuation and case stripped."""
    return WORD_RE.findall((text or "").lower())


#: Contractions are a single token to WORD_RE, so the five-word system prompt
#: "You are a helpful assistant" never matched a transcript that wrote it
#: "You're a helpful assistant" (four tokens) — the most common phrasing of
#: the leak this gate exists to catch (#184 adversarial review).  Expanding
#: both sides before tokenising makes the two forms produce the same words.
#: Only apostrophe contractions below are rewritten; noun possessives and
#: names ("Arthur's", "O'Brien") stay exactly as WORD_RE saw them, and
#: identity-class needles are left unexpanded in `judge` so a book that says
#: its own title behaves as it always has.
_CONTRACTIONS: dict[str, str] = {
    # be / have / will / would / am
    "i'm": "i am",
    "you're": "you are",
    "we're": "we are",
    "they're": "they are",
    "who're": "who are",
    "what're": "what are",
    "there're": "there are",
    "i've": "i have",
    "you've": "you have",
    "we've": "we have",
    "they've": "they have",
    "who've": "who have",
    "could've": "could have",
    "should've": "should have",
    "would've": "would have",
    "might've": "might have",
    "must've": "must have",
    "i'll": "i will",
    "you'll": "you will",
    "he'll": "he will",
    "she'll": "she will",
    "it'll": "it will",
    "we'll": "we will",
    "they'll": "they will",
    "that'll": "that will",
    "who'll": "who will",
    "there'll": "there will",
    "i'd": "i would",
    "you'd": "you would",
    "he'd": "he would",
    "she'd": "she would",
    "it'd": "it would",
    "we'd": "we would",
    "they'd": "they would",
    "who'd": "who would",
    # 's contractions (pronoun/demonstrative stems only — never possessives)
    "it's": "it is",
    "that's": "that is",
    "what's": "what is",
    "who's": "who is",
    "he's": "he is",
    "she's": "she is",
    "there's": "there is",
    "here's": "here is",
    "where's": "where is",
    "when's": "when is",
    "why's": "why is",
    "how's": "how is",
    "let's": "let us",
    # not-contractions
    "don't": "do not",
    "doesn't": "does not",
    "didn't": "did not",
    "isn't": "is not",
    "aren't": "are not",
    "wasn't": "was not",
    "weren't": "were not",
    "haven't": "have not",
    "hasn't": "has not",
    "hadn't": "had not",
    "can't": "can not",
    "couldn't": "could not",
    "won't": "will not",
    "wouldn't": "would not",
    "shouldn't": "should not",
    "mustn't": "must not",
    "needn't": "need not",
    "shan't": "shall not",
    "mightn't": "might not",
    "ain't": "is not",
}

_CONTRACTION_RE = re.compile(
    r"\b(?:"
    + "|".join(re.escape(key) for key in sorted(_CONTRACTIONS, key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)


def _expand_contractions(text: str | None) -> str:
    """Rewrite common English contractions as separate words (#184).

    Whisper hears "you're" where the prompt said "you are"; tokenising the
    contraction as one word broke the five-word containment match.  Curly
    apostrophes are folded to straight ones first.  Applied to the transcript
    and to every non-identity needle in `judge`, so both sides agree.
    """
    if not text:
        return text or ""
    flat = text.replace("\u2019", "'").replace("\u2018", "'")
    return _CONTRACTION_RE.sub(lambda m: _CONTRACTIONS[m.group(0).lower()], flat)


def _clean(text: str | None) -> str:
    return " ".join((text or "").split())


def _sentences(text: str | None) -> list[str]:
    """Split a style paragraph into its sentence/line-sized needles."""
    out: list[str] = []
    for line in (text or "").splitlines():
        line = _clean(line)
        if not line:
            continue
        for piece in re.split(r"(?<=[.!?;:])\s+", line):
            piece = _clean(piece)
            if piece:
                out.append(piece)
    return out


# ---------------------------------------------------------------------------
# Needles
# ---------------------------------------------------------------------------


def build_needles(
    system_prompt: str | None = None,
    endofprompt: str | None = None,
    style_base: str | None = None,
    base_instruct: str | None = None,
    directions: Iterable[str] | None = None,
    title: str | None = None,
    author: str | None = None,
    reference_transcript: str | None = None,
) -> list[Needle]:
    """Needles from the strings THIS run used — never a constant.

    `directions` are the per-segment directions as the engine received them
    (instruct2 / emo_text).  `reference_transcript` is carried but judged
    conservatively (see REFERENCE_PROXIMITY_WORDS): it is a real sentence
    from a real book.
    """
    candidates: list[tuple[str, str]] = [
        (_clean(system_prompt), "system"),
        (_clean(endofprompt), "system"),
    ]
    for piece in _sentences(style_base):
        candidates.append((piece, "style"))
    candidates.append((_clean(base_instruct), "style"))
    for direction in directions or []:
        candidates.append((_clean(direction), "direction"))
    candidates.append((_clean(title), "title"))
    candidates.append((_clean(author), "author"))
    candidates.append((_clean(reference_transcript), "reference"))

    needles: list[Needle] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()
    for text, klass in candidates:
        if not text:
            continue
        needle_words = tuple(words_of(text))
        if not needle_words:
            continue
        # Identity strings may be any length (a one-word author still has to
        # be heard), and so may the system prompt / endofprompt token — the
        # sentinel is one word by construction and it is the prompt-
        # continuation marker itself. Prose fragments need enough words to be
        # distinctive.
        if klass not in IDENTITY_CLASSES and klass != "system" and len(needle_words) < MIN_NEEDLE_WORDS:
            continue
        key = (klass, needle_words)
        if key in seen:
            continue
        seen.add(key)
        needles.append(Needle(text=text, klass=klass))
    return needles


def needle_counts(needles: Sequence[Needle]) -> dict[str, int]:
    """Per-class needle counts for the QC report (measured, declared)."""
    counts = {klass: 0 for klass in NEEDLE_CLASSES}
    for needle in needles:
        counts[needle.klass] = counts.get(needle.klass, 0) + 1
    return counts


def without_identity(needles: Sequence[Needle]) -> list[Needle]:
    """Drop title/author needles for audio that says them by design.

    The opening credits and the retail sample (which opens with them) are
    supposed to contain the title and author; whether they are READ CORRECTLY
    is `judge_credit`'s question, not a leak.
    """
    return [n for n in needles if n.klass not in IDENTITY_CLASSES]


def filter_needles_for_source(needles: Sequence[Needle], source_text: str) -> list[Needle]:
    """Drop title/author needles that legitimately appear in a chapter's own text.

    Prefaces, introductions, and epilogues frequently name the author or the
    book title (e.g. 'Dr. Walter Russell was in the process of revising...').
    System, style, direction, and reference needles are always retained.
    """
    if not source_text:
        return list(needles)
    src_joined = " ".join(words_of(source_text))
    if not src_joined:
        return list(needles)
    out: list[Needle] = []
    for n in needles:
        if n.klass in IDENTITY_CLASSES:
            needle_joined = " ".join(words_of(n.text))
            if needle_joined and needle_joined in src_joined:
                continue
        out.append(n)
    return out


# ---------------------------------------------------------------------------
# Verification: was there anything to judge at all?
# ---------------------------------------------------------------------------


def check_transcript(text: str | None, seconds_checked: float = 0.0) -> dict[str, Any]:
    """Was speech actually heard in the audio the gate transcribed?

    `status` is `verified`, `empty` (no words at all) or `sparse` (words, but
    far too few for the seconds heard).  Every chapter's status is written to
    the QC report: coverage is a claim about what was verified, so it must be
    visible which chapters were, not just how many.
    """
    words = len(words_of(text))
    try:
        seconds = max(0.0, float(seconds_checked or 0.0))
    except (TypeError, ValueError):
        seconds = 0.0
    words_per_second = (words / seconds) if seconds > 0 else None
    if words < MIN_WORDS:
        status = "empty"
    elif words_per_second is not None:
        # Duration known: density is the anchor.  A genuine short unit ("The
        # End." over three seconds) verifies; silence or near-silence over
        # its audio does not.
        status = "verified" if words_per_second >= MIN_WORDS_PER_SECOND else "sparse"
    elif words < MIN_WORDS_WITHOUT_DURATION:
        # Duration unknown: density cannot be measured, so a one- or two-word
        # result is not enough to call a unit heard.
        status = "sparse"
    else:
        status = "verified"
    return {
        "status": status,
        "words": words,
        "audio_checked_s": round(seconds, 1),
        "words_per_second": round(words_per_second, 3) if words_per_second is not None else None,
    }


# ---------------------------------------------------------------------------
# Judgement
# ---------------------------------------------------------------------------


def _gram_offset(needle: Sequence[str], transcript: Sequence[str], gram: int) -> int | None:
    """Offset of the first contiguous `gram`-word hit of the needle."""
    if len(needle) < gram or len(transcript) < gram:
        return None
    pats = {tuple(needle[i : i + gram]) for i in range(len(needle) - gram + 1)}
    for j in range(len(transcript) - gram + 1):
        if tuple(transcript[j : j + gram]) in pats:
            return j
    return None


def _window_offset(needle: Sequence[str], transcript: Sequence[str]) -> int | None:
    """Offset of the best WINDOW_WORDS window, if it holds WINDOW_RATIO of the needle."""
    uniq = list(dict.fromkeys(needle))
    if not uniq or not transcript:
        return None
    last = max(1, len(transcript) - WINDOW_WORDS + 1)
    best_ratio, best_offset = 0.0, None
    for start in range(last):
        window = set(transcript[start : start + WINDOW_WORDS])
        ratio = sum(1 for word in uniq if word in window) / len(uniq)
        if ratio > best_ratio:
            best_ratio, best_offset = ratio, start
    if best_offset is not None and best_ratio >= WINDOW_RATIO:
        return best_offset
    return None


def match_offset(needle: Sequence[str], transcript: Sequence[str]) -> int | None:
    """Where `needle` shows up in `transcript`, if it does.

    Long needles match on contiguous-gram containment; the word-window test
    is the noise tolerance (a dropped or garbled word still matches), and is
    the only test a short needle can pass.
    """
    if not needle or not transcript:
        return None
    if len(needle) >= MIN_CONTAINMENT_WORDS:
        offset = _gram_offset(needle, transcript, MIN_CONTAINMENT_WORDS)
        if offset is not None:
            return offset
    if len(needle) <= WINDOW_WORDS:
        return _window_offset(needle, transcript)
    return None


def judge(transcript: str, needles: Sequence[Needle]) -> dict[str, Any]:
    """Does `transcript` narrate any of `needles`?

    Returns ``{leaked, hits, needle_counts, transcript_words,
    transcript_excerpt}``; each hit carries the phrase, its class and where it
    was heard, so a failure names what leaked rather than "something did".
    """
    transcript_words = words_of(transcript)
    expanded_words = words_of(_expand_contractions(transcript))
    hits: list[dict[str, Any]] = []
    for needle in needles:
        # Identity strings (title/author) are matched exactly as before, on
        # the raw transcript: contraction expansion must never make a book
        # that names itself look like a prompt leak.  Prompt prose is
        # expanded on both sides so a transcribed "you're" matches the
        # "you are" the engine was fed (#184).
        if needle.klass in IDENTITY_CLASSES:
            needle_words, haystack = words_of(needle.text), transcript_words
        else:
            needle_words = words_of(_expand_contractions(needle.text))
            haystack = expanded_words
        offset = match_offset(needle_words, haystack)
        if offset is None:
            continue
        hits.append(
            {
                "phrase": needle.text,
                "class": needle.klass,
                "offset": offset,
                "context": " ".join(haystack[max(0, offset - 5) : offset + 15]),
            }
        )

    # The reference transcript is book text; it only counts next to a system
    # hit (the engine is still reading the prompt, not the book).
    system_offsets = [h["offset"] for h in hits if h["class"] == "system"]
    hits = [
        h
        for h in hits
        if h["class"] != "reference"
        or any(abs(h["offset"] - s) <= REFERENCE_PROXIMITY_WORDS for s in system_offsets)
    ]

    return {
        "leaked": bool(hits),
        "hits": hits,
        "needle_counts": needle_counts(needles),
        "transcript_words": len(transcript_words),
        "transcript_excerpt": " ".join(transcript_words)[:300],
    }


def _credit_ratio(transcript_words: set[str], phrase: str | None) -> tuple[float, list[str]]:
    tokens = [w for w in words_of(phrase) if len(w) >= MIN_TOKEN_LEN and w not in _STOPWORDS]
    if not tokens:
        # Nothing significant to check (e.g. a one-letter title): not a
        # failure — judge_credit must never fail a book for a short title.
        return 1.0, []
    missing = [t for t in tokens if t not in transcript_words]
    return (len(tokens) - len(missing)) / len(tokens), missing


def judge_credit(transcript: str, title: str, author: str) -> dict[str, Any]:
    """Does the opening credits actually read this book's title and author?

    #175's ask: "Tradoop Try and High T.A.S.T.A.M. T.A.S. Book" shipped with
    every title/author phoneme wrong.  Significant tokens (length >= 3, no
    stopwords) must be heard at CREDIT_RATIO, measured not asserted.
    """
    transcript_words = set(words_of(transcript))
    title_ratio, title_missing = _credit_ratio(transcript_words, title)
    author_ratio, author_missing = _credit_ratio(transcript_words, author)
    return {
        "ok": bool(title_ratio >= CREDIT_RATIO and author_ratio >= CREDIT_RATIO),
        "title_ratio": round(title_ratio, 3),
        "author_ratio": round(author_ratio, 3),
        "missing": title_missing + author_missing,
        "transcript_excerpt": " ".join(transcript_words)[:300],
    }


# ---------------------------------------------------------------------------
# Coverage sampling and the QC report block
# ---------------------------------------------------------------------------


def sample_windows(duration_s: float, sample_seconds: float = 0.0) -> list[tuple[float, float]]:
    """The (start, seconds) windows the gate must hear for this file.

    ``sample_seconds <= 0`` (the default) is the whole file — the gate's
    contract is "cover the book".  A positive value is a cost-bounded dev
    run: that many seconds from the start and from the middle, which is the
    two-window sample the issue allows, never just the front.
    """
    try:
        duration = max(0.0, float(duration_s or 0.0))
    except (TypeError, ValueError):
        duration = 0.0
    try:
        sample = max(0.0, float(sample_seconds or 0.0))
    except (TypeError, ValueError):
        sample = 0.0
    if duration <= 0.0:
        return [(0.0, 0.0)]
    if sample <= 0.0 or sample >= duration:
        return [(0.0, duration)]
    return [(0.0, sample), ((duration - sample) / 2.0, sample)]


def coverage_block(chapters_total: int, sample_seconds: float = 0.0) -> dict[str, Any]:
    """An empty coverage accumulator — filled in by the caller as it gates."""
    return {
        "chapters_checked": 0,
        "chapters_total": int(chapters_total),
        "audio_checked_s": 0.0,
        "audio_total_s": 0.0,
        "sample_seconds": float(sample_seconds or 0.0),
        "retail_sample_checked_s": 0.0,
        "chapters": [],
    }


def build_report_block(
    *,
    needles: Sequence[Needle],
    coverage: dict[str, Any],
    credit: dict[str, Any] | None = None,
    transcribed: bool = True,
    engine: str = "whisper-tiny",
    verdict: str = "pass",
    error: str | None = None,
    hits: Sequence[dict[str, Any]] | None = None,
    where: str | None = None,
    transcript_excerpt: str | None = None,
    chapters: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The QC report's `prompt_leak_gate` block — measured, never implied."""
    block: dict[str, Any] = {
        "needles": needle_counts(needles),
        "coverage": {
            "chapters_checked": coverage.get("chapters_checked", 0),
            "chapters_total": coverage.get("chapters_total", 0),
            "audio_checked_s": round(float(coverage.get("audio_checked_s") or 0.0), 1),
            "audio_total_s": round(float(coverage.get("audio_total_s") or 0.0), 1),
            "sample_seconds": coverage.get("sample_seconds", 0.0),
            "retail_sample_checked_s": round(
                float(coverage.get("retail_sample_checked_s") or 0.0), 1
            ),
        },
        "credit": credit,
        "transcribed": bool(transcribed),
        "engine": engine,
        "verdict": verdict,
        "verification": {
            "rule": VERIFICATION_RULE,
            "min_words": MIN_WORDS,
            "min_words_per_second": MIN_WORDS_PER_SECOND,
            "min_words_without_duration": MIN_WORDS_WITHOUT_DURATION,
        },
    }
    if chapters is None:
        chapters = coverage.get("chapters") or []
    if chapters:
        block["chapters"] = list(chapters)
    if where:
        block["where"] = where
    if hits:
        block["hits"] = list(hits)
    if error:
        block["error"] = error
    if transcript_excerpt:
        block["transcript_excerpt"] = transcript_excerpt
    return block
