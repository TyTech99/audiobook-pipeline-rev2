"""Michael CosyVoice 3 voice recipe entrypoint.

Runs inside the recipe Docker container:
  /input  <- book package (script.json, cover.jpg, metadata.json, ...)
  /output <- audiobook package (m4b/, mp3/, metadata.json, qc-report.json)

Stages:
  1. LLM annotation (optional, when LLM_BASE_URL + LLM_MODEL are set):
     contract-driven from the engine's declared capabilities (#112) —
     the prompt is assembled from capabilities + markup examples + style
     + previous chunk state + chunk text; annotations are METADATA ONLY
     (cues keyed by segment ID, the clean script is the single text
     authority); chunks that fail word validation are rejected and
     retried; segments run serially with state passing inside a chapter,
     chapters are emotional reset points and annotate in parallel
     bounded by the declared LLM seats.
  2. CosyVoice 3 TTS generation (zero-shot clone from voices/Michael.wav,
     fixed seed re-applied per chunk; fp16 autocast, TensorRT flow plan).
     Parallelism is per CHAPTER CHAIN (#115): each engine process runs one
     chapter's chunks SERIALLY with rolling-reference tone priming — every
     chunk after the first primes from the previous chunk's tail (a
     silence-aligned audio slice plus its own words), and each chapter
     resets to the canonical reference. The TTS input is composed from
     the CLEAN text plus cues (declared engine tags inline; per-segment
     instruct from the style base + direction).
  3. Mastering (ffmpeg loudnorm + resample)
  4. Packaging (M4B with stik=2, per-chapter MP3, credits, retail sample)
"""

from __future__ import annotations

import json
import logging
import math
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any

import yaml

from common.annotation import (
    AnnotationContract,
    AnnotationRejected,
    build_prompt,
    compose_instruct,
    compose_tts_text,
    extract_cues_from_response,
    parse_annotation,
    sanitize_direction,
)
from common import leak_gate
from common.pkg import finalize_m4b, m4b_report

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("recipe")

RECIPE_DIR = pathlib.Path(__file__).resolve().parent
STYLES_DIR = RECIPE_DIR / "styles"
INPUT_DIR = pathlib.Path(os.environ.get("INPUT_DIR", "/input"))
OUTPUT_DIR = pathlib.Path(os.environ.get("OUTPUT_DIR", "/output"))


def recipe_manifest() -> dict[str, Any]:
    """The recipe's own declaration (recipe.yaml) — paths are read from
    here, never hardcoded, so the engine axis stays declarative (#112)."""
    try:
        return yaml.safe_load((RECIPE_DIR / "recipe.yaml").read_text()) or {}
    except Exception:
        return {}


MANIFEST = recipe_manifest()
ENGINE_MANIFEST = MANIFEST.get("engine") or {}
CAPABILITIES_PATH = RECIPE_DIR / ENGINE_MANIFEST.get("capabilities", "engine/capabilities.yaml")
ANNOTATION_PROMPT_PATH = RECIPE_DIR / ENGINE_MANIFEST.get("annotation_prompt", "engine/annotation-prompt.j2")
MARKUP_EXAMPLES_PATH = RECIPE_DIR / ENGINE_MANIFEST.get("markup_examples", "engine/markup-examples.md")

# Voice reference — DECLARED (recipe.yaml tts.voice): a voice swap is a
# declaration edit, never a code edit. The transcript file carries the
# clip's verbatim words — upstream zero-shot requires the prompt text
# to match the reference audio exactly; a mismatch garbles the take.
_declared_voice = str((MANIFEST.get("tts") or {}).get("voice") or "voices/Michael.wav")
VOICE_PATH = RECIPE_DIR / _declared_voice
VOICE_TRANSCRIPT_PATH = pathlib.Path(str(VOICE_PATH) + ".transcript.txt")


def narrator_name() -> str:
    """Resolve the reader name for the declared voice (#181 req 3).

    tts.voice is authoritative and tts.voices maps that exact path to the
    reader's name. An unmapped voice is a hard error: a silent fallback
    would ship a name that disagrees with the audio.
    """
    tts = MANIFEST.get("tts") or {}
    voice = str(tts.get("voice") or "")
    voices = tts.get("voices") or {}
    if not isinstance(voices, dict) or voice not in voices:
        raise ValueError(
            f"tts.voices has no entry for declared tts.voice {voice!r} — "
            f"add the reader's name for '{voice}' under tts.voices in recipe.yaml"
        )
    return str(voices[voice])


# Mastering chain: mastering-chain.yaml is the single declaration of the
# mastering step (#181 slice 1) — the loudnorm params and resample rate
# are read from it, never hardcoded. The ACX check below still uses the
# documented -23..-18 range (a separate slice).
def mastering_chain() -> dict[str, Any]:
    """The recipe's mastering chain declaration (mastering-chain.yaml)."""
    try:
        return yaml.safe_load((RECIPE_DIR / "mastering-chain.yaml").read_text()) or {}
    except Exception:
        return {}


def mastering_loudnorm_params() -> dict[str, Any]:
    """The loudnorm stage's params from mastering-chain.yaml."""
    chain = mastering_chain().get("chain") or []
    loudnorm = next((s for s in chain if isinstance(s, dict) and s.get("filter") == "loudnorm"), None) or {}
    return loudnorm.get("params") or {}


def mastering_target_lufs() -> float:
    try:
        return float(mastering_loudnorm_params().get("I", -18.0))
    except (TypeError, ValueError):
        return -18.0


def mastering_filter() -> str:
    """Build the loudnorm+resample filter from mastering-chain.yaml."""
    params = mastering_loudnorm_params()
    i = params.get("I", -18.0)
    tp = params.get("TP", -3.0)
    lra = params.get("LRA", 11)
    linear = params.get("linear", False)
    chain = mastering_chain().get("chain") or []
    resample = next((s for s in chain if isinstance(s, dict) and s.get("filter") == "aresample"), None) or {}
    freq = (resample.get("params") or {}).get("frequency", PACK_SAMPLE_RATE)
    af = f"loudnorm=I={i}:TP={tp}:LRA={lra}"
    if linear:
        af += ":linear=true"
    af += f",aresample={freq}"
    return af


# CosyVoice 3 outputs 24 kHz mono; we master to 44.1 kHz for packaging.
PACK_SAMPLE_RATE = 44100
MP3_BITRATE = "192k"
AAC_BITRATE = "96k"
RETAIL_SAMPLE_SECONDS = 60  # iteration convention (Ty, 2026-11-22): 60s samples

# inference_instruct2 format (model card usage): the Qwen system prompt,
# a natural-language delivery direction, and the end-of-prompt token.
SYSTEM_PROMPT = "You are a helpful assistant."
ENDOFPROMPT = "<|endofprompt|>"

# One seed for the whole take, re-applied before every inference call.
# Advancing the RNG per chunk rotates the sampled speaker mid-take
# (VoiceStudio #3730), so the recipe never advances it.
DEFAULT_SEED = 1234


# ---------------------------------------------------------------------------
# Pure helpers (unit-testable without torch/cosyvoice)
# ---------------------------------------------------------------------------


def _declared_tts() -> dict[str, Any]:
    return MANIFEST.get("tts") or {}


def declared_chunk_size() -> int:
    """Characters per TTS call, from recipe.yaml tts.chunk_size (#181)."""
    return int(_declared_tts()["chunk_size"])


def declared_seed() -> int:
    """Fixed per-call seed, from recipe.yaml tts.seed (#181)."""
    return int(_declared_tts()["seed"])


def declared_sample_rate() -> int:
    """Native TTS output rate, from recipe.yaml tts.sample_rate (#181)."""
    return int(_declared_tts()["sample_rate"])


def declared_model_repo() -> str:
    return str((MANIFEST.get("model") or {})["repo"])


def declared_model_revision() -> str:
    return str((MANIFEST.get("model") or {})["revision"])


def cover_bounds() -> tuple[int, int]:
    """Declared cover-art size bounds from recipe.yaml packaging.cover_art.

    #181: a cover outside these bounds was embedded silently before.
    """
    cover = ((MANIFEST.get("packaging") or {}).get("cover_art") or {})
    return int(cover["min_size"]), int(cover["max_size"])


def cover_dimensions(path: pathlib.Path) -> tuple[int, int]:
    """Read the cover image's pixel dimensions with ffprobe."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
        capture_output=True, text=True, check=True,
    )
    width, height = result.stdout.strip().split("x")[:2]
    return int(width), int(height)


def validate_cover_bounds(path: pathlib.Path) -> None:
    minimum, maximum = cover_bounds()
    width, height = cover_dimensions(path)
    if not (minimum <= width <= maximum and minimum <= height <= maximum):
        raise ValueError(
            f"cover {path} is {width}x{height}, outside the declared "
            f"{minimum}x{minimum}..{maximum}x{maximum} bounds"
        )


def chunk_text(text: str, max_chars: int | None = None) -> list[str]:
    """Split text into chunks at sentence boundaries, respecting max_chars.

    If a single sentence exceeds max_chars, split at word boundaries.
    Returns a list of non-empty strings that concatenate (with spaces)
    to approximately the original text.
    """
    text = text.strip()
    if not text:
        return []
    if max_chars is None:
        max_chars = declared_chunk_size()
    if len(text) <= max_chars:
        return [text]

    # Split into sentences
    sentences = re.split(r"(?<=[.!?])\s+", text)
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        if not current:
            current = sentence
        elif len(current) + 1 + len(sentence) <= max_chars:
            current += " " + sentence
        else:
            chunks.append(current)
            current = sentence
    if current:
        chunks.append(current)

    # Handle any sentence that was itself too long
    final: list[str] = []
    for chunk in chunks:
        if len(chunk) <= max_chars:
            final.append(chunk)
            continue
        words = chunk.split()
        buf = ""
        for word in words:
            if not buf:
                buf = word
            elif len(buf) + 1 + len(word) <= max_chars:
                buf += " " + word
            else:
                final.append(buf)
                buf = word
        if buf:
            final.append(buf)
    return final


def normalize_for_comparison(text: str) -> str:
    """Normalize text for source-fidelity comparison.

    Word cores only: lowercase, strip punctuation, keep intra-word
    apostrophes. Hint-added commas and re-quoted dialogue must not break
    the word check — the live #110 run failed every annotated segment
    because pause-commas glued to source words ("calamity," vs "calamity")
    made exact token matching fail, even though every source word was
    preserved in order.
    """
    words = re.findall(r"[a-z0-9]+(?:'[a-z0-9]+)*", text.lower())
    return " ".join(words)


def validate_annotation(source_text: str, annotated_text: str) -> bool:
    """Check that annotated text still contains all source words in order."""
    src_words = normalize_for_comparison(source_text).split()
    ann_words = normalize_for_comparison(annotated_text).split()
    if not src_words:
        return True
    it = iter(ann_words)
    return all(word in it for word in src_words)


def first_annotation_mismatch(source_text: str, annotated_text: str) -> str | None:
    """First source word the annotation does not preserve (for logging)."""
    src_words = normalize_for_comparison(source_text).split()
    ann_words = normalize_for_comparison(annotated_text).split()
    it = iter(ann_words)
    for word in src_words:
        if word not in it:
            return word
    return None


def declared_style_prompt(style: str) -> str:
    """The declared j2 path for a style (recipe.yaml styles[].prompt)."""
    for entry in MANIFEST.get("styles", []):
        if entry.get("name") == style:
            return str(entry["prompt"])
    return ""


def style_base(style: str) -> str:
    """The raw performance-style delivery direction (styles/*.j2).

    The instruct2 wrapping is done by the system annotation layer
    (compose_instruct) per the engine's declared instruct format — the
    recipe no longer wraps it itself (#112). The path comes from the
    declared styles[].prompt, not from the style name (#181).
    """
    path_text = declared_style_prompt(style) or declared_style_prompt("neutral")
    if not path_text:
        raise ValueError(f"recipe.yaml declares no styles[].prompt for style {style!r}")
    path = RECIPE_DIR / path_text
    return " ".join(line.strip() for line in path.read_text().splitlines() if line.strip())


def style_description(style: str) -> str:
    """The style's declared description from recipe.yaml."""
    for entry in MANIFEST.get("styles", []):
        if entry.get("name") == style:
            return str(entry.get("description", ""))
    return ""


def engine_flags() -> dict[str, bool]:
    """Engine performance flags (#93), declared in recipe.yaml
    (tts.engine_flags) with RECIPE_FP16 / RECIPE_TRT env kill switches.

    The declaration is the iteration lever (#114 follow-up: fp16/TRT can
    be flipped per experiment without code edits); the envs override for
    one-off runs. Defaults on when neither declares.

    fp16 — upstream constructor flag (cosyvoice.py:189-224): autocasts the
    LLM and the flow (model.py:103,136). The 0.5B Qwen token loop is
    memory-bandwidth-bound (stock RTF ~0.7 on any GPU — 4080 ≈ 5090 with
    GPU util <50%, upstream issue #1262), so halving memory traffic is the
    single biggest lever. Quality gate: the ear test.
    load_trt — builds a GPU-specific TensorRT plan for the flow estimator
    from the fp32 ONNX that ships in the weights snapshot; the plan lands
    in the persistent model cache. With fp16 on, upstream builds the
    fp16-mode plan and explicitly cautions it ("use at caution") — the
    ear test gates that too.
    """
    declared = ((MANIFEST.get("tts") or {}).get("engine_flags")) or {}
    fp16_default = "True" if declared.get("fp16", True) else "False"
    trt_default = "True" if declared.get("trt_flow", True) else "False"
    fp16 = os.environ.get("RECIPE_FP16", fp16_default)
    trt = os.environ.get("RECIPE_TRT", trt_default)
    return {
        "fp16": fp16 not in ("0", "False"),
        "load_trt": trt not in ("0", "False"),
    }


def parallel_workers() -> int:
    """Chapter chains in flight (#115; previously loose-chunk workers, #93).

    Default 2: the twice-proven engine-process count on the 16 GB GPU 1
    (0 failed segments across both measured runs; the one 3-worker run
    that lost 2 segments to silence is undiagnosed — #111's per-segment
    failure capture now makes any recurrence self-documenting). The unit
    of work changed from loose chunks to chapter chains, so the count is
    chapters in flight; chunks run serially inside each chain. Ty's call
    stands on the measured data; RECIPE_PARALLEL overrides.
    """
    declared = ((MANIFEST.get("tts") or {}).get("engine_flags") or {}).get("parallel_workers", 2)
    try:
        default = int(declared)
    except (TypeError, ValueError):
        default = 2
    try:
        return max(1, int(os.environ.get("RECIPE_PARALLEL", str(default))))
    except ValueError:
        return max(1, default)


def chapter_filename(chapter_number: int) -> str:
    """Return the MP3 filename for a chapter number (1-indexed)."""
    return f"chapter-{chapter_number:03d}.mp3"


def output_layout() -> dict[str, pathlib.Path]:
    """Return the expected output file layout relative to OUTPUT_DIR."""
    return {
        "m4b": OUTPUT_DIR / "m4b" / "audiobook.m4b",
        "mp3_dir": OUTPUT_DIR / "mp3",
        "opening_credits": OUTPUT_DIR / "mp3" / "opening-credits.mp3",
        "closing_credits": OUTPUT_DIR / "mp3" / "closing-credits.mp3",
        "retail_sample": OUTPUT_DIR / "mp3" / "retail-sample.mp3",
        "metadata": OUTPUT_DIR / "metadata.json",
        "qc_report": OUTPUT_DIR / "qc-report.json",
    }


def build_m4b_from_wav(
    wav_path: pathlib.Path,
    m4b_path: pathlib.Path,
    title: str,
    author: str,
    cover_path: pathlib.Path | None = None,
    chapters: list[dict[str, Any]] | None = None,
) -> None:
    """Encode a WAV to M4B with ftyp=M4B, stik=2, and metadata via ffmpeg.

    Chapters are embedded as QuickTime chapter markers when provided.
    If cover_path is given, it is embedded as cover art.
    """
    m4b_path.parent.mkdir(parents=True, exist_ok=True)
    # All inputs first, then output options: ffmpeg binds options to the
    # file that follows them, so output options placed before later -i
    # flags get parsed as input options and the call dies with exit 234
    # (#109). The mp4 muxer is forced because the .m4b-extension default
    # (ipod muxer) rejects mjpeg cover streams in current ffmpeg builds.
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(wav_path)]
    has_cover = bool(cover_path and cover_path.exists())
    if has_cover:
        validate_cover_bounds(cover_path)
        cmd += ["-i", str(cover_path)]
    if chapters:
        chapter_file = m4b_path.with_suffix(".chapters")
        lines = ["; FFmpeg meta file", "; FORMAT chaps"]
        for ch in chapters:
            start_ms = int(ch.get("start_ms", 0))
            end_ms = int(ch.get("end_ms", start_ms + 1000))
            ch_title = ch.get("title", "Chapter")
            lines.append("[CHAPTER]")
            lines.append("TIMEBASE=1/1000")
            lines.append(f"START={start_ms}")
            lines.append(f"END={end_ms}")
            lines.append(f"title={ch_title}")
        chapter_file.write_text("\n".join(lines) + "\n")
        cmd += ["-f", "ffmetadata", "-i", str(chapter_file)]

    cmd += ["-f", "mp4", "-brand", "M4B "]
    if has_cover:
        cmd += ["-map", "0:a", "-map", "1:v", "-c:v", "mjpeg", "-disposition:v:0", "attached_pic"]
    else:
        cmd += ["-map", "0:a"]
    cmd += [
        "-c:a", "aac", "-b:a", AAC_BITRATE, "-ar", str(PACK_SAMPLE_RATE), "-ac", "1",
        "-movflags", "+faststart",
        "-metadata", f"title={title}",
        "-metadata", f"artist={author}",
        "-metadata", f"album_artist={narrator_name()}",
        "-metadata", "genre=Audiobook",
    ]
    if has_cover:
        cmd += ["-metadata:s:v:0", "title=Cover Art", "-metadata:s:v:0", "comment=Cover Art"]
    cmd.append(str(m4b_path))
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        # Surface ffmpeg's own complaint — the captured stderr is the
        # only real diagnosis of a packaging failure (#105/#109).
        raise RuntimeError(
            f"M4B ffmpeg failed ({exc.returncode}): {(exc.stderr or '').strip()[:800]}"
        ) from exc

    # Make the documented claims true and read them back (#185): a stik
    # entry inside moov/udta/meta/ilst, the Nero chpl markers ffmpeg now
    # writes itself, and a box-level validation that raises rather than
    # shipping a container the docs describe wrong.
    finalize_m4b(m4b_path, chapters or [], expect_chapters=len(chapters) if chapters else None)


def make_silence_wav(path: pathlib.Path, seconds: float, sample_rate: int = PACK_SAMPLE_RATE) -> None:
    """Create a silence WAV file using ffmpeg."""
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"anullsrc=r={sample_rate}:cl=mono",
        "-t", str(seconds),
        "-ar", str(sample_rate), "-ac", "1",
        str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def crossfade_join(wav_paths: list[pathlib.Path], output_path: pathlib.Path, overlap_ms: int) -> None:
    """Join chunk WAVs with an acrossfade per the docs' tts.overlap_ms
    (voice-recipe.md): butt-joining independently synthesized chunks
    leaves audible seams and abrupt tone handoffs between segments.

    Pairwise ffmpeg acrossfade (tri curves); a failed crossfade degrades
    to a plain concat for that join — continuity degrades, the job never
    dies on it.
    """
    if not wav_paths:
        raise ValueError("no wavs to join")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if len(wav_paths) == 1:
        shutil.copyfile(wav_paths[0], output_path)
        return
    d = max(1, overlap_ms) / 1000.0
    current = wav_paths[0]
    for i, nxt in enumerate(wav_paths[1:]):
        joined = output_path.with_suffix(f".xf{i:03d}.tmp.wav")
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(current), "-i", str(nxt),
            "-filter_complex",
            f"acrossfade=d={d:.3f}:c1=tri:c2=tri",
            joined,
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError:
            log.warning("crossfade join failed at pair %d; plain concat", i)
            concat_wavs([current, nxt], joined)
        if current != wav_paths[0]:
            current.unlink(missing_ok=True)
        current = joined
    shutil.move(str(current), str(output_path))


def concat_wavs(inputs: list[pathlib.Path], output: pathlib.Path) -> None:
    """Concatenate WAV files using ffmpeg."""
    if not inputs:
        raise ValueError("No input files to concatenate")
    if len(inputs) == 1:
        shutil.copy2(inputs[0], output)
        return
    list_file = output.with_suffix(".txt")
    list_file.write_text("\n".join(f"file '{p}'" for p in inputs))
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-c", "copy",
        str(output),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    list_file.unlink(missing_ok=True)


def get_audio_duration(path: pathlib.Path) -> float:
    """Get audio duration in seconds using ffprobe."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(result.stdout.strip())


def _room_tone_filter() -> str:
    """Room tone insertion per the docs' mastering.room_tone_ms
    (voice-recipe.md: head at chapter start, tail at chapter end)."""
    rt = ((MANIFEST.get("mastering") or {}).get("room_tone_ms")) or {}
    head_ms = max(0, int(rt.get("head", 0)))
    tail_ms = max(0, int(rt.get("tail", 0)))
    parts = []
    if head_ms:
        parts.append(f"adelay={head_ms}:all=1")
    if tail_ms:
        parts.append(f"apad=pad_dur={tail_ms / 1000.0:.3f}")
    return ",".join(parts)


def master_wav(input_path: pathlib.Path, output_path: pathlib.Path) -> None:
    """Apply mastering chain: loudnorm + resample to the declared rate.

    The loudnorm params and resample rate come from mastering-chain.yaml
    (#181 slice 1) — never hardcoded. Room tone at chapter boundaries
    per the docs' room_tone_ms.
    """
    af = mastering_filter()
    room_tone = _room_tone_filter()
    if room_tone:
        af += f",{room_tone}"
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(input_path),
        "-af", af,
        "-ac", "1",
        str(output_path),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"mastering ffmpeg failed ({exc.returncode}): {(exc.stderr or '').strip()[:600]}"
        ) from exc


def measure_loudness(wav_path: pathlib.Path) -> dict[str, float | None]:
    """Measure integrated LUFS and true peak (ffmpeg loudnorm analysis)."""
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(wav_path),
        "-af", "loudnorm=print_format=summary", "-f", "null", "-",
    ]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stderr
    lufs = peak = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Input Integrated:"):
            lufs = float(line.split(":")[1].split()[0])
        elif line.startswith("Input True Peak:"):
            peak = float(line.split(":")[1].split()[0])
    return {"integrated_lufs": lufs, "true_peak_db": peak}


def measure_noise_floor(wav_path: pathlib.Path) -> float | None:
    """Minimum per-window RMS across the file — the noise floor (dB).

    astats over 100ms windows; the quietest window's RMS is the floor a
    listener hears in pauses. -60 dB is the ACX ceiling.
    """
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(wav_path),
        "-af", "astats=metadata=1:reset=1:length=0.1,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
        "-f", "null", "-",
    ]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    values = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("lavfi.astats.Overall.RMS_level="):
            raw = line.split("=", 1)[1].strip()
            try:
                values.append(float(raw))
            except ValueError:
                continue
    return min(values) if values else None


def acx_verdict(full_wav: pathlib.Path) -> dict[str, Any]:
    """Measure the final audiobook against the documented ACX spec
    (voice-recipe.md qc: -23..-18 LUFS, true peak <= -3 dB, noise floor
    <= -60 dB). The verdict is MEASURED, never asserted."""
    loud = measure_loudness(full_wav)
    floor = measure_noise_floor(full_wav)
    lufs, peak = loud.get("integrated_lufs"), loud.get("true_peak_db")
    ok_loudness = lufs is not None and -23.0 <= lufs <= -18.0
    ok_peak = peak is not None and peak <= -3.0
    ok_floor = floor is not None and floor <= -60.0
    return {
        "measured": {
            "integrated_lufs": lufs,
            "true_peak_db": peak,
            "noise_floor_db": floor,
        },
        "checks": {
            "loudness_-23_-18": ok_loudness,
            "true_peak_<=_-3": ok_peak,
            "noise_floor_<=_-60": ok_floor,
        },
        "acx_compliant": bool(ok_loudness and ok_peak and ok_floor),
    }


# ---------------------------------------------------------------------------
# Prompt-leak gate (#184): the engine continuing prompt text into speech
# ---------------------------------------------------------------------------
# The judgement lives in recipe/common/leak_gate.py — pure, shared with the
# IndexTTS recipe. This side is the I/O and the wiring: whisper
# transcription, coverage accounting, and where in main() the audio is gated.
LEAK_GATE_DEFAULT_MODEL = "tiny"
LEAK_GATE_ENGINE_PREFIX = "whisper-"


def leak_gate_sample_seconds() -> float:
    """LEAK_GATE_SAMPLE_SECONDS: 0 (default) hears the whole file.

    A positive value hears that many seconds from the start AND from the
    middle — the cost-bounded dev sample the issue allows, never just the
    front of the book (#184 requirement 1).
    """
    try:
        return max(0.0, float(os.environ.get("LEAK_GATE_SAMPLE_SECONDS", "0")))
    except ValueError:
        return 0.0


def leak_gate_model_name() -> str:
    return os.environ.get("LEAK_GATE_WHISPER_MODEL", LEAK_GATE_DEFAULT_MODEL) or LEAK_GATE_DEFAULT_MODEL


def _slice_audio(path: pathlib.Path, start: float, seconds: float) -> pathlib.Path:
    """Cut one sample window out of `path` (ffmpeg fast seek)."""
    out = pathlib.Path(tempfile.mkdtemp(prefix="leak-gate-")) / "window.wav"
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}",
            "-i", str(path), str(out),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return out


def transcribe(path: pathlib.Path) -> dict[str, Any]:
    """Whisper-transcribe what the gate needs to hear of `path`.

    I/O, injected into the gate — the judgement is pure. Whisper tiny on the
    GPU (idle once synthesis is done); the weights are baked into the image
    under LEAK_GATE_WHISPER_ROOT so an offline container can still gate.
    Every error propagates: the gate fails closed (#184 requirement 2).
    """
    import warnings

    import whisper

    model_name = leak_gate_model_name()
    windows = leak_gate.sample_windows(get_audio_duration(path), leak_gate_sample_seconds())
    whole_file = len(windows) == 1 and windows[0][0] <= 0.0
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model = whisper.load_model(
            model_name,
            device=get_device(),
            download_root=os.environ.get("LEAK_GATE_WHISPER_ROOT") or None,
        )
        texts: list[str] = []
        for start, seconds in windows:
            source = path if whole_file else _slice_audio(path, start, seconds)
            result = model.transcribe(str(source), temperature=0)
            texts.append(" ".join((result.get("text") or "").split()))
    return {
        "text": " ".join(text for text in texts if text).strip(),
        "seconds_checked": float(sum(seconds for _, seconds in windows)),
        "engine": f"{LEAK_GATE_ENGINE_PREFIX}{model_name}",
    }


def gate_needles(
    contract: AnnotationContract,
    style: str,
    base_instruct: str,
    title: str,
    author: str,
    directions: list[str] | None = None,
) -> list[leak_gate.Needle]:
    """Needles from the strings THIS run fed the engine (#184).

    Never a constant: the system prompt and endofprompt token, the declared
    style, the composed instruct base, every per-segment direction the
    annotator emitted (instruct2 mode only — zero_shot never sends them), the
    title and author, and in zero_shot mode the reference transcript, which
    is part of the live prompt_text.
    """
    reference = None
    if synthesis_mode() == "zero_shot" and VOICE_TRANSCRIPT_PATH.exists():
        reference = VOICE_TRANSCRIPT_PATH.read_text().strip() or None
    engine_directions: list[str] = []
    if synthesis_mode() == "instruct2":
        for direction in directions or []:
            clean = sanitize_direction(str(direction or ""), contract.max_direction_words)
            if clean:
                engine_directions.append(clean)
    return leak_gate.build_needles(
        system_prompt=SYSTEM_PROMPT,
        endofprompt=ENDOFPROMPT,
        style_base=style_base(style),
        base_instruct=base_instruct,
        directions=engine_directions,
        title=title,
        author=author,
        reference_transcript=reference,
    )


def _unverified_message(where: str, check: dict[str, Any]) -> str:
    """The distinct "we could not hear anything" failure (#184 cert).

    Not a leak and not a transcriber error: the transcript came back, and it
    holds nothing (or almost nothing) for the audio.  Unverified is not clean.
    """
    if check["status"] == "empty":
        return (
            f"could not verify {where}: no words returned for "
            f"{check['audio_checked_s']:g}s of audio — the take is silent, the audio is "
            "broken, or the transcriber failed silently"
        )
    rate = float(check["words_per_second"] or 0.0)
    return (
        f"could not verify {where}: only {check['words']} words in "
        f"{check['audio_checked_s']:g}s ({rate:.2f} words/s) — far below narration "
        "(about 2.5-3 words/s); the take or the transcription is broken"
    )


def gate_audio(
    path: pathlib.Path,
    needles: list[leak_gate.Needle],
    coverage: dict[str, Any],
    *,
    where: str,
    account: bool = True,
) -> dict[str, Any]:
    """Gate one audio file; raise `leak_gate.GateFailure` when it must not ship.

    `account=False` for audio whose seconds are already inside the chapter
    coverage (the retail sample is an excerpt of the chapters).
    """
    model_label = f"{LEAK_GATE_ENGINE_PREFIX}{leak_gate_model_name()}"
    try:
        result = transcribe(path)
    except Exception as exc:  # noqa: BLE001 — fails CLOSED, never "no leak"
        raise leak_gate.GateFailure(
            leak_gate.build_report_block(
                needles=needles,
                coverage=coverage,
                transcribed=False,
                engine=model_label,
                verdict="error",
                error=str(exc),
                where=where,
            ),
            f"could not transcribe {where} ({path.name}): {exc}",
        ) from exc

    # Verification before judgement (#184 cert): a transcript with no words —
    # or a handful for a long file — is unverified, and unverified must not
    # read as clean. Recorded per chapter either way, so the report shows
    # which chapters were actually heard.
    check = leak_gate.check_transcript(result["text"], result.get("seconds_checked"))
    if account:
        coverage.setdefault("chapters", []).append({"where": where, **check})
    if check["status"] != "verified":
        reason = _unverified_message(where, check)
        raise leak_gate.GateFailure(
            leak_gate.build_report_block(
                needles=needles,
                coverage=coverage,
                transcribed=True,
                engine=result.get("engine") or model_label,
                verdict="unverified",
                error=reason,
                where=where,
                transcript_excerpt=result.get("text") or "",
            ),
            reason,
        )

    verdict = leak_gate.judge(result["text"], needles)
    if account:
        coverage["audio_checked_s"] = float(coverage.get("audio_checked_s") or 0.0) + float(
            result.get("seconds_checked") or 0.0
        )
    if verdict["leaked"]:
        first = verdict["hits"][0]
        raise leak_gate.GateFailure(
            leak_gate.build_report_block(
                needles=needles,
                coverage=coverage,
                transcribed=True,
                engine=result.get("engine") or model_label,
                verdict="leak",
                hits=verdict["hits"],
                where=where,
                transcript_excerpt=verdict.get("transcript_excerpt"),
            ),
            f"{where} narrates prompt text: {first['class']} needle {first['phrase']!r} "
            f"at word {first['offset']} ({first['context']!r})",
        )
    return verdict


def gate_credit(
    path: pathlib.Path,
    title: str,
    author: str,
    needles: list[leak_gate.Needle],
    coverage: dict[str, Any],
) -> dict[str, Any]:
    """Gate the opening credits: the title and author must actually be read.

    #175's ask — "Tradoop Try and High T.A.S.T.A.M. T.A.S. Book" shipped.
    """
    model_label = f"{LEAK_GATE_ENGINE_PREFIX}{leak_gate_model_name()}"
    audio_needles = leak_gate.without_identity(needles)
    where = "opening credits"
    try:
        result = transcribe(path)
    except Exception as exc:  # noqa: BLE001 — fails CLOSED
        raise leak_gate.GateFailure(
            leak_gate.build_report_block(
                needles=needles,
                coverage=coverage,
                transcribed=False,
                engine=model_label,
                verdict="error",
                error=str(exc),
                where=where,
            ),
            f"could not transcribe {where} ({path.name}): {exc}",
        ) from exc

    check = leak_gate.check_transcript(result["text"], result.get("seconds_checked"))
    if check["status"] != "verified":
        reason = _unverified_message(where, check)
        raise leak_gate.GateFailure(
            leak_gate.build_report_block(
                needles=needles,
                coverage=coverage,
                transcribed=True,
                engine=result.get("engine") or model_label,
                verdict="unverified",
                error=reason,
                where=where,
                transcript_excerpt=result.get("text") or "",
            ),
            reason,
        )

    verdict = leak_gate.judge(result["text"], audio_needles)
    credit = leak_gate.judge_credit(result["text"], title, author)
    credit["verification"] = check
    engine = result.get("engine") or model_label
    if verdict["leaked"]:
        first = verdict["hits"][0]
        raise leak_gate.GateFailure(
            leak_gate.build_report_block(
                needles=needles,
                coverage=coverage,
                credit=credit,
                transcribed=True,
                engine=engine,
                verdict="leak",
                hits=verdict["hits"],
                where=where,
                transcript_excerpt=verdict.get("transcript_excerpt"),
            ),
            f"{where} narrates prompt text: {first['class']} needle {first['phrase']!r} "
            f"at word {first['offset']} ({first['context']!r})",
        )
    if not credit["ok"]:
        raise leak_gate.GateFailure(
            leak_gate.build_report_block(
                needles=needles,
                coverage=coverage,
                credit=credit,
                transcribed=True,
                engine=engine,
                verdict="leak",
                where=where,
                transcript_excerpt=credit.get("transcript_excerpt"),
            ),
            "opening credits do not read the title/author "
            f"(title {credit['title_ratio']:.2f}, author {credit['author_ratio']:.2f}, "
            f"missing {credit['missing']})",
        )
    return credit


def fail_on_gate(exc: leak_gate.GateFailure) -> int:
    """Write the gate's measured verdict to qc-report.json and fail the job.

    A leak is a failed take, never a warning: shipping audio that reads the
    prompt aloud is worse than shipping nothing.
    """
    log.error("PROMPT LEAK GATE (%s): %s", exc.verdict, exc)
    qc_path = output_layout()["qc_report"]
    qc_path.parent.mkdir(parents=True, exist_ok=True)
    qc_path.write_text(
        json.dumps({"prompt_leak_gate": exc.block, "failed": "prompt_leak_gate"}, indent=2)
    )
    return 1


def wav_to_mp3(input_path: pathlib.Path, output_path: pathlib.Path) -> None:
    """Convert WAV to MP3 192k CBR 44.1k mono."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(input_path),
        "-c:a", "libmp3lame", "-b:a", MP3_BITRATE, "-ar", str(PACK_SAMPLE_RATE), "-ac", "1",
        str(output_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def trim_to_duration(input_path: pathlib.Path, output_path: pathlib.Path, seconds: float) -> None:
    """Trim audio to a maximum duration."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(input_path),
        "-t", str(seconds),
        "-c", "copy",
        str(output_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)


# ---------------------------------------------------------------------------
# LLM annotation (optional)
# ---------------------------------------------------------------------------


def load_llm_settings() -> dict[str, Any] | None:
    """Return LLM settings if configured, else None."""
    base_url = os.environ.get("LLM_BASE_URL", "").strip()
    model = os.environ.get("LLM_MODEL", "").strip()
    if not base_url or not model:
        return None
    return {
        "base_url": base_url,
        "api_key": os.environ.get("LLM_API_KEY", "").strip(),
        "model": model,
        "timeout": float(os.environ.get("LLM_TIMEOUT_SECONDS", "120")),
    }


def _llm_chat(llm_settings: dict[str, Any], user_prompt: str) -> str:
    """One chat completion against the declared LLM endpoint."""
    import httpx

    root = llm_settings["base_url"].rstrip("/")
    if not root.endswith("/v1"):
        root += "/v1"
    url = f"{root}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if llm_settings["api_key"]:
        headers["Authorization"] = f"Bearer {llm_settings['api_key']}"
    body = {
        "model": llm_settings["model"],
        "temperature": 0.3,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You annotate audiobook narration for a TTS engine. "
                    "You preserve every source word exactly."
                ),
            },
            {"role": "user", "content": user_prompt},
        ],
    }
    with httpx.Client(timeout=llm_settings["timeout"]) as client:
        resp = client.post(url, headers=headers, json=body)
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        if isinstance(content, list):
            content = "".join(
                p.get("text", "") if isinstance(p, dict) else str(p) for p in content
            )
        return str(content).strip()


def annotate_chapter(
    chapter: dict[str, Any],
    contract: AnnotationContract,
    llm_settings: dict[str, Any],
    style: str,
    style_desc: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """Annotate one chapter's segments (#112, per docs/tasks/recipe-schema.md).

    Segments run SERIALLY with the previous segment's ending state passed
    into the next prompt; the chapter is an emotional reset point. Each
    segment: prompt assembled from the engine's declared capabilities +
    markup examples + style + previous state + chunk text; response parsed
    to cues; a chunk whose words do not match the source is REJECTED AND
    RETRIED (contract.retries), then falls back to no-cues and is counted.

    Returns ({seg_id: {"cues": ..., "state_after": ...}}, stats). The
    returned text is never kept — cues are metadata keyed by segment ID.
    """
    cues_map: dict[str, dict[str, Any]] = {}
    stats = {"annotated": 0, "retried": 0, "rejected": 0,
             "dropped_undeclared": 0, "tags_used": 0, "directions": 0}
    state: str | None = None  # chapter = emotional reset point
    for i, seg in enumerate(chapter.get("segments", [])):
        text = str(seg.get("text", "")).strip()
        if not text:
            continue
        seg_id = str(seg.get("id", f"seg-{i:03d}"))
        content_type = str(seg.get("content_type", "body_text"))
        prompt = build_prompt(
            contract, ANNOTATION_PROMPT_PATH, MARKUP_EXAMPLES_PATH,
            style=style, style_description=style_desc,
            content_type=content_type, previous_state=state, chunk_text=text,
        )
        cues: dict[str, Any] | None = None
        parsed: dict[str, Any] | None = None
        attempts = 1 + max(0, contract.retries)
        for attempt in range(attempts):
            if attempt:
                stats["retried"] += 1
                log.info("Retrying annotation for %s (attempt %d)", seg_id, attempt + 1)
            try:
                raw = _llm_chat(llm_settings, prompt)
            except Exception as exc:
                log.warning("LLM call failed for %s: %s", seg_id, exc)
                break
            parsed = parse_annotation(raw)
            try:
                cues = extract_cues_from_response(text, parsed, contract)
            except AnnotationRejected:
                bad = first_annotation_mismatch(text, (parsed or {}).get("text") or "")
                log.warning(
                    "Rejected annotation for %s (first mismatch: %r), attempt %d/%d",
                    seg_id, bad, attempt + 1, attempts,
                )
                continue
            break
        if cues is None:
            stats["rejected"] += 1
        else:
            stats["annotated"] += 1
            stats["dropped_undeclared"] += int(cues.get("dropped_undeclared", 0))
            stats["tags_used"] += len(cues.get("tags", []))
            if cues.get("direction"):
                stats["directions"] += 1
            state = (parsed.get("state") or state) if parsed else state
            log.info(
                "Annotated %s (%d tags, direction=%s, state=%s)",
                seg_id, len(cues.get("tags", [])),
                "yes" if cues.get("direction") else "no",
                (parsed.get("state") or "-") if parsed else "-",
            )
        cues_map[seg_id] = {"cues": cues, "state_after": state}
    return cues_map, stats


def _merge_annotation_stats(target: dict[str, int], chapter_stats: dict[str, int]) -> None:
    for key, value in chapter_stats.items():
        target[key] = target.get(key, 0) + value


# ---------------------------------------------------------------------------
# TTS generation
# ---------------------------------------------------------------------------


def get_device() -> str:
    """Return 'cuda' if available, else 'cpu' (reporting only — CosyVoice
    selects its device internally)."""
    try:
        import torch
        if torch.cuda.is_available():
            return "cuda"
    except ImportError:
        pass
    return "cpu"


def resolve_model_dir() -> str:
    """Resolve the pinned CosyVoice 3 model directory.

    COSYVOICE_MODEL_DIR overrides the snapshot location (pre-warmed
    cache); otherwise the pinned HF revision downloads on first run.
    """
    model_dir = os.environ.get("COSYVOICE_MODEL_DIR", "").strip()
    if model_dir:
        return model_dir
    from huggingface_hub import snapshot_download

    repo = declared_model_repo()
    revision = declared_model_revision()
    log.info(
        "Resolving CosyVoice 3 weights %s@%s...",
        repo,
        revision[:12],
    )
    start = time.time()
    model_dir = snapshot_download(repo, revision=revision)
    log.info("Weights ready in %.1fs", time.time() - start)
    return model_dir


def load_tts(model_dir: str, flags: dict[str, bool]):
    """Load CosyVoice 3 with the #93 performance flags.

    AutoModel dispatches to the CosyVoice3 class from the model's config
    and moves to CUDA when torch sees a GPU. fp16 autocasts the LLM and
    the flow; load_trt swaps the flow estimator for a TensorRT engine
    built (once, then cached in the model dir) from the fp32 ONNX that
    ships in the weights snapshot.
    """
    from cosyvoice.cli.cosyvoice import AutoModel

    log.info(
        "Loading CosyVoice 3 from %s (fp16=%s, load_trt=%s)...",
        model_dir, flags["fp16"], flags["load_trt"],
    )
    start = time.time()
    model = AutoModel(model_dir=model_dir, fp16=flags["fp16"], load_trt=flags["load_trt"])
    log.info(
        "CosyVoice 3 loaded in %.1fs (sample_rate=%d)",
        time.time() - start,
        int(getattr(model, "sample_rate", declared_sample_rate())),
    )
    return model


def synthesis_mode() -> str:
    """Declared synthesis mode (recipe.yaml tts.synthesis_mode).

    zero_shot (default): `inference_zero_shot` with prompt_text =
    'You are a helpful assistant.<|endofprompt|>' + the reference's
    VERBATIM transcript — upstream's canonical English usage; transfers
    the reference's delivery, not just timbre. The transcript must match
    the reference audio exactly (upstream webui.py:140; mismatch garbles
    output per production deployments) — it ships as
    voices/Michael.wav.transcript.txt and its absence fails loudly.

    instruct2: the previous mode — timbre from the reference, delivery
    from the instruct text; kept for A/B via the declaration.
    """
    declared = str((MANIFEST.get("tts") or {}).get("synthesis_mode", "zero_shot")).strip().lower()
    return "instruct2" if declared == "instruct2" else "zero_shot"


def zero_shot_prompt_text() -> str:
    """'You are a helpful assistant.<|endofprompt|>' + the reference
    transcript — the exact prompt_text shape of the model card's
    zero-shot examples (no space before the token, transcript after)."""
    transcript = VOICE_TRANSCRIPT_PATH.read_text().strip()
    if not transcript:
        raise RuntimeError(f"empty reference transcript: {VOICE_TRANSCRIPT_PATH}")
    return f"{SYSTEM_PROMPT}{ENDOFPROMPT}{transcript}"


def declared_overlap_ms() -> int:
    """Chunk crossfade per the docs' tts.overlap_ms (default 200ms)."""
    try:
        return max(0, int((MANIFEST.get("tts") or {}).get("overlap_ms", 200)))
    except (TypeError, ValueError):
        return 200


def declared_speed() -> float:
    """TTS speed scale from the declaration (tts.speed, default 1.0).
    The reference's own pace transfers in zero-shot mode; the speed
    parameter scales the rendered duration when the ear rules it."""
    try:
        return max(0.5, min(2.0, float((MANIFEST.get("tts") or {}).get("speed", 1.0))))
    except (TypeError, ValueError):
        return 1.0


# --- Rolling-reference tone priming (#115) --------------------------------
# Deterministic pause scan (pure python — unit-testable without torch):
# the tail cut for the next chunk's priming pair is made at a DETECTED
# inter-sentence pause so the audio slice and its text match exactly —
# upstream zero-shot requires the prompt transcript to be verbatim, and
# the tail wav flows through the same load_wav path as the canonical
# clip (cosyvoice/utils/file_utils.py:44, resample to the target rate).
PRIMING_SCAN_WINDOW_MS = 10
PRIMING_SILENCE_FLOOR_DB = -45.0
PRIMING_MIN_GAP_MS = 60


def priming_enabled() -> bool:
    """Declared tts.priming with a RECIPE_PRIMING env kill switch.

    The declaration is the lever (#115); the env overrides for one-off
    isolation runs (RECIPE_PRIMING=0 restores canonical-every-chunk).
    """
    declared = (MANIFEST.get("tts") or {}).get("priming", True)
    default = "1" if declared else "0"
    env = os.environ.get("RECIPE_PRIMING", default)
    return env not in ("0", "false", "False")


def priming_tail_ms() -> int:
    """Declared priming clip length (tts.priming_tail_ms, default 6000).

    Must stay inside the engine's trained 3-10s reference range
    (engine/capabilities.yaml voice_cloning.reference_length)."""
    try:
        value = int((MANIFEST.get("tts") or {}).get("priming_tail_ms", 6000))
    except (TypeError, ValueError):
        value = 6000
    return max(0, value)


def split_sentences(text: str) -> list[str]:
    """Sentence fragments of a chunk, using chunk_text's own rule."""
    return [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]


def window_rms_db(samples: list[float], sample_rate: int, window_ms: int = PRIMING_SCAN_WINDOW_MS) -> list[float]:
    """Per-window RMS in dBFS — pure and deterministic."""
    win = max(1, int(sample_rate * window_ms / 1000.0))
    out: list[float] = []
    for start in range(0, len(samples), win):
        block = samples[start : start + win]
        acc = 0.0
        for s in block:
            acc += s * s
        rms = (acc / len(block)) ** 0.5 if block else 0.0
        out.append(20.0 * math.log10(rms) if rms > 0 else -120.0)
    return out


def silence_gaps(
    rms_db: list[float],
    window_ms: int = PRIMING_SCAN_WINDOW_MS,
    floor_db: float = PRIMING_SILENCE_FLOOR_DB,
    min_gap_ms: int = PRIMING_MIN_GAP_MS,
) -> list[tuple[int, int]]:
    """Runs of windows under the floor -> [(first_window, end_window_exclusive)]."""
    min_run = max(1, int(min_gap_ms / window_ms))
    gaps: list[tuple[int, int]] = []
    start: int | None = None
    for i, value in enumerate(rms_db):
        if value < floor_db:
            if start is None:
                start = i
        else:
            if start is not None and i - start >= min_run:
                gaps.append((start, i))
            start = None
    if start is not None and len(rms_db) - start >= min_run:
        gaps.append((start, len(rms_db)))
    return gaps


def prime_tail_slice(
    samples: list[float],
    sample_rate: int,
    sentences: list[str],
    tail_ms: int,
    min_ms: int = 3000,
    max_ms: int = 7500,
) -> tuple[int, int] | None:
    """Choose a priming-tail cut at a detected inter-sentence pause.

    Returns (sample_index_where_speech_resumes, trailing_sentence_count),
    or None when no in-range cut exists or the detected pauses cannot be
    mapped 1:1 to sentence boundaries — the caller then re-anchors to
    the canonical reference (degrade, never abort, counted in the QC
    report).

    A chunk at or under max_ms is used whole (its full text is its own
    transcript). A cut needs at least min_ms of trailing audio to stay
    inside the engine's trained reference range.
    """
    if not samples or not sentences:
        return None
    duration_ms = 1000.0 * len(samples) / sample_rate
    if duration_ms <= max_ms:
        return 0, len(sentences)
    win = max(1, int(sample_rate * PRIMING_SCAN_WINDOW_MS / 1000.0))
    rms_db = window_rms_db(samples, sample_rate)
    interior = [
        (s, e)
        for (s, e) in silence_gaps(rms_db)
        if s > 0 and e < len(rms_db)
    ]
    if len(interior) != len(sentences) - 1:
        return None
    best: tuple[int, int] | None = None
    best_distance: float | None = None
    for j, (s, e) in enumerate(interior):
        tail_len_ms = 1000.0 * (len(samples) - e * win) / sample_rate
        if tail_len_ms < min_ms:
            continue
        distance = abs(tail_len_ms - tail_ms)
        if best_distance is None or distance < best_distance:
            best, best_distance = (e * win, len(sentences) - (j + 1)), distance
    return best


# Whole-previous-chunk priming cap (#115 tier 2). Measured on real
# CosyVoice output (job a66ed73d checkpoint): the engine pauses at
# commas as well as sentence ends — 21-24 interior pauses against ~7
# sentence boundaries in a 39.6s chapter — so an exact pause-count to
# sentence-boundary mapping rarely exists. The tier order is: sentence
# cut inside the trained 3-10s range > whole previous chunk within this
# cap > canonical re-anchor. Whole-chunk priming is out of upstream's
# recommended reference range by design; the ear rules on it.
PRIMING_WHOLE_CHUNK_MAX_MS = 15000


def prime_whole_max_ms() -> int:
    """Declared whole-chunk priming cap (tts.priming_whole_max_ms)."""
    try:
        value = int((MANIFEST.get("tts") or {}).get("priming_whole_max_ms", PRIMING_WHOLE_CHUNK_MAX_MS))
    except (TypeError, ValueError):
        value = PRIMING_WHOLE_CHUNK_MAX_MS
    return max(0, value)


def prime_selection(
    samples: list[float],
    sample_rate: int,
    sentences: list[str],
    tail_ms: int,
    whole_max_ms: int = PRIMING_WHOLE_CHUNK_MAX_MS,
) -> tuple[str, int, int] | None:
    """Tiered priming-pair choice (#115) — pure and deterministic.

    Returns ("tail", start, trailing) for a sentence cut inside the
    trained range, ("whole", 0, len) for the full previous chunk within
    the extended cap, or None for a canonical re-anchor.
    """
    selection = prime_tail_slice(samples, sample_rate, sentences, tail_ms)
    if selection is not None:
        return ("tail", selection[0], selection[1])
    duration_ms = 1000.0 * len(samples) / sample_rate
    if sentences and duration_ms <= whole_max_ms:
        return ("whole", 0, len(sentences))
    return None


# #182: per-chunk retry budget. A chunk that fails all attempts fails the
# job — there is no silence fallback (main() reports the failed segment
# ids and exits 1).
TTS_CHUNK_ATTEMPTS = 3


def generate_chunk(model, text: str, output_wav: pathlib.Path, instruct: str, seed: int, prime_wav: pathlib.Path | None = None, prime_text: str | None = None) -> None:
    """Synthesize a single text chunk to a WAV file.

    zero_shot mode clones the reference WITH its delivery, via the
    verbatim transcript. The reference is the canonical clip
    (voices/Michael.wav) unless a #115 priming pair is given — the
    previous chunk's tail — so tone carries chunk-to-chunk inside a
    chapter chain. instruct2 clones timbre only and directs delivery
    through the instruct text. The seed is re-applied before every call
    so the whole take samples from one RNG state — a stable narrator and
    a reproducible take: the same seed and the same priming pair produce
    the same chunk on any worker.
    """
    import torch
    import torchaudio

    primed = " (tail-primed)" if prime_wav else ""
    log.info("TTS: %d chars -> %s%s", len(text), output_wav.name, primed)
    torch.manual_seed(seed)
    if synthesis_mode() == "zero_shot":
        prompt_wav = str(prime_wav) if prime_wav else str(VOICE_PATH)
        prompt_text = prime_text if prime_text else zero_shot_prompt_text()
        chunks = list(model.inference_zero_shot(text, prompt_text, prompt_wav, stream=False, speed=declared_speed()))
    else:
        chunks = list(model.inference_instruct2(text, instruct, str(VOICE_PATH), stream=False, speed=declared_speed()))
    pieces = [c["tts_speech"] for c in chunks if c.get("tts_speech") is not None]
    if not pieces:
        raise RuntimeError("CosyVoice produced no audio")
    wav = torch.cat([torch.as_tensor(p, dtype=torch.float32).reshape(-1) for p in pieces])
    torchaudio.save(
        str(output_wav),
        wav.unsqueeze(0),
        int(getattr(model, "sample_rate", declared_sample_rate())),
    )


# Pool worker state: each parallel process loads its own engine instance.
# The pool's unit of work is a CHAPTER CHAIN (#115): one process runs one
# chapter's chunks serially with rolling-reference priming, so the worker
# count is the number of chapters in flight — the documented parallelism
# model (chapters parallel, chunks serial within a chapter).
_POOL_MODEL = None


def _pool_init(model_dir: str, flags: dict[str, bool]) -> None:
    global _POOL_MODEL
    _POOL_MODEL = load_tts(model_dir, flags)


def _new_prime_counters() -> dict[str, int]:
    return {"canonical": 0, "tail_prime": 0, "full_chunk_prime": 0, "re_anchor": 0}


def _merge_prime_counters(target: dict[str, int], source: dict[str, int]) -> None:
    for key, value in source.items():
        target[key] = target.get(key, 0) + value


def _run_chain(
    model,
    chain: list[tuple],
    prime_enabled: bool,
    tail_ms: int,
) -> tuple[dict[int, str | None], dict[str, int]]:
    """Run one chapter's chunk chain serially (#115).

    Chunks within the chain run in order; every chunk after the first
    primes from the previous chunk's tail when priming is enabled and a
    clean silence-aligned cut exists. Each chunk gets up to
    TTS_CHUNK_ATTEMPTS attempts (#182); one that fails every attempt
    ships its error and the NEXT chunk re-anchors to the canonical
    reference — never prime from silence or a damaged tail. Returns
    ({idx: error_or_None}, priming counters) — the counters are measured
    evidence for the QC report, never assertions.
    """
    import torch
    import torchaudio

    results: dict[int, str | None] = {}
    counts = _new_prime_counters()
    prev: tuple[list[float], int, list[str]] | None = None
    for idx, text, fragments, out_path, instruct, seed in chain:
        prime_wav: pathlib.Path | None = None
        prime_text: str | None = None
        if prev is None:
            counts["canonical"] += 1
        elif prime_enabled and synthesis_mode() == "zero_shot":
            samples, sample_rate, prev_fragments = prev
            selection = prime_selection(samples, sample_rate, prev_fragments, tail_ms, prime_whole_max_ms())
            if selection is None:
                counts["re_anchor"] += 1
                log.info("Chain: canonical re-anchor for %s (no clean tail cut)", pathlib.Path(out_path).name)
            else:
                kind, start, trailing = selection
                tail_text = " ".join(prev_fragments[len(prev_fragments) - trailing :])
                tail_wav = pathlib.Path(str(out_path) + ".prime.wav")
                torchaudio.save(
                    str(tail_wav),
                    torch.tensor(samples[start:], dtype=torch.float32).unsqueeze(0),
                    sample_rate,
                )
                prime_wav, prime_text = tail_wav, f"{SYSTEM_PROMPT}{ENDOFPROMPT}{tail_text}"
                counts["tail_prime" if kind == "tail" and start else "full_chunk_prime"] += 1
        # #182: up to TTS_CHUNK_ATTEMPTS attempts per chunk. A chunk that
        # fails every attempt ships its error and the NEXT chunk re-anchors
        # to the canonical reference — never prime from silence or a
        # damaged tail. main() fails the job on any surviving error; there
        # is no silence fallback.
        last_exc: Exception | None = None
        for attempt in range(1, TTS_CHUNK_ATTEMPTS + 1):
            try:
                generate_chunk(model, text, pathlib.Path(out_path), instruct, seed, prime_wav, prime_text)
                results[idx] = None
                # The next chunk primes from THIS chunk's rendered audio and
                # its own fragments (the composed text is the transcript).
                data, sample_rate = torchaudio.load(str(out_path))
                prev = (data.squeeze(0).tolist(), int(sample_rate), fragments)
                last_exc = None
                break
            except Exception as exc:  # noqa: BLE001 - per-chunk retry budget
                last_exc = exc
                if attempt < TTS_CHUNK_ATTEMPTS:
                    log.warning(
                        "Chunk %s attempt %d/%d failed (%s), retrying",
                        pathlib.Path(out_path).name, attempt, TTS_CHUNK_ATTEMPTS, exc,
                    )
        if last_exc is not None:
            results[idx] = str(last_exc)
            prev = None
            counts["re_anchor"] += 1
    return results, counts


def _pool_chain(args: tuple) -> tuple[dict[int, str | None], dict[str, int]]:
    chain, prime_enabled, tail_ms = args
    try:
        return _run_chain(_POOL_MODEL, chain, prime_enabled, tail_ms)
    except Exception as exc:  # noqa: BLE001 - a dead engine fails its whole chain
        return {task[0]: str(exc) for task in chain}, _new_prime_counters()


def synthesize_chains(
    chains: list[list[tuple]],
    model_dir: str,
    flags: dict[str, bool],
    n_parallel: int,
    prime_enabled: bool,
    tail_ms: int,
) -> tuple[dict[int, str | None], dict[str, int]]:
    """Synthesize chapter chains (#115): chains (chapters, credits) are
    distributed over worker processes; each chain runs serially inside
    its process.

    Returns ({idx: error_or_None}, priming counters). n_parallel <= 1
    (or a single chain) runs in-process on one engine. n_parallel > 1
    spawns worker processes that each load their own engine; the parent
    warm-loads once first so exactly-once work — the TensorRT plan build
    and any first-run cache fill — happens before workers start and no
    two workers race on the plan file. The warm copy is freed before the
    pool spawns.
    """
    if n_parallel <= 1 or len(chains) <= 1:
        model = load_tts(model_dir, flags)
        results: dict[int, str | None] = {}
        counts = _new_prime_counters()
        for chain in chains:
            chain_results, chain_counts = _run_chain(model, chain, prime_enabled, tail_ms)
            results.update(chain_results)
            _merge_prime_counters(counts, chain_counts)
        return results, counts

    import torch

    log.info("Warm-up load (builds/caches the TRT plan exactly once)...")
    warm = load_tts(model_dir, flags)
    del warm
    torch.cuda.empty_cache()

    import multiprocessing as mp

    total = sum(len(chain) for chain in chains)
    log.info("Synthesizing %d chunks across %d chapter chains on %d workers...", total, len(chains), n_parallel)
    ctx = mp.get_context("spawn")
    with ctx.Pool(n_parallel, initializer=_pool_init, initargs=(model_dir, flags)) as pool:
        outputs = pool.map(_pool_chain, [(chain, prime_enabled, tail_ms) for chain in chains])
    results = {}
    counts = _new_prime_counters()
    for chain_results, chain_counts in outputs:
        results.update(chain_results)
        _merge_prime_counters(counts, chain_counts)
    return results, counts


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------


def annotation_record(
    engine: str,
    cues: dict[str, dict[str, Any]],
    llm_settings: dict[str, Any] | None,
    contract_configured: bool,
    chapters_to_annotate: list[Any],
    checkpoint_count: int | None = None,
) -> dict[str, Any]:
    """Explicit annotation record for THIS run (#181 req 4).

    Every run produces one, including disabled annotation and resumes where
    all chapters came from checkpoints. The state is derived from observed
    facts — produced cues and restored checkpoints — not from the branch
    that happened to run: an unreachable LLM produces no annotations, and
    zero checkpoints is not a resume. checkpoint_count=None means unknown
    (standalone callers that did not load checkpoints).
    """
    produced = any(
        entry.get("cues") is not None
        for entry in cues.values()
    )
    if not llm_settings:
        state = "disabled:llm-unset"
    elif not contract_configured:
        state = "disabled:no-contract"
    elif not chapters_to_annotate:
        state = (
            "annotated:all-chapters-checkpointed"
            if checkpoint_count != 0 else "no-annotations-produced"
        )
    elif not produced:
        state = "no-annotations-produced"
    else:
        state = "annotated"
    return {
        "engine": engine,
        "state": state,
        "segments": {
            seg_id: {
                "cues": entry.get("cues"),
                "state_after": entry.get("state_after"),
            }
            for seg_id, entry in cues.items()
        },
    }


def write_annotation_record(
    path: pathlib.Path,
    engine: str,
    cues: dict[str, dict[str, Any]],
    llm_settings: dict[str, Any] | None,
    contract_configured: bool,
    chapters_to_annotate: list[Any],
    checkpoint_count: int | None = None,
) -> None:
    """Write annotated-script.json unconditionally."""
    path.write_text(json.dumps(
        annotation_record(
            engine, cues, llm_settings, contract_configured,
            chapters_to_annotate, checkpoint_count,
        ),
        indent=2,
    ))


def load_script(input_dir: pathlib.Path) -> dict[str, Any]:
    """Load and validate the narrator script."""
    script_path = input_dir / "script.json"
    if not script_path.exists():
        raise FileNotFoundError(f"Missing {script_path}")
    with open(script_path) as f:
        script = json.load(f)
    if not script.get("chapters"):
        raise ValueError("script.json has no chapters")
    return script


def load_metadata(input_dir: pathlib.Path) -> dict[str, Any]:
    """Load book metadata, falling back to script fields."""
    meta_path = input_dir / "metadata.json"
    if meta_path.exists():
        with open(meta_path) as f:
            return json.load(f)
    return {}


def build_output_metadata(
    title: str,
    author: str,
    script: dict[str, Any],
    chapter_info: list[dict[str, Any]],
    full_duration: float,
    style: str,
    recipe_version: str,
) -> dict[str, Any]:
    """The metadata.json block shipped with the audiobook.

    The narrator is resolved from the declared voice (tts.voice ->
    tts.voices), never hardcoded (#181 req 3).
    """
    return {
        "title": title,
        "author": author,
        "narrator": narrator_name(),
        "recipe": "michael-cosyvoice",
        "recipe_version": recipe_version,
        "performance_style": style,
        "language": script.get("language", "en"),
        "total_chapters": len(chapter_info),
        "total_duration_seconds": round(full_duration, 1),
        "sample_rate": PACK_SAMPLE_RATE,
        "mp3_bitrate": MP3_BITRATE,
        "m4b_codec": "aac",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def main() -> int:
    start_time = time.time()
    log.info("Recipe starting: input=%s output=%s", INPUT_DIR, OUTPUT_DIR)

    # Validate inputs
    if not INPUT_DIR.exists():
        log.error("Input directory %s does not exist", INPUT_DIR)
        return 1
    if not VOICE_PATH.exists():
        log.error("Voice file %s does not exist", VOICE_PATH)
        return 1

    # Zero-shot cloning is verbatim-transcript-or-fail (upstream's own
    # requirement; mismatch garbles output) — the transcript ships with
    # the recipe and its absence is a packaging error, not a fallback.
    if synthesis_mode() == "zero_shot" and not VOICE_TRANSCRIPT_PATH.exists():
        log.error("Reference transcript %s does not exist", VOICE_TRANSCRIPT_PATH)
        return 1

    # #181 req 3: the declared voice must name a reader BEFORE any synthesis.
    # A missing tts.voices entry is a declaration error, not a packaging-time
    # surprise after the model has already synthesized credits and chapters.
    try:
        narrator_name()
    except ValueError as exc:
        log.error("Voice declaration error: %s", exc)
        return 1

    # GPU or fail (#103): synthesis never runs CPU-only. A missing CUDA
    # device is a loud failure, not a silent ~27x slowdown — and the
    # engine would silently disable fp16/TRT on top of it.
    if get_device() != "cuda":
        log.error(
            "No CUDA device visible to the recipe — TTS is GPU-or-fail (#103). "
            "Check the worker's GPU device request (GPU_DEVICE)."
        )
        return 1

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "m4b").mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "mp3").mkdir(parents=True, exist_ok=True)
    # Chapter checkpoints (#196): the worker mounts a persistent directory
    # under the job's storage prefix at CHECKPOINT_DIR — outside the staging
    # tree it deletes between attempts — so a job-level retry resumes
    # completed chapters. A bare run without the env var keeps the legacy
    # in-output location.
    checkpoint_dir = pathlib.Path(os.environ.get("CHECKPOINT_DIR") or (OUTPUT_DIR / "checkpoint"))
    checkpoint_dir.mkdir(parents=True, exist_ok=True)

    # Load inputs
    script = load_script(INPUT_DIR)
    metadata = load_metadata(INPUT_DIR)
    title = metadata.get("title") or script.get("title", "Untitled")
    author = metadata.get("author") or script.get("author", "Unknown")
    style = os.environ.get("PERFORMANCE_STYLE", "neutral")
    recipe_version = os.environ.get("RECIPE_VERSION", "unknown")
    cover_path = INPUT_DIR / "cover.jpg"
    if not cover_path.exists():
        cover_env = os.environ.get("COVER_ART", "")
        if cover_env and pathlib.Path(cover_env).exists():
            cover_path = pathlib.Path(cover_env)
    seed = int(os.environ.get("RECIPE_SEED", str(declared_seed())))
    flags = engine_flags()
    n_parallel = parallel_workers()

    log.info(
        "Book: %s by %s (%d chapters), style=%s, seed=%d, fp16=%s, trt=%s, workers=%d",
        title, author, len(script["chapters"]), style, seed,
        flags["fp16"], flags["load_trt"], n_parallel,
    )

    # Stage 1 setup: LLM annotation — the SYSTEM layer builds the prompt
    # from the engine's DECLARED capabilities (#112); this recipe only
    # declares the engine (recipe.yaml -> engine/capabilities.yaml) and
    # its styles. The style base is the instruct backbone; per-segment
    # directions layer on top of it.
    llm_settings = load_llm_settings()
    contract = AnnotationContract.from_capabilities(CAPABILITIES_PATH)
    # The ANNOTATOR gets the full style prompt (styles/*.j2) — the docs
    # place the performance style in the LLM annotation prompt.
    style_rich = style_base(style)
    # The ENGINE gets a compact instruct (#114): instruct2's trained
    # distribution is SHORT directions — the 5-line style paragraph
    # was narrated verbatim. The declared style DESCRIPTION is the
    # compact phrase; fall back to the j2's first sentence.
    base_instruct = style_description(style) or style_rich.split(".")[0].strip()
    if contract.configured:
        default_instruct = compose_instruct(contract, base_instruct, None)
    else:
        # No declared contract: keep the engine's legacy static instruct.
        default_instruct = f"{SYSTEM_PROMPT} {base_instruct}{ENDOFPROMPT}"
    log.info("Instruct base (%d chars): %s", len(default_instruct), default_instruct[:120])
    annotation_cues: dict[str, dict[str, Any]] = {}
    annotation_stats: dict[str, int] = {}

    # Stage 2: plan every synthesis task first (annotation, hint strip,
    # chunking), then execute the whole set in one pass — serially on one
    # engine, or across worker processes (#93).
    temp_dir = tempfile.mkdtemp(prefix="recipe-")
    device = get_device()
    log.info("TTS device: %s", device)

    chapter_info: list[dict[str, Any]] = []
    existing_checkpoints: dict[int, pathlib.Path] = {}
    for f in checkpoint_dir.glob("chapter-*.wav"):
        try:
            ch_num = int(f.stem.split("-")[1])
            existing_checkpoints[ch_num] = f
        except (ValueError, IndexError):
            continue
    if existing_checkpoints:
        log.info("Loaded %d chapter checkpoints from %s", len(existing_checkpoints), checkpoint_dir)

    # Prompt-leak gate (#184): a restored checkpoint is audio an earlier
    # attempt synthesized, and the gate runs after checkpointing for chapters
    # mastered in THIS run — so a bad take the first attempt caught is sitting
    # in the checkpoint the retry trusts. Gate every restored checkpoint BEFORE
    # it is used: one that narrates prompt text is dropped here (file deleted,
    # chapter re-synthesized this run), never shipped untouched. ANY gate
    # failure here — a leak, or a take we could not verify (#18) — means the
    # checkpoint is not trustworthy and is dropped the same way: a restored
    # checkpoint that merely fails the job bricks every retry, because the
    # checkpoint outlives the attempt's staging tree (#196/#201) and the retry
    # reloads and re-refuses the same audio forever. Fail-closed is preserved
    # where it matters: a FRESH take that cannot be verified still fails the
    # job (that gate runs before the chapter is checkpointed).
    coverage = leak_gate.coverage_block(
        chapters_total=sum(1 for ch in script["chapters"] if ch.get("segments")),
        sample_seconds=leak_gate_sample_seconds(),
    )
    base_needles = gate_needles(contract, style, base_instruct, title, author)
    for ch_num in sorted(existing_checkpoints):
        cp_wav = existing_checkpoints[ch_num]
        try:
            gate_audio(cp_wav, base_needles, coverage, where=f"checkpoint chapter {ch_num}")
        except leak_gate.GateFailure as exc:
            log.error(
                "PROMPT LEAK GATE (%s) on checkpoint chapter %d: %s — dropping the "
                "checkpoint, re-synthesizing this chapter",
                exc.verdict, ch_num, exc,
            )
            cp_wav.unlink(missing_ok=True)
            del existing_checkpoints[ch_num]
            continue
        coverage["chapters_checked"] += 1

    # Stage 1 execution: annotate every non-checkpointed chapter BEFORE
    # task planning — chapters in parallel bounded by the declared LLM
    # seats, segments serial within a chapter with state passing (docs:
    # recipe-schema.md Chunk Strategy). Cues are metadata keyed by
    # segment ID; the clean script stays the single text authority.
    chapters_to_annotate = [
        ch for ch in script["chapters"]
        if ch.get("segments") and ch.get("chapter") not in existing_checkpoints
    ]
    if llm_settings and contract.configured:
        slots = max(1, int(llm_settings.get("slots") or 2))
        log.info(
            "LLM annotation enabled (engine=%s, declared tags=%s, seats=%d, model=%s)",
            contract.engine, sorted(contract.declared_tag_set), slots, llm_settings["model"],
        )
        if chapters_to_annotate:
            if slots == 1 or len(chapters_to_annotate) == 1:
                for ch in chapters_to_annotate:
                    cues_map, stats = annotate_chapter(ch, contract, llm_settings, style, style_rich)
                    annotation_cues.update(cues_map)
                    _merge_annotation_stats(annotation_stats, stats)
            else:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=min(slots, len(chapters_to_annotate))) as pool:
                    results = pool.map(
                        lambda ch: annotate_chapter(ch, contract, llm_settings, style, style_rich),
                        chapters_to_annotate,
                    )
                    for cues_map, stats in results:
                        annotation_cues.update(cues_map)
                        _merge_annotation_stats(annotation_stats, stats)
            log.info("Annotation pass complete: %s", annotation_stats)
    elif llm_settings:
        log.info("LLM set but the engine declares no annotation contract — clean text")
    else:
        log.info("LLM annotation disabled (LLM_BASE_URL/LLM_MODEL not set), using clean text")

    # #181 req 4: the record ships on EVERY run, including disabled annotation
    # and resumes where every chapter came from a checkpoint. The state field
    # says which branch ran so the file is never silently absent.
    annotated_path = OUTPUT_DIR / "annotated-script.json"
    write_annotation_record(
        annotated_path, contract.engine, annotation_cues,
        llm_settings, contract.configured, chapters_to_annotate,
        len(existing_checkpoints),
    )
    log.info("Annotation record (%d segments) -> %s", len(annotation_cues), annotated_path)

    # The gate's needles now carry every per-segment direction the annotator
    # emitted — the exact strings the engine is handed in instruct2 mode. A
    # chapter restored from a checkpoint was gated above with the prompt-only
    # set (its directions are not re-derived on a resumed run).
    needles = gate_needles(
        contract, style, base_instruct, title, author,
        [
            str((entry.get("cues") or {}).get("direction") or "")
            for entry in annotation_cues.values()
        ],
    )
    log.info(
        "Prompt-leak gate: %d needles %s, sample_seconds=%s",
        len(needles), leak_gate.needle_counts(needles), leak_gate_sample_seconds(),
    )

    chains: list[list[tuple]] = []
    chapter_wav_lists: dict[int, list[pathlib.Path]] = {}
    next_idx = 0

    for chapter in script["chapters"]:
        ch_num = chapter.get("chapter", len(chapter_info) + 1)
        ch_title = chapter.get("title", f"Chapter {ch_num}")
        segments = chapter.get("segments", [])
        if not segments:
            continue

        # Checkpointed chapters skip synthesis entirely.
        if ch_num in existing_checkpoints:
            cp_wav = existing_checkpoints[ch_num]
            chapter_info.append({"chapter": ch_num, "title": ch_title, "wav": cp_wav, "mastered": cp_wav})
            log.info("Chapter %d loaded from checkpoint", ch_num)
            continue

        ch_temp_dir = pathlib.Path(temp_dir) / f"ch{ch_num:03d}"
        ch_temp_dir.mkdir(parents=True, exist_ok=True)
        wav_list: list[pathlib.Path] = []
        chapter_chain: list[tuple] = []

        for i, seg in enumerate(segments):
            seg_id = seg.get("id", f"seg-{i:03d}")
            text = seg.get("text", "").strip()
            if not text:
                continue

            # Engine input composed from the CLEAN text plus this
            # segment's cues (#112): declared inline tags only, never a
            # second text copy. No cues -> the clean text as written.
            entry = annotation_cues.get(seg_id) or {}
            cues = entry.get("cues") or {}
            tts_text = compose_tts_text(text, cues)

            # Per-segment instruct: style base plus the cue direction,
            # wrapped per the engine's declared instruct format.
            if contract.configured:
                seg_instruct = compose_instruct(contract, base_instruct, cues.get("direction"))
            else:
                seg_instruct = default_instruct

            # Chunk long text
            chunks = chunk_text(tts_text)
            for j, chunk in enumerate(chunks):
                wav_name = f"{seg_id}-{j:02d}.wav" if len(chunks) > 1 else f"{seg_id}.wav"
                wav_path = ch_temp_dir / wav_name
                # #115: fragments are this chunk's transcript — the priming
                # pair for the NEXT chunk in the chapter chain.
                chapter_chain.append((next_idx, chunk, split_sentences(chunk), str(wav_path), seg_instruct, seed))
                wav_list.append(wav_path)
                next_idx += 1

        chapter_wav_lists[ch_num] = wav_list
        chapter_info.append({"chapter": ch_num, "title": ch_title, "temp_dir": ch_temp_dir})
        if chapter_chain:
            chains.append(chapter_chain)

    # Credits synthesize through the same chain path — standalone
    # single-chunk chains (canonical priming).
    credits_dir = pathlib.Path(temp_dir) / "credits"
    credits_dir.mkdir(parents=True, exist_ok=True)
    opening_text = f"{title}. By {author}. An audiobook."
    closing_text = f"Thank you for listening to {title}."
    opening_wav = credits_dir / "opening.wav"
    closing_wav = credits_dir / "closing.wav"
    opening_idx = next_idx
    chains.append([(opening_idx, opening_text, split_sentences(opening_text), str(opening_wav), default_instruct, seed)])
    next_idx += 1
    closing_idx = next_idx
    chains.append([(closing_idx, closing_text, split_sentences(closing_text), str(closing_wav), default_instruct, seed)])
    next_idx += 1

    # Flat view for failure accounting and segment_failures naming.
    tasks = [task for chain in chains for task in chain]
    total_segments = next_idx - 2  # chapter chunks only; credits excluded

    if total_segments <= 0 and not existing_checkpoints:
        log.error("No chapters were generated")
        return 1

    # Stage 2 execution — chapter chains (#115): the pool distributes
    # chains (chapters in flight); each chain runs serially with
    # rolling-reference tone priming.
    model_dir = resolve_model_dir()
    synth_start = time.time()
    errors, prime_counts = synthesize_chains(chains, model_dir, flags, n_parallel, priming_enabled(), priming_tail_ms())
    synthesis_seconds = time.time() - synth_start

    # Failed chunks (#182): no silence fallback. A chunk that failed all
    # TTS_CHUNK_ATTEMPTS attempts fails the job, and every failed segment —
    # chapter chunks AND credits — is reported by id in failed_segments.
    failed_segments = {
        pathlib.Path(tasks[idx][3]).name: str(errors[idx])
        for idx in range(len(tasks))
        if errors.get(idx) is not None
    }
    if failed_segments:
        for name, err in failed_segments.items():
            log.error("TTS chunk failed after %d attempts: %s (%s)", TTS_CHUNK_ATTEMPTS, name, err)
        log.error(
            "Job failed: %d of %d chunks failed after %d attempts: %s",
            len(failed_segments), len(tasks), TTS_CHUNK_ATTEMPTS, ", ".join(sorted(failed_segments)),
        )
        return 1

    # Assemble per-chapter WAVs in task order — deterministic regardless of
    # which worker synthesized which chunk.
    for ch in chapter_info:
        if "mastered" in ch:
            continue
        wav_list = chapter_wav_lists.get(ch["chapter"], [])
        ch_temp_dir = ch.pop("temp_dir")
        if not wav_list:
            continue
        ch_wav = ch_temp_dir / f"chapter-{ch['chapter']:03d}.wav"
        # Crossfade joins per the docs' tts.overlap_ms — the rendered-audio
        # tone handoff between chunks and segments (voice-recipe.md).
        crossfade_join(wav_list, ch_wav, declared_overlap_ms())
        ch["wav"] = ch_wav
        log.info("Chapter %d complete", ch["chapter"])

    if not any("wav" in ch for ch in chapter_info):
        log.error("No chapters were generated")
        return 1

    # Stage 3: Mastering
    log.info("Mastering audio...")
    mastered_dir = pathlib.Path(temp_dir) / "mastered"
    mastered_dir.mkdir(parents=True, exist_ok=True)

    mastered_chapters: list[pathlib.Path] = []
    for ch in chapter_info:
        # Chapters loaded from checkpoint already have their mastered WAV
        if "mastered" in ch:
            mastered_chapters.append(ch["mastered"])
            continue
        mastered = mastered_dir / f"chapter-{ch['chapter']:03d}.wav"
        master_wav(ch["wav"], mastered)
        # #184: gate the mastered chapter BEFORE checkpointing it. The
        # checkpoint survives a failed attempt by design (#196/#201), so a
        # leak found after the copy is a leak the retry ships untouched.
        try:
            gate_audio(mastered, needles, coverage, where=f"chapter {ch['chapter']}")
        except leak_gate.GateFailure as exc:
            return fail_on_gate(exc)
        coverage["chapters_checked"] += 1
        # Checkpoint the mastered WAV for resume
        cp_path = checkpoint_dir / f"chapter-{ch['chapter']:03d}.wav"
        tmp_path = cp_path.with_suffix(".tmp")
        shutil.copy2(mastered, tmp_path)
        tmp_path.rename(cp_path)
        mastered_chapters.append(mastered)
        ch["mastered"] = mastered
        log.info("Chapter %d mastered, gated and checkpointed", ch["chapter"])

    mastered_opening = mastered_dir / "opening.wav"
    mastered_closing = mastered_dir / "closing.wav"
    master_wav(opening_wav, mastered_opening)
    master_wav(closing_wav, mastered_closing)

    # #184 / #175: the opening credits must actually read this book's title
    # and author — "Tradoop Try and High T.A.S.T.A.M. T.A.S. Book" shipped.
    try:
        credit = gate_credit(mastered_opening, title, author, needles, coverage)
    except leak_gate.GateFailure as exc:
        return fail_on_gate(exc)
    log.info(
        "Opening credits gated: title %.2f, author %.2f",
        credit["title_ratio"], credit["author_ratio"],
    )

    coverage["audio_total_s"] = round(
        sum(get_audio_duration(ch["mastered"]) for ch in chapter_info), 1
    )

    # Stage 4: Packaging
    log.info("Packaging...")
    layout = output_layout()

    # Per-chapter MP3s
    for ch in chapter_info:
        mp3_path = layout["mp3_dir"] / chapter_filename(ch["chapter"])
        wav_to_mp3(ch["mastered"], mp3_path)

    # Credits MP3s
    wav_to_mp3(mastered_opening, layout["opening_credits"])
    wav_to_mp3(mastered_closing, layout["closing_credits"])

    # Full audiobook WAV (for M4B and retail sample)
    full_wav = mastered_dir / "full.wav"
    all_mastered = [mastered_opening] + mastered_chapters + [mastered_closing]
    concat_wavs(all_mastered, full_wav)

    # M4B with chapters
    full_duration = get_audio_duration(full_wav)
    m4b_chapters = []
    current_ms = 0
    # Opening credits chapter
    opening_dur_ms = int(get_audio_duration(mastered_opening) * 1000)
    m4b_chapters.append({"start_ms": 0, "end_ms": opening_dur_ms, "title": "Opening Credits"})
    current_ms = opening_dur_ms
    for ch in chapter_info:
        ch_dur_ms = int(get_audio_duration(ch["mastered"]) * 1000)
        m4b_chapters.append({"start_ms": current_ms, "end_ms": current_ms + ch_dur_ms, "title": ch["title"]})
        current_ms += ch_dur_ms
    closing_dur_ms = int(get_audio_duration(mastered_closing) * 1000)
    m4b_chapters.append({"start_ms": current_ms, "end_ms": current_ms + closing_dur_ms, "title": "Closing Credits"})

    build_m4b_from_wav(full_wav, layout["m4b"], title, author, cover_path, m4b_chapters)

    # Retail sample: first ~75 seconds
    trim_to_duration(full_wav, layout["retail_sample"].with_suffix(".wav"), RETAIL_SAMPLE_SECONDS)
    wav_to_mp3(layout["retail_sample"].with_suffix(".wav"), layout["retail_sample"])

    # Prompt-leak gate, final sweep (#184): the listener-facing retail sample
    # is the one check that also hears the joins between chapters. Same
    # needles, minus the title/author the credits legitimately say.
    try:
        gate_audio(
            layout["retail_sample"], leak_gate.without_identity(needles), coverage,
            where="retail sample", account=False,
        )
    except leak_gate.GateFailure as exc:
        return fail_on_gate(exc)
    coverage["retail_sample_checked_s"] = round(get_audio_duration(layout["retail_sample"]), 1)

    # Metadata
    output_metadata = build_output_metadata(
        title, author, script, chapter_info, full_duration, style, recipe_version,
    )
    layout["metadata"].write_text(json.dumps(output_metadata, indent=2))

    # QC report
    # QC: MEASURE the final audiobook against the documented ACX spec
    # (#113-class fix: the old report hardcoded acx_compliant=true).
    # ACX compliance is measured on the shipped deliverable, not the
    # pre-encode WAV (#183): the AAC encode inside the M4B can move loudness
    # and true peak across the window, so the verdict must read the bytes
    # that actually ship.
    acx = acx_verdict(layout["m4b"])
    log.info(
        "ACX measured: LUFS=%s peak=%s dB floor=%s dB -> compliant=%s",
        acx["measured"]["integrated_lufs"], acx["measured"]["true_peak_db"],
        acx["measured"]["noise_floor_db"], acx["acx_compliant"],
    )
    # Per-segment synthesis failures with their reasons (#111): the count
    # alone hid the cause; the recipe log dies with the container. (#182:
    # the job fails before QC when any chunk fails, so this is empty on
    # success — kept for the report schema; index 3 is the output path.)
    segment_failures = {
        pathlib.Path(tasks[idx][3]).name: str(errors[idx])
        for idx in range(len(tasks))
        if errors.get(idx) is not None
    }

    # Packaging claims are read back from the shipped bytes (#185): the old
    # report printed m4b_ftyp/m4b_stik whether or not the patch landed.
    packaging = m4b_report(layout["m4b"])

    qc_report = {
        "acx_compliant": acx["acx_compliant"],
        # Which file the verdict measured (#183): the shipped M4B bytes,
        # not the pre-encode WAV. Recorded so the report is auditable.
        "acx_measured_file": str(layout["m4b"]),
        "reference_hash": f"sha256:{__import__('hashlib').sha256(VOICE_PATH.read_bytes()).hexdigest()}",
        "acx_measurements": acx["measured"],
        "acx_checks": acx["checks"],
        "segment_failures": segment_failures,
        "prompt_leak_gate": leak_gate.build_report_block(
            needles=needles,
            coverage=coverage,
            credit=credit,
            transcribed=True,
            engine=f"{LEAK_GATE_ENGINE_PREFIX}{leak_gate_model_name()}",
            verdict="pass",
        ),
        "total_chapters": len(chapter_info),
        "total_segments": total_segments,
        "failed_segments": failed_segments,
        "total_duration_seconds": round(full_duration, 1),
        "sample_rate": PACK_SAMPLE_RATE,
        "channels": 1,
        "files": {
            "m4b": str(layout["m4b"].relative_to(OUTPUT_DIR)),
            "mp3_chapters": [chapter_filename(ch["chapter"]) for ch in chapter_info],
            "opening_credits": "mp3/opening-credits.mp3",
            "closing_credits": "mp3/closing-credits.mp3",
            "retail_sample": "mp3/retail-sample.mp3",
        },
        "checks": {
            "m4b_ftyp": packaging["ftyp_major_brand"],
            "m4b_stik": packaging["stik"],
            "m4b_chapters": packaging["chapter_count"],
            "mp3_bitrate": MP3_BITRATE,
            "sample_rate": PACK_SAMPLE_RATE,
            "loudness_target": f"I={mastering_target_lufs():g} LUFS",
        },
        "m4b_packaging": packaging,
        "engine": {
            "name": "cosyvoice3",
            "model_repo": declared_model_repo(),
            "model_revision": declared_model_revision(),
            "mode": synthesis_mode(),
            "voice": _declared_voice,
            "seed": seed,
            "fp16": flags["fp16"],
            "trt_flow": flags["load_trt"],
            "parallel_workers": n_parallel,
            "priming": {
                "enabled": priming_enabled(),
                "tail_ms": priming_tail_ms(),
                "counters": prime_counts,
            },
            "synthesis_seconds": round(synthesis_seconds, 1),
            "synthesis_rtf": round(synthesis_seconds / full_duration, 3) if full_duration else None,
        },
        "llm_annotation": llm_settings is not None,
        "annotation": {
            "engine_contract": contract.engine if contract.configured else None,
            "stats": annotation_stats,
        },
        "device": device,
        "elapsed_seconds": round(time.time() - start_time, 1),
    }
    layout["qc_report"].write_text(json.dumps(qc_report, indent=2))

    # Cleanup
    shutil.rmtree(temp_dir, ignore_errors=True)

    log.info(
        "Prompt-leak gate passed: %d/%d chapters, %.1fs of %.1fs audio gated",
        coverage["chapters_checked"], coverage["chapters_total"],
        coverage["audio_checked_s"], coverage["audio_total_s"],
    )
    log.info("Recipe complete in %.1fs: %s", time.time() - start_time, layout["m4b"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
