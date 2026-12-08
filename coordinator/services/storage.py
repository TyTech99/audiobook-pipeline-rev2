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
