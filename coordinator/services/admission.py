"""Package admission gate for convert jobs (#126, deliverable 5).

Admission runs at submit time, before the convert job row is inserted and
before anything is queued: a convert job may only reference a completed prep
job whose package passes the package contract (manifest version, quality
profile, artifact completeness, checksum integrity, semantic cross-references).

Validation is transport-agnostic (#124 storage): it operates on the local
artifact directory the prep job's package_url resolves to. No transport is
built here — if the package is not accessible on this host, admission fails
and the job is rejected before enqueue.
"""

from __future__ import annotations

from psycopg import Connection

from coordinator.errors import ApiError
from package_contract import validate_package_dir

from .jobs import _artifact_dir

# Violation code -> HTTP status for the API error envelope. Anything unknown
# maps to 422 (the package exists but does not satisfy the contract).
_VIOLATION_STATUS = {
    "package_not_found": 404,
    "package_stale": 409,
    "package_incomplete": 422,
    "package_corrupt": 422,
    "package_version_unsupported": 422,
    "package_invalid": 422,
}


def admit_package(conn: Connection, prep_job_id: str) -> str:
    """Validate that prep job ``prep_job_id`` produced an admissible package.

    Returns the prep job's package_url for the convert queue message. Raises
    ApiError (404/409/422) on any admission failure — the caller must not
    insert or queue anything when this raises.
    """
    rows = conn.execute(
        "SELECT job_id, status, package_url, output_url "
        "FROM jobs WHERE job_id = %s AND type = 'prep'",
        (prep_job_id,),
    ).fetchall()
    if not rows:
        raise ApiError(404, "package_not_found", f"no prep job {prep_job_id}")
    row = rows[0]
    if row["status"] != "prep_complete":
        raise ApiError(
            409,
            "package_stale",
            f"prep job {prep_job_id} is {row['status']}, not prep_complete",
        )
    package_url = row["package_url"]
    if not package_url:
        raise ApiError(
            422, "package_incomplete", f"prep job {prep_job_id} has no package_url"
        )
    pkg_dir = _artifact_dir(row)
    if pkg_dir is None:
        raise ApiError(
            422,
            "package_incomplete",
            f"package_url {package_url} is not an accessible local path",
        )
    violations = validate_package_dir(pkg_dir)
    if violations:
        code = violations[0].code
        raise ApiError(
            _VIOLATION_STATUS.get(code, 422),
            code,
            f"package for prep job {prep_job_id} failed admission validation",
            {"violations": [{"code": v.code, "message": v.message} for v in violations]},
        )
    return package_url