"""#106 slice 1: key -> principal -> scopes, and job owner attribution."""

from uuid import uuid4

import pytest

from coordinator.auth import (
    ADMIN_ALL,
    AGENT_SCOPES,
    ALL_SCOPES,
    ARTIFACTS_READ,
    JOBS_READ,
    JOBS_WRITE,
    PIN_JOBS,
    Principal,
    require_scope,
)
from coordinator.errors import ApiError
from coordinator.services.rules import hash_key

pytestmark = pytest.mark.usefixtures("clean_db")

OP = {"Authorization": "Bearer operator-secret"}
AGENT = {"Authorization": "Bearer agent-secret"}
SUBMIT = {"type": "prep", "input_format": "pdf", "input_url": "file:///input/x.pdf"}


@pytest.fixture
def with_agent_key(app, monkeypatch):
    monkeypatch.setattr(app.app.state, "agent_hashes", [hash_key("agent-secret")], raising=False)
    return AGENT


def test_seeded_principals_have_locked_scopes():
    assert AGENT_SCOPES == frozenset({JOBS_WRITE, JOBS_READ, ARTIFACTS_READ})
    assert ALL_SCOPES - AGENT_SCOPES == frozenset({ADMIN_ALL, PIN_JOBS})
    operator = Principal(name="operator", key_class="operator", scopes=ALL_SCOPES)
    agent = Principal(name="agent", key_class="agent", scopes=AGENT_SCOPES)
    assert operator.scopes == ALL_SCOPES
    assert agent.scopes == AGENT_SCOPES
    assert ADMIN_ALL not in agent.scopes


def test_require_scope_enforces_membership():
    agent = Principal(name="agent", key_class="agent", scopes=AGENT_SCOPES)
    assert require_scope(JOBS_WRITE)(agent) is agent
    with pytest.raises(ApiError) as exc:
        require_scope(ADMIN_ALL)(agent)
    assert exc.value.status == 401


def test_agent_key_submits_job_with_owner_agent(app, sql, monkeypatch):
    monkeypatch.setattr(app.app.state, "agent_hashes", [hash_key("agent-secret")], raising=False)
    response = app.post("/api/v1/jobs", headers=AGENT, json=SUBMIT)
    assert response.status_code == 201, response.text
    rows = sql("SELECT owner FROM jobs WHERE job_id = %s", (response.json()["job_id"],))
    assert rows[0]["owner"] == "agent"
    # The preshared agent key is not an admin key.
    assert app.get("/api/v1/nodes", headers=AGENT).status_code == 401


def test_operator_key_keeps_owner_operator(app, sql):
    response = app.post("/api/v1/jobs", headers=OP, json=SUBMIT)
    assert response.status_code == 201, response.text
    rows = sql("SELECT owner FROM jobs WHERE job_id = %s", (response.json()["job_id"],))
    assert rows[0]["owner"] == "operator"


def test_unknown_key_still_rejected(app, monkeypatch):
    monkeypatch.setattr(app.app.state, "agent_hashes", [hash_key("agent-secret")], raising=False)
    response = app.post(
        "/api/v1/jobs", headers={"Authorization": "Bearer not-a-key"}, json=SUBMIT
    )
    assert response.status_code == 401


def test_agent_can_list_and_get_jobs(app, with_agent_key):
    created = app.post("/api/v1/jobs", headers=with_agent_key, json=SUBMIT)
    assert created.status_code == 201, created.text
    job_id = created.json()["job_id"]

    listed = app.get("/api/v1/jobs", headers=with_agent_key)
    assert listed.status_code == 200, listed.text
    assert job_id in {job["job_id"] for job in listed.json()["jobs"]}

    fetched = app.get(f"/api/v1/jobs/{job_id}", headers=with_agent_key)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["job_id"] == job_id


def test_agent_can_list_and_download_artifacts(app, sql, with_agent_key, tmp_path):
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "book.epub").write_bytes(b"EPUBDATA")
    job_id = str(uuid4())
    sql(
        """
        INSERT INTO jobs (
            job_id, type, status, owner, input_format, input_url, package_url,
            metadata, prep, convert, progress, error, retry_count, created_at, updated_at
        ) VALUES (
            %s, 'prep', 'prep_complete', 'agent', 'pdf', 'file:///input/x.pdf', %s,
            '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, NULL, 0, now(), now()
        )
        """,
        (job_id, f"file://{package}/"),
    )

    listed = app.get(f"/api/v1/jobs/{job_id}/artifacts", headers=with_agent_key)
    assert listed.status_code == 200, listed.text
    assert "book.epub" in {item["filename"] for item in listed.json()["artifacts"]}

    downloaded = app.get(
        f"/api/v1/jobs/{job_id}/artifacts/book.epub", headers=with_agent_key
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.content == b"EPUBDATA"


def test_agent_cannot_use_admin_routes(app, with_agent_key):
    assert app.get("/api/v1/nodes", headers=with_agent_key).status_code == 401
    assert app.get("/api/v1/workers", headers=with_agent_key).status_code == 401

    created = app.post("/api/v1/jobs", headers=OP, json=SUBMIT)
    assert created.status_code == 201, created.text
    job_id = created.json()["job_id"]
    assert app.post(
        f"/api/v1/jobs/{job_id}/cancel", headers=with_agent_key
    ).status_code == 401
