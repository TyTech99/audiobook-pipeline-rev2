"""Issue #226 RED tests for the uncontested pieces: live footer removal and
per-page decision logging. The unrepaired-fragment policy is ty's decision and
is deliberately not asserted here.
"""

from __future__ import annotations

import pytest

from test_prep import _stub_prep_worker


def _pdf_with_text(text: str) -> bytes:
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def test_process_job_records_per_page_decisions_in_artifacts(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    pdf = tmp_path / "clean.pdf"
    pdf.write_bytes(_pdf_with_text("Chapter One\n\nThe body text is long enough to narrate properly here."))
    worker = _stub_prep_worker(tmp_path, out)

    package = worker.process_job({
        "job_id": "j-226-log",
        "input_format": "pdf",
        "input_url": f"file://{pdf}",
        "metadata": {"title": "A Real Title", "author": "A Real Author"},
    })
    assert package["cleanup_log"], "cleanup-log.json must record per-page decisions"
    assert package["cleanup_log"][0]["page"] == 1
    assert (out / "cleanup-log.json").exists()
    assert package["fidelity"]["pages_decision_recorded"] >= 1
