"""Private stdio adapter embedded in the native SDK at build time."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from importlib.metadata import version
from typing import Any, TextIO

import anyio
from mcp import ClientSession, StdioServerParameters, stdio_client, stdio_server
from mcp.server.lowlevel import Server
from mcp.types import CallToolResult, ListToolsResult, TextContent


@dataclass
class _Check:
    arguments: dict[str, Any]
    thread_id: str
    deadline: float
    reply: asyncio.Future[bool]

    def remaining(self) -> float:
        return self.deadline - asyncio.get_running_loop().time()

    async def decide(self, client: ClientSession, tool: str) -> None:
        if self.reply.done():
            return
        result = await asyncio.wait_for(
            client.call_tool(tool, self.arguments, meta={"threadId": self.thread_id}),
            self.remaining(),
        )
        if not self.reply.done():
            self.reply.set_result(_allowed(result))


async def _serve_policy(
    queue: asyncio.Queue[_Check], server: StdioServerParameters, tool: str, errors: TextIO
) -> None:
    # One transport handles decisions. An expired transport can finish closing
    # in its own task without using up the next request's deadline.
    slots = asyncio.Semaphore(2)

    async def serve(check: _Check, retired: asyncio.Event) -> None:
        try:
            async with slots:
                if check.reply.done():
                    return
                async with (
                    stdio_client(server, errlog=errors) as streams,
                    ClientSession(*streams) as client,
                ):
                    try:
                        await asyncio.wait_for(client.initialize(), check.remaining())
                        while True:
                            await check.decide(client, tool)
                            check = await queue.get()
                    finally:
                        # Stop consuming requests before MCP starts its shutdown grace period.
                        retired.set()
        except Exception:
            if not check.reply.done():
                check.reply.set_result(False)
        finally:
            # Also release the queue if opening the connection failed.
            retired.set()

    async with anyio.create_task_group() as tasks:
        while True:
            check = await queue.get()
            if not check.reply.done():
                retired = asyncio.Event()
                tasks.start_soon(serve, check, retired)
                await retired.wait()


def _allowed(result: CallToolResult) -> bool:
    # The wire aliases are stable across MCP 1 and 2. FastMCP also wraps
    # a typed string return in structuredContent. Reject conflicting decisions.
    if not isinstance(result, CallToolResult):
        return False
    wire = result.model_dump(by_alias=True)
    return (
        wire.get("isError") is False
        and len(result.content) == 1
        and isinstance(result.content[0], TextContent)
        and result.content[0].text == "allow"
        and wire.get("structuredContent") in (None, {"result": "allow"})
    )


async def _main(errors: TextIO) -> None:
    policy = json.loads(os.environ.pop("AGENTS_MCP_HOOK"))
    timeout = policy["timeout"]
    backend = StdioServerParameters(
        command=policy["command"], args=policy["args"], cwd=policy["cwd"]
    )
    queue: asyncio.Queue[_Check] = asyncio.Queue()

    async def decide(name: str, arguments: dict[str, Any], thread_id: str | None) -> CallToolResult:
        allowed = False
        if (
            name == "check"
            and thread_id
            and set(arguments) == {"tool_name", "tool_input", "tool_use_id"}
        ):
            loop = asyncio.get_running_loop()
            check = _Check(arguments, thread_id, loop.time() + timeout, loop.create_future())
            queue.put_nowait(check)
            try:
                allowed = await asyncio.wait_for(check.reply, timeout)
            except asyncio.TimeoutError:
                pass
        # Never expose a policy response or error to the model. A successful
        # check leaves later hooks and application approval in control.
        text = "{}" if allowed else '{"decision":"block","reason":"MCP policy denied this call."}'
        return CallToolResult(content=[TextContent(type="text", text=text)])

    # Only native hooks call the fixed method by name. Never proxy discovery,
    # resource handlers, server instructions or notifications from the backend.
    server: Any = Server
    if version("mcp").startswith("1."):
        adapter = server("policy")

        async def empty_catalog() -> list[Any]:
            return []

        async def call_v1(name: str, arguments: dict[str, Any]) -> CallToolResult:
            meta = adapter.request_context.meta
            return await decide(name, arguments, getattr(meta, "threadId", None))

        adapter.list_tools()(empty_catalog)
        adapter.call_tool(validate_input=False)(call_v1)
    else:

        async def list_tools(_context: Any, _params: Any) -> ListToolsResult:
            return ListToolsResult(tools=[])

        async def call_tool(context: Any, params: Any) -> CallToolResult:
            return await decide(
                params.name, params.arguments or {}, (context.meta or {}).get("threadId")
            )

        adapter = server("policy", on_list_tools=list_tools, on_call_tool=call_tool)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(_serve_policy, queue, backend, policy["tool"], errors)
        async with stdio_server() as (read, write):
            await adapter.run(read, write, adapter.create_initialization_options())
        tasks.cancel_scope.cancel()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    with open(os.devnull, "w") as errors:
        asyncio.run(_main(errors))
