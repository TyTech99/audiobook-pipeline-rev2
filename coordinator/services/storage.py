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
from botocore.client import Config

from coordinator.config import Settings
from coordinator.errors import ApiError

MULTIPART_THRESHOLD_BYTES = 100 * 1024 * 1024
MIN_EXPIRES_IN = 60
MAX_EXPIRES_IN = 3600

# The three job-scoped prefix trees in the bucket (#124 object layout).
_SUBMISSIONS = "submissions"
_PACKAGES = "packages"
_AUDIO = "audio"

# Job-type -> allowed prefixes (relative to the bucket).
_PREFIXES = {
    "prep": (_SUBMISSIONS, _PACKAGES),
    "convert": (_PACKAGES, _AUDIO),
}

# Job-type -> the tree the job publishes into: prep writes the package
# bundle, convert writes the rendered audio. Queue-message prefixes are built
# by output_prefix() below from this table — never from a literal at the call
# site — so jobs.py, the reaper and the presign containment rule agree.
_OUTPUT_TREE = {"prep": _PACKAGES, "convert": _AUDIO}


def allowed_prefixes(job_type: str, job_id: str) -> list[str]:
    prefixes = _PREFIXES.get(job_type)
    if not prefixes:
        raise ApiError(400, "invalid_job_type", f"unknown job type '{job_type}'")
    return [f"{prefix}/{job_id}/" for prefix in prefixes]


def s3_configured(settings: Settings | None) -> bool:
    """True when the coordinator has a storage association (endpoint + bucket).

    Both are required: an endpoint without a bucket cannot address an object,
    and a bucket without an endpoint is not usable. Anything else keeps the
    agreed local-file fallback.
    """
    return bool(settings is not None and settings.s3_endpoint and settings.s3_bucket)


def output_prefix(settings: Settings | None, job_type: str, job_id) -> str:
    """The output prefix a queue message gives a worker (#124).

    The job-scoped prefix is the same one the coordinator already enforces at
    presign and completion time — prep publishes `packages/{job_id}/`,
    convert publishes `audio/{job_id}/`. Which scheme fronts it is a property
    of the configured backend, not of the caller:

    - S3 configured (endpoint + bucket): `s3://{bucket}/{tree}/{job_id}/`, so
      both hosts address the same object store instead of their own scratch
      disks.
    - Otherwise: `file://{STORAGE_ROOT}/{tree}/{job_id}/`, the agreed local
      fallback, unchanged in shape.

    A half-configured association (endpoint or bucket, not both) raises
    instead of quietly falling back: a job published to a worker's scratch
    disk is unreachable from the other host.
    """
    tree = _OUTPUT_TREE.get(job_type)
    if tree is None:
        raise ApiError(400, "invalid_job_type", f"unknown job type '{job_type}'")
    if s3_configured(settings):
        return f"s3://{settings.s3_bucket}/{tree}/{job_id}/"
    if settings is not None and (settings.s3_endpoint or settings.s3_bucket):
        raise ApiError(
            503,
            "storage_disabled",
            "S3 is partially configured: endpoint and bucket must both be set",
        )
    return f"file://{storage_root()}/{tree}/{job_id}/"


def _client(settings: Settings):
    # SigV4 explicitly: botocore's default S3 signer in us-east-1 presigns
    # with the legacy V2 style (AWSAccessKeyId/Signature/Expires), which
    # S3-compatible stores reject with 403 SignatureDoesNotMatch. Direct
    # calls already negotiate V4; presigned URLs must say so too.
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        config=Config(signature_version="s3v4"),
    )


def submitted_input_scope(settings: Settings, input_url: str | None) -> tuple[str, bool] | None:
    """The (key, is_prefix) a job's declared s3:// input names, or None.

    A job is always allowed to READ the input the coordinator gave it: a prep
    job names one submitted object, a convert job names the prep package
    prefix (`packages/{prep_job_id}/`). Neither sits under the job's own
    `{tree}/{job_id}/` prefixes, so the prefix rule alone would 403 at the
    worker's very first GET — that was the failure on the s3:// input path.

    A trailing "/" marks a whole-prefix read; otherwise the scope is one
    exact object. A bucket other than the configured one is refused here
    rather than signed: the coordinator can only sign for its own bucket, and
    a mismatched `S3_BUCKET` must say so instead of surfacing later as a
    confusing 404/403 from the store.
    """
    if not input_url or not isinstance(input_url, str) or not input_url.startswith("s3://"):
        return None
    bucket, _, key = input_url[len("s3://"):].partition("/")
    if not bucket or not key:
        return None
    if bucket != settings.s3_bucket:
        raise ApiError(
            403,
            "forbidden",
            f"input_url names bucket '{bucket}', but the coordinator is configured for "
            f"'{settings.s3_bucket}'",
        )
    return key, key.endswith("/")


def presign_objects(
    settings: Settings,
    job_id: str,
    job_type: str,
    objects: list,
    *,
    input_url: str | None = None,
) -> dict:
    """Validate and mint presigned URLs for the given objects.

    `objects` is a list of PresignObjectIn-like dicts/models with keys:
    key, method ("get"|"put"), expires_in (optional), part_number (optional),
    upload_id (optional).

    Writes stay inside the job's own output prefix. Reads are additionally
    allowed for the job's declared `input_url` (see submitted_input_scope):
    prep reads its submitted source, convert reads the prep package it was
    admitted against. Anything else is the same 403 as before.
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
        allowed = any(key.startswith(prefix) for prefix in prefixes)
        if not allowed and method == "get":
            scope = submitted_input_scope(settings, input_url)
            if scope is not None:
                scope_key, is_prefix = scope
                allowed = key.startswith(scope_key) if is_prefix else key == scope_key
        if not allowed:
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


def upload_key(upload_id, filename: str) -> str:
    """Every S3-configured upload lands under submissions/{id}/{safe name}."""
    return f"{_SUBMISSIONS}/{upload_id}/{safe_upload_name(filename)}"


def save_upload_s3(settings: Settings, upload_id, filename, source, max_bytes: int, allowed_formats) -> int:
    """Stream one upload to the configured bucket, enforcing the byte cap.

    The #213 INPUT seam: with S3 configured the coordinator is not the reader
    of its own uploads — the prep worker fetches the object with a
    coordinator-presigned GET. So the bytes go to the bucket (the shared
    store both hosts can reach) and never to the coordinator's disk.

    Format and filename are validated before any object is created; the cap
    is checked per chunk while streaming, and a partially uploaded object is
    removed when the stream fails or overshoots. Returns the byte count.
    """
    safe_name = safe_upload_name(filename)
    validate_upload_format(safe_name, allowed_formats)
    if not settings.s3_access_key or not settings.s3_secret_key:
        raise ApiError(503, "storage_disabled", "S3 credentials are not configured")
    key = upload_key(upload_id, safe_name)
    client = _client(settings)
    reader = _CappedReader(source, max_bytes)
    try:
        client.upload_fileobj(
            reader,
            Bucket=settings.s3_bucket,
            Key=key,
        )
    except _UploadTooLarge:
        _delete_quietly(client, settings.s3_bucket, key)
        raise ApiError(413, "upload_too_large", f"upload exceeds {max_bytes} bytes")
    except Exception:
        _delete_quietly(client, settings.s3_bucket, key)
        raise
    return reader.written


class _UploadTooLarge(Exception):
    """Raised inside the capped reader when the stream exceeds the byte cap."""


class _CappedReader:
    """File-like wrapper that counts bytes and raises past the cap.

    boto3's upload_fileobj only needs read(); the cap fires mid-stream so an
    oversized chunked request cannot slip past the Content-Length check.
    """

    def __init__(self, source, max_bytes: int):
        self._source = source
        self._max_bytes = max_bytes
        self.written = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._source.read(size)
        if not chunk:
            return b""
        self.written += len(chunk)
        if self.written > self._max_bytes:
            raise _UploadTooLarge()
        return chunk


def _delete_quietly(client, bucket: str, key: str) -> None:
    try:
        client.delete_object(Bucket=bucket, Key=key)
    except Exception:
        pass  # cleanup is best-effort; the original error is what matters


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


def download_prefix(settings: Settings, prefix: str, dest_dir: str) -> str:
    """Fetch every object under an s3:// prefix into dest_dir (coordinator-side).

    Admission validates a prep package before a convert job may reference it,
    and the package contract reads files from a directory. When the package
    lives in the bucket (the normal path once prep writes s3://), the
    coordinator materialises it with its service credential — the same
    credential that already lists and presigns — instead of asking a worker's
    disk for something it does not have.

    Read-only; the target directory is caller-owned and temporary. Returns
    dest_dir with a trailing "/" so it has the same shape as `_artifact_dir`.
    """
    if not settings.s3_endpoint or not settings.s3_bucket:
        raise ApiError(503, "storage_disabled", "S3 is not configured")
    if not settings.s3_access_key or not settings.s3_secret_key:
        raise ApiError(503, "storage_disabled", "S3 credentials are not configured")
    bucket, key_prefix = _s3_uri(prefix)
    if bucket != settings.s3_bucket:
        raise ApiError(403, "forbidden", "prefix is outside the configured bucket")
    client = _client(settings)
    root = Path(dest_dir)
    root.mkdir(parents=True, exist_ok=True)
    token = None
    while True:
        kwargs = {"Bucket": bucket, "Prefix": key_prefix}
        if token:
            kwargs["ContinuationToken"] = token
        response = client.list_objects_v2(**kwargs)
        for item in response.get("Contents", []):
            key = item["Key"]
            relative = key[len(key_prefix):]
            parts = [part for part in relative.split("/") if part]
            if not parts or any(part in (".", "..") for part in parts):
                continue
            target = root.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            body = client.get_object(Bucket=bucket, Key=key)["Body"].read()
            target.write_bytes(body)
        if not response.get("IsTruncated"):
            break
        token = response.get("NextContinuationToken")
        if not token:
            break
    return str(root).rstrip("/") + "/"


def delete_prefix(settings: Settings, prefix: str) -> int:
    """#196: delete every object under an s3:// prefix.

    The coordinator is the only component allowed to remove objects: workers
    hold presign-only rights (get/put, no delete), so job-scoped cleanup —
    chapter checkpoints pruned on successful completion — runs here with the
    service credential. Returns the number of objects removed.
    """
    if not settings.s3_endpoint or not settings.s3_bucket:
        raise ApiError(503, "storage_disabled", "S3 is not configured")
    bucket, key = _s3_uri(prefix)
    if bucket != settings.s3_bucket:
        raise ApiError(403, "forbidden", "prefix is outside the configured bucket")
    client = _client(settings)
    removed = 0
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=key):
        objects = [{"Key": item["Key"]} for item in page.get("Contents", [])]
        if not objects:
            continue
        client.delete_objects(Bucket=bucket, Delete={"Objects": objects, "Quiet": True})
        removed += len(objects)
    return removed

