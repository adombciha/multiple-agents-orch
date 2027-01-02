"""Local-only HTTP server entry point for the Chairman GUI."""

from __future__ import annotations

import argparse
import json
import secrets
from collections.abc import Mapping
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from orchestrator.cli.gui_service import GuiService
from orchestrator.cli.gui_view import _json_bytes, render_page

HOST = "127.0.0.1"


class _GuiHTTPServer(ThreadingHTTPServer):
    service: GuiService


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "OrchestratorGUI/1.0"

    @property
    def _gui_server(self) -> _GuiHTTPServer:
        return cast(_GuiHTTPServer, self.server)

    @property
    def service(self) -> GuiService:
        return self._gui_server.service

    def _origin_allowed(self) -> bool:
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin", "")
        port = self._gui_server.server_port
        expected_host = f"127.0.0.1:{port}"
        expected_origin = f"http://127.0.0.1:{port}"
        fetch_site = self.headers.get("Sec-Fetch-Site", "")
        if host != expected_host:
            return False
        if fetch_site and fetch_site not in {"same-origin", "same-site", "none"}:
            return False
        if self.command == "POST":
            return origin == expected_origin
        return not origin or origin == expected_origin

    def _csrf_allowed(self) -> bool:
        if self.command != "POST":
            return True
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        session = cookie.get("gui_csrf")
        return bool(
            session
            and secrets.compare_digest(session.value, self.service.csrf_token)
            and secrets.compare_digest(
                self.headers.get("X-CSRF-Token", ""), self.service.csrf_token
            )
        )

    def _security_check(self) -> bool:
        if self.command not in {"GET", "HEAD", "POST"} or not self._origin_allowed():
            self._send_json({"error": "Request rejected."}, HTTPStatus.FORBIDDEN)
            return False
        if not self._csrf_allowed():
            self._send_json({"error": "CSRF validation failed."}, HTTPStatus.FORBIDDEN)
            return False
        return True

    def _send_json(self, value: object, status: HTTPStatus = HTTPStatus.OK) -> None:
        payload = _json_bytes(value)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise ValueError("Invalid request length.") from error
        if length < 0 or length > 256 * 1024:
            raise ValueError("Request body is too large.")
        raw = self.rfile.read(length)
        value = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(value, dict):
            raise ValueError("JSON object required.")
        return value

    def _result(self, value: Mapping[str, Any]) -> dict[str, Any]:
        result = dict(value)
        result["csrf"] = self.service.csrf_token
        return result

    def do_GET(self) -> None:
        if not self._security_check():
            return
        path = urlsplit(self.path).path
        if path == "/":
            status = self._result(self.service.status())
            body = render_page(status).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", self._cookie())
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return
        if path == "/api/status":
            self._send_json(self._result(self.service.status()))
            return
        self._send_json({"error": "Not found."}, HTTPStatus.NOT_FOUND)

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        if not self._security_check():
            return
        path = urlsplit(self.path).path
        if path not in {
            "/api/task",
            "/api/stop",
            "/api/cancel-model",
            "/api/continue",
            "/api/approve",
            "/api/review",
            "/api/acceptance",
            "/api/reset",
            "/api/reject",
            "/api/deliver",
        }:
            self._send_json({"error": "Not found."}, HTTPStatus.NOT_FOUND)
            return
        try:
            body = self._read_json()
            if path == "/api/task":
                result = self.service._new_task(str(body.get("prompt", "")))
            elif path == "/api/stop":
                result = self.service.stop()
            elif path == "/api/cancel-model":
                result = self.service.cancel_model()
            elif path == "/api/continue":
                clear = body.get("clear_route_failures", False)
                if not isinstance(clear, bool):
                    raise ValueError("clear_route_failures must be a boolean.")
                result = (
                    self.service.continue_task(clear_route_failures=True)
                    if clear
                    else self.service.continue_task()
                )
            elif path == "/api/approve":
                result = self.service.approve()
            elif path == "/api/review":
                decision = str(body.get("decision", ""))
                if "reason" in body:
                    if not isinstance(body["reason"], str):
                        raise ValueError("Plan feedback must be text.")
                    result = self.service.review(decision, plan_feedback=body["reason"])
                elif decision == "accept-existing":
                    result = self.service.review(
                        decision, str(body.get("snapshot_id", ""))
                    )
                else:
                    result = self.service.review(decision)
            elif path == "/api/acceptance":
                action, snapshot_id, status, reason = (
                    body.get(key, "")
                    for key in ("action", "snapshot_id", "status", "reason")
                )
                criterion_ids = body.get("criterion_ids")
                if (
                    any(
                        not isinstance(value, str)
                        for value in (action, snapshot_id, status, reason)
                    )
                    or not isinstance(criterion_ids, list)
                    or len(criterion_ids) > 30
                    or any(
                        not isinstance(criterion_id, str)
                        for criterion_id in criterion_ids
                    )
                ):
                    raise ValueError(
                        "Acceptance actions require text and a list of criterion IDs."
                    )
                result = self.service.acceptance_action(
                    action,
                    snapshot_id,
                    criterion_ids=criterion_ids,
                    status=status,
                    reason=reason,
                )
            elif path == "/api/reset":
                result = self.service.reset()
            elif path == "/api/reject":
                result = self.service.reset(keep_request=True)
            else:
                confirm = body.get("confirm", False)
                reason = body.get("reason", "")
                if (
                    not isinstance(confirm, bool)
                    or not isinstance(reason, str)
                    or (reason and not confirm)
                ):
                    raise ValueError(
                        "A delivery reason requires explicit confirmation."
                    )
                result = self.service.delivery(
                    confirm,
                    body.get("snapshot_id"),
                    **({"acceptance_reason": reason} if reason else {}),
                )
            self._send_json(self._result(result))
        except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as error:
            self._send_json({"error": str(error)}, HTTPStatus.CONFLICT)

    def _cookie(self) -> str:
        return (
            f"gui_csrf={self.service.csrf_token}; Path=/; HttpOnly; " "SameSite=Strict"
        )

    def log_message(self, format: str, *args: object) -> None:
        return


def serve(workspace: Path | str, port: int = 8765) -> None:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    service = GuiService(Path(workspace))
    server = ThreadingHTTPServer((HOST, port), RequestHandler)
    setattr(server, "service", service)
    print(f"Orchestrator GUI listening on http://{HOST}:{port}")
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Local orchestrator web GUI")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        raise SystemExit("port must be between 1 and 65535")
    serve(args.workspace, args.port)
