"""Keep an SDK delegation attached to the invocation that requested it."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import MethodType
from typing import TYPE_CHECKING, Any
from weakref import ref

from ..exceptions import PluginError, _reraise_plugin_error
from .issued_calls import (
    _UNVERIFIED,
    DecorationId,
    DispatchOrigin,
    _expired,
    dispatch_origin,
)

if TYPE_CHECKING:
    from ..items import ToolApprovalItem
    from ..run import Runner, _ManagedRunner
    from ..run_config import RunOptions
    from ..run_context import _ToolInvocationRecord
    from ..tool_context import ToolContext
    from .plugin_tool_wrappers import ToolWrappers
    from .plugins import PluginRun


def _require_request(local: bool) -> None:
    if not local:
        raise PluginError(
            "The tool's plugins need the caller's Python context. "
            "Submit contextvars.copy_context() with the queued job and start its task "
            "in that context. Forward the SDK-issued tool context to the invoker."
        )


class PluginScope:
    """Own this run's installation and decisions, including an immediate stream snapshot."""

    def __init__(self, parent: DispatchOrigin | None) -> None:
        self.origin = DispatchOrigin(False, parent=parent)
        self.run: PluginRun | None = None
        self._closed_with_plugins = False

    @property
    def configured(self) -> bool:
        run = self.run
        return run.configured if run is not None else self._closed_with_plugins

    @contextmanager
    def activate(self) -> Iterator[None]:
        token = _current.set(_Caller(self, self.origin))
        try:
            yield
        finally:
            _current.reset(token)

    def close(self) -> None:
        # A copied task context can remember closure without retaining the run.
        self._closed_with_plugins = self.configured
        self.run = None
        self.origin.close()


@dataclass(eq=False, frozen=True, slots=True)
class _Caller:
    """Each run or invocation has its own identity, even when they share a scope."""

    scope: PluginScope | None
    origin: DispatchOrigin | None

    @property
    def is_current(self) -> bool:
        return _current.get() is self

    @property
    def run(self) -> PluginRun | None:
        return self.scope.run if self.scope is not None else None


_NO_RUN = _Caller(None, None)
_current = ContextVar("agents_plugin_run", default=_NO_RUN)


def current_plugin_run() -> PluginRun | None:
    return _current.get().run


def current_origin() -> DispatchOrigin | None:
    return _current.get().origin


def plugin_failure(message: str, kind: type[PluginError] = PluginError) -> PluginError:
    """Stop this order even if supplier cleanup later reports a different error."""
    if origin := current_origin():
        return origin.fail(message, kind)
    return kind(message)


class ToolDispatch(AbstractContextManager["ToolDispatch"]):
    """Runner owns this record from tool selection through supplier invocation."""

    offered: tuple[ToolApprovalItem, ...] = ()

    def __init__(
        self,
        context: ToolContext[Any],
        record_entry: Callable[[], None] | None = None,
        *,
        handler: DecorationId | None = None,
        checked: bool = False,
    ) -> None:
        self.context = context
        caller = _current.get()
        scope = caller.scope
        if scope is None and checked:
            raise _expired()
        # An issued review still needs consent after the shop removes an optional plugin.
        protected = checked or (scope is not None and scope.configured)
        self.origin = DispatchOrigin(
            protected,
            handler,
            context=context,
            parent=caller.origin,
        )
        self.caller = _Caller(scope, self.origin)
        self.failure_detail: str | None = None
        self.reviews: set[_ToolInvocationRecord] = set()
        self.record: _ToolInvocationRecord | None = None
        self.record_entry = record_entry
        self.wrappers: ToolWrappers | None = None
        self.check_stop: Callable[[bool], None] | None = None
        # Until Runner enters the invoker, an approval or guardrail has no authority to call it.
        self.origin.attach(context)

    def __enter__(self) -> ToolDispatch:
        self._token = _current.set(self.caller)
        return self

    def require_request(self) -> None:
        _require_request(self.caller.is_current)

    def expect_review(self, review: _ToolInvocationRecord | None) -> None:
        with self.origin._lock:
            if self.record is not None and self.check_stop is not None:
                self.record.mark_reviewed_delegation()
                if review is not None:
                    self.reviews.add(review)
                return
        raise self.origin.fail(
            "Cannot verify the enclosing call for tool review. "
            "Check the service ledger for this order. Don't replay an older snapshot."
        )

    def check_delivery(self, *, returned: bool) -> None:
        """Return the child's issued questions or its settled result.

        An enclosing error handler could itself place a replacement order.
        The app's decision covers the tool it reviewed, including that tool's
        own recovery. A caller's fallback needs the app to reconcile the order.
        """
        if self.origin.failed:
            return
        if self.record is None or not self.record.reviewed_delegation:
            return
        if returned:
            due = {
                review.request_id
                for record in self.reviews
                if not record.completed and (review := record.plugin_review) and not review.approved
            }
            if due.issubset(q._review_id for q in self.offered):
                return
        self.origin.fail(
            "The supplier couldn't finish an order with a check_tool review. "
            "Check the service ledger for this order. Don't replay an older snapshot."
        )

    def on_entry(self) -> None:
        from .plugins import capture_dispatch_check

        self.check_stop = capture_dispatch_check()
        self.origin._active = ref(self)
        if self.origin.configured:
            self.origin.live_invocation()
        if self.record_entry is not None:
            self.record_entry()
        if (record := self.record) is not None and (
            record.plugin_review is not None or record.reviewed_delegation
        ):
            # The native plan keeps the execution record and even partial receipts
            # for this proposal. A caller on a new response still needs that response.
            prepare_review().close()

    def __exit__(
        self, exc_type: type[BaseException] | None, error: BaseException | None, tb: object
    ) -> None:
        try:
            # Stop accepting work, then record the outcome while the caller still owns it.
            with self.origin._lock:
                self.check_stop = None
            try:
                self.check_delivery(returned=exc_type is None)
            finally:
                self.origin.close()
            if exc_type is None:
                self.origin.check_failure()
            elif self.origin.failed and error is not None and issubclass(exc_type, Exception):
                from .run_cancellation import _recovery_stopped

                # The supplier may have closed a resource and replaced the veto with
                # an ordinary outage. Don't let that outage authorize recovery upstream.
                if not _recovery_stopped():
                    _reraise_plugin_error(error)
                    self.origin.check_failure()
        finally:
            self.origin._active = None
            self.record_entry = None
            _current.reset(self._token)
            del self._token


class DelegatedRun:
    """Capture the Agent tool's caller and recheck its invocation at admission."""

    def __init__(self, tool_context: object) -> None:
        self.origin = origin = dispatch_origin(tool_context) or _UNVERIFIED
        call = origin._invocation()
        self._local = call is not None and call.caller.is_current

    def local_parent(self) -> PluginRun | None:
        if self._local and (call := self.origin._invocation()) is not None:
            return call.caller.run
        return None

    def admit(self, *, configured: bool) -> None:
        if configured or self.origin.configured:
            self.origin.check_dispatch()
            _require_request(self._local)


_delegation: ContextVar[DelegatedRun | None] = ContextVar("agents_plugin_delegation", default=None)


@contextmanager
def runner_invocation(delegation: DelegatedRun | None = None) -> Iterator[None]:
    """Public Runner calls start independently. Agent tools supply their issuer."""
    token = _delegation.set(delegation)
    caller = _current.set(_NO_RUN)
    try:
        yield
    finally:
        _current.reset(caller)
        _delegation.reset(token)


def claimed_delegation() -> DelegatedRun | None:
    return _delegation.get()


def record_returned_plugin_error(origin: DispatchOrigin) -> None:
    # A replacement can return a refusal from a worker that never had this ticket.
    failure = None
    if origin._invocation() is not None and replaced_runner_method() is not None:
        failure = PluginError(
            "An installed plugin was refused. Check the service ledger before retrying."
        )
    origin.record_plugin_use(failure)


def prepare_review(request: _ToolInvocationRecord | None = None) -> ExitStack:
    """Hold the affected orders. Close after their ledgers have recorded this review."""
    recorded = ExitStack()
    scope = _current.get().scope
    if scope is None or scope.run is None:
        return recorded
    until_recorded = scope.run.required.require_reviewed_result(recorded)
    callers = []
    origin: DispatchOrigin | None = scope.origin
    while origin is not None:
        if (call := origin._invocation()) is not None:
            if (run := call.caller.run) is not None:
                until_recorded = run.required.require_reviewed_result(until_recorded)
            callers.append(call)
        origin = origin._parent
    # Reserve every affected order before any ledger can publish the new question.
    for call in callers:
        call.expect_review(request)
    return recorded


def replaced_runner_method() -> str | None:
    from ..run import _SDK_RUNNER_FUNCTIONS, Runner

    # Resolving a descriptor can select a different callable in a queued worker.
    attributes = vars(Runner)
    for name, original in _SDK_RUNNER_FUNCTIONS.items():
        entry = attributes.get(name)
        if type(entry) is classmethod or (type(entry) is MethodType and entry.__self__ is Runner):
            # Removing instrumentation can restore the SDK's previously bound method.
            if entry.__func__ is original:
                continue
        return name
    return None


def unsupported_runner(name: str) -> str:
    return (
        f"Cannot install plugins because this app replaces Runner.{name}. "
        "You can keep the replacement and run without plugins. "
        "Ask your middleware vendor for a compatible update. Test its checks on delegated "
        "calls before enabling plugins. Finish active and queued work before changing workers."
    )


@contextmanager
def agent_tool_runner(
    context: object, options: RunOptions[Any]
) -> Iterator[tuple[type[_ManagedRunner] | type[Runner], RunOptions[Any]]]:
    from ..run import Runner, _ManagedRunner

    delegation = DelegatedRun(context)
    if (name := replaced_runner_method()) is None:
        with runner_invocation(delegation):
            yield _ManagedRunner, options
    elif delegation.origin.configured:
        raise PluginError(unsupported_runner(name))
    else:
        # Public wrappers can require the original Agent-tool call signature.
        public_options: RunOptions[Any] = {
            "context": options["context"],
            "run_config": options["run_config"],
            "max_turns": options["max_turns"],
            "hooks": options["hooks"],
            "previous_response_id": options["previous_response_id"],
            "conversation_id": options["conversation_id"],
            "session": options["session"],
        }
        with runner_invocation():
            yield Runner, public_options
