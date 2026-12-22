"""Facts carried by copies of an SDK-issued tool context.

A live invoker can dispatch a delegate. After dispatch closes, the context
can still identify the caller's pending approval. It cannot run the delegate
again under that caller's plugin permissions.
"""

from __future__ import annotations

from threading import Lock
from typing import TYPE_CHECKING, Any
from weakref import ref

from ..agent_tool_state import _AgentToolInvocation, _questions_to_offer, get_agent_tool_state_scope
from ..exceptions import PluginError, _raise_data_redacted_error

if TYPE_CHECKING:
    from ..tool_context import ToolContext
    from .plugin_scope import ToolDispatch
    from .plugin_tool_wrappers import ToolWrappers


def _expired() -> PluginError:
    return PluginError(
        "Runner needs an active invocation of the selected tool. "
        "Wait for Runner to enter on_invoke_tool after approval and input checks. "
        "Await delegated work there. Before deciding whether to start a new run, "
        "check the affected system's records. A new run can repeat the action."
    )


class DecorationId:
    """Identity of one bound invoker. Copies still call the same decorated body."""

    __slots__ = ("_body",)

    def __init__(self, body: object | None) -> None:
        self._body = body

    def rebind(self) -> DecorationId:
        return DecorationId(self._body)

    @property
    def local(self) -> bool:
        return self._body is not None

    def may_share_body(self, other: DecorationId) -> bool:
        return self._body is None or other._body is None or self._body is other._body

    def __deepcopy__(self, memo: dict[int, Any]) -> DecorationId:
        return self.rebind()

    def __reduce__(self) -> tuple[type[DecorationId], tuple[None]]:
        # Across processes we can't tell which invoker a supplier wrapper calls.
        return DecorationId, (None,)


class DispatchOrigin:
    """A run or issued tool call. Only tool calls can admit a delegation."""

    def __init__(
        self,
        configured: bool,
        handler: DecorationId | None = None,
        *,
        context: ToolContext[Any] | None = None,
        parent: DispatchOrigin | None = None,
    ) -> None:
        self._selected_handler = handler
        self._context = ref(context) if context is not None else None
        self._call = (
            ref(context.tool_call)
            if context is not None and context.tool_call is not None
            else None
        )
        self.scope_id = get_agent_tool_state_scope(context) if context is not None else None
        self.configured = configured
        self._closed = False
        self._failure: type[PluginError] | None = None
        self._active: ref[ToolDispatch] | None = None
        self._parent = parent
        self._lock: Lock = parent._lock if parent is not None else Lock()
        if configured and parent is not None:
            parent.record_plugin_use()

    def checkpoint_key(self) -> _AgentToolInvocation:
        call = self._call() if self._call is not None else None
        return _AgentToolInvocation(call, self.scope_id)

    def attach(self, context: object) -> None:
        setattr(context, _ORIGIN, self)

    def record_plugin_use(self, failure: PluginError | None = None) -> None:
        """Remember which callers owe the app a plugin decision."""
        kind = type(failure) if failure is not None else None
        detail = str(failure) if failure is not None else None
        origin: DispatchOrigin | None = self
        with self._lock:
            while origin is not None:
                # Late work can expire its old ticket. Its caller has already settled.
                if origin._closed:
                    kind = None
                if origin.failed or (origin.configured and kind is None):
                    break
                origin.configured = True
                if kind is not None:
                    if (call := origin._invocation()) is not None:
                        call.failure_detail = detail
                    origin._failure = kind
                origin = origin._parent

    @property
    def failed(self) -> bool:
        return self._failure is not None

    def close(self) -> None:
        # The supplier and its worker may settle on different threads.
        with self._lock:
            self._closed = True

    def fail(self, message: str, kind: type[PluginError] = PluginError) -> PluginError:
        """Keep only the SDK error type once this invocation releases its caller."""
        error = kind(message)
        self.record_plugin_use(error)
        return error

    def offer(self, result: object) -> None:
        """Remember the questions returned to this supplier on this visit."""
        offered = tuple(_questions_to_offer(result))
        with self._lock:
            call = self._invocation()
            if call is not None and call.check_stop is not None:
                call.offered = offered

    def check_recovery(self) -> None:
        if (call := self._invocation()) is not None:
            call.check_delivery(returned=False)
        self.check_failure()

    def check_failure(self) -> None:
        if self._failure is not None:
            # Keep names and policy IDs on the live invocation only.
            call = self._invocation()
            detail = call.failure_detail if call is not None else None
            _raise_data_redacted_error(
                self._failure(
                    detail
                    or "This invocation ended after a plugin stopped the order. "
                    "Before you start a new run, check which actions the service completed."
                )
            )

    def check_handler(self, handler: DecorationId) -> tuple[ToolContext[Any], ToolWrappers] | None:
        # Suppliers can call other, private helpers with the same context.
        selected = self._selected_handler
        if self.configured and selected is not None and selected.may_share_body(handler):
            issued = self.check_dispatch()
            if issued.wrappers is not None:
                issued.require_request()
                if selected is not handler:
                    issued.wrappers.refuse_alias()
                return issued.context, issued.wrappers
        return None

    def _invocation(self) -> ToolDispatch | None:
        active = self._active
        return active() if active is not None else None

    def live_invocation(self) -> ToolDispatch:
        if (call := self._invocation()) is None or call.caller.run is None:
            raise _expired()
        return call

    def check_dispatch(self, *, settling_tool: bool = False) -> ToolDispatch:
        call = self.live_invocation()
        if (check := call.check_stop) is None:
            raise _expired()
        check(settling_tool)
        if not settling_tool:
            self.check_failure()
        return call

    def __deepcopy__(self, memo: dict[int, Any]) -> DispatchOrigin:
        return self

    def __reduce__(self) -> tuple[type[DispatchOrigin], tuple[bool, DecorationId | None]]:
        return DispatchOrigin, (self.configured, self._selected_handler)


_ORIGIN = "_sdk_dispatch_origin"
_UNVERIFIED = DispatchOrigin(configured=False)


def dispatch_origin(context: object) -> DispatchOrigin | None:
    origin = getattr(context, _ORIGIN, None)
    return origin if isinstance(origin, DispatchOrigin) else None


def copy_dispatch_origin(source: object, target: object) -> None:
    if origin := dispatch_origin(source):
        origin.attach(target)


def agent_tool_invocation(
    view: ToolContext[Any],
) -> tuple[ToolContext[Any], _AgentToolInvocation]:
    """Use the issuing call's approval state while leaving app data on the supplier's view."""
    origin = dispatch_origin(view)
    if origin is not None and origin._context is not None:
        parent = origin._context()
        owner = parent if parent is not None else view
        return owner, origin.checkpoint_key()

    from ..tool_context import ToolContext

    return view, _AgentToolInvocation(
        view.tool_call if isinstance(view, ToolContext) else None, get_agent_tool_state_scope(view)
    )
