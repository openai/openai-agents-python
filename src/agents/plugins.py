"""Trusted extensions for individual Runner calls.

Pass plugins to RunConfig in execution order. Treat them like other application
dependencies. They run with the application's privileges and receive its local
context. The SDK never loads code from model output or saved state. Install any
tools explicitly on the agent, for example with agent.clone(tools=[*agent.tools,
lookup]). Keep permissions in app guardrails and approval policy.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from .exceptions import UserError

if TYPE_CHECKING:
    from .tool import FunctionTool

PLUGIN_API_VERSION = 1


class PluginError(UserError):
    """A plugin rejected an operation or the selected plugins cannot work together."""


@dataclass(frozen=True)
class PluginContext:
    """One plugin's view of the current operation.

    The turn starts at one and follows the runner across handoffs. The context
    is the app object. State belongs to this plugin for this Runner invocation
    only. Concurrent tools can access it simultaneously. Resuming starts new
    plugin state and keeps the runner's turn number. total_tokens is the
    usage reported so far, which can lag the live provider stream.
    """

    turn: int
    agent_name: str
    context: Any
    state: dict[str, Any]
    total_tokens: int


@dataclass(frozen=True)
class ModelRequest:
    """The request settings after app filters and earlier plugins."""

    instructions: str | None
    temperature: float | None
    max_tokens: int | None


@dataclass(frozen=True)
class ModelPatch:
    """Set fields for one logical model call. None leaves the field unchanged."""

    instructions: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None


@dataclass(frozen=True)
class PluginChange:
    """A conflict-free request edit, without the original or replacement value."""

    plugin: str
    version: str
    turn: int
    field: Literal["instructions", "temperature", "max_tokens"]


@dataclass(frozen=True)
class ToolCall:
    """An approved local function call. Match the live tool by identity for opt-in."""

    name: str
    namespace: str | None
    arguments: str
    call_id: str
    tool: FunctionTool


@dataclass(frozen=True)
class ToolResult:
    """A local function's output before tool output guardrails and schema checks.

    The SDK marks default failure conversions as errors. An application error
    formatter may return an ordinary value. Cache only known successful values.
    """

    output: Any
    is_error: bool = False


@dataclass(frozen=True)
class PluginEvent:
    """Lifecycle notifications for the standard runner.

    Before a handoff, name identifies its selected transfer tool. For a local
    function approval request, name identifies the function. This event marks
    a pending request in the function batch. It does not cover every approval
    source or report a grant.
    """

    kind: Literal["agent_start", "model_end", "before_handoff", "approval_requested"]
    name: str | None = None


@dataclass(frozen=True)
class Plugin:
    """Install one trusted package with a stable name and its installed version.

    Callbacks run in registration order. Raise PluginError to block a step.
    before_model runs once per turn, before transport retries. Two writers for
    one field conflict. on_event can stop a selected handoff before invocation.
    Neither callback grants approval.

    The first tool wrapper is outermost. It can return a replacement or await
    call_next() once in the same task. Short circuits skip the handler and
    its argument validation. Use app approval and input guardrails to enforce
    access, including for cache hits. Wrappers can recover propagated handler
    exceptions. A downstream PluginError still stops the step even if a wrapper
    returns a fallback. Wrappers skip MCP, provider-hosted and agent tools. By default
    Agent.as_tool starts a new runner with the parent configuration, fresh
    plugin state and its own turn count. Pass a separate run_config to as_tool
    to select different plugins for that child.

    transform_text wraps the previous text iterator in registration order.
    Consume result.stream_text() to apply it. Raw stream_events(), app output,
    session history and traces retain their normal behavior.
    """

    name: str
    version: str
    api_version: int = PLUGIN_API_VERSION
    before_model: Callable[[PluginContext, ModelRequest], Awaitable[ModelPatch | None]] | None = (
        None
    )
    wrap_tool: (
        Callable[
            [PluginContext, ToolCall, Callable[[], Awaitable[ToolResult]]], Awaitable[ToolResult]
        ]
        | None
    ) = None
    transform_text: Callable[[AsyncIterator[str]], AsyncIterator[str]] | None = None
    on_event: Callable[[PluginContext, PluginEvent], Awaitable[None]] | None = None
    filter_assistant_text: Callable[[str], str] | None = None
    """Filter new assistant messages before the runner exposes, parses or stores them.

    The runner calls each filter synchronously in plugin order, once for the
    combined text and separately for any refusal in each message. Return a
    nonempty string. Errors stop the turn. The runner omits sensitive trace
    payloads, discards annotations, logprobs and message extensions, and waits
    for the provider stream to finish before emitting filtered text or refusal
    deltas and a reconstructed completion. Other raw provider events are omitted.
    Semantic run events still apply. The SDK omits raw usage, skips automatic
    session compaction and hides model failure details, including from retry
    policies. This filter does not cover tools, reasoning, provider storage,
    logs, prior history or app code.
    """


__all__ = [
    "PLUGIN_API_VERSION",
    "ModelPatch",
    "ModelRequest",
    "Plugin",
    "PluginChange",
    "PluginContext",
    "PluginError",
    "PluginEvent",
    "ToolCall",
    "ToolResult",
]
