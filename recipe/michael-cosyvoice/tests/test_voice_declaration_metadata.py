"""Req 3 (#181): the declared voice is the only source of the reader name.

The voice reference is tts.voice in recipe.yaml; tts.voices maps that exact
path to the reader's name. Both shipped name fields (M4B album_artist and
metadata.json narrator) must resolve through that one declaration. A voice
with no mapping is a hard error, never a silent fallback name.
"""

import copy
import json
import logging
import pathlib
import subprocess
import sys

import pytest
import yaml

RECIPE_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RECIPE_ROOT))
sys.path.insert(0, str(RECIPE_ROOT.parent))

# Suite-order isolation: another recipe's tests may have cached "run".
sys.modules.pop("run", None)

import run  # noqa: E402


def declared(voice: str) -> dict:
    """The shipped manifest with only tts.voice changed."""
    manifest = copy.deepcopy(run.MANIFEST)
    manifest["tts"]["voice"] = voice
    return manifest


def test_tts_declares_reader_names_for_bundled_voices():
    manifest = yaml.safe_load((RECIPE_ROOT / "recipe.yaml").read_text())
    voices = manifest["tts"]["voices"]
    assert voices["voices/ggardner.wav"] == "Grover Gardner"
    assert voices["voices/Michael.wav"] == "Michael"


def test_narrator_name_follows_declared_voice(monkeypatch):
    monkeypatch.setattr(run, "MANIFEST", declared("voices/Michael.wav"))
    assert run.narrator_name() == "Michael"
    monkeypatch.setattr(run, "MANIFEST", declared("voices/ggardner.wav"))
    assert run.narrator_name() == "Grover Gardner"


def test_unknown_voice_fails_loudly(monkeypatch):
    monkeypatch.setattr(run, "MANIFEST", declared("voices/not-shipped.wav"))
    with pytest.raises(ValueError, match="tts.voices.*voices/not-shipped.wav"):
        run.narrator_name()


def test_m4b_album_artist_follows_declared_voice(monkeypatch, tmp_path):
    monkeypatch.setattr(run, "MANIFEST", declared("voices/Michael.wav"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(run.subprocess, "run", fake_run)
    monkeypatch.setattr(run, "finalize_m4b", lambda *args, **kwargs: None)
    run.build_m4b_from_wav(tmp_path / "in.wav", tmp_path / "out.m4b", "Title", "Author")
    assert "album_artist=Michael" in captured["cmd"]
    assert "album_artist=Michael (CosyVoice 3)" not in captured["cmd"]


def test_metadata_json_narrator_follows_declared_voice(monkeypatch):
    monkeypatch.setattr(run, "MANIFEST", declared("voices/Michael.wav"))
    meta = run.build_output_metadata(
        "Title", "Author", {"language": "en"}, [{"chapter": 1}], 12.5, "neutral", "1.0.0"
    )
    assert meta["narrator"] == "Michael"
    assert meta["recipe"] == "michael-cosyvoice"


def test_no_second_reader_name_declaration():
    for name in ("recipe.yaml", "packaging.yaml", "run.py"):
        text = (RECIPE_ROOT / name).read_text()
        assert "Michael (CosyVoice 3)" not in text, (
            f"{name} still declares the old reader name — it can drift from tts.voices"
        )


def test_main_rejects_unmapped_voice_before_any_synthesis(monkeypatch, tmp_path, caplog):
    """A voice with no declared reader fails at startup, not at packaging.

    Everything else is staged so a valid declaration would reach synthesis;
    the unmapped declaration must stop main() before that point.
    """
    inp = tmp_path / "input"
    inp.mkdir()
    (inp / "script.json").write_text(json.dumps({
        "title": "Test Book",
        "author": "Test Author",
        "language": "en",
        "chapters": [
            {"chapter": 1, "title": "Chapter One",
             "segments": [{"id": "seg-001", "text": "Hello world."}]},
        ],
    }))
    voice = tmp_path / "voice.wav"
    voice.write_bytes(b"not-really-a-wav")
    transcript = pathlib.Path(str(voice) + ".transcript.txt")
    transcript.write_text("Hello world.")

    monkeypatch.setattr(run, "INPUT_DIR", inp)
    monkeypatch.setattr(run, "VOICE_PATH", voice)
    monkeypatch.setattr(run, "VOICE_TRANSCRIPT_PATH", transcript)
    monkeypatch.setattr(run, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(run, "MANIFEST", declared("voices/not-shipped.wav"))
    monkeypatch.setattr(run, "get_device", lambda: "cuda")
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setenv("COSYVOICE_MODEL_DIR", str(tmp_path / "model"))

    def no_synthesis(*args, **kwargs):
        raise AssertionError("synthesis started before the voice declaration was validated")

    monkeypatch.setattr(run, "synthesize_chains", no_synthesis)

    with caplog.at_level(logging.ERROR, logger="recipe"):
        assert run.main() == 1
    assert "tts.voices" in caplog.text
    assert "voices/not-shipped.wav" in caplog.text
