"""#106: the canonical, authenticated source-upload path.

PUT /api/v1/uploads stores one source and returns the input_url the caller
passes to POST /jobs. It replaces the old operator-only POST /jobs/upload
stopgap: same input pathway for dev agents and production, hardened once with
owner attribution, a size cap and a source-format allowlist. Rate limits stay
out of this dev/test MVP slice.

#213 (INPUT seam): with S3 configured the source streams to the bucket and
the response carries an s3:// pointer — the prep worker fetches it with a
coordinator-presigned GET (#124) instead of reading the coordinator's disk,
which a worker on another host cannot do. Without S3 the local file:// path
is unchanged (the agreed dev/test fallback).
"""

from uuid import uuid4

from fastapi import APIRouter, Depends, File, Request, UploadFile
from psycopg import Connection

from coordinator.auth import JOBS_WRITE, Principal, get_conn, require_scope
from coordinator.errors import ApiError
from coordinator.services import storage

router = APIRouter()


@router.put("")
async def upload_source(
    request: Request,
    file: UploadFile = File(...),
    principal: Principal = Depends(require_scope(JOBS_WRITE)),
    conn: Connection = Depends(get_conn),
):
    settings = request.app.state.settings
    max_bytes = int(settings.max_upload_bytes)
    allowed = settings.upload_allowed_formats

    # Cheap rejection before the body is parsed. The copy itself is capped too
    # in storage.save_upload, so a chunked request cannot bypass this header.
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_bytes = int(declared)
        except ValueError:
            raise ApiError(400, "invalid_request", "invalid Content-Length header")
        if declared_bytes > max_bytes:
            raise ApiError(413, "upload_too_large", f"upload exceeds {max_bytes} bytes")

    upload_id = uuid4()
    filename = storage.safe_upload_name(file.filename)
    if storage.s3_configured(settings):
        # #213: stream to the bucket; no host-local copy is staged.
        size = storage.save_upload_s3(settings, upload_id, filename, file.file, max_bytes, allowed)
        input_url = f"s3://{settings.s3_bucket}/{storage.upload_key(upload_id, filename)}"
    else:
        path, size = storage.save_upload(upload_id, filename, file.file, max_bytes, allowed)
        input_url = f"file://{path}"
    conn.execute(
        """INSERT INTO uploads (id, owner, filename, size_bytes, created_at)
           VALUES (%s, %s, %s, %s, now())""",
        (upload_id, principal.name, filename, size),
    )
    return {
        "id": str(upload_id),
        "filename": filename,
        "size_bytes": size,
        "input_url": input_url,
    }
