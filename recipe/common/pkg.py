"""Engine-neutral packaging: M4B container, chapter MP3s, output layout.

One definition (consolidation issue tracks the CosyVoice recipe's older
local copy). All container parameters are passed in; nothing reads a
recipe.yaml here.
"""

from __future__ import annotations

import logging
import pathlib
import subprocess
from typing import Any

from common.mp4 import insert_chpl, insert_stik, read_chpl, report, validate_m4b

log = logging.getLogger("recipe.pkg")


def chapter_filename(chapter_number: int) -> str:
    return f"chapter-{chapter_number:03d}.mp3"


def output_layout(output_dir: pathlib.Path) -> dict[str, pathlib.Path]:
    return {
        "m4b": output_dir / "m4b" / "audiobook.m4b",
        "mp3_dir": output_dir / "mp3",
        "opening_credits": output_dir / "mp3" / "opening-credits.mp3",
        "closing_credits": output_dir / "mp3" / "closing-credits.mp3",
        "retail_sample": output_dir / "mp3" / "retail-sample.mp3",
        "metadata": output_dir / "metadata.json",
        "qc_report": output_dir / "qc-report.json",
    }


def build_m4b_from_wav(
    wav_path: pathlib.Path,
    m4b_path: pathlib.Path,
    title: str,
    author: str,
    narrator: str,
    aac_bitrate: str,
    pack_rate: int,
    cover_path: pathlib.Path | None = None,
    chapters: list[dict[str, Any]] | None = None,
) -> None:
    """Encode a WAV to M4B with ftyp=M4B, metadata, and chapters via ffmpeg.

    All inputs first, then output options (#109). The mp4 muxer is forced
    because the .m4b-extension default (ipod muxer) rejects mjpeg covers.
    The documented audiobook claims are then made true and read back by
    finalize_m4b: stik inside moov/udta/meta/ilst, Nero chpl markers
    alongside the QuickTime chapter track, and a box-level validation
    that raises instead of shipping a container that disagrees.
    """
    m4b_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(wav_path)]
    has_cover = bool(cover_path and cover_path.exists())
    if has_cover:
        cmd += ["-i", str(cover_path)]
    if chapters:
        chapter_file = m4b_path.with_suffix(".chapters")
        lines = ["; FFmpeg meta file", "; FORMAT chaps"]
        for ch in chapters:
            start_ms = int(ch.get("start_ms", 0))
            end_ms = int(ch.get("end_ms", start_ms + 1000))
            ch_title = ch.get("title", "Chapter")
            lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={start_ms}", f"END={end_ms}", f"title={ch_title}"]
        chapter_file.write_text("\n".join(lines) + "\n")
        cmd += ["-f", "ffmetadata", "-i", str(chapter_file)]

    cmd += ["-f", "mp4", "-brand", "M4B "]
    if has_cover:
        cmd += ["-map", "0:a", "-map", "1:v", "-c:v", "mjpeg", "-disposition:v:0", "attached_pic"]
    else:
        cmd += ["-map", "0:a"]
    cmd += [
        "-c:a", "aac", "-b:a", aac_bitrate, "-ar", str(pack_rate), "-ac", "1",
        "-movflags", "+faststart",
        "-metadata", f"title={title}",
        "-metadata", f"artist={author}",
        "-metadata", f"album={title}",
        "-metadata", f"album_artist={narrator}",
        "-metadata", f"composer={narrator}",
        "-metadata", "genre=Audiobook",
    ]
    if has_cover:
        cmd += ["-metadata:s:v:0", "title=Cover Art", "-metadata:s:v:0", "comment=Cover Art"]
    cmd.append(str(m4b_path))
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"M4B ffmpeg failed ({exc.returncode}): {(exc.stderr or '').strip()[:800]}") from exc

    finalize_m4b(m4b_path, chapters or [], expect_chapters=len(chapters) if chapters else None)


def finalize_m4b(
    m4b_path: pathlib.Path,
    chapters: list[dict[str, Any]] | None = None,
    expect_chapters: int | None = None,
) -> dict[str, Any]:
    """Make the documented packaging claims true, then read the file back.

    ffmpeg writes the QuickTime chapter text track and (5.1 and newer) the
    Nero ``chpl`` atom, but it never writes ``stik`` — the audiobook flag
    Apple Books uses for resume position and Books placement (#185). The
    claim is only true if the atom lands inside ``moov/udta/meta/ilst``
    where players read it, never appended after ``mdat``.

    ``chpl`` is written here only when the muxer did not write one; when
    it did, it is verified rather than duplicated. The finished file is
    then validated by reading its boxes, and a container that does not
    match the declarations raises instead of shipping.
    """
    insert_stik(m4b_path)
    if chapters and read_chpl(m4b_path.read_bytes()) is None:
        insert_chpl(m4b_path, chapters)
        log.info("Nero chapters written: %d markers (chpl atom)", len(chapters))

    errors = validate_m4b(m4b_path, expect_chapters=expect_chapters)
    if errors:
        raise RuntimeError(
            f"M4B packaging invalid ({m4b_path.name}): " + "; ".join(errors)
        )
    return m4b_report(m4b_path)


def m4b_report(m4b_path: pathlib.Path) -> dict[str, Any]:
    """Measured packaging facts, for the QC report (never asserted)."""
    measured = report(m4b_path.read_bytes())
    return {
        "ftyp_major_brand": measured["major_brand"].strip(),
        "compatible_brands": [b.strip() for b in measured["compatible_brands"]],
        "stik": measured["stik"],
        "chapter_count": len(measured["chapters"] or []),
        "chapter_titles": [title for _, title in (measured["chapters"] or [])],
        "chapter_starts_seconds": [round(start, 3) for start, _ in (measured["chapters"] or [])],
        "chapter_track_samples": measured["chapter_track_samples"],
        "duration_seconds": None
        if measured["duration_seconds"] is None
        else round(measured["duration_seconds"], 3),
        "top_level_boxes": measured["top_level_boxes"],
    }
