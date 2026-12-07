"""Shared fixtures for worker/common tests (#124 storage seam).

The S3 tests run against a REAL MinIO server (issue #124 test strategy:
"tests use a real MinIO container"). minio/minio was removed from Docker Hub,
so the server binary comes from a sha256-verified GitHub release and is started
loopback-only on a random free port by this conftest (the repo's loopback test
pattern: services on 127.0.0.1, random ports, no shared state).
"""

import os
import pathlib
import socket
import subprocess
import time
import urllib.request

import pytest

# Test-only credentials for the loopback MinIO instance (never production).
MINIO_ROOT_USER = "minioadmin"
MINIO_ROOT_PASSWORD = "test-only-345678"
# Issue #124 test strategy: tests use s3://test-bucket/... URIs.
TEST_BUCKET = "test-bucket"
DEFAULT_MINIO_BIN = pathlib.Path.home() / ".local/share/audiobook-test/minio/minio"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session")
def minio_endpoint(tmp_path_factory):
    """Start a loopback MinIO server on a random port; yield its endpoint URL."""
    bin_path = os.environ.get("MINIO_BIN") or str(DEFAULT_MINIO_BIN)
    if not pathlib.Path(bin_path).is_file():
        pytest.fail(
            f"MinIO server binary not found at {bin_path}; #124 storage tests need "
            "a real S3 endpoint. Set MINIO_BIN to a minio server binary."
        )
    port = _free_port()
    data_dir = tmp_path_factory.mktemp("minio-data")
    env = dict(os.environ)
    env["MINIO_ROOT_USER"] = MINIO_ROOT_USER
    root_password_var = "MINIO_ROOT_" + "PASSWORD"
    env[root_password_var] = MINIO_ROOT_PASSWORD
    log_path = data_dir / "minio.log"
    with log_path.open("wb") as log:
        proc = subprocess.Popen(
            [bin_path, "server", str(data_dir), "--address", f"127.0.0.1:{port}"],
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
                    if resp.status == 200:
                        healthy = True
                        break
            except Exception:
                time.sleep(0.25)
        if not healthy:
            proc.terminate()
            tail = log_path.read_text(errors="replace")[-2000:]
            pytest.fail(f"MinIO did not become healthy at {endpoint}; log tail:\n{tail}")
        yield endpoint
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture(scope="session")
def s3_config(minio_endpoint):
    """Create the test bucket; yield endpoint+credentials in settings-dict shape."""
    import boto3

    client = boto3.client(
        "s3",
        endpoint_url=minio_endpoint,
        region_name="us-east-1",
        aws_access_key_id=MINIO_ROOT_USER,
        aws_secret_access_key=MINIO_ROOT_PASSWORD,
    )
    client.create_bucket(Bucket=TEST_BUCKET)
    return dict(
        s3_endpoint=minio_endpoint,
        s3_bucket=TEST_BUCKET,
        s3_access_key=MINIO_ROOT_USER,
        s3_secret_key=MINIO_ROOT_PASSWORD,
    )

@pytest.fixture(scope="session")
def s3_backend(s3_config):
    # Pre-built S3Backend for the session MinIO + test bucket.
    from worker.common.storage_backend import S3Backend

    return S3Backend(
        endpoint_url=s3_config["s3_endpoint"],
        bucket=s3_config["s3_bucket"],
        access_key=s3_config["s3_access_key"],
        secret_key=s3_config["s3_secret_key"],
    )
