"""Bridge executor byte streams to the MCP client's message streams."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage
from pydantic import TypeAdapter

from openai_agents.classic.mcp._compat import MCP_V2
from openai_agents.codex.engine import _native
from openai_agents.codex.sandbox import Sandbox

# Match the stock executor MCP transport's limit before decoding untrusted JSON.
_MAX_LINE_BYTES = 8 * 1024 * 1024
_MESSAGE: TypeAdapter[JSONRPCMessage] = TypeAdapter(JSONRPCMessage)


@asynccontextmanager
async def sandbox_streams(
    sandbox: Sandbox, argv: list[str], env: dict[str, str]
) -> AsyncIterator[
    tuple[
        MemoryObjectReceiveStream[SessionMessage | Exception],
        MemoryObjectSendStream[SessionMessage],
    ]
]:
    incoming, read = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write, outgoing = anyio.create_memory_object_stream[SessionMessage](0)
    process = await _native().open_mcp_stdio(json.dumps(sandbox._params()), argv, env)

    async def receive() -> None:
        line = bytearray()
        try:
            while (chunk := await process.receive()) is not None:
                parts = chunk.split(b"\n")
                for index, part in enumerate(parts):
                    if len(line) + len(part) > _MAX_LINE_BYTES:
                        return
                    line.extend(part)
                    if index < len(parts) - 1:
                        message = _MESSAGE.validate_json(line, by_name=False)
                        line.clear()
                        await incoming.send(SessionMessage(message))
        except (ValueError, RuntimeError, anyio.BrokenResourceError, anyio.ClosedResourceError):
            # Close the session without forwarding executor diagnostics or malformed data.
            return
        finally:
            # A client can issue another request after EOF, even with no read timeout.
            # Close both directions so that request cannot reach the process or hang.
            outgoing.close()
            incoming.close()

    async def send() -> None:
        try:
            async for item in outgoing:
                data = item.message.model_dump_json(
                    by_alias=True, exclude_unset=MCP_V2, exclude_none=not MCP_V2
                )
                await process.write((data + "\n").encode())
        except (RuntimeError, anyio.ClosedResourceError):
            return
        finally:
            outgoing.close()
            incoming.close()

    try:
        async with read, write, anyio.create_task_group() as tasks:
            tasks.start_soon(receive)
            tasks.start_soon(send)
            try:
                yield read, write
            finally:
                tasks.cancel_scope.cancel()
    finally:
        with anyio.CancelScope(shield=True):
            await process.close()
