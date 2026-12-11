"""Output validator for TTS worker output.

The M4B is checked by reading its boxes (#185): a `stik` appended after
`mdat`, or a `chpl` spliced at the wrong offset, passes a byte scan and
fails every real player. The box reader is shared with the recipes
(`recipe/common/mp4.py`) so the builder and this gate cannot disagree
about what a valid audiobook container is.
"""

from __future__ import annotations

import pathlib
import sys

try:  # recipe images put <recipe root> on PYTHONPATH; the worker image copies it
    from common.mp4 import check_m4b  # type: ignore[import-not-found]
except ModuleNotFoundError:  # repo layout: no `common` package on sys.path yet
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "recipe"))
    from common.mp4 import check_m4b


def validate_audiobook_output(output_dir: str) -> list[str]:
    """Validate TTS worker output. Returns a list of errors (empty if valid)."""
    errors = []
    out = pathlib.Path(output_dir)

    m4b_path = out / "m4b" / "audiobook.m4b"
    if not m4b_path.exists():
        errors.append("Missing m4b/audiobook.m4b")
    else:
        errors.extend(_validate_m4b(m4b_path))

    mp3_dir = out / "mp3"
    if not mp3_dir.exists():
        errors.append("Missing mp3/ directory")
    else:
        mp3_files = list(mp3_dir.glob("chapter-*.mp3"))
        if not mp3_files:
            errors.append("No chapter MP3 files found")
        if not (mp3_dir / "opening-credits.mp3").exists():
            errors.append("Missing opening-credits.mp3")
        if not (mp3_dir / "closing-credits.mp3").exists():
            errors.append("Missing closing-credits.mp3")
        if not (mp3_dir / "retail-sample.mp3").exists():
            errors.append("Missing retail-sample.mp3")

    if not (out / "metadata.json").exists():
        errors.append("Missing metadata.json")
    if not (out / "qc-report.json").exists():
        errors.append("Missing qc-report.json")

    return errors


def _validate_m4b(path: pathlib.Path) -> list[str]:
    """Validate the audiobook container: brand, stik placement, chapters."""
    data = path.read_bytes()
    if len(data) < 16:
        return ["M4B file too small"]
    # The recipe builder asserts the exact chapter count (it knows the
    # segment count, credits included); this gate demands the markers and
    # the Apple Books track and that the two agree, which is what a
    # validator reading a file it did not build can honestly check.
    return check_m4b(data, expect_chapters=None, require_chapters=True)
