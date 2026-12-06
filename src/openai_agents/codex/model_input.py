"""Edit the main agent's next model request without changing saved history.

Pass `call_model_input_filter` to `agent.run()`, `agent.stream()`, or
`agent.session()`. The function receives `ModelInputData` directly and
returns it or a replacement. It can be async.

This filter asks for Celsius when the last input item is a tool result
ending in ` °F`. A direct call returns text. In Code Mode, the reading
can be in the last item of a list. A retry gets the same note.

Set `OPENAI_MODEL` to your model ID and run this in an async context.

```python
import os

from openai_agents.codex import Agent, function_tool
from openai_agents.codex.model_input import ModelInputData

@function_tool
def read_temperature() -> str:
    return "77 °F"

def use_celsius(data: ModelInputData) -> ModelInputData:
    reading = data.input[-1].get("output") if data.input else None
    if isinstance(reading, list) and reading:
        reading = reading[-1].get("text")
    if isinstance(reading, str) and reading.endswith(" °F"):
        data.input.append({"role": "user", "content": "Report the temperature in Celsius."})
    return data

agent = Agent(model=os.environ["OPENAI_MODEL"], tools=[read_temperature])
result = await agent.run("Read the temperature.", call_model_input_filter=use_celsius)
```

`instructions` holds the base prompt. Set it to `None` to omit it.
`input` includes the other messages, tool calls, results and runtime context.
Keep related items together. The next request starts from the original history
and includes new model output, which can reflect an edit. The SDK saves neither
the edits nor the function. Supply the filter again when resuming.

Use trusted Python code. A filter can read and change what the model sees.
It cannot redact stored conversations or control tool access. It does not
run on requests from native children, Guardian or separate agent runs.

Filtered sessions use a private, authenticated HTTP listener on 127.0.0.1
and stream full Responses requests to the configured provider. They do not
use WebSocket continuations. If you use an HTTP proxy, include 127.0.0.1
in NO_PROXY. Managed network routing is unsupported. Each request attempt
can call the filter. Failure to filter stops that request.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import secrets
from collections.abc import Awaitable, Callable
from typing import Any

import h11
import httpx2

from openai_agents.classic.run_config import ModelInputData
from openai_agents.codex.provider import ModelProvider

__all__ = ["CallModelInputFilter", "ModelInputData"]

CallModelInputFilter = Callable[[ModelInputData], ModelInputData | Awaitable[ModelInputData]]


async def _edit(body: dict[str, Any], callback: CallModelInputFilter) -> None:
    items = body["input"]
    instructions = body.get("instructions")
    base = None
    # Some models receive base instructions as a tagged developer message.
    # Preserve its original position and metadata, including on an identity filter.
    for index, item in enumerate(items):
        if item.get("role") == "developer" and item.get(
            "internal_chat_message_metadata_passthrough", {}
        ).get("content_item_kinds") == ["model.base_instructions"]:
            base = items.pop(index)
            instructions = base["content"][0]["text"]
            break

    result = callback(ModelInputData(input=items, instructions=instructions))
    if inspect.isawaitable(result):
        result = await result
    if not isinstance(result, ModelInputData) or not isinstance(result.input, list):
        raise TypeError("Expected ModelInputData")
    if result.instructions is not None and not isinstance(result.instructions, str):
        raise TypeError("Expected text or None for instructions")

    body["input"] = list(result.input)
    if base is not None:
        if result.instructions is not None:
            base["content"][0]["text"] = result.instructions
            body["input"].insert(index, base)
    elif result.instructions is not None:
        body["instructions"] = result.instructions
    else:
        body.pop("instructions", None)


class _FilteredRequests:
    """A session-private HTTP endpoint. Only the provider receives its real key."""

    def __init__(self, callback: CallModelInputFilter, provider: ModelProvider | None) -> None:
        self.callback = callback
        self.thread_id: str | None = None
        self.token = secrets.token_urlsafe(32)
        self.tasks: dict[asyncio.StreamWriter, asyncio.Task[None]] = {}
        self.root: dict[asyncio.StreamWriter, asyncio.Task[None]] = {}
        self.server: asyncio.Server
        self.headers: dict[str, str] = {}
        if provider is None:
            provider = ModelProvider(
                base_url=os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1",
                api_key=os.getenv("OPENAI_API_KEY", ""),
            )
            for key, header in (
                ("OPENAI_ORGANIZATION", "openai-organization"),
                ("OPENAI_PROJECT", "openai-project"),
            ):
                if value := os.getenv(key):
                    self.headers[header] = value
        self.url = provider.base_url.rstrip("/") + "/responses"
        self.headers["authorization"] = "Bearer " + provider.api_key

    @classmethod
    async def open(
        cls, callback: CallModelInputFilter, provider: ModelProvider | None
    ) -> _FilteredRequests:
        # Never route a private loopback request through an ambient HTTP proxy.
        if any(os.getenv(key) for key in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY")):
            bypass = [os.environ[key] for key in ("NO_PROXY", "no_proxy") if key in os.environ]
            if not bypass or any(
                not {"*", "127.0.0.1"}.intersection(value.split(",")) for value in bypass
            ):
                raise ValueError("A model input filter requires 127.0.0.1 in NO_PROXY")
        relay = cls(callback, provider)
        relay.server = await asyncio.start_server(relay._accept, "127.0.0.1", 0)
        return relay

    @property
    def connection(self) -> dict[str, Any]:
        port = self.server.sockets[0].getsockname()[1]
        return {
            "base_url": f"http://127.0.0.1:{port}/v1",
            "api_key": self.token,
            "input_filter": True,
        }

    async def close(self) -> None:
        self.server.close()
        await self._drain(list(self.tasks))
        await self.server.wait_closed()

    async def interrupt(self) -> None:
        await self._drain(list(self.root))

    def interrupt_from_filter(self) -> bool:
        for writer, task in self.root.items():
            if task is asyncio.current_task():
                writer.close()
                return True
        return False

    async def _drain(self, writers: list[asyncio.StreamWriter]) -> None:
        for writer in writers:
            writer.close()
        await asyncio.gather(*(self.tasks[w] for w in writers), return_exceptions=True)

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not self.server.is_serving():
            writer.close()
            return
        self.tasks[writer] = asyncio.create_task(self._respond(reader, writer))

    async def _respond(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = h11.Connection(h11.SERVER)
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            conn.receive_data(head)
            request = conn.next_event()
            if not isinstance(request, h11.Request):
                return
            headers = dict(request.headers)
            if (
                request.method != b"POST"
                or request.target != b"/v1/responses"
                or b"transfer-encoding" in headers
                or not secrets.compare_digest(
                    headers.get(b"authorization", b""), b"Bearer " + self.token.encode()
                )
            ):
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            length = int(headers.get(b"content-length", b"0"))
            if not 0 < length <= 128 * 1024 * 1024:
                raise ValueError("Unsupported request size")
            raw = await asyncio.wait_for(reader.readexactly(length), 30)
            body = json.loads(raw)
            metadata = body["client_metadata"]
            main_thread = metadata["thread_id"] == self.thread_id
            if not main_thread and not metadata.get("x-openai-subagent"):
                raise ValueError("Unrecognized model request")
            # If Codex drops the request, cancel the filter and the provider stream.
            send = asyncio.create_task(self._forward(conn, writer, headers, body, main_thread))
            if main_thread:
                self.root[writer] = send
            closed = asyncio.create_task(reader.read(1))
            try:
                await asyncio.wait((closed, send), return_when=asyncio.FIRST_COMPLETED)
                if send.done():
                    await send
            finally:
                if not send.done():
                    writer.close()
                    send.cancel()
                closed.cancel()
                await asyncio.gather(send, closed, return_exceptions=True)
        except (Exception, asyncio.CancelledError):
            # Callback exceptions may contain private data. Never forward the original
            # input on failure or copy the error into the transcript or access logs.
            if conn.our_state is h11.SEND_RESPONSE and not writer.is_closing():
                writer.write(
                    b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\n"
                    b"Connection: close\r\n\r\n"
                    b'{"error":{"message":"The model input filter could not send this request."}}'
                )
        finally:
            writer.close()
            self.root.pop(writer, None)
            self.tasks.pop(writer, None)

    async def _forward(
        self,
        conn: h11.Connection,
        writer: asyncio.StreamWriter,
        headers: dict[bytes, bytes],
        body: dict[str, Any],
        main_thread: bool,
    ) -> None:
        if body.get("previous_response_id") or body.get("store") is not False:
            raise ValueError("Expected a complete stateless request")
        if main_thread:
            # Register this task before entering application code, even under
            # an eager task factory.
            await asyncio.sleep(0)
            await _edit(body, self.callback)
            if writer.is_closing():
                return
        upstream = {
            k.decode("ascii"): v.decode("ascii")
            for k, v in headers.items()
            if k.startswith(b"x-codex-")
            or k in {b"user-agent", b"originator", b"openai-beta", b"session_id"}
        }
        upstream.update(self.headers)
        async with (
            httpx2.AsyncClient(
                timeout=300, trust_env=self.url.lower().startswith("https:")
            ) as client,
            client.stream("POST", self.url, headers=upstream, json=body) as response,
        ):
            if response.is_redirect:
                raise ValueError("Redirects are disabled")
            reply_headers = [
                (k, v)
                for k, v in response.headers.raw
                if k.lower() in {b"content-type", b"retry-after", b"openai-model"}
                or k.lower().startswith(b"x-")
            ]
            reply_headers.append((b"connection", b"close"))
            writer.write(
                conn.send(h11.Response(status_code=response.status_code, headers=reply_headers))
            )
            async for chunk in response.aiter_bytes():
                writer.write(conn.send(h11.Data(data=chunk)))
                await writer.drain()
            writer.write(conn.send(h11.EndOfMessage()))
