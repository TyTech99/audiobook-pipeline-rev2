"""#145 regression coverage.

A worker's successful fail POST returns 200 and requeues once; the reaper must
not see leftover claim artifacts and requeue a second time. The dead-letter
cutoff is aligned with fail_job (>= max_retries) on the reaper side too.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from coordinator.clock import utcnow
from coordinator.services.jobs import (
    CLAIMS_HASH,
    FAILED_QUEUE,
    PREP_PROCESSING,
    PREP_QUEUE,
)
from coordinator.services.reaper import run_reaper
from test_job_claims import _node_headers, _setup_claimed_prep, _start_job

pytestmark = pytest.mark.usefixtures("clean_db")


def _queue(redis_client, name):
    return [json.loads(raw) for raw in redis_client.lrange(name, 0, -1)]


def test_fail_post_produces_exactly_one_requeue(app, sql):
    """#145: fail -> 200 -> one pending message, retry_count 1, nothing for reaper."""
    s = _setup_claimed_prep(app, node_id="fail145-node")
    job_id = s["job_id"]

    # Worker claimed and started the job: it now has all three in-flight
    # artifacts — processing-queue entry, Redis claim hash, durable claim row.
    started = _start_job(app, s, token=s["token"])
    assert started.status_code == 200, started.text
    redis_client = app.app.state.redis
    # Simulate the worker's blmove: the submit message leaves the pending
    # queue and becomes the processing entry, with a stale claim-hash stamp.
    submitted = redis_client.lpop(PREP_QUEUE)
    assert submitted is not None
    redis_client.rpush(PREP_PROCESSING, submitted)
    redis_client.hset(CLAIMS_HASH, job_id, "0:tok-dead")
    assert len(sql("SELECT 1 FROM job_claims WHERE job_id = %s", (job_id,))) == 1

    fail = app.post(
        f"/api/v1/jobs/{job_id}/fail",
        headers=_node_headers(s["key"]),
        json={"error": "boom", "claim_token": s["token"]},
    )
    assert fail.status_code == 200, fail.text
    assert fail.json()["retry_count"] == 1

    # The fail path cleared all three artifacts.
    assert [m for m in _queue(redis_client, PREP_PROCESSING) if m["job_id"] == job_id] == []
    assert redis_client.hget(CLAIMS_HASH, job_id) is None
    assert sql("SELECT 1 FROM job_claims WHERE job_id = %s", (job_id,)) == []

    # Exactly one pending requeue so far.
    pending = [m for m in _queue(redis_client, PREP_QUEUE) if m["job_id"] == job_id]
    assert len(pending) == 1

    # A reaper pass must not requeue again or burn a second retry.
    stats = run_reaper(redis_client, visibility_timeout=60, max_retries=3, pool=app.app.state.pool)
    assert stats["requeued"] == 0
    assert stats["dead_lettered"] == 0
    assert stats["claims_rotated"] == 0
    assert len([m for m in _queue(redis_client, PREP_QUEUE) if m["job_id"] == job_id]) == 1
    row = sql("SELECT status, retry_count, error FROM jobs WHERE job_id = %s", (job_id,))[0]
    assert row["status"] == "submitted"
    assert row["retry_count"] == 1
    assert row["error"] == "boom"


def test_reaper_dead_letters_when_retry_count_reaches_max(app, sql):
    """#145: the reaper uses the same >= max_retries cutoff as fail_job."""
    job_id = "14500000-0000-4000-8000-000000000001"
    sql(
        """
        INSERT INTO jobs (
            job_id, type, status, input_format, input_url, package_url,
            metadata, prep, convert, progress, error, retry_count,
            created_at, updated_at
        ) VALUES (
            %s, 'prep', 'in_progress', 'pdf', 'file:///input/book.pdf', NULL,
            '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, NULL, 2,
            now(), %s
        )
        """,
        (job_id, utcnow() - timedelta(seconds=3600)),
    )
    redis_client = app.app.state.redis
    redis_client.rpush(
        PREP_PROCESSING,
        json.dumps({"job_id": job_id, "type": "prep", "input_url": "file:///input/book.pdf", "retry_count": 2}),
    )
    redis_client.hset(CLAIMS_HASH, job_id, "0:tok-dead")

    stats = run_reaper(redis_client, visibility_timeout=60, max_retries=3, pool=app.app.state.pool)

    assert stats["dead_lettered"] == 1
    assert stats["requeued"] == 0
    row = sql("SELECT status, retry_count FROM jobs WHERE job_id = %s", (job_id,))[0]
    assert row["status"] == "failed"
    assert row["retry_count"] == 3
    assert [m["job_id"] for m in _queue(redis_client, FAILED_QUEUE)] == [job_id]
    assert [m for m in _queue(redis_client, PREP_QUEUE) if m["job_id"] == job_id] == []
