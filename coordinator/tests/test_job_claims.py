"""#125: node credentials bound to claimed jobs.

Tests for the POST /jobs/{job_id}/claim endpoint and the durable job_claims
store. A node may only act on a job it has claimed; the claim binds
job -> (node, worker, token hash, attempt, lease expiry).
"""

from uuid import uuid4

import pytest

pytestmark = pytest.mark.usefixtures("clean_db")

OP = {"Authorization": "Bearer operator-secret"}
HOURS = {"enabled": False, "start": "00:00", "end": "23:59", "timezone": "UTC"}


def _invite(client, node_id, queues=("prep", "convert"), gpu=None):
    response = client.post(
        "/api/v1/nodes",
        headers=OP,
        json={
            "node_id": node_id,
            "display_name": node_id,
            "allowed_queues": list(queues),
            "working_hours": HOURS,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _register_node(client, node_id, key, queues=("prep", "convert"), gpu=None):
    response = client.post(
        f"/api/v1/nodes/{node_id}/register",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "queues": list(queues),
            "hardware": {"cpu": 4, "ram_gb": 16, "gpu": gpu},
            "working_hours": HOURS,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _register_worker(client, node_id, key, worker_type, worker_id=None, queues=None):
    response = client.post(
        "/api/v1/workers/register",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "worker_id": worker_id or str(uuid4()),
            "node_id": node_id,
            "type": worker_type,
            "queues": queues or (["prep"] if worker_type == "prep" else ["convert"]),
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _submit_job(client, job_type="prep", input_url=None):
    body = {
        "type": job_type,
        "input_format": "pdf" if job_type == "prep" else "epub",
        "input_url": input_url
        or ("s3://bucket/in.pdf" if job_type == "prep" else "file:///var/lib/audiobook/packages/p1/"),
        "metadata": {},
    }
    response = client.post("/api/v1/jobs", headers=OP, json=body)
    assert response.status_code == 201, response.text
    return response.json()["job_id"]


def _claim(client, node_key, job_id, worker_id):
    return client.post(
        f"/api/v1/jobs/{job_id}/claim",
        headers={"Authorization": f"Bearer {node_key}"},
        json={"worker_id": worker_id},
    )


def test_claim_creates_durable_claim_and_returns_authoritative_job(app, sql):
    invited = _invite(app, "claim-node", queues=("prep",))
    key = invited["node_api_key"]
    _register_node(app, "claim-node", key, queues=("prep",))
    worker = _register_worker(app, "claim-node", key, "prep")
    job_id = _submit_job(app, "prep")

    response = _claim(app, key, job_id, worker["worker_id"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["job"]["job_id"] == job_id
    assert body["job"]["status"] == "submitted"
    assert body["claim_token"]
    assert body["attempt"] == 1
    assert body["lease_expires_at"]

    rows = sql("SELECT * FROM job_claims WHERE job_id = %s", (job_id,))
    assert len(rows) == 1
    claim = rows[0]
    assert claim["node_id"] == "claim-node"
    assert str(claim["worker_id"]) == worker["worker_id"]
    assert claim["worker_type"] == "prep"
    assert claim["token_hash"]
    assert claim["token_hash"] != body["claim_token"]
    assert claim["attempt"] == 1
    assert claim["lease_expires_at"] is not None