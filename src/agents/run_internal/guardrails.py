from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar, cast

from ..agent import Agent
from ..exceptions import InputGuardrailTripwireTriggered, OutputGuardrailTripwireTriggered
from ..guardrail import (
    InputGuardrail,
    InputGuardrailResult,
    OutputGuardrail,
    OutputGuardrailResult,
)
from ..items import ModelResponse, TResponseInputItem
from ..model_settings import ModelSettings
from ..models._persistent_reasoning import _field, is_persistent_update, is_replay_output
from ..models._response_output import reject_reasoning_update
from ..result import RunResultStreaming
from ..run_context import RunContextWrapper, TContext
from ..tracing import Span, SpanError, guardrail_span
from ..util import _error_tracing
from .run_cancellation import (
    _cancel_and_drain_turn_tasks,
    _close_tool_results,
    _create_callback_task,
    _current_owner,
    _start_if_active,
    _stop_task,
)
from .run_steps import NextStepInterruption, QueueCompleteSentinel

if TYPE_CHECKING:
    from ..run_state import RunState
    from .items import GuardrailInput
    from .turn_preparation import RenewalWorker

__all__ = [
    "run_single_input_guardrail",
    "run_single_output_guardrail",
    "run_input_guardrails_with_queue",
    "run_input_guardrails",
    "run_output_guardrails",
    "input_guardrail_tripwire_triggered_for_stream",
]


RunSettingsCheck = Callable[[ModelSettings | None, Sequence[TResponseInputItem], object], None]


@dataclass
class _InputGuardrailToolGate:
    settings_checks: tuple[RunSettingsCheck, ...] = ()
    should_cancel: Callable[[], bool] | None = None
    rejection: InputGuardrailResult | None = None
    task: asyncio.Task[Any] | None = None
    awaited_parent: _InputGuardrailToolGate | None = None
    enclosing: _InputGuardrailToolGate | None = None
    cancel_tools: set[Callable[[], None]] = field(default_factory=set)
    run_state: RunState[Any] | None = field(default=None, repr=False)
    stream: RunResultStreaming | None = field(default=None, repr=False)
    renewal: RenewalWorker | None = field(default=None, repr=False)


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


def bind_renewal_worker(worker: RenewalWorker) -> None:
    gate = _input_guardrail_tool_gate.get()
    if gate is not None:
        gate.renewal = worker


def take_renewal_worker() -> RenewalWorker | None:
    gate = _input_guardrail_tool_gate.get()
    if gate is None:
        return None
    worker, gate.renewal = gate.renewal, None
    return worker


def validate_run_settings(
    settings: ModelSettings | None = None,
    items: Sequence[TResponseInputItem] | None = None,
    *,
    prepared_overrides: ModelSettings | None = None,
    overrides: ModelSettings | None = None,
    model: object = None,
    tool_agent: Agent[Any] | None = None,
) -> None:
    """Check the effective request or action after callbacks can change it."""
    gate = _input_guardrail_tool_gate.get()
    if gate is None or not gate.settings_checks:
        return
    if items is None:
        # Before an action, check what is staged now. Requests supply their filtered input.
        items = gate.run_state._pending_input if gate.run_state is not None else ()
    if settings is not None and (prepared_overrides is not None or overrides is not None):
        settings = settings._resolve_for_run(prepared_overrides)._resolve_for_run(overrides)
    for check in gate.settings_checks:
        check(settings, items, model)
    if (
        gate.renewal is not None
        and tool_agent is gate.renewal.bindings.public_agent
        and gate.run_state is not None
        and isinstance(step := gate.run_state._current_step, NextStepInterruption)
        and not step.response_accepted
        and any(is_persistent_update(item) for item in items)
    ):
        gate.renewal.validate(items)


def validate_provider_item(
    item: TResponseInputItem, previous: object, updated_effort: str | None
) -> None:
    if delegated := _agent_tool_parent.get():
        # A restored child has not entered its own tool gate yet.
        delegated[1](None, [item], None)
    else:
        validate_run_settings(items=[item])
    # Automatic compaction repeats the last effort update alongside the new summary.
    if (
        updated_effort is not None
        and _field(previous, "type") == "compaction"
        and _field(previous, "id")
        and _field(previous, "encrypted_content")
        and item.get("reasoning")
        in (
            {"effort": updated_effort},
            {"effort": updated_effort, "experimental": None},
        )
    ):
        return
    reject_reasoning_update(item)


def validate_provider_output(response: ModelResponse) -> None:
    outputs = response._ordered_output()
    for index, output in enumerate(outputs):
        if is_replay_output(output):
            validate_provider_item(
                cast(TResponseInputItem, output.model_dump(exclude_unset=True, by_alias=True)),
                outputs[index - 1] if index else None,
                response._updated_effort,
            )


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
    settings_check: RunSettingsCheck | None = None,
    run_state: RunState[Any] | None = None,
    stream: RunResultStreaming | None = None,
) -> Iterator[None]:
    """Own the current verdict and tool cancellations without losing an enclosing veto."""
    gate = _InputGuardrailToolGate(should_cancel=should_cancel, stream=stream)
    delegated = _agent_tool_parent.get()
    if delegated is not None:
        gate.awaited_parent, child_check = delegated
        gate.settings_checks = (child_check,)
    if settings_check is not None:
        gate.settings_checks += (settings_check,)
        gate.run_state = run_state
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
        gate.stream = None
        _input_guardrail_tool_gate.reset(token)
        _agent_tool_parent.reset(parent_token)


def raise_if_stream_cancelled() -> None:
    """Check the current stream even when tool execution has no cancellation owner."""
    gate = _input_guardrail_tool_gate.get()
    if gate is not None and gate.stream is not None and gate.stream._cancel_mode == "immediate":
        raise asyncio.CancelledError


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
    with (
        input_guardrail_tool_gate_scope(checking=True),
        guardrail_span(guardrail.get_name()) as span_guardrail,
    ):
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


def _input_guardrail_tasks(
    agent: Agent[Any],
    guardrails: list[InputGuardrail[TContext]],
    input: GuardrailInput,
    context: RunContextWrapper[TContext],
) -> list[asyncio.Task[InputGuardrailResult]]:
    # Finish copying before starting any tasks so a failed copy cannot leave siblings running.
    checks = [
        (guardrail, input if isinstance(input, (str, list)) else input())
        for guardrail in guardrails
    ]
    return [
        _create_callback_task(
            _start_if_active(run_single_input_guardrail, agent, guardrail, value, context)
        )
        for guardrail, value in checks
    ]


async def run_input_guardrails_with_queue(
    agent: Agent[Any],
    guardrails: list[InputGuardrail[TContext]],
    input: GuardrailInput,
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
    input: GuardrailInput,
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
