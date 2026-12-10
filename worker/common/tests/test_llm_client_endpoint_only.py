"""Endpoint-only LLM config: the endpoint serves the model, we never pin one."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from worker.common.llm_client import LLMClient, LLMSettings, LLMError


class _StubHandler(BaseHTTPRequestHandler):
    bodies: list[dict] = []
    reply = "stub reply"

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        type(self).bodies.append(body)
        if body.get("response_format", {}).get("type") == "json_object":
            content = '{"ok": true}'
        else:
            content = self.reply
        payload = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def stub_endpoint():
    _StubHandler.bodies = []
    server = HTTPServer(("127.0.0.1", 0), _StubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", _StubHandler.bodies
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_llm_client_with_empty_model_does_not_raise(stub_endpoint):
    base_url, _ = stub_endpoint
    client = LLMClient(LLMSettings(base_url=base_url, model=""))
    assert client.settings.model == ""


def test_chat_text_without_model_uses_endpoint_and_omits_model(stub_endpoint):
    base_url, bodies = stub_endpoint
    client = LLMClient(LLMSettings(base_url=base_url, model=""))
    assert client.chat_text(system="s", user="u") == "stub reply"
    assert len(bodies) == 1
    assert "model" not in bodies[0]
    assert bodies[0]["messages"][1]["content"] == "u"


def test_chat_json_without_model_uses_endpoint_and_omits_model(stub_endpoint):
    base_url, bodies = stub_endpoint
    client = LLMClient(LLMSettings(base_url=base_url, model=""))
    assert client.chat_json(system="s", user="u") == {"ok": True}
    assert len(bodies) == 1
    assert "model" not in bodies[0]
    assert bodies[0]["response_format"] == {"type": "json_object"}


def test_missing_base_url_is_still_rejected(stub_endpoint):
    _, bodies = stub_endpoint
    client = LLMClient(LLMSettings(base_url="", model=""))
    with pytest.raises(LLMError, match="LLM_BASE_URL is not set"):
        client.chat_text(system="s", user="u")
    with pytest.raises(LLMError, match="LLM_BASE_URL is not set"):
        client.chat_json(system="s", user="u")
    assert bodies == []
