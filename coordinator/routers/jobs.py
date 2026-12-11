from uuid import UUID

import json
import os
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request, Response
from jsonschema import Draft7Validator
from psycopg import Connection

from coordinator.auth import (
    ARTIFACTS_READ,
    JOBS_READ,
    JOBS_WRITE,
    PIN_JOBS,
    Principal,
    get_conn,
    get_principal,
    require_operator,
    require_scope,
)
from coordinator.errors import ApiError
from coordinator.routers.schemas import JobClaimIn, JobCompleteIn, JobProgressIn, JobStartIn, JobSubmitIn
from coordinator.services import jobs as job_service

router = APIRouter()

_JOB_SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "schemas" / "job.json").read_text())
_JOB_VALIDATOR = Draft7Validator(_JOB_SCHEMA)


async def validate_job_schema(request: Request):
    """#100: validate the raw submit body against schemas/job.json (Draft7)
    before Pydantic parses it. Raises ApiError(400) on failure."""
    raw = await request.body()
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        raise ApiError(400, "invalid_request", "Malformed request body")
    errors = sorted(_JOB_VALIDATOR.iter_errors(body), key=lambda e: list(e.absolute_path))
    if errors:
        first = errors[0]
        raise ApiError(400, "invalid_request", f"schema validation failed: {first.message}")


def _node_principal(principal: Principal = Depends(get_principal)) -> Principal:
    if principal.key_class != "node" or not principal.node_id:
        raise ApiError(401, "unauthorized", "node key required")
    return principal


@router.post("")
def submit_job(
    body: JobSubmitIn,
    request: Request,
    _schema: None = Depends(validate_job_schema),
    principal: Principal = Depends(require_scope(JOBS_WRITE)),
    conn: Connection = Depends(get_conn),
):
    # #107: reject at request validation, before dispatch. require_scope keeps
    # its pre-existing 401 for a key that lacks an ordinary scope; pin fields
    # have their own operator-only gate and answer 403.
    if (body.target_worker is not None or body.bypass_constraints is not None) and PIN_JOBS not in principal.scopes:
        raise ApiError(403, "forbidden", "jobs:pin scope required to pin a job or bypass constraints")
    payload = job_service.submit_job(
        conn, body.model_dump(), request.app.state.settings, request.app.state.redis, principal
    )
    return Response(
        content=__import__("json").dumps(payload),
        media_type="application/json",
        status_code=201,
    )


@router.get("")
def list_jobs(
    request: Request,
    status: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    customer_id: str | None = None,
    _: Principal = Depends(require_scope(JOBS_READ)),
    conn: Connection = Depends(get_conn),
):
    return job_service.list_jobs(conn, status, limit, offset, customer_id)


@router.get("/{job_id}")
def get_job(
    job_id: UUID,
    _: Principal = Depends(require_scope(JOBS_READ)),
    conn: Connection = Depends(get_conn),
):
    # #125 item 5: broad node job reads removed — the claim endpoint returns
    # the authoritative job row to the claiming node.
    return job_service.get_job(conn, job_id)


@router.post("/{job_id}/claim")
def claim_job(
    job_id: UUID,
    body: JobClaimIn,
    request: Request,
    principal: Principal = Depends(_node_principal),
    conn: Connection = Depends(get_conn),
):
    """#125: bind the job to the claiming worker; returns the authoritative job row."""
    node_id = principal.node_id
    if not node_id:
        raise ApiError(401, "unauthorized", "node key required")
    return job_service.claim_job(
        conn, job_id, body.model_dump(), node_id, request.app.state.settings
    )


@router.post("/{job_id}/progress")
def report_progress(
    job_id: UUID,
    body: JobProgressIn,
    principal: Principal = Depends(_node_principal),
    conn: Connection = Depends(get_conn),
):
    return job_service.report_progress(conn, job_id, body.model_dump(), principal)


@router.post("/{job_id}/start")
def start_job(
    job_id: UUID,
    body: JobStartIn,
    principal: Principal = Depends(_node_principal),
    conn: Connection = Depends(get_conn),
):
    return job_service.mark_in_progress(conn, job_id, body.model_dump(), principal)


def _any_principal(principal: Principal = Depends(get_principal)) -> Principal:
    return principal


@router.post("/{job_id}/complete")
def complete_job(
    job_id: UUID,
    body: JobCompleteIn,
    request: Request,
    principal: Principal = Depends(_any_principal),
    conn: Connection = Depends(get_conn),
):
    return job_service.complete_job(
        conn, job_id, body.model_dump(), principal, request.app.state.settings
    )


@router.post("/{job_id}/fail")
def fail_job(
    job_id: UUID,
    body: JobCompleteIn,
    request: Request,
    principal: Principal = Depends(_any_principal),
    conn: Connection = Depends(get_conn),
):
    return job_service.fail_job(
        conn, job_id, body.model_dump(), principal, request.app.state.redis, request.app.state.settings
    )


@router.post("/{job_id}/cancel")
def cancel_job(
    job_id: UUID,
    request: Request,
    _: Principal = Depends(require_operator),
    conn: Connection = Depends(get_conn),
):
    return job_service.cancel_job(conn, job_id, request.app.state.redis)


@router.get("/{job_id}/artifacts")
def list_job_artifacts(
    job_id: UUID,
    request: Request,
    principal: Principal = Depends(require_scope(ARTIFACTS_READ)),
    conn: Connection = Depends(get_conn),
):
    """List a job's downloadable artifacts (#57, #124 P4)."""
    return job_service.list_artifacts(
        conn, job_id, principal, request.app.state.settings
    )


@router.get("/{job_id}/artifacts/{filename:path}")
def download_job_artifact(
    job_id: UUID,
    filename: str,
    request: Request,
    principal: Principal = Depends(require_scope(ARTIFACTS_READ)),
    conn: Connection = Depends(get_conn),
):
    """Download one artifact as an attachment (#57, #124 P4)."""
    from fastapi.responses import FileResponse, RedirectResponse

    source, media_type, remote = job_service.get_artifact(
        conn, job_id, filename, principal, request.app.state.settings
    )
    if remote:
        return RedirectResponse(source, status_code=307)
    return FileResponse(source, media_type=media_type, filename=os.path.basename(filename))
