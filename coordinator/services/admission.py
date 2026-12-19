"""Package admission gate for convert jobs (#126, deliverable 5).

Admission runs at submit time, before the convert job row is inserted and
before anything is queued: a convert job may only reference a completed prep
job whose package passes the package contract (manifest version, quality
profile, artifact completeness, checksum integrity, semantic cross-references).

Validation stays transport-agnostic (#124 storage): it was written against a
local directory, so an `s3://` package is first materialised into a temporary
directory with the coordinator's service credential, then validated unchanged.
Without that, a prep job publishing to the bucket (#124 P3) could complete and
still be refused at convert submission.
"""

from __future__ import annotations

import tempfile

from psycopg import Connection

from coordinator.errors import ApiError
from package_contract import validate_package_dir

from . import storage as storage_service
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


def admit_package(conn: Connection, prep_job_id: str, settings=None) -> str:
    """Validate that prep job ``prep_job_id`` produced an admissible package.

    Returns the prep job's package_url for the convert queue message. Raises
    ApiError (404/409/422) on any admission failure — the caller must not
    insert or queue anything when this raises.

    ``settings`` is the coordinator's storage configuration. It is required
    only for an `s3://` package_url, which is materialised for validation.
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
    if package_url.startswith("s3://"):
        if settings is None or not storage_service.s3_configured(settings):
            raise ApiError(
                422,
                "package_incomplete",
                f"package_url {package_url} requires object storage, which is not configured",
            )
        # Containment (#125): a prep package is published under packages/.
        # Completion already enforced it; re-check before reading the bucket.
        if not package_url.startswith(f"s3://{settings.s3_bucket}/packages/"):
            raise ApiError(
                422,
                "package_incomplete",
                f"package_url {package_url} is not under the configured bucket's packages/ tree",
            )
        with tempfile.TemporaryDirectory(prefix="admission-") as scratch:
            pkg_dir = storage_service.download_prefix(settings, package_url, scratch)
            _validate(pkg_dir, prep_job_id)
        return package_url
    pkg_dir = _artifact_dir(row)
    if pkg_dir is None:
        raise ApiError(
            422,
            "package_incomplete",
            f"package_url {package_url} is not an accessible local path",
        )
    _validate(pkg_dir, prep_job_id)
    return package_url


def validate_reported_package(package_url: str | None, settings=None, job_id: str = "reported") -> None:
    """Reject a prep completion whose package fails the contract.

    Runs before the job is marked prep_complete. A worker report is not
    evidence. The same validator convert admission uses must pass on the
    package the report points at, or the status does not change.
    """
    if not package_url:
        raise ApiError(422, "package_incomplete", "prep completion has no package_url")
    if package_url.startswith("s3://"):
        if settings is None or not storage_service.s3_configured(settings):
            raise ApiError(
                422,
                "package_incomplete",
                f"package_url {package_url} requires object storage, which is not configured",
            )
        if settings is not None and not package_url.startswith(f"s3://{settings.s3_bucket}/packages/"):
            raise ApiError(
                422,
                "package_incomplete",
                f"package_url {package_url} is not under the configured bucket's packages/ tree",
            )
        with tempfile.TemporaryDirectory(prefix="prep-complete-") as scratch:
            pkg_dir = storage_service.download_prefix(settings, package_url, scratch)
            _validate(pkg_dir, job_id)
        return
    pkg_dir = _artifact_dir({"package_url": package_url, "output_url": None})
    if pkg_dir is None:
        raise ApiError(
            422,
            "package_incomplete",
            f"package_url {package_url} is not an accessible local path",
        )
    _validate(pkg_dir, job_id)


def _validate(pkg_dir: str, prep_job_id: str) -> None:
    """Run the package contract over a materialised package directory."""
    violations = validate_package_dir(pkg_dir)
    if violations:
        code = violations[0].code
        raise ApiError(
            _VIOLATION_STATUS.get(code, 422),
            code,
            f"package for prep job {prep_job_id} failed admission validation",
            {"violations": [{"code": v.code, "message": v.message} for v in violations]},
        )