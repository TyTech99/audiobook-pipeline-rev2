"""#125 P5: TTS worker claim-flow unit tests (same ruling as the prep worker).

COS ruling (2026-12-05): the worker keeps the blmove + job:claims hset and
ADDITIONALLY calls POST /jobs/{id}/claim; the coordinator-issued token is
threaded through /complete and /fail. #125 item 5: the claim response carries
the authoritative job row, so the run loop must not do broad node job reads.
"""

import json
import time

from worker.tts.worker import RecipeRunner, TTSWorker


def _response(status: int = 200, body: dict | None = None):
    body = body if body is not None else {}

    class _Resp:
        status_code = status
        text = json.dumps(body)

        def json(self):
            return body

        def raise_for_status(self):
            if status >= 400:
                raise RuntimeError(f"HTTP {status}: {body}")

    return _Resp()


class StubRunner(RecipeRunner):
    """Never invoked in claim-flow tests; present for the TTSWorker seam."""

    def run(self, image, input_dir, output_dir, env, models_dir=None, cancel_check=None, checkpoint_dir=None):
        raise AssertionError("runner is not used in claim-flow tests")


class RecordingRedis:
    """One blmove delivery; records hset/hdel/lrem/delete."""

    def exists(self, key):
        return 0

    def __init__(self, message: str | None = None, messages: list[str] | None = None):
        self.message = message
        self.messages = list(messages) if messages is not None else None
        self.hsets: list = []
        self.hdels: list = []
        self.lrems: list = []
        self.lpushes: list = []
        self.rpushes: list = []
        self.deleted: list = []
        self.sets: list = []

    def blmove(self, *args, **kwargs):
        if self.messages is not None:
            return self.messages.pop(0) if self.messages else None
        return self.message

    def hset(self, name, key, value):
        self.hsets.append((name, key, value))
        return 1

    def hdel(self, name, key):
        self.hdels.append((name, key))
        return 1

    def lrem(self, name, count, value):
        self.lrems.append((name, count, value))
        return 0

    def lpush(self, name, value):
        self.lpushes.append((name, value))
        return 1

    def rpush(self, name, value):
        self.rpushes.append((name, value))
        return 1

    def delete(self, name):
        self.deleted.append(name)
        return 1

    def set(self, name, value, ex=None):
        self.sets.append((name, value, ex))
        return True


class RecordingHttp:
    """Records every call; returns canned responses keyed by URL suffix."""

    def __init__(self, routes: dict | None = None):
        self.routes = routes or {}
        self.calls: list = []

    def _route(self, url):
        for suffix, resp in self.routes.items():
            if url.endswith(suffix):
                return resp
        return _response()

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"method": "POST", "url": url, "json": json})
        return self._route(url)

    def get(self, url, headers=None, timeout=None):
        self.calls.append({"method": "GET", "url": url, "json": None})
        return self._route(url)

    def delete(self, url, headers=None):
        self.calls.append({"method": "DELETE", "url": url, "json": None})
        return self._route(url)


def _settings(**overrides):
    settings = {
        "node_id": "e2e-node",
        "coordinator_url": "http://coordinator.test/api/v1",
        "api_key": "***",
        "redis_host": "localhost",
        "redis_port": 6379,
    }
    settings.update(overrides)
    return settings


def _message(job_id: str = "j1", **extra):
    msg = {
        "job_id": job_id,
        "type": "convert",
        "input_format": "epub",
        "package_url": "file:///pkg/",
        "input_url": "file:///pkg/",
    }
    msg.update(extra)
    return json.dumps(msg)


def _claim_body(job_id: str, **job_extra):
    job = {
        "job_id": job_id,
        "type": "convert",
        "status": "submitted",
        "input_format": "epub",
        "package_url": "file:///pkg/",
        "input_url": "file:///pkg/",
        "metadata": {},
        "retry_count": 0,
    }
    job.update(job_extra)
    return {
        "job": job,
        "claim_token": "tok-coord",
        "attempt": 1,
        "lease_expires_at": "2026-12-05T00:00:00Z",
    }


def _worker(http, redis):
    return TTSWorker(_settings(), runner=StubRunner(), http=http, redis_client=redis)


def test_claim_job_posts_coordinator_claim_and_stores_its_token():
    redis = RecordingRedis(_message())
    http = RecordingHttp({"/jobs/j1/claim": _response(200, _claim_body("j1"))})
    worker = _worker(http, redis)

    job = worker.claim_job()

    assert job is not None
    claims = [c for c in http.calls if c["url"].endswith("/jobs/j1/claim")]
    assert len(claims) == 1, "claim_job must call POST /jobs/{id}/claim"
    assert claims[0]["json"] == {"worker_id": worker.worker_id}
    # the coordinator-issued token rides /complete and /fail
    assert job["_claim_token"] == "tok-coord"
    # the reaper liveness hash keeps the ts:token format, coordinator token
    assert len(redis.hsets) == 1
    name, key, value = redis.hsets[0]
    assert (name, key) == ("job:claims", "j1")
    assert value.endswith(":tok-coord")


def test_claim_job_merges_authoritative_job_from_claim_response():
    redis = RecordingRedis(_message())
    http = RecordingHttp({
        "/jobs/j1/claim": _response(
            200,
            _claim_body(
                "j1",
                voice_recipe={"engine": "cosyvoice"},
                performance_style={"pace": "slow"},
                retry_count=2,
            ),
        )
    })
    worker = _worker(http, redis)

    job = worker.claim_job()

    assert job is not None
    # #125 item 5: the claim response is the authoritative job row — the
    # worker needs no broad read to get DB truth (voice_recipe and
    # performance_style come from the row, not the queue message)
    assert job["voice_recipe"] == {"engine": "cosyvoice"}
    assert job["performance_style"] == {"pace": "slow"}
    assert job["retry_count"] == 2
    # queue-message fields the coordinator does not echo survive
    assert job["package_url"] == "file:///pkg/"


def test_ack_and_nack_remove_original_raw_payload():
    raw = _message()
    body = _claim_body("j1", retry_count=7)

    ack_redis = RecordingRedis(raw)
    ack_worker = _worker(RecordingHttp({"/jobs/j1/claim": _response(200, body)}), ack_redis)
    ack_worker.ack_job(ack_worker.claim_job())
    assert ack_redis.lrems[-1] == ("convert:processing", 1, raw)
    assert "_claim_token" not in ack_redis.lrems[-1][2]

    nack_redis = RecordingRedis(raw)
    nack_worker = _worker(RecordingHttp({"/jobs/j1/claim": _response(200, body)}), nack_redis)
    nack_worker.nack_job(nack_worker.claim_job(), "failed")
    assert nack_redis.lrems[-1] == ("convert:processing", 1, raw)
    assert "_claim_token" not in nack_redis.lrems[-1][2]


def test_claim_job_returns_none_when_coordinator_rejects_claim():
    redis = RecordingRedis(_message())
    http = RecordingHttp({
        "/jobs/j1/claim": _response(
            409, {"error": {"code": "invalid_state", "detail": "job is not submitted"}}
        )
    })
    worker = _worker(http, redis)

    assert worker.claim_job() is None
    # the popped job is acked (removed from the processing list) so the run
    # loop does not spin on a job that cannot be claimed
    assert redis.lrems, "expected the rejected job to be acked"


def test_foreign_pinned_job_rotates_to_queue_head(monkeypatch):
    foreign = _message(job_id="foreign", target_worker="other-worker")
    local = _message(job_id="local")
    redis = RecordingRedis(messages=[foreign, local])
    http = RecordingHttp({"/jobs/local/claim": _response(200, _claim_body("local"))})
    worker = _worker(http, redis)
    sleeps = []
    monkeypatch.setattr("worker.tts.worker.time.sleep", sleeps.append)

    assert worker.claim_job() is None
    job = worker.claim_job()

    assert job["job_id"] == "local"
    assert redis.lpushes == [("convert:pending", foreign)]
    assert redis.rpushes == []
    assert redis.lrems[0] == ("convert:processing", 1, foreign)
    assert sleeps == [worker.foreign_pin_backoff]


def test_lone_foreign_pinned_job_uses_backoff(monkeypatch, caplog):
    foreign = _message(job_id="foreign", target_worker="other-worker")
    redis = RecordingRedis(foreign)
    worker = _worker(RecordingHttp(), redis)
    sleeps = []
    monkeypatch.setattr("worker.tts.worker.time.sleep", sleeps.append)
    caplog.set_level("INFO", logger="worker.tts")

    assert worker.claim_job() is None
    assert worker.claim_job() is None

    assert sleeps == [worker.foreign_pin_backoff, worker.foreign_pin_backoff]
    assert redis.lpushes == [("convert:pending", foreign), ("convert:pending", foreign)]
    assert sum("Skipping job foreign pinned" in r.message for r in caplog.records) == 1


def test_run_loop_does_not_read_jobs_broadly(monkeypatch):
    redis = RecordingRedis(_message())
    http = RecordingHttp({"/jobs/j1/claim": _response(200, _claim_body("j1"))})
    worker = _worker(http, redis)
    monkeypatch.setattr(worker, "process_job", lambda job: {"job_id": job["job_id"]})

    worker.run(max_jobs=1)

    gets = [c for c in http.calls if c["method"] == "GET"]
    assert not gets, f"broad node job reads must be gone (#125 item 5): {gets}"
    assert any(c["url"].endswith("/jobs/j1/claim") for c in http.calls)


class SlowRunner(RecipeRunner):
    """Simulates a recipe that runs longer than the claim lease interval."""

    def __init__(self, duration: float):
        self.duration = duration

    def run(self, image, input_dir, output_dir, env, models_dir=None, cancel_check=None, checkpoint_dir=None):
        time.sleep(self.duration)
        return 0


def test_process_job_renews_coordinator_lease_while_processing(tmp_path, monkeypatch):
    #125 item 6: a job running longer than the claim lease must keep its
    # claim valid. The per-job heartbeat thread renews the coordinator
    # lease (POST /workers/{id}/heartbeat) while process_job runs, so
    # /complete is not rejected stale_claim once the lease window passes.
    package_dir = tmp_path / "pkg"
    package_dir.mkdir()
    (package_dir / "book.epub").write_bytes(b"epub-bytes")
    storage_root = tmp_path / "storage"

    http = RecordingHttp()
    redis = RecordingRedis()
    worker = TTSWorker(
        _settings(storage_root=str(storage_root)),
        runner=SlowRunner(0.5),
        http=http,
        redis_client=redis,
    )
    # Test seam: fire the heartbeat thread fast enough to renew repeatedly
    # inside a 0.5s job (production interval is 30s).
    monkeypatch.setattr(worker, "_heartbeat_interval", 0.05)
    # This test is about the lease, not the container: SlowRunner writes no
    # output, so the packaging gate (#185, covered by its own test) is
    # stubbed out here rather than faking a whole audiobook package.
    monkeypatch.setattr("worker.tts.worker.validate_audiobook_output", lambda output_dir: [])

    job = {
        "job_id": "j1",
        "type": "convert",
        "package_url": f"file://{package_dir}/",
        "input_url": f"file://{package_dir}/",
        "_claim_token": "***",
    }
    result = worker.process_job(job)

    assert result["job_id"] == "j1", "the job must run to completion"
    heartbeats = [
        c for c in http.calls
        if c["url"].endswith(f"/workers/{worker.worker_id}/heartbeat")
        and (c["json"] or {}).get("current_job") == "j1"
    ]
    assert len(heartbeats) >= 2, (
        "the per-job heartbeat must renew the coordinator claim lease "
        "while process_job runs (#125 item 6); "
        f"got {len(heartbeats)} coordinator heartbeats during the job"
    )