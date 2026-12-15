"""#125 P5: prep worker claim-flow unit tests.

COS ruling (2026-12-05): the worker keeps the blmove + job:claims hset and
ADDITIONALLY calls POST /jobs/{id}/claim; the coordinator-issued token is
threaded through /start, /progress and /complete. #125 item 5: the claim
response carries the authoritative job row, so the run loop must not do
broad node job reads.
"""

import json
import time

from worker.prep.worker import PrepWorker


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


class StubAnalyzer:
    """Never called in claim-flow tests; present for the PrepWorker seam."""

    def analyze(self, **kwargs):
        raise AssertionError("analyzer is not used in claim-flow tests")

    def analyze_chapters(self, **kwargs):
        raise AssertionError("analyzer is not used in claim-flow tests")


class RecordingRedis:
    """One blmove delivery; records hset/hdel/lrem/delete."""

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
        "type": "prep",
        "input_format": "pdf",
        "input_url": "file:///in/book.pdf",
    }
    msg.update(extra)
    return json.dumps(msg)


def _claim_body(job_id: str, **job_extra):
    job = {
        "job_id": job_id,
        "type": "prep",
        "status": "submitted",
        "input_format": "pdf",
        "input_url": "file:///in/book.pdf",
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
    return PrepWorker(_settings(), http=http, redis_client=redis, analyzer=StubAnalyzer())


def test_claim_job_posts_coordinator_claim_and_stores_its_token():
    redis = RecordingRedis(_message())
    http = RecordingHttp({"/jobs/j1/claim": _response(200, _claim_body("j1"))})
    worker = _worker(http, redis)

    job = worker.claim_job()

    assert job is not None
    claims = [c for c in http.calls if c["url"].endswith("/jobs/j1/claim")]
    assert len(claims) == 1, "claim_job must call POST /jobs/{id}/claim"
    assert claims[0]["json"] == {"worker_id": worker.worker_id}
    # the coordinator-issued token is the claim token the worker carries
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
            200, _claim_body("j1", metadata={"title": "T"}, retry_count=3, page_range=[1, 5])
        )
    })
    worker = _worker(http, redis)

    job = worker.claim_job()

    assert job is not None
    # #125 item 5: the claim response is the authoritative job row — the
    # worker needs no broad read to get DB truth
    assert job["metadata"] == {"title": "T"}
    assert job["retry_count"] == 3
    assert job["page_range"] == [1, 5]
    # queue-message fields the coordinator does not echo survive
    assert job["input_url"] == "file:///in/book.pdf"


def test_ack_and_nack_remove_original_raw_payload():
    raw = _message()
    body = _claim_body("j1", retry_count=7)

    ack_redis = RecordingRedis(raw)
    ack_worker = _worker(RecordingHttp({"/jobs/j1/claim": _response(200, body)}), ack_redis)
    ack_worker.ack_job(ack_worker.claim_job())
    assert ack_redis.lrems[-1] == ("prep:processing", 1, raw)
    assert "_claim_token" not in ack_redis.lrems[-1][2]

    nack_redis = RecordingRedis(raw)
    nack_worker = _worker(RecordingHttp({"/jobs/j1/claim": _response(200, body)}), nack_redis)
    nack_worker.nack_job(nack_worker.claim_job(), "failed")
    assert nack_redis.lrems[-1] == ("prep:processing", 1, raw)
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
    monkeypatch.setattr("worker.prep.worker.time.sleep", sleeps.append)

    assert worker.claim_job() is None
    job = worker.claim_job()

    assert job["job_id"] == "local"
    assert redis.lpushes == [("prep:pending", foreign)]
    assert redis.rpushes == []
    assert redis.lrems[0] == ("prep:processing", 1, foreign)
    assert sleeps == [worker.foreign_pin_backoff]


def test_lone_foreign_pinned_job_uses_backoff(monkeypatch):
    foreign = _message(job_id="foreign", target_worker="other-worker")
    redis = RecordingRedis(foreign)
    worker = _worker(RecordingHttp(), redis)
    sleeps = []
    monkeypatch.setattr("worker.prep.worker.time.sleep", sleeps.append)

    assert worker.claim_job() is None
    assert worker.claim_job() is None

    assert sleeps == [worker.foreign_pin_backoff, worker.foreign_pin_backoff]
    assert redis.lpushes == [("prep:pending", foreign), ("prep:pending", foreign)]


def test_start_and_progress_carry_the_active_claim_token():
    http = RecordingHttp()
    redis = RecordingRedis()
    worker = _worker(http, redis)
    # process_job sets this from the claimed job before /start
    worker._active_claim_token = "tok-coord"

    worker.mark_in_progress("j1")
    worker.report_progress("j1", {"stage": "downloading", "percent": 0})

    start = [c for c in http.calls if c["url"].endswith("/jobs/j1/start")]
    progress = [c for c in http.calls if c["url"].endswith("/jobs/j1/progress")]
    assert len(start) == 1
    assert start[0]["json"]["claim_token"] == "tok-coord"
    assert start[0]["json"]["worker_id"] == worker.worker_id
    assert len(progress) == 1
    assert progress[0]["json"]["claim_token"] == "tok-coord"
    assert progress[0]["json"]["stage"] == "downloading"


def test_run_loop_does_not_read_jobs_broadly(monkeypatch):
    redis = RecordingRedis(_message())
    http = RecordingHttp({"/jobs/j1/claim": _response(200, _claim_body("j1"))})
    worker = _worker(http, redis)
    monkeypatch.setattr(worker, "process_job", lambda job: {"job_id": job["job_id"]})

    worker.run(max_jobs=1)

    gets = [c for c in http.calls if c["method"] == "GET"]
    assert not gets, f"broad node job reads must be gone (#125 item 5): {gets}"
    assert any(c["url"].endswith("/jobs/j1/claim") for c in http.calls)


def test_process_job_renews_coordinator_lease_while_processing(monkeypatch):
    #125 item 6: same contract as the TTS worker — while process_job runs,
    # the per-job heartbeat thread renews the coordinator claim lease, so a
    # job outlasting the lease is not reclaimed and /complete is not
    # rejected stale_claim. The job body is stubbed to run long (the real
    # body needs the LLM/OCR stack); thread, heartbeat POSTs and stop are
    # all real.
    http = RecordingHttp()
    redis = RecordingRedis()
    worker = _worker(http, redis)
    # Test seam: fire the heartbeat thread fast enough to renew repeatedly
    # inside a 0.5s job (production interval is 30s).
    monkeypatch.setattr(worker, "_heartbeat_interval", 0.05)

    def _slow_job_body(job, job_id, input_format, input_url):
        time.sleep(0.5)
        return {"job_id": job_id}

    monkeypatch.setattr(worker, "_process_job_inner", _slow_job_body)

    result = worker.process_job({
        "job_id": "j1",
        "input_format": "pdf",
        "input_url": "file:///in/book.pdf",
        "_claim_token": "***",
    })

    assert result == {"job_id": "j1"}, "the job must run to completion"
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