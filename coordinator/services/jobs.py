from __future__ import annotations

import json
import logging
import os
import re
import secrets
from datetime import timedelta
from uuid import uuid4

import redis
from psycopg import Connection
from psycopg.types.json import Json

import os

from coordinator.auth import Principal
from coordinator.clock import iso, utcnow
from coordinator.config import Settings
from coordinator.errors import ApiError
from coordinator.services import storage as storage_service
from coordinator.services.nodes import _load as _load_node
from coordinator.services.rules import WORKER_FOR_QUEUE, hash_key, keys_equal

logger = logging.getLogger(__name__)


def _storage_root() -> str:
    """Local storage root; the env lookup lives in the storage module."""
    return storage_service.storage_root()


_ARTIFACT_MEDIA_TYPES = {
    ".epub": "application/epub+zip",
    ".json": "application/json",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".m4b": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".txt": "text/plain",
    ".pdf": "application/pdf",
}


def _media_type(filename: str) -> str:
    return _ARTIFACT_MEDIA_TYPES.get(os.path.splitext(filename)[1].lower(), "application/octet-stream")


def _artifact_dir(row: dict) -> str | None:
    """Local directory holding a job's artifacts (audio output first, else package).

    Workers report package_url/output_url as bare absolute paths, while the
    API's own submit path (convert jobs) stores file:// URLs — accept both.
    s3:// artifacts are resolved through the storage module instead (#124 P4),
    as are https:// and relative paths.
    """
    url = row["output_url"] or row["package_url"]
    if not url or url.startswith("s3://"):
        return None
    if url.startswith("file://"):
        url = url[len("file://"):]
    if not os.path.isabs(url):
        return None
    return url.rstrip("/") + "/"


def _s3_artifact_prefix(row: dict, job_id) -> str | None:
    """The s3:// prefix this job's artifacts must live under, or None.

    A prep job publishes packages/{job_id}/, a convert job publishes
    audio/{job_id}/. Anything outside its own prefix is rejected — the same
    containment rule #125 P4 applies to local paths.
    """
    url = row["output_url"] or row["package_url"] or ""
    if not url.startswith("s3://"):
        return None
    bucket, _, key = url[len("s3://"):].partition("/")
    if not bucket or not key:
        raise ApiError(400, "invalid_request", "invalid s3:// artifact URL")
    subdir = "audio" if row["type"] == "convert" else "packages"
    prefix = f"{subdir}/{job_id}/"
    if not key.startswith(prefix):
        raise ApiError(400, "artifact_path_outside_prefix", "artifact URL is outside this job's prefix")
    return f"s3://{bucket}/{prefix}"


def _artifact_within_job_prefix(url: str | None, subdir: str, job_id) -> bool:
    """#125 P4: a completion artifact must live under the job's expected prefix.

    Until #124 lands, a node may only point a completion at
    {STORAGE_ROOT}/{subdir}/{job_id}/. Accepts the bare absolute paths workers
    report and the file:// URLs the queue message uses (same normalization as
    _artifact_dir); rejects traversal and anything outside the prefix. A missing
    path is allowed (nothing to contain), matching the pre-#125 behavior.
    """
    if not url:
        return True
    if url.startswith("s3://"):
        _, _, key = url[len("s3://"):].partition("/")
        return key.startswith(f"{subdir}/{job_id}/")
    path = url
    if path.startswith("file://"):
        path = path[len("file://"):]
    if not os.path.isabs(path):
        return False
    root = _storage_root().rstrip("/")
    expected = os.path.normpath(f"{root}/{subdir}/{job_id}")
    path = os.path.normpath(path)
    return path == expected or path.startswith(expected + os.sep)


def _artifact_components(filename: str) -> list[str] | None:
    """Split an artifact path into safe components, or None if unsafe."""
    parts = [p for p in filename.split("/") if p]
    if not parts:
        return None
    for part in parts:
        if part in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", part):
            return None
    return parts


def list_artifacts(conn: Connection, job_id, principal: Principal, settings=None) -> dict:
    """List downloadable artifacts for a job (#57, #124 P4).

    s3:// jobs are listed from their coordinator-scoped prefix; local jobs
    keep the original directory walk. Agent principals are restricted to
    their own jobs; operators can list any.
    """
    row = _load_job(conn, job_id)
    _require_artifact_owner(row, principal)
    s3_prefix = _s3_artifact_prefix(row, job_id)
    if s3_prefix is not None:
        from coordinator.services import storage as storage_service

        _, _, key_prefix = s3_prefix[len("s3://"):].partition("/")
        artifacts = []
        for obj in storage_service.list_objects(settings, s3_prefix):
            rel = obj["key"][len(key_prefix):] if obj["key"].startswith(key_prefix) else obj["key"]
            if not rel:
                continue
            artifacts.append(
                {
                    "filename": rel,
                    "size_bytes": obj["size_bytes"],
                    "media_type": _media_type(rel),
                    "url": f"/api/v1/jobs/{job_id}/artifacts/{rel}",
                }
            )
        return {"job_id": str(job_id), "status": row["status"], "artifacts": artifacts}
    directory = _artifact_dir(row)
    if directory is None or not os.path.isdir(directory):
        raise ApiError(404, "artifacts_not_found", "no artifacts available for this job")
    artifacts = []
    for current_root, dirnames, filenames in os.walk(directory):
        dirnames.sort()
        for name in sorted(filenames):
            rel = os.path.relpath(os.path.join(current_root, name), directory)
            path = os.path.join(current_root, name)
            artifacts.append(
                {
                    "filename": rel,
                    "size_bytes": os.path.getsize(path),
                    "media_type": _media_type(name),
                    "url": f"/api/v1/jobs/{job_id}/artifacts/{rel}",
                }
            )
    return {"job_id": str(job_id), "status": row["status"], "artifacts": artifacts}


def get_artifact(
    conn: Connection, job_id, filename: str, principal: Principal, settings=None
) -> tuple[str, str, bool]:
    """Resolve an artifact to (source, media_type, is_remote).

    Path components are restricted to [A-Za-z0-9._-] — no traversal, no
    absolute paths, no hidden tricks. For s3:// jobs the source is a
    coordinator-issued presigned GET URL and the router redirects to it;
    local jobs keep the original FileResponse path. Agent principals may
    only resolve artifacts for jobs they own.
    """
    parts = _artifact_components(filename)
    if parts is None:
        raise ApiError(400, "invalid_request", "invalid artifact filename")
    row = _load_job(conn, job_id)
    _require_artifact_owner(row, principal)
    s3_prefix = _s3_artifact_prefix(row, job_id)
    if s3_prefix is not None:
        from coordinator.services import storage as storage_service

        _, _, key_prefix = s3_prefix[len("s3://"):].partition("/")
        key = key_prefix + "/".join(parts)
        urls = storage_service.presign_objects(
            settings, job_id, row["type"], [{"key": key, "method": "get"}]
        )["urls"]
        return urls[0]["url"], _media_type(parts[-1]), True
    directory = _artifact_dir(row)
    path = os.path.join(directory, *parts) if directory else None
    if path is None or not os.path.isfile(path):
        raise ApiError(404, "artifact_not_found", "artifact not found")
    return path, _media_type(parts[-1]), False

PREP_QUEUE = "prep:pending"
CONVERT_QUEUE = "convert:pending"
PREP_PROCESSING = "prep:processing"
CONVERT_PROCESSING = "convert:processing"
FAILED_QUEUE = "failed"
CLAIMS_HASH = "job:claims"  # single definition; reaper.py imports this

PREP_TRANSITIONS = {
    "submitted": {"in_progress", "cancelled"},
    "in_progress": {"prep_complete", "failed", "cancelled"},
    "prep_complete": {"converting", "cancelled"},
    "converting": {"complete", "convert_failed", "cancelled"},
    "failed": set(),
    "convert_failed": set(),
    "complete": set(),
    "cancelled": set(),
}


def _load_job(conn: Connection, job_id) -> dict:
    row = conn.execute("SELECT * FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
    if row is None:
        raise ApiError(404, "job_not_found", f"job '{job_id}' not found")
    return row


def _require_artifact_owner(row: dict, principal: Principal) -> None:
    """Artifact reads are owner-scoped for agents; operators may read any job.

    A non-owner gets 404, not 403, so the response does not confirm that the
    job exists. All agent keys resolve to the "agent" principal, so ownership
    is keyed on the job's owner column (#106).
    """
    if principal.key_class == "operator":
        return
    if principal.key_class == "agent" and row["owner"] == principal.name:
        return
    raise ApiError(404, "artifacts_not_found", "no artifacts available for this job")


def _public(row: dict) -> dict:
    metadata = row["metadata"] or {}
    return {
        "job_id": str(row["job_id"]),
        "type": row["type"],
        "status": row["status"],
        "target_worker": row.get("target_worker"),
        "bypass_constraints": row.get("bypass_constraints"),
        "input_format": row["input_format"],
        "input_url": row["input_url"],
        "package_url": row["package_url"],
        "output_url": row["output_url"],
        "metadata": row["metadata"],
        "prep": row["prep"],
        "convert": row["convert"],
        "progress": row["progress"],
        "error": row["error"],
        "retry_count": row["retry_count"],
        # The TTS worker replaces the queue message with this row before
        # launching the recipe container (worker.py idempotency check),
        # so the recipe selection must ride on the row itself, with the
        # same convert-phase-overrides-metadata semantics the retry
        # message builder uses.
        "voice_recipe": (row["convert"] or {}).get("voice_recipe") or metadata.get("voice_recipe") or {},
        "performance_style": (row["convert"] or {}).get("performance_style")
        or metadata.get("performance_style")
        or "neutral",
        "created_at": iso(row["created_at"]),
        "updated_at": iso(row["updated_at"]),
    }


def submit_job(
    conn: Connection,
    body: dict,
    settings: Settings,
    redis_client: redis.Redis,
    principal: Principal | None = None,
) -> dict:
    job_type = body.get("type")
    if job_type not in ("prep", "convert"):
        raise ApiError(400, "invalid_request", "type must be prep or convert")
    # #126 D5: convert jobs reference the package by prep_job_id. The admission
    # gate validates the prep job's package (version, quality profile, artifacts,
    # checksums, semantics) BEFORE anything is inserted or queued. The queue
    # message still carries package_url and input_url (same value) so TTS
    # workers download without remapping.
    if job_type == "convert":
        prep_job_id = body.get("prep_job_id")
        if not prep_job_id:
            raise ApiError(400, "invalid_request", "convert jobs require prep_job_id")
        from . import admission  # lazy: admission imports _artifact_dir from this module

        package_url = admission.admit_package(conn, prep_job_id, settings)
        input_url = package_url
        input_format = None
    else:
        if not body.get("input_url"):
            raise ApiError(400, "invalid_request", "input_url is required")
        package_url = None
        input_url = body.get("input_url")
        input_format = body.get("input_format")
    metadata = body.get("metadata") or {}
    page_range = body.get("page_range")
    if page_range is not None:
        if len(page_range) != 2 or not all(isinstance(p, int) and p >= 1 for p in page_range):
            raise ApiError(400, "invalid_request", "page_range must be [start, end] with start >= 1 and end >= start")
        if page_range[1] < page_range[0]:
            raise ApiError(400, "invalid_request", "page_range end must be >= start")
        metadata["page_range"] = page_range
    # #107: pin/bypass fields are operator-gated at the router. Coupling is a
    # service invariant: an unpinned job may never bypass a constraint.
    target_worker = body.get("target_worker")
    bypass_constraints = body.get("bypass_constraints")
    if target_worker is not None and not isinstance(target_worker, str):
        raise ApiError(400, "invalid_request", "target_worker must be a worker_id string")
    if bypass_constraints is not None:
        if not isinstance(bypass_constraints, list) or not all(isinstance(c, str) for c in bypass_constraints):
            raise ApiError(400, "invalid_request", "bypass_constraints must be a list of strings")
        if not target_worker:
            raise ApiError(400, "invalid_request", "bypass_constraints requires a pinned job")
        unknown = [c for c in bypass_constraints if c != "working_hours"]
        if unknown:
            raise ApiError(400, "invalid_request", f"unsupported bypass constraint: {unknown[0]}")
    job_id = uuid4()
    now = utcnow()
    # #106: the job row records which principal submitted it. Internal callers
    # that bypass HTTP keep the legacy operator attribution.
    owner = principal.name if principal is not None else "operator"
    conn.execute(
        """
        INSERT INTO jobs (
            job_id, type, status, owner, target_worker, bypass_constraints,
            input_format, input_url, package_url, metadata,
            prep, convert, progress, error, retry_count, created_at, updated_at
        )
        VALUES (%s, %s, 'submitted', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0, %s, %s)
        """,
        (
            job_id,
            job_type,
            owner,
            target_worker,
            Json(bypass_constraints) if bypass_constraints is not None else None,
            input_format,
            input_url,
            package_url,
            Json(metadata),
            Json({}),
            Json({}),
            Json({}),
            None,
            now,
            now,
        ),
    )
    queue = PREP_QUEUE if job_type == "prep" else CONVERT_QUEUE
    message = {
        "job_id": str(job_id),
        "type": job_type,
        "input_format": input_format,
        "input_url": input_url,
        "output_prefix": storage_service.output_prefix(settings, job_type, job_id),
        "metadata": metadata,
        "created_at": iso(now),
    }
    if page_range is not None:
        message["page_range"] = page_range
    if target_worker:
        # #107: the pinned job rides the normal type queue; the worker reads
        # this field after its blmove and passes the job back if it is not me.
        message["target_worker"] = target_worker
    if job_type == "convert":
        message["package_url"] = package_url
        message["voice_recipe"] = metadata.get("voice_recipe") or {}
        message["performance_style"] = metadata.get("performance_style") or "neutral"
    redis_client.rpush(queue, json.dumps(message))
    return {"job_id": str(job_id), "status": "submitted", "created_at": iso(now)}


def get_job(conn: Connection, job_id) -> dict:
    row = _load_job(conn, job_id)
    return _public(row)


def list_jobs(conn: Connection, status: str | None, limit: int, offset: int, customer_id: str | None) -> dict:
    clauses = []
    args: list = []
    if status:
        clauses.append("status = %s")
        args.append(status)
    if customer_id:
        clauses.append("metadata->>'customer_id' = %s")
        args.append(customer_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    total_row = conn.execute(f"SELECT count(*) AS n FROM jobs {where}", args).fetchone()
    rows = conn.execute(
        f"SELECT * FROM jobs {where} ORDER BY created_at DESC LIMIT %s OFFSET %s",
        args + [limit, offset],
    ).fetchall()
    return {"jobs": [_public(row) for row in rows], "total": int(total_row["n"]), "limit": limit, "offset": offset}


def claim_job(conn: Connection, job_id, body: dict, node_id: str, settings: Settings) -> dict:
    """#125 P1: bind a job to its claiming worker with a durable leased claim.

    Called by a worker right after its blmove. Issues a one-time claim token
    (only its SHA-256 hash is persisted) and returns the authoritative job
    row with the lease expiry. Re-claiming overwrites the row, which is how
    a reclaimed job rejects the old claimant's token.
    """
    row = _load_job(conn, job_id)
    node_row = _load_node(conn, node_id, settings)
    if node_row["state"] != "commissioned":
        raise ApiError(409, "invalid_state", "node is not commissioned", {"state": node_row["state"]})
    worker = conn.execute(
        "SELECT * FROM workers WHERE worker_id = %s", (body.get("worker_id"),)
    ).fetchone()
    if worker is None:
        raise ApiError(404, "worker_not_found", "worker is not registered")
    if worker["node_id"] != node_id:
        raise ApiError(403, "forbidden", "worker belongs to another node")
    # Job type and queue name share the same domain ("prep"/"convert").
    queue = row["type"]
    if worker["worker_type"] != WORKER_FOR_QUEUE[queue]:
        raise ApiError(403, "forbidden", "worker type does not match this job")
    if queue not in (node_row["allowed_queues"] or []):
        raise ApiError(403, "forbidden", "queue is not allowed for this node")
    if row["status"] != "submitted":
        raise ApiError(409, "invalid_state", "job is not claimable", {"status": row["status"]})
    existing = conn.execute(
        "SELECT lease_expires_at FROM job_claims WHERE job_id = %s", (job_id,)
    ).fetchone()
    if existing is not None and existing["lease_expires_at"] > utcnow():
        raise ApiError(409, "claim_held", "job is already claimed", {"lease_expires_at": iso(existing["lease_expires_at"])})
    # #107: routing policy, enforced here rather than by duplicating queues.
    # A pinned job belongs to exactly one worker and is canary work: only a
    # prototype-mode node may claim it. A prototype node never takes an
    # ordinary job out of the production queues.
    target = row["target_worker"]
    mode = node_row["mode"] or "production"
    if target and str(worker["worker_id"]) != str(target):
        raise ApiError(403, "pin_mismatch", "job is pinned to another worker")
    if target and mode != "prototype":
        raise ApiError(403, "pin_requires_prototype", "pinned jobs require a prototype node")
    if mode == "prototype" and not target:
        raise ApiError(403, "prototype_only", "prototype nodes only claim pinned jobs")
    token = secrets.token_hex(32)
    now = utcnow()
    lease = now + timedelta(seconds=settings.claim_lease_seconds)
    attempt = int(row["retry_count"] or 0) + 1
    conn.execute(
        """
        INSERT INTO job_claims (
            job_id, node_id, worker_id, worker_type, token_hash,
            attempt, lease_expires_at, claimed_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (job_id) DO UPDATE SET
            node_id = EXCLUDED.node_id,
            worker_id = EXCLUDED.worker_id,
            worker_type = EXCLUDED.worker_type,
            token_hash = EXCLUDED.token_hash,
            attempt = EXCLUDED.attempt,
            lease_expires_at = EXCLUDED.lease_expires_at,
            claimed_at = EXCLUDED.claimed_at,
            renewed_at = NULL
        """,
        (
            job_id,
            node_id,
            worker["worker_id"],
            worker["worker_type"],
            hash_key(token),
            attempt,
            lease,
            now,
        ),
    )
    return {
        "job": _public(row),
        "claim_token": token,
        "attempt": attempt,
        "lease_expires_at": iso(lease),
    }


def report_progress(conn: Connection, job_id, body: dict, principal: Principal) -> dict:
    _require_claim(conn, job_id, body, principal)
    row = _load_job(conn, job_id)
    if row["status"] not in ("in_progress", "converting"):
        raise ApiError(409, "invalid_state", "job is not in progress", {"status": row["status"]})
    now = utcnow()
    # Never persist the claim token into the job row.
    progress_data = {k: v for k, v in body.items() if k != "claim_token"}
    conn.execute(
        "UPDATE jobs SET progress = %s, updated_at = %s WHERE job_id = %s",
        (Json(progress_data), now, job_id),
    )
    return {"status": "ok"}


def mark_in_progress(conn: Connection, job_id, body: dict, principal: Principal) -> dict:
    claim = _require_claim(conn, job_id, body, principal)
    worker_id = str(claim["worker_id"]) if claim is not None else (body.get("worker_id") or "operator")
    if claim is not None and body.get("worker_id") and str(body["worker_id"]) != worker_id:
        raise ApiError(403, "forbidden", "worker_id does not match the claim")
    stage = body.get("stage") or "prep"
    row = _load_job(conn, job_id)
    # Prep jobs: submitted → in_progress. Convert jobs (separate type): submitted → converting.
    if row["type"] == "convert" or stage == "convert":
        if row["type"] == "convert":
            if row["status"] != "submitted":
                raise ApiError(409, "invalid_state", "job is not submitted", {"status": row["status"]})
        else:
            if row["status"] != "prep_complete":
                raise ApiError(409, "invalid_state", "job is not prep_complete", {"status": row["status"]})
        new_status = "converting"
        phase = "convert"
    else:
        if row["status"] != "submitted":
            raise ApiError(409, "invalid_state", "job is not submitted", {"status": row["status"]})
        new_status = "in_progress"
        phase = "prep"
    now = utcnow()
    phase_data = row[phase] or {}
    phase_data["worker_id"] = worker_id
    phase_data["started_at"] = iso(now)
    conn.execute(
        f"UPDATE jobs SET status = %s, {phase} = %s, updated_at = %s WHERE job_id = %s",
        (new_status, Json(phase_data), now, job_id),
    )
    return {"status": "ok"}


def _require_claim(conn: Connection, job_id, body: dict, principal: Principal) -> dict | None:
    """#125 P2: node principals must hold a valid, unexpired claim on the job.

    Returns the claim row, or None for the explicit operator recovery
    override (issue item 8). Replaces the old optional Redis-token check,
    which silently skipped verification when the token or claim was
    missing — the gap a compromised node used to act across the fleet.
    """
    if principal.key_class == "operator":
        return None
    token = body.get("claim_token")
    if not token:
        raise ApiError(409, "claim_required", "claim_token is required for this job")
    claim = conn.execute(
        "SELECT * FROM job_claims WHERE job_id = %s", (job_id,)
    ).fetchone()
    if claim is None:
        raise ApiError(409, "claim_required", "job has no active claim")
    if not keys_equal(claim["token_hash"], hash_key(token)):
        raise ApiError(409, "stale_claim", "claim token does not match the current claim")
    if claim["lease_expires_at"] <= utcnow():
        raise ApiError(409, "stale_claim", "claim lease has expired")
    if claim["node_id"] != principal.node_id:
        raise ApiError(403, "forbidden", "claim belongs to another node")
    return claim


def _prune_checkpoints(settings: Settings | None, job_type: str, job_id) -> None:
    """#196: a completed job's chapter checkpoints are resume state, never
    payload.

    Best effort by design: the completion is already recorded in Postgres by
    the time this runs, and a cleanup failure must not fail the completion or
    the job. Only convert jobs write s3:// checkpoints (under audio/{job_id}/
    checkpoint/); prep's OCR page checkpoints stay in the job's local prefix
    dir and the prep worker prunes them itself.
    """
    if settings is None or job_type != "convert":
        return
    if not storage_service.s3_configured(settings):
        return
    prefix = f"s3://{settings.s3_bucket}/audio/{job_id}/checkpoint/"
    try:
        removed = storage_service.delete_prefix(settings, prefix)
    except Exception as exc:  # noqa: BLE001 - cleanup is best effort
        logger.warning("Checkpoint prune failed for %s (%s): %s", job_id, prefix, exc)
        return
    if removed:
        logger.info("Pruned %d checkpoint object(s) for %s", removed, job_id)


def complete_job(
    conn: Connection,
    job_id,
    body: dict,
    principal: Principal,
    settings: Settings | None = None,
) -> dict:
    claim = _require_claim(conn, job_id, body, principal)
    worker_id = str(claim["worker_id"]) if claim is not None else "operator"
    row = _load_job(conn, job_id)
    now = utcnow()
    # Branch on job type so a fresh convert job (status submitted) can finish
    # without a fake prep_complete transition.
    if row["type"] == "convert":
        if row["status"] not in ("submitted", "converting"):
            raise ApiError(409, "invalid_state", "job is not in progress", {"status": row["status"]})
        new_status = "complete"
        phase_data = row["convert"] or {}
        phase_data["worker_id"] = worker_id
        phase_data["completed_at"] = iso(now)
        if body.get("voice_recipe") is not None:
            phase_data["voice_recipe"] = body["voice_recipe"]
        if body.get("performance_style") is not None:
            phase_data["performance_style"] = body["performance_style"]
        output_url = body.get("output_url")
        if claim is not None and not _artifact_within_job_prefix(output_url, "audio", job_id):
            raise ApiError(400, "artifact_path_outside_prefix", "output_url is outside the job's audio prefix")
        conn.execute(
            "UPDATE jobs SET status = %s, output_url = %s, convert = %s, updated_at = %s WHERE job_id = %s",
            (new_status, output_url, Json(phase_data), now, job_id),
        )
        # #196: the job succeeded, so its chapter checkpoints are spent. The
        # local copy is pruned by the worker; the s3:// copy is pruned here.
        _prune_checkpoints(settings, "convert", job_id)
    elif row["status"] in ("submitted", "in_progress"):
        new_status = "prep_complete"
        phase_data = row["prep"] or {}
        phase_data["worker_id"] = worker_id
        phase_data["completed_at"] = iso(now)
        if body.get("total_pages") is not None:
            phase_data["total_pages"] = body["total_pages"]
        if body.get("kept_pages") is not None:
            phase_data["kept_pages"] = body["kept_pages"]
        if body.get("skipped_pages") is not None:
            phase_data["skipped_pages"] = body["skipped_pages"]
        package_url = body.get("package_url")
        if claim is not None and not _artifact_within_job_prefix(package_url, "packages", job_id):
            raise ApiError(400, "artifact_path_outside_prefix", "package_url is outside the job's package prefix")
        # A report is not a pass. The package has to satisfy the contract
        # before the job can leave in-progress. #218 shipped because this
        # assignment trusted the worker.
        from coordinator.services.admission import validate_reported_package

        validate_reported_package(package_url, settings, str(job_id))
        conn.execute(
            "UPDATE jobs SET status = %s, package_url = %s, prep = %s, updated_at = %s WHERE job_id = %s",
            (new_status, package_url, Json(phase_data), now, job_id),
        )
    else:
        raise ApiError(409, "invalid_state", "job is not in progress", {"status": row["status"]})
    return {"job_id": str(job_id), "status": new_status}



def clear_claim_artifacts(conn, redis_client, job_id) -> None:
    """Clear the three in-flight artifacts a worker leaves behind (#145).

    A worker that fails a job normally leaves its entry in a processing queue,
    its timestamp in the Redis claim hash, and its durable claim row. Those
    are the same three artifacts the reaper reads to decide what to reclaim,
    so an explicit fail must remove them or the reaper requeues the job a
    second time and burns another retry. Shared with the reaper's claim
    rotation so both paths clean up identically.
    """
    job_key = str(job_id)
    for processing in (PREP_PROCESSING, CONVERT_PROCESSING):
        for raw in redis_client.lrange(processing, 0, -1):
            try:
                entry = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if str(entry.get("job_id")) == job_key:
                redis_client.lrem(processing, 1, raw)
    redis_client.hdel(CLAIMS_HASH, job_key)
    if conn is not None:
        conn.execute("DELETE FROM job_claims WHERE job_id = %s", (job_id,))


def fail_job(
    conn: Connection,
    job_id,
    body: dict,
    principal: Principal,
    redis_client: redis.Redis,
    settings: Settings,
) -> dict:
    claim = _require_claim(conn, job_id, body, principal)
    worker_id = str(claim["worker_id"]) if claim is not None else "operator"
    row = _load_job(conn, job_id)
    now = utcnow()
    error = body.get("error") or "unknown error"
    retry_count = row["retry_count"] + 1
    max_retries = int(settings.raw.get("job", {}).get("max_retries") or 3)
    metadata = row["metadata"] or {}
    is_convert = row["type"] == "convert" or row["status"] == "converting"
    if is_convert:
        if row["status"] not in ("submitted", "converting"):
            raise ApiError(409, "invalid_state", "job is not in progress", {"status": row["status"]})
        if retry_count >= max_retries:
            new_status = "convert_failed"
            redis_client.rpush(FAILED_QUEUE, json.dumps({"job_id": str(job_id), "error": error, "retry_count": retry_count}))
        else:
            new_status = "submitted"
            package_url = row["package_url"] or row["input_url"]
            message = {
                "job_id": str(job_id),
                "type": "convert",
                "input_url": row["input_url"],
                "package_url": package_url,
                "output_prefix": storage_service.output_prefix(settings, "convert", job_id),
                "voice_recipe": (row["convert"] or {}).get("voice_recipe") or metadata.get("voice_recipe") or {},
                "performance_style": (row["convert"] or {}).get("performance_style")
                or metadata.get("performance_style")
                or "neutral",
                "metadata": metadata,
                "created_at": iso(row["created_at"]),
            }
            redis_client.rpush(CONVERT_QUEUE, json.dumps(message))
        phase = "convert"
    elif row["status"] in ("submitted", "in_progress"):
        if retry_count >= max_retries:
            new_status = "failed"
            redis_client.rpush(FAILED_QUEUE, json.dumps({"job_id": str(job_id), "error": error, "retry_count": retry_count}))
        else:
            new_status = "submitted"
            message = {
                "job_id": str(job_id),
                "type": "prep",
                "input_format": row["input_format"],
                "input_url": row["input_url"],
                "output_prefix": storage_service.output_prefix(settings, "prep", job_id),
                "metadata": metadata,
                "created_at": iso(row["created_at"]),
            }
            if metadata.get("page_range"):
                message["page_range"] = metadata["page_range"]
            redis_client.rpush(PREP_QUEUE, json.dumps(message))
        phase = "prep"
    else:
        raise ApiError(409, "invalid_state", "job is not in progress", {"status": row["status"]})
    phase_data = row[phase] or {}
    phase_data["worker_id"] = worker_id
    if phase == "prep":
        conn.execute(
            "UPDATE jobs SET status = %s, error = %s, retry_count = %s, prep = %s, updated_at = %s WHERE job_id = %s",
            (new_status, error, retry_count, Json(phase_data), now, job_id),
        )
    else:
        conn.execute(
            "UPDATE jobs SET status = %s, error = %s, retry_count = %s, convert = %s, updated_at = %s WHERE job_id = %s",
            (new_status, error, retry_count, Json(phase_data), now, job_id),
        )
    # #145: the requeue above is the only one. Drop the worker's processing
    # entry, Redis claim hash and durable claim row so the reaper cannot see
    # this job as a stale claim and requeue it again (burning a second retry).
    clear_claim_artifacts(conn, redis_client, job_id)
    return {"job_id": str(job_id), "status": new_status, "retry_count": retry_count}



def cancel_job(conn: Connection, job_id, redis_client: redis.Redis | None = None) -> dict:
    row = _load_job(conn, job_id)
    if row["status"] in ("failed", "convert_failed", "complete", "cancelled"):
        raise ApiError(409, "invalid_state", "job cannot be cancelled", {"status": row["status"]})
    now = utcnow()
    conn.execute("UPDATE jobs SET status = 'cancelled', updated_at = %s WHERE job_id = %s", (now, job_id))
    # Set cancel flag so any worker processing this job stops promptly
    if redis_client is not None:
        redis_client.set(f"job:cancel:{job_id}", "1", ex=3600)
    return {"job_id": str(job_id), "status": "cancelled"}


def queue_depths(redis_client: redis.Redis) -> dict:
    return {
        "prep": redis_client.llen(PREP_QUEUE),
        "convert": redis_client.llen(CONVERT_QUEUE),
        "prep_processing": redis_client.llen(PREP_PROCESSING),
        "convert_processing": redis_client.llen(CONVERT_PROCESSING),
        "failed": redis_client.llen(FAILED_QUEUE),
    }


def pinned_pending_counts(conn: Connection, node_id: str) -> dict:
    """#107: submitted pinned jobs with a working_hours bypass for this node.

    A pin names a worker, not a node, so resolve it through the workers table.
    The supervisor uses these counts to spawn a container for a canary job even
    when the node's working window is closed (and, in prototype mode, only for
    such jobs). The bypass is not enforced anywhere else yet.
    """
    rows = conn.execute(
        """
        SELECT j.type AS queue, count(*) AS n
        FROM jobs j
        JOIN workers w ON w.worker_id::text = j.target_worker
        WHERE j.status = 'submitted'
          AND w.node_id = %s
          AND j.bypass_constraints ? 'working_hours'
        GROUP BY j.type
        """,
        (node_id,),
    ).fetchall()
    counts = {"prep": 0, "convert": 0}
    for row in rows:
        counts[row["queue"]] = int(row["n"])
    return counts
