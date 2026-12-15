"""#107: pin a job to one worker, keep pin scopes operator-only, and keep
prototype nodes out of the ordinary queues. working_hours bypass is stored
and validated here; enforcement is deliberately not implemented in this slice.
"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from coordinator.auth import (
    AGENT_SCOPES,
    ALL_SCOPES,
    PIN_JOBS,
    Principal,
    require_scope,
)
from coordinator.errors import ApiError
from coordinator.services.rules import hash_key

pytestmark = pytest.mark.usefixtures("clean_db")

OP = {"Authorization": "Bearer operator-secret"}
AGENT = {"Authorization": "Bearer agent-secret"}
HOURS = {"enabled": False, "start": "00:00", "end": "23:59", "timezone": "UTC"}
PREP_BODY = {"type": "prep", "input_format": "pdf", "input_url": "file:///input/x.pdf"}


@pytest.fixture
def agent_headers(app, monkeypatch):
    monkeypatch.setattr(app.app.state, "agent_hashes", [hash_key("agent-secret")], raising=False)
    return AGENT


def _invite(client, node_id, queues=("prep",)):
    response = client.post(
        "/api/v1/nodes",
        headers=OP,
        json={"node_id": node_id, "display_name": node_id, "allowed_queues": list(queues), "working_hours": HOURS},
    )
    assert response.status_code == 201, response.text
    return response.json()["node_api_key"]


def _register(client, node_id, key, queues=("prep",), mode="production"):
    response = client.post(
        f"/api/v1/nodes/{node_id}/register",
        headers={"Authorization": f"Bearer {key}"},
        json={"queues": list(queues), "hardware": {"cpu": 4, "ram_gb": 16}, "working_hours": HOURS, "mode": mode},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _register_worker(client, node_id, key, worker_id):
    response = client.post(
        "/api/v1/workers/register",
        headers={"Authorization": f"Bearer {key}"},
        json={"worker_id": worker_id, "node_id": node_id, "type": "prep", "queues": ["prep"]},
    )
    assert response.status_code == 201, response.text
    return response.json()["worker_id"]


def _claim(client, key, job_id, worker_id):
    return client.post(
        f"/api/v1/jobs/{job_id}/claim",
        headers={"Authorization": f"Bearer {key}"},
        json={"worker_id": worker_id},
    )


def _submit(client, **pin):
    response = client.post("/api/v1/jobs", headers=OP, json={**PREP_BODY, **pin})
    assert response.status_code == 201, response.text
    return response.json()["job_id"]


def test_jobs_pin_scope_is_operator_only():
    assert PIN_JOBS in ALL_SCOPES
    assert PIN_JOBS not in AGENT_SCOPES
    agent = Principal(name="agent", key_class="agent", scopes=AGENT_SCOPES)
    # require_scope keeps its pre-existing 401; only pin-field rejection uses 403.
    with pytest.raises(ApiError) as exc:
        require_scope(PIN_JOBS)(agent)
    assert exc.value.status == 401


def test_operator_submit_persists_pin_fields_and_queue_message(app, sql):
    worker_id = str(uuid4())
    job_id = _submit(app, target_worker=worker_id, bypass_constraints=["working_hours"])
    row = sql("SELECT target_worker, bypass_constraints FROM jobs WHERE job_id = %s", (job_id,))[0]
    assert row["target_worker"] == worker_id
    assert row["bypass_constraints"] == ["working_hours"]
    messages = [json.loads(raw) for raw in app.app.state.redis.lrange("prep:pending", 0, -1)]
    assert any(m["job_id"] == job_id and m.get("target_worker") == worker_id for m in messages)


def test_agent_key_cannot_pin_or_bypass(app, agent_headers):
    worker_id = str(uuid4())
    for extra in (
        {"target_worker": worker_id},
        {"bypass_constraints": ["working_hours"]},
        {"target_worker": worker_id, "bypass_constraints": ["working_hours"]},
    ):
        response = app.post("/api/v1/jobs", headers=agent_headers, json={**PREP_BODY, **extra})
        assert response.status_code == 403, response.text
    # An ordinary submit from an agent key is still allowed.
    assert app.post("/api/v1/jobs", headers=agent_headers, json=PREP_BODY).status_code == 201


def test_bypass_without_pin_is_rejected(app):
    response = app.post(
        "/api/v1/jobs", headers=OP, json={**PREP_BODY, "bypass_constraints": ["working_hours"]}
    )
    assert response.status_code == 400, response.text


def test_unknown_bypass_constraint_is_rejected(app):
    response = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={**PREP_BODY, "target_worker": str(uuid4()), "bypass_constraints": ["anything_else"]},
    )
    assert response.status_code == 400, response.text


def test_non_target_worker_gets_403(app):
    key = _invite(app, "pin-node")
    _register(app, "pin-node", key)
    target = _register_worker(app, "pin-node", key, str(uuid4()))
    other = _register_worker(app, "pin-node", key, str(uuid4()))
    job_id = _submit(app, target_worker=target, bypass_constraints=["working_hours"])
    response = _claim(app, key, job_id, other)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "pin_mismatch"


def test_target_worker_claims_pinned_job(app):
    key = _invite(app, "pin-target-node")
    _register(app, "pin-target-node", key, mode="prototype")
    worker_id = _register_worker(app, "pin-target-node", key, str(uuid4()))
    job_id = _submit(app, target_worker=worker_id, bypass_constraints=["working_hours"])
    response = _claim(app, key, job_id, worker_id)
    assert response.status_code == 200, response.text
    assert response.json()["job"]["target_worker"] == worker_id
    assert response.json()["job"]["bypass_constraints"] == ["working_hours"]


def test_production_node_cannot_claim_pinned_job(app):
    key = _invite(app, "prod-pin-node")
    _register(app, "prod-pin-node", key)
    worker_id = _register_worker(app, "prod-pin-node", key, str(uuid4()))
    job_id = _submit(app, target_worker=worker_id, bypass_constraints=["working_hours"])
    response = _claim(app, key, job_id, worker_id)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "pin_requires_prototype"


def test_production_node_claims_unpinned_job(app):
    key = _invite(app, "prod-normal-node")
    _register(app, "prod-normal-node", key)
    worker_id = _register_worker(app, "prod-normal-node", key, str(uuid4()))
    job_id = _submit(app)
    response = _claim(app, key, job_id, worker_id)
    assert response.status_code == 200, response.text
    assert response.json()["job"]["job_id"] == job_id


def test_prototype_node_rejects_unpinned_job(app):
    key = _invite(app, "proto-node")
    registered = _register(app, "proto-node", key, mode="prototype")
    assert registered["mode"] == "prototype"
    worker_id = _register_worker(app, "proto-node", key, str(uuid4()))
    job_id = _submit(app)
    response = _claim(app, key, job_id, worker_id)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "prototype_only"


def test_prototype_node_claims_pinned_job(app, sql):
    key = _invite(app, "proto-pin-node")
    _register(app, "proto-pin-node", key, mode="prototype")
    worker_id = _register_worker(app, "proto-pin-node", key, str(uuid4()))
    job_id = _submit(app, target_worker=worker_id)
    assert _claim(app, key, job_id, worker_id).status_code == 200
    node = app.get("/api/v1/nodes/proto-pin-node", headers=OP)
    assert node.json()["mode"] == "prototype"


def test_register_rejects_unknown_mode(app):
    key = _invite(app, "bad-mode-node")
    response = app.post(
        "/api/v1/nodes/bad-mode-node/register",
        headers={"Authorization": f"Bearer {key}"},
        json={"queues": ["prep"], "hardware": {}, "working_hours": HOURS, "mode": "debug"},
    )
    assert response.status_code == 400, response.text


class _FakeRedis:
    def __init__(self, message: bytes):
        self.message = message
        self.pushed = []
        self.removed = []

    def blmove(self, *args, **kwargs):
        return self.message

    def lpush(self, name, value):
        self.pushed.append((name, value))

    def lrem(self, name, count, value):
        self.removed.append((name, count, value))


class _NoClaimHttp:
    def post(self, *args, **kwargs):
        raise AssertionError("a job pinned to another worker must not be claimed")


def test_prep_worker_passes_a_foreign_pinned_job_back(monkeypatch):
    from worker.prep.worker import PrepWorker

    monkeypatch.setattr("worker.prep.worker.time.sleep", lambda _: None)

    message = json.dumps({"job_id": str(uuid4()), "target_worker": "another-worker"}).encode()
    worker = object.__new__(PrepWorker)
    worker.redis = _FakeRedis(message)
    setattr(worker, "http", _NoClaimHttp())  # typed as httpx.Client; never reached
    worker.worker_id = "this-worker"
    assert worker.claim_job(timeout=0) is None
    assert worker.redis.pushed[0] == ("prep:pending", message)
    assert worker.redis.removed[0] == ("prep:processing", 1, message)


def test_heartbeat_reports_pinned_pending_counts(app):
    key = _invite(app, "pin-hb-node")
    _register(app, "pin-hb-node", key)
    worker_id = _register_worker(app, "pin-hb-node", key, str(uuid4()))
    _submit(app, target_worker=worker_id, bypass_constraints=["working_hours"])
    _submit(app, target_worker=worker_id)  # pinned, but no bypass

    other_key = _invite(app, "pin-hb-other")
    _register(app, "pin-hb-other", other_key)
    other_worker = _register_worker(app, "pin-hb-other", other_key, str(uuid4()))
    _submit(app, target_worker=other_worker, bypass_constraints=["working_hours"])

    response = app.post(
        "/api/v1/nodes/pin-hb-node/heartbeat",
        headers={"Authorization": f"Bearer {key}"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["queue_depths"]["prep"] == 3
    assert body["pinned_pending"] == {"prep": 1, "convert": 0}
    assert body["server_time"]
