import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

import orchestrator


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
        assert orchestrator.core.ollama_endpoint.available(url) is False
        with pytest.raises(requests.ConnectionError):
            requests.get(url + "/api/tags", timeout=2)
    finally:
        server.shutdown()
        server.server_close()
    assert hits == []
