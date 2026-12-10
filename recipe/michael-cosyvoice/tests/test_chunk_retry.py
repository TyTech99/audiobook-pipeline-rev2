"""Regression tests for #182: failed chunks retry up to 3 attempts, and
when all attempts fail the JOB FAILS — no silence fallback.

The old behavior papered over per-chunk failures with 1s silence wavs and
shipped audiobooks with holes in them. The contract now:

  1. every chunk gets up to TTS_CHUNK_ATTEMPTS (3) attempts;
  2. a chunk that fails all attempts fails the job: main() returns 1 and
     names the failed segment ids in the log; no silence wav is written;
  3. failed CREDITS segments count in failed_segments too.

No torch, no engine, no model weights: main() is driven with a fake
generate_chunk; the failure gate fires before anything heavy runs.
"""

import json
import logging
import math
import pathlib
import struct
import sys
import types
import wave

# Same import bootstrap as test_recipe_helpers.py: recipe root for `run`,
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
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        frames = bytearray()
        for i in range(n):
            frames += struct.pack("<h", int(12000 * math.sin(2 * math.pi * 220.0 * i / sr)))
        w.writeframes(bytes(frames))


def _make_book(tmp_path: pathlib.Path) -> pathlib.Path:
    """A minimal book package: two chapters, one segment each."""
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    script = {
        "title": "Test Book",
        "author": "Test Author",
        "language": "en",
        "chapters": [
            {"chapter": 1, "title": "One", "segments": [{"id": "seg-000", "text": "First segment."}]},
            {"chapter": 2, "title": "Two", "segments": [{"id": "seg-001", "text": "Second segment."}]},
        ],
    }
    (input_dir / "script.json").write_text(json.dumps(script))
    return input_dir


def _drive_main(monkeypatch, tmp_path, fail_names: set[str]):
    """Drive run.main() with a fake engine; record every generate_chunk call.

    Chunks whose wav name is in fail_names raise RuntimeError on EVERY
    attempt (deterministic failure); healthy chunks get a tone WAV.
    Returns (exit_code, generate_chunk call names, captured log text).
    """
    input_dir = _make_book(tmp_path)
    output_dir = tmp_path / "output"

    monkeypatch.setattr(run, "INPUT_DIR", input_dir)
    monkeypatch.setattr(run, "OUTPUT_DIR", output_dir)
    # Annotation off; GPU-or-fail gate passed; no HF download; in-process
    # chains (n_parallel=1 -> no multiprocessing spawn).
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    # Priming off: the test is about retry, and priming would drag the
    # torch/torchaudio save path in for no reason.
    monkeypatch.setenv("RECIPE_PRIMING", "0")
    monkeypatch.setattr(run, "get_device", lambda: "cuda")
    monkeypatch.setenv("COSYVOICE_MODEL_DIR", str(tmp_path / "model"))
    monkeypatch.setenv("RECIPE_PARALLEL", "1")
    monkeypatch.setattr(run, "load_tts", lambda model_dir, flags: object())

    # _run_chain imports torch/torchaudio for the post-render priming load.
    # The test venv has no torch — inject minimal fakes so the chain runs
    # without the engine.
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
        if output_wav.name in fail_names:
            raise RuntimeError("forced chunk failure (#182 test)")
        _write_tone_wav(output_wav)

    monkeypatch.setattr(run, "generate_chunk", fake_generate_chunk)

    records: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.ERROR:
                records.append(record.getMessage())

    handler = _Capture()
    logger = logging.getLogger("recipe")
    logger.addHandler(handler)
    try:
        exit_code = run.main()
    finally:
        logger.removeHandler(handler)

    return exit_code, calls, "\n".join(records)


def test_failed_chunk_retries_three_times_then_fails_job(monkeypatch, tmp_path):
    # seg-000.wav fails on every attempt; seg-001.wav is healthy.
    exit_code, calls, report = _drive_main(monkeypatch, tmp_path, {"seg-000.wav"})

    # 1. The job fails — the silence fallback is gone.
    assert exit_code == 1
    # 2. Exactly TTS_CHUNK_ATTEMPTS (3) attempts for the failing chunk,
    #    one for the healthy one.
    seg0_attempts = [c for c in calls if c == "seg-000.wav"]
    assert len(seg0_attempts) == run.TTS_CHUNK_ATTEMPTS == 3
    assert [c for c in calls if c == "seg-001.wav"] == ["seg-001.wav"]
    # 3. The failure report names the failed segment ids — and only those.
    assert "seg-000" in report
    assert "seg-001" not in report
    # 4. No silence in the output: the failing chunk's wav was never
    #    written (the fake engine only raises) and no silence placeholder
    #    exists anywhere in the tree.
    assert not list(tmp_path.rglob("seg-000*.wav"))
    assert not any(
        p.name.endswith(".wav") and p.stat().st_size < 24000 * 2 * 0.1  # < 0.1s of 16-bit mono
        for p in tmp_path.rglob("*.wav")
    )


def test_failed_credits_count_in_failed_segments(monkeypatch, tmp_path):
    # The closing credits fail on every attempt. Old behavior: a warning
    # plus 2s of silence and a shipped job. New behavior: the credits
    # failure counts in failed_segments and fails the job (#182).
    exit_code, calls, report = _drive_main(monkeypatch, tmp_path, {"closing.wav"})

    assert calls.count("closing.wav") == run.TTS_CHUNK_ATTEMPTS == 3
    assert exit_code == 1
    # The credits segment is reported as a failed segment (not just a
    # warning) — it counts toward the job's failure.
    assert "closing" in report