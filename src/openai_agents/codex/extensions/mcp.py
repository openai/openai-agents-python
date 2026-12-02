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


def _json_size(value: Any) -> int:
    """Bound traversal before copying a schema or calling the synchronous validator."""
    nodes = 0
    text_bytes = 0

    def visit(item: Any, depth: int) -> None:
        nonlocal nodes, text_bytes
        nodes += 1
        if depth > 32 or nodes > 2048:
            raise ValueError("MCP JSON exceeds the depth or size limit")
        if isinstance(item, str):
            if len(item) > 65536 - text_bytes:
                raise ValueError("MCP JSON exceeds the text limit")
            text_bytes += len(item.encode())
            if text_bytes > 65536:
                raise ValueError("MCP JSON exceeds the text limit")
        elif isinstance(item, dict):
            for key, child in item.items():
                visit(key, depth + 1)
                visit(child, depth + 1)
        elif isinstance(item, list):
            for child in item:
                visit(child, depth + 1)

    visit(value, 0)
    return nodes


_LEAF_KEYWORDS = frozenset(
    {
        "type",
        "title",
        "description",
        "default",
        "examples",
        "format",
        "readOnly",
        "writeOnly",
        "deprecated",
        "$comment",
        "enum",
        "const",
        "required",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "minProperties",
        "maxProperties",
    }
)


def _schema_cost(schema: dict[str, Any]) -> int:
    # Visit only schema positions. A property named "pattern" is ordinary data.
    # Count repeated references on every path, including acyclic fan-out.
    definitions = schema.get("$defs", {})
    cost = 0

    def visit(node: Any, depth: int) -> None:
        nonlocal cost
        cost += 1
        if depth > 24 or cost > 512:
            raise ValueError("MCP schema is too complex")
        if isinstance(node, bool):
            return
        if not isinstance(node, dict):
            raise ValueError("Expected an MCP schema object")
        for key, value in node.items():
            if key in _LEAF_KEYWORDS:
                if key in ("enum", "required") and isinstance(value, list):
                    cost += len(value)
                    if cost > 512:
                        raise ValueError("MCP schema is too complex")
            elif key == "$schema" and node is schema:
                continue
            elif key == "$ref":
                if not isinstance(value, str) or not re.fullmatch(r"#/\$defs/[\w.-]+", value):
                    raise ValueError("MCP schemas require a local $defs reference")
                name = value.rsplit("/", 1)[1]
                if not isinstance(definitions, dict) or name not in definitions:
                    raise ValueError("Unknown MCP schema reference")
                visit(definitions[name], depth + 1)
            elif key == "properties" or (key == "$defs" and node is schema):
                if not isinstance(value, dict):
                    raise ValueError("Expected an MCP schema mapping")
                for child in value.values():
                    visit(child, depth + 1)
            elif key in ("items", "additionalProperties"):
                visit(value, depth + 1)
            elif key in ("allOf", "anyOf", "oneOf", "prefixItems") and isinstance(value, list):
                for child in value:
                    visit(child, depth + 1)
            elif key == "uniqueItems" and value is False:
                continue
            else:
                raise ValueError(f"Unsupported MCP schema keyword: {key}")

    visit(schema, 0)
    return cost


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
        - Set ``max_list_pages`` to a positive integer to bound discovery.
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

    Use a bounded subset of Draft 2020-12 with local, nonrecursive ``#/$defs/name``
    references. Discovery rejects unsupported keywords, including regular
    expressions and array uniqueness checks. Schemas and arguments each allow
    32 levels, 2,048 JSON nodes (including keys) and 64 KiB of text. An expanded
    schema allows 24 levels and 512 entries (subschemas, enum values and required
    names). The entry count times the argument node count cannot exceed 32,768.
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
    pages = server.max_list_pages
    if isinstance(pages, bool) or not isinstance(pages, int) or pages < 1:
        raise ValueError("Set max_list_pages to a positive integer before discovery")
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
        _json_size(schema)
        schema = deepcopy(schema)
        if schema.get("$schema", "https://json-schema.org/draft/2020-12/schema") != (
            "https://json-schema.org/draft/2020-12/schema"
        ):
            raise ValueError("MCP tool schemas must use JSON Schema Draft 2020-12")
        cost = _schema_cost(schema)
        Draft202012Validator.check_schema(schema)
        # An empty registry permits local references without retrieving remote resources.
        validator = Draft202012Validator(schema, registry=Registry())

        async def handler(arguments: dict[str, Any]) -> str:
            nonlocal valid
            check_connection()
            if _json_size(arguments) * cost > 32768:
                raise ValueError("MCP arguments exceed the validation work limit")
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
