"""Private stdio adapter launched by the native harness, outside the agent's catalog."""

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


async def _serve_policy(
    queue: asyncio.Queue[_Check], server: StdioServerParameters, tool: str, errors: TextIO
) -> None:
    # Only this task enters and exits the MCP transport's cancel scopes. Drop a
    # broken connection without retrying a decision that may already have run.
    while True:
        check = await queue.get()
        if check.reply.done():
            continue
        try:
            async with (
                stdio_client(server, errlog=errors) as streams,
                ClientSession(*streams) as client,
            ):
                await asyncio.wait_for(client.initialize(), check.remaining())
                while True:
                    if not check.reply.done():
                        meta = {"threadId": check.thread_id}
                        result = await asyncio.wait_for(
                            client.call_tool(tool, check.arguments, meta=meta), check.remaining()
                        )
                        if not check.reply.done():
                            check.reply.set_result(_allowed(result))
                    check = await queue.get()
        except Exception:
            if not check.reply.done():
                check.reply.set_result(False)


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
