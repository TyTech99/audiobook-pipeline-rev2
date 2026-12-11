"""Local/file storage helpers for prep and TTS workers."""

from __future__ import annotations

import os
import pathlib
import shutil

import httpx


def _local_path(url: str) -> pathlib.Path:
    if url.startswith("file://"):
        return pathlib.Path(url[len("file://"):])
    return pathlib.Path(url)


def _s3_key(url: str) -> str:
    """The object key of an s3://bucket/key URI."""
    if not url.startswith("s3://"):
        raise ValueError(f"not an s3:// URI: {url}")
    bucket, _, key = url[len("s3://"):].partition("/")
    if not bucket or not key:
        raise ValueError(f"s3:// URI needs a bucket and key: {url}")
    return key


def presign_job_objects(
    coordinator_url: str,
    api_key: str,
    job_id: str,
    objects: list[dict],
    claim_token: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, str]:
    """Ask the claim-bound coordinator endpoint for per-object presigned URLs.

    Workers never see the service credential and never hold long-lived S3
    keys (#124 P2 ruling). The returned map is keyed by object key.
    """
    client = http_client or httpx.Client(timeout=30)
    response = client.post(
        f"{coordinator_url.rstrip('/')}/jobs/{job_id}/presign",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"objects": objects, "claim_token": claim_token},
    )
    response.raise_for_status()
    return {item["key"]: item["url"] for item in response.json()["urls"]}


def get_presigned(url: str, http_client: httpx.Client | None = None) -> bytes:
    client = http_client or httpx.Client(timeout=60)
    response = client.get(url)
    response.raise_for_status()
    return response.content


def put_presigned(url: str, data: bytes, http_client: httpx.Client | None = None) -> None:
    client = http_client or httpx.Client(timeout=60)
    response = client.put(url, content=data)
    response.raise_for_status()


def download_bytes(
    url: str,
    http_client: httpx.Client | None = None,
    presigned: dict[str, str] | None = None,
) -> bytes:
    """Download a file from file://, an absolute path, http(s)://, or S3.

    s3:// URIs need a coordinator-issued presigned URL passed in `presigned`
    (keyed by the s3:// URI); workers never hold static S3 credentials.
    """
    if url.startswith("s3://"):
        if not presigned or url not in presigned:
            raise ValueError(f"s3:// URL {url} requires a coordinator presigned URL")
        return get_presigned(presigned[url], http_client)
    if url.startswith("file://"):
        return _local_path(url).read_bytes()
    if url.startswith("http://") or url.startswith("https://"):
        client = http_client or httpx.Client(timeout=30)
        response = client.get(url)
        response.raise_for_status()
        return response.content
    if os.path.isabs(url):
        return pathlib.Path(url).read_bytes()
    raise ValueError(f"Unsupported URL scheme or path: {url}")


def upload_package_dir(output_prefix: str, files: dict[str, bytes | str]) -> str:
    """Write package files under a local directory. Returns path ending with '/'."""
    dest = _local_path(output_prefix)
    dest.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        if isinstance(data, str):
            (dest / name).write_text(data)
        else:
            (dest / name).write_bytes(data)
    return str(dest) + "/"


def download_dir(url: str, dest_dir: str | pathlib.Path) -> None:
    """Copy all files from a local package directory into dest_dir."""
    src = _local_path(url)
    dest = pathlib.Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.is_file():
            shutil.copy2(item, dest / item.name)


def upload_dir(src_dir: str | pathlib.Path, output_prefix: str) -> str:
    """Copy a directory's contents to output_prefix. Returns path ending with '/'."""
    src = pathlib.Path(src_dir)
    dest = _local_path(output_prefix)
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dest, dirs_exist_ok=True)
    return str(dest) + "/"


def checkpoint_location(
    output_prefix: str, storage_root: str | pathlib.Path
) -> tuple[pathlib.Path, str | None]:
    """Where this job's resume checkpoints live (#196).

    Checkpoints live under the job's own storage prefix — never in the
    worker's staging tree, which is deleted on every exit, and never in the
    recipe output dir, which ships as payload. A job-level retry reuses the
    job_id, so the next attempt finds them and the recipe skips completed
    chapters.

    Returns (local directory the recipe container mounts, s3:// object prefix
    or None for the local-file backend):

    - ``file:///var/lib/audiobook/audio/{job}/`` ->
      ``(/var/lib/audiobook/audio/{job}/checkpoint, None)``
    - ``s3://bucket/audio/{job}/`` ->
      ``(<storage_root>/audio/{job}/checkpoint, s3://bucket/audio/{job}/checkpoint/)``
    """
    prefix = str(output_prefix or "").strip()
    if prefix.startswith("s3://"):
        bucket, _, key = prefix[len("s3://"):].partition("/")
        if not bucket or not key.strip("/"):
            raise ValueError(f"s3:// prefix needs a bucket and key: {output_prefix}")
        base = key.rstrip("/") + "/checkpoint"
        return pathlib.Path(storage_root) / base, f"s3://{bucket}/{base}/"
    if not prefix:
        raise ValueError("checkpoint_location needs the job's output prefix")
    return _local_path(prefix) / "checkpoint", None

