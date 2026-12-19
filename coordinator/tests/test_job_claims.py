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


def _valid_package_url(tmp_path, job_id, monkeypatch):
    """A contract-valid package under this job's local prefix."""
    monkeypatch.setenv("STORAGE_ROOT", str(tmp_path))
    from test_admission import write_package

    pkg = tmp_path / "packages" / str(job_id)
    write_package(pkg)
    return f"file://{pkg}/"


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


def _submit_job(client, job_type="prep", input_url=None, prep_job_id=None):
    body = {"type": job_type, "metadata": {}}
    if job_type == "prep":
        body["input_format"] = "pdf"
        body["input_url"] = input_url or "s3://bucket/in.pdf"
    else:
        # #126: convert jobs are admitted by prep_job_id (package gate).
        body["prep_job_id"] = prep_job_id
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


def _setup_claimed_prep(app, node_id="bound-node"):
    invited = _invite(app, node_id, queues=("prep",))
    key = invited["node_api_key"]
    _register_node(app, node_id, key, queues=("prep",))
    worker = _register_worker(app, node_id, key, "prep")
    job_id = _submit_job(app, "prep")
    response = _claim(app, key, job_id, worker["worker_id"])
    assert response.status_code == 200, response.text
    return {
        "key": key,
        "worker": worker,
        "job_id": job_id,
        "token": response.json()["claim_token"],
    }


def _node_headers(key):
    return {"Authorization": f"Bearer {key}"}


def test_complete_without_token_rejected(app, sql):
    s = _setup_claimed_prep(app)
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(s["key"]),
        json={},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "claim_required"


def test_complete_with_invalid_token_rejected(app, sql):
    s = _setup_claimed_prep(app)
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(s["key"]),
        json={"claim_token": "not-the-token"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "stale_claim"


def test_complete_with_expired_lease_rejected(app, sql):
    s = _setup_claimed_prep(app)
    sql(
        "UPDATE job_claims SET lease_expires_at = now() - interval '1 second' WHERE job_id = %s",
        (s["job_id"],),
    )
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(s["key"]),
        json={"claim_token": s["token"]},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "stale_claim"


def test_complete_by_other_node_rejected(app, sql):
    s = _setup_claimed_prep(app)
    other = _invite(app, "other-node", queues=("prep",))
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(other["node_api_key"]),
        json={"claim_token": s["token"]},
    )
    assert response.status_code == 403, response.text


def test_complete_with_valid_token_succeeds(app, sql, tmp_path, monkeypatch):
    s = _setup_claimed_prep(app)
    package_url = _valid_package_url(tmp_path, s["job_id"], monkeypatch)
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(s["key"]),
        json={
            "package_url": package_url,
            "claim_token": s["token"],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "prep_complete"
    rows = sql("SELECT prep FROM jobs WHERE job_id = %s", (s["job_id"],))
    assert rows[0]["prep"]["worker_id"] == s["worker"]["worker_id"]


def test_fail_without_token_rejected(app, sql):
    s = _setup_claimed_prep(app)
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/fail",
        headers=_node_headers(s["key"]),
        json={"error": "boom"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "claim_required"


def test_fail_with_valid_token_requeues(app, sql):
    s = _setup_claimed_prep(app)
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/fail",
        headers=_node_headers(s["key"]),
        json={"error": "boom", "claim_token": s["token"]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "submitted"
    assert response.json()["retry_count"] == 1


def test_operator_complete_override_preserved(app, sql, tmp_path, monkeypatch):
    s = _setup_claimed_prep(app)
    package_url = _valid_package_url(tmp_path, s["job_id"], monkeypatch)
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=OP,
        json={"package_url": package_url},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "prep_complete"


def _start_job(app, s, worker_id=None, token=None):
    return app.post(
        f"/api/v1/jobs/{s['job_id']}/start",
        headers=_node_headers(s["key"]),
        json={
            "worker_id": worker_id or s["worker"]["worker_id"],
            "stage": "prep",
            "claim_token": token,
        },
    )


def test_start_without_token_rejected(app, sql):
    s = _setup_claimed_prep(app)
    response = _start_job(app, s)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "claim_required"


def test_start_with_wrong_worker_id_rejected(app, sql):
    s = _setup_claimed_prep(app)
    other_worker = _register_worker(app, "bound-node", s["key"], "prep")
    response = _start_job(app, s, worker_id=other_worker["worker_id"], token=s["token"])
    assert response.status_code == 403, response.text


def test_start_with_valid_claim_marks_in_progress(app, sql):
    s = _setup_claimed_prep(app)
    response = _start_job(app, s, token=s["token"])
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ok"
    rows = sql("SELECT status FROM jobs WHERE job_id = %s", (s["job_id"],))
    assert rows[0]["status"] == "in_progress"


def test_progress_without_token_rejected(app, sql):
    s = _setup_claimed_prep(app)
    started = _start_job(app, s, token=s["token"])
    assert started.status_code == 200, started.text
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/progress",
        headers=_node_headers(s["key"]),
        json={"stage": "running", "percent": 50},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "claim_required"


def test_progress_with_valid_token_succeeds(app, sql):
    s = _setup_claimed_prep(app)
    started = _start_job(app, s, token=s["token"])
    assert started.status_code == 200, started.text
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/progress",
        headers=_node_headers(s["key"]),
        json={"stage": "running", "percent": 50, "claim_token": s["token"]},
    )
    assert response.status_code == 200, response.text
    rows = sql("SELECT progress FROM jobs WHERE job_id = %s", (s["job_id"],))
    assert rows[0]["progress"]["percent"] == 50
    assert "claim_token" not in rows[0]["progress"]


def test_node_cannot_read_job(app, sql):
    s = _setup_claimed_prep(app)
    response = app.get(f"/api/v1/jobs/{s['job_id']}", headers=_node_headers(s["key"]))
    assert response.status_code == 401, response.text


def test_heartbeat_renews_active_claim_lease(app, sql):
    s = _setup_claimed_prep(app)
    # Shorten the lease to make renewal observable
    sql("UPDATE job_claims SET lease_expires_at = now() + interval '10 seconds' WHERE job_id = %s", (s["job_id"],))
    response = app.post(
        f"/api/v1/workers/{s['worker']['worker_id']}/heartbeat",
        headers=_node_headers(s["key"]),
        json={"status": "running", "current_job": str(s["job_id"])},
    )
    assert response.status_code == 200, response.text
    rows = sql(
        "SELECT lease_expires_at > now() + interval '60 seconds' AS fresh, renewed_at IS NOT NULL AS renewed FROM job_claims WHERE job_id = %s",
        (s["job_id"],),
    )
    assert rows[0]["fresh"] is True
    assert rows[0]["renewed"] is True


def test_heartbeat_does_not_revive_expired_lease(app, sql):
    s = _setup_claimed_prep(app)
    sql(
        "UPDATE job_claims SET lease_expires_at = now() - interval '10 seconds', renewed_at = NULL WHERE job_id = %s",
        (s["job_id"],),
    )
    app.post(
        f"/api/v1/workers/{s['worker']['worker_id']}/heartbeat",
        headers=_node_headers(s["key"]),
        json={"status": "running", "current_job": str(s["job_id"])},
    )
    rows = sql("SELECT lease_expires_at < now() AS still_expired FROM job_claims WHERE job_id = %s", (s["job_id"],))
    assert rows[0]["still_expired"] is True


def test_worker_leaves_mid_job_lease_expires_reaper_requeues_new_claimant_accepted(app, sql, tmp_path, monkeypatch):
    """Acceptance criterion 4: worker leaves mid-job, lease expires, reaper requeues,
    new claimant accepted, old claimant rejected."""
    s = _setup_claimed_prep(app)
    # Worker starts the job
    started = _start_job(app, s, token=s["token"])
    assert started.status_code == 200, started.text
    # Worker dies: lease expires
    sql("UPDATE job_claims SET lease_expires_at = now() - interval '1 second' WHERE job_id = %s", (s["job_id"],))
    # Old worker tries to complete with its token: rejected
    old_complete = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(s["key"]),
        json={"package_url": f"file:///var/lib/audiobook/packages/{s['job_id']}/", "claim_token": s["token"]},
    )
    assert old_complete.status_code == 409, old_complete.text
    assert old_complete.json()["error"]["code"] == "stale_claim"
    # Reaper runs: claim rotated, job requeued
    from coordinator.services.reaper import run_reaper
    stats = run_reaper(app.app.state.redis, visibility_timeout=60, max_retries=3, pool=app.app.state.pool)
    assert stats["claims_rotated"] == 1
    # Stale worker invalidated
    workers = sql("SELECT status FROM workers WHERE worker_id = %s", (s["worker"]["worker_id"],))
    assert workers[0]["status"] == "offline"
    # New worker joins and claims cleanly
    invited2 = _invite(app, "new-node", queues=("prep",))
    key2 = invited2["node_api_key"]
    _register_node(app, "new-node", key2, queues=("prep",))
    worker2 = _register_worker(app, "new-node", key2, "prep")
    claim2 = _claim(app, key2, s["job_id"], worker2["worker_id"])
    assert claim2.status_code == 200, claim2.text
    token2 = claim2.json()["claim_token"]
    # New worker completes successfully
    package_url = _valid_package_url(tmp_path, s["job_id"], monkeypatch)
    new_complete = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(key2),
        json={"package_url": package_url, "claim_token": token2},
    )
    assert new_complete.status_code == 200, new_complete.text
    assert new_complete.json()["status"] == "prep_complete"


def test_worker_joins_at_arbitrary_time_claims_cleanly(app, sql, tmp_path, monkeypatch):
    """Worker lifecycle: joins at any time, claims a fresh job, works it."""
    job_id = _submit_job(app, "prep")
    # Worker registers and claims immediately
    invited = _invite(app, "late-node", queues=("prep",))
    key = invited["node_api_key"]
    _register_node(app, "late-node", key, queues=("prep",))
    worker = _register_worker(app, "late-node", key, "prep")
    claim = _claim(app, key, job_id, worker["worker_id"])
    assert claim.status_code == 200, claim.text
    token = claim.json()["claim_token"]
    # Works the job
    started = app.post(
        f"/api/v1/jobs/{job_id}/start",
        headers=_node_headers(key),
        json={"worker_id": worker["worker_id"], "stage": "prep", "claim_token": token},
    )
    assert started.status_code == 200, started.text
    package_url = _valid_package_url(tmp_path, job_id, monkeypatch)
    completed = app.post(
        f"/api/v1/jobs/{job_id}/complete",
        headers=_node_headers(key),
        json={"package_url": package_url, "claim_token": token},
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "prep_complete"


def _setup_claimed_convert(app, sql, tmp_path, node_id="convert-node"):
    invited = _invite(app, node_id, queues=("convert",))
    key = invited["node_api_key"]
    # convert queue requires a GPU on the node (effective_queues rule)
    _register_node(app, node_id, key, queues=("convert",), gpu={"model": "RTX 4090", "vram_gb": 24})
    worker = _register_worker(app, node_id, key, "tts")
    # #126: convert is admitted by prep_job_id — create a completed prep job
    # with a contract-valid package, then submit the convert job against it.
    from test_admission import insert_prep_job, write_package

    pkg = write_package(tmp_path / "convert-package")
    prep_id = str(uuid4())
    insert_prep_job(sql, prep_id, f"file://{pkg}/")
    job_id = _submit_job(app, "convert", prep_job_id=prep_id)
    response = _claim(app, key, job_id, worker["worker_id"])
    assert response.status_code == 200, response.text
    return {
        "key": key,
        "worker": worker,
        "job_id": job_id,
        "token": response.json()["claim_token"],
    }


def test_complete_package_outside_prefix_rejected(app, sql):
    """#125 P4: a node may not point a completion at another job's package dir."""
    s = _setup_claimed_prep(app)
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(s["key"]),
        json={
            "package_url": "/var/lib/audiobook/packages/some-other-job/",
            "claim_token": s["token"],
        },
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "artifact_path_outside_prefix"


def test_complete_traversal_path_rejected(app, sql):
    """#125 P4: traversal out of the job prefix is rejected, not normalized away."""
    s = _setup_claimed_prep(app)
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(s["key"]),
        json={
            "package_url": f"/var/lib/audiobook/packages/{s['job_id']}/../../../etc/passwd",
            "claim_token": s["token"],
        },
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "artifact_path_outside_prefix"


def test_complete_bare_path_in_prefix_succeeds(app, sql, tmp_path, monkeypatch):
    """Workers report bare absolute paths (no file://); those must be accepted."""
    s = _setup_claimed_prep(app)
    package_url = _valid_package_url(tmp_path, s["job_id"], monkeypatch)
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(s["key"]),
        json={
            "package_url": package_url[len("file://"):],
            "claim_token": s["token"],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "prep_complete"


def test_complete_convert_output_outside_prefix_rejected(app, sql, tmp_path):
    s = _setup_claimed_convert(app, sql, tmp_path)
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(s["key"]),
        json={
            "output_url": "/var/lib/audiobook/audio/some-other-job/",
            "claim_token": s["token"],
        },
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "artifact_path_outside_prefix"


def test_complete_convert_output_in_prefix_succeeds(app, sql, tmp_path):
    s = _setup_claimed_convert(app, sql, tmp_path)
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(s["key"]),
        json={
            "output_url": f"file:///var/lib/audiobook/audio/{s['job_id']}/",
            "claim_token": s["token"],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "complete"


def test_operator_complete_arbitrary_path_allowed(app, sql, tmp_path):
    """Issue item 8: the operator recovery override is not path-constrained."""
    s = _setup_claimed_prep(app)
    from test_admission import write_package

    pkg = write_package(tmp_path / "other-job")
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=OP,
        json={"package_url": f"file://{pkg}/"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "prep_complete"


def test_prep_complete_rejects_a_package_that_fails_the_contract(app, sql, tmp_path):
    s = _setup_claimed_prep(app)
    pkg = tmp_path / "garbage"
    pkg.mkdir()
    (pkg / "book.epub").write_bytes(b"epub-bytes")
    response = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=OP,
        json={"package_url": f"file://{pkg}/"},
    )
    assert response.status_code == 422, response.text
    rows = sql("SELECT status FROM jobs WHERE job_id = %s", (s["job_id"],))
    assert rows[0]["status"] != "prep_complete"
