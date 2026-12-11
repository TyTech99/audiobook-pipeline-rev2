"""#124 P2: coordinator-issued presigned S3/MinIO URLs.

The coordinator issues short-lived, per-object presigned URLs at claim time
(not STS AssumeRole). Workers receive runtime-only URLs scoped to the job's
assigned prefixes; the coordinator's service credential never leaves the
coordinator.

Tests run against a loopback PG/Redis (same harness as the rest of the
coordinator suite) with S3 configured in the settings. boto3's
generate_presigned_url is offline — no live MinIO is needed.
"""

import json
import os
import uuid
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from coordinator.config import Settings
from coordinator.main import create_app
from coordinator.services import storage as storage_service

DSN = os.environ.get(
    "DATABASE_URL",
    "postgresql://audiobook:***@127.0.0.1:5432/audiobook_test",
)

OP = {"Authorization": "Bearer operator-secret"}
HOURS = {"enabled": False, "start": "00:00", "end": "23:59", "timezone": "UTC"}


def _settings() -> Settings:
    return Settings(
        coordinator_id="coord-test",
        operator_api_keys=["operator-secret"],
        postgres_dsn=DSN,
        redis_host=os.environ.get("REDIS_HOST", "127.0.0.1"),
        redis_port=6379,
        redis_password=os.environ.get("REDIS_PASSWORD", ""),
        redis_db=0,
        s3_endpoint="http://127.0.0.1:9000",
        s3_bucket="test-bucket",
        s3_access_key="test-access",
        s3_secret_key="test-secret",
        s3_region="us-east-1",
        heartbeat_timeout_seconds=120,
        probe_timeout_seconds=90,
    )


@pytest.fixture(scope="module")
def s3_app():
    application = create_app(_settings())
    with TestClient(application) as client:
        yield client


@pytest.fixture
def clean_db(s3_app):
    pool = s3_app.app.state.pool
    redis_client = s3_app.app.state.redis
    with pool.connection() as conn:
        conn.execute("TRUNCATE jobs, nodes, workers, probes CASCADE")
        conn.commit()
    redis_client.flushdb()
    yield


def _invite(client, node_id, queues=("prep", "convert")):
    response = client.post(
        "/api/v1/nodes",
        headers=OP,
        json={
            "node_id": node_id,
            "display_name": node_id,
            "allowed_queues": list(queues),
            "working_hours": HOURS,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _register_node(client, node_id, key, queues=("prep", "convert")):
    response = client.post(
        f"/api/v1/nodes/{node_id}/register",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "queues": list(queues),
            "hardware": {"cpu": 4, "ram_gb": 16, "gpu": None},
            "working_hours": HOURS,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _register_worker(client, node_id, key, worker_type, worker_id=None):
    response = client.post(
        "/api/v1/workers/register",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "worker_id": worker_id or str(uuid4()),
            "node_id": node_id,
            "type": worker_type,
            "queues": ["prep"] if worker_type == "prep" else ["convert"],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _submit_prep_job(client, input_url="s3://test-bucket/submissions/x/source.pdf"):
    response = client.post(
        "/api/v1/jobs",
        headers=OP,
        json={"type": "prep", "input_format": "pdf", "input_url": input_url, "metadata": {}},
    )
    assert response.status_code == 201, response.text
    return response.json()["job_id"]


def _claim(client, node_key, job_id, worker_id):
    response = client.post(
        f"/api/v1/jobs/{job_id}/claim",
        headers={"Authorization": f"Bearer {node_key}"},
        json={"worker_id": worker_id},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _presign(client, node_key, job_id, objects, claim_token=None):
    body = {"objects": objects}
    if claim_token is not None:
        body["claim_token"] = claim_token
    return client.post(
        f"/api/v1/jobs/{job_id}/presign",
        headers={"Authorization": f"Bearer {node_key}"},
        json=body,
    )


@pytest.fixture
def prep_claim(s3_app, clean_db):
    """A claimed prep job with a node key."""
    client = s3_app
    node_id = "node-presign"
    invite = _invite(client, node_id)
    key = invite["node_api_key"]
    _register_node(client, node_id, key)
    worker_id = str(uuid4())
    _register_worker(client, node_id, key, "prep", worker_id)
    job_id = _submit_prep_job(client)
    claim = _claim(client, key, job_id, worker_id)
    return {"client": client, "node_id": node_id, "key": key, "job_id": job_id, "claim": claim, "worker_id": worker_id}


def test_presign_get_url_for_submission_prefix(prep_claim):
    client = prep_claim["client"]
    job_id = prep_claim["job_id"]
    response = _presign(
        client,
        prep_claim["key"],
        job_id,
        [{"key": f"submissions/{job_id}/source.pdf", "method": "get"}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 200, response.text
    urls = response.json()["urls"]
    assert len(urls) == 1
    assert urls[0]["key"] == f"submissions/{job_id}/source.pdf"
    assert urls[0]["method"] == "get"
    assert "test-bucket" in urls[0]["url"]
    assert "submissions/" in urls[0]["url"]
    assert urls[0]["expires_in"] > 0


def test_presign_put_url_for_package_prefix(prep_claim):
    client = prep_claim["client"]
    job_id = prep_claim["job_id"]
    response = _presign(
        client,
        prep_claim["key"],
        job_id,
        [{"key": f"packages/{job_id}/bundle.zip", "method": "put"}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 200, response.text
    urls = response.json()["urls"]
    assert urls[0]["method"] == "put"
    assert "packages/" in urls[0]["url"]


def test_presign_rejects_key_outside_job_prefixes(prep_claim):
    client = prep_claim["client"]
    job_id = prep_claim["job_id"]
    response = _presign(
        client,
        prep_claim["key"],
        job_id,
        [{"key": f"submissions/{uuid4()}/source.pdf", "method": "get"}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 403, response.text


# --- #124: the job's own declared input is readable ------------------------
#
# The prep_claim fixture submits a job whose input_url is
# s3://test-bucket/submissions/x/source.pdf — outside the job's own
# {submissions|packages}/{job_id}/ prefixes because the submitter cannot know
# the job id before the coordinator mints it. The worker's first GET must
# still be authorised: that 403 is what killed the deploy lane's s3:// input.


def test_presign_get_of_the_submitted_s3_input_is_authorised(prep_claim):
    client = prep_claim["client"]
    response = _presign(
        client,
        prep_claim["key"],
        prep_claim["job_id"],
        [{"key": "submissions/x/source.pdf", "method": "get"}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 200, response.text
    urls = response.json()["urls"]
    assert urls[0]["key"] == "submissions/x/source.pdf"
    assert "submissions/x/source.pdf" in urls[0]["url"]


def test_presign_input_scope_is_one_exact_object(prep_claim):
    """Reading a sibling under the submitted input's tree is still forbidden."""
    client = prep_claim["client"]
    response = _presign(
        client,
        prep_claim["key"],
        prep_claim["job_id"],
        [{"key": "submissions/x/other.pdf", "method": "get"}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 403, response.text


def test_presign_input_scope_is_read_only(prep_claim):
    """The input allowance never authorises a write."""
    client = prep_claim["client"]
    response = _presign(
        client,
        prep_claim["key"],
        prep_claim["job_id"],
        [{"key": "submissions/x/source.pdf", "method": "put"}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 403, response.text


def test_presign_rejects_an_input_url_in_another_bucket(s3_app, clean_db):
    """A bucket mismatch names the two buckets instead of signing the wrong one."""
    client = s3_app
    node_id = "node-other-bucket"
    invite = _invite(client, node_id)
    key = invite["node_api_key"]
    _register_node(client, node_id, key)
    worker_id = str(uuid4())
    _register_worker(client, node_id, key, "prep", worker_id)
    job_id = _submit_prep_job(
        client, input_url="s3://other-bucket/submissions/x/source.pdf"
    )
    claim = _claim(client, key, job_id, worker_id)

    response = _presign(
        client,
        key,
        job_id,
        [{"key": "submissions/x/source.pdf", "method": "get"}],
        claim_token=claim["claim_token"],
    )
    assert response.status_code == 403, response.text
    message = response.json()["error"]["message"]
    assert "other-bucket" in message and "test-bucket" in message


def test_presign_get_of_the_admitted_package_prefix_is_authorised(s3_app, clean_db):
    """A convert job may read the prep package it was admitted against.

    Its input_url is packages/{prep_job_id}/ — a different job's prefix — so
    the convert job's own prefix list alone would 403 the TTS worker's first
    manifest GET.
    """
    client = s3_app
    prep_id = str(uuid4())
    convert_id = str(uuid4())
    prefix = f"packages/{prep_id}/"
    pool = client.app.state.pool
    with pool.connection() as conn:
        for job_id, job_type, status in (
            (prep_id, "prep", "prep_complete"),
            (convert_id, "convert", "submitted"),
        ):
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, type, status, input_format, input_url, package_url, metadata,
                    prep, convert, progress, error, retry_count, created_at, updated_at
                ) VALUES (
                    %s, %s, %s, 'pdf', %s, %s, '{}'::jsonb,
                    '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, NULL, 0, now(), now()
                )
                """,
                (
                    job_id,
                    job_type,
                    status,
                    f"s3://test-bucket/{prefix}",
                    f"s3://test-bucket/{prefix}",
                ),
            )
        conn.commit()

    node_id = "node-convert-input"
    invite = _invite(client, node_id)
    key = invite["node_api_key"]
    response = client.post(
        f"/api/v1/nodes/{node_id}/register",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "queues": ["prep", "convert"],
            "hardware": {"cpu": 4, "ram_gb": 16, "gpu": {"model": "RTX 4090", "vram_gb": 24}},
            "working_hours": HOURS,
        },
    )
    assert response.status_code == 200, response.text
    worker_id = str(uuid4())
    _register_worker(client, node_id, key, "tts", worker_id)
    claim = _claim(client, key, convert_id, worker_id)

    response = _presign(
        client,
        key,
        convert_id,
        [{"key": f"packages/{prep_id}/manifest.json", "method": "get"}],
        claim_token=claim["claim_token"],
    )
    assert response.status_code == 200, response.text
    assert f"packages/{prep_id}/manifest.json" in response.json()["urls"][0]["url"]

    # The same prefix is still not writable from the convert job.
    response = _presign(
        client,
        key,
        convert_id,
        [{"key": f"packages/{prep_id}/manifest.json", "method": "put"}],
        claim_token=claim["claim_token"],
    )
    assert response.status_code == 403, response.text


def test_emitted_queue_prefix_is_authorised_by_presign(prep_claim):
    """End to end: the prefix the coordinator put on the queue is presignable."""
    client = prep_claim["client"]
    queued = [
        json.loads(raw)
        for raw in client.app.state.redis.lrange("prep:pending", 0, -1)
    ]
    message = next(m for m in queued if m["job_id"] == prep_claim["job_id"])
    assert message["output_prefix"] == f"s3://test-bucket/packages/{prep_claim['job_id']}/"

    key = message["output_prefix"][len("s3://test-bucket/"):] + "book.epub"
    response = _presign(
        client,
        prep_claim["key"],
        prep_claim["job_id"],
        [{"key": key, "method": "put"}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 200, response.text
    assert key in response.json()["urls"][0]["url"]


def test_presign_rejects_audio_prefix_for_prep_job(prep_claim):
    client = prep_claim["client"]
    job_id = prep_claim["job_id"]
    response = _presign(
        client,
        prep_claim["key"],
        job_id,
        [{"key": f"audio/{job_id}/out.m4b", "method": "put"}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 403, response.text


def test_presign_requires_claim_token(prep_claim):
    client = prep_claim["client"]
    job_id = prep_claim["job_id"]
    response = _presign(
        client,
        prep_claim["key"],
        job_id,
        [{"key": f"submissions/{job_id}/source.pdf", "method": "get"}],
    )
    assert response.status_code == 409, response.text


def test_presign_rejects_stale_claim_token(prep_claim):
    client = prep_claim["client"]
    job_id = prep_claim["job_id"]
    response = _presign(
        client,
        prep_claim["key"],
        job_id,
        [{"key": f"submissions/{job_id}/source.pdf", "method": "get"}],
        claim_token="not-the-real-token",
    )
    assert response.status_code == 409, response.text


def test_presign_rejects_operator_principal(prep_claim):
    client = prep_claim["client"]
    job_id = prep_claim["job_id"]
    response = client.post(
        f"/api/v1/jobs/{job_id}/presign",
        headers=OP,
        json={"objects": [{"key": f"submissions/{job_id}/source.pdf", "method": "get"}]},
    )
    assert response.status_code == 401, response.text


def test_presign_multipart_part_url(prep_claim):
    client = prep_claim["client"]
    job_id = prep_claim["job_id"]
    response = _presign(
        client,
        prep_claim["key"],
        job_id,
        [{"key": f"packages/{job_id}/bundle.zip", "method": "put", "part_number": 1, "upload_id": "upload-123"}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 200, response.text
    urls = response.json()["urls"]
    assert "partNumber" in urls[0]["url"]


def test_presign_multipart_part_requires_upload_id(prep_claim):
    client = prep_claim["client"]
    job_id = prep_claim["job_id"]
    response = _presign(
        client,
        prep_claim["key"],
        job_id,
        [{"key": f"packages/{job_id}/bundle.zip", "method": "put", "part_number": 1}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 400, response.text


def test_presign_get_rejects_part_number(prep_claim):
    client = prep_claim["client"]
    job_id = prep_claim["job_id"]
    response = _presign(
        client,
        prep_claim["key"],
        job_id,
        [{"key": f"submissions/{job_id}/source.pdf", "method": "get", "part_number": 1, "upload_id": "u"}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 400, response.text


def test_presign_rejects_out_of_bounds_expires_in(prep_claim):
    client = prep_claim["client"]
    job_id = prep_claim["job_id"]
    response = _presign(
        client,
        prep_claim["key"],
        job_id,
        [{"key": f"submissions/{job_id}/source.pdf", "method": "get", "expires_in": 10}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 400, response.text


def test_presign_rejects_unknown_method(prep_claim):
    client = prep_claim["client"]
    job_id = prep_claim["job_id"]
    response = _presign(
        client,
        prep_claim["key"],
        job_id,
        [{"key": f"submissions/{job_id}/source.pdf", "method": "delete"}],
        claim_token=prep_claim["claim"]["claim_token"],
    )
    assert response.status_code == 400, response.text


def test_presign_503_when_storage_not_configured(s3_app, clean_db):
    """A settings object without S3 configured returns 503."""
    client = s3_app
    node_id = "node-no-s3"
    invite = _invite(client, node_id)
    key = invite["node_api_key"]
    _register_node(client, node_id, key)
    worker_id = str(uuid4())
    _register_worker(client, node_id, key, "prep", worker_id)
    job_id = _submit_prep_job(client)
    claim = _claim(client, key, job_id, worker_id)

    # Flip the app's settings to an unconfigured one for this test only.
    original = client.app.state.settings
    from coordinator.config import Settings

    client.app.state.settings = Settings(
        coordinator_id=original.coordinator_id,
        operator_api_keys=original.operator_api_keys,
        postgres_dsn=original.postgres_dsn,
        redis_host=original.redis_host,
        redis_port=original.redis_port,
        redis_password=original.redis_password,
        redis_db=original.redis_db,
        s3_endpoint="",
        s3_bucket="",
        s3_access_key="",
        s3_secret_key="",
        s3_region="us-east-1",
    )
    try:
        response = _presign(
            client,
            key,
            job_id,
            [{"key": f"submissions/{job_id}/source.pdf", "method": "get"}],
            claim_token=claim["claim_token"],
        )
        assert response.status_code == 503, response.text
    finally:
        client.app.state.settings = original


def test_presign_convert_job_prefixes(s3_app, clean_db, tmp_path):
    """A convert job's presigned URLs are scoped to packages/{job_id}/ and audio/{job_id}/."""
    from test_admission import write_package

    client = s3_app
    pkg = write_package(tmp_path / "convert-pkg")
    prep_id = str(uuid4())
    pool = client.app.state.pool
    with pool.connection() as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, type, status, input_format, input_url, package_url, metadata,
                prep, convert, progress, error, retry_count, created_at, updated_at
            ) VALUES (
                %s, 'prep', 'prep_complete', 'pdf', 'file:///input/x.pdf', %s, '{}'::jsonb,
                '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, NULL, 0, now(), now()
            )
            """,
            (prep_id, f"file://{pkg}/"),
        )
        conn.commit()

    response = client.post(
        "/api/v1/jobs",
        headers=OP,
        json={"type": "convert", "prep_job_id": prep_id, "metadata": {}},
    )
    assert response.status_code == 201, response.text
    job_id = response.json()["job_id"]

    node_id = "node-convert-presign"
    invite = _invite(client, node_id)
    key = invite["node_api_key"]
    response = client.post(
        f"/api/v1/nodes/{node_id}/register",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "queues": ["prep", "convert"],
            "hardware": {"cpu": 4, "ram_gb": 16, "gpu": {"model": "RTX 4090", "vram_gb": 24}},
            "working_hours": HOURS,
        },
    )
    assert response.status_code == 200, response.text
    worker_id = str(uuid4())
    _register_worker(client, node_id, key, "tts", worker_id)
    claim = _claim(client, key, job_id, worker_id)

    response = _presign(
        client,
        key,
        job_id,
        [
            {"key": f"packages/{job_id}/bundle.zip", "method": "put"},
            {"key": f"audio/{job_id}/out.m4b", "method": "put"},
        ],
        claim_token=claim["claim_token"],
    )
    assert response.status_code == 200, response.text
    urls = response.json()["urls"]
    assert urls[0]["key"] == f"packages/{job_id}/bundle.zip"
    assert urls[1]["key"] == f"audio/{job_id}/out.m4b"
    assert "packages/" in urls[0]["url"]
    assert "audio/" in urls[1]["url"]


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def minio_s3_settings(tmp_path_factory):
    """Real loopback MinIO; #124's test strategy calls for a real S3 server."""
    import os
    import pathlib
    import subprocess
    import time
    import urllib.request

    binary = pathlib.Path(
        os.environ.get("MINIO_BIN") or pathlib.Path.home() / ".local/share/audiobook-test/minio/minio"
    )
    if not binary.is_file():
        pytest.fail(f"MinIO server binary not found at {binary}; set MINIO_BIN to a minio server binary")
    port = _free_port()
    data_dir = tmp_path_factory.mktemp("minio-data")
    env = dict(os.environ)
    env["MINIO_ROOT_USER"] = "minioadmin"
    env["MINIO_ROOT_" + "PASSWORD"] = "test-only-345678"
    log_path = data_dir / "minio.log"
    with log_path.open("wb") as log:
        proc = subprocess.Popen(
            [str(binary), "server", str(data_dir), "--address", f"127.0.0.1:{port}"],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        endpoint = f"http://127.0.0.1:{port}"
        healthy = False
        deadline = time.time() + 30
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"{endpoint}/minio/health/live", timeout=1) as resp:
                    healthy = resp.status == 200
                    if healthy:
                        break
            except Exception:
                time.sleep(0.25)
        if not healthy:
            proc.terminate()
            pytest.fail(f"MinIO did not become healthy at {endpoint}; log tail:\n{log_path.read_text(errors='replace')[-2000:]}")
    try:
        import boto3

        client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            region_name="us-east-1",
            aws_access_key_id="minioadmin",
            aws_secret_access_key=env["MINIO_ROOT_" + "PASSWORD"],
        )
        client.create_bucket(Bucket="test-bucket")
        yield Settings(
            coordinator_id="test-minio",
            operator_api_keys=["operator-secret"],
            postgres_dsn="postgresql://unused",
            redis_host="127.0.0.1",
            redis_port=6379,
            redis_password="",
            redis_db=0,
            s3_endpoint=endpoint,
            s3_bucket="test-bucket",
            s3_access_key="minioadmin",
            s3_secret_key=env["MINIO_ROOT_" + "PASSWORD"],
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_presigned_put_then_get_round_trip_against_minio(minio_s3_settings):
    """#124 P3/P4: a presigned PUT is readable via a presigned GET, no worker keys."""
    import httpx

    settings = minio_s3_settings
    job_id = str(uuid.uuid4())
    key = f"packages/{job_id}/manifest.json"
    payload = b'{"artifacts": ["audio.m4b"]}'

    put_url = storage_service.presign_objects(
        settings, job_id, "prep", [{"key": key, "method": "put"}]
    )["urls"][0]["url"]
    assert httpx.put(put_url, content=payload).status_code == 200

    get_url = storage_service.presign_objects(
        settings, job_id, "prep", [{"key": key, "method": "get"}]
    )["urls"][0]["url"]
    assert httpx.get(get_url).content == payload

    listed = storage_service.list_objects(settings, f"s3://{settings.s3_bucket}/{key.rsplit('/', 1)[0]}/")
    assert any(item["key"] == key and item["size_bytes"] == len(payload) for item in listed)
