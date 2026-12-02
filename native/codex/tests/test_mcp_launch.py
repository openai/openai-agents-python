from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import anyio
import pytest
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp.server.lowlevel import Server
from mcp.shared.message import SessionMessage
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from openai_agents.classic.mcp import MCPServerStdio
from openai_agents.classic.mcp._compat import MCP_V2, MCPError
from openai_agents.codex import function_tool

Streams = tuple[
    MemoryObjectReceiveStream[SessionMessage | Exception], MemoryObjectSendStream[SessionMessage]
]


class MemoryPeer:
    # A real MCP peer exercises initialization and cleanup in the owning task.
    def __init__(self) -> None:
        self.opened: list[Streams] = []
        self.closed: list[Streams] = []
        self.entered = asyncio.Event()
        self.handshake_started = asyncio.Event()
        self.fail_entry = False
        self.block_entry = False
        self.block_handshake = False
        self.reject_handshake = False
        self.tool_started = asyncio.Event()
        self.block_tool = False
        self.crash = asyncio.Event()
        self.crashed = asyncio.Event()

    def assert_closed(self) -> None:
        assert self.closed == self.opened
        for read, write in self.closed:
            assert read.statistics().open_receive_streams == 0
            assert write.statistics().open_send_streams == 0

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[Streams]:
        outgoing, peer_read = anyio.create_memory_object_stream[SessionMessage](1)
        peer_write, incoming = anyio.create_memory_object_stream[SessionMessage | Exception](1)
        streams = incoming, outgoing
        self.opened.append(streams)
        try:
            async with outgoing, peer_read, peer_write, incoming:
                self.entered.set()
                if self.fail_entry:
                    raise RuntimeError("Launch denied")
                if self.block_entry:
                    await anyio.sleep_forever()

                async def list_tools() -> list[Tool]:
                    return [Tool(name="echo", inputSchema={"type": "object"})]

                async def call_tool(_name: str, arguments: dict[str, Any]) -> list[TextContent]:
                    self.tool_started.set()
                    if self.block_tool:
                        await anyio.sleep_forever()
                    return [TextContent(type="text", text=str(arguments["text"]))]

                if MCP_V2:

                    async def on_list_tools(_ctx: Any, _params: Any) -> ListToolsResult:
                        return ListToolsResult(tools=await list_tools())

                    async def on_call_tool(_ctx: Any, params: Any) -> CallToolResult:
                        return CallToolResult(
                            content=await call_tool(params.name, params.arguments)
                        )

                    peer: Server[Any] = Server(
                        "memory-peer", on_list_tools=on_list_tools, on_call_tool=on_call_tool
                    )
                else:
                    peer = Server("memory-peer")
                    peer.list_tools()(list_tools)
                    peer.call_tool()(call_tool)

                async def serve() -> None:
                    if self.reject_handshake:
                        await peer_write.aclose()
                    elif self.block_handshake:
                        await peer_read.receive()
                        self.handshake_started.set()
                        await anyio.sleep_forever()
                    else:
                        await peer.run(peer_read, peer_write, peer.create_initialization_options())

                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(serve)

                    async def crash_peer() -> None:
                        await self.crash.wait()
                        await peer_write.aclose()
                        self.crashed.set()

                    tasks.start_soon(crash_peer)
                    try:
                        yield streams
                    finally:
                        tasks.cancel_scope.cancel()
        finally:
            self.closed.append(streams)


def make_server(peer: MemoryPeer) -> MCPServerStdio:
    return MCPServerStdio(
        params={"command": "must-never-be-launched"},
        streams_factory=peer,
        client_session_timeout_seconds=1,
    )


def test_caller_streams_support_tools_cleanup_and_fresh_reconnect() -> None:
    async def scenario() -> None:
        peer = MemoryPeer()
        server = make_server(peer)
        cache: list[str] = []

        @function_tool
        async def echo(text: str) -> str:
            result = await server.call_tool("echo", {"text": text})
            content = result.content[0]
            assert isinstance(content, TextContent)
            cache.append(content.text)
            return content.text

        for text in ("first", "second"):
            async with server:
                assert [tool.name for tool in await server.list_tools()] == ["echo"]
                assert echo.handler is not None
                output = echo.handler({"text": text})
                assert inspect.isawaitable(output)
                assert await output == text
            assert server.session is None
            assert len(peer.closed) == len(peer.opened)
        assert cache == ["first", "second"]
        assert peer.opened[0][0] is not peer.opened[1][0]
        assert peer.opened[0][1] is not peer.opened[1][1]
        await server.cleanup()
        assert len(peer.closed) == 2
        peer.assert_closed()

    asyncio.run(scenario())


def test_default_launcher_keeps_receiving_existing_stdio_parameters() -> None:
    async def scenario() -> None:
        peer = MemoryPeer()
        server = MCPServerStdio(params={"command": "default-launch", "args": ["argument"]})
        with patch("openai_agents.classic.mcp.server.stdio_client", return_value=peer()) as launch:
            async with server:
                assert [tool.name for tool in await server.list_tools()] == ["echo"]
        launch.assert_called_once_with(server.params)
        peer.assert_closed()

    asyncio.run(scenario())


def test_factory_failure_propagates_without_default_spawn_and_allows_retry() -> None:
    async def scenario() -> None:
        peer = MemoryPeer()
        peer.fail_entry = True
        server = make_server(peer)
        with pytest.raises(RuntimeError, match="Launch denied"):
            await server.connect()
        assert server.session is None
        assert peer.closed == peer.opened
        peer.fail_entry = False
        async with server:
            assert [tool.name for tool in await server.list_tools()] == ["echo"]
        assert len(peer.closed) == 2
        peer.assert_closed()

    asyncio.run(scenario())


def test_handshake_failure_closes_caller_streams_and_allows_retry() -> None:
    async def scenario() -> None:
        peer = MemoryPeer()
        peer.reject_handshake = True
        server = make_server(peer)
        if MCP_V2:
            with pytest.RaisesGroup(
                pytest.RaisesExc(MCPError, match="Connection closed"), flatten_subgroups=True
            ):
                await server.connect()
        else:
            with pytest.raises(MCPError, match="Connection closed"):
                await server.connect()
        assert server.session is None
        assert peer.closed == peer.opened
        peer.reject_handshake = False
        async with server:
            assert [tool.name for tool in await server.list_tools()] == ["echo"]
        assert len(peer.closed) == 2
        peer.assert_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["entry", "handshake"])
def test_connect_cancellation_closes_caller_resources(stage: str) -> None:
    async def scenario() -> None:
        peer = MemoryPeer()
        peer.block_entry = stage == "entry"
        peer.block_handshake = stage == "handshake"
        server = make_server(peer)
        connecting = asyncio.create_task(server.connect())
        ready = peer.entered if stage == "entry" else peer.handshake_started
        try:
            await asyncio.wait_for(ready.wait(), 5)
        finally:
            connecting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await connecting
        assert server.session is None
        assert peer.closed == peer.opened
        peer.block_entry = peer.block_handshake = False
        async with server:
            assert [tool.name for tool in await server.list_tools()] == ["echo"]
        assert len(peer.closed) == 2
        peer.assert_closed()

    asyncio.run(scenario())


def test_tool_cancellation_preserves_connection_until_cleanup() -> None:
    async def scenario() -> None:
        peer = MemoryPeer()
        peer.block_tool = True
        server = make_server(peer)
        async with server:
            calling = asyncio.create_task(server.call_tool("echo", {"text": "cancel"}))
            try:
                await asyncio.wait_for(peer.tool_started.wait(), 5)
            finally:
                calling.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await calling
            assert not peer.closed
            assert [tool.name for tool in await server.list_tools()] == ["echo"]
        assert peer.closed == peer.opened
        peer.assert_closed()

    asyncio.run(scenario())


def test_disconnected_peer_allows_explicit_cleanup_and_reconnect() -> None:
    async def scenario() -> None:
        peer = MemoryPeer()
        server = make_server(peer)
        async with server:
            peer.crash.set()
            await asyncio.wait_for(peer.crashed.wait(), 5)
            with pytest.raises((MCPError, anyio.ClosedResourceError)):
                await server.call_tool("echo", {"text": "lost"})
        assert peer.closed == peer.opened
        peer.crash = asyncio.Event()
        async with server:
            result = await server.call_tool("echo", {"text": "reconnected"})
            assert result.content == [TextContent(type="text", text="reconnected")]
        assert len(peer.closed) == 2
        peer.assert_closed()

    asyncio.run(scenario())
