from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import Context
from dataclasses import dataclass, field
from typing import Any, ParamSpec, TypeVar

from ..agent import Agent
from ..exceptions import (
    InputGuardrailTripwireTriggered,
    OutputGuardrailTripwireTriggered,
    _raise_preserving_context,
)
from ..guardrail import (
    InputGuardrail,
    InputGuardrailResult,
    OutputGuardrail,
    OutputGuardrailResult,
)
from ..items import TResponseInputItem
from ..result import RunResultStreaming
from ..run_config import CallModelInputFilter
from ..run_context import RunContextWrapper, TContext
from ..tracing import Span, SpanError, guardrail_span
from ..util import _error_tracing
from ..util._asyncio_tasks import _bind_task_context, _RequestContext, _RunVar, _task_context
from .agent_tool_configuration import _current_run
from .run_steps import QueueCompleteSentinel
from .turn_preparation import _CheckedInputFilter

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
    before_dispatch: Callable[[], Awaitable[None]] | None = None
    on_renewal_failure: Callable[[str], None] | None = None
    error: BaseException | None = None
    task: asyncio.Task[Any] | None = None
    parent: _InputGuardrailToolGate | None = None
    cancel_tools: set[Callable[[], None]] = field(default_factory=set)
    closed: bool = False

    def require_open(self, cancelled: _Cancellations) -> None:
        if self.closed or (
            self.before_dispatch is not None
            and self.error is None
            and self.rejection is None
            and any(event.is_set() for event in cancelled)
        ):
            raise asyncio.CancelledError


_agent_tool_parent: _RunVar[_InputGuardrailToolGate | None] = _RunVar(
    "agent_tool_parent", default=None
)
_Cancellations = tuple[asyncio.Event, ...]
_run_checks: _RunVar[tuple[_InputGuardrailToolGate | None, _Cancellations]] = _RunVar(
    "input_guardrail_tool_gate", default=(None, ())
)


def _dispatch_gate() -> _InputGuardrailToolGate | None:
    return _run_checks.get()[0]


def current_checked_run() -> object | None:
    """Identify the active checked Runner invocation, including its bound tool tasks."""
    gate = _dispatch_gate()
    return gate if gate is not None and gate.before_dispatch is not None else None


_P = ParamSpec("_P")
_T = TypeVar("_T")


def bind_run_checks(
    call: Callable[_P, Coroutine[Any, Any, _T]],
    *extra: _RunVar[Any],
    tool_cancelled: asyncio.Event | tuple[asyncio.Event, ...] | None = None,
    completed_category: asyncio.Event | None = None,
) -> Callable[_P, Coroutine[Any, Any, _T]]:
    """Carry SDK checks into a task even when its factory drops the caller's context."""
    gate, cancelled = _run_checks.get()
    if gate is None or (gate.before_dispatch is None and not gate.closed):
        return call
    # Carry only the state needed by this task. An unrelated tool must
    # not inherit a model attempt's retry budget or an MCP invocation.
    variables: tuple[_RunVar[Any], ...] = (_current_run, *extra)
    state = [(var, var.get()) for var in variables]
    if completed_category is not None:
        # A completed native action can finish its output after a sibling fails.
        cancelled = tuple(event for event in cancelled if event is not completed_category)
    if tool_cancelled is not None:
        cancelled += tool_cancelled if isinstance(tool_cancelled, tuple) else (tool_cancelled,)

    async def guarded(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        restore = _bind_task_context(Context())
        try:
            _run_checks.set((gate, cancelled))
            for var, value in state:
                var.set(value)
            return await call(*args, **kwargs)
        finally:
            restore()

    return guarded


def tool_cancellation_event() -> asyncio.Event | None:
    """Give checked tasks a cancellation signal that survives callback cleanup."""
    gate = _dispatch_gate()
    return asyncio.Event() if gate is not None and gate.before_dispatch is not None else None


def current_dispatch_check() -> Callable[[], Awaitable[None]] | None:
    """Capture the active run's check before calling a policy that may suspend."""
    gate, cancelled = _run_checks.get()
    if gate is None:
        return None
    gate.require_open(cancelled)
    return gate.before_dispatch


def record_mcp_renewal_failure(message: str) -> None:
    """Stop only this waiter's checked turn, including its parent agent tools."""
    gate = _dispatch_gate()
    if gate is not None and gate.on_renewal_failure is not None:
        gate.on_renewal_failure(message)


def track_input_guardrail_task(task: asyncio.Task[Any]) -> None:
    gate = _dispatch_gate()
    if gate is not None:
        gate.task = task


@asynccontextmanager
async def agent_tool_input_guardrails() -> AsyncIterator[None]:
    """Pass the calling run's guardrail gate to the agent used as a tool."""
    token = _agent_tool_parent.set(_dispatch_gate())
    try:
        yield
    finally:
        _agent_tool_parent.reset(token)


async def wait_for_parent_input_guardrails() -> None:
    gate, cancelled = _run_checks.get()
    parent = gate.parent if gate is not None else None
    if parent is None:
        return
    parent.require_open(cancelled)
    if parent.task is not None:
        # The parent owns cancellation of its check, even when the child stops first.
        await asyncio.shield(parent.task)
        if parent.rejection is not None:
            raise InputGuardrailTripwireTriggered(parent.rejection)


@contextmanager
def input_guardrail_tool_gate_scope(
    should_cancel: Callable[[], bool] | None = None,
    *,
    input_filter: CallModelInputFilter | None = None,
) -> Iterator[None]:
    """Keep rejection and tool cancellation local to one Runner invocation."""
    # Only the delegated run waits. Its input guardrails can run their own validator agents.
    parent = _agent_tool_parent.get()
    if isinstance(input_filter, _CheckedInputFilter) and _task_context() is None:
        # A checked root cannot inherit a parent from an unrelated ordinary task.
        parent = None
    gate = _InputGuardrailToolGate(should_cancel=should_cancel, parent=parent)
    if isinstance(input_filter, _CheckedInputFilter):
        gate.before_dispatch = input_filter.before_dispatch
        gate.on_renewal_failure = input_filter.on_renewal_failure
    # Nested ordinary runs need their own guardrail verdict and normal context
    # inheritance. Checked runs start with only the delegated cancellation state.
    cancelled = _run_checks.get()[1] if gate.parent is not None else ()
    restore = None
    if gate.before_dispatch is not None:
        restore = _bind_task_context(Context())
    elif _task_context() is not None:
        restore = _bind_task_context(None)
    parent_token = _agent_tool_parent.set(None)
    token = _run_checks.set((gate, cancelled))
    try:
        yield
    finally:
        if gate.before_dispatch is not None:
            # A tool can outlive its run by suppressing cancellation.
            gate.closed = True
            gate.before_dispatch = None
            gate.on_renewal_failure = None
            gate.error = None
            gate.task = None
        _run_checks.reset(token)
        _agent_tool_parent.reset(parent_token)
        if restore is not None:
            restore()


def _reject_input_guardrail_tools(result: InputGuardrailResult) -> None:
    gate = _dispatch_gate()
    if gate is not None and gate.rejection is None:
        if gate.should_cancel is not None and not gate.should_cancel():
            return
        gate.rejection = result
        for cancel in tuple(gate.cancel_tools):
            cancel()


def _record_input_guardrail_error(error: BaseException) -> None:
    # A sibling's cleanup can still be running after the check has failed.
    gate = _dispatch_gate()
    if gate is not None and gate.before_dispatch is not None and gate.rejection is None:
        gate.error = error
        if gate.should_cancel is None or gate.should_cancel():
            for cancel in tuple(gate.cancel_tools):
                cancel()


def get_input_guardrail_error() -> BaseException | None:
    gate = _dispatch_gate()
    return gate.error if gate is not None else None


def bind_worker_check(check: Callable[[], None]) -> Callable[[], None]:
    """Capture the task's checks before dispatch to a thread without an event loop."""
    gate, cancelled = _run_checks.get()

    def check_worker() -> None:
        check()
        _raise_if_rejected(gate, cancelled)

    return check_worker


def raise_if_input_guardrail_rejected() -> None:
    _raise_if_rejected(*_run_checks.get())


def _raise_if_rejected(gate: _InputGuardrailToolGate | None, cancelled: _Cancellations) -> None:
    if gate is None:
        return
    _RequestContext.require_open()
    error = gate.error
    gate.require_open(cancelled)
    if gate.rejection is not None:
        raise InputGuardrailTripwireTriggered(gate.rejection)
    if error is not None:
        # A tool may be handling its own cleanup error here.
        _raise_preserving_context(error)


@contextmanager
def cancel_tools_on_input_guardrail_rejection(cancel: Callable[[], None]) -> Iterator[None]:
    gate = _dispatch_gate()
    raise_if_input_guardrail_rejected()
    if gate is not None:
        gate.cancel_tools.add(cancel)
    try:
        yield
    finally:
        if gate is not None:
            gate.cancel_tools.discard(cancel)


async def _start_input_guardrails(
    agent: Agent[Any],
    guardrails: list[InputGuardrail[TContext]],
    input: str | list[TResponseInputItem],
    context: RunContextWrapper[TContext],
) -> list[asyncio.Task[InputGuardrailResult]]:
    # A session write or a blocking group can outlive the input snapshot.
    before_dispatch = current_dispatch_check()
    if before_dispatch is not None:
        await before_dispatch()
    return [
        asyncio.create_task(run_single_input_guardrail(agent, guardrail, input, context))
        for guardrail in guardrails
    ]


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

    guardrail_tasks: list[asyncio.Task[InputGuardrailResult]] = []
    try:
        guardrail_tasks = await _start_input_guardrails(agent, guardrails, input, context)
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
        _record_input_guardrail_error(error)
        # A cancelled task has no exception for the stream consumer to read.
        # A checked child must not return its speculative answer as accepted.
        if (
            isinstance(error, asyncio.CancelledError)
            and error is get_input_guardrail_error()
            and streamed_result._cancel_mode != "immediate"
            and not streamed_result._tool_error_selected
            and streamed_result._stored_exception is None
        ):
            streamed_result._stored_exception = error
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
            (isinstance(error, Exception) or error is streamed_result._stored_exception)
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

    guardrail_tasks: list[asyncio.Task[InputGuardrailResult]] = []
    guardrail_results: list[InputGuardrailResult] = []

    def record(result: InputGuardrailResult) -> None:
        guardrail_results.append(result)
        if results_sink is not None:
            results_sink.append(result)

    try:
        guardrail_tasks = await _start_input_guardrails(agent, guardrails, input, context)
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
    except BaseException as error:
        _record_input_guardrail_error(error)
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

    if (before_dispatch := current_dispatch_check()) is not None:
        await before_dispatch()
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
