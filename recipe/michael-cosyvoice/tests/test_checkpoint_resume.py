"""#196: a job-level retry resumes a completed chapter instead of
re-synthesizing it.

The convert recipe checkpoints each mastered chapter and, on startup, skips
chapters whose checkpoint exists. Before #196 the checkpoint directory lived
inside the recipe's own output dir (OUTPUT_DIR/checkpoint) and the worker
deletes that whole staging tree on every exit — success or failure — while the
coordinator retries under the same job_id. So a retry always re-synthesized
every chapter.

This test models the job lifecycle: attempt 1 fails after chapter 1 was
mastered and checkpointed (chapter 2's mastering blows up), the worker then
deletes its staging tree, and attempt 2 — same job, checkpoint directory under
the job's storage prefix — must synthesize only the unfinished chapter.

No torch, no engine, no ffmpeg: the engine is a fake generate_chunk, the
audio stages the assertions do not exercise are stubbed.
"""

import json
import math
import pathlib
import shutil
import struct
import sys
import types
import wave

import pytest

# Same import bootstrap as test_chunk_retry.py: recipe root for `run`,
# recipe/ parent for `common.annotation` (run.py imports it at top).
RECIPE_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RECIPE_ROOT))
sys.path.insert(0, str(RECIPE_ROOT.parent))

# Suite-order isolation: another recipe's tests may have cached a module
# named "run" — purge it so THIS recipe's run.py is imported.
sys.modules.pop("run", None)

import run  # noqa: E402


def _write_tone_wav(path: pathlib.Path, seconds: float = 0.25, sr: int = 24000) -> None:
    """Write a real (non-silent) sine WAV — the test's 'synthesized audio'."""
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


def _make_book(tmp_path: pathlib.Path, *, empty_chapter: bool = False, only_empty: bool = False) -> pathlib.Path:
    """A minimal book package with optional empty chapters."""
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    chapters = [] if only_empty else [
        {"chapter": 1, "title": "One", "segments": [{"id": "seg-000", "text": "First segment."}]},
        {"chapter": 2, "title": "Two", "segments": [{"id": "seg-001", "text": "Second segment."}]},
    ]
    if empty_chapter or only_empty:
        chapters.append(
            {"chapter": 3, "title": "Empty", "segments": [{"id": "seg-002", "text": "   "}]}
        )
    script = {
        "title": "Test Book",
        "author": "Test Author",
        "language": "en",
        "chapters": chapters,
    }
    (input_dir / "script.json").write_text(json.dumps(script))
    return input_dir


def _fake_m4b_bytes(titles: tuple[str, ...] = ("Opening Credits", "Chapter One", "Chapter Two", "Closing Credits")) -> bytes:
    """A structurally real M4B for the stubbed packaging step (#185)."""
    from common import mp4

    def box(type_: bytes, *parts: bytes) -> bytes:
        body = b"".join(parts)
        return struct.pack(">I", 8 + len(body)) + type_ + body

    def full_box(type_: bytes, body: bytes = b"") -> bytes:
        return box(type_, b"\x00\x00\x00\x00" + body)

    ftyp = box(b"ftyp", b"M4B " + b"\x00\x00\x00\x00" + b"M4B ")
    mvhd = full_box(b"mvhd", b"\x00" * 8 + struct.pack(">I", 1000) + struct.pack(">I", 4000))
    chpl = mp4.chpl_payload(
        [{"start_ms": i * 1000, "title": title} for i, title in enumerate(titles)]
    )
    hdlr = full_box(b"hdlr", b"\x00" * 4 + b"text" + b"\x00" * 12)
    stsz = full_box(b"stsz", struct.pack(">I", 0) + struct.pack(">I", len(titles)))
    trak = box(b"trak", box(b"mdia", hdlr, box(b"minf", box(b"stbl", stsz))))
    meta_hdlr = bytes.fromhex(
        "0000002168646c72" "00000000" "00000000" "6d646972" "6170706c"
        "00000000" "00000000" "00"
    )
    udta = box(b"udta", full_box(b"meta", meta_hdlr + box(b"ilst", mp4.stik_entry(2))))
    return ftyp + box(b"moov", mvhd, chpl, trak, udta) + box(b"mdat", b"\x00" * 32)


def _install_fakes(monkeypatch, tmp_path, state, *, empty_chapter: bool = False, only_empty: bool = False):
    """Fake engine + stubbed audio stages; returns (output_dir, call log).

    `state["fail_on_master"]` is a 1-based master_wav call number that raises
    (the forced job-level failure); None never fails.
    """
    input_dir = _make_book(tmp_path, empty_chapter=empty_chapter, only_empty=only_empty)
    output_dir = tmp_path / "output"

    monkeypatch.setattr(run, "INPUT_DIR", input_dir)
    monkeypatch.setattr(run, "OUTPUT_DIR", output_dir)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setenv("RECIPE_PRIMING", "0")
    monkeypatch.setattr(run, "get_device", lambda: "cuda")
    monkeypatch.setenv("COSYVOICE_MODEL_DIR", str(tmp_path / "model"))
    monkeypatch.setenv("RECIPE_PARALLEL", "1")
    monkeypatch.setattr(run, "load_tts", lambda model_dir, flags: object())

    # _run_chain imports torch/torchaudio for the post-render priming load;
    # the test venv has no torch, so inject the minimal fakes.
    fake_torch = types.ModuleType("torch")
    fake_torch.float32 = "float32"
    fake_torch.tensor = lambda *a, **kw: None
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: False, empty_cache=lambda: None)
    fake_torchaudio = types.ModuleType("torchaudio")

    class _FakeSamples:
        def squeeze(self, dim):
            return self

        def tolist(self):
            return [0.0] * 100

    fake_torchaudio.load = lambda path: (_FakeSamples(), 24000)
    fake_torchaudio.save = lambda *a, **kw: None
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "torchaudio", fake_torchaudio)

    calls: list[str] = []

    def fake_generate_chunk(model, text, output_wav, instruct, seed, prime_wav=None, prime_text=None):
        calls.append(output_wav.name)
        _write_tone_wav(output_wav)

    monkeypatch.setattr(run, "generate_chunk", fake_generate_chunk)

    def fake_master_wav(src, dst):
        state["master_calls"] += 1
        if state["fail_on_master"] == state["master_calls"]:
            raise RuntimeError("forced job failure after chapter checkpoints (#196 test)")
        pathlib.Path(dst).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    monkeypatch.setattr(run, "master_wav", fake_master_wav)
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
    def fake_build_m4b(wav_path, m4b_path, *args, **kwargs):
        """Write a parseable container: run.main() measures the M4B (#185).

        The builder itself is stubbed, so this stands in for it — a real
        brand/stik/chpl/track shape rather than bytes the report cannot read.
        """
        m4b_path = pathlib.Path(m4b_path)
        m4b_path.parent.mkdir(parents=True, exist_ok=True)
        m4b_path.write_bytes(_fake_m4b_bytes())

    monkeypatch.setattr(run, "build_m4b_from_wav", fake_build_m4b)
    monkeypatch.setattr(run, "wav_to_mp3", lambda src, dst: pathlib.Path(dst).write_bytes(b"fake mp3"))
    monkeypatch.setattr(run, "trim_to_duration", lambda src, dst, seconds: shutil.copy2(src, dst))
    monkeypatch.setattr(run, "get_audio_duration", lambda path: 1.0)
    monkeypatch.setattr(
        run, "acx_verdict",
        lambda path: {
            "acx_compliant": True,
            "measured": {"integrated_lufs": -19.0, "true_peak_db": -3.0, "noise_floor_db": -60.0},
            "checks": {},
        },
    )
    # #184: the gate transcribes through run.transcribe. This book's own
    # title/author must come back in the opening credits; every chapter is
    # clean narration (the gate is not what this test is about).
    def fake_transcribe(path):
        name = pathlib.Path(path).name
        text = "Test Book by Test Author, an audiobook." if name == "opening.wav" else "Clean narration."
        return {"text": text, "seconds_checked": 1.0, "engine": "whisper-tiny"}

    monkeypatch.setattr(run, "transcribe", fake_transcribe)
    return output_dir, calls


def test_job_level_retry_resumes_checkpointed_chapter(monkeypatch, tmp_path):
    # The job's own storage prefix (audio/{job_id}/) — outside the staging
    # tree the worker deletes. The worker hands this to the recipe as
    # CHECKPOINT_DIR.
    checkpoint_dir = tmp_path / "service" / "audio" / "job-196" / "checkpoint"
    monkeypatch.setenv("CHECKPOINT_DIR", str(checkpoint_dir))

    state = {"master_calls": 0, "fail_on_master": 2}
    output_dir, calls = _install_fakes(monkeypatch, tmp_path, state)

    # === Attempt 1: chapter 1 is mastered and checkpointed; chapter 2's
    # mastering fails, so the job fails.
    with pytest.raises(RuntimeError, match="forced job failure"):
        run.main()

    assert (checkpoint_dir / "chapter-001.wav").exists(), (
        "chapter 1's mastered WAV must be checkpointed under the job prefix"
    )
    assert not (output_dir / "checkpoint").exists(), (
        "checkpoints must not live inside the staging output tree"
    )
    first_attempt_calls = list(calls)

    # === The worker deletes its staging tree on the failed attempt (this is
    # the whole bug: on main the checkpoint is destroyed here).
    shutil.rmtree(output_dir, ignore_errors=True)
    del calls[:]

    # === Attempt 2: same job, same checkpoint dir; the retry must resume
    # chapter 1 rather than synthesize it again.
    state["fail_on_master"] = None
    exit_code = run.main()

    assert "seg-000.wav" in first_attempt_calls
    assert exit_code == 0
    assert "seg-000.wav" not in calls, "chapter 1 was re-synthesized on the retry"
    assert "seg-001.wav" in calls, "the unfinished chapter must be synthesized"
    # Both chapters are in the retried output, so the resume fed the assembly.
    assert (output_dir / "mp3" / "chapter-001.mp3").exists()
    assert (output_dir / "mp3" / "chapter-002.mp3").exists()


def test_all_empty_chapter_is_skipped_before_mastering(monkeypatch, tmp_path, caplog):
    state = {"master_calls": 0, "fail_on_master": None}
    output_dir, calls = _install_fakes(monkeypatch, tmp_path, state, empty_chapter=True)

    assert run.main() == 0
    assert "seg-002.wav" not in calls
    assert (output_dir / "mp3" / "chapter-001.mp3").exists()
    assert (output_dir / "mp3" / "chapter-002.mp3").exists()
    assert not (output_dir / "mp3" / "chapter-003.mp3").exists()
    assert "empty" in caplog.text.lower()


def test_book_with_only_empty_chapters_fails_cleanly(monkeypatch, tmp_path, caplog):
    state = {"master_calls": 0, "fail_on_master": None}
    _install_fakes(monkeypatch, tmp_path, state, only_empty=True)

    assert run.main() == 1
    assert "No chapters were generated" in caplog.text