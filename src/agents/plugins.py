"""Trusted, explicit extensions for the standard Runner. Installing a package never activates it.

Import a plugin factory and pass its result in ``RunConfig(plugins=[...])``. Plugins execute
in process with application privileges. Neither a plugin manifest nor model input grants
permissions. Supply the current configuration again on resume. RunState does not load code.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from copy import deepcopy
from dataclasses import KW_ONLY, dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from ._config_coercion import coerce_dataclass_config
from .exceptions import UserError
from .util._types import MaybeAwaitable

if TYPE_CHECKING:
    from openai.types.responses import Response

    from .guardrail import InputGuardrail, OutputGuardrail
    from .items import TResponseInputItem
    from .lifecycle import RunHooks
    from .models.interface import Model
    from .tool import FunctionTool
    from .usage import Usage

__all__ = [
    "PLUGIN_API_VERSION",
    "ModelAttempt",
    "ModelCall",
    "ModelPatch",
    "Plugin",
    "PluginChange",
    "ToolCall",
    "check_cancelled",
    "read_response_usage",
    "set_response_usage",
]

PLUGIN_API_VERSION = 1


def read_response_usage(response: Response) -> Usage:
    """Snapshot SDK counts and per-request entries, including usage-less completions."""
    from .models.openai_responses import _usage_from_response
    from .usage import Usage

    usage = _usage_from_response(response)
    try:
        return deepcopy(usage)
    except Exception:
        # Opaque token detail extras may not be copyable. Keep the normalized
        # counters without passing any of those provider objects to the caller.
        totals = Usage()
        totals._add_totals(usage)
        return totals


def set_response_usage(response: Response, usage: Usage, *, reported: bool = True) -> None:
    """Set accounting on a fresh synthetic response before yielding its completion.

    Set reported=False if the original response omitted usage. Only its known number
    of requests is retained in that case. Supply detached, safe details: this is not
    a redaction function.
    """
    from openai.types.responses import ResponseUsage

    from .usage import _attach_normalized_usage, _mark_requests_completed_without_usage

    if not reported:
        response.usage = None
        if usage.requests:
            _mark_requests_completed_without_usage(response, usage.requests)
        return
    response.usage = ResponseUsage.model_validate(usage, from_attributes=True).model_copy(deep=True)
    _attach_normalized_usage(response.usage, usage)


def check_cancelled() -> None:
    """Raise on a runner stop or input veto inside the current plugin operation.

    Check before starting more work, especially after each pull in a buffering model
    wrapper. A model can yield a final event while handling cancellation.
    """
    from .run_internal.run_cancellation import _raise_if_stopped

    _raise_if_stopped()


@dataclass(frozen=True)
class ModelAttempt:
    """The host model and a usage sink for a buffered stream, or None for ordinary calls.

    Report safe counters synchronously in the stream task as soon as you receive them.
    A new report replaces this attempt's earlier one. It does not publish an event.
    Still include usage in the final response. Do not retain this callback.
    """

    model: Model = field(repr=False)
    report_stream_usage: Callable[[Usage], None] | None = field(repr=False)


@dataclass(frozen=True)
class ModelCall:
    """A logical request before the application's input filter. Turn numbers start at one.

    Input is a detached copy of the pending request, not necessarily full history. The
    context is the application's live context object and is never sent automatically.
    """

    agent_name: str
    turn: int
    context: Any = field(repr=False)
    instructions: str | None = field(repr=False)
    input: list[TResponseInputItem] = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class ModelPatch:
    """Replace either field for just this request. None leaves the field unchanged."""

    instructions: str | None = field(default=None, repr=False)
    input: list[TResponseInputItem] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class PluginChange:
    """A patch accepted before the app's filter. Contains no request or response values."""

    plugin: str
    version: str
    field: Literal["instructions", "input"]
    turn: int
    agent_name: str


@dataclass(frozen=True)
class ToolCall:
    """One approved function call. Use tool identity and app-provided scope for caching.

    The same name can refer to different functions. Arguments are the original JSON,
    not a trusted identity or policy decision. Treat the resolved tool as read-only.
    """

    agent_name: str
    name: str
    namespace: str | None
    call_id: str
    arguments: str = field(repr=False)
    context: Any = field(repr=False)
    tool: FunctionTool = field(repr=False)


@dataclass(frozen=True)
class Plugin:
    """A reusable extension. Callbacks can run concurrently across calls and runs.

    The SDK appends guardrails to the app's checks. It creates a fresh set of lifecycle
    hooks per run or resume and awaits the app's hooks first, then each plugin's in order.
    Plugin on_llm_start observers see a copy of the filtered input. Treat the other live
    hook arguments as read-only. For each model call, before_model sees the original request. One
    plugin may set each field. The app's call_model_input_filter gets the final say.

    One wrap_model factory can decorate the host's selected Model for each attempt.
    The runner still derives settings, retry advice and cleanup from the original model.
    Forward the host's request controls. Close your stream, not the shared model. A
    wrapper that suppresses events must still honor replay safety for side effects.

    The first wrap_tool is outermost. Await the bound continuation directly, at most once,
    or return a replacement. Approvals and input guardrails run first. Output guardrails
    still run on replacements. Treat the returned object as read-only; return a new value
    to replace it. Tool handlers may already convert failures to strings.
    Do not cache arbitrary outputs. Nested agent tools have their own approval lifecycle
    and cannot be short-circuited. Configure their plugins before starting the parent run.
    Keep the agent graph and plugin settings stable during the run. Hosted tools do not
    execute here.

    create_text_filter returns a fresh (chunk, final) -> str transform for stream_text.
    Successful completion flushes pending text. Approval pauses discard it.
    Raw events, results, sessions and traces are separate and unfiltered.
    Plugin exceptions propagate through the owning operation.
    """

    name: str
    version: str
    _: KW_ONLY
    api_version: int = PLUGIN_API_VERSION
    before_model: Callable[[ModelCall], MaybeAwaitable[ModelPatch | None]] | None = None
    wrap_model: Callable[[ModelAttempt], Model] | None = None
    wrap_tool: Callable[[ToolCall, Callable[[], Awaitable[Any]]], Awaitable[Any]] | None = None
    create_text_filter: Callable[[], Callable[[str, bool], str]] | None = None
    create_hooks: Callable[[], RunHooks[Any]] | None = None
    input_guardrails: Sequence[InputGuardrail[Any]] = ()
    output_guardrails: Sequence[OutputGuardrail[Any]] = ()


def _normalize_plugins(plugins: Sequence[Plugin | dict[str, Any]]) -> tuple[Plugin, ...]:
    installed: dict[str, Plugin] = {}
    wrapper: Plugin | None = None
    for value in plugins:
        plugin = coerce_dataclass_config(value, Plugin, parameter_name="plugin")
        if not plugin.name.strip() or not plugin.version.strip():
            raise UserError("Plugins require a non-empty name and version.")
        if plugin.api_version != PLUGIN_API_VERSION:
            raise UserError(
                f"Plugin {plugin.name}@{plugin.version} requires plugin API {plugin.api_version}; "
                f"this SDK supports {PLUGIN_API_VERSION}."
            )
        if plugin.name in installed:
            raise UserError(
                f"Duplicate plugin {plugin.name}: {installed[plugin.name].version} and "
                f"{plugin.version}. Install only one version."
            )
        if plugin.wrap_model is not None:
            if wrapper is not None:
                raise UserError(
                    f"Plugin conflict on wrap_model: {wrapper.name}@{wrapper.version} and "
                    f"{plugin.name}@{plugin.version}. Configure only one model wrapper."
                )
            wrapper = plugin
        installed[plugin.name] = plugin
    return tuple(installed.values())
