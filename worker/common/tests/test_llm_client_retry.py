"""Retry behaviour of the shared-endpoint LLM client (issue #197).

Busy conditions — timeouts, refused/reset connections, HTTP 429/503 — retry
with jittered backoff inside a budget. Broken conditions — auth failures,
other 4xx, malformed responses — fail immediately.
"""

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast

import pytest

from worker.common.llm_client import (
    LLMClient,
    LLMError,
    LLMSettings,
    llm_settings_from_mapping,
)

_ANALYSIS = {
    "subject_summary": "A slow but successful analysis.",
    "author_tone": "Measured.",
    "narration_style_recommendations": [
        {"style": "literary-fiction", "reason": "Prose", "confidence": "high"},
        {"style": "neutral", "reason": "Broad", "confidence": "medium"},
        {"style": "warm", "reason": "Tone", "confidence": "medium"},
    ],
    "suggested_voice_recipes": [],
}


class _ScriptedHandler(BaseHTTPRequestHandler):
    plan: list[tuple[object, ...]] = []
    requests: list[dict] = []
    lock = threading.Lock()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        with type(self).lock:
            index = len(type(self).requests)
            type(self).requests.append(payload)
            action = type(self).plan[index] if index < len(type(self).plan) else ("ok",)

        kind = action[0]
        if kind == "reset":
            # Drop the connection without a response: connection reset.
            self.close_connection = True
            return
        if kind == "status":
            self._send(cast(int, action[1]), cast(str, action[2]), content_type="text/plain")
            return
        if kind in {"slow", "analysis_slow"}:
            time.sleep(cast(float, action[1]))
        if kind == "analysis_slow":
            body = json.dumps(
                {"choices": [{"message": {"content": json.dumps(_ANALYSIS)}}]}
            )
            self._send(200, body)
            return
        if payload.get("response_format", {}).get("type") == "json_object":
            content = json.dumps({"ok": True})
        else:
            content = "stub reply"
        self._send(200, json.dumps({"choices": [{"message": {"content": content}}]}))

    def _send(self, status: int, body: str, content_type: str = "application/json"):
        raw = body.encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            # The client already timed out and closed its end; nothing to do.
            pass

    def log_message(self, format, *args):
        pass


@pytest.fixture
def scripted_endpoint():
    _ScriptedHandler.plan = []
    _ScriptedHandler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ScriptedHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, _ScriptedHandler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _client(
    port: int,
    *,
    timeout: float = 0.05,
    budget: float = 5.0,
) -> LLMClient:
    return LLMClient(
        LLMSettings(
            base_url=f"http://127.0.0.1:{port}/v1",
            model="",
            timeout_seconds=timeout,
            retry_budget_seconds=budget,
            retry_initial_backoff_seconds=0.01,
            retry_max_backoff_seconds=0.02,
        )
    )


def test_slow_endpoint_then_success_completes_the_analysis(scripted_endpoint):
    """Acceptance 1: a saturated slot must not fail the whole job."""
    from worker.prep.llm.analyzer import LLMAnalyzer

    port, handler = scripted_endpoint
    handler.plan = [("analysis_slow", 0.3), ("analysis_slow", 0.0)]

    analyzer = LLMAnalyzer(_client(port))
    result = analyzer.analyze(
        title="The Castle",
        author="Jane",
        language="en",
        pages=[{"page": 1, "text": "Chapter 1. The night was long and cold."}],
    )
    assert result["subject_summary"] == "A slow but successful analysis."
    assert len(result["narration_style_recommendations"]) == 3
    assert len(handler.requests) == 2


def test_unreachable_endpoint_fails_fast_and_says_unreachable():
    """Acceptance 2: a genuinely unreachable endpoint fails promptly."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    started = time.monotonic()
    with pytest.raises(LLMError) as excinfo:
        _client(port, timeout=0.2).chat_text(system="s", user="u")
    elapsed = time.monotonic() - started

    message = str(excinfo.value)
    assert "unreachable" in message
    assert f"127.0.0.1:{port}" in message
    assert "3 connection attempts" in message
    assert elapsed < 2.0


def test_auth_failure_is_not_retried(scripted_endpoint):
    """Acceptance 3: 401/403 fails immediately instead of burning the budget."""
    port, handler = scripted_endpoint
    handler.plan = [("status", 401, "bad key")]

    with pytest.raises(LLMError) as excinfo:
        _client(port).chat_json(system="s", user="u")

    message = str(excinfo.value)
    assert len(handler.requests) == 1
    assert "401" in message
    assert "authentication failure" in message
    assert "not retried" in message


def test_forbidden_is_not_retried(scripted_endpoint):
    port, handler = scripted_endpoint
    handler.plan = [("status", 403, "forbidden")]

    with pytest.raises(LLMError, match="authentication failure"):
        _client(port).chat_text(system="s", user="u")

    assert len(handler.requests) == 1


def test_validation_error_is_not_retried(scripted_endpoint):
    port, handler = scripted_endpoint
    handler.plan = [("status", 422, "bad body")]

    with pytest.raises(LLMError) as excinfo:
        _client(port).chat_text(system="s", user="u")

    assert len(handler.requests) == 1
    assert "broken" in str(excinfo.value)
    assert "not retried" in str(excinfo.value)


def test_retry_budget_is_respected_for_a_permanently_slow_endpoint(scripted_endpoint):
    """Acceptance 4: retry forever is not allowed; the budget ends it."""
    port, handler = scripted_endpoint
    handler.plan = [("slow", 0.5)] * 50

    started = time.monotonic()
    with pytest.raises(LLMError) as excinfo:
        _client(port, timeout=0.05, budget=0.4).chat_text(system="s", user="u")
    elapsed = time.monotonic() - started

    message = str(excinfo.value)
    assert "busy" in message
    assert "gave up after" in message
    assert "retry budget 0.4s" in message
    assert elapsed >= 0.35
    assert elapsed < 2.0
    assert len(handler.requests) >= 2


def test_busy_status_then_success_retries(scripted_endpoint):
    port, handler = scripted_endpoint
    handler.plan = [("status", 503, "overloaded"), ("ok",)]

    assert _client(port).chat_text(system="s", user="u") == "stub reply"
    assert len(handler.requests) == 2


def test_rate_limit_then_success_retries(scripted_endpoint):
    port, handler = scripted_endpoint
    handler.plan = [("status", 429, "slow down"), ("ok",)]

    assert _client(port).chat_text(system="s", user="u") == "stub reply"
    assert len(handler.requests) == 2


def test_connection_reset_then_success_retries(scripted_endpoint):
    port, handler = scripted_endpoint
    handler.plan = [("reset",), ("ok",)]

    assert _client(port).chat_text(system="s", user="u") == "stub reply"
    assert len(handler.requests) == 2


def test_malformed_response_is_not_retried(scripted_endpoint):
    port, handler = scripted_endpoint
    handler.plan = [("status", 200, "this is not json")]

    with pytest.raises(LLMError) as excinfo:
        _client(port).chat_text(system="s", user="u")

    message = str(excinfo.value)
    assert "broken" in message
    assert "not retried" in message
    assert len(handler.requests) == 1


def test_retry_budget_resolves_from_config_then_env():
    nested = llm_settings_from_mapping(
        {"llm": {"base_url": "http://x/v1", "retry_budget_seconds": 45}}
    )
    assert nested.retry_budget_seconds == 45

    flat = llm_settings_from_mapping(
        {"llm_base_url": "http://x/v1", "llm_retry_budget_seconds": 75}
    )
    assert flat.retry_budget_seconds == 75

    from_env = llm_settings_from_mapping({}, environ={"LLM_RETRY_BUDGET_SECONDS": "90"})
    assert from_env.retry_budget_seconds == 90

    default = llm_settings_from_mapping({"llm": {"base_url": "http://x/v1"}}, environ={})
    assert default.retry_budget_seconds == 600
    assert default.timeout_seconds == 120
