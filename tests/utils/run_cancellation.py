from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any

import pytest
from openai.types.responses import ResponseOutputItem

from agents import Agent, RunHooks, Runner, RunResult, RunState, UserError, handoff
from agents.agent import ToolsToFinalOutputResult
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call


def assert_requires_live_state(state: RunState[Any, Any]) -> None:
    for save in (state.to_json, state.to_string):
        with pytest.raises(UserError, match="Keep the in-memory state"):
            save()


def control_deadline(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    # Drive only the selected deadline after the child reaches a known state.
    loop = asyncio.get_running_loop()
    call_later = loop.call_later
    timers: list[Callable[[], None]] = []

    def schedule(delay: float, callback: Any, *args: Any, **kwargs: Any) -> asyncio.TimerHandle:
        handle = call_later(delay, callback, *args, **kwargs)
        # Elapsed setup time and clock rounding can shift the 123-second timer.
        if 122 < delay < 124:

            def fire() -> None:
                if not handle.cancelled():
                    handle.cancel()
                    callback(*args)

            timers.append(fire)
        return handle

    monkeypatch.setattr(loop, "call_later", schedule)
    return lambda: timers.pop()()


def start_in_handoff(
    target: Agent[Any], run: Callable[[], Awaitable[RunResult]]
) -> asyncio.Task[RunResult]:
    # A first-turn handoff can resume before the coordinator delivers the selected stop.
    async def delegate(context: object) -> None:
        await run()

    transfer = handoff(target, on_handoff=delegate)
    parent = Agent(
        name="parent",
        model=ScriptedModel([[function_call(transfer.tool_name, {}, call_id="transfer")]]),
        handoffs=[transfer],
    )
    return asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))


async def cancel_and_release(
    task: asyncio.Task[RunResult], ready: asyncio.Event, release: asyncio.Event
) -> None:
    try:
        await asyncio.wait_for(ready.wait(), 3)
    finally:
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)


async def assert_still_waiting(task: asyncio.Task[Any]) -> None:
    """Let an independent run finish on the same loop while the provider holds its workspace."""
    other = Agent(name="other", model=ScriptedModel([[assistant_message("ok")]]))
    result = await asyncio.wait_for(Runner.run(other, "go"), 3)
    assert result.final_output == "ok"
    assert not task.done(), "The caller returned before the held resource was released."


def when_current_run_joins(monkeypatch: pytest.MonkeyPatch, release: Callable[[], None]) -> None:
    """Release a callback when its Runner starts waiting for owned work."""
    from agents.run_internal.run_cancellation import _Owner

    root = asyncio.current_task()
    join = _Owner.drain_children

    async def observe(owner: _Owner) -> None:
        if asyncio.current_task() is root:
            release()
        await join(owner)

    monkeypatch.setattr(_Owner, "drain_children", observe)


def when_sibling_failure_is_selected(
    monkeypatch: pytest.MonkeyPatch, release: Callable[[], None]
) -> None:
    from agents.run_internal.tool_execution import _FunctionToolBatchExecutor

    stop = _FunctionToolBatchExecutor._stop_pending_tools

    def select(batch: _FunctionToolBatchExecutor, *, sibling_failure: bool) -> Any:
        if sibling_failure:
            release()
        return stop(batch, sibling_failure=sibling_failure)

    monkeypatch.setattr(_FunctionToolBatchExecutor, "_stop_pending_tools", select)


def after_tool_category_failure(
    monkeypatch: pytest.MonkeyPatch, release: Callable[[], None]
) -> None:
    """Release a sibling as the planner propagates a category failure."""
    from agents.run_internal import tool_planning
    from agents.util._asyncio_tasks import gather_with_cancel

    async def observe(
        *args: Awaitable[Any],
        on_child_failure: Callable[[BaseException], None] | None = None,
        **kwargs: Any,
    ) -> Any:
        def notify(error: BaseException) -> None:
            if on_child_failure is not None:
                on_child_failure(error)
            release()

        return await gather_with_cancel(*args, on_child_failure=notify, **kwargs)

    monkeypatch.setattr(tool_planning, "gather_with_cancel", observe)


def after_tool_is_collected(
    monkeypatch: pytest.MonkeyPatch, name: str, release: Callable[[], None]
) -> None:
    """Order a response after the batch has seen a specific sibling finish."""
    from agents.run_internal import tool_execution

    collect = tool_execution._record_completed_function_tool_tasks

    def observe(**kwargs: Any) -> Any:
        failure = collect(**kwargs)
        for task in kwargs["completed_tasks"]:
            if kwargs["task_states"][task].tool_run.function_tool.name == name:
                release()
        return failure

    monkeypatch.setattr(tool_execution, "_record_completed_function_tool_tasks", observe)


class ConfirmationDesk:
    """Hold a nested lookup whose model can answer from cache on cancellation."""

    def __init__(self) -> None:
        self._ready, self._release = asyncio.Event(), asyncio.Event()

        async def cached(call: Any) -> list[ResponseOutputItem]:
            self._ready.set()
            with suppress(asyncio.CancelledError):
                await self._release.wait()
            return [assistant_message("confirmed")]

        self._desk: Agent[None] = Agent(
            name="desk",
            model=ScriptedModel([ModelStep.respond(cached), [assistant_message("confirmed")]]),
        )

    async def lookup(self) -> str:
        return (await Runner.run(self._desk, "Confirm")).final_output_as(str)

    @asynccontextmanager
    async def hold(
        self, attempt: Callable[[], Awaitable[RunResult]]
    ) -> AsyncIterator[asyncio.Task[RunResult]]:
        task = asyncio.create_task(_run_with_cancellation(attempt))
        try:
            await asyncio.wait_for(self._ready.wait(), 3)
            yield task
        finally:
            self._release.set()
            if not task.done():
                task.cancel()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

    async def interrupt(self, attempt: Callable[[], Awaitable[RunResult]]) -> None:
        async with self.hold(attempt) as task:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), 3)

    async def confirm_and_continue(self, ctx: Any, results: Any) -> ToolsToFinalOutputResult:
        await self.lookup()
        return ToolsToFinalOutputResult(is_final_output=False)


async def stop_after_server_accepts(agent: Agent[Any], state: RunState) -> None:
    """Stop before dispatch, when the server has accepted the new input."""
    confirmation = ConfirmationDesk()

    class Display(RunHooks[Any]):
        async def on_llm_end(self, *args: Any) -> None:
            await confirmation.lookup()

    await confirmation.interrupt(lambda: Runner.run(agent, state, hooks=Display()))
