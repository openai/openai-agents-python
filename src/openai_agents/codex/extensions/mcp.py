"""Expose application-owned MCP connections as Codex function tools."""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Awaitable, Callable, Collection
from copy import deepcopy
from typing import Any, TypeAlias

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from referencing import Registry

from openai_agents.classic.mcp import MCPServerSse, MCPServerStdio, MCPServerStreamableHttp
from openai_agents.classic.mcp._compat import (
    result_is_error,
    result_structured_content,
    tool_input_schema,
)
from openai_agents.codex.tool import FunctionTool

_Server: TypeAlias = MCPServerStdio | MCPServerSse | MCPServerStreamableHttp
_OutputTransform: TypeAlias = Callable[[dict[str, Any]], str | Awaitable[str]]


def _reject_patterns(schema: dict[str, Any]) -> None:
    # Local references can target arbitrary nested objects. Inspect all of
    # them before jsonschema can compile or run a server-supplied regex.
    pending: list[Any] = [schema]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if isinstance(value.get("pattern"), str) or "patternProperties" in value:
                raise ValueError("MCP schemas cannot use pattern or patternProperties")
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


async def mcp_tools(
    server: _Server,
    *,
    server_name: str,
    allowed_tools: Collection[str],
    max_output_chars: int,
    output_transform: _OutputTransform | None = None,
    needs_approval: bool = False,
) -> list[FunctionTool]:
    """Discover an explicit allowlist on an already connected MCP server.

    Pass the returned ``FunctionTool`` objects to ``Agent.tools``.
    Use a distinct ``server_name`` for each server in an agent.

    Lifecycle:
        - Connect and clean up in the application's owning task.
        - Configure ``max_retry_attempts=0``; this adapter never replays calls.
        - Discovery bypasses the tool cache and binds authorization to this session.
        - After a failed/cancelled call or reconnect, discard these tools and rediscover.
        - Classic runner approval policies and guardrails are not used.
        - Use ``allowed_tools`` and optionally root ``needs_approval`` for authorization.

    Output policy:
        - Only text blocks and structured content are supported.
        - The transform receives content strings and structuredContent, without MCP metadata.
        - A synchronous or asynchronous transform must return text; failures have no raw fallback.
        - The JSON envelope preserves ``isError`` separately from transformed ``output``.
        - The limit counts the entire envelope's characters; oversized output raises.
        - The limit bounds model exposure, not transport memory or tokens.
        - Native failure status is unavailable through the stock text-only function callback.

    Schemas use Draft 2020-12 with local references and no remote retrieval.
    Discovery rejects pattern and patternProperties to avoid running untrusted regexes.
    """
    if not isinstance(server, (MCPServerStdio, MCPServerSse, MCPServerStreamableHttp)):
        raise TypeError("Use a session-backed MCP server with application-owned lifecycle")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", server_name):
        raise ValueError("server_name must contain only letters, digits, underscores or hyphens")
    if isinstance(allowed_tools, str):
        raise TypeError("allowed_tools must be a collection of tool names")
    if (
        isinstance(max_output_chars, bool)
        or not isinstance(max_output_chars, int)
        or max_output_chars <= 0
    ):
        raise ValueError("max_output_chars must be a positive integer")
    if server.max_retry_attempts != 0:
        raise ValueError("MCP call retries must be disabled (max_retry_attempts=0)")
    session = server.session
    if session is None:
        raise RuntimeError("Connect the MCP server before discovery")
    allowed = frozenset(allowed_tools)
    server.invalidate_tools_cache()  # type: ignore[no-untyped-call]
    discovered = await server.list_tools()
    if server.session is not session:
        raise RuntimeError("MCP connection changed during discovery; repeat discovery")
    selected = [tool for tool in discovered if tool.name in allowed]
    if {tool.name for tool in selected} != allowed:
        raise ValueError("Unknown MCP tools in allowed_tools")
    if len(selected) != len(allowed):
        raise ValueError("Duplicate MCP tool names in discovery")
    valid = True

    def check_connection() -> None:
        nonlocal valid
        if server.session is not session:
            valid = False
        if not valid:
            raise RuntimeError("MCP tools need fresh discovery and authorization")
        if server.max_retry_attempts != 0:
            raise ValueError("MCP call retries must be disabled (max_retry_attempts=0)")

    def make_tool(name: str, description: str, schema: dict[str, Any]) -> FunctionTool:
        qualified = f"mcp_{len(server_name)}_{server_name}_{name}"
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", qualified):
            raise ValueError(
                "Qualified MCP tool names must use ASCII name characters and fit in 64 characters"
            )
        schema = deepcopy(schema)
        if schema.get("$schema", "https://json-schema.org/draft/2020-12/schema") != (
            "https://json-schema.org/draft/2020-12/schema"
        ):
            raise ValueError("MCP tool schemas must use JSON Schema Draft 2020-12")
        _reject_patterns(schema)
        Draft202012Validator.check_schema(schema)
        # An empty registry permits local references without retrieving remote resources.
        validator = Draft202012Validator(schema, registry=Registry())

        async def handler(arguments: dict[str, Any]) -> str:
            nonlocal valid
            check_connection()
            if not validator.is_valid(arguments):
                raise ValueError("Invalid MCP tool arguments")
            try:
                result = await server.call_tool(name, arguments)
            except BaseException:
                valid = False
                raise
            check_connection()
            if any(block.type != "text" for block in result.content):
                raise ValueError("Only MCP text content and structured content are supported")
            payload = {
                "content": [block.text for block in result.content if block.type == "text"],
                "structuredContent": result_structured_content(result),
            }
            output = (
                json.dumps(payload, ensure_ascii=False, allow_nan=False)
                if output_transform is None
                else output_transform(payload)
            )
            if inspect.isawaitable(output):
                output = await output
            if not isinstance(output, str):
                raise TypeError("MCP output_transform must return text")
            check_connection()
            envelope = json.dumps(
                {"isError": bool(result_is_error(result)), "output": output},
                ensure_ascii=False,
                allow_nan=False,
            )
            if len(envelope) > max_output_chars:
                raise ValueError("MCP output exceeds max_output_chars limit")
            return envelope

        return FunctionTool(
            name=qualified,
            description=description,
            parameters=deepcopy(schema),
            handler=handler,
            needs_approval=needs_approval,
        )

    return [
        make_tool(tool.name, tool.description or "", tool_input_schema(tool)) for tool in selected
    ]
