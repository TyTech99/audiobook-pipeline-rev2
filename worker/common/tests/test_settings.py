"""Tests for the #124 P1 settings wiring: S3_ENDPOINT / S3_BUCKET from env."""

from worker.common.settings import flatten_worker_settings, job_output_prefix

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


def test_job_output_prefix_is_the_queue_message():
    """The coordinator's choice wins — the worker writes where it was told."""
    message = {
        "job_id": "j1",
        "type": "prep",
        "output_prefix": "s3://pipeline-bucket/packages/j1/",
    }
    settings = {"output_prefix": "file:///var/lib/audiobook/packages/j1/"}
    assert job_output_prefix(settings, message) == "s3://pipeline-bucket/packages/j1/"


def test_job_output_prefix_falls_back_to_settings_then_local():
    """An older message with no prefix keeps the old local behaviour."""
    assert (
        job_output_prefix(
            {"output_prefix": "file:///scratch/out/"},
            {"job_id": "j1", "type": "convert"},
        )
        == "file:///scratch/out/"
    )
    assert (
        job_output_prefix(
            {"storage_root": "/data"},
            {"job_id": "j1", "type": "convert"},
        )
        == "file:///data/audio/j1/"
    )
    assert (
        job_output_prefix(
            {"storage_root": "/data"},
            {"job_id": "j2", "type": "prep"},
        )
        == "file:///data/packages/j2/"
    )