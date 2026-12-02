"""A scripted, loopback-only Responses API for offline development tests.

The context temporarily replaces process-wide environment variables. Run these
tests in an isolated process without other concurrent SDK work. Only synthetic
credentials and requests should be used with this helper.
"""

import json
import os
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

JsonObject = dict[str, Any]


class MockModel:
    """Queue one response per model request and inspect the received JSON bodies."""

    def __init__(self) -> None:
        self.requests: list[JsonObject] = []
        self._replies: deque[bytes] = deque()
        self._errors: list[str] = []
        self._sequence = 0
        self._child: MockModel | None = None

    def subagent(self) -> "MockModel":
        """Script child requests separately when parent and child run concurrently."""
        if self._child is None:
            self._child = MockModel()
        return self._child

    def reply(self, text: str) -> None:
        """Script a final assistant message."""
        self.respond(
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }
        )

    def call(self, name: str, arguments: JsonObject, *, call_id: str | None = None) -> None:
        """Script a function call. Queue a subsequent response for the tool result."""
        self.respond(
            {
                "type": "function_call",
                "call_id": call_id or f"call_{self._sequence + 1}",
                "name": name,
                "arguments": json.dumps(arguments),
            }
        )

    def respond(self, *items: JsonObject) -> None:
        """Script one completed response with arbitrary Responses API output items."""
        response = {"id": f"resp_{self._sequence + 1}"}
        events: list[JsonObject] = [{"type": "response.created", "response": response}]
        for index, item in enumerate(items):
            events.append(
                {
                    "type": "response.output_item.done",
                    "output_index": index,
                    "item": {"id": f"item_{self._sequence + 1}_{index}", **item},
                }
            )
        events.append(
            {
                "type": "response.completed",
                "response": {
                    **response,
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                },
            }
        )
        self.events(*events)

    def events(self, *events: JsonObject) -> None:
        """Script a raw SSE stream, e.g. a response.failed event."""
        self._replies.append(
            "".join(
                f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
            ).encode()
        )
        self._sequence += 1

    def assert_finished(self) -> None:
        if self._child:
            self._child.assert_finished()
        if self._errors:
            raise AssertionError("; ".join(self._errors))
        if self._replies:
            raise AssertionError(f"{len(self._replies)} scripted model replies were unused")


def _handler(model: MockModel) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 5

        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            # Codex tries WebSockets first. 426 switches it directly to HTTP/SSE.
            if self.headers.get("Upgrade", "").lower() == "websocket":
                self.send_error(426)
            elif urlsplit(self.path).path == "/v1/models":
                self.respond(200, "application/json", b'{"models":[]}')
            else:
                self.send_error(404)

        def do_POST(self) -> None:
            if urlsplit(self.path).path != "/v1/responses" or not self.path.startswith("/"):
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0:
                    raise ValueError("expected a request body")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("expected a JSON object")
            except ValueError as error:
                self.reject(f"Invalid model request: {error}")
                return
            model.requests.append(body)
            script = model
            if model._child and body.get("client_metadata", {}).get("x-openai-subagent"):
                script = model._child
                script.requests.append(body)
            if not script._replies:
                self.reject(f"No scripted reply for model request #{len(model.requests)}")
                return
            self.respond(200, "text/event-stream", script._replies.popleft())

        def reject(self, message: str) -> None:
            model._errors.append(message)
            self.respond(
                400, "application/json", json.dumps({"error": {"message": message}}).encode()
            )

        def respond(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    return Handler


@contextmanager
def mock_responses(root: Path) -> Iterator[MockModel]:
    """Route sessions opened in this scope to an isolated model script."""
    root = root.resolve()
    user_dir = root / "user"
    codex_dir = user_dir / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = root / "tmp"
    temp_dir.mkdir(exist_ok=True)
    model = MockModel()
    with HTTPServer(("127.0.0.1", 0), _handler(model)) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}"
        # Start from a small environment so credentials, remote executors and local
        # skills don't depend on the developer's machine. The server can't forward traffic.
        env = {
            key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ
        }
        env.update(
            {
                "HOME": str(user_dir),
                "USERPROFILE": str(user_dir),
                "CODEX_HOME": str(codex_dir),
                "TMPDIR": str(temp_dir),
                "OPENAI_API_KEY": "mock-api-key",
                "CODEX_API_KEY": "mock-api-key",
                "OPENAI_BASE_URL": f"{endpoint}/v1",
                "HTTP_PROXY": endpoint,
                "HTTPS_PROXY": endpoint,
                "ALL_PROXY": endpoint,
                "NO_PROXY": "127.0.0.1",
            }
        )
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, env, clear=True):
                yield model
        finally:
            server.shutdown()
            thread.join()
    model.assert_finished()
