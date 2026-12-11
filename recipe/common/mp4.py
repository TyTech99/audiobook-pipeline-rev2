"""Read and patch the MP4 boxes an audiobook actually ships.

The packaging docs claim a shipped M4B has `ftyp` brand `M4B `, a
`stik=2` audiobook flag inside `moov/udta/meta/ilst`, and both chapter
styles (QuickTime text track + Nero `chpl`). A claim is only true if
somebody reads the built file back, so this module is that reader — plus
the two writers needed to make `stik` and `chpl` true when ffmpeg does
not write them.

Pure stdlib, no ffmpeg: imported by the recipe images (at build time) and
by the TTS worker's output validator (at job completion), so the recipe
and the worker agree on what a valid M4B is (#185).

Every read raises :class:`Mp4Error` when the bytes stop making sense. A
malformed container is a bug here, never a tolerated case — a `stik`
appended after `mdat` is exactly the failure this module exists to catch.
"""

from __future__ import annotations

import pathlib
import struct

#: Boxes whose body is a list of child boxes.
CONTAINERS = frozenset(
    {
        b"moov", b"trak", b"mdia", b"minf", b"stbl", b"udta", b"ilst",
        b"edts", b"dinf", b"tref", b"mvex", b"moof", b"traf",
    }
)

#: Boxes whose body starts with a version/flags word before their children.
FULL_BOX_CONTAINERS = frozenset({b"meta"})

#: Top-level boxes a finished M4B may contain. Anything else at the root
#: (a stray `stik`, say) is invisible to players and is a packaging bug.
TOP_LEVEL_ALLOWED = frozenset({b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip"})

#: ilst locations in the wild, in the order Apple's own files use them.
ILST_PATHS = (
    (b"moov", b"udta", b"meta", b"ilst"),
    (b"moov", b"meta", b"ilst"),
)

#: `data` box type indicator for a big-endian signed integer (stik).
DATA_TYPE_INT = 21

#: QuickTime `meta` handler ffmpeg writes, reused when the box is absent.
_HDLR_MDIR = bytes.fromhex(
    "00000021" "68646c72" "00000000" "00000000" "6d646972" "6170706c" "00000000" "00000000" "00"
)


Buffer = bytes | bytearray


class Mp4Error(ValueError):
    """The container bytes do not parse as MP4."""


class Box:
    """One MP4 box: offset of its size field, declared size, header length."""

    __slots__ = ("type", "offset", "size", "header")

    def __init__(self, type_: bytes, offset: int, size: int, header: int = 8) -> None:
        self.type = type_
        self.offset = offset
        self.size = size
        self.header = header

    @property
    def body(self) -> int:
        """Offset of the first body byte (after size/type[/largesize])."""
        return self.offset + self.header

    @property
    def end(self) -> int:
        """Offset one past the last byte of the box."""
        return self.offset + self.size

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Box {self.type!r} @{self.offset} size={self.size}>"


def iter_boxes(data: Buffer, start: int = 0, end: int | None = None) -> list[Box]:
    """Return the boxes from ``start`` to ``end``; raise on any overflow.

    A box whose declared size runs past its parent is exactly the
    malformation a bad splice produces, so it is an error, not a stop.
    """
    return list(_iter_boxes(data, start, end))


def _iter_boxes(data: Buffer, start: int = 0, end: int | None = None):
    """Lazy box iterator: a caller that stops at a match never walks the tail."""
    if end is None:
        end = len(data)
    pos = start
    while pos < end:
        if pos + 8 > end:
            raise Mp4Error(f"{end - pos} trailing byte(s) at {pos}: not a box header")
        size = struct.unpack_from(">I", data, pos)[0]
        type_ = bytes(data[pos + 4 : pos + 8])
        header = 8
        if size == 1:
            if pos + 16 > end:
                raise Mp4Error(f"box {type_!r} at {pos} has a truncated largesize field")
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise Mp4Error(
                f"box {type_!r} at {pos} declares size {size}, overruns its parent "
                f"(parent ends at {end})"
            )
        yield Box(type_, pos, size, header)
        pos += size


def children(data: Buffer, box: Box) -> list[Box]:
    """The child boxes of ``box`` (empty for a leaf box)."""
    if box.type not in CONTAINERS and box.type not in FULL_BOX_CONTAINERS:
        return []
    start = box.body + (4 if box.type in FULL_BOX_CONTAINERS else 0)
    return iter_boxes(data, start, box.end)


def _walk(data: Buffer, start: int = 0, end: int | None = None):
    for box in _iter_boxes(data, start, end):
        yield box
        if box.type in CONTAINERS or box.type in FULL_BOX_CONTAINERS:
            yield from _walk(data, box.body + (4 if box.type in FULL_BOX_CONTAINERS else 0), box.end)


def find_box(
    data: Buffer, path: tuple[bytes, ...], start: int = 0, end: int | None = None
) -> Box | None:
    """Follow ``path`` from ``start`` and return the matching box or None."""
    parent_start, parent_end = start, (len(data) if end is None else end)
    box: Box | None = None
    for name in path:
        box = None
        for candidate in _iter_boxes(data, parent_start, parent_end):
            if candidate.type == name:
                box = candidate
                break
        if box is None:
            return None
        parent_start = box.body + (4 if box.type in FULL_BOX_CONTAINERS else 0)
        parent_end = box.end
    return box


def _chain(data: Buffer, path: tuple[bytes, ...], start: int = 0, end: int | None = None) -> list[Box]:
    """Like :func:`find_box` but returns every box along the path."""
    parent_start, parent_end = start, (len(data) if end is None else end)
    found: list[Box] = []
    for name in path:
        match = None
        for candidate in _iter_boxes(data, parent_start, parent_end):
            if candidate.type == name:
                match = candidate
                break
        if match is None:
            raise Mp4Error(f"missing box {name!r} under {'/'.join(b.decode('latin-1') for b in path)}")
        found.append(match)
        parent_start = match.body + (4 if match.type in FULL_BOX_CONTAINERS else 0)
        parent_end = match.end
    return found


def _ilst(data: Buffer) -> tuple[Box, tuple[bytes, ...]] | tuple[None, None]:
    for path in ILST_PATHS:
        box = find_box(data, path)
        if box is not None:
            return box, path
    return None, None


def read_ftyp(data: Buffer) -> dict:
    """Major brand, minor version and compatible brands from `ftyp`."""
    if len(data) < 16 or bytes(data[4:8]) != b"ftyp":
        raise Mp4Error("no ftyp box: not an MP4 container")
    size = struct.unpack_from(">I", data, 0)[0]
    if size < 16 or size > len(data):
        raise Mp4Error(f"ftyp declares size {size} in a {len(data)}-byte file")
    major = bytes(data[8:12])
    minor = struct.unpack_from(">I", data, 12)[0]
    compat = [bytes(data[pos : pos + 4]) for pos in range(16, size - 3, 4)]
    return {"major_brand": major, "minor_version": minor, "compatible_brands": compat}


def read_duration_seconds(data: Buffer) -> float | None:
    """Movie duration in seconds from `moov/mvhd`."""
    box = find_box(data, (b"moov", b"mvhd"))
    if box is None:
        return None
    version = data[box.body]
    if version == 1:
        timescale = struct.unpack_from(">I", data, box.body + 20)[0]
        duration = struct.unpack_from(">Q", data, box.body + 24)[0]
    else:
        timescale = struct.unpack_from(">I", data, box.body + 12)[0]
        duration = struct.unpack_from(">I", data, box.body + 16)[0]
    if not timescale:
        return None
    return duration / timescale


def _entry_children(data: Buffer, entry: Box) -> list[Box]:
    """Child boxes of an ilst entry (entry names are per-tag, so not in CONTAINERS)."""
    try:
        return iter_boxes(data, entry.body, entry.end)
    except Mp4Error as exc:
        raise Mp4Error(f"{entry.type!r} entry body does not parse: {exc}") from exc


def _data_payload(data: Buffer, entry: Box) -> bytes:
    datas = [b for b in _entry_children(data, entry) if b.type == b"data"]
    if len(datas) != 1:
        raise Mp4Error(f"{entry.type!r} entry has {len(datas)} data sub-boxes, expected 1")
    payload = data[datas[0].body : datas[0].end]
    if len(payload) < 8:
        raise Mp4Error(f"{entry.type!r} data sub-box is {len(payload)} bytes, too short for type/locale")
    return payload[8:]


def read_stik(data: Buffer) -> int | None:
    """The audiobook flag from `moov/.../ilst/stik`, or None when absent."""
    ilst, _ = _ilst(data)
    if ilst is None:
        return None
    for entry in children(data, ilst):
        if entry.type == b"stik":
            payload = _data_payload(data, entry)
            if not payload:
                raise Mp4Error("stik entry carries an empty value")
            return int.from_bytes(payload, "big", signed=True)
    return None


def read_chpl(data: Buffer) -> list[tuple[float, str]] | None:
    """Nero chapter markers (start seconds, title), in file order.

    Layout as ffmpeg writes it: version(1) flags(3) reserved(4) count(1),
    then per chapter start in 100ns units (8), title length (1), title.
    """
    box = find_box(data, (b"moov", b"chpl")) or find_box(data, (b"moov", b"udta", b"chpl"))
    if box is None:
        return None
    body = data[box.body : box.end]
    if len(body) < 9:
        raise Mp4Error(f"chpl body is {len(body)} bytes, too short for a header")
    if body[0] != 1:
        raise Mp4Error(f"chpl version {body[0]} unsupported (expected 1)")
    count = body[8]
    pos = 9
    chapters: list[tuple[float, str]] = []
    for index in range(count):
        if pos + 9 > len(body):
            raise Mp4Error(f"chpl header says {count} chapters, entry {index} is truncated")
        start = struct.unpack_from(">Q", body, pos)[0]
        pos += 8
        length = body[pos]
        pos += 1
        if pos + length > len(body):
            raise Mp4Error(f"chpl entry {index} title is truncated")
        chapters.append((start / 10_000_000.0, body[pos : pos + length].decode("utf-8", "replace")))
        pos += length
    if pos != len(body):
        raise Mp4Error(f"chpl has {len(body) - pos} trailing byte(s) after {count} chapter(s)")
    return chapters


def chapter_track_sample_count(data: Buffer) -> int | None:
    """Sample count of the QuickTime chapter text track, or None."""
    moov = find_box(data, (b"moov",))
    if moov is None:
        return None
    for trak in children(data, moov):
        if trak.type != b"trak":
            continue
        hdlr = find_box(data, (b"mdia", b"hdlr"), trak.body, trak.end)
        if hdlr is None or hdlr.body + 12 > hdlr.end:
            continue
        handler = bytes(data[hdlr.body + 8 : hdlr.body + 12])
        if handler != b"text":
            continue
        stsz = find_box(data, (b"mdia", b"minf", b"stbl", b"stsz"), trak.body, trak.end)
        if stsz is None or stsz.body + 12 > stsz.end:
            return 0
        return struct.unpack_from(">I", data, stsz.body + 8)[0]
    return None


def chunk_offsets(data: Buffer) -> list[int]:
    """Absolute file offsets of every media chunk (`stco`/`co64`), in order.

    Inserting boxes ahead of `mdat` moves these; a packaging patch that
    forgets to shift them leaves a file whose audio will not seek.
    """
    offsets: list[int] = []
    for box in _walk(data):
        if box.type == b"stco":
            count = struct.unpack_from(">I", data, box.body + 4)[0]
            for index in range(count):
                offsets.append(struct.unpack_from(">I", data, box.body + 8 + 4 * index)[0])
        elif box.type == b"co64":
            count = struct.unpack_from(">I", data, box.body + 4)[0]
            for index in range(count):
                offsets.append(struct.unpack_from(">Q", data, box.body + 8 + 8 * index)[0])
    return offsets


def report(data: Buffer) -> dict:
    """Everything the packaging claims, measured from the bytes."""
    ftyp = read_ftyp(data)
    return {
        "major_brand": ftyp["major_brand"].decode("latin-1"),
        "compatible_brands": [b.decode("latin-1") for b in ftyp["compatible_brands"]],
        "stik": read_stik(data),
        "chapters": read_chpl(data),
        "chapter_track_samples": chapter_track_sample_count(data),
        "duration_seconds": read_duration_seconds(data),
        "top_level_boxes": [b.type.decode("latin-1") for b in iter_boxes(data)],
    }


def _top_level_scan(data: Buffer) -> tuple[list[bytes], str | None]:
    """Top-level box types, plus the reason the scan stopped early (if any).

    Unlike :func:`iter_boxes` this keeps going far enough to name the boxes
    it did read — a file with a malformed trailing `stik` should report
    both the unparsable tail and which boxes are visible to players.
    """
    types: list[bytes] = []
    pos, end = 0, len(data)
    while pos < end:
        if pos + 8 > end:
            return types, f"{end - pos} trailing byte(s) at {pos}: not a box header"
        size = struct.unpack_from(">I", data, pos)[0]
        type_ = bytes(data[pos + 4 : pos + 8])
        header = 8
        if size == 1:
            if pos + 16 > end:
                return types, f"box {type_!r} at {pos} has a truncated largesize field"
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return types, f"box {type_!r} at {pos} declares size {size}, overruns the file"
        types.append(type_)
        pos += size
    return types, None


def check_m4b(
    data: Buffer, expect_chapters: int | None = None, require_chapters: bool = False
) -> list[str]:
    """Validate a finished M4B against the documented packaging claims.

    ``expect_chapters`` is the count the builder intended (segment count);
    ``require_chapters`` demands markers and an Apple-Books chapter track
    without asserting a specific count — what a validator that did not
    build the file can honestly check.
    """
    errors: list[str] = []
    try:
        ftyp = read_ftyp(data)
    except Mp4Error as exc:
        return [f"M4B container does not parse: {exc}"]

    if ftyp["major_brand"] != b"M4B ":
        errors.append(
            f"ftyp major brand is {ftyp['major_brand']!r}, expected b'M4B '"
        )

    if find_box(data, (b"moov",)) is None:
        errors.append("no moov box: not a playable audio container")
        return errors

    top_level, scan_error = _top_level_scan(data)
    stray = [type_.decode("latin-1") for type_ in top_level if type_ not in TOP_LEVEL_ALLOWED]
    if stray:
        errors.append(
            "unexpected top-level box(es) "
            + ", ".join(sorted(set(stray)))
            + ": players ignore them, so any flag they carry is not set"
        )
    if scan_error:
        errors.append(f"top-level box list does not parse cleanly: {scan_error}")

    try:
        stik = read_stik(data)
        if stik is None:
            errors.append("no stik entry in moov/udta/meta/ilst: audiobook flag missing")
        elif stik != 2:
            errors.append(f"stik is {stik}, expected 2 (audiobook)")
    except Mp4Error as exc:
        errors.append(f"stik entry is malformed: {exc}")

    duration = read_duration_seconds(data)
    if not duration:
        errors.append("moov/mvhd carries no duration")

    try:
        chapters = read_chpl(data)
        samples = chapter_track_sample_count(data)
    except Mp4Error as exc:
        return errors + [f"chapter markers do not parse: {exc}"]

    needed = require_chapters or expect_chapters is not None
    if chapters is None:
        if needed:
            errors.append("no chpl chapter markers (Nero style missing)")
    else:
        if expect_chapters is not None and len(chapters) != expect_chapters:
            errors.append(f"chpl has {len(chapters)} chapter(s), expected {expect_chapters}")
        previous = -1.0
        for index, (start, title) in enumerate(chapters):
            if start < previous - 1e-6:
                errors.append(f"chpl chapter {index} ({title!r}) starts at {start:.3f}s, before its predecessor")
            previous = start
            if duration and start > duration + 0.5:
                errors.append(
                    f"chpl chapter {index} ({title!r}) starts at {start:.3f}s, past the {duration:.3f}s file"
                )

    if needed:
        if samples is None:
            errors.append("no QuickTime chapter text track (Apple Books style missing)")
        elif expect_chapters is not None and samples != expect_chapters:
            errors.append(
                f"chapter text track has {samples} sample(s), expected {expect_chapters}"
            )
        elif chapters is not None and samples != len(chapters):
            errors.append(
                f"chapter text track has {samples} sample(s) but chpl has "
                f"{len(chapters)} marker(s)"
            )

    return errors


def validate_m4b(
    path: str | pathlib.Path,
    expect_chapters: int | None = None,
    require_chapters: bool = False,
) -> list[str]:
    """Validate the M4B at ``path``; returns packaging errors (empty if valid)."""
    try:
        data = pathlib.Path(path).read_bytes()
    except OSError as exc:
        return [f"cannot read M4B: {exc}"]
    if len(data) < 16:
        return ["M4B file too small"]
    return check_m4b(data, expect_chapters=expect_chapters, require_chapters=require_chapters)


# --------------------------------------------------------------------------
# Writers: make a claim true rather than assert it.
# --------------------------------------------------------------------------


def stik_entry(value: int = 2) -> bytes:
    """An ilst entry naming `stik` with an integer ``value`` (1-4 bytes)."""
    payload = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big", signed=value < 0)
    data_box = (
        struct.pack(">I", 16 + len(payload))
        + b"data"
        + struct.pack(">I", DATA_TYPE_INT)
        + b"\x00\x00\x00\x00"
        + payload
    )
    return struct.pack(">I", 8 + len(data_box)) + b"stik" + data_box


def chpl_payload(chapters: list[dict]) -> bytes:
    """A Nero `chpl` box for ``chapters`` (each with start_ms and title)."""
    entries = b""
    for chapter in chapters:
        start_ticks = int(int(chapter.get("start_ms", 0)) * 10_000)
        title = str(chapter.get("title", ""))[:255].encode("utf-8")
        entries += struct.pack(">Q", start_ticks) + bytes([len(title)]) + title
    count = len(chapters)
    if count > 255:
        raise Mp4Error(f"chpl holds at most 255 chapters, got {count}")
    body = b"\x01\x00\x00\x00" + b"\x00\x00\x00\x00" + bytes([count]) + entries
    return struct.pack(">I", 8 + len(body)) + b"chpl" + body


def _shift_chunk_offsets(data: bytearray, inserted_at: int, delta: int) -> None:
    """Move absolute sample offsets past an insertion point.

    `stco`/`co64` hold file offsets to the audio payload; inserting bytes
    before `mdat` (the faststart layout) moves every one of them. Skipping
    this is what turns a "patched" M4B into a file whose audio will not
    seek.
    """
    for box in _walk(data):
        if box.type == b"stco":
            count = struct.unpack_from(">I", data, box.body + 4)[0]
            for index in range(count):
                at = box.body + 8 + 4 * index
                if struct.unpack_from(">I", data, at)[0] >= inserted_at:
                    struct.pack_into(">I", data, at, struct.unpack_from(">I", data, at)[0] + delta)
        elif box.type == b"co64":
            count = struct.unpack_from(">I", data, box.body + 4)[0]
            for index in range(count):
                at = box.body + 8 + 8 * index
                if struct.unpack_from(">Q", data, at)[0] >= inserted_at:
                    struct.pack_into(">Q", data, at, struct.unpack_from(">Q", data, at)[0] + delta)


def insert_child(data: Buffer, parent_path: tuple[bytes, ...], payload: bytes) -> bytes:
    """Insert ``payload`` as the last child of ``parent_path`` and fix sizes."""
    chain = _chain(data, parent_path)
    parent = chain[-1]
    at = parent.end
    out = bytearray(data[:at]) + bytearray(payload) + bytearray(data[at:])
    for box in chain:
        new_size = box.size + len(payload)
        if box.header == 16:
            struct.pack_into(">Q", out, box.offset + 8, new_size)
        else:
            struct.pack_into(">I", out, box.offset, new_size)
    _shift_chunk_offsets(out, at, len(payload))
    return bytes(out)


def _ensure_ilst(data: Buffer) -> bytes:
    """Create moov/udta/meta/ilst when the muxer wrote no metadata at all."""
    ilst, _ = _ilst(data)
    if ilst is not None:
        return data
    empty_ilst = struct.pack(">I", 8) + b"ilst"
    if find_box(data, (b"moov", b"udta", b"meta")) is not None:
        return insert_child(data, (b"moov", b"udta", b"meta"), empty_ilst)
    meta = struct.pack(">I", 12 + len(_HDLR_MDIR) + len(empty_ilst)) + b"meta" + b"\x00\x00\x00\x00" + _HDLR_MDIR + empty_ilst
    if find_box(data, (b"moov", b"udta")) is not None:
        return insert_child(data, (b"moov", b"udta"), meta)
    udta = struct.pack(">I", 8 + len(meta)) + b"udta" + meta
    return insert_child(data, (b"moov",), udta)


def insert_stik(path: str | pathlib.Path, value: int = 2) -> bool:
    """Write ``stik`` where players read it; returns True when the file changed."""
    target = pathlib.Path(path)
    data = target.read_bytes()
    if read_stik(data) == value:
        return False

    ilst, ilst_path = _ilst(data)
    if ilst is None:
        data = _ensure_ilst(data)
        ilst, ilst_path = _ilst(data)
        if ilst is None:  # pragma: no cover - _ensure_ilst either works or raises
            raise Mp4Error("could not create moov/udta/meta/ilst for stik")
    assert ilst_path is not None

    existing = next((b for b in children(data, ilst) if b.type == b"stik"), None)
    if existing is not None:
        replacement = stik_entry(value)
        if len(replacement) != existing.size:
            raise Mp4Error(
                f"cannot rewrite stik in place: existing entry is {existing.size} bytes, "
                f"the new one is {len(replacement)}"
            )
        data = data[: existing.offset] + replacement + data[existing.offset + existing.size :]
    else:
        data = insert_child(data, ilst_path, stik_entry(value))
    target.write_bytes(data)
    return True


def insert_chpl(path: str | pathlib.Path, chapters: list[dict]) -> bool:
    """Add Nero `chpl` markers when the muxer did not; True if changed."""
    target = pathlib.Path(path)
    data = target.read_bytes()
    if read_chpl(data) is not None:
        return False
    if find_box(data, (b"moov",)) is None:
        raise Mp4Error("no moov box: cannot add chpl")
    target.write_bytes(insert_child(data, (b"moov",), chpl_payload(chapters)))
    return True
