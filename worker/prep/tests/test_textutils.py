"""Pinning tests for worker.prep.textutils — the shared text helpers (issue #94).

Characterized against the pre-migration bookio module; the values below are its
exact behavior, so the migration cannot change it silently.
"""
from worker.prep.textutils import title_case


def test_title_case_lowercases_then_caps_content_words():
    assert title_case("of mice and men") == "Of Mice and Men"


def test_title_case_handles_all_upper_input():
    assert title_case("THE WIZARD OF OZ") == "The Wizard of Oz"


def test_title_case_keeps_small_words_lower_mid_title():
    assert title_case("a tale of two cities") == "A Tale of Two Cities"


def test_title_case_single_word():
    assert title_case("hello") == "Hello"


def test_title_case_small_word_at_end_is_capped():
    assert title_case("end of the line") == "End of the Line"


def test_title_case_only_small_word():
    assert title_case("the") == "The"