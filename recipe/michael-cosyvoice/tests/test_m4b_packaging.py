"""Real-file M4B packaging tests (#185) — the container is built, not faked.

Every assertion reads the bytes of a file this test built through the
recipe's own ``build_m4b_from_wav``: a ``stik`` that parses inside
``moov/udta/meta/ilst``, chapter markers whose count and timestamps match
the segments handed to the muxer, and an ``ftyp`` brand of ``M4B ``.
ffprobe is run where available for an independent read of the same facts.

A test that asserts a constant instead of parsing the file cannot catch
the bug this file guards against: the old code appended a 12-byte `stik`
after `mdat` whose size field claimed 8, so the atom looked present to a
byte scan and absent to every player.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import struct
import subprocess
import sys

import pytest

RECIPE_ROOT = pathlib.Path(__file__).resolve().parents[2]  # <repo>/recipe
sys.path.insert(0, str(RECIPE_ROOT / "michael-cosyvoice"))
sys.path.insert(0, str(RECIPE_ROOT))
sys.modules.pop("run", None)

from common import mp4  # noqa: E402

import run  # noqa: E402

CHAPTERS = [
    {"start_ms": 0, "end_ms": 2000, "title": "Opening Credits"},
    {"start_ms": 2000, "end_ms": 4000, "title": "Chapter One"},
    {"start_ms": 4000, "end_ms": 6000, "title": "Closing Credits"},
]
EXPECTED_STARTS = [0.0, 2.0, 4.0]
EXPECTED_TITLES = [chapter["title"] for chapter in CHAPTERS]


def _ffmpeg_available() -> bool:
    return bool(shutil.which("ffmpeg"))


@pytest.fixture(scope="module")
def built_m4b(tmp_path_factory) -> pathlib.Path:
    if not _ffmpeg_available():
        pytest.skip("ffmpeg is required to build a real M4B")
    work = tmp_path_factory.mktemp("m4b-packaging")
    wav = work / "tone.wav"
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=44100",
            "-t", "6", "-ac", "1", "-ar", "44100", str(wav),
        ],
        check=True,
    )
    m4b = work / "audiobook.m4b"
    run.build_m4b_from_wav(wav, m4b, "Probe Book", "Probe Author", None, CHAPTERS)
    return m4b


def test_ftyp_declares_the_m4b_brand(built_m4b):
    data = built_m4b.read_bytes()
    ftyp = mp4.read_ftyp(data)
    assert ftyp["major_brand"] == b"M4B "
    assert b"M4B " in ftyp["compatible_brands"]


def test_stik_is_a_well_formed_ilst_entry(built_m4b):
    data = built_m4b.read_bytes()
    ilst = mp4.find_box(data, (b"moov", b"udta", b"meta", b"ilst"))
    assert ilst is not None, "the muxer wrote no moov/udta/meta/ilst"

    entry = mp4.find_box(data, (b"moov", b"udta", b"meta", b"ilst", b"stik"))
    assert entry is not None, "stik is missing from moov/udta/meta/ilst"
    # 8-byte entry header + 8-byte data header + 4-byte type + 4-byte locale
    # + a 1-byte value: a stik entry is 25 bytes, and its data box is 17.
    data_box = mp4.find_box(data, (b"moov", b"udta", b"meta", b"ilst", b"stik", b"data"))
    assert data_box is not None
    assert entry.size == 25 and data_box.size == 17
    assert struct.unpack_from(">I", data, data_box.body)[0] == mp4.DATA_TYPE_INT
    assert data[data_box.end - 1] == 2, "stik must say 2 (audiobook)"
    assert mp4.read_stik(data) == 2

    top_level = [box.type for box in mp4.iter_boxes(data)]
    assert b"stik" not in top_level, "stik must not live outside moov/udta/meta/ilst"


def test_chapter_count_matches_the_segments(built_m4b):
    report = mp4.report(built_m4b.read_bytes())
    assert len(report["chapters"]) == len(CHAPTERS)
    assert report["chapter_track_samples"] == len(CHAPTERS)


def test_chapter_markers_carry_the_segment_titles_and_starts(built_m4b):
    report = mp4.report(built_m4b.read_bytes())
    starts = [start for start, _ in report["chapters"]]
    titles = [title for _, title in report["chapters"]]
    assert titles == EXPECTED_TITLES
    assert starts == pytest.approx(EXPECTED_STARTS, abs=0.05)


def test_chapter_timestamps_are_monotonic_and_inside_the_file(built_m4b):
    report = mp4.report(built_m4b.read_bytes())
    duration = report["duration_seconds"]
    assert duration == pytest.approx(6.0, abs=0.2)
    starts = [start for start, _ in report["chapters"]]
    assert starts == sorted(starts)
    assert all(0.0 <= start < duration for start in starts)


def test_the_built_container_validates_against_its_declared_chapter_count(built_m4b):
    assert mp4.validate_m4b(built_m4b, expect_chapters=len(CHAPTERS)) == []


def test_chunk_offsets_still_point_into_mdat(built_m4b):
    """The stik insert moved mdat; every sample offset must move with it."""
    data = built_m4b.read_bytes()
    mdat = mp4.find_box(data, (b"mdat",))
    assert mdat is not None
    offsets = mp4.chunk_offsets(data)
    assert offsets, "no stco/co64 offsets found"
    assert all(mdat.body <= offset < mdat.end for offset in offsets)


def test_the_old_appended_stik_shape_is_rejected(built_m4b):
    data = built_m4b.read_bytes()
    old_patch = struct.pack(">I", 8) + b"stik" + struct.pack(">I", 2)
    errors = mp4.check_m4b(data + old_patch, expect_chapters=len(CHAPTERS))
    assert any("stik" in error for error in errors)
    assert any("parse" in error or "top-level" in error for error in errors)


def test_ffprobe_reads_the_same_chapters_and_brand(built_m4b):
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is not installed")
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_chapters", "-of", "json", str(built_m4b)],
        check=True, capture_output=True, text=True,
    )
    payload = json.loads(probe.stdout)
    assert payload["format"]["tags"]["major_brand"].strip() == "M4B"
    chapters = payload["chapters"]
    assert [chapter["tags"]["title"] for chapter in chapters] == EXPECTED_TITLES
    assert [float(chapter["start_time"]) for chapter in chapters] == pytest.approx(
        EXPECTED_STARTS, abs=0.05
    )
    assert probe.stderr.strip() == ""


def test_ffmpeg_decodes_the_patched_file_without_complaint(built_m4b):
    if not _ffmpeg_available():
        pytest.skip("ffmpeg is required to decode")
    decode = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(built_m4b), "-f", "null", "-"],
        capture_output=True, text=True,
    )
    assert decode.returncode == 0
    assert decode.stderr.strip() == ""
