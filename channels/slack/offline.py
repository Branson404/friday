"""Loopback HTTP adapter for exercising the Slack channel without Slack."""

from __future__ import annotations

import json
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .transport import LOGGER

MAX_REQUEST = 256 * 1024


def injection_server(
    port: int, inject: Callable[[dict[str, Any]], bool], outbox: Callable[[], list[dict]]
) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            self.request.settimeout(5)
            super().setup()

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            if self.path == "/outbox":
                self.respond(200, outbox())
            else:
                self.respond(404, {"error": "Unknown endpoint"})

        def do_POST(self) -> None:
            if self.path != "/inject":
                self.respond(404, {"error": "Unknown endpoint"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_REQUEST:
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
            except (UnicodeError, ValueError, TimeoutError):
                self.respond(400, {"error": "Expected a JSON object"})
                return
            self.respond(200, {"accepted": inject(body)})

        def respond(self, status: int, data: Any) -> None:
            encoded = json.dumps(data, ensure_ascii=True).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    class Server(ThreadingHTTPServer):
        def handle_error(self, request: Any, client_address: Any) -> None:
            LOGGER.warning("Offline HTTP request failed")

    return Server(("127.0.0.1", port), Handler)
