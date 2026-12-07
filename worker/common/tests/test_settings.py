"""Tests for the #124 P1 settings wiring: S3_ENDPOINT / S3_BUCKET from env."""

from worker.common.settings import flatten_worker_settings

BASE_RAW = {
    "worker": {"node_id": "node-test"},
    "coordinator": {"url": "http://coordinator.test", "api_key": "***"},
}


def test_flatten_reads_s3_endpoint_and_bucket_from_env(monkeypatch):
    monkeypatch.setenv("S3_ENDPOINT", "http://127.0.0.1:9000")
    monkeypatch.setenv("S3_BUCKET", "settings-bucket")
    flat = flatten_worker_settings(dict(BASE_RAW))
    assert flat["s3_endpoint"] == "http://127.0.0.1:9000"
    assert flat["s3_bucket"] == "settings-bucket"


def test_flatten_s3_keys_default_to_empty(monkeypatch):
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    monkeypatch.delenv("S3_BUCKET", raising=False)
    flat = flatten_worker_settings(dict(BASE_RAW))
    assert flat["s3_endpoint"] == ""
    assert flat["s3_bucket"] == ""