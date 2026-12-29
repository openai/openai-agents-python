import asyncio
import gc
import json
import time
from typing import Any, Literal

import pytest
from openai.types.responses import ResponseCompletedEvent

from agents import (
    Agent,
    ComputerProvider,
    ComputerTool,
    GuardrailFunctionOutput,
    ModelResponse,
    RunHooks,
    Runner,
    RunState,
    TResponseInputItem,
    UserError,
)
from agents.decorators import tool
from agents.guardrail import input_guardrail
from agents.models.multi_provider import MultiProvider
from agents.result import RunResultStreaming
from agents.run_internal import run_loop
from agents.stream_events import RawResponsesStreamEvent
from agents.testing import ModelStep, ScriptedModel

from .test_computer_tool_lifecycle import FakeComputer
from .test_responses import get_function_tool, get_function_tool_call, get_text_message
from .testing_processor import fetch_events
from .utils.simple_session import SimpleListSession


@pytest.mark.asyncio
@pytest.mark.parametrize("conversation_id", [None, "conv_test"], ids=["chain", "conversation"])
@pytest.mark.parametrize(
    "mode, prior_turn",
    [("immediate", False), ("immediate", True), ("after_turn", True)],
    ids=["first-turn", "later-turn", "after-turn"],
)
async def test_cancel_during_server_tool_batch(
    conversation_id: str | None, mode: Literal["immediate", "after_turn"], prior_turn: bool
) -> None:
    recorded = asyncio.Event()
    waiting = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    @tool
    async def record() -> str:
        calls.append("record")
        recorded.set()
        return "saved"

    @tool
    async def lookup() -> str:
        calls.append("lookup")
        waiting.set()
        await release.wait()
        return "found"

    model = ScriptedModel()
    if prior_turn:
        model.enqueue([get_function_tool_call("prepare", "{}", call_id="prep")])
    model.extend(
        [
            [
                get_function_tool_call("record", "{}", call_id="a"),
                get_function_tool_call("lookup", "{}", call_id="b"),
            ],
            [get_text_message("done")],
        ]
    )
    agent = Agent(name="Worker", model=model, tools=[get_function_tool("prepare"), record, lookup])
    result = Runner.run_streamed(
        agent,
        "start",
        conversation_id=conversation_id,
        auto_previous_response_id=conversation_id is None,
    )

    async def drain() -> None:
        async for _ in result.stream_events():
            pass

    reader = asyncio.create_task(drain())
    try:
        await asyncio.wait_for(asyncio.gather(recorded.wait(), waiting.wait()), timeout=5)
        result.cancel(mode=mode)
        if mode == "after_turn":
            release.set()
        await asyncio.wait_for(reader, timeout=5)
    finally:
        if not reader.done():
            result.cancel()
        release.set()
        await asyncio.gather(reader, return_exceptions=True)

    state = result.to_state()
    restored = await RunState.from_string(agent, state.to_string())
    if mode == "immediate":
        with pytest.raises(UserError, match="terminal RunState"):
            restored.add_input("follow up")
        assert restored.pending_input == []
        with pytest.raises(UserError, match="cannot be resumed"):
            await Runner.run(agent, state)
        with pytest.raises(UserError, match="cannot be resumed"):
            async for _ in Runner.run_streamed(agent, restored).stream_events():
                pass
        assert len(model.calls) == (2 if prior_turn else 1)
    else:
        restored.add_input("follow up")
        assert (await Runner.run(agent, restored)).final_output == "done"
        assert len(model.calls) == 3
        sent = model.calls[-1].input
        assert isinstance(sent, list)
        assert [
            item.get("call_id") for item in sent if item.get("type") == "function_call_output"
        ] == ["a", "b"]
    assert sorted(calls) == ["lookup", "record"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["immediate", "after_turn"])
@pytest.mark.parametrize("hook, conversation_id", [("agent", "conv_test"), ("llm", None)])
async def test_cancel_after_server_received_function_output(
    hook: str, conversation_id: str | None, mode: Literal["immediate", "after_turn"]
) -> None:
    cancelled = False

    class CancelOnAnswer(RunHooks[Any]):
        async def on_llm_start(
            self,
            context: Any,
            agent: Any,
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            self.items = input_items

        async def on_llm_end(self, context: Any, agent: Any, response: ModelResponse) -> None:
            nonlocal cancelled
            if hook == "llm" and response.response_id == "resp_answer":
                # Releasing retained hook input must not erase evidence of delivery.
                self.items.clear()
                result.cancel(mode=mode)
                cancelled = True

        async def on_agent_end(self, context: Any, agent: Any, output: Any) -> None:
            nonlocal cancelled
            if hook == "agent":
                result.cancel(mode=mode)
                cancelled = True

    model = ScriptedModel(
        [
            ModelStep(
                output=[get_function_tool_call("lookup", "{}", call_id="call_a")],
                response_id="resp_call",
            ),
            ModelStep(output=[get_text_message("done")], response_id="resp_answer"),
        ]
    )
    agent = Agent(name="Worker", model=model, tools=[get_function_tool("lookup")])
    result = Runner.run_streamed(
        agent,
        "start",
        hooks=CancelOnAnswer(),
        conversation_id=conversation_id,
        auto_previous_response_id=conversation_id is None,
    )
    async for _ in result.stream_events():
        pass

    assert cancelled
    assert len(model.calls) == 2
    sent = model.calls[1].input
    assert isinstance(sent, list)
    assert [item.get("call_id") for item in sent if item.get("type") == "function_call_output"] == [
        "call_a"
    ]
    if mode == "after_turn":
        assert result.final_output == "done"
        assert result.last_response_id == "resp_answer"
        return

    state = result.to_state()
    restored = await RunState.from_string(agent, state.to_string())
    with pytest.raises(UserError, match="terminal RunState"):
        restored.add_input("follow up")
    with pytest.raises(UserError, match="cannot be resumed"):
        await Runner.run(agent, state)
    with pytest.raises(UserError, match="cannot be resumed"):
        async for _ in Runner.run_streamed(agent, restored).stream_events():
            pass
    assert len(model.calls) == 2


class SlowCompleteScriptedModel(ScriptedModel):
    """A ScriptedModel that delays before emitting the completed event in streaming."""

    def __init__(self, delay_seconds: float):
        super().__init__()
        self._delay_seconds = delay_seconds

    async def stream_response(self, *args, **kwargs):
        async for ev in super().stream_response(*args, **kwargs):
            if isinstance(ev, ResponseCompletedEvent) and self._delay_seconds > 0:
                await asyncio.sleep(self._delay_seconds)
            yield ev


@pytest.mark.asyncio
async def test_simple_streaming_with_cancel():
    model = ScriptedModel()
    agent = Agent(name="Joker", model=model)

    result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
    num_events = 0
    stop_after = 1  # There are two that the model gives back.

    async for _event in result.stream_events():
        num_events += 1
        if num_events == stop_after:
            result.cancel()

    assert num_events == 1, f"Expected {stop_after} visible events, but got {num_events}"


@pytest.mark.asyncio
async def test_multiple_events_streaming_with_cancel():
    model = ScriptedModel()
    agent = Agent(
        name="Joker",
        model=model,
        tools=[get_function_tool("foo", "tool_result")],
    )

    model.extend(
        [
            # First turn: a message and tool call
            [
                get_text_message("a_message"),
                get_function_tool_call("foo", json.dumps({"a": "b"})),
            ],
            # Second turn: text message
            [get_text_message("done")],
        ]
    )

    result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
    num_events = 0
    stop_after = 2

    async for _ in result.stream_events():
        num_events += 1
        if num_events == stop_after:
            result.cancel()

    assert num_events == stop_after, f"Expected {stop_after} visible events, but got {num_events}"


@pytest.mark.asyncio
async def test_cancel_prevents_further_events():
    model = ScriptedModel()
    agent = Agent(name="Joker", model=model)
    result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
    events = []
    async for event in result.stream_events():
        events.append(event)
        result.cancel()
        break  # Cancel after first event
    # Try to get more events after cancel
    more_events = [e async for e in result.stream_events()]
    assert len(events) == 1
    assert more_events == [], "No events should be yielded after cancel()"


@pytest.mark.asyncio
async def test_cancel_is_idempotent():
    model = ScriptedModel()
    agent = Agent(name="Joker", model=model)
    result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
    events = []
    async for event in result.stream_events():
        events.append(event)
        result.cancel()
        result.cancel()  # Call cancel again
        break
    # Should not raise or misbehave
    assert len(events) == 1


@pytest.mark.asyncio
async def test_cancel_before_streaming(
    monkeypatch: pytest.MonkeyPatch,
    recwarn: pytest.WarningsRecorder,
) -> None:
    closed: list[MultiProvider] = []

    async def record_close(provider: MultiProvider) -> None:
        closed.append(provider)

    monkeypatch.setattr(MultiProvider, "aclose", record_close)
    model = ScriptedModel()
    agent = Agent(name="Joker", model=model)
    result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
    result.cancel()  # Cancel before streaming.
    result.cancel(mode="after_turn")
    result.cancel()
    events = [e async for e in result.stream_events()]
    gc.collect()

    assert events == [], "No events should be yielded if cancel() is called before streaming."
    assert len(closed) == 1
    assert not any(
        warning.category is RuntimeWarning and "was never awaited" in str(warning.message)
        for warning in recwarn
    )


@pytest.mark.asyncio
async def test_cancel_cleans_up_resources():
    model = ScriptedModel()
    agent = Agent(name="Joker", model=model)
    result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
    # Start streaming, then cancel
    async for _ in result.stream_events():
        result.cancel()
        break
    # After cancel, queues should be empty and is_complete True
    assert result.is_complete, "Result should be marked complete after cancel."
    assert result._event_queue.empty(), "Event queue should be empty after cancel."
    assert result._input_guardrail_queue.empty(), (
        "Input guardrail queue should be empty after cancel."
    )


@pytest.mark.asyncio
async def test_cancel_immediate_mode_explicit():
    """Test explicit immediate mode behaves same as default."""
    model = ScriptedModel()
    agent = Agent(name="Joker", model=model)

    result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")

    async for _ in result.stream_events():
        result.cancel(mode="immediate")
        break

    assert result.is_complete
    assert result._event_queue.empty()
    assert result._cancel_mode == "immediate"


@pytest.mark.asyncio
async def test_stream_events_respects_asyncio_timeout_cancellation():
    model = SlowCompleteScriptedModel(delay_seconds=0.5)
    model.enqueue([get_text_message("Final response")])
    agent = Agent(name="TimeoutTester", model=model)

    result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
    event_iter = result.stream_events().__aiter__()

    # Consume events until the output item is done so the next event is delayed.
    while True:
        event = await asyncio.wait_for(event_iter.__anext__(), timeout=1.0)
        if (
            isinstance(event, RawResponsesStreamEvent)
            and event.data.type == "response.output_item.done"
        ):
            break

    start = time.perf_counter()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(event_iter.__anext__(), timeout=0.1)
    elapsed = time.perf_counter() - start

    assert elapsed < 0.3, "Cancellation should propagate promptly when waiting for events."
    result.cancel()


@pytest.mark.asyncio
async def test_cancel_immediate_unblocks_waiting_stream_consumer():
    block_event = asyncio.Event()

    class BlockingScriptedModel(ScriptedModel):
        async def stream_response(
            self,
            system_instructions,
            input,
            model_settings,
            tools,
            output_schema,
            handoffs,
            tracing,
            *,
            previous_response_id=None,
            conversation_id=None,
            prompt=None,
        ):
            await block_event.wait()
            async for event in super().stream_response(
                system_instructions,
                input,
                model_settings,
                tools,
                output_schema,
                handoffs,
                tracing,
                previous_response_id=previous_response_id,
                conversation_id=conversation_id,
                prompt=prompt,
            ):
                yield event

    model = BlockingScriptedModel()
    agent = Agent(name="Joker", model=model)

    result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")

    async def consume_events():
        return [event async for event in result.stream_events()]

    consumer_task = asyncio.create_task(consume_events())
    await asyncio.sleep(0)

    result.cancel(mode="immediate")

    events = await asyncio.wait_for(consumer_task, timeout=1)

    assert len(events) <= 1
    assert not block_event.is_set()
    assert result.is_complete


@pytest.mark.asyncio
async def test_run_loop_exception_property_is_none_on_success():
    """run_loop_exception is None when the stream completes without error."""
    model = ScriptedModel()
    model.enqueue([get_text_message("hello")])
    agent = Agent(name="A", model=model)

    result = Runner.run_streamed(agent, input="hi")
    async for _ in result.stream_events():
        pass

    assert result.run_loop_exception is None


@pytest.mark.asyncio
async def test_run_loop_exception_surfaced_after_stream():
    """run_loop_exception is set when the run loop raises before yielding events."""

    class BoomModel(ScriptedModel):
        async def get_response(self, *args, **kwargs):
            raise RuntimeError("run loop boom")

        async def stream_response(self, *args, **kwargs):
            raise RuntimeError("run loop boom")
            yield  # make this an async generator

    agent = Agent(name="A", model=BoomModel())

    result = Runner.run_streamed(agent, input="hi")
    with pytest.raises(RuntimeError, match="run loop boom"):
        async for _ in result.stream_events():
            pass

    # Property must also expose the exception for callers who want to inspect it directly.
    assert result.run_loop_exception is not None
    assert isinstance(result.run_loop_exception, RuntimeError)
    assert "run loop boom" in str(result.run_loop_exception)


@pytest.mark.asyncio
async def test_falsy_run_loop_exception_is_surfaced_after_stream() -> None:
    class FalsyRuntimeError(RuntimeError):
        def __bool__(self) -> bool:
            return False

    class BoomModel(ScriptedModel):
        async def stream_response(self, *args, **kwargs):
            raise FalsyRuntimeError("falsy run loop boom")
            yield

    result = Runner.run_streamed(Agent(name="A", model=BoomModel()), input="hi")

    with pytest.raises(FalsyRuntimeError, match="falsy run loop boom"):
        async for _ in result.stream_events():
            pass


@pytest.mark.asyncio
async def test_falsy_input_guardrail_exception_is_surfaced_after_stream() -> None:
    class FalsyRuntimeError(RuntimeError):
        def __bool__(self) -> bool:
            return False

    @input_guardrail
    async def raising_guardrail(context, agent, input):
        raise FalsyRuntimeError("falsy guardrail boom")

    model = ScriptedModel()
    model.enqueue([get_text_message("done")])
    result = Runner.run_streamed(
        Agent(name="A", model=model, input_guardrails=[raising_guardrail]),
        input="hi",
    )

    with pytest.raises(FalsyRuntimeError, match="falsy guardrail boom"):
        async for _ in result.stream_events():
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_sequence",
    [[], ["immediate"], ["after_turn", "immediate"]],
    ids=["once", "during-cleanup", "mixed-during-cleanup"],
)
@pytest.mark.parametrize("escalate", [False, True], ids=["immediate", "after-turn-first"])
async def test_cancel_with_pending_parallel_input_guardrail_finishes_cleanup(
    cancel_sequence: list[Literal["immediate", "after_turn"]],
    escalate: bool,
) -> None:
    guardrail_started = asyncio.Event()
    tool_started = asyncio.Event()
    disposal_started = asyncio.Event()
    allow_disposal = asyncio.Event()
    disposed: list[FakeComputer] = []

    @input_guardrail
    async def slow_guardrail(context, agent, input):
        guardrail_started.set()
        await asyncio.Event().wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @tool
    async def slow_tool() -> str:
        await guardrail_started.wait()
        tool_started.set()
        await asyncio.Event().wait()
        return "unreachable"

    def create_fake_computer(*, run_context) -> FakeComputer:
        return FakeComputer()

    async def dispose(*, run_context, computer: FakeComputer) -> None:
        disposal_started.set()
        await allow_disposal.wait()
        disposed.append(computer)

    computer_tool = ComputerTool(
        computer=ComputerProvider[FakeComputer](
            create=create_fake_computer,
            dispose=dispose,
        )
    )
    agent = Agent(
        name="A",
        model=ScriptedModel([[get_function_tool_call("slow_tool", "{}", "call_1")]]),
        tools=[slow_tool, computer_tool],
        input_guardrails=[slow_guardrail],
    )
    result = Runner.run_streamed(agent, input="hi")

    async def consume() -> None:
        async for _ in result.stream_events():
            pass

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(tool_started.wait(), timeout=2)
        if escalate:
            result.cancel(mode="after_turn")
        result.cancel()
        await asyncio.wait_for(disposal_started.wait(), timeout=2)
        for mode in cancel_sequence:
            result.cancel(mode=mode)
        allow_disposal.set()
        await asyncio.wait_for(consumer, timeout=2)
        assert len(disposed) == 1
        events = fetch_events()
        assert events.count("trace_start") == events.count("trace_end") == 1
        assert events.count("span_start") == events.count("span_end")
    finally:
        allow_disposal.set()
        result.cancel()
        assert result.run_loop_task is not None
        await asyncio.gather(consumer, result.run_loop_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_immediate_cancel_during_computer_disposal_finishes_all_disposers() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    computers = [FakeComputer(), FakeComputer()]
    disposed: list[FakeComputer] = []

    async def dispose(*, run_context, computer: FakeComputer) -> None:
        started.set()
        await release.wait()
        disposed.append(computer)

    def computer_tool(device: FakeComputer) -> ComputerTool:
        return ComputerTool(computer=ComputerProvider(create=lambda **_: device, dispose=dispose))

    result = Runner.run_streamed(
        Agent(
            name="A",
            model=ScriptedModel([[get_text_message("done")]]),
            tools=[computer_tool(device) for device in computers],
        ),
        input="hi",
    )

    async def consume() -> None:
        async for _ in result.stream_events():
            pass

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        result.cancel()
        release.set()
        await asyncio.wait_for(consumer, timeout=2)
        assert len(disposed) == 2
        assert all(device in disposed for device in computers)
    finally:
        release.set()
        result.cancel()
        assert result.run_loop_task is not None
        await asyncio.gather(consumer, result.run_loop_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_target", ["guardrail", "run_loop", "run_loop_after_stop"])
async def test_consumer_cancellation_at_terminal_wait_propagates(
    monkeypatch: pytest.MonkeyPatch, wait_target: str
) -> None:
    wait_started = asyncio.Event()
    guardrail_started = asyncio.Event()
    disposal_started = asyncio.Event()
    child_cancelled = asyncio.Event()

    @input_guardrail
    async def slow_guardrail(context, agent, input):
        guardrail_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            child_cancelled.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def dispose(**kwargs) -> None:
        disposal_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            child_cancelled.set()

    def create_fake_computer(*, run_context) -> FakeComputer:
        return FakeComputer()

    computer_tool = ComputerTool(
        computer=ComputerProvider[FakeComputer](create=create_fake_computer, dispose=dispose)
    )
    result = Runner.run_streamed(
        Agent(
            name="A",
            model=ScriptedModel([[get_text_message("done")]]),
            input_guardrails=[slow_guardrail] if wait_target == "guardrail" else [],
            tools=[] if wait_target == "guardrail" else [computer_tool],
        ),
        input="hi",
    )
    original_wait = RunResultStreaming._await_task_safely

    async def observe_wait(self, task) -> None:
        target = self._input_guardrails_task if wait_target == "guardrail" else self.run_loop_task
        if self is result and task is target and task is not None and not task.done():
            wait_started.set()
        await original_wait(self, task)

    # Observe entry to the terminal wait without changing its behavior. Public events do not
    # expose this boundary, and the consumer must already be suspended here before cancellation.
    monkeypatch.setattr(RunResultStreaming, "_await_task_safely", observe_wait)

    async def consume() -> None:
        async for _ in result.stream_events():
            pass

    consumer = asyncio.create_task(consume())
    try:
        child_started = guardrail_started if wait_target == "guardrail" else disposal_started
        await asyncio.wait_for(child_started.wait(), timeout=2)
        await asyncio.wait_for(wait_started.wait(), timeout=2)
        assert result.final_output == "done"
        if wait_target == "run_loop_after_stop":
            result.cancel()
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consumer, timeout=2)
        await asyncio.wait_for(child_cancelled.wait(), timeout=2)
        if wait_target == "guardrail":
            events = fetch_events()
            assert events.count("trace_start") == events.count("trace_end") == 1
            assert events.count("span_start") == events.count("span_end")
    finally:
        result.cancel()
        assert result.run_loop_task is not None
        await asyncio.gather(consumer, result.run_loop_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_pending_guardrail_cancellation_does_not_accept_or_persist_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verdict_wait_started = asyncio.Event()
    dependency = asyncio.create_task(asyncio.Event().wait())
    session = SimpleListSession()
    original_verdict = run_loop.input_guardrail_tripwire_triggered_for_stream

    @input_guardrail
    async def guardrail(context, agent, input):
        await dependency
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def observe_verdict(result, **kwargs):
        verdict_wait_started.set()
        return await original_verdict(result, **kwargs)

    monkeypatch.setattr(run_loop, "input_guardrail_tripwire_triggered_for_stream", observe_verdict)
    result = Runner.run_streamed(
        Agent(
            name="A",
            model=ScriptedModel([[get_text_message("done")]]),
            input_guardrails=[guardrail],
        ),
        "hi",
        session=session,
    )

    async def consume() -> None:
        async for _ in result.stream_events():
            pass

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(verdict_wait_started.wait(), timeout=2)
        dependency.cancel()
        await asyncio.wait_for(consumer, timeout=2)
        assert result.final_output is None
        assert await session.get_items() == [{"content": "hi", "role": "user"}]
        assert result.run_loop_task is not None
        assert result.run_loop_task.cancelled()
        events = fetch_events()
        assert events.count("trace_start") == events.count("trace_end") == 1
        assert events.count("span_start") == events.count("span_end")
    finally:
        dependency.cancel()
        result.cancel()
        assert result.run_loop_task is not None
        await asyncio.gather(dependency, consumer, result.run_loop_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_terminal_consumer_cancellation_waits_for_registered_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wait_started = asyncio.Event()
    model_cleanup_started = asyncio.Event()
    provider_cleanup_started = asyncio.Event()
    cleanup_wait_started = asyncio.Event()
    cleanup_release = asyncio.Event()
    completed: list[str] = []

    class CleanupModel(ScriptedModel):
        async def _cleanup_on_run_end(self, owner) -> None:
            model_cleanup_started.set()
            await asyncio.Event().wait()

    async def close_provider(provider: MultiProvider) -> None:
        provider_cleanup_started.set()
        await cleanup_release.wait()
        completed.append("provider")

    async def cleanup_sandbox() -> None:
        await cleanup_release.wait()
        completed.append("sandbox")

    monkeypatch.setattr(MultiProvider, "aclose", close_provider)
    result = Runner.run_streamed(
        Agent(name="A", model=CleanupModel([[get_text_message("done")]])), "hi"
    )
    await asyncio.wait_for(model_cleanup_started.wait(), timeout=2)
    # Register the same cleanup wrapper used by SandboxRuntime without a provider backend.
    result._sandbox_cleanup = cleanup_sandbox
    result.ensure_sandbox_cleanup_on_completion()
    original_wait = RunResultStreaming._await_task_safely
    original_provider_wait = RunResultStreaming._await_model_provider_cleanup

    async def observe_wait(self, task) -> None:
        if self is result and task is self.run_loop_task:
            wait_started.set()
        await original_wait(self, task)

    monkeypatch.setattr(RunResultStreaming, "_await_task_safely", observe_wait)

    async def observe_provider_wait(self) -> None:
        if self is result:
            cleanup_wait_started.set()
        await original_provider_wait(self)

    monkeypatch.setattr(RunResultStreaming, "_await_model_provider_cleanup", observe_provider_wait)

    async def consume() -> None:
        async for _ in result.stream_events():
            pass

    consumer = asyncio.create_task(consume())
    cleanup_waiter = asyncio.create_task(cleanup_wait_started.wait())
    try:
        await asyncio.wait_for(wait_started.wait(), timeout=2)
        consumer.cancel()
        await asyncio.wait_for(provider_cleanup_started.wait(), timeout=2)
        # The consumer must await registered cleanup rather than return while callbacks run.
        await asyncio.wait_for(
            asyncio.wait((consumer, cleanup_waiter), return_when=asyncio.FIRST_COMPLETED), timeout=2
        )
        assert cleanup_wait_started.is_set()
        assert not consumer.done()
        cleanup_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consumer, timeout=2)
        assert sorted(completed) == ["provider", "sandbox"]
    finally:
        cleanup_release.set()
        cleanup_waiter.cancel()
        result.cancel()
        assert result.run_loop_task is not None
        await asyncio.gather(consumer, cleanup_waiter, result.run_loop_task, return_exceptions=True)
        await result._await_model_provider_cleanup()
        await result._run_sandbox_cleanup()
