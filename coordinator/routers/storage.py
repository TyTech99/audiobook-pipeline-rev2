"""#124 P2: coordinator-issued presigned S3/MinIO URLs.

Node-only, claim-bound endpoint. The coordinator holds the runtime service
credential in env and mints short-lived, per-object presigned URLs scoped to
the job's assigned prefixes. The coordinator never proxies blob traffic.
"""

from fastapi import APIRouter, Depends, Request
from psycopg import Connection

from coordinator.auth import Principal, get_conn, get_principal
from coordinator.errors import ApiError
from coordinator.routers.schemas import PresignIn
from coordinator.services import jobs as job_service
from coordinator.services import storage as storage_service

router = APIRouter()


def _node_principal(principal: Principal = Depends(get_principal)) -> Principal:
    if principal.key_class != "node" or not principal.node_id:
        raise ApiError(401, "unauthorized", "node key required")
    return principal


@router.post("/{job_id}/presign")
def presign_job_objects(
    job_id: str,
    body: PresignIn,
    request: Request,
    principal: Principal = Depends(_node_principal),
    conn: Connection = Depends(get_conn),
):
    job_service._require_claim(conn, job_id, body.model_dump(), principal)
    row = job_service._load_job(conn, job_id)
    return storage_service.presign_objects(
        request.app.state.settings,
        job_id,
        row["type"],
        body.objects,
        input_url=row["input_url"],
    )
