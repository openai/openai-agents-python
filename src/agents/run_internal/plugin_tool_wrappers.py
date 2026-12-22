"""Bind granted callbacks to the inner decorated function of a dispatched tool."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, NoReturn

from anyio import CancelScope

from ..exceptions import (
    PluginConflictError,
    PluginError,
    _await_data_redacted_error_boundary,
    _detach_data_redacted_error_traceback,
    _raise_data_redacted_error,
)
from ..plugins import PluginContext, ToolInvocation, ToolNext, _ToolWrapper
from ..tool import FunctionTool, Tool
from ..util._asyncio_tasks import run_sync_tool
from .issued_calls import DispatchOrigin, dispatch_origin
from .plugin_scope import plugin_failure
from .plugins import (
    InstalledPlugin,
    PluginRun,
    _PublisherOwner,
    active_plugins,
    current_plugin_run,
    process_exit,
    report_event,
)
from .run_cancellation import _drain_cancelled_tasks, _require_tool_output

_Refuse = Callable[[str], PluginError]

if TYPE_CHECKING:
    from ..agent import Agent
    from ..run_context import RunContextWrapper
    from ..tool_context import ToolContext


@dataclass(frozen=True)
class _Layer:
    entry: InstalledPlugin
    ctx: PluginContext[Any]
    hook: str
    callback: _ToolWrapper[Any]

    def message(self, detail: str) -> str:
        return f"{self.entry.label} in {self.hook} on turn {self.ctx.turn}. {detail}"

    async def invoke(
        self,
        call: ToolInvocation,
        continuation: ToolNext,
        report: Callable[[_Layer, str], None],
        failure: _Refuse,
    ) -> tuple[object, bool]:
        """Return the raw result and whether the next layer was entered."""
        owner = asyncio.current_task()
        proceed: ToolNext | None = continuation
        used = False
        downstream: BaseException | None = None
        misuse = self.message("Await the continuation once in the wrapper's task.")

        refuse = failure

        async def call_next() -> object:
            nonlocal proceed, used, downstream
            if proceed is None or asyncio.current_task() is not owner:
                error = refuse(misuse)
                if owner is not None and downstream is None:
                    downstream = error
                raise error
            # Claim this attempt even if the first await times out.
            forward, proceed = proceed, None
            # Attribute a publisher's pending cancellation before entering the next one.
            await asyncio.sleep(0)
            used = True
            try:
                return await _await_data_redacted_error_boundary(forward)
            except BaseException as exc:
                downstream = exc
                raise

        try:
            result = await self.callback(self.ctx, call, call_next)
            skipped = not used and self.hook == "around_call"
            if downstream is None and not skipped:
                await asyncio.sleep(0)
        except BaseException as exc:
            if exc is downstream:
                raise
            control = process_exit(exc)
            cause = control if control is not None else downstream
        else:
            if downstream is not None:
                # A wrapper cannot turn a native failure into a cacheable success.
                raise downstream
            if skipped:
                raise failure(self.message("An around_call wrapper must await the continuation."))
            return result, used
        finally:
            # A saved continuation cannot dispatch or retain the completed body.
            proceed = owner = downstream = None
            refuse = PluginError

        if cause is not None:
            raise cause
        error = failure(self.message("The wrapper failed."))
        report(self, "failed")
        raise error


class _WrappedToolOwner(_PublisherOwner[object]):
    """Serve at most one body request while the supplier waits for its publishers."""

    def __init__(self, body: ToolNext, check: Callable[[], None]) -> None:
        super().__init__()
        # The native tool batch decides whether to accept a late receipt.
        self.role = "agent_tool"
        self._body = body
        self._check = check
        self._waiting: asyncio.Future[None] | None = None
        self._serving: asyncio.Future[None] | None = None
        self._value: object = None
        self._failure: BaseException | None = None

    @property
    def abandoned(self) -> bool:
        return self._waiting is not None and self._waiting.cancelled()

    async def request_body(self) -> object:
        self._waiting = asyncio.get_running_loop().create_future()
        self._wake_caller()
        try:
            await self._waiting
        except asyncio.CancelledError:
            # Keep publisher locks through supplier cleanup after admission.
            if self._serving is not None:
                with CancelScope(shield=True):
                    await _drain_cancelled_tasks(self._serving, preserve_error=True)
            raise
        self.check_result()
        return self._value

    async def wait_for_run(self, task: asyncio.Task[Any]) -> None:
        await super().wait_for_run(task)
        if self._waiting is None:
            return  # The publishers finished without requesting the body.

        # After serving the request, join the same publisher through formatting.
        self._caller_wait = asyncio.get_running_loop().create_future()
        if not self._waiting.cancelled():
            self._serving = asyncio.get_running_loop().create_future()
            try:
                self._value = await self._body()
            except BaseException as exc:
                _detach_data_redacted_error_traceback(exc)
                self._failure = exc
            finally:
                self._serving.set_result(None)
                self._serving = None
            if not self._waiting.done():
                self._waiting.set_result(None)
        if not task.done():
            await super().wait_for_run(task)

    def check_result(self) -> None:
        self._check()
        if self._failure is not None:
            raise self._failure

    def release_body(self) -> None:
        # A saved publisher context may outlive the call.
        del self._body, self._check
        self._value = self._failure = self._waiting = None


def _granted(run: PluginRun, entry: InstalledPlugin, tool: FunctionTool) -> bool:
    return any(grant.plugin is entry.plugin and grant.tool is tool for grant in run.tool_grants)


def _layers(
    run: PluginRun,
    active: Iterable[tuple[InstalledPlugin, PluginContext[Any]]],
    tool: FunctionTool,
) -> list[_Layer]:
    layers = []
    handler = None
    for entry, ctx in active:
        if not _granted(run, entry, tool):
            continue
        if entry.plugin.around_call is not None:
            layers.append(_Layer(entry, ctx, "around_call", entry.plugin.around_call))
        if entry.plugin.around_handler is not None:
            if handler is not None:
                raise plugin_failure(
                    f"{handler.entry.label} and {entry.label} can both replace the body of "
                    f"{tool.qualified_name}. Remove one of their RunConfig.plugin_tool_grants.",
                    PluginConflictError,
                )
            handler = _Layer(entry, ctx, "around_handler", entry.plugin.around_handler)
    if handler is not None:
        layers.append(handler)
    return layers


def validate_tool_wrappers(
    agent: Agent[Any], context: RunContextWrapper[Any], tools: list[Tool]
) -> None:
    run = current_plugin_run()
    if run is not None and run.tool_grants:
        active = tuple(active_plugins(agent, context))
        for tool in tools:
            if isinstance(tool, FunctionTool):
                _layers(run, active, tool)


def plan_tool_wrappers(
    agent: Agent[Any],
    context: ToolContext[Any],
    tool: FunctionTool,
    begin_settlement: Callable[[], None],
    stopped: Callable[[], bool],
) -> ToolWrappers | None:
    run = current_plugin_run()
    if run is None or not run.tool_grants or tool._handler_id is None:
        return None
    origin = dispatch_origin(context)
    assert origin is not None
    layers = _layers(run, active_plugins(agent, context), tool)
    if not layers:
        return None
    invocation_id = context.invocation_id if run.observers else None
    # The supplier can rewrite arguments before calling the decorated function.
    describe = partial(
        ToolInvocation, tool.name, context.tool_namespace, context.tool_call_id, selected=tool
    )
    return ToolWrappers(
        run, tool, describe, layers, begin_settlement, stopped, invocation_id, origin
    )


@dataclass(repr=False)
class ToolWrappers:
    run: PluginRun
    tool: FunctionTool
    describe: Callable[[str], ToolInvocation]
    layers: list[_Layer]
    begin_settlement: Callable[[], None]
    stopped: Callable[[], bool]
    invocation_id: str | None
    origin: DispatchOrigin

    def refuse_alias(self) -> NoReturn:
        _raise_data_redacted_error(
            self.origin.fail(
                self.layers[0].message(
                    "The supplier forwarded a different binding of this decorated function. "
                    "This grant needs the selected tool's original invoker. "
                    "For a private lookup, use a separately decorated helper."
                )
            )
        )

    def report(self, layer: _Layer, action: str) -> None:
        # Cleanup can finish after a cancelled run leaves its plugin scope.
        report_event(
            layer.entry,
            layer.ctx,
            layer.hook,
            action,
            observers=self.run.observers,
            invocation_id=self.invocation_id,
        )

    def require_access(self) -> None:
        for layer in self.layers:
            if not _granted(self.run, layer.entry, self.tool):
                _raise_data_redacted_error(
                    self.origin.fail(layer.message("The app revoked this tool grant."))
                )

    async def invoke(self, arguments: str, body: Callable[[], Any], *, sync: bool) -> object:
        call = self.describe(arguments)
        caller = self.origin.live_invocation().caller
        action = "body_not_started"
        entered: list[_Layer] = []

        def report_outcome() -> None:
            while entered:
                self.report(entered.pop(), action)

        def start_body() -> Any:
            nonlocal action
            # For a sync tool this check runs in the worker, after it leaves the queue.
            check_dispatch()
            action = "body_started"
            return body()

        def refuse(message: str) -> PluginError:
            if owner.cancelled or self.stopped():
                raise asyncio.CancelledError
            self.origin.check_dispatch()
            return self.origin.fail(message)

        def check_dispatch() -> None:
            settling = action in ("body_returned", "body_replaced")
            try:
                self.origin.check_dispatch(settling_tool=settling)
            except PluginError as error:
                _raise_data_redacted_error(error)
            if not settling and (self.stopped() or owner.cancelled):
                raise asyncio.CancelledError
            if owner.abandoned:
                message = self.layers[-1].message(
                    "The wait for the tool was cancelled. "
                    "A deadline in this or an enclosing wrapper may have expired. "
                    "Before retrying, check whether the service accepted the request."
                )
                _raise_data_redacted_error(refuse(message))
            self.require_access()

        def settle(outcome: str) -> None:
            nonlocal action
            action = outcome
            # Preserve the receipt across any later wait, including formatting a cache hit.
            _require_tool_output()
            self.begin_settlement()
            report_outcome()
            check_dispatch()

        async def serve_body() -> object:
            result = await run_sync_tool(start_body) if sync else await start_body()
            settle("body_returned")
            return result

        async def dispatch(index: int) -> object:
            check_dispatch()
            if index and not caller.is_current:
                raise refuse(
                    self.layers[index - 1].message(
                        "Keep the continuation in its wrapper. "
                        "An independent run needs its own grant."
                    )
                )
            if index == len(self.layers):
                return await owner.request_body()
            layer = self.layers[index]
            entered.append(layer)
            try:
                result, continued = await layer.invoke(
                    call, partial(dispatch, index + 1), self.report, refuse
                )
            finally:
                # Check before giving the next publisher a value or exception.
                check_dispatch()
            if not continued:
                settle("body_replaced")
            return result

        owner = _WrappedToolOwner(serve_body, check_dispatch)
        try:
            return await _await_data_redacted_error_boundary(
                lambda: owner.collect(
                    partial(dispatch, 0),
                    lambda: refuse(self.layers[0].message("The wrapper failed.")),
                )
            )
        except BaseException as exc:
            failure = exc
        finally:
            owner.release_body()

        # Observers should never run inside the handler for a raw body exception.
        report_outcome()
        raise failure
