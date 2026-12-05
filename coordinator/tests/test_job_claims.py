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


def test_claim_rejects_unregistered_worker(app, sql):
    invited = _invite(app, "claim-node2", queues=("prep",))
    key = invited["node_api_key"]
    _register_node(app, "claim-node2", key, queues=("prep",))
    job_id = _submit_job(app, "prep")

    response = _claim(app, key, job_id, str(uuid4()))

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "worker_not_found"


def test_claim_rejects_worker_of_another_node(app, sql):
    a = _invite(app, "node-a", queues=("prep",))
    _register_node(app, "node-a", a["node_api_key"], queues=("prep",))
    worker_a = _register_worker(app, "node-a", a["node_api_key"], "prep")
    b = _invite(app, "node-b", queues=("prep",))
    _register_node(app, "node-b", b["node_api_key"], queues=("prep",))
    job_id = _submit_job(app, "prep")

    # Node B's key tries to claim using node A's registered worker id.
    response = _claim(app, b["node_api_key"], job_id, worker_a["worker_id"])

    assert response.status_code == 403, response.text


def test_claim_rejected_when_node_not_commissioned(app, sql):
    invited = _invite(app, "pending-node", queues=("prep",))
    worker_id = str(uuid4())
    sql(
        "INSERT INTO workers (worker_id, node_id, worker_type, status, last_heartbeat_at, created_at) "
        "VALUES (%s, %s, 'prep', 'online', now(), now())",
        (worker_id, "pending-node"),
    )
    job_id = _submit_job(app, "prep")

    response = _claim(app, invited["node_api_key"], job_id, worker_id)

    assert response.status_code == 409, response.text


def test_claim_rejects_wrong_worker_type(app, sql):
    invited = _invite(app, "mixed-node", queues=("prep", "convert"))
    key = invited["node_api_key"]
    _register_node(
        app, "mixed-node", key, queues=("prep", "convert"),
        gpu={"model": "RTX 4090", "vram_gb": 24},
    )
    tts_worker = _register_worker(app, "mixed-node", key, "tts")
    job_id = _submit_job(app, "prep")

    # A tts worker tries to claim a prep job.
    response = _claim(app, key, job_id, tts_worker["worker_id"])

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "forbidden"


def test_claim_rejected_when_queue_no_longer_allowed(app, sql):
    invited = _invite(app, "narrow-node", queues=("prep", "convert"))
    key = invited["node_api_key"]
    _register_node(
        app, "narrow-node", key, queues=("prep",),
        gpu={"model": "RTX 4090", "vram_gb": 24},
    )
    worker = _register_worker(app, "narrow-node", key, "prep")
    # Operator narrows the node to convert-only after the prep worker registered.
    patched = app.patch(
        "/api/v1/nodes/narrow-node", headers=OP, json={"allowed_queues": ["convert"]}
    )
    assert patched.status_code == 200, patched.text
    job_id = _submit_job(app, "prep")

    response = _claim(app, key, job_id, worker["worker_id"])

    assert response.status_code == 403, response.text


def test_claim_rejected_when_job_in_progress(app, sql):
    invited = _invite(app, "state-node", queues=("prep",))
    key = invited["node_api_key"]
    _register_node(app, "state-node", key, queues=("prep",))
    worker = _register_worker(app, "state-node", key, "prep")
    job_id = _submit_job(app, "prep")
    sql("UPDATE jobs SET status = 'in_progress' WHERE job_id = %s", (job_id,))

    response = _claim(app, key, job_id, worker["worker_id"])

    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "invalid_state"


def test_claim_rejected_when_job_terminal(app, sql):
    invited = _invite(app, "done-node", queues=("prep",))
    key = invited["node_api_key"]
    _register_node(app, "done-node", key, queues=("prep",))
    worker = _register_worker(app, "done-node", key, "prep")
    job_id = _submit_job(app, "prep")
    sql("UPDATE jobs SET status = 'complete' WHERE job_id = %s", (job_id,))

    response = _claim(app, key, job_id, worker["worker_id"])

    assert response.status_code == 409, response.text


def test_second_claim_rejected_while_lease_held(app, sql):
    invited = _invite(app, "hold-node", queues=("prep",))
    key = invited["node_api_key"]
    _register_node(app, "hold-node", key, queues=("prep",))
    worker_a = _register_worker(app, "hold-node", key, "prep")
    worker_b = _register_worker(app, "hold-node", key, "prep")
    job_id = _submit_job(app, "prep")

    first = _claim(app, key, job_id, worker_a["worker_id"])
    assert first.status_code == 200, first.text

    second = _claim(app, key, job_id, worker_b["worker_id"])
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "claim_held"


def test_reclaim_after_lease_expiry_overwrites_claim(app, sql):
    invited = _invite(app, "reclaim-node", queues=("prep",))
    key = invited["node_api_key"]
    _register_node(app, "reclaim-node", key, queues=("prep",))
    worker_a = _register_worker(app, "reclaim-node", key, "prep")
    worker_b = _register_worker(app, "reclaim-node", key, "prep")
    job_id = _submit_job(app, "prep")

    first = _claim(app, key, job_id, worker_a["worker_id"])
    assert first.status_code == 200, first.text
    sql(
        "UPDATE job_claims SET lease_expires_at = now() - interval '1 second' WHERE job_id = %s",
        (job_id,),
    )

    second = _claim(app, key, job_id, worker_b["worker_id"])
    assert second.status_code == 200, second.text
    assert second.json()["claim_token"] != first.json()["claim_token"]

    rows = sql("SELECT * FROM job_claims WHERE job_id = %s", (job_id,))
    assert len(rows) == 1
    assert str(rows[0]["worker_id"]) == worker_b["worker_id"]
