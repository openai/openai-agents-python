from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError, dataclass
from typing import Any

import pytest

from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrail,
    InputGuardrailTripwireTriggered,
    MaxTurnsExceeded,
    OutputGuardrail,
    OutputGuardrailTripwireTriggered,
    RunConfig,
    RunErrorHandlerResult,
    RunHooks,
    RunInputQueue,
    Runner,
    UserError,
    _debug,
    custom_span,
    function_tool,
    get_current_trace,
    set_trace_processors,
    set_tracing_disabled,
    trace,
)
from agents.agent_output import AgentOutputSchema
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tracing import Span, Trace, setup as tracing_setup
from agents.tracing.provider import DefaultTraceProvider

from .testing_processor import SpanProcessorForTests
from .utils.simple_session import SimpleListSession

MODES = ["run", "run_sync", "run_streamed"]


class ExceptionRecorder(SpanProcessorForTests):
    """Records exception types the way an OpenTelemetry bridge would set error.type."""

    def __init__(self) -> None:
        super().__init__()
        self.span_exceptions: list[tuple[str, type[BaseException]]] = []
        self.trace_exceptions: list[tuple[str, type[BaseException]]] = []
        self.reported_span_ids: list[str] = []
        self.trace_ids: list[str] = []
        self.order: list[str] = []

    def on_span_exception(self, span: Span[Any], exception_type: type[BaseException]) -> None:
        assert span.ended_at is None
        assert isinstance(exception_type, type) and issubclass(exception_type, BaseException)
        self.span_exceptions.append((span.span_data.type, exception_type))
        self.reported_span_ids.append(span.span_id)
        self.order.append(f"span_exception:{span.span_data.type}")

    def on_span_end(self, span: Span[Any]) -> None:
        super().on_span_end(span)
        self.order.append(f"span_end:{span.span_data.type}")

    def on_trace_exception(self, trace: Trace, exception_type: type[BaseException]) -> None:
        assert isinstance(exception_type, type) and issubclass(exception_type, BaseException)
        self.trace_exceptions.append((trace.name, exception_type))
        self.order.append("trace_exception")

    def on_trace_end(self, trace: Trace) -> None:
        super().on_trace_end(trace)
        self.trace_ids.append(trace.trace_id)
        self.order.append("trace_end")

    def span_types_with(self, exception_type: type[BaseException]) -> set[str]:
        return {kind for kind, reported in self.span_exceptions if reported is exception_type}


class FailingRecorder(SpanProcessorForTests):
    def on_span_exception(self, span: Span[Any], exception_type: type[BaseException]) -> None:
        raise RuntimeError("processor broke")

    def on_trace_exception(self, trace: Trace, exception_type: type[BaseException]) -> None:
        raise RuntimeError("processor broke")


class CancelledExportRecorder(SpanProcessorForTests):
    """Mimic an exporter observing a cancelled future, independent of runner cancellation."""

    def _cancelled_export(self) -> None:
        export: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        export.cancel()
        export.result()

    def on_span_exception(self, span: Span[Any], exception_type: type[BaseException]) -> None:
        self._cancelled_export()

    def on_trace_exception(self, trace: Trace, exception_type: type[BaseException]) -> None:
        self._cancelled_export()


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> ExceptionRecorder:
    recorder = ExceptionRecorder()
    provider = DefaultTraceProvider()
    # A failing processor must not stop later processors or change the error.
    provider.set_processors([FailingRecorder(), recorder])
    monkeypatch.setattr(tracing_setup, "GLOBAL_TRACE_PROVIDER", provider)
    return recorder


async def _run_async(mode: str, agent: Agent[Any], **kwargs: Any) -> None:
    if mode == "run_streamed":
        result = Runner.run_streamed(agent, "hi", **kwargs)
        async for _ in result.stream_events():
            pass
    else:
        await Runner.run(agent, "hi", **kwargs)


def _run(mode: str, agent: Agent[Any], **kwargs: Any) -> None:
    if mode == "run_sync":
        Runner.run_sync(agent, "hi", **kwargs)
    else:
        asyncio.run(_run_async(mode, agent, **kwargs))


@pytest.mark.parametrize("mode", MODES)
def test_model_error_reaches_trace_and_runner_spans(recorder: ExceptionRecorder, mode: str) -> None:
    error = RuntimeError("model is down")
    agent = Agent(name="failing", model=ScriptedModel([ModelStep(error=error)], emit_traces=True))

    with pytest.raises(RuntimeError) as raised:
        _run(mode, agent)

    assert raised.value is error
    assert recorder.trace_exceptions == [("Agent workflow", RuntimeError)]
    assert {"generation", "agent", "task", "turn"} <= recorder.span_types_with(RuntimeError)
    # Each span reports once, and the type always comes right before its end.
    assert len(recorder.reported_span_ids) == len(set(recorder.reported_span_ids))
    for index, event in enumerate(recorder.order):
        if event.startswith("span_exception:"):
            assert recorder.order[index + 1] == "span_end:" + event.split(":", 1)[1]
        if event == "trace_exception":
            assert recorder.order[index + 1] == "trace_end"


@pytest.mark.parametrize("mode", MODES)
def test_max_turns_reports_the_error_the_caller_receives(
    recorder: ExceptionRecorder, mode: str
) -> None:
    @function_tool
    def ping() -> str:
        return "pong"

    agent = Agent(
        name="looping",
        tools=[ping],
        model=ScriptedModel(
            [
                [function_call("ping", "{}", call_id="c1")],
                [function_call("ping", "{}", call_id="c2")],
            ]
        ),
    )

    with pytest.raises(MaxTurnsExceeded):
        _run(mode, agent, max_turns=1)

    assert recorder.trace_exceptions == [("Agent workflow", MaxTurnsExceeded)]
    assert "agent" in recorder.span_types_with(MaxTurnsExceeded)


@pytest.mark.parametrize("mode", MODES)
def test_successful_run_reports_nothing(recorder: ExceptionRecorder, mode: str) -> None:
    agent = Agent(name="ok", model=ScriptedModel([[assistant_message("done")]]))

    # An exception handled by the caller is unrelated to the nested run.
    try:
        raise LookupError
    except LookupError:
        _run(mode, agent)

    assert recorder.span_exceptions == []
    assert recorder.trace_exceptions == []


@pytest.mark.parametrize("mode", MODES)
def test_tool_error_handled_by_the_sdk_reports_nothing(
    recorder: ExceptionRecorder, mode: str
) -> None:
    @function_tool
    def broken() -> str:
        raise ValueError("tool failed")

    agent = Agent(
        name="tools",
        tools=[broken],
        model=ScriptedModel(
            [[function_call("broken", "{}", call_id="c1")], [assistant_message("done")]]
        ),
    )

    _run(mode, agent)

    # Converting the error into tool output lets the run finish normally.
    assert recorder.span_exceptions == []
    assert recorder.trace_exceptions == []
    function_spans = [s for s in recorder.get_ordered_spans() if s.span_data.type == "function"]
    assert function_spans and function_spans[0].error is not None


@pytest.mark.parametrize("mode", MODES)
def test_tracing_disabled_reports_nothing(recorder: ExceptionRecorder, mode: str) -> None:
    agent = Agent(name="failing", model=ScriptedModel([ModelStep(error=RuntimeError("x"))]))

    with pytest.raises(RuntimeError):
        _run(mode, agent, run_config=RunConfig(tracing_disabled=True))

    assert recorder.span_exceptions == []
    assert recorder.trace_exceptions == []


def _blocking_agent(started: asyncio.Event) -> Agent[Any]:
    async def wait_forever(_call: Any) -> ModelStep:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    return Agent(name="slow", model=ScriptedModel([ModelStep.respond(wait_forever)]))


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_run_cancellation_during_cancelled_export(
    recorder: ExceptionRecorder, streamed: bool
) -> None:
    set_trace_processors([CancelledExportRecorder(), recorder])
    started = asyncio.Event()
    agent = _blocking_agent(started)
    if streamed:
        result = Runner.run_streamed(agent, "hi")

        async def consume() -> None:
            async for _ in result.stream_events():
                pass

        consumer = asyncio.create_task(consume())
        await started.wait()
        result.cancel()
        await consumer
        assert result.is_complete
    else:
        task = asyncio.create_task(Runner.run(agent, "hi"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()

    assert len(recorder.trace_exceptions) == 1
    assert issubclass(recorder.trace_exceptions[0][1], asyncio.CancelledError)
    cancelled = {
        kind
        for kind, error in recorder.span_exceptions
        if issubclass(error, asyncio.CancelledError)
    }
    assert {"agent", "task", "turn"} <= cancelled


class StopRequested(BaseException):
    def __str__(self) -> str:
        raise AssertionError("tracing must not read the exception's message")


def test_manual_scopes_report_only_the_exact_type(recorder: ExceptionRecorder) -> None:
    with pytest.raises(StopRequested):
        with trace("manual") as workflow, custom_span("work") as span:
            raise StopRequested("secret detail")

    assert recorder.span_exceptions == [("custom", StopRequested)]
    assert recorder.trace_exceptions == [("manual", StopRequested)]
    assert "secret detail" not in repr([span.export(), workflow.export()])
    assert span.error is None


@pytest.mark.asyncio
async def test_caller_owns_the_trace(recorder: ExceptionRecorder) -> None:
    agent = Agent(
        name="failing",
        model=ScriptedModel([ModelStep(error=RuntimeError()), ModelStep(error=ValueError())]),
    )
    with pytest.raises(ValueError):
        with trace("outer"):
            with pytest.raises(RuntimeError):
                await Runner.run(agent, "hi")
            assert recorder.trace_exceptions == []
            await Runner.run(agent, "hi")

    assert recorder.trace_exceptions == [("outer", ValueError)]


def test_generator_exit_and_finished_scopes_are_skipped(recorder: ExceptionRecorder) -> None:
    def gen():
        with trace("generator"), custom_span("work"):
            yield 1

    iterator = gen()
    next(iterator)
    iterator.close()

    with pytest.raises(ValueError):
        with trace("manual") as workflow, custom_span("finished early") as span:
            span.finish(reset_current=True)
            workflow.finish(reset_current=True)
            raise ValueError("after finish")

    assert recorder.span_exceptions == []
    assert recorder.trace_exceptions == []


@pytest.mark.asyncio
async def test_redacted_error_reaches_processor_at_the_boundary(
    recorder: ExceptionRecorder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", True)
    blocked = False

    class Session(SimpleListSession):
        async def add_items(self, items: list[Any]) -> None:
            if blocked:
                raise LookupError("private session failure")
            await super().add_items(items)

    def check(_ctx: Any, _agent: Any, _output: Any) -> GuardrailFunctionOutput:
        nonlocal blocked
        blocked = True
        AgentOutputSchema(int).validate_json('"private model payload"')
        raise AssertionError("invalid output must fail validation")

    agent = Agent(
        name="guarded",
        model=ScriptedModel([[assistant_message("answer")]]),
        output_guardrails=[OutputGuardrail(guardrail_function=check)],
    )
    result = Runner.run_streamed(
        agent, "hi", session=Session(), run_config=RunConfig(trace_include_sensitive_data=False)
    )
    with pytest.raises(UserError, match="Error details are redacted") as caught:
        async for _ in result.stream_events():
            pass

    assert caught.value.__context__ is None
    assert recorder.trace_exceptions == [("Agent workflow", UserError)]
    assert "agent" in recorder.span_types_with(UserError)
    exported = [span.export() for span in recorder.get_ordered_spans()]
    for secret in ("private session failure", "private model payload"):
        assert secret not in repr(exported)
        assert all(secret not in repr(record.__dict__) for record in caplog.records)


@pytest.mark.asyncio
async def test_parallel_input_guardrail_failure_before_stream_is_read(
    recorder: ExceptionRecorder,
) -> None:
    error = LookupError("input check failed")

    def fail(_ctx: Any, _agent: Any, _input: Any) -> GuardrailFunctionOutput:
        raise error

    agent = Agent(
        name="guarded",
        model=ScriptedModel([[assistant_message("ignored")]]),
        input_guardrails=[InputGuardrail(guardrail_function=fail)],
    )
    result = Runner.run_streamed(agent, "hi")
    # The input failure cancels the background loop before a reader can record it.
    assert result.run_loop_task is not None
    await asyncio.wait((result.run_loop_task,))
    assert recorder.trace_exceptions == [("Agent workflow", LookupError)]
    with pytest.raises(LookupError) as caught:
        async for _ in result.stream_events():
            pass
    assert caught.value is error
    assert "agent" in recorder.span_types_with(LookupError)


def test_processors_that_do_not_opt_in_are_not_called(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class Plain(SpanProcessorForTests):
        def __getattribute__(self, name: str) -> Any:
            if name in ("on_span_exception", "on_trace_exception"):
                calls.append(name)
            return super().__getattribute__(name)

    provider = DefaultTraceProvider()
    provider.set_processors([Plain()])
    monkeypatch.setattr(tracing_setup, "GLOBAL_TRACE_PROVIDER", provider)

    with pytest.raises(ValueError):
        with trace("plain"):
            with custom_span("work"):
                raise ValueError("x")

    assert calls == []


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", ["input", "output"])
def test_guardrail_tripwire_reports_the_error_the_caller_receives(
    recorder: ExceptionRecorder, mode: str, kind: str
) -> None:
    def trip(_ctx: Any, _agent: Any, _value: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    guardrails: dict[str, Any] = (
        {"input_guardrails": [InputGuardrail(guardrail_function=trip)]}
        if kind == "input"
        else {"output_guardrails": [OutputGuardrail(guardrail_function=trip)]}
    )
    agent = Agent(name="guarded", model=ScriptedModel([[assistant_message("done")]]), **guardrails)

    with pytest.raises(
        (InputGuardrailTripwireTriggered, OutputGuardrailTripwireTriggered)
    ) as raised:
        _run(mode, agent)

    assert recorder.trace_exceptions == [("Agent workflow", type(raised.value))]
    assert "agent" in recorder.span_types_with(type(raised.value))


@pytest.mark.parametrize("mode", MODES)
def test_cancelled_export_preserves_the_run_error_and_next_trace(
    recorder: ExceptionRecorder, mode: str
) -> None:
    set_trace_processors([CancelledExportRecorder(), recorder])
    error = RuntimeError("model is down")
    agent = Agent(
        name="failing", model=ScriptedModel([ModelStep(error=error), ModelStep(error=error)])
    )

    async def go() -> None:
        for _ in range(2):
            with pytest.raises(RuntimeError) as raised:
                await _run_async(mode, agent)
            assert raised.value is error
            assert get_current_trace() is None

    if mode == "run_sync":
        for _ in range(2):
            with pytest.raises(RuntimeError) as raised:
                Runner.run_sync(agent, "hi")
            assert raised.value is error
            assert get_current_trace() is None
    else:
        asyncio.run(go())

    assert len(recorder.trace_ids) == len(set(recorder.trace_ids)) == 2
    assert recorder.trace_exceptions == [("Agent workflow", RuntimeError)] * 2
    assert {"agent", "task", "turn"} <= recorder.span_types_with(RuntimeError)


@pytest.mark.parametrize("mode", MODES)
def test_disabling_tracing_mid_run_stops_new_notifications(
    recorder: ExceptionRecorder, mode: str
) -> None:
    class DisableTracing(RunHooks[Any]):
        async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
            set_tracing_disabled(True)

    error = LookupError("model")
    agent = Agent(name="A", model=ScriptedModel([ModelStep(error=error), ModelStep(error=error)]))
    try:
        with pytest.raises(LookupError) as raised:
            _run(mode, agent, hooks=DisableTracing())
        assert raised.value is error
        assert recorder.trace_exceptions == recorder.span_exceptions == []
        assert recorder.order[-1] == "trace_end"
    finally:
        set_tracing_disabled(False)

    with pytest.raises(LookupError):
        _run(mode, agent)
    assert recorder.trace_exceptions == [("Agent workflow", LookupError)]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_cancellation_during_model_cleanup_only_reports_open_scopes(
    recorder: ExceptionRecorder, streamed: bool
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    # The model needs to pause after the turn has completed, during release.
    class CleanupModel(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            started.set()
            await release.wait()

    agent = Agent(name="cleanup", model=CleanupModel([[assistant_message("done")]]))
    if streamed:
        stream = Runner.run_streamed(agent, "hi")
        task = stream.run_loop_task
        assert task is not None
    else:
        task = asyncio.create_task(Runner.run(agent, "hi"))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if streamed:
            stream.cancel()
        else:
            task.cancel()
    finally:
        release.set()
    if streamed:
        async for _ in stream.stream_events():
            pass
    else:
        with pytest.raises(asyncio.CancelledError):
            await task
    assert task.cancelled()
    assert recorder.trace_exceptions == [("Agent workflow", asyncio.CancelledError)]
    assert recorder.span_types_with(asyncio.CancelledError) == {"agent", "task"}


@pytest.mark.asyncio
@pytest.mark.parametrize("steer", [False, True])
async def test_input_tripwire_rejects_a_finished_answer_or_a_steered_turn(
    recorder: ExceptionRecorder, steer: bool
) -> None:
    release = asyncio.Event()
    queue = RunInputQueue()

    async def steer_model(_call: Any) -> ModelStep:
        try:
            queue.steer("new instructions")
            await asyncio.Event().wait()
            raise AssertionError("steering must cancel this request")
        finally:
            release.set()

    async def check(_ctx: Any, _agent: Any, _input: Any) -> GuardrailFunctionOutput:
        await release.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    model = ScriptedModel(
        [ModelStep.respond(steer_model)] if steer else [[assistant_message("done")]]
    )
    agent = Agent(
        name="A", model=model, input_guardrails=[InputGuardrail(guardrail_function=check)]
    )
    result = Runner.run_streamed(
        agent, "hi", run_config=RunConfig(input_queue=queue if steer else None)
    )
    assert result.run_loop_task is not None
    if not steer:
        # Hold the verdict until after the turn span closes.
        async def wait_for_turn() -> None:
            while not result.is_complete:
                await asyncio.sleep(0)

        try:
            await asyncio.wait_for(wait_for_turn(), timeout=2)
        finally:
            release.set()
    done, _ = await asyncio.wait((result.run_loop_task,), timeout=2)
    assert result.run_loop_task in done
    assert recorder.trace_exceptions == [("Agent workflow", InputGuardrailTripwireTriggered)]
    failed = recorder.span_types_with(InputGuardrailTripwireTriggered)
    assert {"agent", "task"} <= failed
    assert ("turn" in failed) is steer
    with pytest.raises(InputGuardrailTripwireTriggered):
        async for _ in result.stream_events():
            pass


@pytest.mark.asyncio
async def test_scoped_run_keeps_model_failure_if_an_end_callback_cancels(
    recorder: ExceptionRecorder,
) -> None:
    class CancellingProcessor(SpanProcessorForTests):
        def on_span_end(self, span: Span[Any]) -> None:
            if span.span_data.type == "agent":
                raise asyncio.CancelledError()

    set_trace_processors([recorder, CancellingProcessor()])
    error = LookupError("model failed")
    agent = Agent(name="A", model=ScriptedModel([ModelStep(error=error)]))
    with pytest.raises(LookupError) as raised:
        await _run_with_cancellation(lambda: Runner.run(agent, "hi"))
    assert raised.value is error
    assert "agent" in recorder.span_types_with(LookupError)
    assert recorder.trace_exceptions == [("Agent workflow", LookupError)]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
async def test_turn_error_includes_the_write_after_a_sibling_tool_fails(
    recorder: ExceptionRecorder, streamed: bool, cancel: bool
) -> None:
    completed = asyncio.Event()
    writing = asyncio.Event()
    release = asyncio.Event()

    @function_tool
    async def succeed() -> str:
        completed.set()
        return "ok"

    @function_tool(failure_error_function=None)
    async def fail() -> str:
        await completed.wait()
        raise ValueError("failed")

    class Session(SimpleListSession):
        async def add_items(self, items: list[Any]) -> None:
            if any(item.get("type") == "function_call_output" for item in items):
                writing.set()
                await release.wait()
            await super().add_items(items)

    agent = Agent(
        name="A",
        tools=[succeed, fail],
        model=ScriptedModel(
            [[function_call("succeed", {}, call_id="s"), function_call("fail", {}, call_id="f")]]
        ),
    )
    if streamed:
        stream = Runner.run_streamed(agent, "hi", session=Session())
        task = stream.run_loop_task
        assert task is not None
    else:
        task = asyncio.create_task(Runner.run(agent, "hi", session=Session()))
    try:
        await asyncio.wait_for(writing.wait(), timeout=2)
        if cancel:
            if streamed:
                stream.cancel()
            else:
                task.cancel()
    finally:
        release.set()
    expected = asyncio.CancelledError if cancel else UserError
    with pytest.raises(expected):
        await task
    if streamed:
        if cancel:
            async for _ in stream.stream_events():
                pass
        else:
            with pytest.raises(UserError):
                async for _ in stream.stream_events():
                    pass
    assert "function" in recorder.span_types_with(UserError)
    assert {"turn", "agent", "task"} <= recorder.span_types_with(expected)
    assert recorder.trace_exceptions == [("Agent workflow", expected)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "at_limit, tripwire, cancel, expected",
    [
        (True, False, True, MaxTurnsExceeded),
        (True, True, False, InputGuardrailTripwireTriggered),
        (True, True, True, MaxTurnsExceeded),
        (False, True, False, InputGuardrailTripwireTriggered),
        (False, True, True, asyncio.CancelledError),
    ],
)
async def test_streamed_verdict_after_model_cleanup(
    recorder: ExceptionRecorder,
    at_limit: bool,
    tripwire: bool,
    cancel: bool,
    expected: type[BaseException],
) -> None:
    cleaning = asyncio.Event()
    release = asyncio.Event()

    @function_tool
    def ping() -> str:
        return "pong"

    async def check(_ctx: Any, _agent: Any, _input: Any) -> GuardrailFunctionOutput:
        await cleaning.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    class Model(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            cleaning.set()
            await release.wait()

    step = function_call("ping", {}, call_id="p") if at_limit else assistant_message("ok")
    agent = Agent(
        name="A",
        model=Model([[step]]),
        tools=[ping],
        input_guardrails=[InputGuardrail(guardrail_function=check)] if tripwire else [],
    )
    result = Runner.run_streamed(agent, "hi", max_turns=1)
    assert result.run_loop_task is not None

    async def wait_for_verdict() -> None:
        await cleaning.wait()
        while tripwire and not result.input_guardrail_results:
            await asyncio.sleep(0)

    try:
        await asyncio.wait_for(wait_for_verdict(), timeout=2)
        if cancel:
            result.cancel()
    finally:
        release.set()
    done, _ = await asyncio.wait((result.run_loop_task,), timeout=2)
    assert result.run_loop_task in done
    if expected is asyncio.CancelledError:
        assert result.run_loop_task.cancelled()
        async for _ in result.stream_events():
            pass
    else:
        with pytest.raises(expected):
            async for _ in result.stream_events():
                pass
    if tripwire:
        assert result.input_guardrail_results[0].output.tripwire_triggered
    assert recorder.trace_exceptions == [("Agent workflow", expected)]
    assert {"agent", "task"} <= recorder.span_types_with(expected)


@pytest.mark.asyncio
async def test_streamed_handled_turn_limit_reports_success(recorder: ExceptionRecorder) -> None:
    agent = Agent(name="A", model=ScriptedModel())
    stream = Runner.run_streamed(
        agent,
        "hi",
        max_turns=0,
        error_handlers={"max_turns": lambda _: RunErrorHandlerResult(final_output="fallback")},
    )
    async for _ in stream.stream_events():
        pass
    assert stream.final_output == "fallback"
    assert recorder.trace_exceptions == []
    assert recorder.span_exceptions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["run", "run_streamed"])
@pytest.mark.usefixtures("recorder")
async def test_legacy_agent_export_preserves_a_frozen_hook_error(mode: str) -> None:
    @dataclass(frozen=True)
    class Denied(Exception):
        reason: str

    class Hooks(RunHooks[Any]):
        async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
            raise Denied("hook denied")

    legacy = SpanProcessorForTests()
    set_trace_processors([legacy])
    # An outer scope may set __traceback__ on the frozen error after the span ends.
    with pytest.raises((Denied, FrozenInstanceError)):
        await _run_async(mode, Agent(name="A", model=ScriptedModel()), hooks=Hooks())
    [agent] = [span for span in legacy.get_ordered_spans() if span.span_data.type == "agent"]
    exported = agent.export()
    assert exported is not None
    assert exported["error"]["data"]["error"] == "hook denied"
