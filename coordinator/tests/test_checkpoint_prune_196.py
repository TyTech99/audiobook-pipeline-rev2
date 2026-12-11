"""#196: a successful convert job's chapter checkpoints are pruned, not shipped.

Workers hold presign-only rights (get/put), so the s3:// checkpoint copy is
removed by the coordinator when it records the completion. The local copy is
the worker's job (covered in worker/tts/tests/test_checkpoint_196.py).
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from coordinator.auth import Principal
from coordinator.errors import ApiError
from coordinator.services import jobs as job_service
from coordinator.services import storage as storage_service

OPERATOR = Principal(name="operator", key_class="operator")


def _s3_settings(bucket="bucket"):
    return SimpleNamespace(
        s3_endpoint="http://s3:9000",
        s3_bucket=bucket,
        s3_region="us-east-1",
        s3_access_key="k",
        s3_secret_key="s",
        claim_lease_seconds=900,
    )


class _Conn:
    def __init__(self):
        self.executed = []

    def execute(self, query, args=()):
        self.executed.append((query, args))


def test_delete_prefix_removes_every_object_under_the_prefix(monkeypatch):
    settings = _s3_settings()
    calls = {}

    class _Paginator:
        def paginate(self, Bucket, Prefix):
            calls["list"] = (Bucket, Prefix)
            yield {"Contents": [{"Key": Prefix + "chapter-001.wav"}, {"Key": Prefix + "chapter-002.wav"}]}
            yield {"Contents": [{"Key": Prefix + "manifest.json"}]}
            yield {}

    class _Client:
        def get_paginator(self, name):
            calls["paginator"] = name
            return _Paginator()

        def delete_objects(self, Bucket, Delete):
            calls.setdefault("deleted", []).extend(obj["Key"] for obj in Delete["Objects"])

    monkeypatch.setattr(storage_service, "_client", lambda s: _Client())
    removed = storage_service.delete_prefix(settings, "s3://bucket/audio/job-1/checkpoint/")

    assert removed == 3
    assert calls["paginator"] == "list_objects_v2"
    assert calls["list"] == ("bucket", "audio/job-1/checkpoint/")
    assert calls["deleted"] == [
        "audio/job-1/checkpoint/chapter-001.wav",
        "audio/job-1/checkpoint/chapter-002.wav",
        "audio/job-1/checkpoint/manifest.json",
    ]


def test_delete_prefix_rejects_a_foreign_bucket(monkeypatch):
    settings = _s3_settings(bucket="mine")
    monkeypatch.setattr(storage_service, "_client", lambda s: pytest.fail("must not build a client"))
    with pytest.raises(ApiError) as exc:
        storage_service.delete_prefix(settings, "s3://someone-else/audio/job-1/checkpoint/")
    assert exc.value.code == "forbidden"


def test_convert_completion_prunes_the_job_checkpoint_prefix(monkeypatch):
    job_id = uuid4()
    row = {
        "job_id": str(job_id),
        "type": "convert",
        "status": "converting",
        "convert": {},
        "output_url": None,
        "package_url": None,
    }
    monkeypatch.setattr(job_service, "_load_job", lambda conn, jid: row)
    monkeypatch.setattr(job_service, "_require_claim", lambda *a, **k: {"worker_id": "w"})
    seen = {}

    def fake_delete(settings, prefix):
        seen["prefix"] = prefix
        return 2

    monkeypatch.setattr(storage_service, "delete_prefix", fake_delete)
    conn = _Conn()
    result = job_service.complete_job(
        conn,
        job_id,
        {"output_url": f"s3://bucket/audio/{job_id}/"},
        OPERATOR,
        _s3_settings(),
    )

    assert result == {"job_id": str(job_id), "status": "complete"}
    assert seen["prefix"] == f"s3://bucket/audio/{job_id}/checkpoint/"
    assert any("UPDATE jobs" in query for query, _ in conn.executed)


def test_completion_without_s3_configured_never_prunes(monkeypatch):
    job_id = uuid4()
    row = {
        "job_id": str(job_id),
        "type": "convert",
        "status": "converting",
        "convert": {},
        "output_url": None,
        "package_url": None,
    }
    monkeypatch.setattr(job_service, "_load_job", lambda conn, jid: row)
    monkeypatch.setattr(job_service, "_require_claim", lambda *a, **k: {"worker_id": "w"})
    monkeypatch.setattr(
        storage_service, "delete_prefix", lambda *a, **k: pytest.fail("must not touch storage")
    )
    settings = SimpleNamespace(s3_endpoint="", s3_bucket="", claim_lease_seconds=900)
    result = job_service.complete_job(
        _Conn(), job_id, {"output_url": f"/var/lib/audiobook/audio/{job_id}/"}, OPERATOR, settings
    )
    assert result["status"] == "complete"


def test_prune_failure_never_fails_the_completion(monkeypatch):
    job_id = uuid4()
    row = {
        "job_id": str(job_id),
        "type": "convert",
        "status": "converting",
        "convert": {},
        "output_url": None,
        "package_url": None,
    }
    monkeypatch.setattr(job_service, "_load_job", lambda conn, jid: row)
    monkeypatch.setattr(job_service, "_require_claim", lambda *a, **k: {"worker_id": "w"})

    def explode(settings, prefix):
        raise RuntimeError("s3 unavailable")

    monkeypatch.setattr(storage_service, "delete_prefix", explode)
    result = job_service.complete_job(
        _Conn(),
        job_id,
        {"output_url": f"s3://bucket/audio/{job_id}/"},
        OPERATOR,
        _s3_settings(),
    )
    assert result["status"] == "complete"
