"""Forward filtered Responses requests for one live session."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from copy import deepcopy
from typing import Any
from uuid import uuid4

import h11
import httpx2

from openai_agents.codex._remote_history import _MAX_REQUEST_BYTES, RemoteHistory
from openai_agents.codex.chat_completions import ChatCompletionsProvider
from openai_agents.codex.hooks import ModelRequest, ToolArgumentsDelta
from openai_agents.codex.model_input import ModelInput, ModelInputFilter
from openai_agents.codex.provider import CallbackProvider, ResponsesProvider


def _send_error(
    conn: h11.Connection, writer: asyncio.StreamWriter, status: int, message: str
) -> None:
    if conn.our_state is not h11.SEND_RESPONSE or writer.is_closing():
        return
    body = json.dumps({"error": {"message": message}}).encode()
    headers = [
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
        ("Connection", "close"),
    ]
    writer.write(conn.send(h11.Response(status_code=status, headers=headers)))
    writer.write(conn.send(h11.Data(data=body)))
    writer.write(conn.send(h11.EndOfMessage()))


async def _edit(body: dict[str, Any], callback: ModelInputFilter | None) -> ModelInput:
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

    data = ModelInput(
        input=items,
        instructions=instructions,
        prompt_cache_options=body.get("prompt_cache_options"),
    )
    original = deepcopy(items) if body.get("store") and callback is not None else None
    result = callback(data) if callback is not None else data
    if inspect.isawaitable(result):
        result = await result
    if not isinstance(result, ModelInput) or not isinstance(result.input, list):
        raise TypeError("Expected ModelInput")
    if result.instructions is not None and not isinstance(result.instructions, str):
        raise TypeError("Expected text or None for instructions")

    if original is not None:
        # Detach the request from references a filter may retain while hooks run.
        result = deepcopy(result)
        RemoteHistory.validate_edits(original, result.input)
    if result.prompt_cache_options is not None:
        body["prompt_cache_options"] = result.prompt_cache_options
    body["input"] = list(result.input)
    if base is not None:
        if result.instructions is not None:
            base["content"][0]["text"] = result.instructions
            body["input"].insert(index, base)
    elif result.instructions is not None:
        body["instructions"] = result.instructions
    else:
        body.pop("instructions", None)
    return result


class _FilteredRequests:
    """A session-private HTTP endpoint. Only the provider receives its real key."""

    def __init__(
        self,
        callback: ModelInputFilter | None,
        provider: ResponsesProvider | CallbackProvider | None,
    ) -> None:
        self.callback = callback
        self.history: RemoteHistory | None = None
        self.observe: Callable[[str, ModelRequest], Awaitable[None]] | None = None
        self.observe_arguments: Callable[[ToolArgumentsDelta], Awaitable[None]] | None = None
        self.thread_id: str | None = None
        self.token = secrets.token_urlsafe(32)
        self.tasks: dict[asyncio.StreamWriter, asyncio.Task[None]] = {}
        self.root: dict[asyncio.StreamWriter, asyncio.Task[None]] = {}
        self.server: asyncio.Server
        self.routes: dict[bytes, _ProviderRoute] = {}
        self._register(provider)

    @classmethod
    async def open(
        cls,
        callback: ModelInputFilter | None,
        provider: ResponsesProvider | CallbackProvider | None,
    ) -> _FilteredRequests:
        # Never route a private loopback request through an ambient HTTP proxy.
        if any(os.getenv(key) for key in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY")):
            bypass = [os.environ[key] for key in ("NO_PROXY", "no_proxy") if key in os.environ]
            if not bypass or any(
                not {"*", "127.0.0.1"}.intersection(value.split(",")) for value in bypass
            ):
                raise ValueError(
                    "Model input filters and model hooks require 127.0.0.1 in NO_PROXY"
                )
        relay = cls(callback, provider)
        relay.server = await asyncio.start_server(relay._accept, "127.0.0.1", 0)
        return relay

    def _register(self, provider: ResponsesProvider | CallbackProvider | None) -> bytes:
        for path, route in self.routes.items():
            if route.provider is provider:
                return path
        path = (
            b"/v1/responses"
            if not self.routes
            else b"/v1/" + secrets.token_urlsafe(24).encode() + b"/responses"
        )
        route = _ProviderRoute(provider)
        self.routes[path] = route
        return path

    def connection_for(
        self, provider: ResponsesProvider | CallbackProvider | None
    ) -> dict[str, Any]:
        path = self._register(provider)
        port = self.server.sockets[0].getsockname()[1]
        return {
            "base_url": f"http://127.0.0.1:{port}" + path.removesuffix(b"/responses").decode(),
            "api_key": self.token,
            "input_filter": True,
        }

    @property
    def connection(self) -> dict[str, Any]:
        return self.connection_for(next(iter(self.routes.values())).provider)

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
        route = None
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            conn.receive_data(head)
            request = conn.next_event()
            if not isinstance(request, h11.Request):
                return
            headers = dict(request.headers)
            route = self.routes.get(request.target)
            if (
                request.method != b"POST"
                or route is None
                or b"transfer-encoding" in headers
                or not secrets.compare_digest(
                    headers.get(b"authorization", b""), b"Bearer " + self.token.encode()
                )
            ):
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            length = int(headers.get(b"content-length", b"0"))
            if length > _MAX_REQUEST_BYTES:
                _send_error(conn, writer, 413, "The model request exceeds 16 MiB.")
                return
            if length <= 0:
                raise ValueError("Unsupported request size")
            body = json.loads(await asyncio.wait_for(reader.readexactly(length), 30))
            metadata = body["client_metadata"]
            main_thread = metadata["thread_id"] == self.thread_id
            if not main_thread and not metadata.get("x-openai-subagent"):
                raise ValueError("Unrecognized model request")
            # If Codex drops the request, cancel the filter and the provider stream.
            send = asyncio.create_task(
                self._forward(conn, writer, headers, body, main_thread, route)
            )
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
            message = (
                "The model provider could not send this request."
                if route is not None and route.adapter is not None
                else "The model input filter could not send this request."
            )
            _send_error(conn, writer, 400, message)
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
        route: _ProviderRoute,
    ) -> None:
        arguments = None
        if body.get("previous_response_id") or body.get("store") is not False:
            raise ValueError("Expected a complete stateless request")
        provider = route.provider
        if isinstance(provider, ResponsesProvider):
            if provider.parallel_tool_calls is not None:
                body["parallel_tool_calls"] = provider.parallel_tool_calls
            if provider.verbosity is not None:
                body.setdefault("text", {})["verbosity"] = provider.verbosity
            if provider.prompt_cache_retention is not None:
                body["prompt_cache_retention"] = provider.prompt_cache_retention
        if main_thread:
            # Register this task before entering application code, even under
            # an eager task factory.
            await asyncio.sleep(0)
            metadata = body["client_metadata"]
            generation = metadata.pop("agents_sdk_generation", None)
            if self.history is not None:
                try:
                    self.history.prepare(body, generation)
                except ValueError:
                    _send_error(
                        conn,
                        writer,
                        400,
                        "Cannot confirm OpenAI history. Check stored items before retrying.",
                    )
                    return
            data = await _edit(body, self.callback)
            if (
                (self.observe is not None or self.observe_arguments is not None)
                and generation is not None
                and not writer.is_closing()
            ):
                request = ModelRequest(
                    request_id=uuid4().hex,
                    thread_id=metadata["thread_id"],
                    turn_id=metadata["turn_id"],
                    model=body["model"],
                    instructions=data.instructions,
                    input=data.input,
                    tools=body.get("tools", []),
                    request_options={
                        key: body[key]
                        for key in (
                            "prompt_cache_key",
                            "prompt_cache_retention",
                            "prompt_cache_options",
                            "reasoning",
                            "text",
                            "max_output_tokens",
                            "temperature",
                            "top_p",
                            "tool_choice",
                            "parallel_tool_calls",
                            "include",
                            "service_tier",
                            "store",
                            "stream",
                            "stream_options",
                            "truncation",
                        )
                        if key in body
                    },
                )
                if self.observe_arguments is not None:
                    from openai_agents.codex._tool_arguments import _ToolArgumentsObserver

                    arguments = _ToolArgumentsObserver(
                        request,
                        self.observe_arguments,
                        chat_completions=isinstance(route.provider, ChatCompletionsProvider),
                    )
                if self.observe is not None:
                    await self.observe(generation, request)
            if writer.is_closing():
                return
        await route.forward(conn, writer, headers, body, arguments)


class _ProviderRoute:
    """Capture a trusted provider without exposing its credentials to native code."""

    def __init__(self, provider: ResponsesProvider | CallbackProvider | None) -> None:
        self.provider = provider
        self.headers: dict[str, str] = {}
        self.adapter = provider.adapter if isinstance(provider, CallbackProvider) else None
        if isinstance(provider, CallbackProvider):
            return
        if provider is None:
            provider = ResponsesProvider(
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

    async def forward(
        self,
        conn: h11.Connection,
        writer: asyncio.StreamWriter,
        headers: dict[bytes, bytes],
        body: dict[str, Any],
        observe_arguments: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        if self.adapter is not None:
            if (
                body.get("store") is not False
                or body.get("previous_response_id")
                or body.get("conversation")
            ):
                _send_error(
                    conn,
                    writer,
                    400,
                    "Callback and Chat Completions providers require client-managed history. "
                    "Omit the remote history ID or use a Responses endpoint.",
                )
                return
            events = self.adapter(body)
            try:
                async for event in events:
                    # Encode before sending headers so invalid first events fail closed.
                    payload = json.dumps(event, allow_nan=False).encode()
                    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                        raise TypeError("Expected a Responses event dictionary")
                    if observe_arguments is not None:
                        await observe_arguments(event)
                    if conn.our_state is h11.SEND_RESPONSE:
                        writer.write(
                            conn.send(
                                h11.Response(
                                    status_code=200,
                                    headers=[
                                        ("content-type", "text/event-stream"),
                                        ("connection", "close"),
                                    ],
                                )
                            )
                        )
                    writer.write(conn.send(h11.Data(data=b"data: " + payload + b"\n\n")))
                    await writer.drain()
                if conn.our_state is h11.SEND_BODY:
                    writer.write(conn.send(h11.EndOfMessage()))
                else:
                    raise ValueError("The model adapter returned no events")
            finally:
                close = getattr(events, "aclose", None)
                if close is not None:
                    await close()
            return
        upstream = {
            k.decode("ascii"): v.decode("ascii")
            for k, v in headers.items()
            if k.startswith(b"x-codex-")
            or k in {b"user-agent", b"originator", b"openai-beta", b"session_id"}
        }
        upstream.update(self.headers)
        try:
            async with httpx2.AsyncClient(
                timeout=300, trust_env=self.url.lower().startswith("https:")
            ) as client:
                request = client.build_request("POST", self.url, headers=upstream, json=body)
                # Check the exact serialized bytes that will be sent, including history and edits.
                if len(request.content) > _MAX_REQUEST_BYTES:
                    # A 413 makes the native client retry a projected turn, which
                    # would mask this local validation error as an uncertain write.
                    _send_error(conn, writer, 400, "The model request exceeds 16 MiB.")
                    return
                async with aclosing(await client.send(request, stream=True)) as response:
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
                        conn.send(
                            h11.Response(status_code=response.status_code, headers=reply_headers)
                        )
                    )
                    if observe_arguments is None or not response.is_success:
                        async for chunk in response.aiter_bytes():
                            writer.write(conn.send(h11.Data(data=chunk)))
                            await writer.drain()
                    else:
                        from openai._streaming import SSEDecoder

                        async def forwarded() -> AsyncIterator[bytes]:
                            async for chunk in response.aiter_bytes():
                                yield chunk
                                writer.write(conn.send(h11.Data(data=chunk)))
                                await writer.drain()

                        async for sse_event in SSEDecoder().aiter_bytes(forwarded()):
                            if sse_event.data and sse_event.data != "[DONE]":
                                await observe_arguments(sse_event.json())
                    writer.write(conn.send(h11.EndOfMessage()))
        except (httpx2.NetworkError, httpx2.TimeoutException, httpx2.RemoteProtocolError):
            _send_error(conn, writer, 502, "The connection to the model provider failed.")
