"""Pass trusted plugins to Agent(plugins=[...]) when you define your Agent.

If someone else supplies the Agent, pass RunConfig(plugins=[...]) to the Runner.
The supplier can keep using the same Agent. Installing a wheel alone has no effect.

Plugins and their event observer require the SDK's original Runner.run and
Runner.run_streamed methods. If middleware replaces either method, runs without
plugins can keep using it. Trying to install plugins in that process raises
PluginError when Runner first uses the installation, before the affected Agent
calls its model. Test your startup configuration with a ScriptedModel and no tools.

Keep existing access controls enabled. A guardrail on the shop can miss a
specialist run. Test the middleware vendor's update on the actual delegated
call, including when access is revoked after an approval pause.
Finish active and queued work before replacing or restoring Runner methods.
A replacement that handles PluginError itself or detaches work owns reporting
the refusal and preventing its queue from retrying an unprotected order.

Plugins run with your app's Python privileges. Install only packages you trust.
Add any tools a package exports to the ordinary Agent.tools inventory before you audit it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Hashable
from dataclasses import InitVar, dataclass, field
from enum import Enum
from typing import Any, Generic, Literal, TypeAlias
from weakref import ReferenceType, ref

from typing_extensions import TypeVar

from . import _tool_identity, items, run_config, tool as tool_api
from ._response_parts import ResponsePart
from .exceptions import (
    PluginConflictError as PluginConflictError,
    PluginDeniedError as PluginDeniedError,
    PluginError as PluginError,
)
from .handoffs import Handoff
from .util._types import MaybeAwaitable

__all__ = [
    "PLUGIN_API_VERSION",
    "ModelPatch",
    "Plugin",
    "PluginConflictError",
    "PluginContext",
    "PluginDecision",
    "PluginDeniedError",
    "PluginEntry",
    "PluginError",
    "PluginEvent",
    "PluginHandoff",
    "PluginToolCall",
    "RequiredChecks",
    "ResponsePart",
    "ToolGrant",
    "ToolInvocation",
    "ToolNext",
    "VetoDecision",
]

# The context exposes the app's value. A plugin accepts that value through its callbacks.
_TContext_co = TypeVar("_TContext_co", covariant=True, default=Any)
TContext = TypeVar("TContext", contravariant=True, default=Any)

PLUGIN_API_VERSION = 1
"""Plugin API major supported by this SDK. Publishers version their packages independently."""


class PluginDecision(Enum):
    DENY = "deny"
    """Refuse this action, including when the app previously approved it."""

    REVIEW = "review"
    """Ask the app to decide this tool call through a ToolApprovalItem."""


VetoDecision: TypeAlias = Literal[PluginDecision.DENY] | None
"""Use as the return annotation on a veto hook, including an async one.

Return PluginDecision.DENY to stop the action. None leaves other checks in force.
Only check_tool can ask the app for review.
"""


@dataclass(frozen=True, eq=False)
class PluginToolCall:
    """Identify a call to a local function, including tools adapted from local MCP servers.

    Use `call.matches(audited_tool)` to exempt a function. An adapter's copy
    has its own identity, even if the name and namespace match. Keeping a
    record of the call does not keep the tool alive.
    """

    name: str
    """The selected function's name, such as `refund`."""

    namespace: str | None
    """The namespace for this call, such as `returns`, if present."""

    call_id: str
    """The tool call ID. Another order can have the same ID."""

    selected: InitVar[tool_api.FunctionTool] = field(kw_only=True)
    _selected: ReferenceType[tool_api.FunctionTool] = field(init=False, repr=False)

    def __post_init__(self, selected: tool_api.FunctionTool) -> None:
        object.__setattr__(self, "_selected", ref(selected))

    def matches(self, audited_tool: tool_api.FunctionTool) -> bool:
        """Whether Runner selected this exact tool."""
        return (selected := self._selected()) is not None and selected is audited_tool


@dataclass(frozen=True, eq=False, kw_only=True)
class PluginHandoff:
    """The selected transfer, including the tool name and declared destination.

    To exempt a route, register `route = handoff(agent)` in the source agent's
    handoffs and call `selection.matches(route)` in your check. Listing the Agent
    directly lets Runner create the Handoff when it resolves the list.

    Match the object you audited on this worker. If the supplier registers a copy,
    the original won't match. Re-audit if the supplier changes that object in place.
    """

    handoff: InitVar[Handoff[Any, Any]]
    tool_name: str = field(init=False)
    agent_name: str = field(init=False)
    _route: ref[Handoff[Any, Any]] = field(init=False, repr=False)

    def __post_init__(self, handoff: Handoff[Any, Any]) -> None:
        object.__setattr__(self, "tool_name", handoff.tool_name)
        object.__setattr__(self, "agent_name", handoff.agent_name)
        object.__setattr__(self, "_route", ref(handoff))

    def matches(self, handoff: Handoff[Any, Any]) -> bool:
        """Return True only for the exact selected Handoff while it is alive."""
        selected = self._route()
        return selected is not None and selected is handoff


_CHECK_HOOKS: tuple[str, ...] = ("check_tool", "before_handoff", "before_output", "check_response")


@dataclass(frozen=True)
class PluginContext(Generic[_TContext_co]):
    """Context for a hook on the active public agent.

    The app supplies context. Turns start at one. A provider retry or resumed approval
    keeps its turn. A turn-limit handler that runs before the first model call sees zero.

    If you restore a run after a failure, Runner counts from the turn in the checkpoint.
    A failed stream's `to_state()` can include the attempted turn.
    """

    context: _TContext_co = field(repr=False)
    """App context supplied to the hook.

    For a cached price, use the same authenticated account the supplier priced for.
    Wrappers for one call share a Python task. A formatter can set a ContextVar to log
    in to a shared printer. If the cache uses that login as the customer, the next
    shop can get the first shop's price.
    """

    agent_name: str
    turn: int


@dataclass(frozen=True, kw_only=True)
class ModelPatch:
    """Change this model request. None leaves a field unchanged.

    Only one plugin may replace instructions. Only one may replace input.
    After replacements, the Runner appends instructions on separate lines in installation order.
    Patches leave the Agent and saved history untouched.

    When a handoff guardrail needs the provider's conversation history, you can edit
    instructions. The Runner refuses input replacement so the check can still see the history.
    """

    instructions: str | None = field(default=None, repr=False)
    input: list[items.TResponseInputItem] | None = field(default=None, repr=False)
    append_instructions: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        for name, expected in (
            ("instructions", str),
            ("input", list),
            ("append_instructions", str),
        ):
            value = getattr(self, name)
            if value is not None and not isinstance(value, expected):
                raise PluginError(f"ModelPatch.{name} must be {expected.__name__} or None.")


@dataclass(frozen=True)
class PluginEvent:
    """Describe a decision without recording callback inputs or results.

    A "failed" action identifies a broken plugin callback.
    For before_model, "patched" means the edit passed conflict checks. A no-op emits no such event.
    The app's input filter can still change the request. Lifecycle hooks observe the final input.

    For check_tool, "requested" means a publisher asked for app review. "denied" is
    an intentional veto. "failed" identifies a broken check. For each installed
    check the app also sees how the attempt ended. "withheld" means Runner didn't
    invoke the tool on that attempt. "dispatched" means Runner called the selected
    tool's invoker, even if it later raised. A wrapper may skip the function body.
    Consult your service's records to establish whether a payment went through.
    If a sibling fails while the supplier is closing a connection, the outcome
    can reach the original run's observer after Runner raises.

    For before_handoff and before_output, "denied" means a veto and "failed" means a check error.
    Passing checks report "started" if Runner entered the transfer callback or either end hook.
    They report "not_run" if the action never started, for example when a later check vetoed it.
    Use the app's delivery receipt to confirm whether it sent an email.
    """

    plugin_name: str
    plugin_version: str
    turn: int
    hook: str
    action: str
    """Tool wrappers report body_returned as soon as the function returns to the SDK.

    Validation and delivery can still fail. body_started means the function began and
    the SDK observed no return. body_replaced means the SDK accepted a raw replacement.
    body_not_started means the function never began. These actions describe the
    decorated function. Check external effects with the service that owns them.
    """

    invocation_id: str | None = field(default=None, kw_only=True)
    """Match this event to ToolContext.invocation_id in the app's tool hooks.

    After approval and input guardrails, tool wrappers and "dispatched" or "withheld"
    check_tool events share this ID. Earlier holds and check decisions leave it None.
    A late outcome matches the invoice recorded by on_tool_start for that attempt.
    For an inner call, record the invoice in the hook passed to Agent.as_tool(hooks=...).
    The outer hook can miss it. A resumed delegation can also pause again
    without emitting a start or end hook for the current attempt.
    """


@dataclass(frozen=True, eq=False, repr=False)
class ToolInvocation(PluginToolCall):
    """One granted visit to a decorated function.

    Use `name` and `namespace` to describe the selected tool. Use
    `matches(audited_tool)` if a lookup is specific to an audited function.

    Wrappers run after input validation and see Python values before output validation.
    Both arguments and results can include fields the validators strip.
    On failure a wrapper can also receive the supplier's exception. Before giving
    it this access, see [ToolGrant](plugins.md#agents.plugins.ToolGrant).
    """

    arguments: str = field(repr=False)
    """Exact JSON the supplier's callback passed to the decorator."""

    tool_key: Hashable = field(init=False, repr=False)
    """A process-local key for this exact tool. A copy of the tool gets a different key.

    Use the key itself in a dictionary, together with the account and inputs the
    supplier uses. Don't store its id or hash. Keeping the key does not keep the
    tool alive or grant access to it.
    """

    def __post_init__(self, selected: tool_api.FunctionTool) -> None:
        super().__post_init__(selected)
        object.__setattr__(self, "tool_key", _tool_identity.tool_instance_key(selected))


ToolNext: TypeAlias = Callable[[], Awaitable[object]]
"""Receive a raw result from the next wrapper or the function body.

In an `around_call` formatter, use `await call_next()` exactly once. Await
it directly in the task running your formatter. Starting a separate task
for it raises PluginError. An `around_handler` cache can skip it on a hit.
Neither hook can retry the continuation after a timeout.

The wrappers for one visit nest in a single publisher task. The async body
runs in the supplier's task. A sync body uses a worker thread.

Your timeout can expire while the supplier continues a paid read. Once the
body starts, this await can last through the supplier's cleanup. Hold a
capacity limiter's slot across the await to keep the second customer
waiting during any rollback the body itself awaits.

Check the bill before retrying a purchase. The supplier may already have
bought a second quote. See [ToolGrant](plugins.md#agents.plugins.ToolGrant).
"""

_ToolWrapper: TypeAlias = Callable[
    [PluginContext[TContext], ToolInvocation, ToolNext], Awaitable[object]
]


@dataclass(frozen=True, repr=False, eq=False)
class ToolGrant:
    """Let a trusted plugin see and change the raw result of this exact decorated tool.

    The hook gets a `ToolInvocation` with `matches` and a `tool_key`. If your
    app also gives a publisher the supplier tool itself, revoking the grant
    cannot undo changes the publisher made to that tool.

    The supplier can pay twice before Runner raises an error, even with a
    formatter that just forwards the result. Running the wrapper adds a
    wait before the supplier gets its receipt. Suppose a broker pays 35p
    for a freight quote, times out during that wait and buys a backup quote.
    You can see the usual £11.50 rate and have paid 70p in lookup fees.

    Before granting access, test a timeout just after the service bills you.
    Leave the tool ungranted unless you know how the supplier prevents a
    second charge or posting. On the same Agent you can grant access to an
    audited catalog and leave the postage tool ungranted. Use check_tool
    without a grant if you only need review.

    Also check what the publisher's cache or error reporter keeps. It can
    receive raw arguments, results and exceptions. A reporter that captures
    traceback locals can collect an API key from a private helper even when the
    model sees only “Try the branch tomorrow.”

    Add the grant to RunConfig.plugin_tool_grants on each worker. Without a
    grant, Runner skips these wrappers. If you use RequiredChecks, pass the
    same Plugin instance to both constructors.

    Ask a supplier with a local queue to forward both the SDK ToolContext and
    the caller's Python task context. Runner raises PluginError if a worker
    handles the granted lookup on another request. The supplier's callback
    may already have charged a fee.

    A supplier forwarding this SDK context to a different binding of the same
    decorated function gets PluginError. Use a separate decoration for a private helper.
    """

    plugin: Plugin[Any]
    tool: tool_api.FunctionTool

    def __post_init__(self) -> None:
        if not isinstance(self.plugin, Plugin):
            raise PluginError(
                "ToolGrant requires the installed Plugin instance. "
                "For a RequiredChecks entry, use ToolGrant(entry.plugin, tool)."
            )
        if not isinstance(self.tool, tool_api.FunctionTool) or self.tool._handler_id is None:
            raise PluginError("ToolGrant requires a local decorated function tool.")
        if not self.tool._handler_id.local:
            raise PluginError(
                "ToolGrant cannot verify this tool's original invoker after serialization. "
                "Import the supplier's tool and grant that exact object on this worker."
            )


@dataclass(frozen=True, kw_only=True)
class Plugin(Generic[TContext]):
    """A publisher's callbacks. Use a distinct name such as "receipt_style.amount_first".

    RunConfig.plugins precedes the active Agent's plugins. Install each name once across both lists.

    Your callback can accept `PluginContext[Sale]`, where `Sale` is a Protocol
    describing the context fields it uses. An app whose context implements `Sale`
    can pass your plugin directly to its Agent.

    Each hook task inherits the caller's `ContextVar` bindings. For example,
    setting a tracing label there won't label the model request. These context
    copies are shallow. Use `ctx.context` for app state you intend to share.

    If a callback abandons its work while the run is still active (for example,
    it awaits a cancelled lookup), Runner reports the publisher and hook in
    a `PluginError`. The app can still cancel the run while a hook is waiting.
    """

    name: str
    version: str
    api_version: int = 1
    """The plugin API major your package targets. Omitting this argument declares v1."""

    before_model: (
        Callable[
            [PluginContext[TContext], run_config.ModelInputData], MaybeAwaitable[ModelPatch | None]
        ]
        | None
    ) = field(default=None, repr=False)
    """Return a patch or None. Each callback sees its own copy of the prepared request.

    Runner applies the active RunConfig's input filter after the edits. An Agent tool
    can supply its own RunConfig, so check its filter too. The publisher may see data
    that filter will redact, including earlier tool replies. A provider retry uses
    the same edits.
    """

    check_tool: (
        Callable[[PluginContext[TContext], PluginToolCall], MaybeAwaitable[PluginDecision | None]]
        | None
    ) = field(default=None, repr=False)
    """Request review or refuse a local FunctionTool call before invocation.

    Return None to leave other checks and the supplier's approvals in force.
    This hook receives no raw arguments. Provider-hosted tools execute outside this boundary.
    """

    before_handoff: (
        Callable[[PluginContext[TContext], PluginHandoff], MaybeAwaitable[VetoDecision]] | None
    ) = field(default=None, repr=False)
    """Check the selected transfer on the source agent.

    Use the route names or match an audited Handoff. This view has no public field
    for the model's arguments or the supplier's callback.

    Return PluginDecision.DENY to raise PluginDeniedError before the callback runs.
    Return None to let the remaining checks decide.
    A dynamic callback may return a different Agent. If RunConfig.run_handoff_input_guardrails
    is enabled, Runner uses the returned Agent's input guardrails.
    """

    before_output: Callable[[PluginContext[TContext], Any], MaybeAwaitable[VetoDecision]] | None = (
        field(default=None, repr=False)
    )
    """Inspect the final output, including output from tools and error handlers.

    Use output types that support copy.deepcopy. Runner takes a snapshot for the result
    and gives each check, end hook and output guardrail its own copy.
    A mailer still owns what it sends. If several agents can send mail, require the check
    on the starting Agent or RunConfig.
    Return PluginDecision.DENY to stop both end hooks and raise PluginDeniedError to the caller.
    Return None to continue. If copying or checking fails, Runner stops with a PluginError.
    Clients may have received stream events already. Tools may have executed.
    The default Agent.as_tool extractor preserves empty output that passed this check.
    """

    around_call: _ToolWrapper[TContext] | None = field(default=None, repr=False)
    """Wrap every visit, including cache hits. Await the continuation exactly once.

    Granted wrappers enter in installation order and return in reverse order.
    The decorator validates the outermost wrapper's return value.
    See [ToolGrant](plugins.md#agents.plugins.ToolGrant) before granting even a passthrough
    formatter access to a tool that can bill or send.
    """

    around_handler: _ToolWrapper[TContext] | None = field(default=None, repr=False)
    """Replace the function body or await it once. All around_call hooks surround this hook.

    Only one plugin may hold this position for a tool. Both hooks require an app ToolGrant.
    They run when the supplier invokes the decorated function.
    A hit skips any audit or permission check inside the body. Leave the tool
    uncached if the supplier needs those checks on every visit. Also check the
    cost of a miss as described in [ToolGrant](plugins.md#agents.plugins.ToolGrant).
    """

    filter_response: (
        Callable[
            [PluginContext[TContext], tuple[ResponsePart, ...]],
            MaybeAwaitable[tuple[str, ...] | None],
        ]
        | None
    ) = field(default=None, repr=False)
    """Return a tuple with one string per part, or None to leave the reply unchanged.

    Use part.text for an unchanged part. Parts include refusals in their original positions.
    Each editor sees previous edits. If an edit erases a refusal or invalidates a citation,
    Runner withholds the reply. Even in run_streamed(), Runner requests a complete response.
    After all checks pass, stream readers get Responses events built from the edited parts.
    """

    check_response: (
        Callable[
            [PluginContext[TContext], tuple[ResponsePart, ...]],
            MaybeAwaitable[VetoDecision],
        ]
        | None
    ) = field(default=None, repr=False)
    """Inspect the finished edit, including citation metadata. Return DENY to withhold it.

    Every checker sees the same unreleased parts. Treat them as sensitive.
    Use either response hook with OpenAIResponsesModel over HTTP or ScriptedModel,
    local history and preserve_raw_usage disabled. Runner withholds responses with
    unknown item, content or citation types. Protect tool traffic, protocol IDs
    and prior history separately. The provider can retain its original response.
    """

    def __post_init__(self) -> None:
        for hook in (*_CHECK_HOOKS, "filter_response"):
            callback = getattr(self, hook)
            if callback is not None and not callable(callback):
                raise PluginError(f"{self.name} needs a callable for {hook}.")
        if not self.name.strip() or not self.version.strip():
            raise PluginError("Give the plugin a non-empty name and version.")
        if self.api_version != PLUGIN_API_VERSION:
            raise PluginError(
                f"{self.name} {self.version} requires plugin API {self.api_version}. "
                f"Install a version compatible with this SDK's plugin API {PLUGIN_API_VERSION}."
            )


@dataclass(frozen=True)
class RequiredChecks(Generic[TContext]):
    """Install a plugin and require its checks across delegation and resume.

    For a shop-wide policy, add this entry to the starting Agent's ``plugins``.
    A specialist can add its own requirements for its work and further delegates.
    A bare Plugin also runs its checks while installed.
    """

    plugin: Plugin[TContext]

    policy_id: str = field(kw_only=True)
    """The app's stable identifier for checks that must follow this work.

    On resume, supply an entry with this identifier, publisher and check hooks.
    Keep this identifier across compatible package updates. Give independent
    policies distinct identifiers, even if both use the same package.
    """

    def __post_init__(self) -> None:
        if not isinstance(self.plugin, Plugin):
            raise PluginError("Bind a Plugin instance. If the package exports a factory, call it.")
        if not isinstance(self.policy_id, str) or not self.policy_id.strip():
            raise PluginError("Give RequiredChecks a non-empty policy_id.")
        if all(getattr(self.plugin, name) is None for name in _CHECK_HOOKS):
            raise PluginError(f"{self.plugin.name} has no check hook to mark required.")


PluginEntry: TypeAlias = Plugin[TContext] | RequiredChecks[TContext]
"""Accepted entries in Agent.plugins and RunConfig.plugins."""
