"""#192: a transient coordinator error must not take the node down.

A coordinator restart is routine (seconds of downtime). Before this the
supervisor exited on the first ReadTimeout during registration, and systemd
left the unit failed. These tests drive run_loop against a scripted
coordinator that fails exactly once, in each of the two places the outage is
known to land: startup registration and a mid-run heartbeat.
"""
from __future__ import annotations

from typing import cast

import httpx
import pytest

from supervisor.config import SupervisorSettings
from supervisor.coordinator_client import CoordinatorClient
from supervisor.docker_manager import DockerManager
from supervisor.loop import CoordinatorUnreachable, run_loop

HARDWARE = {"cpu": 2, "ram_gb": 4, "gpu": None}

BODY = {
    "queue_depths": {"prep": 0, "convert": 0},
    "pinned_pending": {"prep": 0, "convert": 0},
    "server_time": "2026-12-10T12:00:00+00:00",
    "command": "run",
}


def settings(**overrides) -> SupervisorSettings:
    base = dict(
        node_id="dev-prep",
        display_name="dev",
        coordinator_url="http://coordinator:8000/api/v1",
        api_key="node-key",
        coordinator_id="coord-1",
        ca_file="",
        redis_host="127.0.0.1",
        redis_port=6379,
        redis_password="pw",
        redis_db=0,
        s3_endpoint="",
        s3_bucket="",
        s3_access_key="",
        s3_secret_key="",
        llm_base_url="",
        llm_api_key="",
        llm_model="",
        llm_timeout_seconds=120,
        llm_slots=0,
        probe_image="audiobook-probe:dev",
        prep_image="",
        tts_image="",
        recipe_image="",
        queues=["prep"],
        working_hours={"enabled": False, "start": "22:00", "end": "08:00", "timezone": "UTC"},
        heartbeat_interval_seconds=30,
        idle_timeout_seconds=300,
        log_level="INFO",
        log_file="",
    )
    base.update(overrides)
    return SupervisorSettings(**base)


class Scripted(httpx.BaseTransport):
    """Records every request and lets the handler script failures."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url.path)
        return self.handler(request)


class QuietDocker:
    def start_worker(self, worker_type):  # pragma: no cover - not exercised
        raise AssertionError(f"worker {worker_type} started unexpectedly")

    def start_probe(self, probe_id, worker_type):  # pragma: no cover
        raise AssertionError("probe started unexpectedly")

    def check_idle(self, depths, now):
        pass

    def check_worker_images(self, depths):
        pass


def _loop(handler, conf, ticks, clock=None):
    """Run run_loop for `ticks` heartbeat attempts, then stop.

    The stop flag flips from inside the transport, the way main's SIGTERM
    handler flips it — so registration retries never eat a tick.
    """
    transport = Scripted(handler)
    client = CoordinatorClient(conf, httpx.Client(transport=transport))
    state = {"beats": 0, "stop": False}

    def counting(request: httpx.Request):
        response = handler(request)
        if request.url.path.endswith("/heartbeat"):
            state["beats"] += 1
            if state["beats"] >= ticks:
                state["stop"] = True
        return response

    transport.handler = counting
    run_loop(
        client,
        cast(DockerManager, QuietDocker()),
        sleep=lambda: None,
        stop=lambda: state["stop"],
        hardware=HARDWARE,
        pause=lambda _seconds: None,
        **(dict(clock=clock) if clock is not None else {}),
    )
    return client, transport


def test_registration_retries_a_read_timeout_and_the_supervisor_stays_up():
    counts = {"register": 0, "heartbeat": 0}

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"coordinator_id": "coord-1"})
        if path.endswith("/register"):
            counts["register"] += 1
            if counts["register"] == 1:
                # The coordinator was mid-restart when the node registered.
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(200, json={"state": "commissioned"})
        if path.endswith("/heartbeat"):
            counts["heartbeat"] += 1
            return httpx.Response(200, json=BODY)
        return httpx.Response(500)

    _loop(handler, settings(), ticks=2)

    assert counts["register"] == 2, "the failed registration must be retried"
    assert counts["heartbeat"] >= 1, "the loop must keep running after the retry"


def test_registration_retries_a_connect_error_too():
    counts = {"register": 0}

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"coordinator_id": "coord-1"})
        if path.endswith("/register"):
            counts["register"] += 1
            if counts["register"] < 3:
                raise httpx.ConnectError("connection refused", request=request)
            return httpx.Response(200, json={"state": "commissioned"})
        return httpx.Response(200, json=BODY)

    _loop(handler, settings(), ticks=1)
    assert counts["register"] == 3


def test_a_failed_heartbeat_mid_run_is_retried_and_the_node_re_registers():
    counts = {"register": 0, "heartbeat": 0}

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"coordinator_id": "coord-1"})
        if path.endswith("/register"):
            counts["register"] += 1
            return httpx.Response(200, json={"state": "commissioned"})
        if path.endswith("/heartbeat"):
            counts["heartbeat"] += 1
            if counts["heartbeat"] == 2:
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(200, json=BODY)
        return httpx.Response(500)

    _loop(handler, settings(), ticks=4)

    assert counts["heartbeat"] == 5, "a failed heartbeat must not end the loop (4 good ticks after it)"
    assert counts["register"] == 2, "the node re-registers once the coordinator is back"


def test_a_transient_500_during_heartbeat_is_not_fatal():
    counts = {"heartbeat": 0}

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"coordinator_id": "coord-1"})
        if path.endswith("/register"):
            return httpx.Response(200, json={"state": "commissioned"})
        if path.endswith("/heartbeat"):
            counts["heartbeat"] += 1
            if counts["heartbeat"] == 1:
                return httpx.Response(503, json={"detail": "restarting"})
            return httpx.Response(200, json=BODY)
        return httpx.Response(500)

    _loop(handler, settings(), ticks=3)
    assert counts["heartbeat"] == 3


def test_startup_gives_up_only_after_the_configured_window():
    clock = {"t": 0.0}

    def now():
        clock["t"] += 10.0
        return clock["t"]

    def handler(request: httpx.Request):
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(CoordinatorUnreachable):
        _loop(handler, settings(startup_retry_seconds=30), ticks=10, clock=now)


def test_heartbeat_outage_past_the_offline_threshold_raises():
    clock = {"t": 0.0}

    def now():
        clock["t"] += 60.0
        return clock["t"]

    counts = {"heartbeat": 0}

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"coordinator_id": "coord-1"})
        if path.endswith("/register"):
            return httpx.Response(200, json={"state": "commissioned"})
        if path.endswith("/heartbeat"):
            counts["heartbeat"] += 1
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(500)

    with pytest.raises(CoordinatorUnreachable):
        _loop(handler, settings(offline_threshold_seconds=120), ticks=10, clock=now)
    assert counts["heartbeat"] >= 2, "several ticks must pass before giving up"
