"""Pinning tests for worker.prep.bookio — book.json / warnings.log / slug helpers (issue #94).

Characterized against the pre-migration bookio module; the values below are its
exact behavior, so the migration cannot change it silently.
"""
import os

from worker.prep.bookio import read_book, slug, write_book, write_warnings


def test_slug_lowercases_and_dashes():
    assert slug("The Wizard of Oz!") == "the-wizard-of-oz"
    assert slug("Hello  World--again") == "hello-world-again"


def test_write_read_book_round_trip(tmp_path):
    book = {"title": "Of Mice and Men", "n": 1}
    write_book(str(tmp_path), book)
    assert read_book(str(tmp_path)) == book
    # book.json is written with a trailing newline
    with open(os.path.join(str(tmp_path), "book.json"), encoding="utf-8") as f:
        assert f.read().endswith("}\n")


def test_write_warnings_replaces_only_this_stage(tmp_path):
    d = str(tmp_path)
    write_warnings(d, "stage2", [("typo", "p.3", "bad  word")])
    write_warnings(d, "stage2", [("typo", "p.4", "worse  word")])   # replaces the stage2 line
    write_warnings(d, "stage3", [("llm", "p.9", "kept line")])       # other stages are kept
    with open(os.path.join(d, "warnings.log"), encoding="utf-8") as f:
        assert f.read() == "stage2 | typo | p.4 | worse  word\nstage3 | llm | p.9 | kept line\n"