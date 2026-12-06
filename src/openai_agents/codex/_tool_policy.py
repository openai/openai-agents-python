"""Bounded application callbacks that never own function invocation."""

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from contextvars import copy_context
from threading import BoundedSemaphore, Thread
from typing import Any, TypeVar, cast

from openai_agents.codex.errors import ToolError

_T = TypeVar("_T")
_R = TypeVar("_R")
_policy_tasks: set[asyncio.Task[tuple[bool, Any]]] = set()
# A cancelled task can outlive its caller. A synchronous worker can in turn
# outlive that task. Bound both lifetimes across all sessions and event loops.
_evaluations = BoundedSemaphore(32)
_sync_workers = BoundedSemaphore(32)


async def _check_guardrail(
    callback: Callable[[_T], object],
    value: _T,
    *,
    phase: str,
    deadline: float,
    tool_name: str,
    call_id: str,
) -> str | None:
    from openai_agents.classic.tool_guardrails import ToolGuardrailFunctionOutput

    try:
        decision = await _apply_policy(
            callback, value, deadline=deadline, tool_name=tool_name, call_id=call_id
        )
    finally:
        del value
    behavior = decision.behavior if isinstance(decision, ToolGuardrailFunctionOutput) else None
    if isinstance(behavior, dict):
        if behavior.get("type") == "allow":
            return None
        if behavior.get("type") == "reject_content":
            message = behavior.get("message")
            if isinstance(message, str):
                return message
            del message
    # Neither the decision nor its metadata should appear in an error's frame locals.
    del decision, behavior
    raise ToolError(
        f"Tool {phase} guardrail stopped the turn", tool_name=tool_name, call_id=call_id
    )


def _finished(task: asyncio.Task[tuple[bool, Any]]) -> None:
    _policy_tasks.discard(task)
    _evaluations.release()


async def _evaluate(callback: Callable[[_T], _R | Awaitable[_R]], value: _T) -> tuple[bool, Any]:
    try:
        if inspect.iscoroutinefunction(callback):
            result = callback(value)
        else:
            loop = asyncio.get_running_loop()
            future: asyncio.Future[tuple[bool, Any]] = loop.create_future()

            def deliver(outcome: tuple[bool, Any]) -> None:
                if not future.done():
                    future.set_result(outcome)
                elif inspect.iscoroutine(outcome[1]):
                    outcome[1].close()

            def invoke() -> None:
                try:
                    outcome: tuple[bool, Any] = (True, callback(value))
                except BaseException:
                    outcome = (False, None)
                finally:
                    _sync_workers.release()
                try:
                    loop.call_soon_threadsafe(deliver, outcome)
                except RuntimeError:
                    if inspect.iscoroutine(outcome[1]):
                        outcome[1].close()

            # A stalled synchronous policy must not hold up loop shutdown. Its
            # thread cannot be stopped and must never perform the protected effect.
            if not _sync_workers.acquire(blocking=False):
                return False, None
            try:
                Thread(target=copy_context().run, args=(invoke,), daemon=True).start()
            except BaseException:
                _sync_workers.release()
                raise
            try:
                ok, result = await future
            except asyncio.CancelledError:
                if future.done() and not future.cancelled():
                    outcome = future.result()
                    if inspect.iscoroutine(outcome[1]):
                        outcome[1].close()
                raise
            if not ok:
                return False, None
        if inspect.isawaitable(result):
            result = await result
        return True, result
    except (Exception, asyncio.CancelledError):
        # Policy errors may contain arguments or output. Do not retain their
        # exceptions as causes, contexts, or values in the public error.
        return False, None


def _start_policy(
    callback: Callable[[_T], object], value: _T
) -> asyncio.Task[tuple[bool, Any]] | None:
    if not _evaluations.acquire(blocking=False):
        return None
    evaluation = _evaluate(callback, value)
    # Exception monitors can capture frame locals, including completed task results.
    del value
    try:
        task = asyncio.create_task(evaluation)
    except BaseException:
        evaluation.close()
        _evaluations.release()
        raise
    finally:
        del evaluation
    _policy_tasks.add(task)
    task.add_done_callback(_finished)
    return task


async def _apply_policy(
    callback: Callable[[_T], _R | Awaitable[_R]],
    value: _T,
    *,
    deadline: float,
    tool_name: str,
    call_id: str,
) -> _R:
    loop = asyncio.get_running_loop()
    if loop.time() >= deadline:
        del value
        raise ToolError("Function tool policy expired", tool_name=tool_name, call_id=call_id)
    task = _start_policy(callback, value)
    del value
    if task is None:
        raise ToolError(
            "Function tool policy capacity exhausted", tool_name=tool_name, call_id=call_id
        )
    try:
        await asyncio.wait({task}, timeout=max(0, deadline - loop.time()))
        if task.done() and loop.time() < deadline:
            ok, result = task.result()
            if ok:
                return cast(_R, result)
    finally:
        # Do not wait for cancellation-resistant application code. This task
        # evaluates only a policy; a late result cannot invoke the function.
        task.cancel()
        del task
    raise ToolError("Function tool policy failed", tool_name=tool_name, call_id=call_id)
