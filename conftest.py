"""Shared test fixture: keep tests independent of the host word lists.

A test that needs a specific dictionary sets AUDIOBOOK_DICT_DIR itself
(monkeypatch overrides this fixture); the rest get this small fixture word
list. Per the #227/#228 ruling, a missing or unreadable dictionary now fails
prep with DictionaryUnavailableError instead of degrading silently.
"""
from __future__ import annotations

import os

import pytest

_FIXTURE_WORDS = (
    "a an and are as at be book body by chapter complete content continues "
    "enough first for geometry has have here in is it its long more narrate "
    "of on one or page path properly read scanned second some starts story "
    "text that the this to was with"
)


@pytest.fixture(autouse=True)
def _fixture_dictionary(tmp_path_factory, monkeypatch):
    if os.environ.get("AUDIOBOOK_DICT_DIR") or os.environ.get("STAGE1_DICT_DIR"):
        return
    root = tmp_path_factory.mktemp("word-list")
    (root / "american-english-large").write_text("\n".join(_FIXTURE_WORDS.split()) + "\n")
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(root))
