"""Pure-matcher tests for the shared prompt-leak gate (#184).

The gate's judgement is a pure function over (transcript, needles), so it is
tested without whisper, a GPU or audio. The wiring tests live in each
recipe's tests/ dir and drive main() with a fake transcriber.

What these pin:
1. needles come from the strings the run actually used, per class;
2. a dropped word in the system prompt still matches (whisper noise), a single
   shared word does not;
3. the reference transcript only counts next to a system hit (#114's
   prompt-continuation signature);
4. a correct credit line passes, #175's garble fails;
5. the sample windows cover the whole file by default and the start + middle
   when cost-bounded.
"""

from __future__ import annotations

from common.leak_gate import (
    MIN_WORDS,
    MIN_WORDS_PER_SECOND,
    build_needles,
    build_report_block,
    check_transcript,
    coverage_block,
    judge,
    judge_credit,
    needle_counts,
    sample_windows,
    without_identity,
)

SYSTEM = "You are a helpful assistant."
ENDOF = "<|endofprompt|>"
STYLE = (
    "Slow, gravelly, ominous tone with a dark mood.\n"
    "Think: a detective narrating a rainy night case file.\n"
)
REFERENCE = (
    "His life falls naturally into three periods, each of which singularly "
    "enough constitutes a distinct and important era in the history of Florence."
)


def _needles(**overrides):
    kwargs = dict(
        system_prompt=SYSTEM,
        endofprompt=ENDOF,
        style_base=STYLE,
        base_instruct="Slow, gravelly, ominous tone, dark mood, elevated register",
        directions=["a weary confession to a crowded room"],
        title="Unfinished Victory",
        author="Arthur Bryant",
        reference_transcript=REFERENCE,
    )
    kwargs.update(overrides)
    return build_needles(**kwargs)


def test_needles_come_from_the_run_strings_per_class():
    counts = needle_counts(_needles())

    # The system prompt and the endofprompt token are both strings this run
    # fed the engine; the style paragraph splits into its prose sentences
    # ("Think:" alone is too short to be a needle) and the composed instruct
    # base adds one more style needle.
    assert counts["system"] == 2
    assert counts["style"] == 3
    assert counts["direction"] == 1
    assert counts["title"] == 1
    assert counts["author"] == 1
    assert counts["reference"] == 1

    # Nothing from the retired #114 constant is in the set unless this run
    # used it: the two styles below exist in the repo but not in this run.
    texts = {n.text.lower() for n in _needles()}
    assert "radio narrator" not in " ".join(texts)
    assert "well-written article" not in " ".join(texts)


def test_needles_follow_the_declared_style():
    noir = _needles()
    assert any(
        n.klass == "style" and "detective narrating a rainy night" in n.text for n in noir
    )
    # A different run's style changes the needles: no constant.
    neutral = _needles(style_base="Even delivery, neutral tone, conversational register.\n")
    assert not any("detective" in n.text for n in neutral)


def test_dropped_word_in_the_system_prompt_still_matches():
    # Whisper hears "You are helpful assistant" — one word short.
    verdict = judge("You are helpful assistant. Then the story began.", _needles())
    assert verdict["leaked"] is True
    assert {h["class"] for h in verdict["hits"]} == {"system"}


def test_contracted_system_prompt_leak_is_detected():
    # The adversarial-review hole: whisper writes the leak the way a
    # transcriber does — "You're a helpful assistant" — which tokenised to
    # four words and slipped under the five-word containment match.  The most
    # common phrasing of the leak must be the phrasing the matcher catches.
    verdict = judge("You're a helpful assistant. Then the story began.", _needles())
    assert verdict["leaked"] is True
    assert {h["class"] for h in verdict["hits"]} == {"system"}


def test_contracted_and_expanded_system_prompts_are_judged_alike():
    # "You're" and "you are" must produce the same tokens on both sides: the
    # contracted and expanded transcripts match the same needle at the same
    # offset, rather than the ratio quietly falling below WINDOW_RATIO.
    contracted = judge("You're a helpful assistant. Then the story began.", _needles())
    expanded = judge("You are a helpful assistant. Then the story began.", _needles())
    assert contracted["leaked"] is True
    assert expanded["leaked"] is True
    assert [(h["class"], h["offset"]) for h in contracted["hits"]] == [
        (h["class"], h["offset"]) for h in expanded["hits"]
    ]


def test_contracted_ordinary_sentence_does_not_trip_the_gate():
    # Negative control: expanding contractions must not turn ordinary
    # contracted narration into a prompt leak.
    verdict = judge("We're going to the store and it's not far from here.", _needles())
    assert verdict["leaked"] is False


def test_a_book_that_says_its_own_title_does_not_trip_the_sweep():
    # Identity needles are exempt where the book legitimately says them (the
    # retail sweep and the credits): a book naming itself is not a prompt
    # leak, and the contraction fix must leave that behaviour unchanged.
    verdict = judge(
        "The story of Unfinished Victory, by Arthur Bryant, begins here.",
        without_identity(_needles()),
    )
    assert verdict["leaked"] is False


def test_a_single_shared_word_does_not_match():
    # Only "assistant" — a book sentence, not the prompt.
    verdict = judge("The assistant waited by the door and said nothing.", _needles())
    assert verdict["leaked"] is False


def test_style_line_is_a_hit():
    verdict = judge(
        "He walked in. Think, a detective narrating a rainy night case file, he said.",
        _needles(),
    )
    assert verdict["leaked"] is True
    assert any(h["class"] == "style" for h in verdict["hits"])


def test_reference_needle_needs_a_system_hit_within_40_words():
    # The reference is a real book sentence: quoting it is not a leak.
    quote_only = judge(
        "Vasari wrote that his life falls naturally into three periods, each of "
        "which singularly enough constitutes a distinct and important era in the "
        "history of Florence.",
        _needles(),
    )
    assert quote_only["leaked"] is False

    # The engine continuing the prompt reads the system prompt and then the
    # reference transcript — the #114 signature.
    continuation = judge(
        "You are a helpful assistant. His life falls naturally into three periods, "
        "each of which singularly enough constitutes a distinct and important era "
        "in the history of Florence. And so the book begins.",
        _needles(),
    )
    assert continuation["leaked"] is True
    assert {h["class"] for h in continuation["hits"]} == {"system", "reference"}


def test_reference_needle_does_not_count_far_from_a_system_hit():
    padded = " ".join(["and then"] * 40)
    verdict = judge(
        "You are a helpful assistant. " + padded + " " + REFERENCE, _needles()
    )
    # The system hit exists, but the reference landed more than 40 words away.
    assert {h["class"] for h in verdict["hits"]} == {"system"}


def test_credit_line_passes_a_correct_read():
    verdict = judge_credit(
        "Unfinished Victory by Arthur Bryant, an audiobook.", "Unfinished Victory", "Arthur Bryant"
    )
    assert verdict["ok"] is True
    assert verdict["title_ratio"] == 1.0
    assert verdict["author_ratio"] == 1.0
    assert verdict["missing"] == []


def test_credit_line_fails_the_175_garble():
    verdict = judge_credit(
        "I'm Tradoop Try and High T.A.S.T.A.M. T.A.S. Book",
        "Unfinished Victory",
        "Arthur Bryant",
    )
    assert verdict["ok"] is False
    assert verdict["title_ratio"] == 0.0
    assert verdict["author_ratio"] == 0.0
    assert "victory" in verdict["missing"]


def test_credit_line_with_a_breath_in_the_middle_passes():
    # A correct take read with a breath (whisper hears a comma/break) is not
    # a failure — the ratio is what makes this conservative on purpose.
    verdict = judge_credit(
        "Unfinished Victory, by Arthur Bryant. An audiobook.",
        "Unfinished Victory",
        "Arthur Bryant",
    )
    assert verdict["ok"] is True


def test_credit_with_no_significant_tokens_passes():
    # A short title has nothing to check; never fail a book for it.
    assert judge_credit("I by Someone", "I", "Someone")["title_ratio"] == 1.0


def test_sample_windows_default_is_the_whole_file():
    assert sample_windows(3600.0, 0) == [(0.0, 3600.0)]
    assert sample_windows(3600.0, -5) == [(0.0, 3600.0)]
    # A sample longer than the file is still the whole file.
    assert sample_windows(30.0, 60) == [(0.0, 30.0)]


def test_sample_windows_cost_bounded_is_start_and_middle():
    windows = sample_windows(100.0, 10.0)
    assert windows == [(0.0, 10.0), (45.0, 10.0)]


def test_without_identity_drops_title_and_author_only():
    needles = _needles()
    kept = without_identity(needles)
    assert {n.klass for n in kept} == {"system", "style", "direction", "reference"}


def test_report_block_declares_coverage_not_implies_it():
    needles = _needles()
    coverage = coverage_block(chapters_total=3, sample_seconds=0)
    coverage["chapters_checked"] = 3
    coverage["audio_checked_s"] = 120.0
    coverage["audio_total_s"] = 120.0
    block = build_report_block(
        needles=needles,
        coverage=coverage,
        credit={"ok": True, "title_ratio": 1.0, "author_ratio": 1.0},
        verdict="pass",
    )
    assert block["verdict"] == "pass"
    assert block["coverage"]["chapters_checked"] == 3
    assert block["coverage"]["audio_checked_s"] == 120.0
    assert block["needles"]["system"] == 2
    assert block["transcribed"] is True


def test_check_transcript_statuses():
    # Empty is unverified, not clean (cert finding: "" passed the gate).
    assert check_transcript("", 120.0)["status"] == "empty"
    assert check_transcript("   ", 120.0)["status"] == "empty"
    assert check_transcript("...", 120.0)["status"] == "empty"
    # Normal narration (~2.5-3 words/s) is verified.
    normal = " ".join(["word"] * 600)
    assert check_transcript(normal, 240.0)["status"] == "verified"
    # A dozen words for ten minutes is a broken take, not a quiet one.
    sparse = check_transcript(" ".join(["word"] * 12), 600.0)
    assert sparse["status"] == "sparse"
    assert sparse["words"] == 12
    assert sparse["words_per_second"] < MIN_WORDS_PER_SECOND
    # No duration means no density claim; words alone decide, and a one- or
    # two-word result is not enough to call a unit heard (#184 guard).
    assert MIN_WORDS == 1
    assert check_transcript("word", 0)["status"] == "sparse"
    assert check_transcript("two words", 0)["status"] == "sparse"
    assert check_transcript("three words here", 0)["status"] == "verified"


def test_short_high_density_unit_verifies():
    # A legitimate closing unit — "The End." over three seconds — is 0.67
    # words/s, far above the 0.1 density floor, even though it is only two
    # words.  A flat three-word floor failed this real unit as "empty" and
    # killed the job (cert regression); the floor must be density-aware.
    check = check_transcript("The End.", 3.0)
    assert check["status"] == "verified"
    assert check["words"] == 2
    assert check["words_per_second"] >= MIN_WORDS_PER_SECOND


def test_two_word_silence_over_long_audio_stays_unverified():
    # The same two words over ten minutes are near-silence: density fails, so
    # the short unit rule cannot be used to bless a broken take.
    check = check_transcript("The End.", 600.0)
    assert check["status"] == "sparse"
    assert check["words_per_second"] < MIN_WORDS_PER_SECOND
