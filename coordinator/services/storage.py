"""#124 P2: coordinator-issued presigned S3/MinIO URLs.

The coordinator holds the runtime service credential in env (never persisted,
never returned) and uses it at claim time to mint short-lived, per-object
presigned URLs. Workers receive runtime-only URLs scoped to the job's
assigned prefixes; the coordinator never proxies blob traffic.

Multipart: single-part PUT under the 100MB threshold; above it the worker
requests on-demand part URLs (part_number + upload_id). Listing stays
coordinator-side.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import boto3

from coordinator.config import Settings
from coordinator.errors import ApiError

MULTIPART_THRESHOLD_BYTES = 100 * 1024 * 1024
MIN_EXPIRES_IN = 60
MAX_EXPIRES_IN = 3600

# Job-type -> allowed prefixes (relative to the bucket).
_PREFIXES = {
    "prep": ("submissions", "packages"),
    "convert": ("packages", "audio"),
}


def allowed_prefixes(job_type: str, job_id: str) -> list[str]:
    prefixes = _PREFIXES.get(job_type)
    if not prefixes:
        raise ApiError(400, "invalid_job_type", f"unknown job type '{job_type}'")
    return [f"{prefix}/{job_id}/" for prefix in prefixes]


def _client(settings: Settings):
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
    )


def presign_objects(
    settings: Settings,
    job_id: str,
    job_type: str,
    objects: list,
) -> dict:
    """Validate and mint presigned URLs for the given objects.

    `objects` is a list of PresignObjectIn-like dicts/models with keys:
    key, method ("get"|"put"), expires_in (optional), part_number (optional),
    upload_id (optional).
    """
    if not settings.s3_endpoint or not settings.s3_bucket:
        raise ApiError(503, "storage_disabled", "S3 is not configured")
    if not settings.s3_access_key or not settings.s3_secret_key:
        raise ApiError(503, "storage_disabled", "S3 credentials are not configured")

    prefixes = allowed_prefixes(job_type, job_id)
    client = _client(settings)
    urls = []
    for obj in objects:
        key = obj.key if hasattr(obj, "key") else obj["key"]
        method = obj.method if hasattr(obj, "method") else obj.get("method", "get")
        expires_in = obj.expires_in if hasattr(obj, "expires_in") else obj.get("expires_in")
        part_number = obj.part_number if hasattr(obj, "part_number") else obj.get("part_number")
        upload_id = obj.upload_id if hasattr(obj, "upload_id") else obj.get("upload_id")

        if method not in ("get", "put"):
            raise ApiError(400, "invalid_method", f"unsupported method '{method}'")
        if not any(key.startswith(prefix) for prefix in prefixes):
            raise ApiError(403, "forbidden", "key is outside this job's assigned prefixes")
        if expires_in is None:
            expires_in = settings.claim_lease_seconds
        if not (MIN_EXPIRES_IN <= expires_in <= MAX_EXPIRES_IN):
            raise ApiError(400, "invalid_expires_in", "expires_in out of bounds")
        if method == "get":
            if part_number is not None or upload_id is not None:
                raise ApiError(400, "invalid_multipart", "GET URLs do not take part_number/upload_id")
            params = {"Bucket": settings.s3_bucket, "Key": key}
        else:
            if part_number is not None:
                if not upload_id:
                    raise ApiError(400, "invalid_multipart", "part_number requires upload_id")
                if part_number < 1:
                    raise ApiError(400, "invalid_multipart", "part_number must be >= 1")
                params = {
                    "Bucket": settings.s3_bucket,
                    "Key": key,
                    "PartNumber": part_number,
                    "UploadId": upload_id,
                }
            else:
                if upload_id is not None:
                    raise ApiError(400, "invalid_multipart", "upload_id requires part_number")
                params = {"Bucket": settings.s3_bucket, "Key": key}

        if method == "get":
            operation = "get_object"
        elif part_number is not None:
            operation = "upload_part"
        else:
            operation = "put_object"
        url = client.generate_presigned_url(
            operation,
            Params=params,
            ExpiresIn=expires_in,
        )
        urls.append({"key": key, "method": method, "url": url, "expires_in": expires_in})

    return {"urls": urls}


# --- #106: local upload path construction, in the one storage module --------

_CHUNK_BYTES = 1024 * 1024


def storage_root() -> str:
    return os.environ.get("STORAGE_ROOT", "/var/lib/audiobook")


def safe_upload_name(filename: str | None) -> str:
    name = os.path.basename(filename or "")
    if not name or name in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        raise ApiError(400, "invalid_request", "invalid upload filename")
    return name


def upload_path(upload_id, filename: str) -> Path:
    """Every upload lands under {STORAGE_ROOT}/uploads/{id}/{safe name}."""
    return Path(storage_root()) / "uploads" / str(upload_id) / safe_upload_name(filename)


def validate_upload_format(filename: str, allowed_formats) -> str:
    suffix = Path(safe_upload_name(filename)).suffix.lower()
    allowed = {str(item).lower() for item in allowed_formats}
    if suffix not in allowed:
        raise ApiError(400, "invalid_format", f"unsupported upload format: {suffix or 'none'}")
    return suffix


def save_upload(upload_id, filename, source, max_bytes: int, allowed_formats) -> tuple[str, int]:
    """Stream one upload into its id-scoped directory, enforcing the byte cap.

    Format and filename are rejected before any file is created, and the cap
    is checked on each chunk as well as on Content-Length by the router, so a
    chunked request cannot dodge it. A partial file is removed on failure.
    """
    safe_name = safe_upload_name(filename)
    validate_upload_format(safe_name, allowed_formats)
    path = upload_path(upload_id, safe_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    try:
        with path.open("wb") as out:
            while True:
                chunk = source.read(_CHUNK_BYTES)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise ApiError(413, "upload_too_large", f"upload exceeds {max_bytes} bytes")
                out.write(chunk)
    except Exception:
        if path.exists():
            path.unlink()
        raise
    return str(path), written


def _s3_uri(uri: str) -> tuple[str, str]:
    """Split an s3://bucket/key URI into (bucket, key)."""
    if not uri.startswith("s3://"):
        raise ApiError(400, "invalid_request", f"not an s3:// URI: {uri}")
    bucket, _, key = uri[len("s3://"):].partition("/")
    if not bucket or not key:
        raise ApiError(400, "invalid_request", f"s3:// URI needs a bucket and key: {uri}")
    return bucket, key


def list_objects(settings: Settings, prefix: str) -> list[dict]:
    """#124 P4: list objects under an s3:// prefix, coordinator-side only.

    Workers never list a bucket: the coordinator holds the service credential
    and returns object metadata so the API can enumerate job artifacts.
    """
    if not settings.s3_endpoint or not settings.s3_bucket:
        raise ApiError(503, "storage_disabled", "S3 is not configured")
    bucket, key = _s3_uri(prefix)
    if bucket != settings.s3_bucket:
        raise ApiError(403, "forbidden", "prefix is outside the configured bucket")
    response = _client(settings).list_objects_v2(Bucket=bucket, Prefix=key)
    return [
        {
            "key": item["Key"],
            "size_bytes": int(item["Size"]),
            "url": f"s3://{bucket}/{item['Key']}",
        }
        for item in response.get("Contents", [])
    ]
