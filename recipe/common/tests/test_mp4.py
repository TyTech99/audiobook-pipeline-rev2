"""Box-level tests for recipe/common/mp4.py (#185) — no ffmpeg required.

The synthetic container here is the smallest thing that has the shape a
real M4B does: ftyp brand, moov with mvhd/trak/udta, an ilst entry to put
stik in, a chpl marker list, a text chapter track, and a stco pointing
into mdat so an insertion that forgets to shift sample offsets fails the
test instead of the ear.
"""

from __future__ import annotations

import struct

import pytest

from common import mp4


def box(type_: bytes, *parts: bytes) -> bytes:
    body = b"".join(parts)
    return struct.pack(">I", 8 + len(body)) + type_ + body


def full_box(type_: bytes, body: bytes = b"", version: int = 0, flags: int = 0) -> bytes:
    return box(type_, bytes([version]) + flags.to_bytes(3, "big") + body)


def text_track(sample_count: int, chunk_offset: int) -> bytes:
    """A minimal QuickTime chapter track: hdlr=text plus stsz and stco."""
    hdlr = full_box(b"hdlr", b"\x00" * 4 + b"text" + b"\x00" * 12)
    stsz = full_box(b"stsz", struct.pack(">I", 0) + struct.pack(">I", sample_count))
    stco = full_box(b"stco", struct.pack(">I", 1) + struct.pack(">I", chunk_offset))
    return box(b"trak", box(b"mdia", hdlr, box(b"minf", box(b"stbl", stsz, stco))))


def audio_track(chunk_offset: int) -> bytes:
    hdlr = full_box(b"hdlr", b"\x00" * 4 + b"soun" + b"\x00" * 12)
    stco = full_box(b"stco", struct.pack(">I", 1) + struct.pack(">I", chunk_offset))
    return box(b"trak", box(b"mdia", hdlr, box(b"minf", box(b"stbl", stco))))


def ilst(*entries: bytes) -> bytes:
    return box(b"ilst", b"".join(entries))


def udta_with_meta(*entries: bytes) -> bytes:
    hdlr = bytes.fromhex(
        "0000002168646c72" "00000000" "00000000" "6d646972" "6170706c"
        "00000000" "00000000" "00"
    )
    return box(b"udta", full_box(b"meta", hdlr + ilst(*entries)))


def text_entry(tag: bytes, value: str) -> bytes:
    payload = value.encode("utf-8")
    data = struct.pack(">I", 16 + len(payload)) + b"data" + struct.pack(">I", 1) + b"\x00" * 4 + payload
    return box(tag, data)


def synth_m4b(chapters: list[tuple[float, str]] | None = None, *, stik: int | None = 2,
              with_chpl: bool = True, with_track: bool = True, duration_ms: int = 6000) -> bytes:
    """Build a small but structurally real M4B; ``mdat`` sits after ``moov``."""
    ftyp = box(b"ftyp", b"M4B " + struct.pack(">I", 0) + b"M4B " + b"iso2")
    payload = b"\x00" * 32
    # chunk offsets are absolute: mdat body starts after ftyp and moov, and
    # moov's size is not known until it is built, so iterate to a fixed point.
    chunk_offset = len(ftyp) + 0
    moov = b""
    for _ in range(3):
        parts = [
            full_box(b"mvhd", b"\x00" * 8 + struct.pack(">I", 1000) + struct.pack(">I", duration_ms)),
        ]
        if chapters and with_chpl:
            parts.append(mp4.chpl_payload([{"start_ms": int(start * 1000), "title": title} for start, title in chapters]))
        parts.append(audio_track(chunk_offset))
        if with_track:
            parts.append(text_track(len(chapters or []), chunk_offset))
        entries = [text_entry(b"\xa9nam", "Synthetic Book")]
        if stik is not None:
            entries.append(mp4.stik_entry(stik))
        parts.append(udta_with_meta(*entries))
        moov = box(b"moov", *parts)
        new_offset = len(ftyp) + len(moov) + 8
        if new_offset == chunk_offset:
            break
        chunk_offset = new_offset
    return ftyp + moov + box(b"mdat", payload)


CHAPTERS = [(0.0, "Opening Credits"), (2.0, "Chapter One"), (4.0, "Closing Credits")]


def test_synthetic_container_is_valid():
    data = synth_m4b(CHAPTERS)
    assert mp4.check_m4b(data, expect_chapters=3) == []


def test_report_reads_brand_stik_chapters_and_duration():
    report = mp4.report(synth_m4b(CHAPTERS))
    assert report["major_brand"] == "M4B "
    assert report["stik"] == 2
    assert report["chapters"] == CHAPTERS
    assert report["chapter_track_samples"] == 3
    assert report["duration_seconds"] == pytest.approx(6.0)
    assert report["top_level_boxes"] == ["ftyp", "moov", "mdat"]


def test_chpl_round_trip_is_byte_exact():
    payload = mp4.chpl_payload(
        [{"start_ms": 0, "title": "One"}, {"start_ms": 2500, "title": "Two"}]
    )
    data = box(b"moov", payload)
    assert mp4.read_chpl(data) == [(0.0, "One"), (2.5, "Two")]


def test_chpl_parser_rejects_trailing_bytes():
    # two markers written, count lowered to one: the parser must not silently
    # stop at the count and leave bytes behind
    payload = bytearray(mp4.chpl_payload([{"start_ms": 0, "title": "One"}, {"start_ms": 1000, "title": "Two"}]))
    payload[8 + 8] = 1  # box header 8 + version/flags/reserved 8 -> the count byte
    data = box(b"moov", bytes(payload))
    with pytest.raises(mp4.Mp4Error, match="trailing"):
        mp4.read_chpl(data)


def test_iter_boxes_rejects_a_box_that_overruns_its_parent():
    # The old splice grew `moov` by 4 bytes it never placed inside it.
    broken = box(b"moov", box(b"mvhd", b"\x00" * 20))[:-4]
    with pytest.raises(mp4.Mp4Error):
        mp4.iter_boxes(box(b"ftyp", b"M4B ") + broken)


def test_appended_stik_box_is_reported_not_accepted():
    data = synth_m4b(CHAPTERS, stik=None)
    # exactly what _patch_stik used to append: 12 bytes whose size field
    # claims 8, placed after mdat where no player looks
    old_patch = struct.pack(">I", 8) + b"stik" + struct.pack(">I", 2)
    errors = mp4.check_m4b(data + old_patch, expect_chapters=3)
    assert any("does not parse cleanly" in error for error in errors)
    assert any("no stik entry" in error for error in errors)


def test_a_well_formed_but_stray_top_level_stik_is_named():
    data = synth_m4b(CHAPTERS, stik=None)
    stray = struct.pack(">I", 12) + b"stik" + struct.pack(">I", 2)
    errors = mp4.check_m4b(data + stray, expect_chapters=3)
    assert any("top-level" in error and "stik" in error for error in errors)


def test_missing_stik_is_an_error():
    errors = mp4.check_m4b(synth_m4b(CHAPTERS, stik=None), expect_chapters=3)
    assert any("no stik entry" in error for error in errors)


def test_wrong_stik_value_is_an_error():
    errors = mp4.check_m4b(synth_m4b(CHAPTERS, stik=1), expect_chapters=3)
    assert any("expected 2" in error for error in errors)


def test_wrong_brand_is_an_error():
    data = synth_m4b(CHAPTERS).replace(b"M4B " + struct.pack(">I", 0), b"mp42" + struct.pack(">I", 0), 1)
    errors = mp4.check_m4b(data, expect_chapters=3)
    assert any("major brand" in error for error in errors)


def test_missing_chapters_are_errors():
    errors = mp4.check_m4b(synth_m4b(CHAPTERS, with_chpl=False), expect_chapters=3)
    assert any("no chpl" in error for error in errors)
    errors = mp4.check_m4b(synth_m4b(CHAPTERS, with_track=False), expect_chapters=3)
    assert any("chapter text track" in error for error in errors)


def test_chapter_count_must_match_the_expected_count():
    errors = mp4.check_m4b(synth_m4b(CHAPTERS), expect_chapters=4)
    assert any("expected 4" in error for error in errors)


def test_chapter_times_must_be_monotonic_and_inside_the_file():
    late = synth_m4b([(0.0, "One"), (2.0, "Two"), (99.0, "Three")], duration_ms=6000)
    assert any("past the" in error for error in mp4.check_m4b(late))
    backwards = synth_m4b([(3.0, "One"), (1.0, "Two")])
    assert any("before its predecessor" in error for error in mp4.check_m4b(backwards))


def test_insert_stik_writes_an_ilst_entry_and_shifts_chunk_offsets(tmp_path):
    path = tmp_path / "book.m4b"
    before = synth_m4b(CHAPTERS, stik=None)
    path.write_bytes(before)
    stco_before = mp4.find_box(before, (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stco"))
    assert stco_before is not None
    audio_offset_before = struct.unpack_from(">I", before, stco_before.body + 8)[0]

    assert mp4.insert_stik(path) is True
    data = path.read_bytes()
    assert len(data) == len(before) + 25

    entry = mp4.find_box(data, (b"moov", b"udta", b"meta", b"ilst", b"stik"))
    assert entry is not None and entry.size == 25
    data_box = mp4.find_box(data, (b"moov", b"udta", b"meta", b"ilst", b"stik", b"data"))
    assert data_box is not None
    assert struct.unpack_from(">I", data, data_box.body)[0] == mp4.DATA_TYPE_INT
    assert data[data_box.end - 1] == 2

    stco_after = mp4.find_box(data, (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stco"))
    assert stco_after is not None
    audio_offset_after = struct.unpack_from(">I", data, stco_after.body + 8)[0]
    assert audio_offset_after == audio_offset_before + 25
    mdat = mp4.find_box(data, (b"mdat",))
    assert mdat is not None
    assert mdat.body <= audio_offset_after < mdat.end


def test_insert_stik_is_idempotent(tmp_path):
    path = tmp_path / "book.m4b"
    path.write_bytes(synth_m4b(CHAPTERS))
    assert mp4.insert_stik(path) is False
    assert mp4.read_stik(path.read_bytes()) == 2


def test_insert_chpl_when_the_muxer_wrote_none(tmp_path):
    path = tmp_path / "book.m4b"
    path.write_bytes(synth_m4b(CHAPTERS, with_chpl=False))
    assert mp4.insert_chpl(path, [{"start_ms": 0, "title": "One"}]) is True
    assert mp4.read_chpl(path.read_bytes()) == [(0.0, "One")]
    assert mp4.insert_chpl(path, [{"start_ms": 0, "title": "One"}]) is False


def test_insert_stik_creates_udta_meta_ilst_when_absent(tmp_path):
    ftyp = box(b"ftyp", b"M4B " + struct.pack(">I", 0))
    mvhd = full_box(b"mvhd", b"\x00" * 8 + struct.pack(">I", 1000) + struct.pack(">I", 6000))
    data = ftyp + box(b"moov", mvhd) + box(b"mdat", b"\x00" * 16)
    path = tmp_path / "bare.m4b"
    path.write_bytes(data)

    assert mp4.insert_stik(path) is True
    assert mp4.read_stik(path.read_bytes()) == 2
    assert mp4.find_box(path.read_bytes(), (b"moov", b"udta", b"meta", b"ilst")) is not None
