"""Collect requests for one app decision on the selected local function."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Container
from functools import partial
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from .._plugin_state import Reviewer
from .._tool_identity import get_tool_call_namespace
from ..plugins import PluginContext, PluginDecision, PluginToolCall
from .plugin_scope import plugin_failure
from .plugins import (
    InstalledPlugin,
    active_plugins,
    check_plugin_dispatch,
    current_plugin_run,
    invoke_hook,
    report_event,
)

if TYPE_CHECKING:
    from ..agent import Agent
    from ..items import ToolApprovalItem
    from ..run_context import RunContextWrapper
    from ..tool import FunctionTool
    from ..tool_context import ToolContext
    from .run_steps import ToolRunFunction


_P = ParamSpec("_P")
_T = TypeVar("_T")


def has_tool_check(agent: Agent[Any], wrapper: RunContextWrapper[Any]) -> bool:
    return any(
        entry.plugin.check_tool is not None
        for entry, _ in active_plugins(agent, wrapper, hook="check_tool")
    )


def _tool_reporters(
    agent: Agent[Any], wrapper: RunContextWrapper[Any]
) -> tuple[partial[None], ...]:
    # A supplier can finish after the run scope closes. Keep this attempt's listeners.
    if (run := current_plugin_run()) is None or not run.observers:
        return ()
    return tuple(
        partial(report_event, entry, ctx, "check_tool", observers=run.observers)
        for entry, ctx in active_plugins(agent, wrapper, hook="check_tool")
        if entry.plugin.check_tool is not None
    )


def report_tool_refusal(agent: Agent[Any], wrapper: RunContextWrapper[Any]) -> None:
    for report in _tool_reporters(agent, wrapper):
        report("withheld")


class _ToolAttempt:
    def __init__(self, agent: Agent[Any], wrapper: RunContextWrapper[Any]) -> None:
        self._reporters = _tool_reporters(agent, wrapper)
        self._dispatched = False
        self._invocation_id: str | None = None
        self._task: asyncio.Task[Any] | None = None

    def _report(self) -> None:
        reporters, self._reporters = self._reporters, ()
        action = "dispatched" if self._dispatched else "withheld"
        for report in reporters:
            report(action, invocation_id=self._invocation_id)

    async def observe(
        self, attempt: Callable[_P, Awaitable[_T]], *args: _P.args, **kwargs: _P.kwargs
    ) -> _T:
        self._task = asyncio.current_task()
        try:
            result = await attempt(*args, **kwargs)
        except BaseException as error:
            failure = error
        else:
            self._report()
            return result
        # Notify the app outside the exception handler so it doesn't receive the failure.
        self._report()
        raise failure


class CheckedDispatch(_ToolAttempt):
    """Observe entry into the selected invoker, including when it later raises."""

    def __init__(
        self,
        agent: Agent[Any],
        wrapper: RunContextWrapper[Any],
        run: ToolRunFunction,
        teardown: Container[asyncio.Task[Any] | None],
    ) -> None:
        super().__init__(agent, wrapper)
        self._tool = run.function_tool
        self._invoker = self._tool.on_invoke_tool
        self._call = run.tool_call
        self._identity = self._call.call_id, self._call.name, get_tool_call_namespace(self._call)
        self._arguments = self._call.arguments
        self._review = wrapper._pending_tool_review(self._call.call_id)
        self._teardown = teardown

    def record_invocation(self, context: ToolContext[Any]) -> None:
        if self._reporters:
            self._invocation_id = context.invocation_id

    def begin(self, arguments: str) -> None:
        if self._task in self._teardown:
            raise asyncio.CancelledError
        check_plugin_dispatch()
        if self._review is not None:
            self._review.validate_call(self._call, plugin_failure)
            self._review.validate_definition(self._tool)
        if (
            self._tool.on_invoke_tool is not self._invoker
            or self._identity
            != (self._call.call_id, self._call.name, get_tool_call_namespace(self._call))
            or self._arguments != arguments
            or self._arguments != self._call.arguments
        ):
            raise plugin_failure("The checked tool invocation changed. Request a new tool call.")
        self._dispatched = True


async def check_local_tool(
    wrapper: RunContextWrapper[Any],
    item: ToolApprovalItem,
    tool: FunctionTool,
    call_id: str,
    *,
    stopped: Callable[[], bool] | None = None,
) -> bool:
    """Bind each review when requested. Return whether it supplements an approved call.

    A buyer who already satisfied the supplier's policy still owes the new app
    decision. They shouldn't have to repeat the supplier's verification.
    """
    hook = "check_tool"
    approved: bool | None = None

    def receive(entry: InstalledPlugin, ctx: PluginContext[Any], decision: object) -> None:
        nonlocal approved
        if stopped is not None and stopped():
            raise asyncio.CancelledError
        if decision is PluginDecision.REVIEW:
            if approved is None:
                approved = wrapper._function_approval_status(tool, call_id, item) is True
            reviewer = Reviewer(publisher=entry.plugin.name, required=entry.policy_id)
            wrapper._bind_tool_review(item, (reviewer,), tool)
            report_event(entry, ctx, hook, "requested")

    for entry, ctx in active_plugins(item.agent, wrapper, hook=hook):
        check = entry.plugin.check_tool
        if check is None:
            continue
        if stopped is not None and stopped():
            raise asyncio.CancelledError
        await invoke_hook(
            entry,
            ctx,
            hook,
            check,
            PluginToolCall(tool.name, item.tool_namespace, call_id, selected=tool),
            accept=partial(receive, entry, ctx),
        )
        if stopped is not None and stopped():
            raise asyncio.CancelledError

    return approved is True


async def review_pending_function(
    wrapper: RunContextWrapper[Any],
    run: ToolRunFunction,
    item: ToolApprovalItem,
    existing: ToolApprovalItem | None,
) -> ToolApprovalItem:
    """A call still awaiting native approval won't go through the executor this time."""
    call_id = run.tool_call.call_id
    if has_tool_check(item.agent, wrapper):
        await _ToolAttempt(item.agent, wrapper).observe(
            check_local_tool, wrapper, item, run.function_tool, call_id
        )
    if wrapper._pending_tool_review(call_id):
        wrapper._bind_tool_review(item, (), run.function_tool)
        if existing is not None and item._plugin_review != existing._plugin_review:
            return item
    return existing if existing is not None else item
