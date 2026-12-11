"""#184 prompt-leak gate, wired into the IndexTTS recipe's main().

The second recipe had NO gate at all — only a diagnostic transcript of the
retail sample that nothing acted on. #184 requires the shared gate in both
recipes, with the engine's own strings as needles: here that is the
annotation direction that flows verbatim into emo_text, plus the style
description and the title/author.

Same shape as the CosyVoice wiring tests: main() driven with a fake engine
(synthesize_chains stubbed) and a fake transcriber keyed by file name.
"""

import json
import math
import pathlib
import shutil
import struct
import sys
import types
import wave

# Same import bootstrap as test_indextts_helpers.py: recipe root for `run`,
# recipe/ parent for `common.*`.
RECIPE_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RECIPE_ROOT))
sys.path.insert(0, str(RECIPE_ROOT.parent))

sys.modules.pop("run", None)

import run  # noqa: E402

TITLE = "Unfinished Victory"
AUTHOR = "Arthur Bryant"
CLEAN = "The regiment moved at dawn and the town emptied out behind them."
LEAK = "His voice dropped — grief under the words, he said."
CREDIT = "Unfinished Victory by Arthur Bryant, an audiobook."


def _write_tone_wav(path: pathlib.Path, seconds: float = 0.25, sr: int = 22050) -> None:
    n = int(seconds * sr)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        frames = bytearray()
        for i in range(n):
            frames += struct.pack("<h", int(12000 * math.sin(2 * math.pi * 220.0 * i / sr)))
        w.writeframes(bytes(frames))


def _make_book(tmp_path: pathlib.Path, chapters: int = 2) -> pathlib.Path:
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    script = {
        "title": TITLE,
        "author": AUTHOR,
        "language": "en",
        "chapters": [
            {
                "chapter": n,
                "title": f"Chapter {n}",
                "segments": [{"id": f"seg-{n:03d}", "text": f"Chapter {n} text."}],
            }
            for n in range(1, chapters + 1)
        ],
    }
    (input_dir / "script.json").write_text(json.dumps(script))
    return input_dir


def _install(monkeypatch, tmp_path, transcripts, *, fail_names=(), direction=None):
    input_dir = _make_book(tmp_path)
    output_dir = tmp_path / "output"

    monkeypatch.setattr(run, "INPUT_DIR", input_dir)
    monkeypatch.setattr(run, "OUTPUT_DIR", output_dir)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LEAK_GATE_SAMPLE_SECONDS", raising=False)
    monkeypatch.setenv("TTS_MODEL_DIR", str(tmp_path / "model"))
    monkeypatch.setenv("RECIPE_PARALLEL", "1")
    monkeypatch.setattr(run, "load_tts", lambda *a, **kw: object())

    # main()'s GPU-or-fail check imports torch; synth is stubbed below.
    fake_torch = types.ModuleType("torch")
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: True, empty_cache=lambda: None)
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    calls: list[str] = []

    def fake_synthesize_chains(chains, *args, **kwargs):
        errors = {}
        for chain in chains:
            for idx, text, chain_direction, out_path, seed in chain:
                calls.append(pathlib.Path(out_path).name)
                _write_tone_wav(pathlib.Path(out_path))
                errors[idx] = None
        return errors, run._new_chain_counters()

    monkeypatch.setattr(run, "synthesize_chains", fake_synthesize_chains)
    # The direction is the needle class for this engine: pretend the
    # annotator emitted it (exactly what reaches emo_text).
    if direction is not None:
        monkeypatch.setattr(
            run, "direction_from_cues", lambda cues, max_words: direction
        )

    def fake_master_wav(src, dst, *args, **kwargs):
        pathlib.Path(dst).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    monkeypatch.setattr(run, "master_wav", fake_master_wav)
    monkeypatch.setattr(
        run, "prepend_seam_pauses", lambda wav_list, temp_dir, chapter: wav_list
    )
    monkeypatch.setattr(
        run, "crossfade_join",
        lambda paths, out, overlap: (pathlib.Path(out).parent.mkdir(parents=True, exist_ok=True),
                                     shutil.copy2(paths[0], out)),
    )
    monkeypatch.setattr(
        run, "concat_wavs",
        lambda inputs, out: (pathlib.Path(out).parent.mkdir(parents=True, exist_ok=True),
                             shutil.copy2(inputs[0], out)),
    )
    monkeypatch.setattr(run, "build_m4b_from_wav", lambda *a, **kw: pathlib.Path(a[1]).write_bytes(b"fake m4b"))
    monkeypatch.setattr(run, "wav_to_mp3", lambda src, dst, *a, **kw: pathlib.Path(dst).write_bytes(b"fake mp3"))
    monkeypatch.setattr(run, "trim_to_duration", lambda src, dst, seconds: shutil.copy2(src, dst))
    monkeypatch.setattr(run, "get_audio_duration", lambda path: 1.0)
    monkeypatch.setattr(run, "room_tone_af", lambda head, tail: "")
    monkeypatch.setattr(
        run, "acx_verdict",
        lambda path: {
            "acx_compliant": True,
            "measured": {"integrated_lufs": -19.0, "true_peak_db": -3.0, "noise_floor_db": -60.0},
            "checks": {},
        },
    )

    def fake_transcribe(path):
        key = pathlib.Path(path).name
        if key in fail_names:
            raise RuntimeError("whisper model unavailable")
        if key in transcripts:
            text = transcripts[key]
        elif key == "opening.wav":
            text = CREDIT
        else:
            text = CLEAN
        return {"text": text, "seconds_checked": 1.0, "engine": "whisper-tiny"}

    monkeypatch.setattr(run, "transcribe", fake_transcribe)
    return output_dir, calls


def test_indextts_gate_fails_when_a_chapter_narrates_the_direction(monkeypatch, tmp_path):
    output_dir, calls = _install(
        monkeypatch, tmp_path, {"chapter-002.wav": LEAK}, direction="grief under the words"
    )

    exit_code = run.main()

    assert exit_code == 1
    assert "seg-002.wav" in calls
    block = json.loads((output_dir / "qc-report.json").read_text())["prompt_leak_gate"]
    assert block["verdict"] == "leak"
    assert any(hit["class"] == "direction" for hit in block["hits"])


def test_indextts_gate_fails_closed_when_transcription_fails(monkeypatch, tmp_path):
    output_dir, _ = _install(monkeypatch, tmp_path, {}, fail_names={"chapter-001.wav"})

    exit_code = run.main()

    assert exit_code == 1
    block = json.loads((output_dir / "qc-report.json").read_text())["prompt_leak_gate"]
    assert block["verdict"] == "error"
    assert block["transcribed"] is False


def test_indextts_gate_does_not_checkpoint_the_leaking_chapter(monkeypatch, tmp_path):
    output_dir, _ = _install(
        monkeypatch, tmp_path, {"chapter-002.wav": LEAK}, direction="grief under the words"
    )

    exit_code = run.main()

    assert exit_code == 1
    checkpoint_dir = output_dir / "checkpoint"
    assert not (checkpoint_dir / "chapter-002.wav").exists()
    assert (checkpoint_dir / "chapter-001.wav").exists()


def test_indextts_gate_passes_a_clean_take(monkeypatch, tmp_path):
    output_dir, _ = _install(monkeypatch, tmp_path, {}, direction="grief under the words")

    exit_code = run.main()

    assert exit_code == 0
    block = json.loads((output_dir / "qc-report.json").read_text())["prompt_leak_gate"]
    assert block["verdict"] == "pass"
    assert block["credit"]["ok"] is True
    assert block["coverage"]["chapters_checked"] == block["coverage"]["chapters_total"] == 2
    assert block["needles"]["direction"] == 1


def test_indextts_gate_fails_an_empty_transcript(monkeypatch, tmp_path):
    # Same cert finding on this recipe: "" must not read as clean.
    output_dir, _ = _install(monkeypatch, tmp_path, {"chapter-002.wav": ""})

    exit_code = run.main()

    assert exit_code == 1
    block = json.loads((output_dir / "qc-report.json").read_text())["prompt_leak_gate"]
    assert block["verdict"] == "unverified"
    assert "no words returned" in block["error"]
    statuses = {c["where"]: c["status"] for c in block["chapters"]}
    assert statuses["chapter 2"] == "empty"


def test_indextts_gate_invalidates_an_unverified_restored_checkpoint(monkeypatch, tmp_path):
    # #18: an unverifiable RESTORED checkpoint must be dropped and re-synthesized.
    # The checkpoint outlives the attempt that wrote it (#196/#201), so a restored
    # chapter that only fails the job bricks every retry: the same checkpoint is
    # re-loaded and re-refused forever. "We could not look" is never "no leak",
    # but it is also never "ship nothing" — the chapter must be treated like a
    # failed take (drop the checkpoint, synthesize fresh), while a FRESH take that
    # cannot be verified still fails the job (see
    # test_indextts_gate_fails_an_empty_transcript).
    #
    # IndexTTS has no CHECKPOINT_DIR override (run.py:866), so the checkpoint
    # lives at OUTPUT_DIR/checkpoint. The fake transcriber keys by basename, so
    # the restored checkpoint and the fresh mastered take of the same chapter
    # number would collide — this test overrides run.transcribe with a
    # relpath-keyed fake instead (checkpoint/ vs bare name).
    checkpoint_dir = tmp_path / "output" / "checkpoint"
    checkpoint_dir.mkdir(parents=True)
    # A previous attempt checkpointed both chapters; chapter 2's take came back
    # unverifiable (the transcriber returned no words for it).
    _write_tone_wav(checkpoint_dir / "chapter-001.wav")
    _write_tone_wav(checkpoint_dir / "chapter-002.wav")

    output_dir, calls = _install(monkeypatch, tmp_path, {})

    def relpath_transcribe(path):
        p = pathlib.Path(path)
        key = f"checkpoint/{p.name}" if p.parent.name == "checkpoint" else p.name
        if key == "checkpoint/chapter-002.wav":
            text = ""
        elif key == "opening.wav":
            text = CREDIT
        else:
            text = CLEAN
        return {"text": text, "seconds_checked": 1.0, "engine": "whisper-tiny"}

    monkeypatch.setattr(run, "transcribe", relpath_transcribe)

    exit_code = run.main()

    assert exit_code == 0
    # The unverified checkpoint was dropped, so chapter 2 was re-synthesized.
    assert "seg-002.wav" in calls
    # ...and the verified chapter 1 checkpoint was still trusted.
    assert "seg-001.wav" not in calls
    block = json.loads((output_dir / "qc-report.json").read_text())["prompt_leak_gate"]
    assert block["verdict"] == "pass"
