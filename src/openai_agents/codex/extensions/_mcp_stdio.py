"""Bridge executor byte streams to the MCP client's message streams."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage
from pydantic import TypeAdapter, ValidationError

from openai_agents.classic.exceptions import _base_exception_group_exceptions
from openai_agents.classic.mcp import MCPServerStdio
from openai_agents.classic.mcp._compat import MCP_V2, is_mcp_timeout_error, mcp_error_code
from openai_agents.codex.engine import _native
from openai_agents.codex.sandbox import Sandbox

# Match the stock executor MCP transport's limit before decoding untrusted JSON.
_MAX_LINE_BYTES = 8 * 1024 * 1024
_MESSAGE: TypeAdapter[JSONRPCMessage] = TypeAdapter(JSONRPCMessage)


def _initialization_failure(error: BaseException) -> str:
    # The v2 transport wraps the client error in nested task groups.
    while (children := _base_exception_group_exceptions(error)) and len(children) == 1:
        error = children[0]
    if isinstance(error, TimeoutError) or is_mcp_timeout_error(error):
        return "MCP initialization timed out"
    if isinstance(error, ValidationError):
        return "invalid MCP initialization response"
    if mcp_error_code(error) is not None:
        return "MCP initialization rejected by server"
    return "MCP initialization failed"


class SandboxMCPStartupError(RuntimeError):
    """A sanitized startup failure with an explicitly requested stderr tail.

    ``stderr_tail`` contains at most the final 8 KiB of raw executor stderr. It can
    contain secrets. It is empty unless the server enables ``startup_stderr``.
    The exception message excludes stderr, including when capture is enabled.
    """

    def __init__(self, reason: str, *, stderr_tail: bytes = b"") -> None:
        super().__init__(f"Cannot start MCP server on sandbox: {reason}")
        self.stderr_tail = stderr_tail


class _SandboxMCPServerStdio(MCPServerStdio):
    _startup_reason: str | None = None
    _startup_stderr_capture: Callable[[], bytes] | None = None

    def _capture_startup_stderr(self, finish: Callable[[], bytes]) -> None:
        self._startup_stderr_capture = finish

    def _startup_failed(self, reason: str) -> None:
        self._startup_reason = reason

    async def connect(self) -> None:
        self._startup_reason = None
        reason = None
        stderr_tail = b""
        try:
            await super().connect()  # type: ignore[no-untyped-call]
        except Exception as error:
            # Replace initialization failures after cleanup without retaining peer data.
            reason = self._startup_reason or _initialization_failure(error)
        finally:
            # Clear capture on success, failure and cancellation; keep bytes only for failures.
            capture = self._startup_stderr_capture
            self._startup_stderr_capture = None
            if capture is not None:
                if reason is None:
                    capture()
                else:
                    stderr_tail = capture()
        if reason is not None:
            raise SandboxMCPStartupError(reason, stderr_tail=stderr_tail)


@asynccontextmanager
async def sandbox_streams(
    sandbox: Sandbox,
    argv: list[str],
    env: dict[str, str],
    *,
    startup_failure: Callable[[str], None],
    startup_stderr: Callable[[Callable[[], bytes]], None] | None = None,
) -> AsyncIterator[
    tuple[
        MemoryObjectReceiveStream[SessionMessage | Exception],
        MemoryObjectSendStream[SessionMessage],
    ]
]:
    incoming, read = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write, outgoing = anyio.create_memory_object_stream[SessionMessage](0)
    try:
        process = await _native().open_mcp_stdio(
            json.dumps(sandbox._params()), argv, env, startup_stderr is not None
        )
    except RuntimeError as error:
        # The native adapter only emits SDK-generated launch and connection reasons.
        startup_failure(str(error).removeprefix("Cannot start MCP server on sandbox: "))
        raise

    if startup_stderr is not None:
        startup_stderr(process.finish_startup_stderr)

    async def receive() -> None:
        line = bytearray()
        try:
            while (chunk := await process.receive()) is not None:
                parts = chunk.split(b"\n")
                for index, part in enumerate(parts):
                    if len(line) + len(part) > _MAX_LINE_BYTES:
                        startup_failure("MCP protocol message exceeds the size limit")
                        return
                    line.extend(part)
                    if index < len(parts) - 1:
                        message = _MESSAGE.validate_json(line, by_name=False)
                        line.clear()
                        await incoming.send(SessionMessage(message))
        except ValueError:
            startup_failure("malformed MCP protocol message")
        except RuntimeError as error:
            # The native adapter never includes executor diagnostics in these errors.
            startup_failure(str(error))
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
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
