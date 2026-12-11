"""#124: the coordinator's S3 client must sign with SigV4 (#178 / live-store fix).

botocore's default S3 signer in `us-east-1` presigns with the legacy
`AWSAccessKeyId`/`Signature`/`Expires` query style (SigV2). The dev/test
object store rejects those URLs with `403 SignatureDoesNotMatch`, so every
job would fail at claim time. `storage._client()` now passes
`Config(signature_version="s3v4")`; the first test below pins that offline.

The second test is the only one that would have caught the mismatch before a
live job hit it: it presigns a PUT against the configured store, uploads over
plain HTTP, reads it back through a presigned GET, and checks the listing.
It skips cleanly when the S3 test environment is absent.
"""

from __future__ import annotations

import os
import uuid
from urllib.parse import parse_qs, urlparse

import pytest

from coordinator.config import Settings
from coordinator.services import storage as storage_service


def _settings(endpoint="http://127.0.0.1:9000", bucket="test-bucket") -> Settings:
    return Settings(
        coordinator_id="coord-test",
        operator_api_keys=["operator-secret"],
        postgres_dsn="postgresql://unused",
        redis_host="127.0.0.1",
        redis_port=6379,
        redis_password="",
        redis_db=0,
        s3_endpoint=endpoint,
        s3_bucket=bucket,
        s3_access_key="test-access",
        s3_secret_key="test-secret",
        s3_region="us-east-1",
    )


def test_presigned_urls_are_sigv4():
    """A presigned URL carries the V4 query parameters, never the V2 style."""
    job_id = str(uuid.uuid4())
    url = storage_service.presign_objects(
        _settings(),
        job_id,
        "prep",
        [{"key": f"packages/{job_id}/manifest.json", "method": "put"}],
    )["urls"][0]["url"]

    query = parse_qs(urlparse(url).query)
    assert query.get("X-Amz-Algorithm") == ["AWS4-HMAC-SHA256"]
    assert "X-Amz-Signature" in query
    assert "X-Amz-Credential" in query
    # The legacy signer's parameters must be absent.
    assert "AWSAccessKeyId" not in query
    assert "Signature" not in query
    assert "Expires" not in query


_LIVE_VARS = ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY")

skip_without_live_s3 = pytest.mark.skipif(
    not all(os.environ.get(name) for name in _LIVE_VARS),
    reason="live S3 test environment is not configured",
)


@skip_without_live_s3
def test_live_s3_presign_put_get_round_trip():
    """A job's package object round-trips through the configured store."""
    import httpx

    settings = _settings(
        endpoint=os.environ["S3_ENDPOINT"],
        bucket=os.environ["S3_BUCKET"],
    )
    settings.s3_access_key = os.environ["S3_ACCESS_KEY"]
    settings.s3_secret_key = os.environ["S3_SECRET_KEY"]
    settings.s3_region = os.environ.get("S3_REGION") or "us-east-1"

    job_id = str(uuid.uuid4())
    key = f"packages/{job_id}/sigv4-probe.json"
    payload = b'{"probe": "sigv4"}'

    with httpx.Client(timeout=15) as http:
        put_url = storage_service.presign_objects(
            settings, job_id, "prep", [{"key": key, "method": "put"}]
        )["urls"][0]["url"]
        assert "X-Amz-Algorithm" in put_url
        put = http.put(put_url, content=payload)
        assert put.status_code == 200, put.text

        get_url = storage_service.presign_objects(
            settings, job_id, "prep", [{"key": key, "method": "get"}]
        )["urls"][0]["url"]
        got = http.get(get_url)
        assert got.status_code == 200, got.text
        assert got.content == payload

    keys = {obj["key"] for obj in storage_service.list_objects(
        settings, f"s3://{settings.s3_bucket}/packages/{job_id}/"
    )}
    assert key in keys
