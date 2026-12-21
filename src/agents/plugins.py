"""Explicitly installed extensions for the Agents runner.

Plugins execute with the application's Python privileges. Only install trusted packages.
The SDK never imports packages from configuration, model input or a saved run.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Generic, Literal

from ._tool_identity import (
    FunctionToolLookupKey,
    get_function_tool_lookup_key,
    get_function_tool_lookup_key_for_tool,
    get_function_tool_qualified_name,
)
from .exceptions import UserError
from .run_context import TContext
from .util._types import MaybeAwaitable

if TYPE_CHECKING:
    from .items import ModelResponse, TResponseInputItem, TResponseStreamEvent
    from .run_config import ModelInputData
    from .tool import FunctionTool, Tool

PLUGIN_API_VERSION = 1
"""Plugin contract major. A package version is independent of this number."""


class PluginError(UserError):
    """A plugin contract, configuration or invocation error."""


class PluginConflictError(PluginError):
    """An installation conflicts with a plugin, a tool route or a request edit."""


@dataclass(frozen=True)
class PluginContext(Generic[TContext]):
    """One plugin's view of the current operation.

    The app supplies `context`. Only pass data you trust each plugin to read.
    `state` belongs to this installation for this Runner invocation. Concurrent tool
    calls share it. A resume or nested run gets fresh state. Turns start at one.
    A turn-limit fallback before the first model call reports turn zero.
    """

    context: TContext = field(repr=False)
    agent_name: str
    turn: int
    streamed: bool
    resumed: bool
    state: dict[str, Any] = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class ModelPatch:
    """Request changes for this turn only. Omit fields to leave them unchanged.

    One plugin may replace each field. Any number can append instructions, in
    installation order, after the replacement. The app's model input filter runs last.
    """

    instructions: str | None = None
    input: list[TResponseInputItem] | None = None
    append_instructions: str | None = None


@dataclass(frozen=True)
class PluginToolCall:
    """Read-only description of a local function call. Arguments are untrusted JSON."""

    name: str
    namespace: str | None
    call_id: str
    arguments: str = field(repr=False)
    _tool: FunctionTool = field(repr=False)

    def matches(self, tool: FunctionTool) -> bool:
        """Check the bound tool by identity, even when names coincide."""
        return self._tool is tool


@dataclass(frozen=True)
class ToolOutcome:
    """A tool result before output guardrails. Return ToolOutcome(value) to replace it.

    `is_error` identifies default SDK error outputs. A tool's own error formatting
    may return an ordinary value. Cache only results the app recognizes as successes.
    """

    output: Any = field(repr=False)
    is_error: bool = False


@dataclass(frozen=True)
class PluginEvent:
    """Payload-free attribution for an app's synchronous diagnostics callback."""

    plugin_name: str
    plugin_version: str
    agent_name: str
    turn: int
    hook: str
    action: str
    fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class AssistantTextPart:
    """One message part in response order. Refusal parts carry their refusal in text."""

    kind: Literal["output_text", "refusal"]
    text: str = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class Plugin(Generic[TContext]):
    """A versioned set of callbacks installed on an Agent or in RunConfig.

    Run plugins precede the active agent's plugins. Wrappers nest with the first
    plugin outermost. Await the zero-argument continuation at most once, in the
    same task, before returning. A replacement skips all inner wrappers. Keep
    authorization in the app's approval policies and guardrails.
    """

    name: str
    version: str
    api_version: int = PLUGIN_API_VERSION

    tools: Sequence[FunctionTool] = ()
    """Contribute local tools to this agent. RunConfig cannot grant tools across agents."""

    on_agent_start: (
        Callable[[PluginContext[TContext], list[TResponseInputItem]], MaybeAwaitable[None]] | None
    ) = None
    """Observe a copy of the agent's starting input before tool discovery, or raise to stop."""

    before_model: (
        Callable[[PluginContext[TContext], ModelInputData], MaybeAwaitable[ModelPatch | None]]
        | None
    ) = None
    """Inspect a copy of the prepared input and optionally patch this model turn."""

    wrap_model: (
        Callable[
            [PluginContext[TContext], ModelInputData, Callable[[], Awaitable[ModelResponse]]],
            Awaitable[ModelResponse],
        ]
        | None
    ) = None
    """Wrap or recover a non-streaming request, including retries. The SDK owns usage and IDs."""

    filter_assistant_text: (
        Callable[
            [PluginContext[TContext], Literal["output_text", "refusal"], tuple[str, ...]],
            tuple[str, ...],
        ]
        | None
    ) = None
    """Filter complete assistant parts before delivery, history, hooks and output validation.

    Called separately for text and refusals. Use filter_assistant_parts to see both together.
    Return one string per part of the given kind, in order. Preserve nonempty refusals.
    On these turns the runner requests model traces without payloads. It withholds the
    provider stream, then emits filtered deltas and completion after the model iterator closes.
    The SDK preserves token counts but drops extended and raw usage, even when
    preserve_raw_usage is set. Requires client-managed history. Model wrappers run
    inside this boundary.
    """

    on_model_event: (
        Callable[[PluginContext[TContext], TResponseStreamEvent], MaybeAwaitable[None]] | None
    ) = None
    """Inspect a copy before the runner queues a non-error provider event, or raise to stop."""

    require_approval: (
        Callable[[PluginContext[TContext], PluginToolCall], MaybeAwaitable[bool]] | None
    ) = None
    """Ask for approval on an otherwise automatic function call. Only the app can approve."""

    wrap_tool: (
        Callable[
            [PluginContext[TContext], PluginToolCall, Callable[[], Awaitable[ToolOutcome]]],
            Awaitable[ToolOutcome],
        ]
        | None
    ) = None
    """Wrap a local function after approval and input checks, before output checks."""

    before_handoff: Callable[[PluginContext[TContext], str], MaybeAwaitable[None]] | None = None
    """Inspect the destination name or raise to block the transfer before its callback."""

    before_output: Callable[[PluginContext[TContext], Any], MaybeAwaitable[None]] | None = None
    """Inspect a copy of a candidate final output or raise before the app's end hooks."""

    transform_text: Callable[[AsyncIterator[str]], AsyncIterator[str]] | None = None
    """Transform client text deltas from stream_text(). Raw events and storage are unchanged."""

    filter_assistant_parts: (
        Callable[[PluginContext[TContext], tuple[AssistantTextPart, ...]], tuple[str, ...]] | None
    ) = None
    """Filter text and refusals together in model order, across all messages in a response.

    Use this instead of filter_assistant_text when a policy depends on the order of
    different kinds of parts. Return one string per part. The SDK preserves the kinds,
    requires nonempty refusals to stay nonempty and applies the same delivery, trace
    and client-managed history rules as filter_assistant_text.
    """

    @property
    def _filters_assistant_text(self) -> bool:
        return self.filter_assistant_text is not None or self.filter_assistant_parts is not None

    def __post_init__(self) -> None:
        if not self.name.strip() or not self.version.strip():
            raise PluginError("Plugin name and version must be non-empty.")
        if self.api_version != PLUGIN_API_VERSION:
            raise PluginError(
                f"{self.name} {self.version} requires plugin API {self.api_version}. "
                f"This SDK supports API {PLUGIN_API_VERSION}."
            )
        if self.filter_assistant_text is not None and self.filter_assistant_parts is not None:
            raise PluginError(
                f"{self.name} {self.version} must choose filter_assistant_text or "
                "filter_assistant_parts, not both."
            )
        object.__setattr__(self, "tools", tuple(self.tools))
        if self.tools:
            from .tool import FunctionTool

            if any(not isinstance(tool, FunctionTool) for tool in self.tools):
                raise PluginError(f"{self.name} can only contribute FunctionTool instances.")


def _validate_plugins(
    plugins: Sequence[Plugin[Any]], *, run_level: bool = False
) -> tuple[Plugin[Any], ...]:
    installed = tuple(plugins)
    seen: dict[str, str] = {}
    for plugin in installed:
        if not isinstance(plugin, Plugin):
            raise TypeError("Install Plugin instances. Call the package's factory first.")
        if plugin.name in seen:
            raise PluginConflictError(
                f"Duplicate plugin {plugin.name!r} ({seen[plugin.name]} and {plugin.version}). "
                "Install it only once across RunConfig and the active agent."
            )
        if run_level and plugin.tools:
            raise PluginError(f"Install {plugin.name} on the agent that may use its tools.")
        seen[plugin.name] = plugin.version
    return installed


def _check_plugin_tools(
    plugins: Sequence[Plugin[Any]],
    tools: Iterable[Tool] = (),
    handoff_names: Iterable[str] = (),
) -> None:
    """Reserve distinct routes for package tools, including when a tool is disabled."""
    if not any(plugin.tools for plugin in plugins):
        return
    owners: dict[FunctionToolLookupKey, str] = {}
    qualified: dict[str, tuple[FunctionToolLookupKey, str]] = {}

    def reserve(key: FunctionToolLookupKey, name: str, owner: str, *, check: bool = False) -> None:
        prior = owners.get(key)
        # Responses also rejects "crm.lookup" beside "lookup" in namespace "crm".
        # Bare and deferred top-level tools can legitimately share a display name.
        if name in qualified:
            other, label = qualified[name]
            if "namespaced" in (key[0], other[0]):
                prior = label
        if check and prior is not None:
            raise PluginConflictError(
                f"{owner} and {prior} both define {name!r}. Use unique tool names or namespaces."
            )
        owners[key] = owner
        qualified[name] = (key, owner)

    for tool in tools:
        if key := get_function_tool_lookup_key_for_tool(tool):
            reserve(key, get_function_tool_qualified_name(tool) or key[-1], "an application tool")
    for name in handoff_names:
        if key := get_function_tool_lookup_key(name):
            reserve(key, name, "a handoff")
    for plugin in plugins:
        for contribution in plugin.tools:
            key = get_function_tool_lookup_key_for_tool(contribution)
            if key is None:
                raise PluginError(f"{plugin.name} contributed a tool with no name.")
            reserve(
                key,
                get_function_tool_qualified_name(contribution) or key[-1],
                f"{plugin.name} {plugin.version}",
                check=True,
            )
