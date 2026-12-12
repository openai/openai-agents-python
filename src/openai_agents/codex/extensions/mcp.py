"""Expose application-owned MCP connections as Codex function tools."""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from io import StringIO
from typing import Any, Literal, TypeAlias

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from mcp import Tool as MCPTool
from pydantic import BaseModel
from referencing import Registry

from openai_agents.classic.mcp import MCPServerSse, MCPServerStdio, MCPServerStreamableHttp
from openai_agents.classic.mcp._compat import (
    result_has_structured_content,
    result_is_error,
    result_structured_content,
    tool_input_schema,
    tool_output_schema,
)
from openai_agents.codex.extensions._mcp_stdio import (
    SandboxMCPStartupError as SandboxMCPStartupError,
    _SandboxMCPServerStdio,
    sandbox_streams,
)
from openai_agents.codex.items import ToolCallOutputItem
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.tool import (
    FunctionTool,
    InputGuardrail,
    OutputGuardrail,
    _MCPHandler,
    _MCPResultTool,
    _MCPReviewRevoked,
)

_Server: TypeAlias = MCPServerStdio | MCPServerSse | MCPServerStreamableHttp
_OutputTransform: TypeAlias = Callable[[dict[str, Any]], str | Awaitable[str]]


@dataclass(frozen=True, kw_only=True)
class MCPToolOutcome:
    """Represent an MCP call's identifier and statuses without retaining its output.

    callback_success reports SDK callback success. mcp_is_error reports the MCP
    error status when known. Either status can be None.
    """

    call_id: str | None
    callback_success: bool | None
    mcp_is_error: bool | None


def mcp_tool_outcome(item: ToolCallOutputItem) -> MCPToolOutcome:
    """Extract the outcome of an identified MCP tool call.

    Match item.call_id to a tool call from mcp_tools before calling this function.
    The application owns this identification. JSON content alone cannot identify
    an MCP tool. callback_success copies the SDK callback status. mcp_is_error
    is None for rejected calls and missing or malformed result envelopes.

    The returned outcome retains neither output text nor MCP metadata. The
    original item remains unchanged. Handle Python callback failures through
    ToolError.call_id and command failures through CommandExecutionItem.status
    and exit_code.
    """
    is_error = None
    if item.success is not False and isinstance(item.output, str):
        try:
            envelope = json.loads(item.output)
        except (ValueError, RecursionError):
            pass
        else:
            if (
                isinstance(envelope, dict)
                and type(envelope.get("isError")) is bool
                and (
                    isinstance(envelope.get("output"), str)
                    or (
                        isinstance(envelope.get("content"), list)
                        and all(
                            isinstance(block, dict)
                            and block.get("type") == "text"
                            and isinstance(block.get("text"), str)
                            for block in envelope["content"]
                        )
                        and isinstance(envelope.get("structuredContent", {}), dict)
                    )
                )
            ):
                is_error = envelope["isError"]
    return MCPToolOutcome(
        call_id=item.call_id, callback_success=item.success, mcp_is_error=is_error
    )


class _JsonBudget:
    """Count decoded values by reference, including extra MCP fields, across pages."""

    def __init__(self) -> None:
        self.nodes = 0
        self.text_bytes = 0

    def check(self, item: Any, depth: int = 0) -> None:
        self.nodes += 1
        if depth > 32 or self.nodes > 2048:
            raise ValueError("MCP JSON exceeds the depth or size limit")
        if isinstance(item, str):
            if len(item) > 65536 - self.text_bytes:
                raise ValueError("MCP JSON exceeds the text limit")
            self.text_bytes += len(item.encode())
            if self.text_bytes > 65536:
                raise ValueError("MCP JSON exceeds the text limit")
        elif isinstance(item, (dict, BaseModel)):
            # Model iteration includes extension fields without a recursive dump.
            for key, child in item.items() if isinstance(item, dict) else item:
                self.check(key, depth + 1)
                self.check(child, depth + 1)
        elif isinstance(item, list):
            for child in item:
                self.check(child, depth + 1)
        elif item is not None and not isinstance(item, (int, float)):
            raise ValueError("Expected a JSON-compatible MCP value")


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


def _encode_output(value: dict[str, Any], limit: int) -> str:
    """Reject large scalars before the encoder creates a whole escaped string."""
    remaining = limit

    def check(item: Any, depth: int) -> None:
        nonlocal remaining
        if depth > 32:
            raise ValueError("MCP output exceeds the depth limit")
        # Each node needs at least one character. Four bits per decimal digit
        # gives a lower bound without first converting a large integer to text.
        if isinstance(item, str):
            remaining -= max(1, len(item))
        elif isinstance(item, int):
            remaining -= max(1, (item.bit_length() + 3) // 4)
        else:
            remaining -= 1
        if remaining < 0:
            raise ValueError("MCP output exceeds max_output_chars limit")
        if isinstance(item, dict):
            for key, child in item.items():
                check(key, depth + 1)
                check(child, depth + 1)
        elif isinstance(item, (list, tuple)):
            for child in item:
                check(child, depth + 1)

    check(value, 0)
    encoded = StringIO()
    for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False).iterencode(value):
        if len(chunk) > limit - encoded.tell():
            raise ValueError("MCP output exceeds max_output_chars limit")
        encoded.write(chunk)
    return encoded.getvalue()


def _compile_schema(schema: dict[str, Any]) -> tuple[Draft202012Validator, int]:
    if schema.get("$schema", "https://json-schema.org/draft/2020-12/schema") != (
        "https://json-schema.org/draft/2020-12/schema"
    ):
        raise ValueError("MCP tool schemas must use JSON Schema Draft 2020-12")
    cost = _schema_cost(schema)
    Draft202012Validator.check_schema(schema)
    # An empty registry permits local references without retrieving remote resources.
    return Draft202012Validator(schema, registry=Registry()), cost


def _check_server_policy(server: _Server, tool: MCPTool | None = None) -> None:
    if server.max_retry_attempts != 0:
        raise ValueError("MCP call retries must be disabled (max_retry_attempts=0)")
    tool_filter = server.tool_filter
    if (
        server.tool_input_guardrails
        or server.tool_output_guardrails
        or server.tool_meta_resolver is not None
        or server.custom_data_extractor is not None
        or server._get_failure_error_function(None) is not None
        or callable(tool_filter)
    ):
        raise ValueError(
            "Classic guardrails, dynamic filters, metadata, custom data and failure callbacks "
            "require a Classic runner"
        )
    if tool is not None and tool_filter is not None:
        if not server._apply_static_tool_filter([tool], tool_filter):
            raise ValueError("MCP tool blocked by server filter")


def sandbox_stdio_server(
    sandbox: Sandbox,
    *,
    command: str,
    args: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    max_list_pages: int,
    client_session_timeout_seconds: float | None = 5,
    startup_stderr: bool = False,
) -> MCPServerStdio:
    """Run a trusted stdio MCP command on a specific sandbox's executor.

    Enter the returned server in the task that owns the connection. Each connection
    starts a fresh process in the sandbox's working directory. The child receives
    the executor's core environment and explicit overrides. A failed launch never
    falls back to the application host.

    The command runs with the executor's privileges. Choose an isolated executor
    for untrusted workloads. Tool approvals apply to calls after startup. Pass the
    same sandbox to the agent to run its built-in commands there too.

    Each incoming UTF-8 JSON line can contain up to 8 MiB. Invalid or oversized
    messages close the transport. Discover tools again after reconnecting.

    Set ``startup_stderr=True`` only in trusted application code to retain the
    final 8 KiB of executor stderr during initialization. On initialization failure,
    ``SandboxMCPStartupError.stderr_tail`` provides those raw bytes separately from
    the sanitized error message. They can contain secrets. Successful initialization
    and cancellation discard the tail, and later stderr is never retained.
    """
    if not isinstance(sandbox, Sandbox):
        raise TypeError("Expected a Sandbox")
    if not isinstance(startup_stderr, bool):
        raise TypeError("startup_stderr must be a bool")
    if isinstance(args, str):
        raise TypeError("Pass command arguments as a sequence of strings")
    argv = [command, *args]
    overrides = dict(env or {})
    server = _SandboxMCPServerStdio(
        params={"command": command, "args": argv[1:]},
        max_list_pages=max_list_pages,
        client_session_timeout_seconds=client_session_timeout_seconds,
        streams_factory=lambda: sandbox_streams(
            sandbox,
            argv,
            overrides,
            startup_failure=server._startup_failed,
            startup_stderr=server._capture_startup_stderr if startup_stderr else None,
        ),
    )
    return server


async def mcp_tools(
    server: _Server,
    *,
    server_name: str,
    allowed_tools: Collection[str],
    max_output_chars: int,
    output_transform: _OutputTransform | None = None,
    input_guardrail: InputGuardrail | None = None,
    output_guardrail: OutputGuardrail | None = None,
    needs_approval: bool = False,
    result_format: Literal["envelope", "mcp"] = "envelope",
    guardian: Mapping[str, bool] | None = None,
) -> list[FunctionTool]:
    """Discover an explicit allowlist on an already connected MCP server.

    Pass the returned ``FunctionTool`` objects to ``Agent.tools``.
    Use a distinct ``server_name`` for each server in an agent.

    With ``Agent(guardian=True)``, Guardian privately reviews each call before
    dispatch, including tools that advertise a read-only hint. Use the server's
    original tool names in ``guardian``. For example, ``{"lookup": False, "save": True}``
    skips review for a trusted lookup and requires a Guardian-enabled agent for
    save. Omitted names follow the agent setting. Application approval and input
    guardrails still apply to every tool that requires them.

    Lifecycle:
        - Connect and clean up in the application's owning task.
        - Configure ``max_retry_attempts=0``; this adapter never replays calls.
        - Set ``max_list_pages`` to a positive integer to bound discovery.
        - Discovery bypasses the tool cache and binds authorization to this session.
        - After a failed/cancelled call or reconnect, discard these tools and rediscover.
        - The agent must approve each call when the server or ``needs_approval`` requires it.
        - Callable approval policies require approval on every call without a Classic context.
        - Classic guardrails, dynamic filters and other runner callbacks prevent discovery.
        - Supply ``input_guardrail`` and ``output_guardrail`` here to check each allowed
          call. They take the same decisions as ``function_tool``. The output guardrail
          checks encoded text after transformation, including any structured content.
          A rejection returns feedback in place of the whole result.
        - Custom ``list_tools`` and ``call_tool`` overrides must forward ``_page_check`` and
          ``_dispatch_check``, respectively. Check each decoded page before retaining tools.

    Output policy:
        - A result can contain up to 2,048 text blocks and structured content.
        - Default JSON encoding allows up to 32 levels of nesting, including the payload.
        - The transform receives content strings and structuredContent, without MCP metadata.
        - A synchronous or asynchronous transform must return text; failures have no raw fallback.
        - The default JSON envelope separates ``isError`` from the text in ``output``.
        - With ``result_format="mcp"``, Code Mode gets an object with ``content`` text
          blocks, optional ``structuredContent`` and ``isError``. Direct calls and SDK
          events carry its JSON text. A transform replaces all content with one
          text block and removes the original structured content.
        - The limit counts all characters in the encoded result. Oversized output raises.
        - If a tool declares an output schema, the SDK checks the size of a successful
          result before validating its structured content. With a transform, the raw
          payload must fit the limit and pass validation before the transform runs.
          Without a transform, the SDK checks the size of the final encoded result.
        - Configure read limits on the transport. It decodes results before this adapter runs.
        - The application controls memory use in a custom transform.
        - Native failure status is unavailable through the stock text-only function callback.

    Input and output schemas use a subset of Draft 2020-12 with local, nonrecursive ``#/$defs/name``
    references. Discovery rejects unsupported keywords, including regular
    expressions and array uniqueness checks. All decoded discovery pages share
    a limit of 2,048 nodes (including keys) and 64 KiB of UTF-8 text. This
    includes hidden tools, cursors and extra fields before filtering or caching.
    The same limits apply separately to each call's arguments and to structured
    output with a schema. JSON nesting can reach 32 levels. An expanded schema
    allows 24 levels and 512 entries (subschemas, enum values and required names).
    For each validation, the entry count times the JSON node count cannot exceed 32,768.
    """
    if result_format not in ("envelope", "mcp"):
        raise ValueError("result_format must be 'envelope' or 'mcp'")
    if not isinstance(server, (MCPServerStdio, MCPServerSse, MCPServerStreamableHttp)):
        raise TypeError("Use a session-backed MCP server with application-owned lifecycle")
    if "_dispatch_check" not in inspect.signature(server.call_tool).parameters:
        raise TypeError("MCP call_tool overrides must accept and forward _dispatch_check")
    if "_page_check" not in inspect.signature(server.list_tools).parameters:
        raise TypeError("MCP list_tools overrides must accept and forward _page_check")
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
    _check_server_policy(server)
    pages = server.max_list_pages
    if isinstance(pages, bool) or not isinstance(pages, int) or pages < 1:
        raise ValueError("Set max_list_pages to a positive integer before discovery")
    session = server.session
    if session is None:
        raise RuntimeError("Connect the MCP server before discovery")
    allowed = frozenset(allowed_tools)
    if guardian is not None and not isinstance(guardian, Mapping):
        raise TypeError("guardian must map allowed tool names to booleans")
    reviews = dict(guardian) if guardian is not None else {}
    if not reviews.keys() <= allowed or not all(isinstance(v, bool) for v in reviews.values()):
        raise ValueError("guardian must map allowed tool names to booleans")
    server.invalidate_tools_cache()  # type: ignore[no-untyped-call]
    discovery = _JsonBudget()
    discovered = await server.list_tools(_page_check=discovery.check)
    if not discovery.nodes:
        raise ValueError("MCP list_tools must check each page with _page_check")
    if server.session is not session:
        raise RuntimeError("MCP connection changed during discovery; repeat discovery")
    _check_server_policy(server)
    # An application override can add or modify tools after it fetches pages.
    _JsonBudget().check(discovered)
    selected = [tool for tool in discovered if tool.name in allowed]
    if {tool.name for tool in selected} != allowed:
        raise ValueError("Unknown MCP tools in allowed_tools")
    if len(selected) != len(allowed):
        raise ValueError("Duplicate MCP tool names in discovery")
    valid = True

    def make_tool(tool: MCPTool) -> FunctionTool:
        name = tool.name
        # Resolve against the server's original name. Without a Classic agent
        # the existing resolver requires approval for every callable policy.
        approval = (
            needs_approval or server._get_needs_approval_for_tool(tool, agent=None) is not False
        )

        def check_connection() -> None:
            nonlocal valid
            if server.session is not session or tool.name != name:
                valid = False
            if not valid:
                raise RuntimeError("MCP tools need fresh discovery and authorization")
            _check_server_policy(server, tool)
            if not approval and server._get_needs_approval_for_tool(tool, agent=None) is not False:
                raise ValueError("MCP approval policy changed; repeat discovery")

        qualified = f"mcp_{len(server_name)}_{server_name}_{name}"
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", qualified):
            raise ValueError(
                "Qualified MCP tool names must use ASCII name characters and fit in 64 characters"
            )
        schema = deepcopy(tool_input_schema(tool))
        validator, cost = _compile_schema(schema)
        output_schema = deepcopy(tool_output_schema(tool))
        output_validation = _compile_schema(output_schema) if output_schema is not None else None

        def validate(arguments: dict[str, Any]) -> None:
            check_connection()
            budget = _JsonBudget()
            budget.check(arguments)
            if budget.nodes * cost > 32768:
                raise ValueError("MCP arguments exceed the validation work limit")
            if not validator.is_valid(arguments):
                raise ValueError("Invalid MCP tool arguments")

        async def handler(arguments: dict[str, Any], dispatch_check: Callable[[], None]) -> str:
            nonlocal valid
            try:
                result = await server.call_tool(name, arguments, _dispatch_check=dispatch_check)
            except _MCPReviewRevoked:
                # Only this call lost approval. The connection is still usable.
                raise
            except BaseException:
                valid = False
                raise
            check_connection()
            if len(result.content) > 2048:
                raise ValueError("MCP result exceeds the limit of 2,048 content blocks")
            if any(block.type != "text" for block in result.content):
                raise ValueError("Only MCP text content and structured content are supported")
            texts = [block.text for block in result.content if block.type == "text"]
            structured = result_structured_content(result)
            payload = {"content": texts, "structuredContent": structured}
            is_error = bool(result_is_error(result))

            def encode_result(transformed: str | None = None) -> str:
                if result_format == "mcp":
                    shaped: dict[str, Any] = {
                        "content": [
                            {"type": "text", "text": text}
                            for text in ([transformed] if transformed is not None else texts)
                        ],
                        "isError": is_error,
                    }
                    if transformed is None and structured is not None:
                        shaped["structuredContent"] = structured
                    return _encode_output(shaped, max_output_chars)
                output = (
                    transformed
                    if transformed is not None
                    else _encode_output(payload, max_output_chars)
                )
                return _encode_output({"isError": is_error, "output": output}, max_output_chars)

            encoded: str | None = None
            if output_validation is not None and not is_error:
                # Bound raw content before running server-supplied rules or a transform.
                if output_transform is None:
                    encoded = encode_result()
                else:
                    _encode_output(payload, max_output_chars)
                output_validator, output_cost = output_validation
                budget = _JsonBudget()
                budget.check(structured)
                if budget.nodes * output_cost > 32768:
                    raise ValueError("MCP output exceeds the validation work limit")
                if not result_has_structured_content(result) or not output_validator.is_valid(
                    structured
                ):
                    raise ValueError("Invalid MCP tool structured output")
            transformed: str | None = None
            if output_transform is not None:
                filtered = output_transform(payload)
                if inspect.isawaitable(filtered):
                    filtered = await filtered
                if not isinstance(filtered, str):
                    raise TypeError("MCP output_transform must return text")
                transformed = filtered
                check_connection()
            return encoded if encoded is not None else encode_result(transformed)

        tool_type = _MCPResultTool if result_format == "mcp" else FunctionTool
        return tool_type(
            name=qualified,
            description=tool.description or "",
            parameters=deepcopy(schema),
            handler=_MCPHandler(
                server=server_name,
                tool=name,
                description=tool.description or "",
                guardian=reviews.get(name),
                check_connection=check_connection,
                validate=validate,
                invoke=handler,
            ).call,
            needs_approval=approval,
            input_guardrail=input_guardrail,
            output_guardrail=output_guardrail,
        )

    return [make_tool(tool) for tool in selected]
