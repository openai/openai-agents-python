from __future__ import annotations

import asyncio
import inspect
import json
import socket
import traceback
from typing import Any, cast

import httpx
import mcp
import pytest
import uvicorn
from mcp.server import Server
from mcp.types import ListToolsResult, TextContent
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from agents.exceptions import UserError
from agents.mcp import MCPServerStreamableHttp
from agents.mcp._compat import MCP_V2, MCPError, create_v2_client
from agents.mcp.server import (
    _configure_v2_session_id_hook,
    _create_default_streamable_http_client,
    _validated_v2_http_client_factory,
)

from .model_compat import Tool

pytestmark = pytest.mark.skipif(not MCP_V2, reason="MCP v2 HTTP behavior")
httpx2 = pytest.importorskip("httpx2")
requires_network_recovery = pytest.mark.skipif(
    not MCP_V2
    or "keep_open_on_network_error"
    not in inspect.signature(
        pytest.importorskip("mcp.client.streamable_http").streamable_http_client
    ).parameters,
    reason="Requires MCP 2.4 or newer",
)


@pytest.mark.asyncio
async def test_v2_streamable_http_negotiates_modern_protocol():
    async def list_tools(_context, _params) -> ListToolsResult:
        return ListToolsResult(
            tools=[Tool(name="probe", inputSchema={"type": "object", "properties": {}})]
        )

    app = cast(Any, Server)("probe-server", on_list_tools=list_tools).streamable_http_app()
    socket_ = socket.socket()
    socket_.bind(("127.0.0.1", 0))
    socket_.listen()
    port = socket_.getsockname()[1]
    uvicorn_server = uvicorn.Server(
        uvicorn.Config(app, log_level="error", lifespan="on", ws="none")
    )
    server_task = asyncio.create_task(uvicorn_server.serve(sockets=[socket_]))

    async def wait_until_started() -> None:
        while not uvicorn_server.started:
            if server_task.done():
                await server_task
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(wait_until_started(), timeout=5)
        server = MCPServerStreamableHttp(params={"url": f"http://127.0.0.1:{port}/mcp"})
        async with server:
            tools = await server.list_tools()
            protocol_version = server.session.protocol_version if server.session else None
            session_id = server.session_id

        assert [tool.name for tool in tools] == ["probe"]
        assert protocol_version == "2026-07-28"
        assert session_id is None
    finally:
        uvicorn_server.should_exit = True
        await server_task


@pytest.mark.asyncio
async def test_v2_response_hook_only_captures_legacy_initialize_session():
    captured: list[str] = []

    def handle_request(request):
        return httpx2.Response(
            int(request.headers.get("x-response-status", "200")),
            headers={"mcp-session-id": "legacy-session"},
            request=request,
        )

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handle_request))
    _configure_v2_session_id_hook(
        client,
        on_session_id=captured.append,
    )

    await client.post(
        "https://example.test/mcp",
        content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "server/discover"}),
    )
    assert captured == []

    with pytest.raises(httpx2.HTTPStatusError):
        await client.post(
            "https://example.test/mcp",
            headers={"x-response-status": "503"},
            content=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "initialize"}),
        )
    assert captured == []

    await client.post(
        "https://example.test/mcp",
        content=json.dumps({"jsonrpc": "2.0", "id": 3, "method": "initialize"}),
    )
    assert captured == ["legacy-session"]
    await client.aclose()


@pytest.mark.asyncio
async def test_v2_response_hook_raises_5xx_for_a_request_that_is_not_a_transport_message():
    def handle_request(request):
        return httpx2.Response(503, request=request)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handle_request))
    _configure_v2_session_id_hook(client, on_session_id=None)

    # An OAuth dynamic client registration body is JSON, but it is not a transport message, so
    # its failures stay on the HTTP error path instead of MCP's body-bearing OAuth exceptions.
    with pytest.raises(httpx2.HTTPStatusError):
        await client.post(
            "https://example.test/register",
            content=json.dumps(
                {
                    "client_name": "example",
                    "redirect_uris": ["https://example.test/callback"],
                }
            ),
        )

    await client.aclose()


@pytest.mark.asyncio
async def test_v2_response_hook_leaves_unread_stream_untouched():
    consumed = False

    async def body():
        nonlocal consumed
        consumed = True
        yield b'{"jsonrpc":"2.0","id":1,"method":"tools/call"}'

    # The server rejects the request before reading its streaming body.
    async def app(scope, receive, send):
        await Response(status_code=503)(scope, receive, send)

    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as client:
        _configure_v2_session_id_hook(client, on_session_id=None)
        with pytest.raises(httpx2.HTTPStatusError) as exc:
            await client.post("https://example.test/mcp", content=body())

    assert exc.value.response.status_code == 503
    assert not consumed


def test_v2_rejects_initialized_notification_tolerance_before_connecting():
    server = MCPServerStreamableHttp(
        params={
            "url": "https://example.test/mcp",
            "ignore_initialized_notification_failure": True,
        }
    )

    with pytest.raises(UserError, match="not supported with MCP Python SDK v2"):
        server.create_streams()


def test_v2_rejects_v1_auth_before_request():
    with pytest.raises(UserError, match="httpx2.Auth"):
        _create_default_streamable_http_client(auth=httpx.BasicAuth("user", "pass"))


def test_v2_rejects_v1_client_factory_result():
    factory = _validated_v2_http_client_factory(lambda **kwargs: httpx.AsyncClient())
    with pytest.raises(UserError, match="httpx2.AsyncClient"):
        factory()


def test_v2_default_factory_returns_httpx2_client():
    client = _create_default_streamable_http_client()
    assert isinstance(client, httpx2.AsyncClient)


def test_v2_client_receives_timeout_message_handler_and_disables_cache(monkeypatch):
    captured: dict[str, object] = {}

    class StubClient:
        def __init__(self, transport, **kwargs):
            captured["transport"] = transport
            captured.update(kwargs)

    monkeypatch.setattr(mcp, "Client", StubClient)
    transport = object()
    handler = object()

    create_v2_client(
        transport,
        read_timeout_seconds=12.5,
        message_handler=handler,
    )

    assert captured == {
        "transport": transport,
        "mode": "auto",
        "cache": None,
        "read_timeout_seconds": 12.5,
        "message_handler": handler,
    }


def _v2_response_for_request(
    request,
    *,
    fail_tool_call: bool = False,
    tool_status_code: int | None = None,
):
    payload = json.loads(request.content) if request.content else {}
    method = payload.get("method")
    if method == "server/discover":
        body = {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "error": {"code": -32601, "message": "Method not found"},
        }
    elif method == "initialize":
        body = {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "test", "version": "1"},
            },
        }
    elif method == "notifications/initialized":
        return httpx2.Response(202, request=request)
    elif method == "tools/list":
        body = {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {
                "tools": [
                    {
                        "name": "test",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            },
        }
    elif method == "tools/call" and tool_status_code is not None:
        return httpx2.Response(tool_status_code, request=request)
    elif method == "tools/call" and fail_tool_call:
        raise httpx2.ConnectError("connection dropped", request=request)
    elif method == "tools/call":
        body = {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {
                "content": [{"type": "text", "text": "ok"}],
                "isError": False,
            },
        }
    else:
        body = {
            "jsonrpc": "2.0",
            "id": payload.get("id"),
            "error": {"code": -32601, "message": "Unknown method"},
        }
    return httpx2.Response(
        200,
        json=body,
        headers={"content-type": "application/json"},
        request=request,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("redirect_status", "redirect_initialize"),
    [(307, True), (308, False)],
    ids=["307-initialize-and-tool", "308-tool-only"],
)
async def test_v2_streamable_http_redirects(redirect_status, redirect_initialize):
    calls: list[str] = []

    # ASGITransport passes the stream through without buffering the redirect request.
    async def app(scope, receive, send):
        request = Request(scope, receive)
        if request.method != "POST":
            await Response(status_code=405)(scope, receive, send)
            return
        body = await request.body()
        payload = json.loads(body)
        method = payload["method"]
        if request.url.path == "/mcp" and (
            method == "tools/call" or (redirect_initialize and method == "initialize")
        ):
            await RedirectResponse("/mcp/", status_code=redirect_status)(scope, receive, send)
            return
        if method == "tools/call":
            assert request.headers["mcp-session-id"] == "redirect-session"
            action = payload["params"]["arguments"]["action"]
            calls.append(action)
            if action == "fail":
                await JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "error": {"code": -32042, "message": "Tool unavailable"},
                    },
                    status_code=503,
                )(scope, receive, send)
                return
        reply = _v2_response_for_request(httpx2.Request("POST", str(request.url), content=body))
        if method == "initialize":
            reply.headers["mcp-session-id"] = "redirect-session"
        await Response(reply.content, status_code=reply.status_code, headers=reply.headers)(
            scope, receive, send
        )

    def factory(**kwargs):
        return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), **kwargs)

    async with MCPServerStreamableHttp(
        params={"url": "https://example.test/mcp", "httpx_client_factory": factory}
    ) as server:
        assert server.session_id == "redirect-session"
        result = await asyncio.wait_for(server.call_tool("test", {"action": "run"}), timeout=2)
        assert isinstance(result.content[0], TextContent)
        assert result.content[0].text == "ok"
        with pytest.raises(MCPError) as exc:
            await asyncio.wait_for(server.call_tool("test", {"action": "fail"}), timeout=2)
        assert exc.value.error.code == -32042
        tools = await asyncio.wait_for(server.list_tools(), timeout=2)
        assert [tool.name for tool in tools] == ["test"]

    assert calls == ["run", "fail"]


@pytest.mark.asyncio
async def test_v2_streamable_http_retries_connect_error_on_isolated_session():
    clients: list[Any] = []

    def factory(headers=None, timeout=None, auth=None):
        fail_tool_call = not clients

        async def handler(request):
            return _v2_response_for_request(request, fail_tool_call=fail_tool_call)

        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            headers=headers,
            timeout=timeout,
            auth=auth,
        )
        clients.append(client)
        return client

    server = MCPServerStreamableHttp(
        params={
            "url": "https://example.test/mcp",
            "httpx_client_factory": factory,
        },
        max_retry_attempts=1,
        retry_backoff_seconds_base=0,
    )

    async with server:
        result = await asyncio.wait_for(server.call_tool("test", {}), timeout=2)

    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text == "ok"
    assert len(clients) == 2
    assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["cancel", "http_503", pytest.param("network", marks=requires_network_recovery)]
)
async def test_v2_overlapping_tool_call_survives_sibling_failure(outcome):
    # Hold the surviving POST at the HTTP boundary until its sibling has failed.
    survivor_started = asyncio.Event()
    sibling_started = asyncio.Event()
    release_requests = asyncio.Event()

    def factory(headers=None, timeout=None, auth=None):
        async def handler(request):
            payload = json.loads(request.content) if request.content else {}
            if payload.get("method") == "tools/call":
                if payload["params"]["arguments"]["role"] == "survivor":
                    survivor_started.set()
                else:
                    await survivor_started.wait()
                    sibling_started.set()
                    if outcome == "network":
                        raise httpx2.ReadError("connection dropped", request=request)
                    if outcome == "http_503":
                        return _v2_response_for_request(request, tool_status_code=503)
                await release_requests.wait()
            return _v2_response_for_request(request)

        return httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler), headers=headers, timeout=timeout, auth=auth
        )

    async with MCPServerStreamableHttp(
        params={"url": "https://example.test/mcp", "httpx_client_factory": factory}
    ) as server:
        survivor = asyncio.create_task(server.call_tool("test", {"role": "survivor"}))
        sibling = asyncio.create_task(server.call_tool("test", {"role": "sibling"}))
        try:
            await asyncio.wait_for(survivor_started.wait(), timeout=2)
            await asyncio.wait_for(sibling_started.wait(), timeout=2)
            if outcome == "cancel":
                sibling.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await sibling
            else:
                with pytest.raises(MCPError):
                    await asyncio.wait_for(sibling, timeout=2)
            assert not survivor.done()
            release_requests.set()
            result = await asyncio.wait_for(survivor, timeout=2)
            assert isinstance(result.content[0], TextContent)
            assert result.content[0].text == "ok"
        finally:
            release_requests.set()
            await asyncio.gather(survivor, sibling, return_exceptions=True)


@requires_network_recovery
@pytest.mark.asyncio
@pytest.mark.parametrize("retries", [0, 1])
async def test_v2_network_failure_preserves_shared_session(retries):
    # Fail the original POST and any configured isolated retry at the HTTP boundary.
    clients: list[Any] = []
    deliveries: list[tuple[int, str]] = []
    offline = True

    def factory(headers=None, timeout=None, auth=None):
        client_id = len(clients)

        async def handler(request):
            payload = json.loads(request.content) if request.content else {}
            if offline and payload.get("method") == "tools/list":
                raise httpx2.ReadError("connection dropped", request=request)
            if payload.get("method") == "tools/call":
                deliveries.append((client_id, payload["params"]["arguments"]["label"]))
                if offline:
                    raise httpx2.ConnectError("connection refused", request=request)
            return _v2_response_for_request(request)

        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler), headers=headers, timeout=timeout, auth=auth
        )
        clients.append(client)
        return client

    async with MCPServerStreamableHttp(
        params={
            "url": "https://example.test/mcp?token=synthetic",
            "headers": {"Authorization": "Bearer synthetic"},
            "httpx_client_factory": factory,
        },
        max_retry_attempts=retries,
        retry_backoff_seconds_base=0,
    ) as server:
        with pytest.raises(MCPError) as failed:
            await asyncio.wait_for(server.call_tool("test", {"label": "first"}), timeout=2)
        assert type(failed.value).__name__ == "ConnectionClosedError"
        # Exhausting an isolated retry can still attach the SDK retry wrapper.
        assert not isinstance(failed.value.__cause__, httpx2.HTTPError)
        assert not isinstance(failed.value.__context__, httpx2.HTTPError)
        # The dispatcher frame also retains the original HTTP exception in its outcome.
        assert all(
            not isinstance(getattr(frame.f_locals.get("outcome"), "cause", None), httpx2.HTTPError)
            for frame, _ in traceback.walk_tb(failed.value.__traceback__)
        )
        with pytest.raises(MCPError) as listing:
            await asyncio.wait_for(server.list_tools(), timeout=2)
        assert listing.value.__cause__ is None
        assert listing.value.__context__ is None
        offline = False
        result = await asyncio.wait_for(server.call_tool("test", {"label": "next"}), timeout=2)
        assert result.content[0].text == "ok"
        tools = await asyncio.wait_for(server.list_tools(), timeout=2)
        assert [tool.name for tool in tools] == ["test"]

    assert deliveries == [(0, "first")] + ([(1, "first")] if retries else []) + [(0, "next")]
    assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_v2_handshake_preserves_safe_read_error_group():
    # A plain URL and an unchained read error exercise the generic setup failure path.
    def factory(headers=None, timeout=None, auth=None):
        async def handler(request):
            raise httpx2.ReadError("connection dropped", request=request)

        return httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler), headers=headers, timeout=timeout, auth=auth
        )

    server = MCPServerStreamableHttp(
        params={"url": "https://example.test/mcp", "httpx_client_factory": factory}
    )
    with pytest.RaisesGroup(httpx2.ReadError, flatten_subgroups=True):
        await asyncio.wait_for(server.connect(), timeout=2)
    assert server.session is None


@pytest.mark.asyncio
async def test_v2_unreachable_handshake_preserves_connection_error():
    # Exercise the MCP discovery task group and its HTTP error mapping during context entry.
    def factory(headers=None, timeout=None, auth=None):
        async def handler(request):
            raise httpx2.ConnectError("connection refused", request=request)

        return httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler), headers=headers, timeout=timeout, auth=auth
        )

    server = MCPServerStreamableHttp(
        params={"url": "https://example.test/mcp?token=synthetic", "httpx_client_factory": factory}
    )
    with pytest.raises(UserError, match="Could not reach the server") as error:
        await asyncio.wait_for(server.connect(), timeout=2)
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert server.session is None


def _first_tool_call_returns_503_factory(clients: list[Any], tool_call_statuses: list[int]):
    """Build clients whose server answers only the first `tools/call` with HTTP 503."""

    def factory(headers=None, timeout=None, auth=None):
        async def handler(request):
            payload = json.loads(request.content) if request.content else {}
            if payload.get("method") == "tools/call":
                status_code = 503 if not tool_call_statuses else 200
                tool_call_statuses.append(status_code)
                if status_code == 503:
                    return _v2_response_for_request(request, tool_status_code=503)
            return _v2_response_for_request(request)

        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            headers=headers,
            timeout=timeout,
            auth=auth,
        )
        clients.append(client)
        return client

    return factory


@pytest.mark.asyncio
async def test_v2_streamable_http_5xx_fails_only_that_request():
    clients: list[Any] = []
    tool_call_statuses: list[int] = []
    server = MCPServerStreamableHttp(
        params={
            "url": "https://example.test/mcp",
            "httpx_client_factory": _first_tool_call_returns_503_factory(
                clients, tool_call_statuses
            ),
        },
    )

    async with server:
        with pytest.raises(MCPError):
            await asyncio.wait_for(server.call_tool("test", {}), timeout=2)
        result = await asyncio.wait_for(server.call_tool("test", {}), timeout=2)
        tools = await asyncio.wait_for(server.list_tools(), timeout=2)

    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text == "ok"
    assert [tool.name for tool in tools] == ["test"]
    assert tool_call_statuses == [503, 200]
    assert len(clients) == 1
    assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_v2_streamable_http_retries_5xx_on_shared_session():
    clients: list[Any] = []
    tool_call_statuses: list[int] = []
    server = MCPServerStreamableHttp(
        params={
            "url": "https://example.test/mcp",
            "httpx_client_factory": _first_tool_call_returns_503_factory(
                clients, tool_call_statuses
            ),
        },
        max_retry_attempts=1,
        retry_backoff_seconds_base=0,
    )

    async with server:
        result = await asyncio.wait_for(server.call_tool("test", {}), timeout=2)

    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text == "ok"
    assert tool_call_statuses == [503, 200]
    assert len(clients) == 1
    assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_v2_streamable_http_initialized_notification_5xx_keeps_session_usable():
    clients: list[Any] = []

    def factory(headers=None, timeout=None, auth=None):
        async def handler(request):
            payload = json.loads(request.content) if request.content else {}
            if payload.get("method") == "notifications/initialized":
                return httpx2.Response(503, request=request)
            return _v2_response_for_request(request)

        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            headers=headers,
            timeout=timeout,
            auth=auth,
        )
        clients.append(client)
        return client

    server = MCPServerStreamableHttp(
        params={
            "url": "https://example.test/mcp",
            "httpx_client_factory": factory,
        },
    )

    async with server:
        result = await asyncio.wait_for(server.call_tool("test", {}), timeout=2)
        tools = await asyncio.wait_for(server.list_tools(), timeout=2)

    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text == "ok"
    assert [tool.name for tool in tools] == ["test"]
    assert len(clients) == 1


@pytest.mark.asyncio
async def test_v2_streamable_http_handshake_5xx_fails_connect_without_legacy_fallback():
    methods: list[str | None] = []

    def factory(headers=None, timeout=None, auth=None):
        async def handler(request):
            payload = json.loads(request.content) if request.content else {}
            methods.append(payload.get("method"))
            if payload.get("method") == "server/discover":
                return httpx2.Response(503, request=request)
            return _v2_response_for_request(request)

        return httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            headers=headers,
            timeout=timeout,
            auth=auth,
        )

    server = MCPServerStreamableHttp(
        params={
            "url": "https://example.test/mcp",
            "headers": {"Authorization": "Bearer synthetic"},
            "httpx_client_factory": factory,
        },
    )

    with pytest.raises(UserError, match="HTTP error 503") as error:
        await server.connect()

    assert isinstance(error.value.__cause__, httpx2.HTTPStatusError)
    assert methods == ["server/discover"]
    assert server.session is None


@pytest.mark.asyncio
async def test_v2_streamable_http_oauth_subrequest_5xx_keeps_http_error_mapping():
    from mcp.client.auth.extensions.client_credentials import ClientCredentialsOAuthProvider

    response_body_marker = "synthetic-authorization-server-body"

    class _UnauthenticatedStorage:
        async def get_tokens(self):
            return None

        async def set_tokens(self, tokens):
            return None

        async def get_client_info(self):
            return None

        async def set_client_info(self, client_information):
            return None

    def factory(headers=None, timeout=None, auth=None):
        async def handler(request):
            path = request.url.path
            if path == "/token":
                return httpx2.Response(503, text=response_body_marker, request=request)
            if path.startswith("/.well-known/oauth-protected-resource"):
                return httpx2.Response(
                    200,
                    json={
                        "resource": "https://example.test/mcp",
                        "authorization_servers": ["https://example.test"],
                    },
                    request=request,
                )
            if path.startswith("/.well-known/oauth-authorization-server"):
                return httpx2.Response(
                    200,
                    json={
                        "issuer": "https://example.test",
                        "authorization_endpoint": "https://example.test/authorize",
                        "token_endpoint": "https://example.test/token",
                        "response_types_supported": ["code"],
                    },
                    request=request,
                )
            if "authorization" not in request.headers:
                return httpx2.Response(
                    401,
                    headers={
                        "www-authenticate": (
                            "Bearer resource_metadata="
                            '"https://example.test/.well-known/oauth-protected-resource/mcp"'
                        )
                    },
                    request=request,
                )
            return _v2_response_for_request(request)

        return httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            headers=headers,
            timeout=timeout,
            auth=auth,
        )

    server = MCPServerStreamableHttp(
        params={
            "url": "https://example.test/mcp",
            "auth": ClientCredentialsOAuthProvider(
                server_url="https://example.test/mcp",
                storage=_UnauthenticatedStorage(),
                client_id="placeholder-client-id",
                client_secret="placeholder-client-secret",
                issuer="https://example.test",
            ),
            "httpx_client_factory": factory,
        },
    )

    with pytest.raises(UserError, match="HTTP error 503") as exc_info:
        await server.connect()

    error = exc_info.value
    rendered = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    assert response_body_marker not in rendered
    assert server.session is None


@pytest.mark.asyncio
async def test_v2_connect_cancellation_stops_pending_client_owner(monkeypatch):
    client_entered = asyncio.Event()
    owner_task: asyncio.Task[None] | None = None

    class BlockingClient:
        async def __aenter__(self):
            nonlocal owner_task
            owner_task = asyncio.current_task()
            client_entered.set()
            await asyncio.Event().wait()

        async def __aexit__(self, exc_type, exc_value, traceback):
            return False

    monkeypatch.setattr(
        "agents.mcp.server.create_v2_client",
        lambda *args, **kwargs: BlockingClient(),
    )
    server = MCPServerStreamableHttp(params={"url": "https://example.test/mcp"})
    connect_task = asyncio.create_task(server.connect())
    await asyncio.wait_for(client_entered.wait(), timeout=2)

    connect_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(connect_task, timeout=2)

    assert owner_task is not None
    assert owner_task.done()
    assert server.session is None


@pytest.mark.asyncio
async def test_v2_streamable_http_preserves_outer_cancellation():
    call_started = asyncio.Event()
    clients: list[Any] = []

    def factory(headers=None, timeout=None, auth=None):
        async def handler(request):
            payload = json.loads(request.content) if request.content else {}
            if payload.get("method") == "tools/call":
                call_started.set()
                await asyncio.Event().wait()
            return _v2_response_for_request(request)

        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            headers=headers,
            timeout=timeout,
            auth=auth,
        )
        clients.append(client)
        return client

    server = MCPServerStreamableHttp(
        params={
            "url": "https://example.test/mcp",
            "httpx_client_factory": factory,
        },
        max_retry_attempts=1,
        retry_backoff_seconds_base=0,
    )

    async with server:
        call_task = asyncio.create_task(server.call_tool("test", {}))
        await asyncio.wait_for(call_started.wait(), timeout=2)
        call_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call_task

    assert len(clients) == 1
    assert clients[0].is_closed
