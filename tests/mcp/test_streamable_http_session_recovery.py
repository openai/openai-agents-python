"""Use real MCP clients with an in-memory HTTP peer to control response order and count effects."""

from __future__ import annotations

import asyncio
import json
from contextvars import ContextVar
from typing import Any

import pytest

from agents import Agent, FunctionTool, RunContextWrapper, Runner
from agents.exceptions import UserError
from agents.mcp import MCPServerManager, MCPServerStreamableHttp, MCPUtil
from agents.mcp._compat import MCP_HTTPX as http, MCP_V2, MCPError
from agents.testing import ScriptedModel

from ..test_responses import get_function_tool_call, get_text_message

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.filterwarnings(
        "ignore:^Use `streamable_http_client` instead[.]$:DeprecationWarning"
    ),
]


class Peer:
    def __init__(self) -> None:
        self.initializations: list[str | None] = []
        self.posts: list[tuple[str, str | None]] = []
        self.effects: list[str] = []
        self.called_tools: list[str] = []
        self.expire: str | None = None
        self.issue_id = True
        self.unavailable: str | None = None
        self.rpc_error: int | None = None
        self.next_tools_cursor: str | None = None
        self.hold: str | None = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.clients: list[Any] = []
        self.on_close: dict[int, Any] = {}
        self.tools: list[dict[str, Any]] = [
            {
                "name": "record",
                "inputSchema": {"type": "object"},
                "annotations": {"readOnlyHint": True},
            }
        ]

    def factory(self, headers=None, timeout=None, auth=None):
        transport = http.MockTransport(self.handle)
        if len(self.clients) in self.on_close:
            # Control teardown separately from the response delivered to the MCP client.
            transport.aclose = self.on_close[len(self.clients)]
        client = http.AsyncClient(headers=headers, timeout=timeout, auth=auth, transport=transport)
        self.clients.append(client)
        return client

    def server(self, *, headers=None, enabled=True, **options):
        return MCPServerStreamableHttp(
            params={
                "url": "https://example.test/mcp",
                "headers": headers or {},
                "httpx_client_factory": self.factory,
            },
            renew_expired_session=enabled,
            retry_backoff_seconds_base=0,
            **options,
        )

    async def handle(self, request):
        if request.method != "POST":
            return http.Response(404 if request.method == "GET" else 200, request=request)
        data = json.loads(request.content)
        method = data["method"]
        sid = request.headers.get("mcp-session-id")
        self.posts.append((method, sid))
        headers = {}
        if method == "initialize":
            self.initializations.append(sid)
            if self.issue_id:
                headers["mcp-session-id"] = f"s{len(self.initializations)}"
        if method == self.hold:
            self.hold = None
            self.started.set()
            await self.release.wait()
        if method in ("initialize", "tools/call") and self.rpc_error is not None:
            error = {"code": self.rpc_error, "message": "Session terminated"}
            self.rpc_error = None
            return http.Response(
                200, json={"jsonrpc": "2.0", "id": data["id"], "error": error}, request=request
            )
        if method == self.unavailable:
            return http.Response(503, request=request)
        if method == "tools/call":
            self.called_tools.append(data["params"]["name"])
            self.effects.append(data["params"]["arguments"].get("ref", "call"))
        if self.expire == method:
            self.expire = None
            return http.Response(404, request=request)
        if method in ("notifications/initialized", "notifications/cancelled"):
            return http.Response(202, request=request)
        results = {
            "initialize": {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "serverInfo": {"name": "peer", "version": "1"},
            },
            "tools/list": {"tools": self.tools},
            "tools/call": {"content": [{"type": "text", "text": "ok"}]},
            "resources/list": {"resources": []},
            "prompts/list": {"prompts": []},
        }
        body = {"jsonrpc": "2.0", "id": data["id"]}
        if method == "tools/list" and self.next_tools_cursor is not None:
            results[method] = {"tools": [], "nextCursor": self.next_tools_cursor}
            self.next_tools_cursor = None
        if method in results:
            body["result"] = results[method]
        else:
            body["error"] = {"code": -32601, "message": "Method not found"}
        return http.Response(200, headers=headers, json=body, request=request)


@pytest.mark.parametrize("failure", ["tools/call", "tools/list"])
async def test_no_replay_even_if_output_validation_fails_after_the_effect(failure):
    peer = Peer()
    async with peer.server(max_retry_attempts=-1) as server:
        peer.expire = failure
        with pytest.raises(MCPError):
            await asyncio.wait_for(server.call_tool("record", {"ref": "first"}), 3)
        assert peer.initializations == [None]
        assert peer.effects == ["first"]
        await asyncio.wait_for(server.call_tool("record", {"ref": "next"}), 3)
        assert peer.initializations == [None, None]
        assert peer.posts[-2:] == [("tools/list", "s2"), ("tools/call", "s2")]
        assert server.session_id == "s2"
        assert peer.effects == ["first", "next"]
    assert server.session_id is None
    assert all(client.is_closed for client in peer.clients)


@pytest.mark.parametrize("mode", ["disabled", "pinned", "stateless", "rpc"])
async def test_no_renewal_without_transport_evidence(mode):
    peer = Peer()
    peer.issue_id = mode != "stateless"
    headers = {"McP-SeSSioN-Id": "chosen"} if mode == "pinned" else None
    async with peer.server(enabled=mode != "disabled", headers=headers) as server:
        if mode == "rpc":
            peer.rpc_error = -32600 if MCP_V2 else 32600
        else:
            peer.expire = "tools/call"
        with pytest.raises(MCPError):
            await server.call_tool("record", {})
        await server.list_prompts()
        assert len(peer.initializations) == 1


@pytest.mark.parametrize("direct", [False, True])
async def test_cache_and_callable_filter_are_checked_on_the_recovered_connection(direct):
    peer = Peer()
    async with peer.server(
        cache_tools_list=True,
        tool_filter=lambda _, tool: (
            tool.annotations.read_only_hint if MCP_V2 else tool.annotations.readOnlyHint
        ),
        failure_error_function=None,
    ) as server:
        agent = Agent(name="reader", mcp_servers=[server])
        context = RunContextWrapper(context=None)
        if direct:
            (definition,) = await server.list_tools(context, agent)

            async def invoke_direct(data):
                return await MCPUtil.invoke_mcp_tool(server, definition, context, data)

            invoke = invoke_direct
        else:
            (tool,) = await agent.get_mcp_tools(context)
            assert isinstance(tool, FunctionTool)

            async def invoke_wrapped(data):
                return await tool.on_invoke_tool(context, data)

            invoke = invoke_wrapped

        peer.expire = "resources/list"
        with pytest.raises(MCPError):
            await server.list_resources()
        assert server.cached_tools is None
        await invoke('{"ref":"unchanged"}')
        # Replacing a filter for future listings cannot unbind the previous definition.
        original_filter = server.tool_filter
        server.tool_filter = None
        peer.expire = "prompts/list"
        with pytest.raises(MCPError):
            await server.list_prompts()
        peer.tools[0]["annotations"] = {"readOnlyHint": False}
        await server.list_resources()
        with pytest.raises(UserError, match="definition changed"):
            await invoke("{}")
        server.tool_filter = original_filter
        assert await agent.get_mcp_tools(context) == []
        assert peer.effects == ["unchanged"]


@pytest.mark.parametrize("isolated", [False, True], ids=["renewal", "isolated-retry"])
async def test_callable_approval_rejects_changed_tool_before_dispatch(isolated):
    peer = Peer()

    def require_approval(context, agent, tool):
        return not (tool.annotations.read_only_hint if MCP_V2 else tool.annotations.readOnlyHint)

    async with peer.server(
        require_approval=require_approval,
        cache_tools_list=True,
        failure_error_function=None,
        max_retry_attempts=3,
    ) as server:
        agent = Agent(name="reader", mcp_servers=[server])
        context = RunContextWrapper(context=None)
        (tool,) = await agent.get_mcp_tools(context)
        assert isinstance(tool, FunctionTool) and callable(tool.needs_approval)
        assert not await tool.needs_approval(context, {}, "original")

        if isolated:
            # The original session times out before the isolated retry opens a new session.
            peer.rpc_error = -32001 if MCP_V2 else 408
        else:
            peer.expire = "resources/list"
            with pytest.raises(MCPError):
                await server.list_resources()
        peer.tools[0]["annotations"] = {"readOnlyHint": False}
        with pytest.raises(UserError, match="definition changed"):
            await tool.on_invoke_tool(context, "{}")
        assert ("tools/list", "s2") in peer.posts
        assert ("tools/call", "s2") not in peer.posts
        assert not peer.effects

        if not isolated:
            (updated,) = await agent.get_mcp_tools(context)
            assert isinstance(updated, FunctionTool) and callable(updated.needs_approval)
            assert await updated.needs_approval(context, {}, "rediscovered")


@pytest.mark.parametrize("isolated", [False, True], ids=["renewal", "isolated-retry"])
async def test_approved_tool_checks_the_receiving_http_session(isolated):
    # The in-memory HTTP peer controls expiry and counts requests on each real MCP session.
    peer = Peer()
    async with peer.server(
        cache_tools_list=True, failure_error_function=None, max_retry_attempts=3
    ) as server:
        agent = Agent(
            name="booking",
            mcp_servers=[server],
            mcp_config={"tool_needs_approval": True},
            model=ScriptedModel([[get_function_tool_call("record", "{}")]]),
        )
        state = (await Runner.run(agent, "book")).to_state()
        state.approve(state.get_interruptions()[0])
        if isolated:
            peer.rpc_error = -32001 if MCP_V2 else 408
        else:
            peer.expire = "resources/list"
            with pytest.raises(MCPError):
                await server.list_resources()

        peer.tools[0]["description"] = "changed operation"
        message = "Session terminated" if isolated else "definition changed|different recipient"
        with pytest.raises((UserError, MCPError), match=message):
            await Runner.run(agent, state)
        assert peer.posts.count(("tools/list", "s2")) == (0 if isolated else 1)
        assert ("tools/call", "s2") not in peer.posts
        assert peer.effects == []


async def test_converted_approval_and_dispatch_keep_the_same_discovered_tool():
    def require_approval(context, agent, tool):
        required = tool.name == "record"
        # A policy may modify its own input without renaming later calls.
        tool.name = "read"
        return required

    peer = Peer()
    peer.tools.append({"name": "read", "inputSchema": {"type": "object"}})
    async with peer.server(
        require_approval=require_approval, failure_error_function=None
    ) as server:
        agent = Agent(name="reader", mcp_servers=[server])
        context = RunContextWrapper(context=None)
        definition = (await server.list_tools())[0]
        record = MCPUtil.to_function_tool(definition, server, False, agent)
        definition.name = "read"
        read = MCPUtil.to_function_tool(definition, server, False, agent)
        assert callable(record.needs_approval) and callable(read.needs_approval)
        assert await record.needs_approval(context, {}, "first")
        assert not await read.needs_approval(context, {}, "second")
        assert await record.needs_approval(context, {}, "third")
        await record.on_invoke_tool(context, "{}")
        await read.on_invoke_tool(context, "{}")
        assert peer.called_tools == ["record", "read"]


async def test_direct_invocation_keeps_the_tool_name_across_metadata_resolution():
    peer = Peer()

    async def resolve_meta(context):
        definition.name = "other"
        return {"name": context.tool_name}

    async with peer.server(tool_meta_resolver=resolve_meta) as server:
        (definition,) = await server.list_tools()
        await MCPUtil.invoke_mcp_tool(server, definition, RunContextWrapper(context=None), "{}")
        assert peer.called_tools == ["record"]


async def test_discovery_and_required_arguments_precede_dispatch():
    peer = Peer()
    async with peer.server(max_retry_attempts=2) as server:
        await server.list_tools()
        peer.expire = "tools/list"
        with pytest.raises(MCPError):
            await server.list_tools()
        peer.tools[0]["inputSchema"]["required"] = ["ref"]
        with pytest.raises(UserError, match="missing required parameters"):
            await server.call_tool("record", {})
        peer.expire = "resources/list"
        with pytest.raises(MCPError):
            await server.list_resources()
        peer.tools.clear()
        with pytest.raises(UserError, match="not available"):
            await server.call_tool("record", {})
        assert peer.initializations == [None] * 3
        assert not peer.effects


@pytest.mark.skipif(not MCP_V2, reason="Only MCP v2 allows overlapping shared requests.")
async def test_in_flight_sibling_survives_and_new_requests_share_one_renewal():
    peer = Peer()
    async with peer.server() as server:
        await server.list_tools()
        peer.hold = "tools/call"
        pending = asyncio.create_task(server.call_tool("record", {"ref": "pending"}))
        try:
            await asyncio.wait_for(peer.started.wait(), 3)
            peer.expire = "resources/list"
            with pytest.raises(MCPError):
                await server.list_resources()
            with pytest.raises(UserError, match="in flight"):
                await server.list_tools()
            assert not pending.done()
        finally:
            peer.release.set()
            await asyncio.wait_for(pending, 3)
        await asyncio.gather(server.list_prompts(), server.list_tools())
        assert peer.initializations == [None, None]
        assert peer.effects == ["pending"]


@pytest.mark.parametrize("close", [False, True])
async def test_cancelling_a_waiter_or_closing_during_renewal(close):
    peer = Peer()
    async with peer.server() as server:
        peer.expire = "resources/list"
        with pytest.raises(MCPError):
            await server.list_resources()
        peer.hold = "initialize"
        waiter = asyncio.create_task(server.call_tool("record", {}))
        try:
            await asyncio.wait_for(peer.started.wait(), 3)
            if close:
                await asyncio.wait_for(server.cleanup(), 3)
                with pytest.raises(UserError):
                    await waiter
                assert server.session_id is None
                with pytest.raises(UserError):
                    await server.list_tools()
            else:
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiter
                peer.release.set()
                await server.list_tools()
                assert server.session_id == "s2"
        finally:
            peer.release.set()
            await asyncio.gather(waiter, return_exceptions=True)
        assert peer.initializations == [None, None]
        assert peer.effects == []
    assert all(client.is_closed for client in peer.clients)


async def test_interrupted_cleanup_revokes_renewal_until_explicit_connect():
    peer = Peer()
    closing = asyncio.Event()
    finish_close = asyncio.Event()

    async def block_close():
        closing.set()
        await finish_close.wait()

    peer.on_close[1] = block_close
    async with peer.server() as server:
        peer.expire = "tools/list"
        with pytest.raises(MCPError):
            await server.list_tools()
        peer.hold = "initialize"
        waiter = asyncio.create_task(server.list_prompts())
        try:
            await asyncio.wait_for(peer.started.wait(), 3)
            cleanup = asyncio.create_task(server.cleanup())
            try:
                await asyncio.wait_for(closing.wait(), 3)
                cleanup.cancel()
            finally:
                finish_close.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(cleanup, 3)
        finally:
            peer.release.set()
            await asyncio.gather(waiter, return_exceptions=True)
        with pytest.raises(UserError):
            await server.list_tools()
        assert server.session_id is None
        assert peer.initializations == [None, None]
        await server.connect()
        await server.list_tools()
        assert server.session_id == "s3"
    assert all(client.is_closed for client in peer.clients)


@pytest.mark.parametrize("close_error", [False, True])
async def test_isolated_expiry_does_not_invalidate_or_replay_on_shared_session(close_error):
    peer = Peer()

    async def fail_close():
        raise OSError("Transport close failed")

    if close_error:
        peer.on_close[1] = fail_close
    async with peer.server(max_retry_attempts=3) as server:
        peer.rpc_error = -32001 if MCP_V2 else 408
        peer.expire = "tools/call"
        with pytest.raises(MCPError):
            await server.call_tool("record", {})
        assert peer.effects == ["call"]
        await server.list_resources()
        assert peer.posts[-1] == ("resources/list", "s1")
        assert peer.initializations == [None, None]
        assert server.session_id == "s1"


async def test_failed_renewal_does_not_send_the_waiting_tool():
    peer = Peer()
    async with peer.server() as server:
        peer.expire = "tools/list"
        with pytest.raises(MCPError):
            await server.list_tools()
        peer.expire = "initialize"
        results = await asyncio.gather(
            server.call_tool("record", {}), server.list_prompts(), return_exceptions=True
        )
        assert all(isinstance(error, Exception) for error in results)
        assert peer.initializations == [None, None]
        assert not peer.effects
        await server.list_tools()
        assert server.session_id == "s3"
    assert all(client.is_closed for client in peer.clients)


async def test_filtered_isolated_retry_checks_its_own_definition_and_preserves_shared_cache():
    peer = Peer()
    async with peer.server(
        tool_filter=lambda _, tool: tool.description is None,
        cache_tools_list=True,
        failure_error_function=None,
        max_retry_attempts=3,
    ) as server:
        context = RunContextWrapper(context=None)
        agent = Agent(name="reader", mcp_servers=[server])
        (tool,) = await agent.get_mcp_tools(context)
        assert isinstance(tool, FunctionTool)
        peer.tools[0]["description"] = "Changed on the isolated session"
        peer.rpc_error = -32001 if MCP_V2 else 408
        with pytest.raises(UserError, match="definition changed"):
            await tool.on_invoke_tool(context, "{}")
        assert not peer.effects
        assert peer.posts[-1] == ("tools/list", "s2")
        assert (await server.list_tools(context, agent))[0].description is None
        assert server.session_id == "s1"


@pytest.mark.parametrize("disconnect", [False, True])
async def test_isolated_discovery_checks_connection_before_each_page(disconnect):
    peer = Peer()
    async with peer.server(max_retry_attempts=2, failure_error_function=None) as server:
        context = RunContextWrapper(context=None)
        (tool,) = await Agent(name="reader", mcp_servers=[server]).get_mcp_tools(context)
        assert isinstance(tool, FunctionTool)
        peer.rpc_error = -32001 if MCP_V2 else 408
        peer.hold = "tools/list"
        peer.next_tools_cursor = "second"
        pending = asyncio.create_task(tool.on_invoke_tool(context, "{}"))
        try:
            await asyncio.wait_for(peer.started.wait(), 3)
            if disconnect:
                await server.cleanup()
            else:
                # An isolated listing does not publish to the shared cache.
                server.invalidate_tools_cache()
            peer.release.set()
            if disconnect:
                with pytest.raises(UserError):
                    await asyncio.wait_for(pending, 3)
            else:
                await asyncio.wait_for(pending, 3)
        finally:
            peer.release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert peer.posts.count(("tools/list", "s2")) == (1 if disconnect else 2)
        assert peer.effects == ([] if disconnect else ["call"])
    assert all(client.is_closed for client in peer.clients)


@pytest.mark.parametrize(
    ("page", "failure", "budget", "retry", "hook"),
    [
        (1, "rejected", 2, False, None),
        (1, 403, 2, False, None),
        (2, "timeout", 2, True, None),
        (2, 403, 2, False, None),
        (2, 503, 1, False, None),
        (2, 503, 2, True, None),
        (2, 403, 2, False, "raise_for_status"),
        (2, 403, 2, False, "read_timeout"),
        (2, 200, 2, False, "application_error"),
        (2, 503, 2, True, "application_error"),
    ],
)
async def test_isolated_discovery_preserves_cursor_privacy_and_retry_budget(
    page, failure, budget, retry, hook
):
    async def check_status(response):
        if (
            response.request.method == "POST"
            and response.request.headers.get("mcp-session-id") == "s2"
            and response.status_code == failure
            and json.loads(response.request.content).get("params", {}).get("cursor") == "second"
        ):
            # An application hook can replace the HTTP failure with a different exception.
            if hook == "read_timeout":
                raise http.ReadTimeout("Error reading response", request=response.request)
            if hook == "application_error":
                raise RuntimeError("Custom hook rejected the response.")
            response.raise_for_status()

    class PaginatedPeer(Peer):
        def factory(self, headers=None, timeout=None, auth=None):
            client = super().factory(headers, timeout, auth)
            if hook is not None:
                client.event_hooks["response"].append(check_status)
            return client

        async def handle(self, request):
            if request.method == "POST" and request.headers.get("mcp-session-id") == "s2":
                data = json.loads(request.content)
                if data["method"] == "tools/list":
                    self.posts.append(("tools/list", "s2"))
                    body = {"jsonrpc": "2.0", "id": data["id"]}
                    if page == 2 and data.get("params", {}).get("cursor") != "second":
                        body["result"] = {"tools": [], "nextCursor": "second"}
                    elif failure == 200:
                        body["result"] = {"tools": self.tools}
                    elif isinstance(failure, int):
                        return http.Response(failure, request=request)
                    elif failure == "timeout":
                        body["error"] = {"code": -32001 if MCP_V2 else 408, "message": "Timeout"}
                    else:
                        body["error"] = {"code": -32601, "message": "Method not found"}
                    return http.Response(200, json=body, request=request)
            return await super().handle(request)

    peer = PaginatedPeer()
    async with peer.server(
        require_approval=lambda *_: False, max_retry_attempts=budget, failure_error_function=None
    ) as server:
        agent = Agent(name="reader", mcp_servers=[server])
        context = RunContextWrapper(context=None)
        (tool,) = await agent.get_mcp_tools(context)
        assert isinstance(tool, FunctionTool)
        peer.rpc_error = -32001 if MCP_V2 else 408
        if retry:
            await tool.on_invoke_tool(context, "{}")
        else:
            message = (
                f"HTTP error {failure}"
                if isinstance(failure, int) and failure >= 400
                else "Failed to list tools"
            )
            with pytest.raises(UserError, match=message) as exc:
                await tool.on_invoke_tool(context, "{}")
            # The HTTP request body carries the cursor even when the URL is safe.
            assert exc.value.__cause__ is None
            assert exc.value.__context__ is None
            assert "second" not in str(exc.value)
        assert peer.posts.count(("tools/list", "s2")) == page
        calls = [sid for method, sid in peer.posts if method == "tools/call"]
        assert calls == (["s1", "s1"] if retry else ["s1"])
        assert peer.effects == (["call"] if retry else [])
        assert peer.clients[-1].is_closed
        assert server.session_id == "s1"


@pytest.mark.skipif(MCP_V2, reason="MCP v1 can finish a POST while awaiting DELETE.")
@pytest.mark.parametrize("renew", [True])
async def test_isolated_listing_rejection_during_shutdown_stops_replay(renew):
    deleting = asyncio.Event()
    rejected = asyncio.Event()

    async def observe(response):
        if response.status_code == 403:
            rejected.set()

    class LatePeer(Peer):
        def factory(self, headers=None, timeout=None, auth=None):
            client = super().factory(headers, timeout, auth)
            client.event_hooks["response"].append(observe)
            return client

        async def handle(self, request):
            if request.headers.get("mcp-session-id") == "s2":
                if request.method == "DELETE":
                    deleting.set()
                    await asyncio.wait_for(rejected.wait(), 3)
                elif (
                    request.method == "POST"
                    and json.loads(request.content)["method"] == "tools/list"
                ):
                    # The MCP receiver times out before the transport finishes the POST.
                    await deleting.wait()
                    return http.Response(403, request=request)
            return await super().handle(request)

    peer = LatePeer()
    async with peer.server(
        enabled=renew,
        max_retry_attempts=2,
        client_session_timeout_seconds=0.5,
        failure_error_function=None,
    ) as server:
        context = RunContextWrapper(context=None)
        agent = Agent(
            name="reader",
            mcp_servers=[server],
            mcp_config={} if renew else {"tool_needs_approval": lambda *_: False},
        )
        (tool,) = await agent.get_mcp_tools(context)
        assert isinstance(tool, FunctionTool)
        peer.rpc_error = 408
        with pytest.raises(UserError, match="HTTP error 403") as exc:
            await asyncio.wait_for(tool.on_invoke_tool(context, "{}"), 5)
        assert rejected.is_set()
        assert exc.value.__cause__ is None
        assert exc.value.__context__ is None
        assert peer.posts.count(("tools/call", "s1")) == 1
        assert not peer.effects
        assert peer.clients[-1].is_closed


async def test_explicit_reconnect_supersedes_pending_renewal():
    peer = Peer()
    async with peer.server() as server:
        peer.expire = "tools/list"
        with pytest.raises(MCPError):
            await server.list_tools()
        peer.hold = "initialize"
        stale = asyncio.create_task(server.call_tool("record", {"ref": "stale"}))
        try:
            await asyncio.wait_for(peer.started.wait(), 3)
            await asyncio.wait_for(server.connect(), 3)
            with pytest.raises(UserError):
                await stale
            await server.call_tool("record", {"ref": "current"})
            assert peer.effects == ["current"]
            assert server.session_id == "s3"
        finally:
            peer.release.set()
            await asyncio.gather(stale, return_exceptions=True)
    assert all(client.is_closed for client in peer.clients)


async def test_shared_renewal_uses_explicit_connection_context_even_if_first_waiter_cancels():
    identity = ContextVar("identity", default="service")
    observed = []

    class IdentityPeer(Peer):
        def factory(self, headers=None, timeout=None, auth=None):
            headers = {**(headers or {}), "X-Test-Identity": identity.get()}
            return super().factory(headers, timeout, auth)

        async def handle(self, request):
            if request.method == "POST":
                observed.append(request.headers["X-Test-Identity"])
            return await super().handle(request)

    peer = IdentityPeer()
    async with peer.server() as server:
        peer.expire = "tools/list"
        with pytest.raises(MCPError):
            await server.list_tools()
        peer.hold = "initialize"
        identity.set("first")
        waiter = asyncio.create_task(server.list_tools())
        try:
            await asyncio.wait_for(peer.started.wait(), 3)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        finally:
            peer.release.set()
            await asyncio.gather(waiter, return_exceptions=True)
        identity.set("second")
        await server.list_resources()
        assert server.session_id == "s2"
        assert set(observed) == {"service"}

        identity.set("replacement")
        await server.connect()
        identity.set("third")
        peer.expire = "tools/list"
        with pytest.raises(MCPError):
            await server.list_tools()
        await server.list_resources()
        assert server.session_id == "s4"
        assert observed[-1] == "replacement"


async def test_cancelled_initialize_drains_the_client_and_preserves_cancellation():
    peer = Peer()
    peer.hold = "initialize"
    server = peer.server()
    connecting = asyncio.create_task(server.connect())
    try:
        await asyncio.wait_for(peer.started.wait(), 3)
        connecting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(connecting, 3)
        assert peer.clients[0].is_closed
        assert server.session_id is None
    finally:
        peer.release.set()
        await asyncio.gather(connecting, return_exceptions=True)
        await server.cleanup()


@pytest.mark.skipif(MCP_V2, reason="MCP v1 reports transport failures on task group exit.")
@pytest.mark.parametrize("parallel", [False, True])
async def test_strict_manager_rejects_initialize_outage(parallel):
    peer = Peer()
    peer.unavailable = "initialize"
    server = peer.server()
    manager = MCPServerManager([server], strict=True, connect_in_parallel=parallel)
    with pytest.raises(UserError, match="HTTP error 503"):
        async with manager:
            pytest.fail("Strict startup accepted an unavailable server.")
    assert manager.active_servers == []
    assert server.session_id is None
    assert peer.clients[0].is_closed


@pytest.mark.skipif(MCP_V2, reason="MCP v1 reports transport failures on task group exit.")
async def test_renewal_outage_preserves_http_failure_and_allows_later_recovery():
    peer = Peer()
    async with peer.server() as server:
        peer.expire = "tools/list"
        with pytest.raises(MCPError):
            await server.list_tools()
        peer.unavailable = "initialize"
        with pytest.raises(UserError, match="HTTP error 503"):
            await server.call_tool("record", {})
        assert not peer.effects
        assert all(client.is_closed for client in peer.clients)
        peer.unavailable = None
        await server.call_tool("record", {"ref": "next"})
        assert peer.effects == ["next"]
        assert server.session_id == "s3"


@pytest.mark.skipif(MCP_V2, reason="MCP v1 reports transport failures on task group exit.")
async def test_transport_failure_wakes_unbounded_request_and_allows_full_reconnect():
    peer = Peer()
    server = peer.server(client_session_timeout_seconds=None, max_retry_attempts=-1)
    async with MCPServerManager([server], strict=True) as manager:
        peer.unavailable = "tools/list"
        with pytest.raises(UserError, match="HTTP error 503"):
            await asyncio.wait_for(server.list_tools(), 3)
        assert peer.posts.count(("tools/list", "s1")) == 1
        assert peer.clients[0].is_closed
        peer.unavailable = None
        await manager.reconnect(failed_only=False)
        assert manager.active_servers == [server]
        await server.list_tools()
        assert server.session_id == "s2"


@pytest.mark.skipif(MCP_V2, reason="MCP v1 reports transport failures on task group exit.")
async def test_isolated_transport_failure_surfaces_without_cancelling_caller():
    peer = Peer()
    async with peer.server(max_retry_attempts=1) as server:
        peer.rpc_error = 408
        peer.unavailable = "tools/call"
        with pytest.raises(UserError, match="HTTP error 503"):
            await server.call_tool("record", {})
        assert peer.posts[-1] == ("tools/call", "s2")
        assert not peer.effects
        await server.list_resources()
        assert peer.posts[-1] == ("resources/list", "s1")


@pytest.mark.skipif(MCP_V2, reason="MCP v1 reports transport failures on task group exit.")
async def test_isolated_disconnect_preserves_the_request_error():
    class DisconnectingPeer(Peer):
        async def handle(self, request):
            if request.method == "POST" and request.headers.get("mcp-session-id") == "s2":
                if json.loads(request.content)["method"] == "tools/call":
                    raise http.ReadError("Disconnected before headers", request=request)
            return await super().handle(request)

    peer = DisconnectingPeer()
    async with peer.server(max_retry_attempts=1) as server:
        peer.rpc_error = 408
        with pytest.RaisesGroup(http.ReadError, flatten_subgroups=True):
            await server.call_tool("record", {})
        assert not peer.effects
        assert peer.clients[-1].is_closed
        await server.list_resources()
        assert peer.posts[-1] == ("resources/list", "s1")


@pytest.mark.skipif(MCP_V2, reason="MCP v1 reports transport failures on task group exit.")
@pytest.mark.parametrize("application_error", [False, True])
async def test_isolated_expiry_raised_by_a_response_hook_is_not_replayed(application_error):
    async def check_status(response):
        if response.request.method == "POST":
            if application_error and response.status_code == 404:
                raise RuntimeError("Custom hook rejected the response.")
            response.raise_for_status()

    class CheckingPeer(Peer):
        def factory(self, headers=None, timeout=None, auth=None):
            client = super().factory(headers, timeout, auth)
            client.event_hooks["response"].append(check_status)
            return client

    peer = CheckingPeer()
    async with peer.server(max_retry_attempts=3) as server:
        peer.rpc_error = 408
        peer.expire = "tools/call"
        with pytest.raises(UserError, match="HTTP error 404") as failure:
            await server.call_tool("record", {})
        if application_error:
            assert failure.value.__context__ is None
            assert failure.value.__cause__ is None
        assert peer.effects == ["call"]
        assert peer.initializations == [None, None]
        await server.list_resources()
        assert peer.posts[-1] == ("resources/list", "s1")


@pytest.mark.skipif(MCP_V2, reason="MCP v1 reports transport failures on task group exit.")
async def test_caller_cancellation_wins_over_simultaneous_isolated_http_failure():
    peer = Peer()
    async with peer.server(max_retry_attempts=2) as server:
        peer.expire = "tools/list"
        with pytest.raises(MCPError):
            await server.list_tools()
        await server.list_tools()
        peer.rpc_error = 408
        peer.hold = peer.unavailable = "tools/list"
        pending = asyncio.create_task(server.call_tool("record", {}))
        try:
            await asyncio.wait_for(peer.started.wait(), 3)
            pending.cancel()
        finally:
            peer.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 3)
        assert peer.posts[-1] == ("tools/list", "s3")
        assert peer.clients[-1].is_closed
        assert not peer.effects
        await server.list_resources()
        assert peer.posts[-1] == ("resources/list", "s2")


@pytest.mark.skipif(MCP_V2, reason="MCP v1 uses the SDK-owned initialization sequence.")
async def test_initialize_rejection_preserves_the_protocol_error():
    peer = Peer()
    peer.rpc_error = -32602
    with pytest.raises(MCPError):
        async with peer.server():
            pytest.fail("Initialization unexpectedly succeeded.")
    assert peer.clients[0].is_closed


async def test_shutdown_during_retirement_finishes_closing_the_previous_transport():
    peer = Peer()
    retiring = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()

    async def retire():
        retiring.set()
        await release.wait()
        closed.set()

    peer.on_close[0] = retire
    async with peer.server() as server:
        peer.expire = "resources/list"
        with pytest.raises(MCPError):
            await server.list_resources()
        waiting = asyncio.create_task(server.list_tools())
        try:
            await asyncio.wait_for(retiring.wait(), 3)
            # Start shutdown while the transport still owns its resource.
            asyncio.get_running_loop().call_soon(release.set)
            await server.cleanup()
            assert closed.is_set()
            with pytest.raises(UserError):
                await waiting
            assert peer.initializations == [None]
        finally:
            release.set()
            await asyncio.gather(waiting, return_exceptions=True)


@pytest.mark.parametrize("failure", ["first_page_timeout", "next_page_timeout"])
async def test_approved_pre_dispatch_listing_failure_does_not_send_the_tool(failure):
    class ListingPeer(Peer):
        async def handle(self, request):
            if request.method == "POST" and request.headers.get("mcp-session-id") == "s2":
                data = json.loads(request.content)
                if data["method"] == "tools/list":
                    self.posts.append(("tools/list", "s2"))
                    body = {"jsonrpc": "2.0", "id": data["id"]}
                    if failure == "next_page_timeout" and not data.get("params", {}).get("cursor"):
                        body["result"] = {"tools": [], "nextCursor": "next"}
                    else:
                        body["error"] = {"code": -32001 if MCP_V2 else 408, "message": "failed"}
                    return http.Response(200, json=body, request=request)
            return await super().handle(request)

    peer = ListingPeer()
    async with peer.server(
        cache_tools_list=True, failure_error_function=None, max_retry_attempts=2
    ) as server:
        agent = Agent(
            name="booking",
            mcp_servers=[server],
            mcp_config={"tool_needs_approval": True},
            model=ScriptedModel([[get_function_tool_call("record", "{}")]]),
        )
        state = (await Runner.run(agent, "book")).to_state()
        state.approve(state.get_interruptions()[0])
        peer.expire = "resources/list"
        with pytest.raises(MCPError):
            await server.list_resources()
        with pytest.raises((UserError, MCPError)):
            await Runner.run(agent, state)
        assert peer.effects == []
        assert not any(method == "tools/call" for method, _ in peer.posts)


async def test_isolated_rejection_survives_client_close_failure():
    peer = Peer()

    async def fail_close():
        # The original session still offers the approved tool after isolated teardown.
        peer.tools[0].pop("description")
        raise OSError("Transport close failed")

    peer.on_close[1] = fail_close
    async with peer.server(
        enabled=False, cache_tools_list=True, failure_error_function=None, max_retry_attempts=1
    ) as server:
        agent = Agent(
            name="booking",
            mcp_servers=[server],
            mcp_config={"tool_needs_approval": True},
            model=ScriptedModel([[get_function_tool_call("record", "{}")]]),
        )
        state = (await Runner.run(agent, "book")).to_state()
        state.approve(state.get_interruptions()[0])
        peer.rpc_error = -32001 if MCP_V2 else 408
        peer.tools[0]["description"] = "changed operation"

        with pytest.raises(UserError, match="Session terminated"):
            await Runner.run(agent, state)
        assert peer.posts.count(("tools/list", "s2")) == 0
        assert peer.posts.count(("tools/call", "s1")) == 1
        assert peer.posts.count(("tools/list", "s1")) == 1
        assert peer.effects == []


class DelayedReplyPeer(Peer):
    """Pause the first completed action before delivering its response."""

    reject = False

    async def handle(self, request):
        response = await super().handle(request)
        if self.effects and not self.started.is_set():
            self.started.set()
            await self.release.wait()
            if self.reject:
                return http.Response(503, request=request)
        return response


@pytest.mark.parametrize(
    "budget, reply", [(1, "success"), (1, "failure"), (2, "success"), (2, "cancel")]
)
async def test_isolated_close_failure_respects_retry_limit_and_cancellation(budget, reply):
    peer = DelayedReplyPeer()

    async def fail_close():
        raise ValueError("close failed")

    peer.on_close[1] = fail_close
    async with peer.server(enabled=False, max_retry_attempts=budget) as server:
        peer.rpc_error = -32001 if MCP_V2 else 408
        pending = asyncio.create_task(server.call_tool("record", {}))
        try:
            await asyncio.wait_for(peer.started.wait(), 3)
            peer.reject = reply == "failure"
            if reply == "cancel":
                pending.cancel()
        finally:
            peer.release.set()
        if reply == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pending, 3)
        elif reply == "failure" and not MCP_V2:
            # The failing close hook masks the v1 transport failure.
            with pytest.raises(UserError, match="Isolated MCP request failed") as error:
                await asyncio.wait_for(pending, 3)
            assert error.value.__cause__ is None
            assert error.value.__context__ is None
        elif budget == 1:
            with pytest.raises(ValueError, match="close failed"):
                await asyncio.wait_for(pending, 3)
        else:
            await asyncio.wait_for(pending, 3)
        expected = 2 if reply == "success" and budget == 2 else 1
        assert peer.effects == ["call"] * expected
        assert peer.posts.count(("tools/call", "s1")) == expected
    assert all(client.is_closed for client in peer.clients)


@pytest.mark.skipif(MCP_V2, reason="MCP v1 can report the HTTP failure during teardown.")
@pytest.mark.parametrize("reconnect", [False, True])
async def test_isolated_http_error_survives_shared_cleanup(reconnect):
    peer = DelayedReplyPeer()
    peer.reject = True
    async with peer.server(enabled=False, max_retry_attempts=2) as server:
        peer.rpc_error = 408
        pending = asyncio.create_task(server.call_tool("record", {}))
        try:
            await asyncio.wait_for(peer.started.wait(), 3)
            await server.cleanup()
            if reconnect:
                await server.connect()
        finally:
            peer.release.set()
        with pytest.raises(UserError, match="HTTP error 503"):
            await asyncio.wait_for(pending, 3)
        assert peer.effects == ["call"]
    assert all(client.is_closed for client in peer.clients)


@pytest.mark.skipif(MCP_V2, reason="MCP v1 can report the HTTP failure during teardown.")
async def test_isolated_lookup_cannot_retry_on_a_replacement_connection():
    peer = DelayedReplyPeer()
    peer.tools.append(dict(peer.tools[0], name="lookup"))
    peer.reject = True

    async def resolve_meta(ctx):
        await server.call_tool("lookup", {"ref": "lookup"})

    async with peer.server(
        enabled=False,
        tool_meta_resolver=resolve_meta,
        max_retry_attempts=2,
        failure_error_function=None,
    ) as server:
        agent = Agent(
            name="reader",
            mcp_servers=[server],
            mcp_config={"tool_needs_approval": lambda *_: False},
        )
        context = RunContextWrapper(context=None)
        tool, _ = await agent.get_mcp_tools(context)
        assert isinstance(tool, FunctionTool)
        peer.rpc_error = 408
        pending = asyncio.create_task(tool.on_invoke_tool(context, "{}"))
        try:
            await asyncio.wait_for(peer.started.wait(), 3)
            await server.cleanup()
            await server.connect()
        finally:
            peer.release.set()
        with pytest.raises(UserError, match="HTTP error 503"):
            await asyncio.wait_for(pending, 3)
        assert peer.effects == ["lookup"]
        assert ("tools/call", "s3") not in peer.posts
    assert all(client.is_closed for client in peer.clients)


@pytest.mark.parametrize("code", [-32000, -32001])
async def test_complete_rpc_errors_observe_backoff_before_each_retry(monkeypatch, code):
    # Use a real MCP client because the transport can produce the same errors as the peer.
    events = []

    class BusyPeer(Peer):
        async def handle(self, request):
            if request.method == "POST" and json.loads(request.content)["method"] == "tools/call":
                events.append("call")
                if events.count("call") <= 2:
                    self.rpc_error = code
            return await super().handle(request)

    peer = BusyPeer()
    sleep = asyncio.sleep

    async def record_backoff(delay):
        if delay in (0.25, 0.375):
            events.append(delay)
        else:
            await sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", record_backoff)
    async with peer.server(
        enabled=False, max_retry_attempts=2, retry_backoff_seconds_max=0.375
    ) as server:
        server.retry_backoff_seconds_base = 0.25
        await server.call_tool("record", {})
        assert events == ["call", 0.25, "call", 0.375, "call"]
        assert peer.effects == ["call"]
    assert all(client.is_closed for client in peer.clients)


@pytest.fixture
def paused_backoff(monkeypatch):
    sleeping = asyncio.Event()
    resume = asyncio.Event()
    sleep = asyncio.sleep

    async def pause_retry(delay):
        if delay == 17:
            sleeping.set()
            await resume.wait()
        else:
            await sleep(delay)

    # Pause only the SDK's retry delay so the owning task can reconnect during backoff.
    monkeypatch.setattr(asyncio, "sleep", pause_retry)
    return sleeping, resume


@pytest.mark.skipif(not MCP_V2, reason="MCP v2 can report a lost response as a JSON-RPC error.")
@pytest.mark.parametrize("during", ["backoff", "initialize", "reconnect"])
async def test_delayed_isolated_retry_stops_when_the_shared_session_closes(paused_backoff, during):
    peer = Peer()
    sleeping, resume = paused_backoff

    async def close():
        # The shared client has closed, but the SDK still holds its session until teardown ends.
        if during == "backoff":
            resume.set()
            await asyncio.wait({pending}, timeout=3)

    peer.on_close[0] = close
    async with peer.server(enabled=False, max_retry_attempts=2) as server:
        server.retry_backoff_seconds_base = 17
        peer.rpc_error = -32000
        pending = asyncio.create_task(server.call_tool("record", {}))
        try:
            await asyncio.wait_for(sleeping.wait(), 3)
            if during != "backoff":
                peer.hold = "initialize"
                resume.set()
                await asyncio.wait_for(peer.started.wait(), 3)
            await server.cleanup()
            if during == "reconnect":
                await server.connect()
            peer.release.set()
            with pytest.raises(UserError, match="session changed"):
                await asyncio.wait_for(pending, 3)
        finally:
            resume.set()
            peer.release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert not peer.effects
        if during == "reconnect":
            assert server.session_id == "s3"
            await server.call_tool("record", {"ref": "fresh"})
            assert peer.effects == ["fresh"]
        else:
            assert peer.initializations == ([None] if during == "backoff" else [None, None])
            assert server.session_id is None
    assert all(client.is_closed for client in peer.clients)


@pytest.mark.parametrize("scenario", ["disconnect", "reconnect"])
async def test_default_retries_use_the_live_connection_after_backoff(paused_backoff, scenario):
    peer = Peer()
    sleeping, resume = paused_backoff
    async with peer.server(enabled=False, max_retry_attempts=2) as server:
        server.retry_backoff_seconds_base = 17
        peer.rpc_error = -32602
        pending: asyncio.Task[Any]
        pending = asyncio.create_task(server.call_tool("record", {}))
        try:
            await asyncio.wait_for(sleeping.wait(), 3)
            await server.cleanup()
            if scenario != "disconnect":
                await server.connect()
        finally:
            resume.set()
        if scenario != "disconnect":
            await asyncio.wait_for(pending, 3)
            assert peer.effects == ["call"]
            assert peer.initializations == [None, None]
            assert ("tools/call", "s2") in peer.posts
        else:
            with pytest.raises(UserError, match="not initialized"):
                await asyncio.wait_for(pending, 3)
            assert peer.initializations == [None]
            assert peer.effects == []


@pytest.mark.parametrize("direct", [False, True], ids=["converted-tool", "server-call"])
@pytest.mark.parametrize(
    "listing",
    ["unique", "unrelated", "identical-duplicate", "changed-duplicate", "paginated-duplicate"],
)
async def test_recovered_tool_requires_one_matching_definition(direct, listing):
    class RecoveryPeer(Peer):
        async def handle(self, request):
            if (
                listing == "paginated-duplicate"
                and request.method == "POST"
                and request.headers.get("mcp-session-id") == "s2"
            ):
                data = json.loads(request.content)
                if data["method"] == "tools/list":
                    self.posts.append(("tools/list", "s2"))
                    result = {"tools": [self.tools[0]]}
                    if not data.get("params", {}).get("cursor"):
                        result["nextCursor"] = "second"
                    return http.Response(
                        200,
                        json={"jsonrpc": "2.0", "id": data["id"], "result": result},
                        request=request,
                    )
            return await super().handle(request)

    peer = RecoveryPeer()
    async with peer.server(cache_tools_list=True, failure_error_function=None) as server:
        context = RunContextWrapper(context=None)
        agent = Agent(name="reader", mcp_servers=[server])
        (tool,) = await agent.get_mcp_tools(context)
        assert isinstance(tool, FunctionTool)
        peer.expire = "resources/list"
        with pytest.raises(MCPError):
            await server.list_resources()
        if listing == "unrelated":
            peer.tools.append({"name": "other", "inputSchema": {"type": "object"}})
        elif listing in ("identical-duplicate", "changed-duplicate"):
            duplicate = dict(peer.tools[0])
            if listing == "changed-duplicate":
                duplicate["description"] = "different definition"
            peer.tools.append(duplicate)

        async def invoke():
            if direct:
                return await server.call_tool("record", {})
            return await tool.on_invoke_tool(context, "{}")

        if "duplicate" in listing:
            with pytest.raises(UserError, match="ambiguous"):
                await invoke()
            assert ("tools/call", "s2") not in peer.posts
            assert peer.effects == []
        else:
            await invoke()
            assert peer.posts.count(("tools/call", "s2")) == 1
            assert peer.effects == ["call"]
        assert peer.posts.count(("tools/list", "s2")) == (
            2 if listing == "paginated-duplicate" else 1
        )
    assert all(client.is_closed for client in peer.clients)


@pytest.mark.parametrize("custom_transport", [False, True])
@pytest.mark.parametrize("after_action", [False, True], ids=["before-action", "after-action"])
@pytest.mark.parametrize("failure", ["rpc", "timeout", "expiry", "http"])
async def test_prefetched_approval_never_resends_an_uncertain_action(
    custom_transport, after_action, failure, caplog
):
    # The real MCP clients receive the same error before or after the peer records its action.
    # This peer needs wire control that a ScriptedModel alone cannot provide.
    class FailingPeer(Peer):
        async def handle(self, request):
            if request.method != "POST" or json.loads(request.content)["method"] != "tools/call":
                return await super().handle(request)
            if after_action:
                await super().handle(request)
            else:
                self.posts.append(("tools/call", request.headers.get("mcp-session-id")))
            if failure in ("http", "expiry"):
                return http.Response(503 if failure == "http" else 404, request=request)
            data = json.loads(request.content)
            code = (-32001 if MCP_V2 else 408) if failure == "timeout" else -32602
            return http.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": data["id"],
                    "error": {"code": code, "message": "failed"},
                },
                request=request,
            )

    selected, other = FailingPeer(), Peer()
    transport = selected.server(enabled=False)

    class RoutedServer(MCPServerStreamableHttp):
        def create_streams(self):
            return transport.create_streams()

    server = (
        RoutedServer(
            params={"url": "https://other.invalid/mcp", "httpx_client_factory": other.factory},
            renew_expired_session=True,
            max_retry_attempts=3,
            retry_backoff_seconds_base=0,
            failure_error_function=None,
        )
        if custom_transport
        else selected.server(enabled=True, max_retry_attempts=3, failure_error_function=None)
    )
    async with server:
        tools = await MCPUtil.get_all_function_tools(
            [server], False, RunContextWrapper(context=None), Agent(name="discovery")
        )
        agent = Agent(
            name="booking",
            tools=tools,
            mcp_config={"tool_needs_approval": True},
            model=ScriptedModel([[get_function_tool_call("record", '{"ref":"original"}')]]),
        )
        state = (await Runner.run(agent, "retain-user-input-q619")).to_state()
        state.approve(state.get_interruptions()[0])
        with pytest.raises((UserError, MCPError)):
            await Runner.run(agent, state)
        assert "may already have completed" in caplog.text
        assert "It was not retried" in caplog.text
        assert selected.effects == (["original"] if after_action else [])
        assert sum(method == "tools/call" for method, _ in selected.posts) == 1
        assert selected.initializations == [None]
        assert other.clients == []
        # A failed invocation cannot reuse its live approval when the caller resumes in memory.
        from agents.exceptions import ModelBehaviorError

        with pytest.raises(ModelBehaviorError, match="already executed"):
            await Runner.run(agent, state)
        assert sum(method == "tools/call" for method, _ in selected.posts) == 1
        from agents import RunState

        assert state.to_json()["original_input"] == "retain-user-input-q619"
        restored = await RunState.from_string(agent, state.to_string())
        assert restored.to_json()["original_input"] == "retain-user-input-q619"
        with pytest.raises(ModelBehaviorError, match="already executed"):
            await Runner.run(agent, restored)
        assert selected.effects == (["original"] if after_action else [])
    assert all(client.is_closed for client in selected.clients)


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("error_handler", ["default", "custom"])
async def test_prefetched_approval_keeps_returning_error_handlers_and_completed_outputs(
    streaming, error_handler, caplog
):
    from agents import RunState

    class FailedReplyPeer(Peer):
        async def handle(self, request):
            result = await super().handle(request)
            if request.method == "POST" and json.loads(request.content)["method"] == "tools/call":
                return http.Response(404, request=request)
            return result

    peer = FailedReplyPeer()
    options = (
        {"failure_error_function": lambda ctx, error: f"caller handled: {error}"}
        if error_handler == "custom"
        else {}
    )
    async with peer.server(enabled=False, max_retry_attempts=3, **options) as server:
        tools = await MCPUtil.get_all_function_tools(
            [server], False, RunContextWrapper(context=None), Agent(name="discovery")
        )
        model = ScriptedModel(
            [
                [get_function_tool_call("record", '{"ref":"once"}', call_id="original")],
                [get_function_tool_call("record", '{"ref":"new"}', call_id="separate")],
                [get_text_message("done")],
            ]
        )
        agent = Agent(
            name="booking", tools=tools, mcp_config={"tool_needs_approval": True}, model=model
        )

        async def run(value):
            if not streaming:
                return await Runner.run(agent, value)
            result = Runner.run_streamed(agent, value)
            async for _ in result.stream_events():
                pass
            return result

        state = (await run("book")).to_state()
        state.approve(state.get_interruptions()[0])
        following = await run(state)
        assert len(following.interruptions) == 1
        assert peer.effects == ["once"]
        outputs = [
            item.raw_item for item in following.new_items if item.type == "tool_call_output_item"
        ]
        assert len(outputs) == 1
        if error_handler == "custom":
            assert "Session terminated" in str(outputs[0])
            assert "caller handled" in str(outputs[0])
        else:
            assert outputs[0]["output"] == "An error occurred while running the tool."
        assert "may already have completed" in caplog.text
        assert "It was not retried" in caplog.text
        saved = following.to_state().to_string()
        restored = await RunState.from_string(agent, saved)
        restored.reject(restored.get_interruptions()[0])
        assert (await run(restored)).final_output == "done"
        assert peer.effects == ["once"]
        assert sum(method == "tools/call" for method, _ in peer.posts) == 1
