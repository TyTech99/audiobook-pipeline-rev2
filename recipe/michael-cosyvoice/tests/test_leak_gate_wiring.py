"""#184 prompt-leak gate, wired into the CosyVoice recipe's main().

The gate has to do four things the old #114 check did not (issue #184):

  1. cover the whole book — a leak in chapter 3 of 3 fails the job;
  2. fail CLOSED — a transcriber error fails the job, never passes;
  3. build its needles from the strings this run used (the declared style,
     the title/author), not a four-phrase constant;
  4. gate BEFORE the chapter is checkpointed, and gate a RESTORED checkpoint
     before trusting it — otherwise the retry ships the leak the first
     attempt caught.

No torch, no engine, no whisper: main() is driven with a fake generate_chunk
and a fake transcriber (the gate's I/O seam). The transcriber is keyed by
file name, so "chapter-003.wav leaks" is one dict entry.

Mutation check (each test must FAIL with the gate removed, and the two
ordering tests must fail with the checkpoint validation / pre-checkpoint
gating removed) is recorded in the PR description.
"""

import json
import math
import pathlib
import shutil
import struct
import sys
import types
import wave

# Same import bootstrap as test_checkpoint_resume.py: recipe root for `run`,
# recipe/ parent for `common.*`.
RECIPE_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RECIPE_ROOT))
sys.path.insert(0, str(RECIPE_ROOT.parent))

# Suite-order isolation: another recipe's tests may have cached "run".
sys.modules.pop("run", None)

import run  # noqa: E402

TITLE = "Unfinished Victory"
AUTHOR = "Arthur Bryant"
CLEAN = "The regiment moved at dawn and the town emptied out behind them."
LEAK = "You are a helpful assistant. The regiment moved at dawn."
CREDIT = "Unfinished Victory by Arthur Bryant, an audiobook."
NOIR_LINE = "A detective narrating a rainy night case file, he said, and waited."


def _write_tone_wav(path: pathlib.Path, seconds: float = 0.25, sr: int = 24000) -> None:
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


def _make_book(tmp_path: pathlib.Path, chapters: int = 3) -> pathlib.Path:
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


def _key(path) -> str:
    """Fake-transcriber key: checkpoints and mastered files share a name."""
    p = pathlib.Path(path)
    return f"checkpoint/{p.name}" if p.parent.name == "checkpoint" else p.name


def _install(monkeypatch, tmp_path, transcripts, *, fail_names=(), seconds_checked=1.0):
    """Fake engine + stubbed audio stages + a fake transcriber.

    `transcripts` maps a transcriber key (`_key`) to the text whisper "heard";
    anything unlisted is clean narration, and the opening credits default to
    the correct credit line.
    """
    input_dir = _make_book(tmp_path)
    output_dir = tmp_path / "output"

    monkeypatch.setattr(run, "INPUT_DIR", input_dir)
    monkeypatch.setattr(run, "OUTPUT_DIR", output_dir)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LEAK_GATE_SAMPLE_SECONDS", raising=False)
    monkeypatch.setenv("RECIPE_PRIMING", "0")
    monkeypatch.setattr(run, "get_device", lambda: "cuda")
    monkeypatch.setenv("COSYVOICE_MODEL_DIR", str(tmp_path / "model"))
    monkeypatch.setenv("RECIPE_PARALLEL", "1")
    monkeypatch.setattr(run, "load_tts", lambda model_dir, flags: object())

    # _run_chain imports torch/torchaudio for the post-render priming load.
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
    monkeypatch.setattr(run, "build_m4b_from_wav", lambda *args, **kw: pathlib.Path(args[1]).write_bytes(b"fake m4b"))
    # #185: main() reads the shipped M4B's claims back; the builder is
    # stubbed above, so stand in for the measurement too.
    monkeypatch.setattr(
        run, "m4b_report",
        lambda path: {"ftyp_major_brand": "M4B", "stik": 2, "chapter_count": 3},
    )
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

    def fake_transcribe(path):
        key = _key(path)
        if key in fail_names:
            raise RuntimeError("whisper model unavailable")
        if key in transcripts:
            text = transcripts[key]
        elif key == "opening.wav":
            text = CREDIT
        else:
            text = CLEAN
        seconds = seconds_checked.get(key, 1.0) if isinstance(seconds_checked, dict) else seconds_checked
        return {"text": text, "seconds_checked": seconds, "engine": "whisper-tiny"}

    monkeypatch.setattr(run, "transcribe", fake_transcribe)
    return output_dir, calls


def _qc(output_dir: pathlib.Path) -> dict:
    return json.loads((output_dir / "qc-report.json").read_text())


def test_prompt_leak_gate_fails_on_leak_later_in_the_book(monkeypatch, tmp_path):
    output_dir, calls = _install(monkeypatch, tmp_path, {"chapter-003.wav": LEAK})

    exit_code = run.main()

    assert exit_code == 1
    block = _qc(output_dir)["prompt_leak_gate"]
    assert block["verdict"] == "leak"
    assert block["where"] == "chapter 3"
    assert block["hits"][0]["class"] == "system"
    # It really did reach chapter 3 — the leak was found late in the book,
    # not by re-hearing the front of it.
    assert "seg-003.wav" in calls


def test_prompt_leak_gate_fails_closed_when_transcription_fails(monkeypatch, tmp_path):
    output_dir, _ = _install(
        monkeypatch, tmp_path, {}, fail_names={"chapter-001.wav"}
    )

    exit_code = run.main()

    assert exit_code == 1
    block = _qc(output_dir)["prompt_leak_gate"]
    assert block["verdict"] == "error"
    assert block["transcribed"] is False
    assert "whisper model unavailable" in block["error"]


def test_prompt_leak_gate_needles_follow_the_declared_style(monkeypatch, tmp_path):
    # PERFORMANCE_STYLE=noir-mystery: the declared style line is a needle, so
    # a take that narrates it fails — the #114 constant never knew this line.
    monkeypatch.setenv("PERFORMANCE_STYLE", "noir-mystery")
    output_dir, _ = _install(monkeypatch, tmp_path, {"chapter-002.wav": NOIR_LINE})

    exit_code = run.main()

    assert exit_code == 1
    block = _qc(output_dir)["prompt_leak_gate"]
    assert block["verdict"] == "leak"
    assert any(hit["class"] == "style" for hit in block["hits"])


def test_prompt_leak_gate_does_not_checkpoint_the_leaking_chapter(monkeypatch, tmp_path):
    checkpoint_dir = tmp_path / "service" / "audio" / "job-184" / "checkpoint"
    monkeypatch.setenv("CHECKPOINT_DIR", str(checkpoint_dir))
    output_dir, _ = _install(monkeypatch, tmp_path, {"chapter-002.wav": LEAK})

    exit_code = run.main()

    assert exit_code == 1
    # The leaking chapter is NOT checkpointed: the retry must re-synthesize it.
    assert not (checkpoint_dir / "chapter-002.wav").exists()
    # Chapter 1 passed the gate first and was checkpointed — the ordering is
    # "gate, then checkpoint", not "checkpoint nothing".
    assert (checkpoint_dir / "chapter-001.wav").exists()


def test_prompt_leak_gate_invalidates_a_leaking_restored_checkpoint(monkeypatch, tmp_path):
    checkpoint_dir = tmp_path / "service" / "audio" / "job-184" / "checkpoint"
    checkpoint_dir.mkdir(parents=True)
    # A previous attempt checkpointed two chapters; chapter 2's take narrates
    # the prompt.
    _write_tone_wav(checkpoint_dir / "chapter-001.wav")
    _write_tone_wav(checkpoint_dir / "chapter-002.wav")
    monkeypatch.setenv("CHECKPOINT_DIR", str(checkpoint_dir))

    output_dir, calls = _install(
        monkeypatch,
        tmp_path,
        {"checkpoint/chapter-002.wav": LEAK, "chapter-002.wav": CLEAN},
    )

    exit_code = run.main()

    assert exit_code == 0
    # The leaking checkpoint was dropped, so chapter 2 was re-synthesized.
    assert "seg-002.wav" in calls
    # ...and the clean chapter 1 checkpoint was still trusted.
    assert "seg-001.wav" not in calls
    block = _qc(output_dir)["prompt_leak_gate"]
    assert block["verdict"] == "pass"
    assert block["coverage"]["chapters_checked"] == block["coverage"]["chapters_total"] == 3


def test_prompt_leak_gate_invalidates_an_unverified_restored_checkpoint(monkeypatch, tmp_path):
    # #18: an unverifiable RESTORED checkpoint must be dropped and re-synthesized.
    # The checkpoint outlives the attempt that wrote it (#196/#201), so a restored
    # chapter that only fails the job bricks every retry: the same checkpoint is
    # re-loaded and re-refused forever. "We could not look" is never "no leak",
    # but it is also never "ship nothing" — the chapter must be treated like a
    # failed take (drop the checkpoint, synthesize fresh), while a FRESH take that
    # cannot be verified still fails the job (see
    # test_prompt_leak_gate_fails_an_empty_transcript).
    checkpoint_dir = tmp_path / "service" / "audio" / "job-184" / "checkpoint"
    checkpoint_dir.mkdir(parents=True)
    # A previous attempt checkpointed two chapters; chapter 2's take came back
    # unverifiable (the transcriber returned no words for it).
    _write_tone_wav(checkpoint_dir / "chapter-001.wav")
    _write_tone_wav(checkpoint_dir / "chapter-002.wav")
    monkeypatch.setenv("CHECKPOINT_DIR", str(checkpoint_dir))

    output_dir, calls = _install(
        monkeypatch,
        tmp_path,
        {"checkpoint/chapter-002.wav": "", "chapter-002.wav": CLEAN},
    )

    exit_code = run.main()

    assert exit_code == 0
    # The unverified checkpoint was dropped, so chapter 2 was re-synthesized.
    assert "seg-002.wav" in calls
    # ...and the verified chapter 1 checkpoint was still trusted.
    assert "seg-001.wav" not in calls
    block = _qc(output_dir)["prompt_leak_gate"]
    assert block["verdict"] == "pass"


def test_prompt_leak_gate_fails_a_garbled_credit_line(monkeypatch, tmp_path):
    output_dir, _ = _install(
        monkeypatch,
        tmp_path,
        {"opening.wav": "I'm Tradoop Try and High T.A.S.T.A.M. T.A.S. Book"},
    )

    exit_code = run.main()

    assert exit_code == 1
    block = _qc(output_dir)["prompt_leak_gate"]
    assert block["verdict"] == "leak"
    assert block["where"] == "opening credits"
    assert block["credit"]["ok"] is False


def test_prompt_leak_gate_passes_a_clean_take(monkeypatch, tmp_path):
    # Negative control: a gate that fails everything is as useless as one
    # that passes everything. Coverage must be declared and complete.
    output_dir, _ = _install(monkeypatch, tmp_path, {})

    exit_code = run.main()

    assert exit_code == 0
    qc = _qc(output_dir)
    block = qc["prompt_leak_gate"]
    assert block["verdict"] == "pass"
    assert block["credit"]["ok"] is True
    assert block["needles"]["system"] >= 1
    assert block["needles"]["title"] == 1
    assert block["coverage"]["chapters_checked"] == 3
    assert block["coverage"]["chapters_total"] == 3
    assert block["coverage"]["audio_checked_s"] == block["coverage"]["audio_total_s"] == 3.0
    assert block["coverage"]["sample_seconds"] == 0
    assert block["coverage"]["retail_sample_checked_s"] == 1.0
    assert qc["total_chapters"] == 3


def test_prompt_leak_gate_fails_an_empty_transcript(monkeypatch, tmp_path):
    # Cert finding: whisper returning "" made the chapter "pass" — exit 0 and
    # 3/3 coverage, so the QC report claimed a chapter was heard when no word
    # came back. Unverified must never read as clean.
    output_dir, _ = _install(monkeypatch, tmp_path, {"chapter-002.wav": ""})

    exit_code = run.main()

    assert exit_code == 1
    qc = _qc(output_dir)
    block = qc["prompt_leak_gate"]
    assert block["verdict"] == "unverified"
    assert block["transcribed"] is True
    assert "could not verify" in block["error"].lower()
    assert "no words" in block["error"].lower()
    assert block["coverage"]["chapters_checked"] < block["coverage"]["chapters_total"]
    # Per-chapter verification is written down: chapter 2 is empty, chapter 1
    # was heard.
    statuses = {c["where"]: c["status"] for c in block["chapters"]}
    assert statuses["chapter 2"] == "empty"
    assert statuses["chapter 1"] == "verified"
    assert "min_words_per_second" in block["verification"]


def test_prompt_leak_gate_fails_a_transcript_too_short_for_the_audio(monkeypatch, tmp_path):
    # Ten minutes of audio, a dozen words back: the take or the transcriber is
    # broken. The density floor is 25x below normal narration, so only broken
    # audio trips it.
    output_dir, _ = _install(
        monkeypatch,
        tmp_path,
        {"chapter-003.wav": "a dozen words only and nothing else follows after the first"},
        seconds_checked={"chapter-003.wav": 600.0},
    )

    exit_code = run.main()

    assert exit_code == 1
    qc = _qc(output_dir)
    block = qc["prompt_leak_gate"]
    assert block["verdict"] == "unverified"
    assert "only 11 words in 600s" in block["error"]
    statuses = {c["where"]: c["status"] for c in block["chapters"]}
    assert statuses["chapter 3"] == "sparse"
    assert statuses["chapter 1"] == "verified"


def test_prompt_leak_gate_reports_every_chapter_verified(monkeypatch, tmp_path):
    # Negative control for the new rule: a clean, plausibly-worded take stays
    # verified chapter by chapter, so the rule cannot fail a good book.
    output_dir, _ = _install(monkeypatch, tmp_path, {})

    exit_code = run.main()

    assert exit_code == 0
    block = _qc(output_dir)["prompt_leak_gate"]
    assert [c["status"] for c in block["chapters"]] == ["verified"] * 3
    assert all(c["words"] > 0 for c in block["chapters"])
