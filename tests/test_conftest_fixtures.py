import json
import os
import threading
import time
import unittest
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import pytest
import requests

import orchestrator
from orchestrator.backends import ollama_client, ollama_endpoint


def test_fsync_is_stubbed_so_slow_disks_do_not_stall_the_suite():
    # A real fsync rejects an invalid descriptor; the autouse conftest stub
    # must accept it. See conftest.skip_fsync for why.
    os.fsync(-1)


def test_requests_cannot_reach_a_live_local_server():
    hits = []

    class Handler(BaseHTTPRequestHandler):

        def do_GET(self):
            hits.append(self.path)
            body = json.dumps({"models": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        assert orchestrator.backends.ollama_endpoint.available(url) is False
        with pytest.raises(requests.ConnectionError):
            requests.get(url + "/api/tags", timeout=2)
    finally:
        server.shutdown()
        server.server_close()
    assert hits == []


@contextmanager
def _live_local_server(responses=None):
    hits = []
    payloads = responses or {}

    class Handler(BaseHTTPRequestHandler):

        def _respond(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            hits.append((self.command, self.path))
            body = json.dumps(payloads.get(self.path, {"models": []})).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._respond()

        def do_POST(self):
            self._respond()

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", hits
    finally:
        server.shutdown()
        server.server_close()


def test_requests_blocks_post_sessions_fresh_adapters_and_https_while_urllib_works():
    with _live_local_server() as (url, hits):
        with pytest.raises(requests.ConnectionError):
            requests.post(f"{url}/v1/systemone", json={"model": "d3:4b"}, timeout=2)

        with requests.Session() as session:
            with pytest.raises(requests.ConnectionError):
                session.post(f"{url}/api/chat", json={"model": "m"}, timeout=2)
            # A freshly mounted HTTPAdapter must still inherit the blocked transport.
            session.mount("http://", requests.adapters.HTTPAdapter())
            with pytest.raises(requests.ConnectionError):
                session.get(f"{url}/api/tags", timeout=2)

        with pytest.raises(requests.ConnectionError):
            requests.get("https://127.0.0.1:1/api/tags", timeout=2)

        assert hits == []

        # GUI real-server tests use urllib/http.client and must remain unaffected.
        with urllib.request.urlopen(f"{url}/api/tags", timeout=2) as response:
            assert response.status == 200
            assert json.loads(response.read().decode()) == {"models": []}
        assert hits == [("GET", "/api/tags")]


def test_router_and_endpoint_resolve_stay_offline_with_live_local_server(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_url"] = "auto"
    monkeypatch.setattr(ollama_endpoint, "get_windows_host_ip", lambda: "127.0.0.1")
    with pytest.raises(requests.ConnectionError):
        ollama_endpoint.resolve(app)

    responses = {
        "/api/tags": {"models": [{"name": "d3:4b"}]},
        "/v1/systemone": {"choices": {"selected_model": ["agy", "codex"]}},
    }
    with _live_local_server(responses) as (url, hits):
        app.config["ollama_url"] = url
        app.config["role_model_routes"]["reviewer"] = [
            ["codex", "gpt-5.6-sol"],
            ["agy", "Gemini 3.5 Flash (Medium)"],
        ]
        codex = Mock(return_value="codex ok")
        agy = Mock(return_value="agy ok")
        monkeypatch.setattr(app, "call_codex", codex)
        monkeypatch.setattr(app, "call_agy", agy)

        # Uncached path: discovery GET /api/tags is blocked, static order stays intact.
        assert app.call_agent("reviewer", "prompt") == "codex ok"
        # Cached path: router POST /v1/systemone is blocked, static order stays intact.
        app._ollama_chat_models_cache = (time.monotonic(), frozenset({"d3:4b"}), {})
        assert app.call_agent("reviewer", "prompt") == "codex ok"

        assert codex.call_count == 2
        agy.assert_not_called()
        assert hits == []


def test_upper_layer_requests_mocks_are_not_blocked_by_conftest(monkeypatch):
    with _live_local_server() as (url, hits):
        fake_get = Mock(return_value=Mock(status_code=200))
        monkeypatch.setattr(requests, "get", fake_get)
        assert requests.get(f"{url}/api/tags", timeout=2).status_code == 200
        fake_get.assert_called_once()

        fake_post = Mock(return_value=Mock(status_code=200))
        monkeypatch.setattr(ollama_client.requests, "post", fake_post)
        assert (
            ollama_client.requests.post(
                f"{url}/api/chat", json={}, timeout=2
            ).status_code
            == 200
        )
        fake_post.assert_called_once()

        fake_session_request = Mock(return_value=Mock(status_code=200))
        monkeypatch.setattr(requests.sessions.Session, "request", fake_session_request)
        with requests.Session() as session:
            assert (
                session.request("POST", f"{url}/v1/systemone", timeout=2).status_code
                == 200
            )
        fake_session_request.assert_called_once()

        assert hits == []


class TestBlockRealHttpInUnittestCase(unittest.TestCase):

    def test_unittest_testcase_cannot_reach_live_local_server(self):
        with _live_local_server() as (url, hits):
            with self.assertRaises(requests.ConnectionError):
                requests.get(f"{url}/api/tags", timeout=2)
            self.assertEqual(hits, [])
