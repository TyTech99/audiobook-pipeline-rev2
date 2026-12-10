"""Artifact endpoints are owner-scoped for agent keys; operators may read any job."""

from uuid import uuid4

import pytest

from coordinator.auth import hash_key

pytestmark = pytest.mark.usefixtures("clean_db")

OP = {"Authorization": "Bearer operator-secret"}
AGENT = {"Authorization": "Bearer agent-secret"}


@pytest.fixture
def agent_key(app, monkeypatch):
    monkeypatch.setattr(app.app.state, "agent_hashes", [hash_key("agent-secret")], raising=False)
    return AGENT


def _job_with_artifact(sql, tmp_path, owner: str) -> tuple[str, bytes]:
    package = tmp_path / f"pkg-{owner}"
    package.mkdir()
    payload = f"DATA-{owner}".encode()
    (package / "book.epub").write_bytes(payload)
    job_id = str(uuid4())
    sql(
        """
        INSERT INTO jobs (
            job_id, type, status, owner, input_format, input_url, package_url,
            metadata, prep, convert, progress, error, retry_count, created_at, updated_at
        ) VALUES (
            %s, 'prep', 'prep_complete', %s, 'pdf', 'file:///input/x.pdf', %s,
            '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, NULL, 0, now(), now()
        )
        """,
        (job_id, owner, f"file://{package}/"),
    )
    return job_id, payload


def _list(app, job_id, headers):
    return app.get(f"/api/v1/jobs/{job_id}/artifacts", headers=headers)


def _download(app, job_id, headers):
    return app.get(f"/api/v1/jobs/{job_id}/artifacts/book.epub", headers=headers)


def test_non_owner_agent_cannot_list_or_download(app, sql, tmp_path, agent_key):
    job_id, _ = _job_with_artifact(sql, tmp_path, "operator")
    listed = _list(app, job_id, agent_key)
    assert listed.status_code == 404, listed.text
    assert listed.json()["error"]["code"] == "artifacts_not_found"
    downloaded = _download(app, job_id, agent_key)
    assert downloaded.status_code == 404, downloaded.text
    assert downloaded.json()["error"]["code"] == "artifacts_not_found"


def test_owning_agent_can_list_and_download(app, sql, tmp_path, agent_key):
    job_id, payload = _job_with_artifact(sql, tmp_path, "agent")
    listed = _list(app, job_id, agent_key)
    assert listed.status_code == 200, listed.text
    assert "book.epub" in {item["filename"] for item in listed.json()["artifacts"]}
    downloaded = _download(app, job_id, agent_key)
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.content == payload


def test_operator_can_list_and_download_any_owner(app, sql, tmp_path):
    for owner in ("agent", "operator"):
        job_id, payload = _job_with_artifact(sql, tmp_path, owner)
        listed = _list(app, job_id, OP)
        assert listed.status_code == 200, listed.text
        assert "book.epub" in {item["filename"] for item in listed.json()["artifacts"]}
        downloaded = _download(app, job_id, OP)
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.content == payload
