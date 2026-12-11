"""A real letter-page cover embeds, whatever size it is.

The recipe declared a 600..1400 cover bound and rejected a shipped
1275x1650 letter-page cover before ffmpeg ever saw it. Packaging has no
size rule: any cover the author supplies embeds as before.
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys

import pytest

RECIPE_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RECIPE_ROOT))
sys.path.insert(0, str(RECIPE_ROOT.parent))
sys.modules.pop("run", None)

import run  # noqa: E402

COVER_WIDTH = 1275
COVER_HEIGHT = 1650


def test_letter_page_cover_embeds_in_a_real_m4b(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required to build a real M4B")

    wav = tmp_path / "tone.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=44100",
         "-t", "2", "-ac", "1", "-ar", "44100", str(wav)],
        check=True,
    )
    cover = tmp_path / "cover.jpg"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"color=c=red:s={COVER_WIDTH}x{COVER_HEIGHT}",
         "-frames:v", "1", str(cover)],
        check=True,
    )

    m4b = tmp_path / "audiobook.m4b"
    run.build_m4b_from_wav(wav, m4b, "Cover Bound Book", "Cover Bound Author", cover)

    assert m4b.exists() and m4b.stat().st_size > 0
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(m4b)],
        check=True, capture_output=True, text=True,
    )
    assert probe.stdout.strip().split("x")[:2] == [str(COVER_WIDTH), str(COVER_HEIGHT)]
