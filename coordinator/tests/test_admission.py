"""Package-admission gate tests for convert job submission (#126, deliverable 7).

Matrix: valid, incomplete, stale, corrupt, wrong-version, unauthorized.
Every rejection must happen BEFORE the job is queued — nothing reaches the
convert queue, let alone a recipe container.
"""

import json
import uuid

import pytest

pytestmark = pytest.mark.usefixtures("clean_db")

from coordinator.services.jobs import CONVERT_QUEUE

OP = {"Authorization": "Bearer " + "operator-secret"}

from package_contract import MANIFEST_VERSION, build_manifest


def _script():
    return {
        "book_id": "b1",
        "job_id": "j1",
        "title": "Test Book",
        "author": "Test Author",
        "source_format": "pdf",
        "source_file": "test.pdf",
        "language": "en",
        "chapters": [
            {
                "chapter": 1,
                "title": "Chapter One",
                "section": "ch1",
                "source_ref": "pages 1-1",
                "segments": [
                    {
                        "id": "seg-001",
                        "text": "This is the body text.",
                        "source_ref": "page 1",
                        "content_type": "body_text",
                    }
                ],
            }
        ],
        "metadata": {"total_segments": 1, "total_chapters": 1, "estimated_word_count": 5},
    }


def _ledger(total_pages=1):
    entries = [
        {"page": i + 1, "action": "kept", "reason": "body text", "section": "ch1"}
        for i in range(total_pages)
    ]
    return {
        "source_format": "pdf",
        "source_file": "test.pdf",
        "total_pages": total_pages,
        "pages": entries,
        "structure": [{"section": "ch1", "pages": list(range(1, total_pages + 1))}],
        "created_at": "2026-12-06T00:00:00Z",
        "summary": {
            "total": total_pages,
            "kept": total_pages,
            "skipped": 0,
            "skipped_breakdown": {},
        },
    }


def write_package(pkg_dir, *, version=MANIFEST_VERSION, missing=(), tamper=None):
    """Write a valid high-profile package; the knobs create the failure modes."""
    files = {
        "book.epub": b"PK\x03\x04 fake-epub",
        "script.json": json.dumps(_script()),
        "page-ledger.json": json.dumps(_ledger()),
        "cover.jpg": b"\xff\xd8\xff\xe0 fake-jpeg",
        "metadata.json": json.dumps({"title": "Test", "author": "Test"}),
        "llm-analysis.json": json.dumps({"summary": "ok"}),
    }
    manifest = build_manifest("prep-1", files, quality_profile="high")
    manifest["version"] = version
    files["manifest.json"] = json.dumps(manifest)
    if tamper:
        files[tamper] = b"tampered content"  # breaks the recorded checksum
    pkg_dir.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        if name in missing:
            continue
        if isinstance(content, str):
            content = content.encode()
        (pkg_dir / name).write_bytes(content)
    return pkg_dir


def insert_prep_job(sql, job_id, package_url, status="prep_complete"):
    sql(
        """
        INSERT INTO jobs (
            job_id, type, status, input_format, input_url, package_url, metadata,
            prep, convert, progress, error, retry_count, created_at, updated_at
        ) VALUES (
            %s, 'prep', %s, 'pdf', 'file:///input/x.pdf', %s, '{}'::jsonb,
            '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, NULL, 0, now(), now()
        )
        """,
        (job_id, status, package_url),
    )


def submit_convert(app, prep_job_id, headers=OP, **extra):
    return app.post(
        "/api/v1/jobs",
        headers=headers,
        json={"type": "convert", "prep_job_id": prep_job_id, "metadata": {}, **extra},
    )


def test_convert_admitted_with_valid_package(app, sql, tmp_path):
    prep_id = str(uuid.uuid4())
    pkg = write_package(tmp_path / "package")
    insert_prep_job(sql, prep_id, f"file://{pkg}/")
    response = submit_convert(app, prep_id)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "submitted"
    rows = sql("SELECT package_url FROM jobs WHERE job_id = %s", (body["job_id"],))
    assert rows[0]["package_url"] == f"file://{pkg}/"
    assert app.app.state.redis.llen(CONVERT_QUEUE) == 1


def test_convert_without_prep_job_id_rejected(app, sql):
    response = app.post(
        "/api/v1/jobs", headers=OP, json={"type": "convert", "metadata": {}}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    assert app.app.state.redis.llen(CONVERT_QUEUE) == 0


def test_admit_rejects_incomplete_package(app, sql, tmp_path):
    prep_id = str(uuid.uuid4())
    pkg = write_package(tmp_path / "package", missing=("llm-analysis.json",))
    insert_prep_job(sql, prep_id, f"file://{pkg}/")
    response = submit_convert(app, prep_id)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "package_incomplete"
    assert app.app.state.redis.llen(CONVERT_QUEUE) == 0


def test_admit_rejects_arbitrary_epub(app, sql, tmp_path):
    prep_id = str(uuid.uuid4())
    pkg = tmp_path / "package"
    pkg.mkdir()
    (pkg / "book.epub").write_bytes(b"PK\x03\x04 arbitrary-epub")  # no manifest at all
    insert_prep_job(sql, prep_id, f"file://{pkg}/")
    response = submit_convert(app, prep_id)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "package_incomplete"
    assert app.app.state.redis.llen(CONVERT_QUEUE) == 0


def test_admit_rejects_stale_prep_job(app, sql, tmp_path):
    prep_id = str(uuid.uuid4())
    pkg = write_package(tmp_path / "package")
    insert_prep_job(sql, prep_id, f"file://{pkg}/", status="running")
    response = submit_convert(app, prep_id)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "package_stale"
    assert app.app.state.redis.llen(CONVERT_QUEUE) == 0


def test_admit_rejects_unknown_prep_job(app, sql):
    response = submit_convert(app, str(uuid.uuid4()))
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "package_not_found"
    assert app.app.state.redis.llen(CONVERT_QUEUE) == 0


def test_admit_rejects_corrupt_package(app, sql, tmp_path):
    prep_id = str(uuid.uuid4())
    pkg = write_package(tmp_path / "package", tamper="book.epub")
    insert_prep_job(sql, prep_id, f"file://{pkg}/")
    response = submit_convert(app, prep_id)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "package_corrupt"
    assert app.app.state.redis.llen(CONVERT_QUEUE) == 0


def test_admit_rejects_wrong_version(app, sql, tmp_path):
    prep_id = str(uuid.uuid4())
    pkg = write_package(tmp_path / "package", version="0.9")
    insert_prep_job(sql, prep_id, f"file://{pkg}/")
    response = submit_convert(app, prep_id)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "package_version_unsupported"
    assert app.app.state.redis.llen(CONVERT_QUEUE) == 0


def test_admit_unauthorized_request_rejected(app, sql, tmp_path):
    prep_id = str(uuid.uuid4())
    pkg = write_package(tmp_path / "package")
    insert_prep_job(sql, prep_id, f"file://{pkg}/")
    response = submit_convert(app, prep_id, headers={})
    assert response.status_code == 401
    assert app.app.state.redis.llen(CONVERT_QUEUE) == 0