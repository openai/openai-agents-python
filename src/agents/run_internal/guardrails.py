from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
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
from ..model_settings import ModelSettings
from ..result import RunResultStreaming
from ..run_context import RunContextWrapper, TContext
from ..tracing import Span, SpanError, guardrail_span
from ..util import _error_tracing
from .run_steps import QueueCompleteSentinel

__all__ = [
    "run_single_input_guardrail",
    "run_single_output_guardrail",
    "run_input_guardrails_with_queue",
    "run_input_guardrails",
    "run_output_guardrails",
    "input_guardrail_tripwire_triggered_for_stream",
]


RunSettingsCheck = Callable[[ModelSettings | None, Sequence[TResponseInputItem]], None]


@dataclass
class _InputGuardrailToolGate:
    settings_checks: tuple[RunSettingsCheck, ...] = ()
    should_cancel: Callable[[], bool] | None = None
    rejection: InputGuardrailResult | None = None
    task: asyncio.Task[Any] | None = None
    parent: _InputGuardrailToolGate | None = None
    cancel_tools: set[Callable[[], None]] = field(default_factory=set)


_input_guardrail_tool_gate: ContextVar[_InputGuardrailToolGate | None] = ContextVar(
    "input_guardrail_tool_gate", default=None
)
_agent_tool_parent: ContextVar[tuple[_InputGuardrailToolGate | None, RunSettingsCheck] | None] = (
    ContextVar("agent_tool_parent", default=None)
)


def track_input_guardrail_task(task: asyncio.Task[Any]) -> None:
    gate = _input_guardrail_tool_gate.get()
    if gate is not None:
        gate.task = task


@contextmanager
def agent_tool_run_scope(check: RunSettingsCheck) -> Iterator[None]:
    """Pass the parent gate and tool restriction to just the delegated run."""
    token = _agent_tool_parent.set((_input_guardrail_tool_gate.get(), check))
    try:
        yield
    finally:
        _agent_tool_parent.reset(token)


def validate_run_settings(
    settings: ModelSettings | None = None,
    items: Sequence[TResponseInputItem] = (),
    *,
    prepared_overrides: ModelSettings | None = None,
    overrides: ModelSettings | None = None,
) -> None:
    """Check the effective request or action after callbacks can change it."""
    gate = _input_guardrail_tool_gate.get()
    if gate is None or not gate.settings_checks:
        return
    if settings is not None and (prepared_overrides is not None or overrides is not None):
        settings = settings.resolve(prepared_overrides).resolve(overrides)
    for check in gate.settings_checks:
        check(settings, items)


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
    *,
    settings_check: RunSettingsCheck | None = None,
) -> Iterator[None]:
    """Keep rejection and tool cancellation local to one Runner invocation."""
    # Only the delegated run waits. Its input guardrails can run their own validator agents.
    gate = _InputGuardrailToolGate(should_cancel=should_cancel)
    delegated = _agent_tool_parent.get()
    if delegated is not None:
        gate.parent, child_check = delegated
        gate.settings_checks = (child_check,)
    if settings_check is not None:
        gate.settings_checks += (settings_check,)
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
    # A validator called as a tool by this check must not wait for its own verdict.
    with input_guardrail_tool_gate_scope(), guardrail_span(guardrail.get_name()) as span_guardrail:
        result = await guardrail.run(agent, input, context)
        span_guardrail.span_data.triggered = result.output.tripwire_triggered
        return result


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
                for t in guardrail_tasks:
                    t.cancel()
                await asyncio.gather(*guardrail_tasks, return_exceptions=True)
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
        for t in guardrail_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*guardrail_tasks, return_exceptions=True)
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
                streamed_result.run_loop_task.cancel()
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
                for t in guardrail_tasks:
                    t.cancel()
                await asyncio.gather(*guardrail_tasks, return_exceptions=True)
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
        for t in guardrail_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*guardrail_tasks, return_exceptions=True)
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
                for t in guardrail_tasks:
                    t.cancel()
                await asyncio.gather(*guardrail_tasks, return_exceptions=True)
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Guardrail tripwire triggered",
                        data={"guardrail": result.guardrail.get_name()},
                    )
                )
                raise OutputGuardrailTripwireTriggered(result)
            record(result)
    except BaseException:
        # On any error (including a guardrail raising or the caller being cancelled),
        # cancel and await siblings so they don't leak past this function's return.
        for t in guardrail_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*guardrail_tasks, return_exceptions=True)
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
            task.cancel()
            raise
        if not ignore_cancelled or not task.cancelled():
            task.result()

    return any(
        guardrail_result.output.tripwire_triggered
        for guardrail_result in streamed_result.input_guardrail_results
    )
