from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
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
from ..util._asyncio_tasks import _cancel_and_drain, _cancel_run_task, _run_tasks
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
    should_cancel: Callable[[], bool] | None = None
    rejection: InputGuardrailResult | None = None
    blocked: bool = False
    refusal: Exception | None = None
    task: asyncio.Task[Any] | None = None
    parent: _InputGuardrailToolGate | None = None
    cancel_tools: set[Callable[[], None]] = field(default_factory=set)

    def raise_refusal(self, results: list[InputGuardrailResult]) -> None:
        if self.refusal is None:
            return
        if isinstance(self.refusal, InputGuardrailTripwireTriggered):
            result = self.refusal.guardrail_result
            if not any(item is result for item in results):
                results.append(result)
        raise self.refusal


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
    parent = gate.parent if gate is not None else None
    if parent is not None and parent.task is not None:
        # The parent owns cancellation of its check, even when the child stops first.
        await asyncio.shield(parent.task)
        if parent.rejection is not None:
            raise InputGuardrailTripwireTriggered(parent.rejection)


@contextmanager
def input_guardrail_tool_gate_scope(
    should_cancel: Callable[[], bool] | None = None,
) -> Iterator[None]:
    """Keep rejection and tool cancellation local to one Runner invocation."""
    # Only the delegated run waits. Its input guardrails can run their own validator agents.
    gate = _InputGuardrailToolGate(should_cancel=should_cancel, parent=_agent_tool_parent.get())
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
        for cancel in tuple(gate.cancel_tools):
            cancel()


def raise_if_input_guardrail_rejected() -> None:
    gate = _input_guardrail_tool_gate.get()
    if gate is not None and gate.rejection is not None:
        raise InputGuardrailTripwireTriggered(gate.rejection)


async def _settle_parallel_input_guardrails(results: list[InputGuardrailResult]) -> None:
    """Preserve a completed input refusal even if the provider failed or was cancelled."""
    gate = _input_guardrail_tool_gate.get()
    if _run_tasks.get() is None or gate is None or gate.task is None:
        return
    # After gather finishes, a pending check means its sibling failed or was
    # cancelled. Settle that check before deciding whether to retry the input.
    if not gate.task.done():
        await _cancel_and_drain(gate.task)
    gate.raise_refusal(results)


async def _check_run_active() -> None:
    """Stop owned work on shutdown or a parallel check that already ruled it out."""
    owner = _run_tasks.get()
    if owner is None:
        return
    if owner.stopping.is_set():
        raise asyncio.CancelledError
    raise_if_input_guardrail_rejected()
    gate = _input_guardrail_tool_gate.get()
    if gate is None or gate.task is None:
        return

    task = gate.task
    if gate.blocked and not task.done():
        # Block dispatch while the failed check drains its siblings. Let the
        # parent receive the original error before the model task stops.
        await asyncio.wait((task,))
        raise_if_input_guardrail_rejected()
    if task.done() and (task.cancelled() or task.exception() is not None):
        raise asyncio.CancelledError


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


async def run_single_input_guardrail(
    agent: Agent[Any],
    guardrail: InputGuardrail[TContext],
    input: str | list[TResponseInputItem],
    context: RunContextWrapper[TContext],
) -> InputGuardrailResult:
    gate = _input_guardrail_tool_gate.get()
    owner = _run_tasks.get()
    passed = False
    try:
        # A validator called as a tool must not wait for its own verdict.
        with (
            input_guardrail_tool_gate_scope(),
            guardrail_span(guardrail.get_name()) as span_guardrail,
        ):
            result = await guardrail.run(agent, input, context)
            span_guardrail.span_data.triggered = result.output.tripwire_triggered
            passed = not result.output.tripwire_triggered
            if not passed and gate is not None and owner is not None and gate.refusal is None:
                gate.refusal = InputGuardrailTripwireTriggered(result)
            return result
    except Exception as error:
        # A cancelled validator can raise during cleanup without judging the input.
        if (
            gate is not None
            and owner is not None
            and gate.refusal is None
            and asyncio.current_task() not in owner.cancelled
        ):
            gate.refusal = error
        raise
    finally:
        # Publish the decision before the collector wakes to drain the other checks.
        if not passed and gate is not None:
            gate.blocked = True


async def run_single_output_guardrail(
    guardrail: OutputGuardrail[TContext],
    agent: Agent[Any],
    agent_output: Any,
    context: RunContextWrapper[TContext],
) -> OutputGuardrailResult:
    with guardrail_span(guardrail.get_name()) as span_guardrail:
        result = await guardrail.run(agent=agent, agent_output=agent_output, context=context)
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


def _stop_rejected_stream(result: RunResultStreaming) -> None:
    if result.is_complete or result._tool_error_selected:
        return
    # An owned stream writes the user input before opening the provider. Let that
    # write finish. The input gate will prevent the subsequent model request.
    saving_input = (
        _run_tasks.get() is not None
        and bool(result._original_input_for_persistence)
        and not result._stream_input_persisted
    )
    if not saving_input and result.run_loop_task and not result.run_loop_task.done():
        _cancel_run_task(result.run_loop_task)
    result._event_queue.put_nowait(QueueCompleteSentinel())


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
    owner = _run_tasks.get()

    guardrail_tasks = [
        asyncio.create_task(run_single_input_guardrail(agent, guardrail, input, context))
        for guardrail in guardrails
    ]
    try:
        for done in asyncio.as_completed(guardrail_tasks):
            result = await done
            # Publish into the runner-owned accumulator as each guardrail completes, so no exit
            # path can omit results that already finished. This mirrors how the non-streamed
            # `run_input_guardrails` records into its caller-owned sink.
            streamed_result.input_guardrail_results = streamed_result.input_guardrail_results + [
                result
            ]
            if result.output.tripwire_triggered:
                streamed_result.input_guardrail_results = (
                    streamed_result.input_guardrail_results
                    + _unreported_guardrail_results(
                        guardrail_tasks, streamed_result.input_guardrail_results
                    )
                )
                streamed_result._triggered_input_guardrail_result = result
                _reject_input_guardrail_tools(result)
                queue.put_nowait(result)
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
                if (
                    owner is not None
                    and asyncio.current_task() is streamed_result._input_guardrails_task
                    and not streamed_result._tool_error_selected
                ):
                    # Use the same stop path as a failing parallel check. The settled
                    # verdict must also take precedence over a retryable stream error.
                    raise InputGuardrailTripwireTriggered(result)
                await _cancel_and_drain(*guardrail_tasks)
                break
            queue.put_nowait(result)
        else:
            # Only a full pass completes the initial input.
            if completes_initial_input:
                streamed_result._initial_input_guardrails_pending = False
    except BaseException as error:
        parallel = asyncio.current_task() is streamed_result._input_guardrails_task
        if (
            owner is not None
            and parallel
            and isinstance(error, (Exception, asyncio.CancelledError))
        ):
            _stop_rejected_stream(streamed_result)
            # The producer can already be awaiting this verdict and echo its
            # cancellation back here. Drain the siblings, then keep the original
            # failure. The stream reader handles its own cancellation separately.
            with suppress(asyncio.CancelledError):
                await _cancel_and_drain(*guardrail_tasks)
            # as_completed can report a cancelled dependency before a sibling's
            # refusal. Only a real verdict supersedes the original cancellation.
            if (
                isinstance(error, asyncio.CancelledError)
                and not owner.stopping.is_set()
                and not streamed_result._tool_error_selected
            ):
                gate = _input_guardrail_tool_gate.get()
                if gate is not None:
                    gate.raise_refusal(streamed_result.input_guardrail_results)
            raise
        await _cancel_and_drain(*guardrail_tasks)
        if isinstance(error, Exception):
            if parallel:
                _stop_rejected_stream(streamed_result)
            else:
                streamed_result._record_run_loop_failure(error, "input_guardrail")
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

    guardrail_tasks = [
        asyncio.create_task(run_single_input_guardrail(agent, guardrail, input, context))
        for guardrail in guardrails
    ]

    guardrail_results: list[InputGuardrailResult] = []

    def record(result: InputGuardrailResult) -> None:
        guardrail_results.append(result)
        if results_sink is not None:
            results_sink.append(result)

    try:
        for done in asyncio.as_completed(guardrail_tasks):
            result = await done
            if result.output.tripwire_triggered:
                record(result)
                _reject_input_guardrail_tools(result)
                for sibling in _unreported_guardrail_results(guardrail_tasks, guardrail_results):
                    record(sibling)
                await _cancel_and_drain(*guardrail_tasks)
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Guardrail tripwire triggered",
                        data={"guardrail": result.guardrail.get_name()},
                    )
                )
                raise InputGuardrailTripwireTriggered(result)
            record(result)
    except BaseException:
        await _cancel_and_drain(*guardrail_tasks)
        raise

    return guardrail_results


async def run_output_guardrails(
    guardrails: list[OutputGuardrail[TContext]],
    agent: Agent[TContext],
    agent_output: Any,
    context: RunContextWrapper[TContext],
    results_sink: list[OutputGuardrailResult] | None = None,
) -> list[OutputGuardrailResult]:
    """Run output guardrails in parallel and raise on tripwires.

    Results are recorded into ``results_sink`` as each guardrail completes, including the
    tripping result, so callers can report them even when this function raises. This mirrors
    `run_input_guardrails`.
    """
    if not guardrails:
        return []

    guardrail_tasks = [
        asyncio.create_task(run_single_output_guardrail(guardrail, agent, agent_output, context))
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
                await _cancel_and_drain(*guardrail_tasks)
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Guardrail tripwire triggered",
                        data={"guardrail": result.guardrail.get_name()},
                    )
                )
                raise OutputGuardrailTripwireTriggered(result)
            record(result)
    except BaseException:
        await _cancel_and_drain(*guardrail_tasks)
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
            _cancel_run_task(task)
            raise
        if not ignore_cancelled or not task.cancelled():
            task.result()

    return any(
        guardrail_result.output.tripwire_triggered
        for guardrail_result in streamed_result.input_guardrail_results
    )
