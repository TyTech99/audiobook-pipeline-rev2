"""#183: the ACX verdict must measure the shipped deliverable, not the
pre-encode WAV.

The recipe synthesizes chapters, masters them, concatenates ``full.wav``,
encodes the shipped M4B (AAC) and MP3s — and only then measures. When the
verdict measures ``full.wav``, the numbers in ``qc-report.json`` describe an
intermediate nobody hears: the lossy encode inside the shipped container can
move integrated loudness and true peak across the ACX window, and the report
still says compliant.

These tests run the recipe's real ``main()`` QC path with a real ffmpeg-built
M4B whose shipped audio is hot (out of the ACX window) while the pre-encode
WAV is in-window. The verdict must then fail — and the report must record
which file was measured.

No torch, no engine: the engine is a fake generate_chunk; the audio stages
are real ffmpeg where the verdict reads them (M4B encode, loudnorm, astats).
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import sys
import types

import pytest

RECIPE_ROOT = pathlib.Path(__file__).resolve().parents[2]  # <repo>/recipe
sys.path.insert(0, str(RECIPE_ROOT / "michael-cosyvoice"))
sys.path.insert(0, str(RECIPE_ROOT))
sys.modules.pop("run", None)

import run  # noqa: E402

CHAPTERS = [
    {"start_ms": 0, "end_ms": 2000, "title": "Opening Credits"},
    {"start_ms": 2000, "end_ms": 4000, "title": "Chapter One"},
    {"start_ms": 4000, "end_ms": 6000, "title": "Closing Credits"},
]

# The pre-encode WAV this fixture feeds to the verdict is a 440 Hz sine with
# a 2 s silence gap: measured in-window (I=-22.1 LUFS, TP=-18.1 dBTP,
# floor=-inf dB). The shipped M4B encodes a +12 dB variant of it, so the
# shipped bytes land out-of-window (I≈-10 LUFS) — the divergence #183 is about.
WAV_FILTER = "atrim=0:4,apad=pad_dur=2"
HOT_VOLUME_DB = 12


def _ffmpeg_available() -> bool:
    return bool(shutil.which("ffmpeg"))


def _write_wav(path: pathlib.Path, seconds: float = 6, sr: int = 44100) -> None:
    """A real sine WAV with a silence gap — in the ACX window as measured."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={sr}:duration={seconds}",
            "-af", WAV_FILTER, "-ac", "1", "-ar", str(sr), str(path),
        ],
        check=True,
    )


def _make_book(tmp_path: pathlib.Path) -> pathlib.Path:
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    script = {
        "title": "Test Book",
        "author": "Test Author",
        "language": "en",
        "chapters": [
            {"chapter": 1, "title": "One", "segments": [{"id": "seg-000", "text": "First segment."}]},
        ],
    }
    (input_dir / "script.json").write_text(json.dumps(script))
    return input_dir


def _run_job(tmp_path: pathlib.Path, *, hot: bool):
    """Run the recipe's real main() with a real shipped M4B.

    hot=True encodes the M4B from a +12 dB variant of the pre-encode WAV, so
    the shipped bytes are out of the ACX window while the WAV is in it (the
    #183 divergence). hot=False encodes the WAV itself — a compliant ship.
    """
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    mp = pytest.MonkeyPatch()
    try:
        output_dir = _install_fakes(mp, tmp_path, work, hot=hot)
        exit_code = run.main()
    finally:
        mp.undo()

    report_path = output_dir / "qc-report.json"
    assert report_path.exists(), "main() must write qc-report.json"
    report = json.loads(report_path.read_text())
    return report, output_dir, exit_code


def _install_fakes(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, work: pathlib.Path, *, hot: bool):
    """Fake engine + stubbed audio stages; real ffmpeg for the shipped M4B.

    The M4B builder encodes a +12 dB variant of the pre-encode WAV, so the
    shipped container's loudness diverges from the WAV the verdict would
    otherwise measure.
    """
    input_dir = _make_book(tmp_path)
    output_dir = tmp_path / "output"

    monkeypatch.setattr(run, "INPUT_DIR", input_dir)
    monkeypatch.setattr(run, "OUTPUT_DIR", output_dir)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setenv("RECIPE_PRIMING", "0")
    monkeypatch.setenv("COSYVOICE_MODEL_DIR", str(tmp_path / "model"))
    monkeypatch.setenv("RECIPE_PARALLEL", "1")
    monkeypatch.setattr(run, "get_device", lambda: "cuda")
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

    def fake_generate_chunk(model, text, output_wav, instruct, seed, prime_wav=None, prime_text=None):
        _write_wav(pathlib.Path(output_wav))

    monkeypatch.setattr(run, "generate_chunk", fake_generate_chunk)
    monkeypatch.setattr(
        run, "master_wav",
        lambda src, dst: (pathlib.Path(dst).parent.mkdir(parents=True, exist_ok=True),
                          shutil.copy2(src, dst)),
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

    real_build_m4b = run.build_m4b_from_wav

    def hot_build_m4b(wav_path, m4b_path, *args, **kwargs):
        """Real encode. With hot=True the source is a +12 dB variant of the
        pre-encode WAV, so the shipped M4B is out of the ACX window while the
        WAV is in it (#183)."""
        wav_path = pathlib.Path(wav_path)
        m4b_path = pathlib.Path(m4b_path)
        if hot:
            hot_src = work / "hot-source.wav"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(wav_path), "-af", f"volume={HOT_VOLUME_DB}dB",
                    "-ac", "1", "-ar", "44100", str(hot_src),
                ],
                check=True,
            )
            wav_path = hot_src
        real_build_m4b(wav_path, m4b_path, *args, **kwargs)

    monkeypatch.setattr(run, "build_m4b_from_wav", hot_build_m4b)
    monkeypatch.setattr(
        run, "wav_to_mp3",
        lambda src, dst: (pathlib.Path(dst).parent.mkdir(parents=True, exist_ok=True),
                          pathlib.Path(dst).write_bytes(b"fake mp3")),
    )
    monkeypatch.setattr(
        run, "trim_to_duration",
        lambda src, dst, seconds: (pathlib.Path(dst).parent.mkdir(parents=True, exist_ok=True),
                                   shutil.copy2(src, dst)),
    )
    monkeypatch.setattr(run, "get_audio_duration", lambda path: 1.0)
    # Post-#204 leak gate: `prompt_leak_check` is gone; the gates now call
    # `transcribe` (whisper I/O) and judge with the pure leak_gate module.
    # Stub the transcription seam so the real gate_audio/gate_credit run
    # without whisper. Chapter and retail audio are judged with the FULL
    # needle set (title/author included), so their fake transcript narrates
    # none of them; the opening credits are judged without the identity
    # needles but judge_credit requires the title/author to be heard, so
    # that one reads them ("Test Book" by "Test Author").
    def fake_transcribe(path):
        text = "Test Book, by Test Author." if pathlib.Path(path).name == "opening.wav" else (
            "This is the narrated story of the quiet morning. "
            "The sun rose over the hills and the day began gently."
        )
        return {"text": text, "seconds_checked": 0.0, "engine": "fake"}

    monkeypatch.setattr(run, "transcribe", fake_transcribe)
    return output_dir


@pytest.fixture(scope="module")
def job(tmp_path_factory):
    """Run the recipe's main() once with a real shipped M4B; return (report, output_dir, exit_code).

    The pre-encode WAV is in-window; the shipped M4B encodes a +12 dB variant,
    so the shipped bytes are out-of-window. The verdict must measure the
    shipped file and say so.
    """
    if not _ffmpeg_available():
        pytest.skip("ffmpeg is required to build and measure a real M4B")
    return _run_job(tmp_path_factory.mktemp("acx-shipped"), hot=True)


@pytest.fixture(scope="module")
def compliant_job(tmp_path_factory):
    """The same job with a compliant ship: the M4B encodes the in-window WAV
    itself. The verdict must still pass — the fix must not always fail."""
    if not _ffmpeg_available():
        pytest.skip("ffmpeg is required to build and measure a real M4B")
    return _run_job(tmp_path_factory.mktemp("acx-compliant"), hot=False)


def test_the_fixture_ships_an_out_of_window_m4b(job):
    """Guard the fixture itself: the divergence #183 is about must be real.

    The pre-encode WAV is built in-window (440 Hz sine + silence gap:
    I=-22.1 LUFS, TP=-18.1 dBTP, floor=-inf dB, verified with ffmpeg);
    the shipped M4B encodes a +12 dB variant of it.
    """
    _, output_dir, _ = job
    m4b = output_dir / "m4b" / "audiobook.m4b"
    assert m4b.exists(), "the job must ship an M4B"

    shipped_loud = run.measure_loudness(m4b)
    assert shipped_loud["integrated_lufs"] is not None
    assert shipped_loud["integrated_lufs"] > -18.0, (
        "fixture guard: the shipped M4B must be out of the ACX window, "
        f"measured {shipped_loud['integrated_lufs']} LUFS"
    )


def test_the_verdict_fails_on_the_shipped_file_not_the_wav(job):
    """#183: measuring the pre-encode WAV hides a non-compliant ship."""
    report, _, _ = job
    assert report["acx_compliant"] is False, (
        "the shipped M4B is out of the ACX window; the verdict measured the "
        "in-window pre-encode WAV instead of the shipped file"
    )


def test_the_report_records_which_file_was_measured(job):
    """#183: qc-report.json must name the measured file, not just a boolean."""
    report, output_dir, _ = job
    measured = report.get("acx_measured_file")
    assert measured, "qc-report.json must record which file was measured"
    assert pathlib.Path(measured).name == "audiobook.m4b"
    assert (output_dir / "m4b" / "audiobook.m4b").exists()


def test_the_report_records_the_measured_values_of_the_shipped_file(job):
    """#183: the measured values must come from the shipped bytes."""
    report, output_dir, _ = job
    measurements = report["acx_measurements"]
    m4b = output_dir / "m4b" / "audiobook.m4b"
    shipped = run.measure_loudness(m4b)
    assert measurements["integrated_lufs"] is not None
    assert measurements["integrated_lufs"] == pytest.approx(shipped["integrated_lufs"], abs=0.5)
    assert measurements["true_peak_db"] == pytest.approx(shipped["true_peak_db"], abs=0.5)


def test_a_compliant_ship_still_passes(compliant_job):
    """The fix must not always fail: a compliant shipped M4B stays compliant,
    and the report still names the measured file."""
    report, output_dir, _ = compliant_job
    assert report["acx_compliant"] is True, (
        f"a compliant shipped M4B must pass; got {report['acx_measurements']}"
    )
    assert report["acx_measured_file"] == str(output_dir / "m4b" / "audiobook.m4b")
