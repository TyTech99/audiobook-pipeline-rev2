"""#124 P4: s3:// artifacts are listed/resolved from the job's own prefix."""

from uuid import uuid4

import pytest

from coordinator.auth import Principal
from coordinator.errors import ApiError
from coordinator.services import jobs as job_service
from coordinator.services import storage as storage_service

OPERATOR = Principal(name="operator", key_class="operator")


def _row(job_id, kind, url):
    return {
        "job_id": job_id,
        "owner": "operator",
        "type": kind,
        "status": "prep_complete" if kind == "prep" else "convert_complete",
        "output_url": url if kind == "convert" else "",
        "package_url": url if kind == "prep" else "",
    }


def test_s3_artifacts_listed_from_job_prefix(monkeypatch):
    job_id = uuid4()
    row = _row(job_id, "prep", f"s3://test-bucket/packages/{job_id}/")
    monkeypatch.setattr(job_service, "_load_job", lambda conn, jid: row)
    seen = {}

    def fake_list(settings, prefix):
        seen["prefix"] = prefix
        return [
            {
                "key": f"packages/{job_id}/manifest.json",
                "size_bytes": 12,
                "url": f"s3://test-bucket/packages/{job_id}/manifest.json",
            }
        ]

    monkeypatch.setattr(storage_service, "list_objects", fake_list)
    result = job_service.list_artifacts(None, job_id, OPERATOR, object())
    assert seen["prefix"] == f"s3://test-bucket/packages/{job_id}/"
    assert result["artifacts"] == [
        {
            "filename": "manifest.json",
            "size_bytes": 12,
            "media_type": "application/json",
            "url": f"/api/v1/jobs/{job_id}/artifacts/manifest.json",
        }
    ]


def test_s3_artifact_outside_job_prefix_is_rejected(monkeypatch):
    job_id = uuid4()
    row = _row(job_id, "convert", f"s3://test-bucket/audio/{uuid4()}/")
    monkeypatch.setattr(job_service, "_load_job", lambda conn, jid: row)
    with pytest.raises(ApiError) as exc:
        job_service.list_artifacts(None, job_id, OPERATOR, object())
    assert exc.value.code == "artifact_path_outside_prefix"


def test_s3_completion_url_within_prefix_is_accepted():
    job_id = uuid4()
    assert job_service._artifact_within_job_prefix(
        f"s3://test-bucket/packages/{job_id}/manifest.json", "packages", job_id
    )
    assert not job_service._artifact_within_job_prefix(
        f"s3://test-bucket/packages/{uuid4()}/manifest.json", "packages", job_id
    )
