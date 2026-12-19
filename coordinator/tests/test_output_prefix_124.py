"""#124 (first slice): queue output prefixes come from the storage backend.

Every queue message used to hardcode `file://{STORAGE_ROOT}/{packages|audio}/
{job_id}/` at five call sites. They now call
`coordinator.services.storage.output_prefix()`, which chooses the scheme from
the configured backend:

- endpoint + bucket configured -> `s3://{bucket}/{tree}/{job_id}/`
- otherwise                    -> `file://{STORAGE_ROOT}/{tree}/{job_id}/`

The tree itself (`packages/` for prep, `audio/` for convert) is the job-scoped
prefix `storage.allowed_prefixes()` already enforces at presign and completion
time, so the queue message, the presign gate and the reaper cannot disagree.

Runs against the real loopback Postgres/Redis harness like the rest of the
coordinator suite; no S3 connection is made anywhere in this module.
"""

from __future__ import annotations

import json
import os
import pathlib
import uuid
from datetime import timedelta

import pytest

from coordinator.auth import Principal
from coordinator.clock import utcnow
from coordinator.config import Settings
from coordinator.errors import ApiError
from coordinator.services import jobs as job_service
from coordinator.services import storage as storage_service
from coordinator.services.reaper import run_reaper

pytestmark = pytest.mark.usefixtures("clean_db")

OP = {"Authorization": "Bearer operator-secret"}
OPERATOR = Principal(name="operator", key_class="operator")


def _settings(*, s3: bool = False, **overrides) -> Settings:
    return Settings(
        coordinator_id="coord-test",
        operator_api_keys=["operator-secret"],
        postgres_dsn="postgresql://unused",
        redis_host="127.0.0.1",
        redis_port=6379,
        redis_password="",
        redis_db=0,
        s3_endpoint="http://127.0.0.1:9000" if s3 else "",
        s3_bucket="test-bucket" if s3 else "",
        s3_access_key="test-access" if s3 else "",
        s3_secret_key="test-secret" if s3 else "",
        **overrides,
    )


S3_SETTINGS = _settings(s3=True)


def _insert_job(sql, job_id, *, job_type="prep", status="in_progress", retry_count=0, age_seconds=3600):
    sql(
        """
        INSERT INTO jobs (
            job_id, type, status, input_format, input_url, package_url, metadata,
            prep, convert, progress, error, retry_count, created_at, updated_at
        ) VALUES (
            %s, %s, %s, 'pdf', 'file:///input/book.pdf', NULL, '{}'::jsonb,
            '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, NULL, %s, now(), %s
        )
        """,
        (job_id, job_type, status, retry_count, utcnow() - timedelta(seconds=age_seconds)),
    )


def _queued(redis_client, queue: str) -> list[dict]:
    return [json.loads(raw) for raw in redis_client.lrange(queue, 0, -1)]


# --- the prefix builder -----------------------------------------------------


def test_output_prefix_follows_configured_backend(monkeypatch, tmp_path):
    """Local backend keeps the file:// shape; S3 uses the job-scoped tree."""
    monkeypatch.setenv("STORAGE_ROOT", str(tmp_path))
    local = _settings()
    job_id = uuid.uuid4()

    assert storage_service.output_prefix(local, "prep", job_id) == f"file://{tmp_path}/packages/{job_id}/"
    assert storage_service.output_prefix(local, "convert", job_id) == f"file://{tmp_path}/audio/{job_id}/"
    assert storage_service.output_prefix(S3_SETTINGS, "prep", job_id) == f"s3://test-bucket/packages/{job_id}/"
    assert storage_service.output_prefix(S3_SETTINGS, "convert", job_id) == f"s3://test-bucket/audio/{job_id}/"


def test_output_prefix_is_a_prefix_the_presign_rule_allows():
    """The queue prefix is one of allowed_prefixes(), not a parallel scheme."""
    job_id = uuid.uuid4()
    for job_type in ("prep", "convert"):
        prefix = storage_service.output_prefix(S3_SETTINGS, job_type, job_id)
        key = prefix[len("s3://test-bucket/"):]
        assert key in storage_service.allowed_prefixes(job_type, str(job_id))


def test_output_prefix_rejects_half_configured_storage():
    """An endpoint without a bucket must fail loud, not publish to scratch."""
    job_id = uuid.uuid4()
    half = _settings(s3=True)
    half.s3_bucket = ""
    with pytest.raises(ApiError) as exc:
        storage_service.output_prefix(half, "prep", job_id)
    assert exc.value.status == 503
    assert exc.value.code == "storage_disabled"


def test_output_prefix_rejects_unknown_job_type():
    with pytest.raises(ApiError) as exc:
        storage_service.output_prefix(S3_SETTINGS, "render", uuid.uuid4())
    assert exc.value.code == "invalid_job_type"


# --- submit path ------------------------------------------------------------


def test_submit_prep_local_prefix_resolves_to_a_readable_artifact(app, monkeypatch, tmp_path):
    """A job row written with the local backend yields a resolvable path."""
    monkeypatch.setenv("STORAGE_ROOT", str(tmp_path))
    response = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "prep",
            "input_format": "pdf",
            "input_url": "file:///input/book.pdf",
        },
    )
    assert response.status_code == 201, response.text
    job_id = response.json()["job_id"]

    redis_client = app.app.state.redis
    message = _queued(redis_client, job_service.PREP_QUEUE)[0]
    expected = storage_service.output_prefix(app.app.state.settings, "prep", job_id)
    assert message["output_prefix"] == expected == f"file://{tmp_path}/packages/{job_id}/"

    # The advertised prefix is a real directory: write the bundle there,
    # complete the job with it, and read the artifact back through the API.
    package_dir = pathlib.Path(expected[len("file://"):])
    from test_admission import write_package

    write_package(package_dir)
    epub_bytes = (package_dir / "book.epub").read_bytes()

    completed = app.post(f"/api/v1/jobs/{job_id}/complete", headers=OP, json={"package_url": expected})
    assert completed.status_code == 200, completed.text

    listed = app.get(f"/api/v1/jobs/{job_id}/artifacts", headers=OP)
    assert listed.status_code == 200, listed.text
    names = [item["filename"] for item in listed.json()["artifacts"]]
    assert "book.epub" in names

    fetched = app.get(f"/api/v1/jobs/{job_id}/artifacts/book.epub", headers=OP)
    assert fetched.status_code == 200, fetched.text
    assert fetched.content == epub_bytes


def test_submit_uses_s3_prefix_when_storage_is_configured(app):
    """The same submit path emits s3:// once an endpoint and bucket exist."""
    redis_client = app.app.state.redis
    pool = app.app.state.pool
    with pool.connection() as conn:
        result = job_service.submit_job(
            conn,
            {"type": "prep", "input_format": "pdf", "input_url": "file:///input/book.pdf"},
            S3_SETTINGS,
            redis_client,
            OPERATOR,
        )
        conn.commit()

    job_id = result["job_id"]
    message = _queued(redis_client, job_service.PREP_QUEUE)[-1]
    assert message["output_prefix"] == f"s3://test-bucket/packages/{job_id}/"


# --- retry path -------------------------------------------------------------


def test_fail_job_retry_uses_the_same_builder(app, sql):
    """fail_job's rebuilt message comes from the builder for its settings."""
    job_id = str(uuid.uuid4())
    _insert_job(sql, job_id, job_type="prep")
    redis_client = app.app.state.redis
    pool = app.app.state.pool

    with pool.connection() as conn:
        result = job_service.fail_job(
            conn,
            job_id,
            {"error": "worker crashed"},
            OPERATOR,
            redis_client,
            S3_SETTINGS,
        )
        conn.commit()
    assert result["status"] == "submitted"

    message = _queued(redis_client, job_service.PREP_QUEUE)[-1]
    assert message["output_prefix"] == f"s3://test-bucket/packages/{job_id}/"


# --- reaper path ------------------------------------------------------------


def test_reaper_rebuilds_the_same_prefix_for_the_same_job(app, sql):
    """Reaper and submit agree exactly, for both job types."""
    prep_id = str(uuid.uuid4())
    convert_id = str(uuid.uuid4())
    _insert_job(sql, prep_id, job_type="prep", status="in_progress")
    _insert_job(sql, convert_id, job_type="convert", status="converting")

    redis_client = app.app.state.redis
    settings = app.app.state.settings
    run_reaper(redis_client, visibility_timeout=60, max_retries=3, pool=app.app.state.pool, settings=settings)

    prep_message = _queued(redis_client, job_service.PREP_QUEUE)[0]
    convert_message = _queued(redis_client, job_service.CONVERT_QUEUE)[0]
    assert prep_message["output_prefix"] == storage_service.output_prefix(settings, "prep", prep_id)
    assert convert_message["output_prefix"] == storage_service.output_prefix(settings, "convert", convert_id)
    assert prep_message["output_prefix"].startswith("file://")
    assert convert_message["output_prefix"].startswith("file://")


def test_reaper_follows_the_configured_backend(app, sql):
    """The reaper consults its settings, not a local copy of the scheme."""
    job_id = str(uuid.uuid4())
    _insert_job(sql, job_id, job_type="convert", status="converting")
    redis_client = app.app.state.redis

    run_reaper(redis_client, visibility_timeout=60, max_retries=3, pool=app.app.state.pool, settings=S3_SETTINGS)

    message = _queued(redis_client, job_service.CONVERT_QUEUE)[0]
    assert message["output_prefix"] == f"s3://test-bucket/audio/{job_id}/"
