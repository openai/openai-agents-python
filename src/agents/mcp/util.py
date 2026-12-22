from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, Union, cast

from typing_extensions import NotRequired, Self, TypedDict

from .. import _debug
from .._mcp_tool_metadata import resolve_mcp_tool_description_for_model, resolve_mcp_tool_title
from .._tool_identity import MCPOmissions
from ..exceptions import (
    AgentsException,
    MCPToolCancellationError,
    ModelBehaviorError,
    UserError,
    _reraise_plugin_error,
)
from ..logger import log_tool_action_error, logger
from ..run_context import RunContextWrapper
from ..run_internal.run_cancellation import (
    _await_tool_worker,
    _cancel_and_await_task,
    _create_callback_task,
    _raise_if_stopped,
    _require_tool_output,
    _start_if_active,
)
from ..strict_schema import _copy_json_schema, ensure_strict_json_schema
from ..tool import (
    FunctionTool,
    Tool,
    ToolErrorFunction,
    ToolOrigin,
    ToolOriginType,
    ToolOutputImageDict,
    ToolOutputTextDict,
    _build_handled_function_tool_error_handler,
    _build_wrapped_function_tool,
    default_tool_error_function,
)
from ..tool_context import ToolContext
from ..tracing import FunctionSpanData, get_current_span, mcp_tools_span
from ..util._custom_data import maybe_extract_custom_data
from ..util._json import json_dumps
from ..util._types import MaybeAwaitable
from ._logging import get_mcp_server_log_message, get_mcp_server_log_name

if TYPE_CHECKING:
    ToolOutputItem = ToolOutputTextDict | ToolOutputImageDict
    ToolOutput = str | ToolOutputItem | list[ToolOutputItem]
else:
    ToolOutputItem = Union[ToolOutputTextDict, ToolOutputImageDict]  # noqa: UP007
    ToolOutput = Union[str, ToolOutputItem, list[ToolOutputItem]]  # noqa: UP007

if TYPE_CHECKING:
    from mcp.types import Tool as MCPTool

    from ..agent import AgentBase
    from .server import MCPServer


_ArgumentCleaner = Callable[[Any, MCPOmissions | None], None]


# Only descend through containers where removing a locally optional key preserves constraints.
# Other keywords can impose requirements on this object or its descendants.
_OMISSION_SAFE_CONTAINER_KEYS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "maxProperties",
        "items",
        "minItems",
        "maxItems",
        "$schema",
        "$id",
        "$defs",
        "definitions",
        "$comment",
        "title",
        "description",
        "default",
        "examples",
        "deprecated",
        "readOnly",
        "writeOnly",
    }
)


def _prepare_optional_arguments(
    source: dict[str, Any], strict: dict[str, Any]
) -> _ArgumentCleaner | None:
    """Pair each synthetic null in the strict schema with its removal on invocation."""
    if not _OMISSION_SAFE_CONTAINER_KEYS.issuperset(source):
        return None

    # Resolved references can share nested schemas. Isolate the paths we visit from their aliases.
    properties = strict.get("properties", {}).copy()
    if properties:
        strict["properties"] = properties
    # Only string entries can name properties. Filter before hashing untrusted values.
    required: set[str] = set()
    for name in source.get("required", []):
        if isinstance(name, str):
            required.add(name)
        elif isinstance(name, (list, dict)):
            # These entries already caused conversion to fall back to the original schema.
            raise TypeError("MCP required entries cannot be arrays or objects")

    omit: set[str] = set()
    children: dict[str, _ArgumentCleaner] = {}
    for name, prop in source.get("properties", {}).items():
        if not isinstance(prop, dict):
            continue
        normalized = properties[name].copy()
        properties[name] = normalized
        child = _prepare_optional_arguments(prop, normalized)
        if child is not None:
            children[name] = child

        # Only an explicit type lets us rule out a meaningful null without resolving unions or refs.
        kind = prop.get("type")
        if (
            name in required
            or kind is None
            or kind == "null"
            or (isinstance(kind, list) and "null" in kind)
        ):
            continue
        omit.add(name)
        wrapper: dict[str, Any] = {"anyOf": [normalized, {"type": "null"}]}
        if "description" in normalized:
            wrapper["description"] = normalized.pop("description")
        properties[name] = wrapper

    items = source.get("items")
    clean_item = None
    if isinstance(items, dict):
        strict["items"] = strict["items"].copy()
        clean_item = _prepare_optional_arguments(items, strict["items"])
    if not omit and not children and clean_item is None:
        return None

    def clean(value: Any, omitted: MCPOmissions | None) -> None:
        # Share each ancestor once, even for many omissions deep inside the same array.
        if isinstance(value, dict):
            # Sparse rows may supply only a few of the fields declared by the tool.
            for name in list(value):
                if name in omit and value[name] is None:
                    del value[name]
                    if omitted is not None:
                        omitted[name] = None
                elif (clean_child := children.get(name)) is not None:
                    branch: MCPOmissions | None = {} if omitted is not None else None
                    clean_child(value[name], branch)
                    if omitted is not None and branch:
                        omitted[name] = branch
        elif isinstance(value, list) and clean_item is not None:
            for index, item in enumerate(value):
                branch = {} if omitted is not None else None
                clean_item(item, branch)
                if omitted is not None and branch:
                    omitted[str(index)] = branch

    return clean


# The current filter cannot tell us which policy accepted a previously discovered tool.
@dataclass(frozen=True, repr=False)
class _MCPInvocationTool:
    server: MCPServer
    tool: MCPTool
    approval_digest: str | None = None


_mcp_invocation_tool: ContextVar[_MCPInvocationTool | None] = ContextVar(
    "_mcp_invocation_tool", default=None
)


class _MCPToolSource(weakref.ReferenceType[object]):
    """Refer to the server and its captured definition without exporting either as tool data."""

    __slots__ = ("definition", "clean_arguments")
    clean_arguments: _ArgumentCleaner | None
    definition: weakref.ReferenceType[MCPTool]

    def normalize_arguments(self, raw: str, omitted: MCPOmissions | None = None) -> str:
        if self.clean_arguments is None or "null" not in raw:
            return raw
        try:
            arguments = json.loads(raw)
        except (ValueError, RecursionError):
            # Leave malformed input to the usual MCP error handler.
            return raw
        self.clean_arguments(arguments, omitted)
        return json.dumps(arguments)

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        # Function copies still invoke the same closure with the same discovery snapshot.
        return self

    def resolve(self) -> tuple[MCPServer, MCPTool]:
        server, tool = self(), self.definition()
        if server is None or tool is None:
            raise UserError("The prefetched MCP tool is no longer available. Rediscover MCP tools.")
        return cast("MCPServer", server), tool


class _MCPPolicyInvoker:
    """Carry the consumer's approval through wrappers without losing copied error handlers."""

    def __init__(
        self,
        invoke: Callable[[ToolContext[Any], str], Awaitable[Any]],
        source: _MCPToolSource,
        digest: str,
    ) -> None:
        self._invoke = invoke
        self._source = source
        self._digest = digest

    def __agents_bind_function_tool__(self, tool: FunctionTool) -> _MCPPolicyInvoker:
        bind = getattr(self._invoke, "__agents_bind_function_tool__", None)
        if not callable(bind):
            return self
        return _MCPPolicyInvoker(bind(tool), self._source, self._digest)

    async def __call__(self, context: ToolContext[Any], input_json: str) -> Any:
        server, tool = self._source.resolve()
        token = _mcp_invocation_tool.set(_MCPInvocationTool(server, tool, self._digest))
        try:
            return await self._invoke(context, input_json)
        finally:
            _mcp_invocation_tool.reset(token)


def _invocation_tool_snapshot(server: MCPServer, tool: MCPTool) -> MCPTool | None:
    from .server import MCPServerStreamableHttp

    if isinstance(server, MCPServerStreamableHttp) and server._renew_expired_session:
        return tool.model_copy(deep=True)
    return None


if TYPE_CHECKING:
    MCPToolApprovalPolicy = (
        bool | Callable[[RunContextWrapper[Any], MCPServer, MCPTool], MaybeAwaitable[bool]]
    )
else:
    MCPToolApprovalPolicy = bool | Callable[..., MaybeAwaitable[bool]]


def _get_tool_approval_policy(agent: AgentBase | None) -> MCPToolApprovalPolicy:
    policy = agent.mcp_config.get("tool_needs_approval", False) if agent is not None else False
    if not isinstance(policy, bool) and not callable(policy):
        raise UserError("mcp_config.tool_needs_approval must be a boolean or callable.")
    return policy


def _compose_tool_approval_policy(
    existing: bool | Callable[[RunContextWrapper[Any], dict[str, Any], str], Awaitable[bool]],
    policy: MCPToolApprovalPolicy,
    server: MCPServer,
    tool: MCPTool,
) -> Callable[[RunContextWrapper[Any], dict[str, Any], str], Awaitable[bool]]:
    async def check_approval(
        context: RunContextWrapper[Any], arguments: dict[str, Any], call_id: str
    ) -> bool:
        if existing is True or (callable(existing) and await existing(context, arguments, call_id)):
            return True
        if isinstance(policy, bool):
            return policy
        _raise_if_stopped()
        decision = policy(context, server, tool.model_copy(deep=True))
        if inspect.isawaitable(decision):
            decision = await decision
        if not isinstance(decision, bool):
            raise UserError("mcp_config.tool_needs_approval must return a boolean.")
        return decision

    return check_approval


def _tool_definition_digest(tool: MCPTool) -> str:
    definition = tool.model_dump(mode="json", by_alias=True, exclude_unset=True)
    encoded = json.dumps(definition, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _verified_source(tool: FunctionTool) -> _MCPToolSource:
    source = tool._mcp_server_ref
    if not isinstance(source, _MCPToolSource):
        raise UserError("Cannot verify the prefetched MCP tool. Rediscover MCP tools.")
    return source


def _discovered_definition_digest(tool: FunctionTool) -> str:
    """Identify the MCP definition captured by the selected function's invoker."""
    _, definition = _verified_source(tool).resolve()
    return _tool_definition_digest(definition)


_MCP_FUNCTION_TOOL_NAME_MAX_LENGTH = 64
_MCP_FUNCTION_TOOL_HASH_LENGTH = 8


@dataclass(frozen=True)
class _PrefixedToolNameCandidate:
    batch_key: tuple[int, int]
    base_name: str
    seed: str
    initial_name: str
    server_index: int
    tool_index: int


class HttpClientFactory(Protocol):
    """Protocol for MCP HTTP client factory functions.

    The factory must use the HTTP stack required by the installed MCP SDK: ``httpx``
    for MCP v1 or ``httpx2`` for MCP v2. This protocol avoids importing either SDK's
    private factory type.
    """

    def __call__(
        self,
        headers: dict[str, str] | None = None,
        timeout: Any = None,
        auth: Any = None,
    ) -> Any: ...


@dataclass
class ToolFilterContext:
    """Context information available to tool filter functions."""

    run_context: RunContextWrapper[Any]
    """The current run context."""

    agent: AgentBase
    """The agent that is requesting the tool list."""

    server_name: str
    """The name of the MCP server."""


if TYPE_CHECKING:
    ToolFilterCallable = Callable[[ToolFilterContext, MCPTool], MaybeAwaitable[bool]]
else:
    ToolFilterCallable = Callable[[ToolFilterContext, Any], MaybeAwaitable[bool]]
"""A function that determines whether a tool should be available.

Args:
    context: The context information including run context, agent, and server name.
    tool: The MCP tool to filter.

Returns:
    Whether the tool should be available (True) or filtered out (False).
"""


class ToolFilterStatic(TypedDict):
    """Static tool filter configuration using allowlists and blocklists."""

    allowed_tool_names: NotRequired[list[str]]
    """Optional list of tool names to allow (whitelist).
    If set, only these tools will be available."""

    blocked_tool_names: NotRequired[list[str]]
    """Optional list of tool names to exclude (blacklist).
    If set, these tools will be filtered out."""


if TYPE_CHECKING:
    ToolFilter = ToolFilterCallable | ToolFilterStatic | None
else:
    ToolFilter = Union[ToolFilterCallable, ToolFilterStatic, None]  # noqa: UP007
"""A tool filter that can be either a function, static configuration, or None (no filtering)."""


@dataclass
class MCPToolMetaContext:
    """Context information available to MCP tool meta resolver functions."""

    run_context: RunContextWrapper[Any]
    """The current run context."""

    server_name: str
    """The name of the MCP server."""

    tool_name: str
    """The name of the tool being invoked."""

    arguments: dict[str, Any] | None
    """The parsed tool arguments."""


@dataclass(frozen=True)
class MCPToolCustomDataContext:
    """Context passed to MCP tool custom data extractors."""

    run_context: RunContextWrapper[Any]
    """The current run context."""

    server_name: str
    """The name of the MCP server."""

    tool_name: str
    """The original MCP tool name invoked on the server."""

    tool_display_name: str
    """The public tool name exposed through the Agents SDK."""

    arguments: Mapping[str, Any]
    """The parsed tool arguments."""

    result_meta: Mapping[str, Any] | None
    """The MCP tool result ``_meta`` payload, if present."""

    structured_content: Mapping[str, Any] | None
    """The MCP tool result ``structuredContent`` payload, if present."""

    is_error: bool | None
    """The MCP tool result ``isError`` flag, if present."""

    tool_output: ToolOutput
    """The model-visible tool output produced by the Agents SDK."""


if TYPE_CHECKING:
    MCPToolMetaResolver = Callable[
        [MCPToolMetaContext],
        MaybeAwaitable[dict[str, Any] | None],
    ]
    MCPToolCustomDataExtractor = Callable[
        [MCPToolCustomDataContext],
        MaybeAwaitable[Mapping[str, Any] | None],
    ]
else:
    MCPToolMetaResolver = Callable[..., Any]
    MCPToolCustomDataExtractor = Callable[..., Any]
"""A function that produces MCP request metadata for tool calls.

Args:
    context: Context information about the tool invocation.

Returns:
    A dict to send as MCP `_meta`, or None to omit metadata.
"""
"""A function that produces SDK-only custom data for MCP tool output items."""


def create_static_tool_filter(
    allowed_tool_names: list[str] | None = None,
    blocked_tool_names: list[str] | None = None,
) -> ToolFilterStatic | None:
    """Create a static tool filter from allowlist and blocklist parameters.

    This is a convenience function for creating a ToolFilterStatic.

    Args:
        allowed_tool_names: Optional list of tool names to allow (whitelist).
        blocked_tool_names: Optional list of tool names to exclude (blacklist).

    Returns:
        A ToolFilterStatic if any filtering is specified, None otherwise.
    """
    if allowed_tool_names is None and blocked_tool_names is None:
        return None

    filter_dict: ToolFilterStatic = {}
    if allowed_tool_names is not None:
        filter_dict["allowed_tool_names"] = allowed_tool_names
    if blocked_tool_names is not None:
        filter_dict["blocked_tool_names"] = blocked_tool_names

    return filter_dict


class _DiscoveredToolMeta(dict[str, Any]):
    """Discovery defaults forwarded through the public invocation hook."""


class MCPUtil:
    """Set of utilities for interop between MCP and Agents SDK tools."""

    @staticmethod
    def _extract_static_meta(tool: Any) -> dict[str, Any] | None:
        meta = getattr(tool, "meta", None)
        if isinstance(meta, dict):
            return copy.deepcopy(meta)

        model_extra = getattr(tool, "model_extra", None)
        if isinstance(model_extra, dict):
            extra_meta = model_extra.get("meta")
            if isinstance(extra_meta, dict):
                return copy.deepcopy(extra_meta)

        model_dump = getattr(tool, "model_dump", None)
        if callable(model_dump):
            dumped = model_dump()
            if isinstance(dumped, dict):
                dumped_meta = dumped.get("meta")
                if isinstance(dumped_meta, dict):
                    return copy.deepcopy(dumped_meta)

        return None

    @classmethod
    async def get_all_function_tools(
        cls,
        servers: list[MCPServer],
        convert_schemas_to_strict: bool,
        run_context: RunContextWrapper[Any],
        agent: AgentBase,
        failure_error_function: ToolErrorFunction | None = default_tool_error_function,
        include_server_in_tool_names: bool = False,
        reserved_tool_names: set[str] | None = None,
    ) -> list[Tool]:
        """Get all function tools from a list of MCP servers."""
        tools: list[Tool] = []
        tool_names: set[str] = set()

        if include_server_in_tool_names:
            server_tool_batches = []
            for server_index, server in enumerate(servers):
                listed_tools = await cls._list_tools_with_span(server, run_context, agent)
                server_tool_batches.append((server_index, server, listed_tools))

            prefixed_tool_name_overrides = cls._build_prefixed_tool_name_overrides(
                server_tool_batches,
                reserved_names=set(reserved_tool_names or set()),
            )

            for server_index, server, mcp_tools in server_tool_batches:
                tool_name_overrides = [
                    prefixed_tool_name_overrides[(server_index, tool_index)]
                    for tool_index in range(len(mcp_tools))
                ]
                function_tools = cls._convert_mcp_tools_to_function_tools(
                    mcp_tools,
                    server,
                    convert_schemas_to_strict,
                    agent,
                    failure_error_function=failure_error_function,
                    tool_name_overrides=tool_name_overrides,
                    server_index=server_index,
                )
                server_tool_names = {tool.name for tool in function_tools}
                duplicate_tool_names = sorted(server_tool_names & tool_names)
                if duplicate_tool_names:
                    raise UserError(
                        "Duplicate tool names found across MCP servers: "
                        f"{', '.join(repr(name) for name in duplicate_tool_names)}"
                    )
                tool_names.update(server_tool_names)
                tools.extend(function_tools)

            return tools

        for server_index, server in enumerate(servers):
            server_tools = await cls.get_function_tools(
                server,
                convert_schemas_to_strict,
                run_context,
                agent,
                failure_error_function=failure_error_function,
                server_index=server_index,
            )
            server_tool_names = {tool.name for tool in server_tools}
            duplicate_tool_names = sorted(server_tool_names & tool_names)
            if duplicate_tool_names:
                raise UserError(
                    "Duplicate tool names found across MCP servers: "
                    f"{', '.join(repr(name) for name in duplicate_tool_names)}. "
                    "Pass `include_server_in_tool_names=True` to "
                    "`MCPUtil.get_all_function_tools()` or set "
                    "`mcp_config={'include_server_in_tool_names': True}` on the "
                    "agent to prefix tool names with their server name and avoid "
                    "collisions."
                )
            tool_names.update(server_tool_names)
            tools.extend(server_tools)

        return tools

    @classmethod
    async def _list_tools_with_span(
        cls,
        server: MCPServer,
        run_context: RunContextWrapper[Any],
        agent: AgentBase,
    ) -> list[MCPTool]:
        with mcp_tools_span(server=get_mcp_server_log_name(server.name)) as span:
            _raise_if_stopped()
            tools = await server.list_tools(run_context, agent)
            span.span_data.result = [tool.name for tool in tools]
            return tools

    @classmethod
    def _convert_mcp_tools_to_function_tools(
        cls,
        tools: list[MCPTool],
        server: MCPServer,
        convert_schemas_to_strict: bool,
        agent: AgentBase,
        failure_error_function: ToolErrorFunction | None = default_tool_error_function,
        tool_name_overrides: list[str] | None = None,
        server_index: int = 0,
    ) -> list[Tool]:
        function_tools = [
            cls.to_function_tool(
                tool,
                server,
                convert_schemas_to_strict,
                agent,
                failure_error_function=failure_error_function,
                tool_name_override=(
                    tool_name_overrides[index] if tool_name_overrides is not None else None
                ),
            )
            for index, tool in enumerate(tools)
        ]
        for function_tool in function_tools:
            assert function_tool._mcp_tool_binding is not None
            binding = function_tool._mcp_tool_binding
            function_tool._mcp_tool_binding = (
                (binding[0], binding[1], server_index, binding[3])
                if len(binding) == 4
                else (binding[0], binding[1], server_index)
            )
        return list(function_tools)

    @classmethod
    async def get_function_tools(
        cls,
        server: MCPServer,
        convert_schemas_to_strict: bool,
        run_context: RunContextWrapper[Any],
        agent: AgentBase,
        failure_error_function: ToolErrorFunction | None = default_tool_error_function,
        include_server_in_tool_names: bool = False,
        tool_name_override: Callable[[MCPTool], str] | None = None,
        reserved_tool_names: set[str] | None = None,
        server_index: int = 0,
    ) -> list[Tool]:
        """Get all function tools from a single MCP server."""

        tools = await cls._list_tools_with_span(server, run_context, agent)

        tool_name_overrides: list[str] | None = None
        if tool_name_override is not None:
            tool_name_overrides = [tool_name_override(tool) for tool in tools]
        elif include_server_in_tool_names:
            prefixed_tool_name_overrides = cls._build_prefixed_tool_name_overrides(
                [(server_index, server, tools)],
                reserved_names=set(reserved_tool_names or set()),
            )
            tool_name_overrides = [
                prefixed_tool_name_overrides[(server_index, tool_index)]
                for tool_index in range(len(tools))
            ]

        return cls._convert_mcp_tools_to_function_tools(
            tools,
            server,
            convert_schemas_to_strict,
            agent,
            failure_error_function=failure_error_function,
            tool_name_overrides=tool_name_overrides,
            server_index=server_index,
        )

    @staticmethod
    def _safe_tool_name_part(value: str, fallback: str) -> str:
        safe = "".join(
            char if char.isascii() and (char.isalnum() or char in {"_", "-"}) else "_"
            for char in value
        )
        safe = safe.strip("_-")
        return safe or fallback

    @staticmethod
    def _shorten_tool_name(base_name: str, seed: str, *, force_hash: bool = False) -> str:
        if not force_hash and len(base_name) <= _MCP_FUNCTION_TOOL_NAME_MAX_LENGTH:
            return base_name

        hash_suffix = hashlib.sha1(seed.encode("utf-8")).hexdigest()[
            :_MCP_FUNCTION_TOOL_HASH_LENGTH
        ]
        suffix = f"_{hash_suffix}"
        stem_length = _MCP_FUNCTION_TOOL_NAME_MAX_LENGTH - len(suffix)
        stem = base_name[:stem_length].rstrip("_-") or "mcp"
        return f"{stem}{suffix}"

    @classmethod
    def _build_prefixed_tool_base_name(cls, server_name: str, tool_name: str) -> str:
        server_part = cls._safe_tool_name_part(server_name, "server")
        tool_part = cls._safe_tool_name_part(tool_name, "tool")
        return f"mcp_{server_part}__{tool_part}"

    @classmethod
    def _build_prefixed_tool_name_overrides(
        cls,
        server_tool_batches: list[tuple[int, MCPServer, list[MCPTool]]],
        *,
        reserved_names: set[str],
    ) -> dict[tuple[int, int], str]:
        """Allocate public tool names for one in-memory MCP listing batch.

        Keys are batch-local `(server_index, tool_index)` coordinates, so this mapping does
        not depend on object identity or cross any serialization boundary.
        """
        base_names = [
            cls._build_prefixed_tool_base_name(get_mcp_server_log_name(server.name), tool.name)
            for _, server, tools in server_tool_batches
            for tool in tools
        ]
        base_name_counts = Counter(base_names)

        candidates: list[_PrefixedToolNameCandidate] = []
        for server_index, server, tools in server_tool_batches:
            server_name = get_mcp_server_log_name(server.name)
            for tool_index, tool in enumerate(tools):
                base_name = cls._build_prefixed_tool_base_name(server_name, tool.name)
                seed = f"{server_name}\0{tool.name}"
                force_hash = base_name_counts[base_name] > 1 or base_name in reserved_names
                initial_name = cls._shorten_tool_name(base_name, seed, force_hash=force_hash)
                candidates.append(
                    _PrefixedToolNameCandidate(
                        batch_key=(server_index, tool_index),
                        base_name=base_name,
                        seed=seed,
                        initial_name=initial_name,
                        server_index=server_index,
                        tool_index=tool_index,
                    )
                )

        used_names = set(reserved_names)
        tool_name_overrides: dict[tuple[int, int], str] = {}
        for candidate in sorted(
            candidates,
            key=lambda item: (
                item.initial_name,
                item.seed,
                item.server_index,
                item.tool_index,
            ),
        ):
            public_name = candidate.initial_name
            collision_index = 1
            while public_name in used_names:
                public_name = cls._shorten_tool_name(
                    candidate.base_name,
                    f"{candidate.seed}\0{collision_index}",
                    force_hash=True,
                )
                collision_index += 1

            used_names.add(public_name)
            tool_name_overrides[candidate.batch_key] = public_name

        return tool_name_overrides

    @classmethod
    def _apply_agent_approval_policy(cls, function_tool: Tool, agent: AgentBase) -> Tool:
        """Bind a consuming policy without mutating a shared prefetched MCP tool."""
        if not isinstance(function_tool, FunctionTool):
            return function_tool
        binding = function_tool._mcp_tool_binding
        if binding is None:
            return function_tool
        policy = _get_tool_approval_policy(agent)
        if policy is False:
            return function_tool
        source = _verified_source(function_tool)
        server, tool = source.resolve()
        definition_digest = _tool_definition_digest(tool)
        bound_tool = copy.copy(function_tool)
        bound_tool.needs_approval = _compose_tool_approval_policy(
            function_tool.needs_approval, policy, server, tool
        )
        bound_tool._mcp_tool_binding = (*binding[:3], definition_digest)
        bound_tool.on_invoke_tool = _MCPPolicyInvoker(
            bound_tool.on_invoke_tool, source, definition_digest
        )
        return bound_tool

    @classmethod
    def to_function_tool(
        cls,
        tool: MCPTool,
        server: MCPServer,
        convert_schemas_to_strict: bool,
        agent: AgentBase | None = None,
        failure_error_function: ToolErrorFunction | None = default_tool_error_function,
        tool_name_override: str | None = None,
    ) -> FunctionTool:
        """Convert an MCP tool to an Agents SDK function tool.

        The ``agent`` parameter is optional for backward compatibility with older
        call sites that used ``MCPUtil.to_function_tool(tool, server, strict)``.
        When omitted, this helper preserves the historical behavior for static
        policies. If the server uses a callable approval policy, approvals default
        to required to avoid bypassing dynamic checks.
        """
        from ._compat import tool_input_schema

        policy = _get_tool_approval_policy(agent)
        schema = _copy_json_schema(tool_input_schema(tool))
        tool = tool.model_copy(deep=True)
        definition_digest = _tool_definition_digest(tool) if policy is not False else None

        tool_public_name = tool_name_override or tool.name
        static_meta = cls._extract_static_meta(tool)
        defaults = _DiscoveredToolMeta(static_meta) if static_meta is not None else None

        source = _MCPToolSource(server)
        source.definition = weakref.ref(tool)
        source.clean_arguments = None

        async def invoke_func_impl(context: RunContextWrapper[Any], input_json: str) -> ToolOutput:
            # Direct FunctionTool calls also support strict MCP omission.
            input_json = source.normalize_arguments(input_json)
            digest = definition_digest
            if (
                digest is None
                and isinstance(context, ToolContext)
                and (review := context._pending_tool_review(context.tool_call_id))
            ):
                digest = review.mcp_definition
            token = (
                _mcp_invocation_tool.set(_MCPInvocationTool(server, tool, digest))
                if digest is not None
                else None
            )
            try:
                return await cls.invoke_mcp_tool(
                    server,
                    tool,
                    context,
                    input_json,
                    tool_display_name=tool_public_name,
                    meta=copy.deepcopy(defaults),
                )
            finally:
                if token is not None:
                    _mcp_invocation_tool.reset(token)

        effective_failure_error_function = server._get_failure_error_function(
            failure_error_function
        )
        is_strict = False
        input_schema_is_empty = schema == {}

        # MCP spec doesn't require the inputSchema to have `properties`, but OpenAI spec does.
        if "properties" not in schema:
            schema["properties"] = {}

        if convert_schemas_to_strict:
            # ``ensure_strict_json_schema`` mutates the schema in place and may raise
            # partway through, leaving strict-mode artifacts (e.g. ``required`` or
            # ``additionalProperties: false``) on a schema we still serve as
            # non-strict. Convert a separate copy so the non-strict fallback keeps
            # the original schema intact.
            try:
                candidate = ensure_strict_json_schema(
                    _copy_json_schema(schema),
                    _reject_open_objects=not input_schema_is_empty,
                )
                # Resolve references before wrapping so aliases do not inherit synthetic nulls.
                clean = _prepare_optional_arguments(schema, candidate)
                if clean is not None:
                    # Check strict limits after expansion so oversized schemas can fall back.
                    candidate = ensure_strict_json_schema(candidate)
                schema = candidate
                source.clean_arguments = clean
                is_strict = True
            except Exception as e:
                if _debug.DONT_LOG_TOOL_DATA:
                    logger.info("Error converting MCP schema to strict mode")
                else:
                    logger.info("Error converting MCP schema to strict mode: %s", e)

        needs_approval: (
            bool | Callable[[RunContextWrapper[Any], dict[str, Any], str], Awaitable[bool]]
        ) = server._get_needs_approval_for_tool(tool.model_copy(deep=True), agent)
        if policy is not False:
            needs_approval = _compose_tool_approval_policy(needs_approval, policy, server, tool)

        function_tool = _build_wrapped_function_tool(
            name=tool_public_name,
            description=resolve_mcp_tool_description_for_model(tool),
            params_json_schema=schema,
            invoke_tool_impl=invoke_func_impl,
            on_handled_error=_build_handled_function_tool_error_handler(
                span_message="Error running tool (non-fatal)",
                log_label="MCP tool",
            ),
            failure_error_function=effective_failure_error_function,
            strict_json_schema=is_strict,
            tool_input_guardrails=(
                list(server.tool_input_guardrails)
                if server.tool_input_guardrails is not None
                else None
            ),
            tool_output_guardrails=(
                list(server.tool_output_guardrails)
                if server.tool_output_guardrails is not None
                else None
            ),
            needs_approval=needs_approval,
            mcp_title=resolve_mcp_tool_title(tool),
            tool_origin=ToolOrigin(
                type=ToolOriginType.MCP,
                mcp_server_name=get_mcp_server_log_name(server.name),
            ),
        )
        function_tool._mcp_server_ref = source
        function_tool._mcp_annotations = copy.deepcopy(tool.annotations)
        server_name = get_mcp_server_log_name(server.name)
        function_tool._mcp_tool_binding = (
            (server_name, tool.name, None, definition_digest)
            if definition_digest is not None
            else (server_name, tool.name, None)
        )
        return function_tool

    @staticmethod
    def _merge_mcp_meta(
        resolved_meta: dict[str, Any] | None,
        meta: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if resolved_meta is None and meta is None:
            return None
        # The resolver overrides discovery defaults, but explicit caller metadata wins.
        sources = (
            (meta, resolved_meta)
            if isinstance(meta, _DiscoveredToolMeta)
            else (resolved_meta, meta)
        )
        merged: dict[str, Any] = {}
        for source in sources:
            if source is not None:
                merged.update(source)
        return copy.deepcopy(merged)

    @staticmethod
    def _copy_mapping_proxy(value: Any) -> Mapping[str, Any] | None:
        if not isinstance(value, dict):
            return None
        return MappingProxyType(copy.deepcopy(value))

    @classmethod
    async def _extract_custom_data(
        cls,
        *,
        server: MCPServer,
        context: RunContextWrapper[Any],
        tool_name: str,
        tool_display_name: str,
        arguments: dict[str, Any],
        result: Any,
        tool_output: ToolOutput,
    ) -> dict[str, Any] | None:
        extractor = getattr(server, "custom_data_extractor", None)
        if extractor is None:
            return None

        from ._compat import result_is_error, result_structured_content

        extractor_context = MCPToolCustomDataContext(
            run_context=context,
            server_name=server.name,
            tool_name=tool_name,
            tool_display_name=tool_display_name,
            arguments=MappingProxyType(copy.deepcopy(arguments)),
            result_meta=cls._copy_mapping_proxy(getattr(result, "meta", None)),
            structured_content=cls._copy_mapping_proxy(result_structured_content(result)),
            is_error=result_is_error(result),
            tool_output=copy.deepcopy(tool_output),
        )
        return await maybe_extract_custom_data(extractor, extractor_context)

    @classmethod
    async def _resolve_meta(
        cls,
        server: MCPServer,
        context: RunContextWrapper[Any],
        tool_name: str,
        arguments: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        meta_resolver = getattr(server, "tool_meta_resolver", None)
        if meta_resolver is None:
            return None

        arguments_copy = copy.deepcopy(arguments) if arguments is not None else None
        resolver_context = MCPToolMetaContext(
            run_context=context,
            server_name=server.name,
            tool_name=tool_name,
            arguments=arguments_copy,
        )
        _raise_if_stopped()
        result = meta_resolver(resolver_context)
        if inspect.isawaitable(result):
            result = await result
        if result is None:
            return None
        if not isinstance(result, dict):
            raise TypeError("MCP meta resolver must return a dict or None.")
        return result

    @classmethod
    async def invoke_mcp_tool(
        cls,
        server: MCPServer,
        tool: MCPTool,
        context: RunContextWrapper[Any],
        input_json: str,
        *,
        meta: dict[str, Any] | None = None,
        tool_display_name: str | None = None,
    ) -> ToolOutput:
        """Invoke an MCP tool and return the result as ToolOutput."""
        from ._compat import (
            MCPError,
            image_mime_type,
            mcp_error_message,
            result_is_error,
            result_structured_content,
        )

        tool_name_for_display = tool_display_name or tool.name
        json_decode_error: Exception | None = None
        try:
            json_data = json.loads(input_json) if input_json else {}
        except Exception as e:
            json_decode_error = e

        if json_decode_error is not None:
            error_message = f"Invalid JSON input for tool {tool_name_for_display}"
            if _debug.DONT_LOG_TOOL_DATA:
                logger.debug("Invalid JSON input for MCP tool")
                raise ModelBehaviorError(error_message)
            else:
                error_message = f"{error_message}: {input_json}"
                logger.debug(error_message)
            raise ModelBehaviorError(error_message) from json_decode_error

        if not isinstance(json_data, dict):
            raise ModelBehaviorError(
                f"Invalid JSON input for tool {tool_name_for_display}: expected a JSON object"
            )

        if _debug.DONT_LOG_TOOL_DATA:
            logger.debug("Invoking MCP tool")
        else:
            logger.debug("Invoking MCP tool %s with input %s", tool_name_for_display, input_json)

        invocation = _mcp_invocation_tool.get()
        if invocation is None or invocation.server is not server or invocation.tool is not tool:
            snapshot = _invocation_tool_snapshot(server, tool)
            invocation = _MCPInvocationTool(server, snapshot) if snapshot is not None else None
            tool = snapshot or tool
        try:
            resolved_meta = await cls._resolve_meta(server, context, tool.name, json_data)
            merged_meta = cls._merge_mcp_meta(resolved_meta, meta)

            token = _mcp_invocation_tool.set(invocation)
            try:
                call_task = _create_callback_task(
                    _start_if_active(server.call_tool, tool.name, json_data)
                    if merged_meta is None
                    else _start_if_active(server.call_tool, tool.name, json_data, meta=merged_meta)
                )
            finally:
                _mcp_invocation_tool.reset(token)
            try:
                done, _ = await _await_tool_worker(
                    asyncio.wait({call_task}, return_when=asyncio.FIRST_COMPLETED),
                    failed=lambda: (
                        call_task.done()
                        and not call_task.cancelled()
                        and call_task.exception() is not None
                    ),
                )
                finished_task = done.pop()
                if finished_task.cancelled():
                    _raise_if_stopped()
                    # The public MCP error below hides the operation's cancellation from its caller.
                    _require_tool_output()
                    raise MCPToolCancellationError(
                        f"Failed to call tool '{tool.name}' on MCP server "
                        f"'{get_mcp_server_log_name(server.name)}': "
                        "tool execution was cancelled."
                    )
                result = finished_task.result()
                _require_tool_output()
            except asyncio.CancelledError:
                try:
                    await _cancel_and_await_task(call_task)
                except (asyncio.CancelledError, Exception):
                    pass
                raise
        except (UserError, MCPToolCancellationError):
            # Re-raise handled tool-call errors as-is; the FunctionTool failure pipeline
            # will format them into model-visible tool errors when appropriate.
            raise
        except Exception as e:
            _reraise_plugin_error(e)
            if isinstance(e, MCPError):
                # An MCP-level error (e.g. upstream HTTP 4xx/5xx, tool not found, etc.)
                # is not a programming error – re-raise so the FunctionTool failure
                # pipeline (failure_error_function) can handle it.  The default handler
                # will surface the message as a structured error result; callers who set
                # failure_error_function=None will have the error raised as documented.
                if _debug.DONT_LOG_TOOL_DATA:
                    logger.warning("MCP tool returned an error.")
                else:
                    server_log_name = get_mcp_server_log_name(server.name)
                    error_text = mcp_error_message(e)
                    logger.warning(
                        "MCP tool %s on server '%s' returned an error: %s",
                        tool_name_for_display,
                        server_log_name,
                        error_text,
                    )
                raise

            log_message = "Error invoking MCP tool"
            if not _debug.DONT_LOG_TOOL_DATA:
                log_message = get_mcp_server_log_message(
                    f"Error invoking MCP tool {tool_name_for_display} on server", server
                )
            log_tool_action_error(logger, log_message, e)
            raise AgentsException(
                f"Error invoking MCP tool {tool_name_for_display} on server "
                f"'{get_mcp_server_log_name(server.name)}': {e}"
            ) from e

        if _debug.DONT_LOG_TOOL_DATA:
            logger.debug("MCP tool completed.")
        else:
            logger.debug("MCP tool %s returned %s", tool_name_for_display, result)

        # If structured content is requested and available, use it exclusively. Results the
        # server flagged as errors keep their content instead, because that is where the
        # actionable failure text lives. MCP permits `structuredContent` alongside
        # `isError`, so this is an error-content precedence policy in this SDK rather than
        # the structured payload being invalid for a failed call.
        tool_output: ToolOutput
        structured_content = result_structured_content(result)
        if (
            server.use_structured_content
            and (structured_content or isinstance(structured_content, bool | int | float))
            and not result_is_error(result)
        ):
            tool_output = json_dumps(structured_content)
        else:
            tool_output_list: list[ToolOutputItem] = []
            for item in result.content:
                if item.type == "text":
                    tool_output_list.append(ToolOutputTextDict(type="text", text=item.text))
                elif item.type == "image":
                    tool_output_list.append(
                        ToolOutputImageDict(
                            type="image",
                            image_url=f"data:{image_mime_type(item)};base64,{item.data}",
                        )
                    )
                else:
                    # Fall back to text content holding the block serialized as JSON.
                    # ``str()`` on the dump would produce a Python repr (single quotes,
                    # ``None``/``True``), which the model cannot parse back as JSON.
                    tool_output_list.append(
                        ToolOutputTextDict(type="text", text=item.model_dump_json())
                    )
            if len(tool_output_list) == 1:
                tool_output = tool_output_list[0]
            else:
                tool_output = tool_output_list

        custom_data = await cls._extract_custom_data(
            server=server,
            context=context,
            tool_name=tool.name,
            tool_display_name=tool_name_for_display,
            arguments=json_data,
            result=result,
            tool_output=tool_output,
        )
        if custom_data and isinstance(context, ToolContext):
            context._custom_data = custom_data

        current_span = get_current_span()
        if current_span is not None:
            if isinstance(current_span.span_data, FunctionSpanData):
                if not isinstance(context, ToolContext) or (
                    context.run_config is None or context.run_config.trace_include_sensitive_data
                ):
                    current_span.span_data.output = tool_output
                current_span.span_data.mcp_data = {
                    "server": get_mcp_server_log_name(server.name),
                }
            else:
                if _debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA:
                    logger.warning("Current span is not a FunctionSpanData; skipping tool output")
                else:
                    logger.warning(
                        "Current span is not a FunctionSpanData, skipping tool output: %s",
                        current_span,
                    )

        return tool_output
