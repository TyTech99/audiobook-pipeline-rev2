"""#124: the prep worker publishes where the queue message says.

The coordinator chooses the storage backend when it builds the queue message:
`s3://{bucket}/packages/{job_id}/` when object storage is configured,
`file://{STORAGE_ROOT}/packages/{job_id}/` otherwise. The worker used to
ignore that message and rebuild a local path from its own config, so a
deployment with S3 configured still wrote every package to the worker's disk
while the coordinator recorded nothing in the bucket.

These tests exercise the writer, not the helper: the upload presigns are
stubbed, but the prefix the files land under comes from `process_job`.
"""

from __future__ import annotations

import json

import worker.prep.worker as prep_worker_module
from test_prep import _stub_prep_worker, make_test_pdf


class _CompletionRecorder:
    """Records /complete bodies so the reported package_url can be checked."""

    def __init__(self):
        self.completed: list[dict] = []

    def post(self, url, headers=None, json=None, timeout=None):
        if url.endswith("/complete"):
            self.completed.append(json)
        return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

    def get(self, url, headers=None, timeout=None, stream=None):
        return type(
            "R",
            (),
            {
                "status_code": 200,
                "content": b"",
                "raise_for_status": lambda self=None: None,
                "json": lambda self=None: {"status": "submitted"},
            },
        )()

    def delete(self, url, headers=None, timeout=None):
        return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()


def _stub_s3_transfer(monkeypatch):
    """Replace the coordinator presign call and the HTTP PUT with recorders."""
    uploaded_keys: list[str] = []

    def fake_presign(coordinator_url, api_key, job_id, objects, claim_token=None, http_client=None):
        return {obj["key"]: f"http://signed.test/{obj['key']}" for obj in objects}

    def fake_put(url, data, http_client=None):
        uploaded_keys.append(url[len("http://signed.test/"):])

    monkeypatch.setattr(prep_worker_module, "presign_job_objects", fake_presign)
    monkeypatch.setattr(prep_worker_module, "put_presigned", fake_put)
    return uploaded_keys


def test_prep_publishes_to_the_s3_prefix_from_the_queue_message(tmp_path, monkeypatch):
    uploaded = _stub_s3_transfer(monkeypatch)
    recorder = _CompletionRecorder()
    out = tmp_path / "out"
    out.mkdir()
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(make_test_pdf())

    worker = _stub_prep_worker(tmp_path, out, http=recorder)
    # The node config carries no prefix; the queue message is the only source.
    worker.settings = {k: v for k, v in worker.settings.items() if k != "output_prefix"}
    # OCR checkpoints stay on this node's scratch even for an s3:// job.
    worker.settings["storage_root"] = str(tmp_path / "storage")
    job = {
        "job_id": "j-s3",
        "type": "prep",
        "input_format": "pdf",
        "input_url": f"file://{pdf_path}",
        "output_prefix": "s3://pipeline-bucket/packages/j-s3/",
        "metadata": {"title": "T", "author": "A"},
    }

    worker.process_job(job)

    assert uploaded, "the package was never uploaded to the bucket"
    assert all(key.startswith("packages/j-s3/") for key in uploaded)
    assert "packages/j-s3/manifest.json" in uploaded
    assert recorder.completed[-1]["package_url"] == "s3://pipeline-bucket/packages/j-s3/"
    assert not (out / "manifest.json").exists(), "s3:// jobs must not also write the package locally"


def test_prep_keeps_the_local_prefix_when_no_s3_is_configured(tmp_path):
    """No endpoint anywhere: the file:// path is still the behaviour."""
    out = tmp_path / "out"
    out.mkdir()
    storage_root = tmp_path / "storage"
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(make_test_pdf())

    worker = _stub_prep_worker(tmp_path, out)
    worker.settings = {k: v for k, v in worker.settings.items() if k != "output_prefix"}
    worker.settings["storage_root"] = str(storage_root)
    job = {
        "job_id": "j-local",
        "type": "prep",
        "input_format": "pdf",
        "input_url": f"file://{pdf_path}",
        "metadata": {"title": "T", "author": "A"},
    }

    worker.process_job(job)

    package_dir = storage_root / "packages" / "j-local"
    assert (package_dir / "manifest.json").is_file()
    assert (package_dir / "book.epub").is_file()
