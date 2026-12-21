from __future__ import annotations

import asyncio
import weakref
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, TypeVar

from ..agent import Agent
from ..exceptions import InputGuardrailTripwireTriggered, OutputGuardrailTripwireTriggered
from ..guardrail import (
    InputGuardrail,
    InputGuardrailResult,
    OutputGuardrail,
    OutputGuardrailResult,
)
from ..items import TResponseInputItem
from ..result import RunResultStreaming
from ..run_context import RunContextWrapper, TContext
from ..tracing import Span, SpanError, guardrail_span
from ..util import _error_tracing
from .run_cancellation import (
    _cancel_and_drain_turn_tasks,
    _close_tool_results,
    _create_callback_task,
    _current_owner,
    _raise_if_stopped,
    _start_if_active,
    _stop_task,
)
from .run_steps import QueueCompleteSentinel

__all__ = [
    "run_single_input_guardrail",
    "run_single_output_guardrail",
    "run_input_guardrails_with_queue",
    "run_input_guardrails",
    "run_output_guardrails",
    "input_guardrail_tripwire_triggered_for_stream",
]


@dataclass
class _InputGuardrailToolGate:
    stream: weakref.ReferenceType[RunResultStreaming] | None = None
    plugin_waiters: set[asyncio.Future[None]] = field(default_factory=set)
    should_cancel: Callable[[], bool] | None = None
    plugin_rejection: InputGuardrailResult | None = None
    rejection: InputGuardrailResult | None = None
    failure: Exception | asyncio.CancelledError | None = None
    task: asyncio.Task[Any] | None = None
    awaited_parent: _InputGuardrailToolGate | None = None
    enclosing: _InputGuardrailToolGate | None = None
    cancel_tools: set[Callable[[], None]] = field(default_factory=set)


_input_guardrail_tool_gate: ContextVar[_InputGuardrailToolGate | None] = ContextVar(
    "input_guardrail_tool_gate", default=None
)
_agent_tool_parent: ContextVar[_InputGuardrailToolGate | None] = ContextVar(
    "agent_tool_parent", default=None
)


def track_input_guardrail_task(task: asyncio.Task[Any]) -> None:
    gate = _input_guardrail_tool_gate.get()
    if gate is not None:
        gate.task = task


@asynccontextmanager
async def agent_tool_input_guardrails() -> AsyncIterator[None]:
    """Pass the calling run's guardrail gate to the agent used as a tool."""
    token = _agent_tool_parent.set(_input_guardrail_tool_gate.get())
    try:
        yield
    finally:
        _agent_tool_parent.reset(token)


async def wait_for_parent_input_guardrails() -> None:
    gate = _input_guardrail_tool_gate.get()
    parent = gate.awaited_parent if gate is not None else None
    if parent is not None and parent.task is not None:
        # The parent owns cancellation of its check, even when the child stops first.
        await asyncio.shield(parent.task)
        if parent.rejection is not None:
            raise InputGuardrailTripwireTriggered(parent.rejection)


@contextmanager
def input_guardrail_tool_gate_scope(
    should_cancel: Callable[[], bool] | None = None,
    *,
    checking: bool = False,
    stream: RunResultStreaming | None = None,
) -> Iterator[None]:
    """Own the current verdict and tool cancellations without losing an enclosing veto."""
    gate = _InputGuardrailToolGate(
        stream=weakref.ref(stream) if stream is not None else None,
        should_cancel=should_cancel,
        awaited_parent=_agent_tool_parent.get(),
    )
    current = _input_guardrail_tool_gate.get()
    if checking:
        # A validator skips its own verdict but remains subject to enclosing runs.
        gate.enclosing = current.enclosing if current is not None else None
    elif (owner := _current_owner()) is not None and owner.follows_parent_verdict:
        # Only an agent tool waits for its parent. Other owned callbacks observe a live veto.
        gate.enclosing = current
    parent_token = _agent_tool_parent.set(None)
    token = _input_guardrail_tool_gate.set(gate)
    try:
        yield
    finally:
        _input_guardrail_tool_gate.reset(token)
        _agent_tool_parent.reset(parent_token)


def _reject_input_guardrail_tools(result: InputGuardrailResult) -> None:
    gate = _input_guardrail_tool_gate.get()
    if gate is not None and gate.rejection is None:
        if gate.should_cancel is not None and not gate.should_cancel():
            return
        gate.rejection = result
        _close_tool_results()
        for cancel in tuple(gate.cancel_tools):
            cancel()


def input_guardrail_rejection(*, enclosing_only: bool = False) -> InputGuardrailResult | None:
    gate = _input_guardrail_tool_gate.get()
    if enclosing_only and gate is not None:
        gate = gate.enclosing
    while gate is not None and gate.rejection is None:
        gate = gate.enclosing
    return gate.rejection if gate is not None else None


def raise_if_input_guardrail_rejected(*, enclosing_only: bool = False) -> None:
    if (rejection := input_guardrail_rejection(enclosing_only=enclosing_only)) is not None:
        raise InputGuardrailTripwireTriggered(rejection)


async def wait_for_plugin_work(work: asyncio.Future[Any], timeout: float | None = None) -> None:
    """Wait for completion without forwarding a parent cancellation to the children.

    Like asyncio.wait, leave the outcome to the caller. Keep the actual waiter visible
    to suspended plugins so they see a stop before the caller starts draining tasks.
    """
    gate = _input_guardrail_tool_gate.get()
    if gate is None:
        await asyncio.wait((work,), timeout=timeout)
        return
    loop = asyncio.get_running_loop()
    waiter = loop.create_future()
    gate.plugin_waiters.add(waiter)

    def completed(_: asyncio.Future[Any]) -> None:
        if not waiter.done():
            waiter.set_result(None)

    timer = loop.call_later(timeout, completed, work) if timeout is not None else None
    work.add_done_callback(completed)
    try:
        await waiter
    finally:
        if timer is not None:
            timer.cancel()
        work.remove_done_callback(completed)
        if not waiter.cancelled():
            gate.plugin_waiters.discard(waiter)


def input_guardrail_failure() -> Exception | asyncio.CancelledError | None:
    gate = _input_guardrail_tool_gate.get()
    while gate is not None and gate.failure is None:
        gate = gate.enclosing
    return gate.failure if gate is not None else None


def raise_if_plugin_stopped(*, in_worker: bool = False) -> None:
    """Check the run's decision before a suspended plugin can start more work."""
    raise_if_input_guardrail_rejected()
    # run_sync_tool checks the captured cancellation source in the worker.
    # Looking up the current asyncio task there would require a running loop.
    if not in_worker:
        _raise_if_stopped()
    # Ordinary streams can stop before cancellation reaches the tool batch.
    gate = _input_guardrail_tool_gate.get()
    if (error := input_guardrail_failure()) is not None:
        raise error
    while gate is not None:
        if gate.plugin_rejection is not None and (
            gate.should_cancel is None or gate.should_cancel()
        ):
            raise InputGuardrailTripwireTriggered(gate.plugin_rejection)
        if any(waiter.cancelled() for waiter in tuple(gate.plugin_waiters)):
            raise asyncio.CancelledError
        if gate.stream is not None:
            stream = gate.stream()
            if stream is None or stream._cancel_mode == "immediate":
                raise asyncio.CancelledError
        gate = gate.enclosing


@contextmanager
def cancel_tools_on_input_guardrail_rejection(cancel: Callable[[], None]) -> Iterator[None]:
    gate = _input_guardrail_tool_gate.get()
    raise_if_input_guardrail_rejected()
    if gate is not None:
        gate.cancel_tools.add(cancel)
    try:
        yield
    finally:
        if gate is not None:
            gate.cancel_tools.discard(cancel)


def _block_stream_text() -> None:
    """Stop buffered delivery before the collector starts draining sibling checks."""
    gate = _input_guardrail_tool_gate.get()
    if gate is not None and gate.stream is not None and (stream := gate.stream()) is not None:
        stream._text_guardrail_blocked = True


async def run_single_input_guardrail(
    agent: Agent[Any],
    guardrail: InputGuardrail[TContext],
    input: str | list[TResponseInputItem],
    context: RunContextWrapper[TContext],
) -> InputGuardrailResult:
    try:
        with (
            input_guardrail_tool_gate_scope(checking=True),
            guardrail_span(guardrail.get_name()) as span_guardrail,
        ):
            result = await guardrail.run(agent, input, context)
            span_guardrail.span_data.triggered = result.output.tripwire_triggered
        # A waiting plugin can resume before as_completed delivers the verdict.
        # Block admission now, leaving result collection and cancellation to the runner.
        gate = _input_guardrail_tool_gate.get()
        if result.output.tripwire_triggered and gate is not None and gate.plugin_rejection is None:
            gate.plugin_rejection = result
            _block_stream_text()
        return result
    except (Exception, asyncio.CancelledError) as error:
        # A cancelled dependency cannot admit new work. Publish the failure before
        # cleanup, without letting cancellation of siblings replace a prior verdict.
        gate = _input_guardrail_tool_gate.get()
        if gate is not None and gate.failure is None and gate.rejection is None:
            gate.failure = error
            _block_stream_text()
        raise


async def run_single_output_guardrail(
    guardrail: OutputGuardrail[TContext],
    agent: Agent[Any],
    agent_output: Any,
    context: RunContextWrapper[TContext],
) -> OutputGuardrailResult:
    with guardrail_span(guardrail.get_name()) as span_guardrail:
        try:
            result = await guardrail.run(agent=agent, agent_output=agent_output, context=context)
        except (Exception, asyncio.CancelledError):
            _block_stream_text()
            raise
        if result.output.tripwire_triggered:
            _block_stream_text()
        span_guardrail.span_data.triggered = result.output.tripwire_triggered
        return result


TGuardrailResult = TypeVar("TGuardrailResult", InputGuardrailResult, OutputGuardrailResult)


def _unreported_guardrail_results(
    tasks: list[asyncio.Task[TGuardrailResult]], recorded: list[TGuardrailResult]
) -> list[TGuardrailResult]:
    """Collect successful siblings that as_completed has not yielded yet."""
    recorded_ids = {id(result) for result in recorded}
    missing: list[TGuardrailResult] = []
    for task in tasks:
        if task.done() and not task.cancelled() and task.exception() is None:
            result = task.result()
            if id(result) not in recorded_ids:
                missing.append(result)
    return missing


def _input_guardrail_tasks(
    agent: Agent[Any],
    guardrails: list[InputGuardrail[TContext]],
    input: str | list[TResponseInputItem],
    context: RunContextWrapper[TContext],
) -> list[asyncio.Task[InputGuardrailResult]]:
    return [
        _create_callback_task(
            _start_if_active(run_single_input_guardrail, agent, guardrail, input, context)
        )
        for guardrail in guardrails
    ]


async def run_input_guardrails_with_queue(
    agent: Agent[Any],
    guardrails: list[InputGuardrail[TContext]],
    input: str | list[TResponseInputItem],
    context: RunContextWrapper[TContext],
    streamed_result: RunResultStreaming,
    parent_span: Span[Any] | None,
    *,
    completes_initial_input: bool = False,
) -> None:
    """Run guardrails concurrently and stream results into the queue."""
    queue = streamed_result._input_guardrail_queue

    guardrail_tasks = _input_guardrail_tasks(agent, guardrails, input, context)

    def record_completed_siblings() -> None:
        streamed_result.input_guardrail_results = (
            streamed_result.input_guardrail_results
            + _unreported_guardrail_results(
                guardrail_tasks, streamed_result.input_guardrail_results
            )
        )

    try:
        for done in asyncio.as_completed(guardrail_tasks):
            try:
                result = await done
            except Exception:
                # Report completed siblings without queuing a tripwire that could mask the error.
                record_completed_siblings()
                raise
            # Publish into the runner-owned accumulator as each guardrail completes, so no exit
            # path can omit results that already finished. This mirrors how the non-streamed
            # `run_input_guardrails` records into its caller-owned sink.
            streamed_result.input_guardrail_results = streamed_result.input_guardrail_results + [
                result
            ]
            if result.output.tripwire_triggered:
                record_completed_siblings()
                streamed_result._triggered_input_guardrail_result = result
                _reject_input_guardrail_tools(result)
                queue.put_nowait(result)
                await _cancel_and_drain_turn_tasks(*guardrail_tasks)
                span_error = SpanError(
                    message="Guardrail tripwire triggered",
                    data={
                        "guardrail": result.guardrail.get_name(),
                        "type": "input_guardrail",
                    },
                )
                if parent_span is not None:
                    _error_tracing.attach_error_to_span(parent_span, span_error)
                else:
                    # Early first-turn streamed guardrails can run before the agent span exists.
                    _error_tracing.attach_error_to_current_span(span_error)
                break
            queue.put_nowait(result)
        else:
            # A tripwire breaks the loop without raising in this task.
            if completes_initial_input:
                streamed_result._initial_input_guardrails_pending = False
    except BaseException as error:
        await _cancel_and_drain_turn_tasks(*guardrail_tasks)
        if (
            isinstance(error, Exception)
            and asyncio.current_task() is not streamed_result._input_guardrails_task
        ):
            streamed_result._record_run_loop_failure(error, "input_guardrail")
        if (
            isinstance(error, Exception)
            and asyncio.current_task() is streamed_result._input_guardrails_task
            and not streamed_result.is_complete
            and not streamed_result._tool_error_selected
        ):
            if streamed_result.run_loop_task and not streamed_result.run_loop_task.done():
                streamed_result._request_stop(streamed_result.run_loop_task)
            streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
        raise


async def run_input_guardrails(
    agent: Agent[Any],
    guardrails: list[InputGuardrail[TContext]],
    input: str | list[TResponseInputItem],
    context: RunContextWrapper[TContext],
    results_sink: list[InputGuardrailResult] | None = None,
) -> list[InputGuardrailResult]:
    """Run input guardrails concurrently and raise on tripwires.

    Results are recorded into ``results_sink`` as each guardrail completes, including the
    tripping result, so callers can report them even when this function raises. The streamed
    path publishes the same results through `RunResultStreaming.input_guardrail_results`.
    """
    if not guardrails:
        return []

    guardrail_tasks = _input_guardrail_tasks(agent, guardrails, input, context)

    guardrail_results: list[InputGuardrailResult] = []

    def record(result: InputGuardrailResult) -> None:
        guardrail_results.append(result)
        if results_sink is not None:
            results_sink.append(result)

    try:
        for done in asyncio.as_completed(guardrail_tasks):
            try:
                result = await done
            except Exception:
                for sibling in _unreported_guardrail_results(guardrail_tasks, guardrail_results):
                    record(sibling)
                raise
            if result.output.tripwire_triggered:
                record(result)
                _reject_input_guardrail_tools(result)
                for sibling in _unreported_guardrail_results(guardrail_tasks, guardrail_results):
                    record(sibling)
                await _cancel_and_drain_turn_tasks(*guardrail_tasks)
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Guardrail tripwire triggered",
                        data={"guardrail": result.guardrail.get_name()},
                    )
                )
                raise InputGuardrailTripwireTriggered(result)
            record(result)
    except BaseException:
        # On any error (including a guardrail raising or the caller being cancelled),
        # cancel and await siblings so they don't leak past this function's return.
        await _cancel_and_drain_turn_tasks(*guardrail_tasks)
        raise

    return guardrail_results


async def run_output_guardrails(
    guardrails: list[OutputGuardrail[TContext]],
    agent: Agent[TContext],
    agent_output: Any,
    context: RunContextWrapper[TContext],
    results_sink: list[OutputGuardrailResult] | None = None,
    *,
    unreported_results: list[OutputGuardrailResult] | None = None,
) -> list[OutputGuardrailResult]:
    """Run output guardrails in parallel and raise on tripwires.

    Results are recorded into ``results_sink`` as each guardrail completes, including the
    tripping result, so callers can report them even when this function raises. This mirrors
    `run_input_guardrails`.
    """
    if not guardrails:
        return []

    guardrail_tasks = [
        _create_callback_task(
            _start_if_active(run_single_output_guardrail, guardrail, agent, agent_output, context)
        )
        for guardrail in guardrails
    ]

    guardrail_results: list[OutputGuardrailResult] = []

    def record(result: OutputGuardrailResult) -> None:
        guardrail_results.append(result)
        if results_sink is not None:
            results_sink.append(result)

    try:
        for done in asyncio.as_completed(guardrail_tasks):
            result = await done
            if result.output.tripwire_triggered:
                record(result)
                for sibling in _unreported_guardrail_results(guardrail_tasks, guardrail_results):
                    record(sibling)
                await _cancel_and_drain_turn_tasks(*guardrail_tasks)
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Guardrail tripwire triggered",
                        data={"guardrail": result.guardrail.get_name()},
                    )
                )
                raise OutputGuardrailTripwireTriggered(result)
            record(result)
    except BaseException:
        try:
            await _cancel_and_drain_turn_tasks(*guardrail_tasks)
        finally:
            # A guardrail can return a blocking verdict while handling cancellation.
            # Keep unreported verdicts private even if the drain re-raises cancellation.
            if unreported_results is not None:
                unreported_results.extend(
                    _unreported_guardrail_results(guardrail_tasks, guardrail_results)
                )
        raise

    return guardrail_results


async def input_guardrail_tripwire_triggered_for_stream(
    streamed_result: RunResultStreaming,
    *,
    ignore_cancelled: bool = False,
) -> bool:
    """Wait for input verdicts, optionally tolerating child cancellation during final cleanup."""
    task = streamed_result._input_guardrails_task
    if task is None:
        return False

    if not task.done():
        # A cancelled child must not abort the caller's remaining run cleanup.
        try:
            await asyncio.wait((task,))
        except asyncio.CancelledError:
            _stop_task(task)
            raise
        if not ignore_cancelled or not task.cancelled():
            task.result()

    return any(
        guardrail_result.output.tripwire_triggered
        for guardrail_result in streamed_result.input_guardrail_results
    )
