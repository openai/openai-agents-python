"""Opt-in extensions for model instructions, local function tools and client text.

Plugins run as trusted application code. Install only plugins you trust with the
application context, model instructions, tool arguments and tool results.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from ._tool_identity import resolve_tool_name_collisions
from .agent import Agent
from .exceptions import UserError
from .guardrail import InputGuardrail, OutputGuardrail
from .handoffs import Handoff, handoff
from .run_context import TContext
from .tool import FunctionTool, ToolOriginType, get_function_tool_origin

__all__ = ["ModelRequest", "Plugin", "PluginChange", "ToolCall", "ToolResult", "install_plugins"]


@dataclass(frozen=True)
class ModelRequest:
    """The current agent's instructions and application context for a one-based turn."""

    turn: int
    instructions: str | None
    context: Any
    agent_name: str


@dataclass(frozen=True)
class ToolCall:
    """An authorized function call with the original JSON arguments and application context.

    Match (namespace, name) together. A bare tool has namespace None. A namespaced
    tool keeps its explicit namespace. For a deferred top-level tool, namespace
    equals name, distinguishing it from a bare tool with the same name.
    """

    name: str
    arguments: str
    context: Any
    agent_name: str
    call_id: str
    namespace: str | None = None


@dataclass(frozen=True)
class ToolResult:
    """An invocation result visible to wrappers.

    is_error marks SDK-generated failures and errors signaled by inner wrappers.
    Tools can also return application-specific failures as ordinary values.
    The SDK applies the declared output type adapter to new or changed results.
    A wrapper that returns the unchanged result avoids repeating validation.
    Original SDK errors bypass the adapter. Custom error JSON is checked before
    the first wrapper receives it. Return new values instead of modifying delegated
    objects. Pydantic can trust existing model instances by design.
    """

    value: Any
    is_error: bool = False


@dataclass(frozen=True)
class PluginChange:
    """Attribution for an instruction replacement, without request content."""

    plugin: str
    version: str
    turn: int
    field: Literal["instructions"] = "instructions"


@dataclass(frozen=True)
class Plugin:
    """A versioned set of extensions, applied in installation order.

    Only one before_model callback may return a replacement string per turn.
    A wrap_tool callback can return a result directly or await call_next once
    in the same task before it returns. The first wrapper is outermost and
    can skip inner wrappers. Each transform_text receives the preceding
    iterator's output for client delivery only, scoped to one stream.

    filter_assistant_text receives the joined text and the joined refusal
    of each assistant message separately. Return safe text and never erase
    a refusal. The runner disables model spans, retains only normalized usage
    counters and replaces provider events with filtered deltas and a completion
    at turn end. It skips automatic session compaction because the provider
    can return the original message when compacting by response ID.
    The starting agent's filters also run after each handoff, following the
    active agent's filters. Other channels such as tool calls are unchanged.

    Tools, handoffs and guardrails append to the agent's existing lists.
    Native guardrail timing applies. Use a sequential input guardrail to
    block the first model call. Output checks belong to the final agent
    and cannot retract text already sent to a client.
    """

    name: str
    version: str
    api_version: int = 1
    tools: tuple[FunctionTool, ...] = ()
    before_model: Callable[[ModelRequest], Awaitable[str | None]] | None = None
    wrap_tool: (
        Callable[[ToolCall, Callable[[], Awaitable[ToolResult]]], Awaitable[ToolResult]] | None
    ) = None
    transform_text: Callable[[AsyncIterator[str]], AsyncIterator[str]] | None = None
    handoffs: tuple[Handoff[Any, Any], ...] = ()
    input_guardrails: tuple[InputGuardrail[Any], ...] = ()
    output_guardrails: tuple[OutputGuardrail[Any], ...] = ()
    filter_assistant_text: Callable[[str], str] | None = None


@dataclass(frozen=True)
class _PluginChain:
    plugins: tuple[Plugin, ...]
    on_change: Callable[[PluginChange], None] | None


def _is_local_function(tool: FunctionTool) -> bool:
    origin = get_function_tool_origin(tool)
    return (
        not tool._is_agent_tool
        and not tool._is_codex_tool
        and origin is not None
        and origin.type == ToolOriginType.FUNCTION
    )


def install_plugins(
    agent: Agent[TContext],
    *plugins: Plugin,
    on_change: Callable[[PluginChange], None] | None = None,
) -> Agent[TContext]:
    """Clone an agent and append plugins without replacing application hooks.

    Install from the original agent to upgrade or remove plugins. A supplied
    on_change callback replaces the previous observer for the whole chain.
    """
    previous = agent._plugins
    installed = previous.plugins if previous is not None else ()
    names = {plugin.name for plugin in installed}
    tools = list(agent.tools)
    handoffs = list(agent.handoffs)
    input_guardrails = list(agent.input_guardrails)
    output_guardrails = list(agent.output_guardrails)
    for plugin in plugins:
        if plugin.api_version != 1:
            raise UserError(
                f"Plugin {plugin.name!r} requires an unsupported api_version. Expected 1."
            )
        if plugin.name in names:
            raise UserError(f"Duplicate plugin name {plugin.name!r}")
        names.add(plugin.name)
        for tool in plugin.tools:
            if not isinstance(tool, FunctionTool) or not _is_local_function(tool):
                raise UserError(f"Plugin {plugin.name!r} must provide only local function tools")
            tools.append(tool)

        handoffs.extend(plugin.handoffs)
        input_guardrails.extend(plugin.input_guardrails)
        output_guardrails.extend(plugin.output_guardrails)

    if any(plugin.tools or plugin.handoffs for plugin in plugins):
        routes = [item if isinstance(item, Handoff) else handoff(item) for item in handoffs]
        resolve_tool_name_collisions(tools, routes, collision_policy="error")

    if previous is not None and on_change is None:
        on_change = previous.on_change
    chain = _PluginChain(installed + plugins, on_change) if names or on_change is not None else None
    return agent.clone(
        tools=tools,
        handoffs=handoffs,
        input_guardrails=input_guardrails,
        output_guardrails=output_guardrails,
        _plugins=chain,
    )
