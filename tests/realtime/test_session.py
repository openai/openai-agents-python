"""Session lifecycle, model settings, event forwarding, and tool dispatch tests."""

import asyncio
import json
import sys
import traceback
from dataclasses import asdict, astuple, dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import ANY, AsyncMock, Mock, patch

import pytest

import agents._debug as _debug
from agents.agent import AgentBase
from agents.exceptions import ModelBehaviorError, ToolTimeoutError, UserError
from agents.guardrail import GuardrailFunctionOutput, OutputGuardrail
from agents.handoffs import Handoff
from agents.realtime import realtime_handoff
from agents.realtime.agent import RealtimeAgent
from agents.realtime.config import RealtimeRunConfig, RealtimeSessionModelSettings
from agents.realtime.events import (
    RealtimeAgentEndEvent,
    RealtimeAgentStartEvent,
    RealtimeAudio,
    RealtimeAudioEnd,
    RealtimeAudioInterrupted,
    RealtimeError,
    RealtimeEventInfo,
    RealtimeHandoffEvent,
    RealtimeRawModelEvent,
    RealtimeToolEnd,
    RealtimeToolStart,
)
from agents.realtime.model import RealtimeModel, RealtimeModelConfig, RealtimeModelListener
from agents.realtime.model_events import (
    RealtimeModelAudioDoneEvent,
    RealtimeModelAudioEvent,
    RealtimeModelAudioInterruptedEvent,
    RealtimeModelConnectionStatusEvent,
    RealtimeModelEndOfStreamEvent,
    RealtimeModelErrorEvent,
    RealtimeModelInputAudioTranscriptionCompletedEvent,
    RealtimeModelOtherEvent,
    RealtimeModelOutputTextDeltaEvent,
    RealtimeModelToolCallEvent,
    RealtimeModelTranscriptDeltaEvent,
    RealtimeModelTurnEndedEvent,
    RealtimeModelTurnStartedEvent,
    RealtimeModelUsageEvent,
)
from agents.realtime.model_inputs import (
    RealtimeModelSendAudio,
    RealtimeModelSendInterrupt,
    RealtimeModelSendSessionUpdate,
    RealtimeModelSendToolOutput,
    RealtimeModelSendUserInput,
)
from agents.realtime.session import (
    RealtimeSession,
    _PendingToolOutputSendError,
)
from agents.realtime.testing import RealtimeStep, ScriptedRealtimeModel
from agents.run_context import RunContextWrapper
from agents.tool import FunctionTool, function_tool, tool_namespace
from agents.tool_context import ToolContext
from agents.tool_guardrails import (
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    tool_input_guardrail,
)
from agents.usage import Usage

from . import session_test_support
from .session_test_support import (
    _DummyModel,
    _named_function_tool,
    _sent_tool_output_strings,
    _set_default_timeout_fields,
)

# Bind shared fixtures explicitly so unrelated Realtime modules do not inherit them.
mock_agent = session_test_support.mock_agent
mock_function_tool = session_test_support.mock_function_tool
mock_model = session_test_support.mock_model


def test_tool_event_dataclass_compatibility():
    @dataclass
    class LabeledStart(RealtimeToolStart):
        label: str = "default"

    @dataclass
    class LabeledEnd(RealtimeToolEnd):
        label: str = "default"

    agent = RealtimeAgent(name="agent")
    tool = _named_function_tool("lookup", "result")
    info = RealtimeEventInfo(RunContextWrapper(None))
    start_args = (agent, tool, "{}", info, "tool_start")
    end_args = (agent, tool, "{}", "result", info, "tool_end")
    start = LabeledStart(*start_args, "operator label")
    end = LabeledEnd(*end_args, "operator label")
    assert start.label == end.label == "operator label"
    assert start.call_id is end.call_id is None
    assert RealtimeToolStart.__match_args__ == ("agent", "tool", "arguments", "info", "type")
    assert RealtimeToolEnd.__match_args__ == (
        "agent",
        "tool",
        "arguments",
        "output",
        "info",
        "type",
    )
    assert LabeledStart.__match_args__ == (*RealtimeToolStart.__match_args__, "label")
    assert LabeledEnd.__match_args__ == (*RealtimeToolEnd.__match_args__, "label")
    for event, legacy in (
        (RealtimeToolStart(*start_args, call_id="call_123"), RealtimeToolStart(*start_args)),
        (RealtimeToolEnd(*end_args, call_id="call_123"), RealtimeToolEnd(*end_args)),
    ):
        assert event.__dataclass_params__.init is True
        assert event.call_id == "call_123"
        assert legacy.call_id is None
        assert "call_id" not in vars(legacy)
        assert event == legacy
        assert repr(event) == repr(legacy)
        assert list(asdict(event)) == list(event.__match_args__)
        assert "call_id" not in asdict(event)
        if isinstance(event, RealtimeToolStart):
            _, _, arguments, _, event_type = astuple(event)
        else:
            _, _, arguments, output, _, event_type = astuple(event)
            assert output == "result"
        assert arguments == "{}"
        assert event_type == legacy.type
        legacy_arguments = {name: getattr(event, name) for name in event.__match_args__}
        assert type(event)(**legacy_arguments).call_id is None
        assert "call_id" not in vars(type(event)(**legacy_arguments, call_id=None))
        assert type(event)(**legacy_arguments, call_id="").call_id == ""


class _FailingConnectModel(_DummyModel):
    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self._connect_error = exc


def _agent_with_ambiguous_realtime_tools(name: str = "invalid_agent") -> RealtimeAgent:
    tool = function_tool(lambda: "ok", name_override="transfer_to_billing")
    target = RealtimeAgent(name=f"{name}_target")
    handoff = Handoff(
        tool_name="transfer_to_billing",
        tool_description="Transfer to billing",
        input_json_schema={},
        on_invoke_handoff=AsyncMock(return_value=target),
        input_filter=None,
        agent_name=target.name,
        is_enabled=True,
    )
    return RealtimeAgent(name=name, tools=[tool], handoffs=[handoff])


def _disabled_billing_handoff(*, is_enabled: Any = False) -> Handoff[Any, Any]:
    target = RealtimeAgent(name="billing")
    return Handoff(
        tool_name="transfer_to_billing",
        tool_description="Transfer to billing",
        input_json_schema={},
        on_invoke_handoff=AsyncMock(return_value=target),
        input_filter=None,
        agent_name=target.name,
        is_enabled=is_enabled,
    )


def _disabled_billing_tool(*, is_enabled: Any = False) -> FunctionTool:
    return function_tool(
        lambda: "ok",
        name_override="transfer_to_billing",
        is_enabled=is_enabled,
    )


def _agent_with_cross_group_enablement_failure() -> tuple[
    RealtimeAgent[Any], asyncio.Event, asyncio.Event
]:
    handoff_started = asyncio.Event()
    handoff_cancelled = asyncio.Event()
    handoff_finished = asyncio.Event()

    async def failing_tool_enabled(_ctx: RunContextWrapper[Any], _agent: AgentBase[Any]) -> bool:
        await handoff_started.wait()
        raise RuntimeError("tool enablement failed")

    async def blocking_handoff_enabled(
        _ctx: RunContextWrapper[Any], _agent: RealtimeAgent[Any]
    ) -> bool:
        handoff_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            handoff_cancelled.set()
            raise
        finally:
            handoff_finished.set()
        return True

    return (
        RealtimeAgent(
            name="parent",
            tools=[
                function_tool(
                    lambda: "failing",
                    name_override="failing_tool",
                    is_enabled=failing_tool_enabled,
                )
            ],
            handoffs=[_disabled_billing_handoff(is_enabled=blocking_handoff_enabled)],
        ),
        handoff_cancelled,
        handoff_finished,
    )


@pytest.mark.asyncio
async def test_property_and_send_helpers_and_enter_alias():
    model = _DummyModel()
    agent = RealtimeAgent(name="agent")
    session = RealtimeSession(model, agent, None)

    # property
    assert session.model is model

    # The enter alias calls __aenter__, so callers close it manually.
    entered = await session.enter()
    try:
        assert entered is session

        # send helpers
        await session.send_message("hi")
        await session.send_audio(b"abc", commit=True)
        await session.interrupt()

        # verify sent events
        assert any(isinstance(e, RealtimeModelSendUserInput) for e in model.events)
        assert any(isinstance(e, RealtimeModelSendAudio) and e.commit for e in model.events)
        assert any(
            isinstance(e, RealtimeModelSendInterrupt) and e.force_response_cancel
            for e in model.events
        )
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_aiter_cancel_propagates_cancelled_error():
    model = _DummyModel()
    agent = RealtimeAgent(name="agent")
    session = RealtimeSession(model, agent, None)

    async def consume():
        async for _ in session:
            pass

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0.01)
    consumer.cancel()

    with pytest.raises(asyncio.CancelledError):
        await consumer

    assert session._event_iterator_waiters == 0


@pytest.mark.asyncio
async def test_aiter_exits_waiting_iterators_when_session_closes():
    model = _DummyModel()
    agent = RealtimeAgent(name="agent")
    session = RealtimeSession(model, agent, None)

    iterators = [session.__aiter__(), session.__aiter__()]
    next_events = [asyncio.ensure_future(iterator.__anext__()) for iterator in iterators]
    await asyncio.sleep(0.01)

    await session.close()

    done, pending = await asyncio.wait(set(next_events), timeout=0.1)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)

    assert done == set(next_events)
    assert not pending
    for task in next_events:
        with pytest.raises(StopAsyncIteration):
            task.result()


@pytest.mark.asyncio
@pytest.mark.parametrize("on_cancel", ["stop", "finish", "close_again", "nested_close"])
async def test_close_during_connect_leaves_no_live_connection(on_cancel: str):
    started = asyncio.Event()
    release = asyncio.Event()

    class DelayedModel(_DummyModel):
        async def connect(self, options: RealtimeModelConfig) -> None:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                if on_cancel in {"close_again", "nested_close"}:
                    await asyncio.wait_for(asyncio.shield(session.close()), timeout=2)
                if on_cancel != "finish":
                    raise
            await super().connect(options)

    class NestedModel(_DummyModel):
        async def connect(self, options: RealtimeModelConfig) -> None:
            async with RealtimeSession(DelayedModel(), RealtimeAgent(name="inner"), None):
                await super().connect(options)

    model = NestedModel() if on_cancel == "nested_close" else DelayedModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent"), None)
    entering = asyncio.create_task(session.enter())
    await started.wait()
    await session.close()
    release.set()
    with pytest.raises(UserError if on_cancel == "finish" else asyncio.CancelledError):
        await entering
    await session.close()
    assert not model.connected
    assert model.closed


@pytest.mark.asyncio
async def test_close_during_initial_settings_prevents_connect():
    started = asyncio.Event()
    release = asyncio.Event()

    async def instructions(*_args: Any) -> str:
        started.set()
        await release.wait()
        return "Instructions"

    model = _DummyModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent", instructions=instructions), None)
    entering = asyncio.create_task(session.enter())
    await started.wait()
    await session.close()
    release.set()
    with pytest.raises(UserError, match="closed"):
        await entering
    assert not model.connect_calls


@pytest.mark.asyncio
async def test_close_waits_for_background_finalizers_before_model_close():
    order: list[str] = []

    class OrderingModel(_DummyModel):
        async def close(self):
            order.append("model")

    session = RealtimeSession(OrderingModel(), RealtimeAgent(name="agent"), None)
    guardrail_started = asyncio.Event()
    tool_started = asyncio.Event()

    async def background_task(label: str, started: asyncio.Event) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            order.append(label)

    guardrail = asyncio.create_task(background_task("guardrail", guardrail_started))
    tool = asyncio.create_task(background_task("tool", tool_started))
    session._guardrail_tasks.add(guardrail)
    session._tool_call_tasks.add(tool)
    await guardrail_started.wait()
    await tool_started.wait()

    await session.close()

    assert order[-1] == "model"
    assert set(order[:-1]) == {"guardrail", "tool"}
    assert guardrail.done()
    assert tool.done()
    assert session._guardrail_tasks == set()
    assert session._tool_call_tasks == set()


@pytest.mark.asyncio
async def test_concurrent_close_callers_share_failure_and_retry():
    class FailOnceModel(_DummyModel):
        def __init__(self) -> None:
            super().__init__()
            self.close_started = asyncio.Event()
            self.release_close = asyncio.Event()
            self.close_calls = 0

        async def close(self):
            self.close_calls += 1
            self.close_started.set()
            await self.release_close.wait()
            if self.close_calls == 1:
                raise RuntimeError("close failed")

    model = FailOnceModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent"), None)

    first = asyncio.create_task(session.close())
    await model.close_started.wait()
    second = asyncio.create_task(session.close())
    await asyncio.sleep(0)
    assert not second.done()

    model.release_close.set()
    first_result, second_result = await asyncio.gather(first, second, return_exceptions=True)

    assert isinstance(first_result, RuntimeError)
    assert second_result is first_result
    assert model.close_calls == 1
    assert session._closing
    assert not session._closed

    await session.close()

    assert model.close_calls == 2
    assert session._closed


@pytest.mark.asyncio
async def test_close_clears_response_bookkeeping_when_model_close_fails():
    class FailingCloseModel(_DummyModel):
        async def close(self):
            raise RuntimeError("close failed")

    session = RealtimeSession(FailingCloseModel(), RealtimeAgent(name="agent"), None)
    session._interrupted_response_ids.add("response_1")
    session._active_output_response_id = "response_1"
    session._guardrail_tasks_by_response_id["response_1"] = set()
    session._responses_awaiting_guardrail_cleanup.add("response_1")

    with pytest.raises(RuntimeError, match="close failed"):
        await session.close()

    assert session._interrupted_response_ids == set()
    assert session._active_output_response_id is None
    assert session._guardrail_tasks_by_response_id == {}
    assert session._responses_awaiting_guardrail_cleanup == set()


@pytest.mark.asyncio
async def test_agent_end_names_the_agent_whose_turn_ended_after_handoff():
    agent_b = RealtimeAgent(name="b")
    agent_a = RealtimeAgent(name="a", handoffs=[agent_b])
    model = ScriptedRealtimeModel(strict=False)
    session = RealtimeSession(model, agent_a, None, run_config={"async_tool_calls": False})
    await session.enter()
    try:
        await model.emit(RealtimeModelTurnStartedEvent(response_id="response_1"))
        await model.emit(
            RealtimeModelToolCallEvent(name="transfer_to_b", call_id="call_1", arguments="{}")
        )
        await model.emit(RealtimeModelTurnEndedEvent(response_id="response_1"))

        events: list[Any] = []
        while not session._event_queue.empty():
            events.append(session._event_queue.get_nowait())
    finally:
        await session.close()

    starts = [event for event in events if isinstance(event, RealtimeAgentStartEvent)]
    handoffs = [event for event in events if isinstance(event, RealtimeHandoffEvent)]
    ends = [event for event in events if isinstance(event, RealtimeAgentEndEvent)]
    assert [event.agent for event in starts] == [agent_a]
    assert [(event.from_agent, event.to_agent) for event in handoffs] == [(agent_a, agent_b)]
    # The turn that ended was produced by agent A; the handoff only changes who speaks next.
    assert [event.agent for event in ends] == [agent_a]
    assert session._current_agent is agent_b


@pytest.mark.asyncio
async def test_cancelling_one_close_waiter_does_not_cancel_cleanup():
    class BlockingCloseModel(_DummyModel):
        def __init__(self) -> None:
            super().__init__()
            self.close_started = asyncio.Event()
            self.release_close = asyncio.Event()
            self.close_calls = 0

        async def close(self):
            self.close_calls += 1
            self.close_started.set()
            await self.release_close.wait()

    model = BlockingCloseModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent"), None)

    surviving_waiter = asyncio.create_task(session.close())
    await model.close_started.wait()
    cancelled_waiter = asyncio.create_task(session.close())
    await asyncio.sleep(0)
    assert not cancelled_waiter.done()
    cancelled_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_waiter

    model.release_close.set()
    await surviving_waiter

    assert model.close_calls == 1
    assert session._closed


@pytest.mark.asyncio
async def test_close_sets_closing_before_cleanup_task_runs(monkeypatch):
    model = _DummyModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent"), None)
    release_cleanup = asyncio.Event()
    original_cleanup = session._cleanup

    async def delayed_cleanup() -> None:
        await release_cleanup.wait()
        await original_cleanup()

    monkeypatch.setattr(session, "_cleanup", delayed_cleanup)
    close_task = asyncio.create_task(session.close())
    await asyncio.sleep(0)

    try:
        assert session._cleanup_task is not None
        assert session._closing

        await session.on_event(
            RealtimeModelInputAudioTranscriptionCompletedEvent(
                item_id="late-item",
                transcript="late transcript",
            )
        )

        assert session._history == []
        assert session._event_queue.empty()
    finally:
        release_cleanup.set()
        await close_task

    assert session._closed


@pytest.mark.asyncio
async def test_tracked_task_reentering_active_cleanup_does_not_create_wait_cycle():
    class CountingCloseModel(_DummyModel):
        def __init__(self) -> None:
            super().__init__()
            self.close_calls = 0

        async def close(self):
            self.close_calls += 1

    model = CountingCloseModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent"), None)
    task_started = asyncio.Event()
    close_reentered = asyncio.Event()

    async def close_during_cancellation() -> None:
        task_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            close_reentered.set()
            await session.close()

    tracked = asyncio.create_task(close_during_cancellation())
    session._tool_call_tasks.add(tracked)
    tracked.add_done_callback(session._on_tool_call_task_done)
    await task_started.wait()

    await asyncio.wait_for(session.close(), timeout=0.5)

    assert close_reentered.is_set()
    assert tracked.cancelled()
    assert model.close_calls == 1
    assert session._closed
    assert tracked not in session._tool_call_tasks


@pytest.mark.asyncio
async def test_tracked_task_can_start_cleanup_without_self_await():
    class CountingCloseModel(_DummyModel):
        def __init__(self) -> None:
            super().__init__()
            self.close_calls = 0

        async def close(self):
            self.close_calls += 1

    model = CountingCloseModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent"), None)
    close_started = asyncio.Event()
    tracked_finally_ran = asyncio.Event()

    async def close_from_tracked_task() -> None:
        close_started.set()
        try:
            await session.close()
        finally:
            tracked_finally_ran.set()

    tracked = asyncio.create_task(close_from_tracked_task())
    session._tool_call_tasks.add(tracked)
    tracked.add_done_callback(session._on_tool_call_task_done)
    await close_started.wait()

    cleanup_task = session._cleanup_task
    assert cleanup_task is not None
    await asyncio.shield(cleanup_task)
    result = (await asyncio.gather(tracked, return_exceptions=True))[0]

    assert isinstance(result, asyncio.CancelledError)
    assert tracked_finally_ran.is_set()
    assert model.close_calls == 1
    assert session._closed
    assert tracked not in session._tool_call_tasks


@pytest.mark.asyncio
async def test_late_tool_completion_stays_tracked_and_cannot_send_after_close(monkeypatch):
    monkeypatch.setattr(
        "agents.realtime.session._BACKGROUND_TASK_CANCEL_GRACE_SECONDS",
        0.01,
    )
    tool_started = asyncio.Event()
    cancellation_seen = asyncio.Event()
    release_tool = asyncio.Event()

    @function_tool
    async def cancellation_resistant_tool() -> str:
        tool_started.set()
        try:
            await asyncio.Event().wait()
            return "unreachable output"
        except asyncio.CancelledError:
            cancellation_seen.set()
            await release_tool.wait()
            return "late output"

    model = _DummyModel()
    agent = RealtimeAgent(name="agent", tools=[cancellation_resistant_tool])
    session = RealtimeSession(model, agent, None)
    await session.on_event(
        RealtimeModelToolCallEvent(
            name=cancellation_resistant_tool.name,
            call_id="late-call",
            arguments="{}",
        )
    )
    await tool_started.wait()
    tracked = next(iter(session._tool_call_tasks))

    await session.close()

    assert cancellation_seen.is_set()
    assert session._closed
    assert tracked in session._tool_call_tasks
    assert not any(isinstance(event, RealtimeModelSendToolOutput) for event in model.events)

    release_tool.set()
    await tracked
    await asyncio.sleep(0)

    assert tracked not in session._tool_call_tasks
    assert session._stored_exception is None
    assert not any(isinstance(event, RealtimeModelSendToolOutput) for event in model.events)


@pytest.mark.asyncio
async def test_in_flight_model_event_cannot_enqueue_work_after_close(monkeypatch):
    model = _DummyModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent"), None)
    put_started = asyncio.Event()
    release_put = asyncio.Event()
    original_put_event = session._put_event

    async def blocked_put_event(event):
        put_started.set()
        await release_put.wait()
        return await original_put_event(event)

    monkeypatch.setattr(session, "_put_event", blocked_put_event)
    event_task = asyncio.create_task(
        session.on_event(
            RealtimeModelToolCallEvent(
                name="late-tool",
                call_id="late-event",
                arguments="{}",
            )
        )
    )
    await put_started.wait()

    await session.close()
    release_put.set()
    await event_task

    assert session._closed
    assert session._tool_call_tasks == set()


@pytest.mark.asyncio
async def test_model_event_cannot_mutate_history_after_raw_event_enqueue_and_close(monkeypatch):
    model = _DummyModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent"), None)
    raw_event_enqueued = asyncio.Event()
    release_raw_put = asyncio.Event()
    original_put_event = session._put_event

    async def blocked_put_event(event):
        was_enqueued = await original_put_event(event)
        if isinstance(event, RealtimeRawModelEvent):
            raw_event_enqueued.set()
            await release_raw_put.wait()
        return was_enqueued

    monkeypatch.setattr(session, "_put_event", blocked_put_event)
    event_task = asyncio.create_task(
        session.on_event(
            RealtimeModelInputAudioTranscriptionCompletedEvent(
                item_id="late-item",
                transcript="late transcript",
            )
        )
    )
    await raw_event_enqueued.wait()

    await session.close()
    release_raw_put.set()
    await event_task

    assert session._closed
    assert session._history == []


@pytest.mark.asyncio
async def test_handle_tool_call_handoff_invalid_result_raises():
    model = _DummyModel()
    target = RealtimeAgent(name="target")

    bad_handoff = Handoff(
        tool_name="switch",
        tool_description="",
        input_json_schema={},
        on_invoke_handoff=AsyncMock(return_value=123),  # invalid return
        input_filter=None,
        agent_name=target.name,
        is_enabled=True,
    )

    agent = RealtimeAgent(name="agent", handoffs=[bad_handoff])
    session = RealtimeSession(model, agent, None)

    with pytest.raises(UserError):
        await session._handle_tool_call(
            RealtimeModelToolCallEvent(name="switch", call_id="c1", arguments="{}")
        )


@pytest.mark.asyncio
async def test_handle_tool_call_rejects_ambiguous_function_handoff_name():
    model = _DummyModel()
    target = RealtimeAgent(name="billing")
    tool = function_tool(lambda: "ok", name_override="transfer_to_billing")
    handoff = Handoff(
        tool_name="transfer_to_billing",
        tool_description="Transfer to billing",
        input_json_schema={},
        on_invoke_handoff=AsyncMock(return_value=target),
        input_filter=None,
        agent_name=target.name,
        is_enabled=True,
    )
    agent = RealtimeAgent(name="agent", tools=[tool], handoffs=[handoff])
    session = RealtimeSession(model, agent, None)

    with pytest.raises(UserError, match="function tool and handoff"):
        await session._handle_tool_call(
            RealtimeModelToolCallEvent(
                name="transfer_to_billing",
                call_id="c1",
                arguments="{}",
            )
        )


@pytest.mark.asyncio
async def test_on_guardrail_task_done_emits_error_event():
    model = _DummyModel()
    agent = RealtimeAgent(name="agent")
    session = RealtimeSession(model, agent, None)

    async def failing_task():
        raise ValueError("task failed")

    task = asyncio.create_task(failing_task())
    # Wait for it to finish so exception() is available
    try:
        await task
    except Exception:  # noqa: S110
        pass

    session._on_guardrail_task_done(task, response_id="response_1")

    err = session._event_queue.get_nowait()
    assert isinstance(err, RealtimeError)


@pytest.mark.parametrize("state_name", ["_closing", "_closed"])
def test_put_event_nowait_skips_events_during_cleanup(state_name: str):
    session = RealtimeSession(_DummyModel(), RealtimeAgent(name="agent"), None)
    setattr(session, state_name, True)

    enqueued = session._put_event_nowait(
        RealtimeError(info=session._event_info, error={"message": "late error"})
    )

    assert not enqueued
    assert session._event_queue.empty()


@pytest.mark.parametrize(
    ("exception", "expected_message"),
    [
        (RuntimeError("tool failed"), "Tool call task failed"),
        (
            _PendingToolOutputSendError("call-1", RuntimeError("send failed")),
            "Could not confirm tool output delivery. Check what ran and whether the result "
            "arrived before starting over.",
        ),
    ],
)
@pytest.mark.asyncio
async def test_on_tool_call_task_done_emits_error_event_immediately(
    exception: Exception,
    expected_message: str,
):
    session = RealtimeSession(_DummyModel(), RealtimeAgent(name="agent"), None)

    async def failing_task() -> None:
        raise exception

    task = asyncio.create_task(failing_task())
    await asyncio.gather(task, return_exceptions=True)

    session._on_tool_call_task_done(task)

    err = session._event_queue.get_nowait()
    assert isinstance(err, RealtimeError)
    assert err.error["message"] == expected_message


@pytest.mark.asyncio
@pytest.mark.parametrize("state_name", [None, "_closing", "_closed"])
async def test_on_tool_call_task_done_clears_redacted_error_traceback(
    monkeypatch: pytest.MonkeyPatch,
    state_name: str | None,
) -> None:
    secret = "REALTIME_HANDOFF_TRACEBACK_SECRET"
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", False)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", True)
    session = RealtimeSession(_DummyModel(), RealtimeAgent(name="agent"), None)
    target = RealtimeAgent(name="target")

    async def on_handoff(_ctx: RunContextWrapper[Any], _input: int) -> None:
        pass  # pragma: no cover

    handoff_obj = realtime_handoff(target, on_handoff=on_handoff, input_type=int)

    async def failing_task() -> None:
        payload = f'"{secret}"'
        await handoff_obj.on_invoke_handoff(RunContextWrapper(None), payload)

    task = asyncio.create_task(failing_task())
    await asyncio.gather(task, return_exceptions=True)
    error = task.exception()
    assert isinstance(error, ModelBehaviorError)

    before = traceback.TracebackException.from_exception(error, capture_locals=True)
    assert secret in "".join(
        value for frame in before.stack for value in (frame.locals or {}).values()
    )

    if state_name is not None:
        setattr(session, state_name, True)
    session._on_tool_call_task_done(task)

    after = traceback.TracebackException.from_exception(error, capture_locals=True)
    assert secret not in "".join(
        value for frame in after.stack for value in (frame.locals or {}).values()
    )
    if state_name is None:
        assert session._stored_exception is error
        event = session._event_queue.get_nowait()
        assert isinstance(event, RealtimeError)
        assert secret not in event.error["message"]
    else:
        assert session._stored_exception is None
        assert session._event_queue.empty()


def _realtime_sdk_traceback_frame_locals(error: BaseException) -> list[dict[str, Any]]:
    agents_source = (Path(__file__).parents[2] / "src" / "agents").resolve()
    frame_locals: list[dict[str, Any]] = []
    traceback_object = error.__traceback__
    while traceback_object is not None:
        if (
            Path(traceback_object.tb_frame.f_code.co_filename)
            .resolve()
            .is_relative_to(agents_source)
        ):
            frame_locals.append(traceback_object.tb_frame.f_locals)
        traceback_object = traceback_object.tb_next
    return frame_locals


@pytest.mark.asyncio
async def test_synchronous_realtime_handoff_clears_redacted_error_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload_secret = "SYNCHRONOUS_REALTIME_HANDOFF_TRACEBACK_SECRET"
    schema_secret = "SYNCHRONOUS_REALTIME_HANDOFF_SCHEMA_SECRET_4207"
    sensitive_input_type = cast(
        type[Any],
        Literal["SYNCHRONOUS_REALTIME_HANDOFF_SCHEMA_SECRET_4207"],
    )
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", False)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", True)
    target = RealtimeAgent(name="target")

    async def on_handoff(_ctx: RunContextWrapper[Any], _input: Any) -> None:
        pass  # pragma: no cover

    handoff_obj = realtime_handoff(
        target,
        on_handoff=on_handoff,
        input_type=sensitive_input_type,
    )
    agent = RealtimeAgent(name="agent", handoffs=[handoff_obj])
    session = RealtimeSession(
        _DummyModel(),
        agent,
        None,
        run_config={"async_tool_calls": False},
    )
    event = RealtimeModelToolCallEvent(
        name=handoff_obj.tool_name,
        call_id="call-1",
        arguments=f'"{payload_secret}"',
    )

    with pytest.raises(ModelBehaviorError) as exc_info:
        await session.on_event(event)

    error = exc_info.value
    traceback_exception = traceback.TracebackException.from_exception(error, capture_locals=True)
    agents_source = (Path(__file__).parents[2] / "src" / "agents").resolve()
    sdk_frames = [
        frame
        for frame in traceback_exception.stack
        if Path(frame.filename).resolve().is_relative_to(agents_source)
    ]
    assert sdk_frames
    assert payload_secret not in "".join(
        value for frame in sdk_frames for value in (frame.locals or {}).values()
    )
    assert schema_secret not in "".join(
        value for frame in sdk_frames for value in (frame.locals or {}).values()
    )
    actual_frame_locals = _realtime_sdk_traceback_frame_locals(error)
    assert actual_frame_locals
    assert all(
        value is not session and value is not event
        for frame in actual_frame_locals
        for value in frame.values()
    )
    assert payload_secret not in str(error)
    assert schema_secret not in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.asyncio
async def test_async_realtime_handoff_detaches_session_from_redacted_error_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "ASYNCHRONOUS_REALTIME_HANDOFF_TRACEBACK_SECRET"
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", False)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", True)
    target = RealtimeAgent(name="target")

    async def on_handoff(_ctx: RunContextWrapper[Any], _input: int) -> None:
        pass  # pragma: no cover

    handoff_obj = realtime_handoff(target, on_handoff=on_handoff, input_type=int)
    agent = RealtimeAgent(name="agent", handoffs=[handoff_obj])
    session = RealtimeSession(_DummyModel(), agent, None)
    event = RealtimeModelToolCallEvent(
        name=handoff_obj.tool_name,
        call_id="call-1",
        arguments=f'"{secret}"',
    )
    event_iterator = session.__aiter__()

    await session.on_event(event)
    raw_event = await anext(event_iterator)
    assert isinstance(raw_event, RealtimeRawModelEvent)

    for _ in range(20):
        if session._stored_exception is not None:
            break
        await asyncio.sleep(0)
    assert isinstance(session._stored_exception, ModelBehaviorError)

    with pytest.raises(ModelBehaviorError) as exc_info:
        await anext(event_iterator)

    error = exc_info.value
    traceback_exception = traceback.TracebackException.from_exception(error, capture_locals=True)
    agents_source = (Path(__file__).parents[2] / "src" / "agents").resolve()
    sdk_frames = [
        frame
        for frame in traceback_exception.stack
        if Path(frame.filename).resolve().is_relative_to(agents_source)
    ]
    assert sdk_frames
    assert secret not in "".join(
        value for frame in sdk_frames for value in (frame.locals or {}).values()
    )
    actual_frame_locals = _realtime_sdk_traceback_frame_locals(error)
    assert actual_frame_locals
    assert all(session is not value for frame in actual_frame_locals for value in frame.values())
    assert secret not in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.asyncio
async def test_synchronous_realtime_handoff_preserves_diagnostic_traceback_locals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "SYNCHRONOUS_REALTIME_HANDOFF_DIAGNOSTIC_SECRET"
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", False)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", False)
    target = RealtimeAgent(name="target")

    async def on_handoff(_ctx: RunContextWrapper[Any], _input: int) -> None:
        pass  # pragma: no cover

    handoff_obj = realtime_handoff(target, on_handoff=on_handoff, input_type=int)
    agent = RealtimeAgent(name="agent", handoffs=[handoff_obj])
    session = RealtimeSession(
        _DummyModel(),
        agent,
        None,
        run_config={"async_tool_calls": False},
    )
    event = RealtimeModelToolCallEvent(
        name=handoff_obj.tool_name,
        call_id="call-1",
        arguments=f'"{secret}"',
    )

    with pytest.raises(ModelBehaviorError) as exc_info:
        await session.on_event(event)

    error = exc_info.value
    assert secret in str(error)
    assert any(
        frame_locals.get("event") is event
        for frame_locals in _realtime_sdk_traceback_frame_locals(error)
    )


@pytest.mark.asyncio
async def test_get_handoffs_async_is_enabled(monkeypatch):
    # Agent includes both a direct Handoff and a RealtimeAgent (auto-converted)
    target = RealtimeAgent(name="target")
    other = RealtimeAgent(name="other")

    async def is_enabled(ctx, agent):
        return True

    # direct handoff with async is_enabled
    direct = Handoff(
        tool_name="to_target",
        tool_description="",
        input_json_schema={},
        on_invoke_handoff=AsyncMock(return_value=target),
        input_filter=None,
        agent_name=target.name,
        is_enabled=is_enabled,
    )

    a = RealtimeAgent(name="a", handoffs=[direct, other])
    session = RealtimeSession(_DummyModel(), a, None)

    enabled = await RealtimeSession._get_handoffs(a, session._context_wrapper)
    # Both should be enabled
    assert len(enabled) == 2


@pytest.mark.parametrize(
    "boundary",
    [
        "resolve_dispatch_snapshot",
        "filter_enabled_dispatch_snapshot",
        "get_updated_model_settings",
    ],
)
@pytest.mark.asyncio
async def test_realtime_session_boundaries_cancel_cross_group_enablement_on_error(
    boundary: str,
) -> None:
    agent, handoff_cancelled, handoff_finished = _agent_with_cross_group_enablement_failure()
    session = RealtimeSession(_DummyModel(), agent, None)

    with pytest.raises(RuntimeError, match="tool enablement failed"):
        if boundary == "resolve_dispatch_snapshot":
            await session._resolve_dispatch_snapshot(agent, None)
        elif boundary == "filter_enabled_dispatch_snapshot":
            settings = cast(
                RealtimeSessionModelSettings,
                {"tools": agent.tools, "handoffs": agent.handoffs},
            )
            snapshot = session._dispatch_snapshot_from_settings(agent, settings)
            await session._filter_enabled_dispatch_snapshot(snapshot)
        else:
            await session._get_updated_model_settings_from_agent(None, agent)

    assert handoff_cancelled.is_set()
    assert handoff_finished.is_set()


@pytest.mark.asyncio
async def test_updated_model_settings_ignores_disabled_handoff_name_conflict():
    tool = function_tool(lambda: "ok", name_override="transfer_to_billing")
    disabled_handoff = Handoff(
        tool_name="transfer_to_billing",
        tool_description="Transfer to billing",
        input_json_schema={},
        on_invoke_handoff=AsyncMock(return_value=RealtimeAgent(name="billing")),
        input_filter=None,
        agent_name="billing",
        is_enabled=False,
    )
    agent = RealtimeAgent(name="agent", tools=[tool], handoffs=[disabled_handoff])
    session = RealtimeSession(_DummyModel(), agent, None)

    settings = await session._get_updated_model_settings_from_agent(None, agent)

    assert settings["tools"] == [tool]
    assert settings["handoffs"] == []


@pytest.mark.asyncio
async def test_updated_model_settings_does_not_reevaluate_agent_handoff_without_override():
    call_count = 0

    async def is_enabled(ctx: RunContextWrapper[Any], agent_arg: RealtimeAgent[Any]) -> bool:
        nonlocal call_count
        call_count += 1
        return call_count == 1

    handoff = _disabled_billing_handoff(is_enabled=is_enabled)
    agent = RealtimeAgent(name="agent", handoffs=[handoff])
    session = RealtimeSession(_DummyModel(), agent, None)

    settings = await session._get_updated_model_settings_from_agent(
        {"voice": "verse"},
        agent,
    )

    assert settings["handoffs"] == [handoff]
    assert call_count == 1


@pytest.mark.asyncio
async def test_updated_model_settings_validates_final_tool_names_after_overrides():
    agent_tool = function_tool(lambda: "ok", name_override="transfer_to_billing")
    agent_handoff = Handoff(
        tool_name="transfer_to_billing",
        tool_description="Transfer to billing",
        input_json_schema={},
        on_invoke_handoff=AsyncMock(return_value=RealtimeAgent(name="billing")),
        input_filter=None,
        agent_name="billing",
        is_enabled=True,
    )
    override_tool = function_tool(lambda: "ok", name_override="lookup_account")
    agent = RealtimeAgent(name="agent", tools=[agent_tool], handoffs=[agent_handoff])
    session = RealtimeSession(_DummyModel(), agent, None)

    settings = await session._get_updated_model_settings_from_agent(
        {"tools": [override_tool], "handoffs": []},
        agent,
    )

    assert settings["tools"] == [override_tool]
    assert settings["handoffs"] == []


@pytest.mark.asyncio
async def test_updated_model_settings_filters_disabled_override_handoff_name_conflict():
    tool = function_tool(lambda: "ok", name_override="transfer_to_billing")
    disabled_handoff = _disabled_billing_handoff()
    agent = RealtimeAgent(name="agent", tools=[tool])
    session = RealtimeSession(_DummyModel(), agent, None)

    settings = await session._get_updated_model_settings_from_agent(
        {"handoffs": [disabled_handoff]},
        agent,
    )

    assert settings["tools"] == [tool]
    assert settings["handoffs"] == []


@pytest.mark.asyncio
async def test_updated_model_settings_filters_disabled_override_tool_name_conflict():
    disabled_tool = _disabled_billing_tool()
    handoff = _disabled_billing_handoff(is_enabled=True)
    agent = RealtimeAgent(name="agent", handoffs=[handoff])
    session = RealtimeSession(_DummyModel(), agent, None)

    settings = await session._get_updated_model_settings_from_agent(
        {"tools": [disabled_tool]},
        agent,
    )

    assert settings["tools"] == []
    assert settings["handoffs"] == [handoff]


@pytest.mark.asyncio
async def test_updated_model_settings_evaluates_override_handoff_is_enabled_callable():
    tool = function_tool(lambda: "ok", name_override="transfer_to_billing")
    calls: list[tuple[RunContextWrapper[Any], RealtimeAgent[Any]]] = []

    async def is_enabled(ctx: RunContextWrapper[Any], agent_arg: RealtimeAgent[Any]) -> bool:
        calls.append((ctx, agent_arg))
        return False

    disabled_handoff = _disabled_billing_handoff(is_enabled=is_enabled)
    agent = RealtimeAgent(name="agent", tools=[tool])
    session = RealtimeSession(_DummyModel(), agent, {"account_id": "acct_123"})

    settings = await session._get_updated_model_settings_from_agent(
        {"handoffs": [disabled_handoff]},
        agent,
    )

    assert settings["handoffs"] == []
    assert calls == [(session._context_wrapper, agent)]


@pytest.mark.asyncio
async def test_updated_model_settings_evaluates_override_tool_is_enabled_callable():
    calls: list[tuple[RunContextWrapper[Any], RealtimeAgent[Any]]] = []

    async def is_enabled(ctx: RunContextWrapper[Any], agent_arg: RealtimeAgent[Any]) -> bool:
        calls.append((ctx, agent_arg))
        return False

    disabled_tool = _disabled_billing_tool(is_enabled=is_enabled)
    agent = RealtimeAgent(name="agent")
    session = RealtimeSession(_DummyModel(), agent, {"account_id": "acct_123"})

    settings = await session._get_updated_model_settings_from_agent(
        {"tools": [disabled_tool]},
        agent,
    )

    assert settings["tools"] == []
    assert calls == [(session._context_wrapper, agent)]


@pytest.mark.asyncio
async def test_aenter_filters_disabled_override_handoff_name_conflict():
    model = _DummyModel()
    tool = function_tool(lambda: "ok", name_override="transfer_to_billing")
    agent = RealtimeAgent(name="agent", tools=[tool])
    session = RealtimeSession(
        model,
        agent,
        None,
        model_config={"initial_model_settings": {"handoffs": [_disabled_billing_handoff()]}},
    )

    await session.__aenter__()

    assert model.connect_options is not None
    initial_settings = model.connect_options["initial_model_settings"]
    assert initial_settings["tools"] == [tool]
    assert initial_settings["handoffs"] == []

    await session.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_aenter_filters_disabled_override_tool_name_conflict():
    model = _DummyModel()
    disabled_tool = _disabled_billing_tool()
    agent = RealtimeAgent(
        name="agent",
        handoffs=[_disabled_billing_handoff(is_enabled=True)],
    )
    session = RealtimeSession(
        model,
        agent,
        None,
        model_config={"initial_model_settings": {"tools": [disabled_tool]}},
    )

    await session.__aenter__()

    assert model.connect_options is not None
    initial_settings = model.connect_options["initial_model_settings"]
    assert initial_settings["tools"] == []
    assert [handoff.tool_name for handoff in initial_settings["handoffs"]] == [
        "transfer_to_billing"
    ]

    await session.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_aenter_validates_initial_model_settings_before_listener_registration():
    model = _DummyModel()
    tool = function_tool(lambda: "ok", name_override="transfer_to_billing")
    handoff = Handoff(
        tool_name="transfer_to_billing",
        tool_description="Transfer to billing",
        input_json_schema={},
        on_invoke_handoff=AsyncMock(return_value=RealtimeAgent(name="billing")),
        input_filter=None,
        agent_name="billing",
        is_enabled=True,
    )
    agent = RealtimeAgent(name="agent", tools=[tool], handoffs=[handoff])
    session = RealtimeSession(model, agent, None)

    with pytest.raises(UserError, match="Duplicate Realtime tool"):
        await session.__aenter__()

    assert model.listeners == ()


@pytest.mark.parametrize(
    "exc",
    [RuntimeError("connect failed"), asyncio.CancelledError()],
    ids=["runtime-error", "cancelled-error"],
)
@pytest.mark.asyncio
async def test_aenter_removes_listener_when_connect_fails(exc: BaseException):
    model = _FailingConnectModel(exc)
    agent = RealtimeAgent(name="agent")
    session = RealtimeSession(model, agent, None)

    with pytest.raises(type(exc)):
        await session.__aenter__()

    assert model.connect_options is not None
    assert model.listeners == ()


@pytest.fixture
def mock_handoff():
    handoff = Mock(spec=Handoff)
    handoff.name = "test_handoff"
    return handoff


class TestEventHandling:
    """Test suite for event handling and transformation in RealtimeSession.on_event"""

    @pytest.mark.asyncio
    async def test_error_event_transformation(self, mock_model, mock_agent):
        """Test that error events are properly transformed and queued"""
        session = RealtimeSession(
            mock_model, mock_agent, None, run_config={"async_tool_calls": False}
        )

        error_event = RealtimeModelErrorEvent(error="Test error")

        await session.on_event(error_event)

        # Check that events were queued
        assert session._event_queue.qsize() == 2

        # First event should be raw model event
        raw_event = await session._event_queue.get()
        assert isinstance(raw_event, RealtimeRawModelEvent)
        assert raw_event.data == error_event

        # Second event should be transformed error event
        error_session_event = await session._event_queue.get()
        assert isinstance(error_session_event, RealtimeError)
        assert error_session_event.error == "Test error"

    @pytest.mark.asyncio
    async def test_audio_events_transformation(self, mock_model, mock_agent):
        """Test that audio-related events are properly transformed"""
        session = RealtimeSession(
            mock_model, mock_agent, None, run_config={"async_tool_calls": False}
        )

        # Test audio event
        audio_event = RealtimeModelAudioEvent(
            data=b"audio_data", response_id="resp_1", item_id="item_1", content_index=0
        )
        await session.on_event(audio_event)

        # Test audio interrupted event
        interrupted_event = RealtimeModelAudioInterruptedEvent(item_id="item_1", content_index=0)
        await session.on_event(interrupted_event)

        # Test audio done event
        done_event = RealtimeModelAudioDoneEvent(item_id="item_1", content_index=0)
        await session.on_event(done_event)

        # Should have 6 events total (2 per event: raw + transformed)
        assert session._event_queue.qsize() == 6

        # Check audio event transformation
        await session._event_queue.get()  # raw event
        audio_session_event = await session._event_queue.get()
        assert isinstance(audio_session_event, RealtimeAudio)
        assert audio_session_event.audio == audio_event

        # Check audio interrupted transformation
        await session._event_queue.get()  # raw event
        interrupted_session_event = await session._event_queue.get()
        assert isinstance(interrupted_session_event, RealtimeAudioInterrupted)

        # Check audio done transformation
        await session._event_queue.get()  # raw event
        done_session_event = await session._event_queue.get()
        assert isinstance(done_session_event, RealtimeAudioEnd)

    @pytest.mark.asyncio
    async def test_turn_events_transformation(self, mock_model, mock_agent):
        """Test that turn start/end events are properly transformed"""
        session = RealtimeSession(
            mock_model, mock_agent, None, run_config={"async_tool_calls": False}
        )

        # Test turn started event
        turn_started = RealtimeModelTurnStartedEvent()
        await session.on_event(turn_started)

        # Test turn ended event
        turn_ended = RealtimeModelTurnEndedEvent()
        await session.on_event(turn_ended)

        # Should have 4 events total (2 per event: raw + transformed)
        assert session._event_queue.qsize() == 4

        # Check turn started transformation
        await session._event_queue.get()  # raw event
        start_session_event = await session._event_queue.get()
        assert isinstance(start_session_event, RealtimeAgentStartEvent)
        assert start_session_event.agent == mock_agent

        # Check turn ended transformation
        await session._event_queue.get()  # raw event
        end_session_event = await session._event_queue.get()
        assert isinstance(end_session_event, RealtimeAgentEndEvent)
        assert end_session_event.agent == mock_agent

    @pytest.mark.asyncio
    async def test_usage_events_accumulate_in_session_context(self, mock_model, mock_agent):
        session = RealtimeSession(
            mock_model, mock_agent, None, run_config={"async_tool_calls": False}
        )

        first = RealtimeModelUsageEvent(
            usage=Usage(requests=1, input_tokens=10, output_tokens=4, total_tokens=14)
        )
        second = RealtimeModelUsageEvent(
            usage=Usage(requests=1, input_tokens=7, output_tokens=3, total_tokens=10)
        )

        await session.on_event(first)
        await session.on_event(second)

        assert session._event_queue.qsize() == 2
        first_raw = await session._event_queue.get()
        second_raw = await session._event_queue.get()
        assert isinstance(first_raw, RealtimeRawModelEvent)
        assert isinstance(second_raw, RealtimeRawModelEvent)
        assert first_raw.data is first
        assert second_raw.data is second
        assert first_raw.info.context.usage.requests == 2
        assert first_raw.info.context.usage.input_tokens == 17
        assert first_raw.info.context.usage.output_tokens == 7
        assert first_raw.info.context.usage.total_tokens == 24
        assert len(first_raw.info.context.usage.request_usage_entries) == 2

    @pytest.mark.asyncio
    async def test_ignored_events_only_generate_raw_events(self, mock_model, mock_agent):
        """Test that ignored events (transcript_delta, connection_status, other) only generate raw
        events"""
        session = RealtimeSession(mock_model, mock_agent, None)

        # Test transcript delta (should be ignored per TODO comment)
        transcript_event = RealtimeModelTranscriptDeltaEvent(
            item_id="item_1", delta="hello", response_id="resp_1"
        )
        await session.on_event(transcript_event)

        # Test connection status (should be ignored)
        connection_event = RealtimeModelConnectionStatusEvent(status="connected")
        await session.on_event(connection_event)

        # Test other event (should be ignored)
        other_event = RealtimeModelOtherEvent(data={"custom": "data"})
        await session.on_event(other_event)

        # Should only have 3 raw events (no transformed events)
        assert session._event_queue.qsize() == 3

        for _ in range(3):
            event = await session._event_queue.get()
            assert isinstance(event, RealtimeRawModelEvent)

    @pytest.mark.asyncio
    async def test_transient_disconnect_does_not_end_iteration(self, mock_model, mock_agent):
        """A reconnecting model can emit more events after a disconnected status."""
        session = RealtimeSession(mock_model, mock_agent, None)
        event_iterator = session.__aiter__()

        await session.on_event(RealtimeModelConnectionStatusEvent(status="disconnected"))
        disconnected = await anext(event_iterator)
        assert isinstance(disconnected, RealtimeRawModelEvent)

        next_event = asyncio.create_task(anext(event_iterator))
        await asyncio.sleep(0)
        assert not next_event.done()

        await session.on_event(RealtimeModelConnectionStatusEvent(status="connected"))
        connected = await asyncio.wait_for(next_event, timeout=1)
        assert isinstance(connected, RealtimeRawModelEvent)
        assert connected.data == RealtimeModelConnectionStatusEvent(status="connected")

        await event_iterator.aclose()

    @pytest.mark.asyncio
    async def test_end_of_stream_drains_events_then_ends_iteration(self, mock_model, mock_agent):
        """An explicit end-of-stream signal terminates only after queued events drain."""
        session = RealtimeSession(mock_model, mock_agent, None)
        event_iterator = session.__aiter__()

        await session.on_event(RealtimeModelConnectionStatusEvent(status="disconnected"))
        await session.on_event(RealtimeModelEndOfStreamEvent())

        disconnected = await anext(event_iterator)
        end_of_stream = await anext(event_iterator)
        assert isinstance(disconnected, RealtimeRawModelEvent)
        assert isinstance(end_of_stream, RealtimeRawModelEvent)
        assert isinstance(end_of_stream.data, RealtimeModelEndOfStreamEvent)

        with pytest.raises(StopAsyncIteration):
            await anext(event_iterator)

    @pytest.mark.asyncio
    async def test_function_call_event_triggers_tool_handling(self, mock_model, mock_agent):
        """Test that function_call events trigger tool call handling synchronously when disabled"""
        session = RealtimeSession(
            mock_model,
            mock_agent,
            None,
            run_config={"async_tool_calls": False},
        )

        # Create function call event
        function_call_event = RealtimeModelToolCallEvent(
            name="test_function", call_id="call_123", arguments='{"param": "value"}'
        )

        # We'll test the detailed tool handling in a separate test class
        # Here we just verify that it gets to the handler
        with pytest.MonkeyPatch().context() as m:
            handle_tool_call_mock = AsyncMock()
            m.setattr(session, "_handle_tool_call", handle_tool_call_mock)

            await session.on_event(function_call_event)

            # Should have called the tool handler
            handle_tool_call_mock.assert_called_once_with(
                function_call_event, agent_snapshot=mock_agent, update_order=ANY
            )

            # Should still have raw event
            assert session._event_queue.qsize() == 1
            raw_event = await session._event_queue.get()
            assert isinstance(raw_event, RealtimeRawModelEvent)
            assert raw_event.data == function_call_event

    @pytest.mark.asyncio
    async def test_function_call_event_runs_async_by_default(self, mock_model, mock_agent):
        """Function call handling should be scheduled asynchronously by default"""
        session = RealtimeSession(mock_model, mock_agent, None)

        function_call_event = RealtimeModelToolCallEvent(
            name="test_function",
            call_id="call_async",
            arguments='{"param": "value"}',
        )

        with pytest.MonkeyPatch().context() as m:
            handle_tool_call_mock = AsyncMock()
            m.setattr(session, "_handle_tool_call", handle_tool_call_mock)

            await session.on_event(function_call_event)

            # Let the background task run
            await asyncio.sleep(0)

            handle_tool_call_mock.assert_awaited_once_with(
                function_call_event, agent_snapshot=mock_agent, update_order=ANY
            )

        # Raw event still enqueued
        assert session._event_queue.qsize() == 1
        raw_event = await session._event_queue.get()
        assert isinstance(raw_event, RealtimeRawModelEvent)
        assert raw_event.data == function_call_event


# Test 3: Tool call execution flow (_handle_tool_call method)
class TestToolCallExecution:
    """Test suite for tool call execution flow in RealtimeSession._handle_tool_call"""

    @pytest.mark.asyncio
    async def test_function_tool_execution_success(
        self, mock_model, mock_agent, mock_function_tool
    ):
        """Test successful function tool execution"""
        # Set up agent to return our mock tool
        mock_agent.get_all_tools.return_value = [mock_function_tool]

        session = RealtimeSession(mock_model, mock_agent, None)

        # Create function call event
        tool_call_event = RealtimeModelToolCallEvent(
            name="test_function", call_id="call_123", arguments='{"param": "value"}'
        )

        await session._handle_tool_call(tool_call_event)

        # Verify the flow
        mock_agent.get_all_tools.assert_called_once()
        mock_function_tool.on_invoke_tool.assert_called_once()

        # Check the tool context was created correctly
        call_args = mock_function_tool.on_invoke_tool.call_args
        tool_context = call_args[0][0]
        assert isinstance(tool_context, ToolContext)
        assert tool_context.agent == mock_agent
        assert call_args[0][1] == '{"param": "value"}'

        # Verify tool output was sent to model
        assert len(mock_model.sent_tool_outputs) == 1
        sent_call, sent_output, start_response = mock_model.sent_tool_outputs[0]
        assert sent_call == tool_call_event
        assert sent_output == "function_result"
        assert start_response is True

        # Verify events were queued
        assert session._event_queue.qsize() == 2

        # Check tool start event
        tool_start_event = await session._event_queue.get()
        assert isinstance(tool_start_event, RealtimeToolStart)
        assert tool_start_event.tool == mock_function_tool
        assert tool_start_event.agent == mock_agent
        assert tool_start_event.arguments == '{"param": "value"}'
        assert tool_start_event.call_id == "call_123"

        # Check tool end event
        tool_end_event = await session._event_queue.get()
        assert isinstance(tool_end_event, RealtimeToolEnd)
        assert tool_end_event.tool == mock_function_tool
        assert tool_end_event.output == "function_result"
        assert tool_end_event.agent == mock_agent
        assert tool_end_event.arguments == '{"param": "value"}'
        assert tool_end_event.call_id == "call_123"

        for event in (tool_start_event, tool_end_event):
            reconstructed = type(event)(**vars(event))
            assert reconstructed == event
            assert reconstructed.call_id == event.call_id
            assert reconstructed.info is event.info
            assert replace(event, call_id=event.call_id).call_id == event.call_id
            assert replace(event).call_id is None

    @pytest.mark.asyncio
    async def test_concurrent_identical_tool_calls_preserve_distinct_call_ids(
        self, mock_model, mock_agent, mock_function_tool
    ):
        """Concurrent tool calls with identical arguments should preserve distinct call_ids."""
        mock_agent.get_all_tools.return_value = [mock_function_tool]

        call_a_started = asyncio.Event()
        call_b_finished = asyncio.Event()

        async def invoke_with_call_id(tool_ctx, _args):
            if tool_ctx.tool_call_id == "call_a":
                call_a_started.set()
                await call_b_finished.wait()
            else:
                await call_a_started.wait()
                call_b_finished.set()
            return f"result_for_{tool_ctx.tool_call_id}"

        mock_function_tool.on_invoke_tool = AsyncMock(side_effect=invoke_with_call_id)
        session = RealtimeSession(mock_model, mock_agent, None)

        await asyncio.gather(
            session._handle_tool_call(
                RealtimeModelToolCallEvent(
                    name="test_function", call_id="call_a", arguments='{"param": "same"}'
                )
            ),
            session._handle_tool_call(
                RealtimeModelToolCallEvent(
                    name="test_function", call_id="call_b", arguments='{"param": "same"}'
                )
            ),
        )

        events = []
        while not session._event_queue.empty():
            events.append(await session._event_queue.get())

        start_events = [ev for ev in events if isinstance(ev, RealtimeToolStart)]
        end_events = [ev for ev in events if isinstance(ev, RealtimeToolEnd)]
        assert {ev.call_id for ev in start_events} == {"call_a", "call_b"}
        assert {ev.call_id: ev.output for ev in end_events} == {
            "call_a": "result_for_call_a",
            "call_b": "result_for_call_b",
        }

    @pytest.mark.asyncio
    async def test_rejected_tool_call_preserves_call_id_on_tool_end(
        self, mock_model, mock_agent, mock_function_tool
    ):
        """Rejecting a pending tool call should preserve call_id on RealtimeToolEnd."""
        mock_function_tool.needs_approval = True
        mock_agent.get_all_tools.return_value = [mock_function_tool]
        session = RealtimeSession(mock_model, mock_agent, None)

        tool_call_event = RealtimeModelToolCallEvent(
            name="test_function", call_id="call_reject", arguments='{"param": "value"}'
        )
        await session._handle_tool_call(tool_call_event)
        await session.reject_tool_call(tool_call_event.call_id)

        events = []
        while not session._event_queue.empty():
            events.append(await session._event_queue.get())

        end_events = [ev for ev in events if isinstance(ev, RealtimeToolEnd)]
        assert len(end_events) == 1
        assert end_events[0].call_id == "call_reject"

    @pytest.mark.asyncio
    async def test_initial_settings_handoff_override_does_not_block_function_dispatch(
        self, mock_model
    ):
        tool = _named_function_tool("transfer_to_billing", "function ok")
        agent = RealtimeAgent(
            name="agent",
            tools=[tool],
            handoffs=[_disabled_billing_handoff(is_enabled=True)],
        )
        session = RealtimeSession(
            mock_model,
            agent,
            None,
            model_config={"initial_model_settings": {"handoffs": []}},
            run_config={"async_tool_calls": False},
        )

        await session.__aenter__()
        try:
            await session._handle_tool_call(
                RealtimeModelToolCallEvent(
                    name="transfer_to_billing",
                    call_id="call_initial_handoff_override",
                    arguments="{}",
                )
            )

            assert _sent_tool_output_strings(mock_model) == ["function ok"]
        finally:
            await session.__aexit__(None, None, None)

    @pytest.mark.asyncio
    async def test_initial_settings_function_tool_override_is_dispatchable(self, mock_model):
        override_tool = _named_function_tool("override_tool", "override ok")
        agent = RealtimeAgent(name="agent", tools=[], handoffs=[])
        session = RealtimeSession(
            mock_model,
            agent,
            None,
            model_config={"initial_model_settings": {"tools": [override_tool]}},
            run_config={"async_tool_calls": False},
        )

        await session.__aenter__()
        try:
            await session._handle_tool_call(
                RealtimeModelToolCallEvent(
                    name="override_tool",
                    call_id="call_initial_tool_override",
                    arguments="{}",
                )
            )

            assert _sent_tool_output_strings(mock_model) == ["override ok"]
        finally:
            await session.__aexit__(None, None, None)

    @pytest.mark.asyncio
    async def test_initial_settings_handoff_override_is_dispatchable(self, mock_model):
        target_agent = RealtimeAgent(name="billing", tools=[], handoffs=[])
        override_handoff = Handoff(
            tool_name="transfer_to_billing",
            tool_description="Transfer to billing",
            input_json_schema={},
            on_invoke_handoff=AsyncMock(return_value=target_agent),
            input_filter=None,
            agent_name=target_agent.name,
            is_enabled=True,
        )
        agent = RealtimeAgent(name="agent", tools=[], handoffs=[])
        session = RealtimeSession(
            mock_model,
            agent,
            None,
            model_config={"initial_model_settings": {"handoffs": [override_handoff]}},
            run_config={"async_tool_calls": False},
        )

        await session.__aenter__()
        try:
            await session._handle_tool_call(
                RealtimeModelToolCallEvent(
                    name="transfer_to_billing",
                    call_id="call_initial_handoff_override_dispatch",
                    arguments="{}",
                )
            )

            assert session._current_agent is target_agent
            assert _sent_tool_output_strings(mock_model) == [
                json.dumps({"assistant": target_agent.name})
            ]
            assert any(
                isinstance(event, RealtimeModelSendSessionUpdate)
                for event in mock_model.sent_events
            )
        finally:
            await session.__aexit__(None, None, None)

    @pytest.mark.asyncio
    async def test_initial_settings_same_name_function_tool_override_is_dispatched(
        self, mock_model
    ):
        agent_tool = _named_function_tool("shared_tool", "agent implementation")
        override_tool = _named_function_tool("shared_tool", "override implementation")
        agent = RealtimeAgent(name="agent", tools=[agent_tool], handoffs=[])
        session = RealtimeSession(
            mock_model,
            agent,
            None,
            model_config={"initial_model_settings": {"tools": [override_tool]}},
            run_config={"async_tool_calls": False},
        )

        await session.__aenter__()
        try:
            await session._handle_tool_call(
                RealtimeModelToolCallEvent(
                    name="shared_tool",
                    call_id="call_same_name_override",
                    arguments="{}",
                )
            )

            assert _sent_tool_output_strings(mock_model) == ["override implementation"]
        finally:
            await session.__aexit__(None, None, None)

    @pytest.mark.asyncio
    async def test_dispatch_rechecks_dynamic_function_tool_enablement(self, mock_model):
        enabled = True
        tool_calls: list[str] = []

        def is_enabled(
            _ctx: RunContextWrapper[Any],
            _agent: Any,
        ) -> bool:
            return enabled

        def dynamic_tool() -> str:
            tool_calls.append("called")
            return "should not run"

        tool = function_tool(
            dynamic_tool,
            name_override="dynamic_tool",
            is_enabled=is_enabled,
        )
        agent = RealtimeAgent(name="agent", tools=[tool], handoffs=[])
        session = RealtimeSession(
            mock_model,
            agent,
            None,
            run_config={"async_tool_calls": False},
        )

        await session.__aenter__()
        try:
            enabled = False

            await session._handle_tool_call(
                RealtimeModelToolCallEvent(
                    name="dynamic_tool",
                    call_id="call_dynamic_tool_disabled",
                    arguments="{}",
                )
            )

            assert tool_calls == []
            assert _sent_tool_output_strings(mock_model) == ["Tool dynamic_tool not found"]
        finally:
            await session.__aexit__(None, None, None)

    @pytest.mark.asyncio
    async def test_dispatch_rechecks_dynamic_handoff_enablement(self, mock_model):
        enabled = True

        def is_enabled(
            _ctx: RunContextWrapper[Any],
            _agent: Any,
        ) -> bool:
            return enabled

        target_agent = RealtimeAgent(name="target", tools=[], handoffs=[])
        on_invoke_handoff = AsyncMock(return_value=target_agent)
        handoff = Handoff(
            tool_name="transfer_to_target",
            tool_description="Transfer to target",
            input_json_schema={},
            on_invoke_handoff=on_invoke_handoff,
            input_filter=None,
            agent_name=target_agent.name,
            is_enabled=is_enabled,
        )
        agent = RealtimeAgent(name="agent", tools=[], handoffs=[handoff])
        session = RealtimeSession(
            mock_model,
            agent,
            None,
            run_config={"async_tool_calls": False},
        )

        await session.__aenter__()
        try:
            enabled = False

            await session._handle_tool_call(
                RealtimeModelToolCallEvent(
                    name="transfer_to_target",
                    call_id="call_dynamic_handoff_disabled",
                    arguments="{}",
                )
            )

            assert on_invoke_handoff.await_count == 0
            assert session._current_agent is agent
            assert _sent_tool_output_strings(mock_model) == ["Tool transfer_to_target not found"]
        finally:
            await session.__aexit__(None, None, None)

    @pytest.mark.asyncio
    async def test_async_tool_call_uses_event_initial_settings_dispatch_snapshot(
        self, mock_model, monkeypatch
    ):
        initial_tool = _named_function_tool("snapshot_tool", "initial implementation")
        replacement_tool = _named_function_tool("snapshot_tool", "replacement implementation")
        initial_agent = RealtimeAgent(name="initial", tools=[], handoffs=[])
        replacement_agent = RealtimeAgent(name="replacement", tools=[replacement_tool], handoffs=[])
        session = RealtimeSession(
            mock_model,
            initial_agent,
            None,
            model_config={"initial_model_settings": {"tools": [initial_tool]}},
        )
        tool_call_event = RealtimeModelToolCallEvent(
            name="snapshot_tool",
            call_id="call_async_snapshot",
            arguments="{}",
        )
        resolve_started = asyncio.Event()
        release_resolve = asyncio.Event()
        original_resolve_dispatch_snapshot = session._resolve_dispatch_snapshot

        async def gated_resolve_dispatch_snapshot(agent, dispatch_snapshot):
            resolve_started.set()
            await release_resolve.wait()
            return await original_resolve_dispatch_snapshot(agent, dispatch_snapshot)

        monkeypatch.setattr(
            session,
            "_resolve_dispatch_snapshot",
            gated_resolve_dispatch_snapshot,
        )

        await session.__aenter__()
        try:
            await session.on_event(tool_call_event)
            tool_call_tasks = list(session._tool_call_tasks)
            assert len(tool_call_tasks) == 1
            await asyncio.wait_for(resolve_started.wait(), timeout=1)

            await session.update_agent(replacement_agent)
            release_resolve.set()
            await asyncio.gather(*tool_call_tasks)

            assert _sent_tool_output_strings(mock_model) == ["initial implementation"]
        finally:
            release_resolve.set()
            await session.__aexit__(None, None, None)

    @pytest.mark.asyncio
    async def test_duplicate_function_tool_call_id_is_ignored(
        self, mock_model, mock_agent, mock_function_tool
    ):
        """Duplicate function call IDs should not re-run side-effecting tools."""
        mock_agent.get_all_tools.return_value = [mock_function_tool]
        session = RealtimeSession(mock_model, mock_agent, None)
        tool_call_event = RealtimeModelToolCallEvent(
            name="test_function", call_id="call_duplicate", arguments="{}"
        )

        await session._handle_tool_call(tool_call_event)
        await session._handle_tool_call(tool_call_event)

        mock_function_tool.on_invoke_tool.assert_called_once()
        assert len(mock_model.sent_tool_outputs) == 1

    @pytest.mark.asyncio
    async def test_function_tool_timeout_returns_result_message(self, mock_model, mock_agent):
        async def invoke_slow_tool(_ctx: ToolContext[Any], _arguments: str) -> str:
            await asyncio.sleep(0.2)
            return "done"

        timeout_tool = FunctionTool(
            name="slow_tool",
            description="slow",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=invoke_slow_tool,
            timeout_seconds=0.01,
        )
        mock_agent.get_all_tools.return_value = [timeout_tool]

        session = RealtimeSession(mock_model, mock_agent, None)
        tool_call_event = RealtimeModelToolCallEvent(
            name="slow_tool",
            call_id="call_timeout",
            arguments="{}",
        )

        await session._handle_tool_call(tool_call_event)

        assert len(mock_model.sent_tool_outputs) == 1
        sent_call, sent_output, start_response = mock_model.sent_tool_outputs[0]
        assert sent_call == tool_call_event
        assert start_response is True
        assert "timed out" in sent_output.lower()

    @pytest.mark.asyncio
    async def test_function_tool_timeout_raise_exception_propagates(self, mock_model, mock_agent):
        async def invoke_slow_tool(_ctx: ToolContext[Any], _arguments: str) -> str:
            await asyncio.sleep(0.2)
            return "done"

        timeout_tool = FunctionTool(
            name="slow_tool",
            description="slow",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=invoke_slow_tool,
            timeout_seconds=0.01,
            timeout_behavior="raise_exception",
        )
        mock_agent.get_all_tools.return_value = [timeout_tool]

        session = RealtimeSession(mock_model, mock_agent, None)
        tool_call_event = RealtimeModelToolCallEvent(
            name="slow_tool",
            call_id="call_timeout_raise",
            arguments="{}",
        )

        with pytest.raises(ToolTimeoutError, match="timed out"):
            await session._handle_tool_call(tool_call_event)

        assert len(mock_model.sent_tool_outputs) == 0
        assert session._event_queue.qsize() == 1

        tool_start_event = await session._event_queue.get()
        assert isinstance(tool_start_event, RealtimeToolStart)
        assert tool_start_event.tool == timeout_tool
        assert tool_start_event.arguments == "{}"

    @pytest.mark.asyncio
    async def test_function_tool_timeout_uses_async_error_function_result(
        self, mock_model, mock_agent
    ):
        async def invoke_slow_tool(_ctx: ToolContext[Any], _arguments: str) -> str:
            await asyncio.sleep(0.2)
            return "done"

        async def format_timeout_error(ctx: RunContextWrapper[Any], error: Exception) -> str:
            assert isinstance(error, ToolTimeoutError)
            assert isinstance(ctx, ToolContext)
            assert ctx.tool_name == "slow_tool"
            assert ctx.tool_call_id == "call_timeout_custom"
            return f"async-timeout:{error.tool_name}:{error.timeout_seconds:g}"

        timeout_tool = FunctionTool(
            name="slow_tool",
            description="slow",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=invoke_slow_tool,
            timeout_seconds=0.01,
            timeout_error_function=format_timeout_error,
        )
        mock_agent.get_all_tools.return_value = [timeout_tool]

        session = RealtimeSession(mock_model, mock_agent, None)
        tool_call_event = RealtimeModelToolCallEvent(
            name="slow_tool",
            call_id="call_timeout_custom",
            arguments="{}",
        )

        await session._handle_tool_call(tool_call_event)

        assert len(mock_model.sent_tool_outputs) == 1
        sent_call, sent_output, start_response = mock_model.sent_tool_outputs[0]
        assert sent_call == tool_call_event
        assert sent_output == "async-timeout:slow_tool:0.01"
        assert start_response is True

        assert session._event_queue.qsize() == 2
        await session._event_queue.get()
        tool_end_event = await session._event_queue.get()
        assert isinstance(tool_end_event, RealtimeToolEnd)
        assert tool_end_event.output == "async-timeout:slow_tool:0.01"

    @pytest.mark.asyncio
    async def test_function_call_event_timeout_raise_exception_enqueues_error(
        self, mock_model, mock_agent
    ):
        async def invoke_slow_tool(_ctx: ToolContext[Any], _arguments: str) -> str:
            await asyncio.sleep(0.2)
            return "done"

        timeout_tool = FunctionTool(
            name="slow_tool",
            description="slow",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=invoke_slow_tool,
            timeout_seconds=0.01,
            timeout_behavior="raise_exception",
        )
        mock_agent.get_all_tools.return_value = [timeout_tool]

        session = RealtimeSession(mock_model, mock_agent, None)
        tool_call_event = RealtimeModelToolCallEvent(
            name="slow_tool",
            call_id="call_timeout_async",
            arguments="{}",
        )

        await session.on_event(tool_call_event)

        tool_call_tasks = list(session._tool_call_tasks)
        assert len(tool_call_tasks) == 1
        await asyncio.gather(*tool_call_tasks, return_exceptions=True)

        assert isinstance(session._stored_exception, ToolTimeoutError)
        assert session._stored_exception.tool_name == "slow_tool"
        assert len(mock_model.sent_tool_outputs) == 0

        events = []
        while True:
            event = await asyncio.wait_for(session._event_queue.get(), timeout=1)
            events.append(event)
            if isinstance(event, RealtimeError):
                break

        assert any(
            isinstance(event, RealtimeRawModelEvent) and event.data == tool_call_event
            for event in events
        )
        assert any(isinstance(event, RealtimeToolStart) for event in events)

        error_event = next(event for event in events if isinstance(event, RealtimeError))
        assert error_event.error == {"message": "Tool call task failed"}

    @pytest.mark.asyncio
    async def test_function_tool_with_multiple_tools_available(self, mock_model, mock_agent):
        """Test function tool execution when multiple tools are available"""
        # Create multiple mock tools
        tool1 = _set_default_timeout_fields(Mock(spec=FunctionTool))
        tool1.name = "tool_one"
        tool1.on_invoke_tool = AsyncMock(return_value="result_one")
        tool1.needs_approval = False

        tool2 = _set_default_timeout_fields(Mock(spec=FunctionTool))
        tool2.name = "tool_two"
        tool2.on_invoke_tool = AsyncMock(return_value="result_two")
        tool2.needs_approval = False

        handoff = Mock(spec=Handoff)
        handoff.name = "handoff_tool"

        # Set up agent to return all tools
        mock_agent.get_all_tools.return_value = [tool1, tool2, handoff]

        session = RealtimeSession(mock_model, mock_agent, None)

        # Call tool_two
        tool_call_event = RealtimeModelToolCallEvent(
            name="tool_two", call_id="call_456", arguments='{"test": "data"}'
        )

        await session._handle_tool_call(tool_call_event)

        # Only tool2 should have been called
        tool1.on_invoke_tool.assert_not_called()
        tool2.on_invoke_tool.assert_called_once()

        # Verify correct result was sent
        sent_call, sent_output, _ = mock_model.sent_tool_outputs[0]
        assert sent_output == "result_two"

    @pytest.mark.asyncio
    async def test_handoff_tool_handling(self, mock_model):
        first_agent = RealtimeAgent(
            name="first_agent",
            instructions="first_agent_instructions",
            tools=[],
            handoffs=[],
        )
        second_agent = RealtimeAgent(
            name="second_agent",
            instructions="second_agent_instructions",
            tools=[],
            handoffs=[],
        )

        first_agent.handoffs = [second_agent]

        session = RealtimeSession(mock_model, first_agent, None)

        tool_call_event = RealtimeModelToolCallEvent(
            name=Handoff.default_tool_name(second_agent), call_id="call_789", arguments="{}"
        )

        await session._handle_tool_call(tool_call_event)

        # Should have sent session update and tool output
        assert len(mock_model.sent_events) >= 2

        # Should have sent handoff event
        assert session._event_queue.qsize() >= 1

        # Verify agent was updated
        assert session._current_agent == second_agent

    @pytest.mark.asyncio
    async def test_handoff_validation_failure_keeps_current_agent(self, mock_model):
        first_agent = RealtimeAgent(
            name="first_agent",
            instructions="first_agent_instructions",
            tools=[],
            handoffs=[],
        )
        invalid_agent = _agent_with_ambiguous_realtime_tools("invalid_agent")
        invalid_handoff = Handoff(
            tool_name="transfer_to_invalid_agent",
            tool_description="Transfer to invalid agent",
            input_json_schema={},
            on_invoke_handoff=AsyncMock(return_value=invalid_agent),
            input_filter=None,
            agent_name=invalid_agent.name,
            is_enabled=True,
        )
        first_agent.handoffs = [invalid_handoff]
        session = RealtimeSession(mock_model, first_agent, None)

        with pytest.raises(UserError, match="Duplicate Realtime tool"):
            await session._handle_tool_call(
                RealtimeModelToolCallEvent(
                    name=invalid_handoff.tool_name,
                    call_id="call_invalid",
                    arguments="{}",
                )
            )

        assert session._current_agent is first_agent
        assert mock_model.sent_events == ()
        assert mock_model.sent_tool_outputs == []
        assert "call_invalid" not in session._active_tool_invocations
        assert not session._context_wrapper._tool_invocations["call_invalid"].completed

    @pytest.mark.asyncio
    async def test_handoff_session_update_preserves_custom_voice(self, mock_model):
        custom_voice = {"id": "voice_test"}
        first_agent = RealtimeAgent(
            name="first_agent",
            instructions="first_agent_instructions",
            tools=[],
            handoffs=[],
        )
        second_agent = RealtimeAgent(
            name="second_agent",
            instructions="second_agent_instructions",
            tools=[],
            handoffs=[],
        )
        first_agent.handoffs = [second_agent]
        session = RealtimeSession(
            mock_model,
            first_agent,
            None,
            model_config={"initial_model_settings": {"voice": custom_voice}},
        )

        await session._handle_tool_call(
            RealtimeModelToolCallEvent(
                name=Handoff.default_tool_name(second_agent),
                call_id="call_789",
                arguments="{}",
            )
        )

        session_update_event = mock_model.sent_events[0]
        assert isinstance(session_update_event, RealtimeModelSendSessionUpdate)
        assert session_update_event.session_settings["voice"] == custom_voice
        assert mock_model.sent_events[1].start_response is True

    @pytest.mark.asyncio
    async def test_unknown_tool_handling(self, mock_model, mock_agent, mock_function_tool):
        """Test that unknown tools complete the model call without starting a response."""
        # Set up agent to return different tool than what's called
        mock_function_tool.name = "known_tool"
        mock_agent.get_all_tools.return_value = [mock_function_tool]

        session = RealtimeSession(mock_model, mock_agent, None)

        # Call unknown tool
        tool_call_event = RealtimeModelToolCallEvent(
            name="unknown_tool", call_id="call_unknown", arguments="{}"
        )

        await session._handle_tool_call(tool_call_event)

        # Should complete the model-visible tool call with an error output
        assert len(mock_model.sent_tool_outputs) == 1
        sent_call, sent_output, start_response = mock_model.sent_tool_outputs[0]
        assert sent_call == tool_call_event
        assert "Tool unknown_tool not found" in sent_output
        assert start_response is False

        # Should have emitted a RealtimeError event
        assert session._event_queue.qsize() >= 1
        error_event = await session._event_queue.get()
        assert isinstance(error_event, RealtimeError)
        assert "Tool unknown_tool not found" in error_event.error.get("message", "")

        # Should not have called any tools
        mock_function_tool.on_invoke_tool.assert_not_called()

    @pytest.mark.asyncio
    async def test_realtime_tool_contexts_share_session_tool_state(self, mock_model):
        """Realtime guardrails and callbacks receive the session-owned tool state."""
        observed_contexts: list[ToolContext[Any]] = []

        @tool_input_guardrail
        def capture_guardrail(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
            observed_contexts.append(data.context)
            return ToolGuardrailFunctionOutput.allow()

        async def invoke_tool(context: ToolContext[Any], _arguments: str) -> str:
            observed_contexts.append(context)
            return "ok"

        guarded_tool = FunctionTool(
            name="test_function",
            description="guarded",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=invoke_tool,
            tool_input_guardrails=[capture_guardrail],
        )
        agent = RealtimeAgent(name="agent", tools=[guarded_tool])
        session = RealtimeSession(mock_model, agent, None, run_config={"async_tool_calls": False})

        await session._handle_tool_call(
            RealtimeModelToolCallEvent(
                name="test_function",
                call_id="call_shared_context",
                arguments="{}",
            )
        )

        assert len(observed_contexts) == 2
        for context in observed_contexts:
            assert context._approvals is session._context_wrapper._approvals
            assert context._tool_invocations is session._context_wrapper._tool_invocations

    @pytest.mark.asyncio
    async def test_changed_realtime_call_id_fails_while_dispatch_resolution_is_pending(
        self, mock_model
    ) -> None:
        """Concurrent Realtime events compare identities before dispatch resolution awaits."""
        dispatch_started = asyncio.Event()
        release_dispatch = asyncio.Event()
        executed: list[str] = []

        async def invoke_tool(_ctx: ToolContext[Any], arguments: str) -> str:
            executed.append(arguments)
            return "ok"

        tool = FunctionTool(
            name="test_function",
            description="test",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=invoke_tool,
        )
        agent = RealtimeAgent(name="agent", tools=[tool])
        session = RealtimeSession(mock_model, agent, None, run_config={"async_tool_calls": False})
        original_resolver = session._resolve_dispatch_snapshot

        async def delayed_resolver(
            resolver_agent: RealtimeAgent[Any],
            dispatch_snapshot: Any,
        ) -> Any:
            dispatch_started.set()
            await release_dispatch.wait()
            return await original_resolver(resolver_agent, dispatch_snapshot)

        session._resolve_dispatch_snapshot = delayed_resolver  # type: ignore[assignment]
        first_event = RealtimeModelToolCallEvent(
            name="test_function",
            call_id="call_dispatch_pending",
            arguments='{"value":"safe"}',
        )
        first_task = asyncio.create_task(session._handle_tool_call(first_event))
        await dispatch_started.wait()

        changed_event = RealtimeModelToolCallEvent(
            name="test_function",
            call_id=first_event.call_id,
            arguments='{"value":"changed"}',
        )
        with pytest.raises(ModelBehaviorError, match="unique call ID"):
            await session._handle_tool_call(changed_event)

        release_dispatch.set()
        await first_task

        assert executed == ['{"value":"safe"}']

    @pytest.mark.parametrize(
        ("failure_stage", "error_type"),
        [
            ("dispatch", RuntimeError),
            ("dispatch", asyncio.CancelledError),
            ("enablement", RuntimeError),
            ("enablement", asyncio.CancelledError),
        ],
    )
    @pytest.mark.asyncio
    async def test_changed_realtime_call_id_fails_after_dispatch_await_failure(
        self,
        mock_model: Any,
        failure_stage: str,
        error_type: type[BaseException],
    ) -> None:
        """A failed dispatch await retains the provisional invocation identity."""
        invoke_tool = AsyncMock(return_value="ok")
        tool = FunctionTool(
            name="test_function",
            description="test",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=invoke_tool,
        )
        agent = RealtimeAgent(name="agent", tools=[tool])
        session = RealtimeSession(mock_model, agent, None, run_config={"async_tool_calls": False})
        stage_calls = 0

        async def fail_stage(*_args: Any, **_kwargs: Any) -> Any:
            nonlocal stage_calls
            stage_calls += 1
            raise error_type()

        if failure_stage == "dispatch":
            session._resolve_dispatch_snapshot = fail_stage  # type: ignore[method-assign]
        else:
            session._filter_enabled_dispatch_snapshot = fail_stage  # type: ignore[method-assign]

        first_event = RealtimeModelToolCallEvent(
            name="test_function",
            call_id="call_failed_dispatch",
            arguments='{"value":"safe"}',
        )
        with pytest.raises(error_type):
            await session._handle_tool_call(first_event)

        changed_event = RealtimeModelToolCallEvent(
            name=first_event.name,
            call_id=first_event.call_id,
            arguments='{"value":"changed"}',
        )
        with pytest.raises(ModelBehaviorError, match="unique call ID"):
            await session._handle_tool_call(changed_event)

        assert stage_calls == 1
        invoke_tool.assert_not_called()

    @pytest.mark.asyncio
    async def test_namespaced_realtime_call_rebinds_active_identity_after_resolution(
        self, mock_model
    ) -> None:
        """Resolved routing replaces the provisional identity before later awaits."""
        approval_started = asyncio.Event()
        release_approval = asyncio.Event()
        executed: list[str] = []

        async def needs_approval(_ctx: Any, _params: dict[str, Any], _call_id: str) -> bool:
            approval_started.set()
            await release_approval.wait()
            return False

        async def invoke_tool(_ctx: ToolContext[Any], arguments: str) -> str:
            executed.append(arguments)
            return "ok"

        namespaced_tool = tool_namespace(
            name="crm",
            description="CRM tools",
            tools=[
                FunctionTool(
                    name="lookup_account",
                    description="Look up an account.",
                    params_json_schema={"type": "object", "properties": {}},
                    on_invoke_tool=invoke_tool,
                    needs_approval=needs_approval,
                )
            ],
        )[0]
        agent = RealtimeAgent(name="agent", tools=[namespaced_tool])
        session = RealtimeSession(mock_model, agent, None, run_config={"async_tool_calls": False})
        event = RealtimeModelToolCallEvent(
            name="lookup_account",
            call_id="call_namespaced_active",
            arguments="{}",
        )
        first_task = asyncio.create_task(session._handle_tool_call(event))
        approval_wait = asyncio.create_task(approval_started.wait())
        done, _ = await asyncio.wait(
            {first_task, approval_wait},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if first_task in done:
            approval_wait.cancel()
            await first_task

        await session._handle_tool_call(event)
        with pytest.raises(ModelBehaviorError, match="unique call ID"):
            await session._handle_tool_call(
                RealtimeModelToolCallEvent(
                    name=event.name,
                    call_id=event.call_id,
                    arguments='{"changed":true}',
                )
            )

        release_approval.set()
        await first_task

        assert executed == ["{}"]

    @pytest.mark.asyncio
    async def test_changed_completed_non_approval_call_id_fails_before_execution(
        self, mock_model, mock_agent, mock_function_tool
    ):
        mock_agent.get_all_tools.return_value = [mock_function_tool]
        session = RealtimeSession(
            mock_model,
            mock_agent,
            None,
            run_config={"async_tool_calls": False},
        )
        first_call = RealtimeModelToolCallEvent(
            name="test_function", call_id="call-reused", arguments='{"value":"safe"}'
        )
        changed_call = RealtimeModelToolCallEvent(
            name="test_function", call_id="call-reused", arguments='{"value":"changed"}'
        )

        await session._handle_tool_call(first_call)
        with pytest.raises(ModelBehaviorError, match="unique call ID"):
            await session._handle_tool_call(changed_call)

        mock_function_tool.on_invoke_tool.assert_called_once()
        assert len(mock_model.sent_tool_outputs) == 1

    @pytest.mark.asyncio
    async def test_changed_completed_function_call_id_fails_for_handoff_role(self, mock_model):
        function_calls: list[str] = []

        async def invoke_function(_ctx: ToolContext[Any], _arguments: str) -> str:
            function_calls.append("function")
            return "function result"

        function_tool = FunctionTool(
            name="route",
            description="Run a function.",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=invoke_function,
        )
        function_agent = RealtimeAgent(name="function", tools=[function_tool])
        target = RealtimeAgent(name="target")
        route_name = Handoff.default_tool_name(target)
        function_tool.name = route_name
        handoff_agent = RealtimeAgent(name="handoff", handoffs=[target])
        session = RealtimeSession(
            mock_model,
            function_agent,
            None,
            run_config={"async_tool_calls": False},
        )
        event = RealtimeModelToolCallEvent(name=route_name, call_id="shared", arguments="{}")

        await session._handle_tool_call(event)
        with pytest.raises(ModelBehaviorError, match="unique call ID"):
            await session._handle_tool_call(event, agent_snapshot=handoff_agent)

        assert function_calls == ["function"]

    @pytest.mark.asyncio
    async def test_async_changed_completed_function_call_id_fails_for_handoff_role(
        self, mock_model
    ):
        function_calls: list[str] = []

        async def invoke_function(_ctx: ToolContext[Any], _arguments: str) -> str:
            function_calls.append("function")
            return "function result"

        function_tool = FunctionTool(
            name="route",
            description="Run a function.",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=invoke_function,
        )
        function_agent = RealtimeAgent(name="function", tools=[function_tool])
        target = RealtimeAgent(name="target")
        route_name = Handoff.default_tool_name(target)
        function_tool.name = route_name
        handoff_agent = RealtimeAgent(name="handoff", handoffs=[target])
        session = RealtimeSession(mock_model, function_agent, None)
        event = RealtimeModelToolCallEvent(name=route_name, call_id="shared", arguments="{}")

        await session.on_event(event)
        await asyncio.gather(*list(session._tool_call_tasks))
        session._current_agent = handoff_agent
        session._current_dispatch_snapshot = None
        await session.on_event(event)
        results = await asyncio.gather(
            *list(session._tool_call_tasks),
            return_exceptions=True,
        )

        assert any(isinstance(result, ModelBehaviorError) for result in results)
        assert function_calls == ["function"]

    @pytest.mark.parametrize(
        "failure",
        [RuntimeError("settings failed"), asyncio.CancelledError()],
        ids=["failure", "cancellation"],
    )
    @pytest.mark.asyncio
    async def test_exact_handoff_retry_after_settings_failure_does_not_repeat_callback(
        self,
        mock_model,
        failure: BaseException,
    ):
        target = RealtimeAgent(name="target")
        callback = AsyncMock(return_value=target)
        route = Handoff(
            tool_name="route",
            tool_description="Route to target.",
            input_json_schema={},
            on_invoke_handoff=callback,
            input_filter=None,
            agent_name=target.name,
            is_enabled=True,
        )
        agent = RealtimeAgent(name="source", handoffs=[route])
        session = RealtimeSession(
            mock_model,
            agent,
            None,
            run_config={"async_tool_calls": False},
        )
        event = RealtimeModelToolCallEvent(name="route", call_id="shared", arguments="{}")

        with patch.object(
            session,
            "_get_updated_model_settings_from_agent",
            AsyncMock(side_effect=failure),
        ):
            with pytest.raises(type(failure)):
                await session._handle_tool_call(event)

        with pytest.raises(ModelBehaviorError, match="already executed"):
            await session._handle_tool_call(event)

        callback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_empty_handoff_call_id_fails_before_callback(self, mock_model):
        target = RealtimeAgent(name="target")
        callback = AsyncMock(return_value=target)
        route = Handoff(
            tool_name="route",
            tool_description="Route to target.",
            input_json_schema={},
            on_invoke_handoff=callback,
            input_filter=None,
            agent_name=target.name,
            is_enabled=True,
        )
        agent = RealtimeAgent(name="source", handoffs=[route])
        session = RealtimeSession(mock_model, agent, None)

        with pytest.raises(ModelBehaviorError, match="non-empty string call ID"):
            await session._handle_tool_call(
                RealtimeModelToolCallEvent(name=route.tool_name, call_id="", arguments="{}")
            )

        callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_function_tool_exception_handling(
        self, mock_model, mock_agent, mock_function_tool
    ):
        """Test that exceptions in function tools are handled (currently they propagate)"""
        # Set up tool to raise exception
        mock_function_tool.on_invoke_tool.side_effect = ValueError("Tool error")
        mock_agent.get_all_tools.return_value = [mock_function_tool]

        session = RealtimeSession(mock_model, mock_agent, None)

        tool_call_event = RealtimeModelToolCallEvent(
            name="test_function", call_id="call_error", arguments="{}"
        )

        # Currently exceptions propagate (no error handling implemented)
        with pytest.raises(ValueError, match="Tool error"):
            await session._handle_tool_call(tool_call_event)

        # Tool start event should have been queued before the error
        assert session._event_queue.qsize() == 1
        tool_start_event = await session._event_queue.get()
        assert isinstance(tool_start_event, RealtimeToolStart)
        assert tool_start_event.arguments == "{}"

        # But no tool output should have been sent and no end event queued
        assert len(mock_model.sent_tool_outputs) == 0

    @pytest.mark.asyncio
    async def test_tool_call_with_complex_arguments(
        self, mock_model, mock_agent, mock_function_tool
    ):
        """Test tool call with complex JSON arguments"""
        mock_agent.get_all_tools.return_value = [mock_function_tool]

        session = RealtimeSession(mock_model, mock_agent, None)

        # Complex arguments
        complex_args = '{"nested": {"data": [1, 2, 3]}, "bool": true, "null": null}'

        tool_call_event = RealtimeModelToolCallEvent(
            name="test_function", call_id="call_complex", arguments=complex_args
        )

        await session._handle_tool_call(tool_call_event)

        # Verify arguments were passed correctly to tool
        call_args = mock_function_tool.on_invoke_tool.call_args
        assert call_args[0][1] == complex_args

        # Verify tool_start event includes arguments
        tool_start_event = await session._event_queue.get()
        assert isinstance(tool_start_event, RealtimeToolStart)
        assert tool_start_event.arguments == complex_args

        # Verify tool_end event includes arguments
        tool_end_event = await session._event_queue.get()
        assert isinstance(tool_end_event, RealtimeToolEnd)
        assert tool_end_event.arguments == complex_args

    @pytest.mark.asyncio
    async def test_tool_call_with_custom_call_id(self, mock_model, mock_agent, mock_function_tool):
        """Test that tool context receives correct call_id"""
        mock_agent.get_all_tools.return_value = [mock_function_tool]

        session = RealtimeSession(mock_model, mock_agent, None)

        custom_call_id = "custom_call_id_12345"

        tool_call_event = RealtimeModelToolCallEvent(
            name="test_function", call_id=custom_call_id, arguments="{}"
        )

        await session._handle_tool_call(tool_call_event)

        # Verify tool context was created with correct call_id
        call_args = mock_function_tool.on_invoke_tool.call_args
        tool_context = call_args[0][0]
        # The call_id is used internally in ToolContext.from_agent_context
        # We can't directly access it, but we can verify the context was created
        assert isinstance(tool_context, ToolContext)

    @pytest.mark.asyncio
    async def test_mixed_tool_types_filtering(self, mock_model, mock_agent):
        """Test that function tools and handoffs are properly separated"""
        # Create mixed tools
        func_tool1 = _set_default_timeout_fields(Mock(spec=FunctionTool))
        func_tool1.name = "func1"
        func_tool1.on_invoke_tool = AsyncMock(return_value="result1")
        func_tool1.needs_approval = False

        handoff1 = Mock(spec=Handoff)
        handoff1.name = "handoff1"

        func_tool2 = _set_default_timeout_fields(Mock(spec=FunctionTool))
        func_tool2.name = "func2"
        func_tool2.on_invoke_tool = AsyncMock(return_value="result2")
        func_tool2.needs_approval = False

        handoff2 = Mock(spec=Handoff)
        handoff2.name = "handoff2"

        # Add some other object that's neither (should be ignored)
        other_tool = Mock()
        other_tool.name = "other"

        all_tools = [func_tool1, handoff1, func_tool2, handoff2, other_tool]
        mock_agent.get_all_tools.return_value = all_tools

        session = RealtimeSession(mock_model, mock_agent, None)

        # Call a function tool
        tool_call_event = RealtimeModelToolCallEvent(
            name="func2", call_id="call_filtering", arguments="{}"
        )

        await session._handle_tool_call(tool_call_event)

        # Only func2 should have been called
        func_tool1.on_invoke_tool.assert_not_called()
        func_tool2.on_invoke_tool.assert_called_once()

        # Verify result
        sent_call, sent_output, _ = mock_model.sent_tool_outputs[0]
        assert sent_output == "result2"


class TestModelSettingsIntegration:
    """Test suite for model settings integration in RealtimeSession."""

    @pytest.mark.asyncio
    async def test_session_gets_model_settings_from_agent_during_connection(self):
        """Test that session properly gets model settings from agent during __aenter__."""
        # Create mock model that records the config passed to connect()
        mock_model = Mock(spec=RealtimeModel)
        mock_model.connect = AsyncMock()
        mock_model.add_listener = Mock()

        # Create agent with specific settings
        agent = Mock(spec=RealtimeAgent)
        agent.get_system_prompt = AsyncMock(return_value="Test agent instructions")
        agent.get_all_tools = AsyncMock(return_value=[{"type": "function", "name": "test_tool"}])
        agent.handoffs = []

        session = RealtimeSession(mock_model, agent, None)

        # Connect the session
        await session.__aenter__()

        # Verify model.connect was called with settings from agent
        mock_model.connect.assert_called_once()
        connect_config = mock_model.connect.call_args[0][0]

        initial_settings = connect_config["initial_model_settings"]
        assert initial_settings["instructions"] == "Test agent instructions"
        assert initial_settings["tools"] == [{"type": "function", "name": "test_tool"}]
        assert initial_settings["handoffs"] == []

        await session.__aexit__(None, None, None)

    @pytest.mark.asyncio
    async def test_model_config_overrides_model_settings_not_agent(self):
        """Test that initial_model_settings from model_config override model settings
        but not agent-derived settings."""
        mock_model = Mock(spec=RealtimeModel)
        mock_model.connect = AsyncMock()
        mock_model.add_listener = Mock()

        agent = Mock(spec=RealtimeAgent)
        agent.get_system_prompt = AsyncMock(return_value="Agent instructions")
        agent.get_all_tools = AsyncMock(return_value=[{"type": "function", "name": "agent_tool"}])
        agent.handoffs = []

        # Provide model config with settings
        model_config: RealtimeModelConfig = {
            "initial_model_settings": {
                "voice": "nova",
                "model_name": "gpt-4o-realtime",
            }
        }

        session = RealtimeSession(mock_model, agent, None, model_config=model_config)

        await session.__aenter__()

        # Verify model config settings were applied
        connect_config = mock_model.connect.call_args[0][0]
        initial_settings = connect_config["initial_model_settings"]

        # Agent-derived settings should come from agent
        assert initial_settings["instructions"] == "Agent instructions"
        assert initial_settings["tools"] == [{"type": "function", "name": "agent_tool"}]
        # Model config settings should be applied
        assert initial_settings["voice"] == "nova"
        assert initial_settings["model_name"] == "gpt-4o-realtime"

        await session.__aexit__(None, None, None)

    @pytest.mark.asyncio
    async def test_handoffs_are_included_in_model_settings(self):
        """Test that handoffs from agent are properly processed into model settings."""
        mock_model = Mock(spec=RealtimeModel)
        mock_model.connect = AsyncMock()
        mock_model.add_listener = Mock()

        # Create agent with handoffs
        agent = Mock(spec=RealtimeAgent)
        agent.get_system_prompt = AsyncMock(return_value="Agent with handoffs")
        agent.get_all_tools = AsyncMock(return_value=[])

        # Create a mock handoff
        handoff_agent = Mock(spec=RealtimeAgent)
        handoff_agent.name = "handoff_target"

        mock_handoff = Mock(spec=Handoff)
        mock_handoff.tool_name = "transfer_to_specialist"
        mock_handoff.is_enabled = True

        agent.handoffs = [handoff_agent]  # Agent handoff

        # Mock the _get_handoffs method since it's complex
        with pytest.MonkeyPatch().context() as m:

            async def mock_get_handoffs(cls, agent, context_wrapper):
                return [mock_handoff]

            m.setattr("agents.realtime.session.RealtimeSession._get_handoffs", mock_get_handoffs)

            session = RealtimeSession(mock_model, agent, None)

            await session.__aenter__()

            # Verify handoffs were included
            connect_config = mock_model.connect.call_args[0][0]
            initial_settings = connect_config["initial_model_settings"]

            assert initial_settings["handoffs"] == [mock_handoff]

            await session.__aexit__(None, None, None)


# Test: Model settings precedence
class TestModelSettingsPrecedence:
    """Test suite for model settings precedence in RealtimeSession"""

    @pytest.mark.asyncio
    async def test_model_settings_precedence_order(self):
        """Test that model settings follow correct precedence:
        run_config -> agent -> model_config"""

        # Create a test agent
        agent = RealtimeAgent(name="test_agent", instructions="agent_instructions")
        agent.handoffs = []

        # Mock the agent methods to return known values
        agent.get_system_prompt = AsyncMock(return_value="agent_system_prompt")  # type: ignore
        agent.get_all_tools = AsyncMock(return_value=[])  # type: ignore

        # Mock model
        mock_model = Mock(spec=RealtimeModel)
        mock_model.connect = AsyncMock()

        # Define settings at each level with different values
        run_config_settings: RealtimeSessionModelSettings = {
            "voice": "run_config_voice",
            "modalities": ["text"],
        }

        model_config_initial_settings: RealtimeSessionModelSettings = {
            "voice": "model_config_voice",  # Should override run_config
            "tool_choice": "auto",  # New setting not in run_config
        }

        run_config: RealtimeRunConfig = {"model_settings": run_config_settings}

        model_config: RealtimeModelConfig = {
            "initial_model_settings": model_config_initial_settings
        }

        # Create session with both configs
        session = RealtimeSession(
            model=mock_model,
            agent=agent,
            context=None,
            model_config=model_config,
            run_config=run_config,
        )

        # Mock the _get_handoffs method
        async def mock_get_handoffs(cls, agent, context_wrapper):
            return []

        with pytest.MonkeyPatch().context() as m:
            m.setattr("agents.realtime.session.RealtimeSession._get_handoffs", mock_get_handoffs)

            # Test the method directly
            model_settings = await session._get_updated_model_settings_from_agent(
                starting_settings=model_config_initial_settings, agent=agent
            )

            # Verify precedence order:
            # 1. Agent settings should always be set (highest precedence for these)
            assert model_settings["instructions"] == "agent_system_prompt"
            assert model_settings["tools"] == []
            assert model_settings["handoffs"] == []

            # 2. model_config settings should override run_config settings
            assert model_settings["voice"] == "model_config_voice"  # model_config wins

            # 3. run_config settings should be preserved when not overridden
            assert model_settings["modalities"] == ["text"]  # only in run_config

            # 4. model_config-only settings should be present
            assert model_settings["tool_choice"] == "auto"  # only in model_config

    @pytest.mark.asyncio
    async def test_model_settings_with_run_config_only(self):
        """Test that run_config model_settings are used when no model_config provided"""

        agent = RealtimeAgent(name="test_agent", instructions="test")
        agent.handoffs = []
        agent.get_system_prompt = AsyncMock(return_value="test_prompt")  # type: ignore
        agent.get_all_tools = AsyncMock(return_value=[])  # type: ignore

        mock_model = Mock(spec=RealtimeModel)

        run_config_settings: RealtimeSessionModelSettings = {
            "voice": "run_config_only_voice",
            "modalities": ["text", "audio"],
            "input_audio_format": "pcm16",
        }

        session = RealtimeSession(
            model=mock_model,
            agent=agent,
            context=None,
            model_config=None,  # No model config
            run_config={"model_settings": run_config_settings},
        )

        async def mock_get_handoffs(cls, agent, context_wrapper):
            return []

        with pytest.MonkeyPatch().context() as m:
            m.setattr("agents.realtime.session.RealtimeSession._get_handoffs", mock_get_handoffs)

            model_settings = await session._get_updated_model_settings_from_agent(
                starting_settings=None,  # No initial settings
                agent=agent,
            )

            # Agent settings should be present
            assert model_settings["instructions"] == "test_prompt"
            assert model_settings["tools"] == []
            assert model_settings["handoffs"] == []

            # All run_config settings should be preserved (no overrides)
            assert model_settings["voice"] == "run_config_only_voice"
            assert model_settings["modalities"] == ["text", "audio"]
            assert model_settings["input_audio_format"] == "pcm16"

    @pytest.mark.asyncio
    async def test_model_settings_with_model_config_only(self):
        """Test that model_config settings are used when no run_config model_settings"""

        agent = RealtimeAgent(name="test_agent", instructions="test")
        agent.handoffs = []
        agent.get_system_prompt = AsyncMock(return_value="test_prompt")  # type: ignore
        agent.get_all_tools = AsyncMock(return_value=[])  # type: ignore

        mock_model = Mock(spec=RealtimeModel)

        model_config_settings: RealtimeSessionModelSettings = {
            "voice": "model_config_only_voice",
            "tool_choice": "required",
            "output_audio_format": "g711_ulaw",
        }

        session = RealtimeSession(
            model=mock_model,
            agent=agent,
            context=None,
            model_config={"initial_model_settings": model_config_settings},
            run_config={},  # No model_settings in run_config
        )

        async def mock_get_handoffs(cls, agent, context_wrapper):
            return []

        with pytest.MonkeyPatch().context() as m:
            m.setattr("agents.realtime.session.RealtimeSession._get_handoffs", mock_get_handoffs)

            model_settings = await session._get_updated_model_settings_from_agent(
                starting_settings=model_config_settings, agent=agent
            )

            # Agent settings should be present
            assert model_settings["instructions"] == "test_prompt"
            assert model_settings["tools"] == []
            assert model_settings["handoffs"] == []

            # All model_config settings should be preserved
            assert model_settings["voice"] == "model_config_only_voice"
            assert model_settings["tool_choice"] == "required"
            assert model_settings["output_audio_format"] == "g711_ulaw"

    @pytest.mark.asyncio
    async def test_model_settings_preserve_initial_settings_on_updates(self):
        """Initial model settings should persist when we recompute settings for updates."""

        agent = RealtimeAgent(name="test_agent", instructions="test")
        agent.handoffs = []
        agent.get_system_prompt = AsyncMock(return_value="test_prompt")  # type: ignore
        agent.get_all_tools = AsyncMock(return_value=[])  # type: ignore

        mock_model = Mock(spec=RealtimeModel)

        initial_settings: RealtimeSessionModelSettings = {
            "voice": "initial_voice",
            "output_audio_format": "pcm16",
        }

        session = RealtimeSession(
            model=mock_model,
            agent=agent,
            context=None,
            model_config={"initial_model_settings": initial_settings},
            run_config={},
        )

        async def mock_get_handoffs(cls, agent, context_wrapper):
            return []

        with pytest.MonkeyPatch().context() as m:
            m.setattr(
                "agents.realtime.session.RealtimeSession._get_handoffs",
                mock_get_handoffs,
            )

            model_settings = await session._get_updated_model_settings_from_agent(
                starting_settings=None,
                agent=agent,
            )

        assert model_settings["voice"] == "initial_voice"
        assert model_settings["output_audio_format"] == "pcm16"


class TestUpdateAgentFunctionality:
    """Tests for update agent functionality in RealtimeSession"""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("newer_fails", [False, True])
    async def test_only_successful_update_supersedes_slow_preparation(
        self, mock_model, newer_fails
    ):
        started, release = asyncio.Event(), asyncio.Event()

        async def instructions(ctx, agent):
            started.set()
            await release.wait()
            return "slow"

        session = RealtimeSession(mock_model, RealtimeAgent(name="initial"), None)
        slow = asyncio.create_task(
            session.update_agent(RealtimeAgent(name="slow", instructions=instructions))
        )
        try:
            await started.wait()
            newer = RealtimeAgent(name="newer", instructions="newer")
            if newer_fails:

                async def reject(event):
                    mock_model.mark_session_update_unsent(event)
                    raise RuntimeError("send failed")

                with patch.object(mock_model, "send_event", reject):
                    with pytest.raises(RuntimeError, match="send failed"):
                        await session.update_agent(newer)
            else:
                await session.update_agent(newer)
        finally:
            release.set()
            await slow
        expected = "slow" if newer_fails else "newer"
        assert [event.session_settings["instructions"] for event in mock_model.sent_events] == [
            expected
        ]
        assert session._current_agent.name == expected

    @pytest.mark.asyncio
    async def test_independent_child_listener_can_queue_update(self, mock_model):
        # This reader starts inside send_event, but the writer never waits for delivery.
        prepared, release = asyncio.Event(), asyncio.Event()
        readers = []

        async def instructions(context, agent):
            prepared.set()
            return "last"

        last = RealtimeAgent(name="last", instructions=instructions)
        session = RealtimeSession(mock_model, RealtimeAgent(name="initial"), None)
        send = mock_model.send_event

        class Listener(RealtimeModelListener):
            async def on_event(self, event):
                try:
                    await session.update_agent(last)
                finally:
                    prepared.set()

        async def submit(message):
            if not readers:
                event = RealtimeModelConnectionStatusEvent(status="connected")
                readers.append(asyncio.create_task(Listener().on_event(event)))
                await release.wait()
            await send(message)

        with patch.object(mock_model, "send_event", submit):
            first = RealtimeAgent(name="first", instructions="first")
            update = asyncio.create_task(session.update_agent(first))
            try:
                await asyncio.wait_for(prepared.wait(), timeout=2)
                assert not readers[0].done()
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(update, *readers), timeout=2)
        assert session._current_agent is last
        assert [message.session_settings["instructions"] for message in mock_model.sent_events] == [
            "first",
            "last",
        ]

    @pytest.mark.asyncio
    async def test_inline_enablement_cannot_wait_on_its_sender(self, mock_model):
        # The SDK concurrently filters tools before invoking the selected function.
        errors = []

        async def enabled(context, agent):
            try:
                await session.update_agent(RealtimeAgent(name="nested"))
            except UserError as exc:
                errors.append(str(exc))
            return True

        @function_tool(is_enabled=enabled)
        def available() -> str:
            return "done"

        source = RealtimeAgent(name="source", tools=[available])
        session = RealtimeSession(mock_model, source, None, run_config={"async_tool_calls": False})
        send = mock_model.send_event

        async def submit(message):
            if isinstance(message, RealtimeModelSendSessionUpdate):
                await session.on_event(
                    RealtimeModelToolCallEvent(name="available", call_id="one", arguments="{}")
                )
            await send(message)

        target = RealtimeAgent(name="target")
        with patch.object(mock_model, "send_event", submit):
            await asyncio.wait_for(session.update_agent(target), timeout=2)
        assert session._current_agent is target
        assert errors and all("update_agent()" in error for error in errors)
        assert mock_model.sent_tool_outputs[0][1] == "done"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("approval", [False, True])
    async def test_sender_waiting_for_timed_inline_tool_rejects_reentry(self, mock_model, approval):
        # The SDK runs timed tools in a child task that the inline sender still awaits.
        errors = []

        @function_tool(timeout=5, needs_approval=approval)
        async def switch() -> str:
            try:
                await session.update_agent(RealtimeAgent(name="nested"))
            except UserError as exc:
                errors.append(str(exc))
            return "done"

        session = RealtimeSession(
            mock_model,
            RealtimeAgent(name="source", tools=[switch]),
            None,
            run_config={"async_tool_calls": False},
        )
        send = mock_model.send_event

        call = RealtimeModelToolCallEvent(name="switch", call_id="one", arguments="{}")
        if approval:
            await session.on_event(call)

        async def submit(message):
            if isinstance(message, RealtimeModelSendSessionUpdate):
                if approval:
                    await session.approve_tool_call(call.call_id)
                else:
                    await session.on_event(call)
            await send(message)

        target = RealtimeAgent(name="target")
        with patch.object(mock_model, "send_event", submit):
            await asyncio.wait_for(session.update_agent(target), timeout=2)
        assert session._current_agent is target
        assert len(errors) == 1 and "update_agent()" in errors[0]

    @pytest.mark.asyncio
    async def test_independent_child_call_owns_receipt_before_replay(self, mock_model):
        # The sender launches a child reader but does not await its completion.
        calls = []
        deliveries = []
        event = RealtimeModelToolCallEvent(name="shared", call_id="id", arguments='{"value": 1}')

        @function_tool
        def shared(value: int) -> str:
            calls.append(value)
            return "done"

        session = RealtimeSession(
            mock_model, RealtimeAgent(name="source"), None, run_config={"async_tool_calls": False}
        )
        send = mock_model.send_event

        async def submit(message):
            if isinstance(message, RealtimeModelSendSessionUpdate):
                deliveries.append(asyncio.create_task(session.on_event(event)))
                await asyncio.sleep(0)
                assert not deliveries[0].done()
            await send(message)

        with patch.object(mock_model, "send_event", submit):
            try:
                await session.update_agent(RealtimeAgent(name="target", tools=[shared]))
                with pytest.raises(ModelBehaviorError, match="different invocation"):
                    await session.on_event(replace(event, arguments='{"value": 2}'))
                await session.on_event(event)
                await asyncio.wait_for(deliveries[0], timeout=2)
            finally:
                for task in deliveries:
                    task.cancel()
                await asyncio.gather(*deliveries, return_exceptions=True)
        assert calls == [1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("explicit_start", [True, False])
    async def test_new_response_invalidates_feedback_before_submission_settles(
        self, mock_model, explicit_start
    ):
        # Hold both the previous guardrail and the settings write at independent boundaries.
        evaluating, finish, writing, drain = (asyncio.Event() for _ in range(4))

        async def check(context, agent, output):
            evaluating.set()
            await finish.wait()
            return GuardrailFunctionOutput(output_info={}, tripwire_triggered=True)

        source = RealtimeAgent(
            name="source", output_guardrails=[OutputGuardrail(guardrail_function=check)]
        )
        target = RealtimeAgent(name="target")
        session = RealtimeSession(
            mock_model,
            source,
            None,
            run_config={"guardrails_settings": {"debounce_text_length": 1}},
        )
        send = mock_model.send_event

        async def submit(message):
            if isinstance(message, RealtimeModelSendSessionUpdate):
                writing.set()
                await drain.wait()
            await send(message)

        with patch.object(mock_model, "send_event", submit):
            tasks = []
            try:
                await session.on_event(
                    RealtimeModelOutputTextDeltaEvent(item_id="old", response_id="old", delta="old")
                )
                await asyncio.wait_for(evaluating.wait(), timeout=2)
                await session.on_event(RealtimeModelTurnEndedEvent(response_id="old"))
                tasks.append(asyncio.create_task(session.update_agent(target)))
                await asyncio.wait_for(writing.wait(), timeout=2)
                event = (
                    RealtimeModelTurnStartedEvent(response_id="new")
                    if explicit_start
                    else RealtimeModelOutputTextDeltaEvent(
                        item_id="new", response_id="new", delta="new"
                    )
                )
                tasks.append(asyncio.create_task(session.on_event(event)))
                await asyncio.sleep(0)
                assert not tasks[-1].done()
                finish.set()
                await asyncio.wait_for(asyncio.gather(*session._guardrail_tasks), timeout=2)
                assert mock_model.sent_messages == []
            finally:
                finish.set()
                drain.set()
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
                await session.close()
        assert [event.agent async for event in session if event.type == "agent_start"] == (
            [target] if explicit_start else []
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("queued_sender", [False, True])
    async def test_turn_end_cannot_overtake_start_waiting_for_submission(
        self, mock_model, queued_sender
    ):
        # The end may arrive independently or inline from the next sender.
        session = RealtimeSession(mock_model, RealtimeAgent(name="source"), None)
        target = RealtimeAgent(name="target")
        end = RealtimeModelTurnEndedEvent(response_id="turn")
        readers = []

        async def submit(message):
            if readers:
                await session.on_event(end)
                return
            readers.append(
                asyncio.create_task(
                    session.on_event(RealtimeModelTurnStartedEvent(response_id="turn"))
                )
            )
            await asyncio.sleep(0)
            assert not readers[0].done()

        with patch.object(mock_model, "send_event", submit):
            try:
                if queued_sender:
                    await asyncio.wait_for(
                        asyncio.gather(
                            session.update_agent(target),
                            session.update_agent(RealtimeAgent(name="next")),
                        ),
                        timeout=2,
                    )
                else:
                    await session.update_agent(target)
                    await session.on_event(end)
            finally:
                await asyncio.wait_for(asyncio.gather(*readers), timeout=2)
        assert session._active_output_response_agent is None
        await session.close()
        assert [
            (event.type, event.agent)
            async for event in session
            if event.type in ("agent_start", "agent_end")
        ] == [("agent_start", target), ("agent_end", target)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("explicit_start", [True, False])
    async def test_response_during_submission_uses_replacement_guardrails(
        self, mock_model, explicit_start
    ):
        # A new response can arrive before the transport finishes its settings write.
        observed = []
        checked = asyncio.Event()

        def check(context, agent, output):
            observed.append(agent)
            checked.set()
            return GuardrailFunctionOutput(output_info={}, tripwire_triggered=False)

        target = RealtimeAgent(
            name="target", output_guardrails=[OutputGuardrail(guardrail_function=check)]
        )
        session = RealtimeSession(
            mock_model,
            RealtimeAgent(name="source"),
            None,
            run_config={"guardrails_settings": {"debounce_text_length": 1}},
        )
        delta = RealtimeModelTranscriptDeltaEvent(item_id="item", response_id="resp", delta="text")
        start = RealtimeModelTurnStartedEvent(response_id="resp")
        written, release = asyncio.Event(), asyncio.Event()

        async def submit(message):
            written.set()
            await release.wait()

        with patch.object(mock_model, "send_event", submit):
            update = asyncio.create_task(session.update_agent(target))
            tasks = [update]
            try:
                await asyncio.wait_for(written.wait(), timeout=2)
                tasks.append(
                    asyncio.create_task(session.on_event(start if explicit_start else delta))
                )
                await asyncio.sleep(0)
                assert not tasks[-1].done()
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
        await session.on_event(delta if explicit_start else start)
        await session.on_event(RealtimeModelTurnEndedEvent(response_id="resp"))
        await asyncio.wait_for(checked.wait(), timeout=2)
        await session.close()
        assert observed == [target]
        assert [
            event.agent async for event in session if event.type in ("agent_start", "agent_end")
        ] == [target, target]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel", [False, True])
    async def test_custom_model_unknown_update_closes_session(self, cancel):
        # The transport records the update before its completion await fails.
        sent = asyncio.Event()
        calls = []

        class CustomModel(_DummyModel):
            async def send_event(self, event):
                await super().send_event(event)
                if isinstance(event, RealtimeModelSendSessionUpdate):
                    sent.set()
                    if cancel:
                        await asyncio.Future()
                    raise OSError("unknown submission outcome")

        @function_tool
        def previous() -> str:
            calls.append("called")
            return "done"

        model = CustomModel()
        async with RealtimeSession(
            model,
            RealtimeAgent(name="initial", tools=[previous]),
            None,
            run_config={"async_tool_calls": False},
        ) as session:
            update = asyncio.create_task(session.update_agent(RealtimeAgent(name="next")))
            try:
                await asyncio.wait_for(sent.wait(), timeout=2)
                if cancel:
                    update.cancel()
                with pytest.raises(asyncio.CancelledError if cancel else OSError):
                    await update
                await session.on_event(
                    RealtimeModelToolCallEvent(name="previous", call_id="later", arguments="{}")
                )
                assert calls == []
            finally:
                update.cancel()
                await asyncio.gather(update, return_exceptions=True)
        assert model.close_calls == 1

    @pytest.mark.asyncio
    async def test_failed_update_keeps_previous_tool_route(self, mock_model):
        @function_tool(name_override="shared")
        def original() -> str:
            return "original"

        @function_tool(name_override="shared")
        def replacement() -> str:
            return "replacement"

        session = RealtimeSession(
            mock_model, RealtimeAgent(name="initial"), None, run_config={"async_tool_calls": False}
        )
        await session.update_agent(RealtimeAgent(name="first", tools=[original]))

        async def reject(event):
            mock_model.mark_session_update_unsent(event)
            raise RuntimeError("send failed")

        with patch.object(mock_model, "send_event", reject):
            with pytest.raises(RuntimeError, match="send failed"):
                await session.update_agent(RealtimeAgent(name="second", tools=[replacement]))
        await session.on_event(
            RealtimeModelToolCallEvent(name="shared", call_id="after", arguments="{}")
        )
        assert mock_model.sent_tool_outputs[0][1] == "original"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fail", [False, True])
    async def test_inline_calls_during_submission_use_last_committed_route(self, mock_model, fail):
        calls = []

        @function_tool(name_override="shared")
        def original() -> str:
            calls.append("original")
            return "original"

        @function_tool(name_override="shared")
        def replacement() -> str:
            calls.append("replacement")
            return "replacement"

        session = RealtimeSession(
            mock_model,
            RealtimeAgent(name="first", tools=[original]),
            None,
            run_config={"async_tool_calls": False},
        )
        send = mock_model.send_event

        async def emit_before_return(message):
            if isinstance(message, RealtimeModelSendSessionUpdate):
                for index in range(2):
                    await session.on_event(
                        RealtimeModelToolCallEvent(
                            name="shared", call_id=f"during_{index}", arguments="{}"
                        )
                    )
                    assert calls == ["original"] * (index + 1)
                if fail:
                    mock_model.mark_session_update_unsent(message)
                    raise RuntimeError("send failed")
            await send(message)

        with patch.object(mock_model, "send_event", emit_before_return):
            update = session.update_agent(RealtimeAgent(name="second", tools=[replacement]))
            if fail:
                with pytest.raises(RuntimeError, match="send failed"):
                    await update
            else:
                await update
        await session.on_event(
            RealtimeModelToolCallEvent(name="shared", call_id="after", arguments="{}")
        )
        assert calls == ["original", "original", "original" if fail else "replacement"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outer_handoff", [False, True])
    async def test_handoff_received_during_update_submits_after_sender_returns(
        self, mock_model, outer_handoff
    ):
        first = RealtimeAgent(name="first", instructions="first")
        outer = realtime_handoff(first)
        target = RealtimeAgent(name="target", instructions="target")
        route = realtime_handoff(target)
        callback = AsyncMock(return_value=target)
        route.on_invoke_handoff = callback
        session = RealtimeSession(
            mock_model,
            RealtimeAgent(name="source", handoffs=[outer, route]),
            None,
            run_config={"async_tool_calls": False},
        )
        event = RealtimeModelToolCallEvent(name=route.tool_name, call_id="during", arguments="{}")
        send = mock_model.send_event

        async def emit_before_return(message):
            if (
                isinstance(message, RealtimeModelSendSessionUpdate)
                and message.session_settings["instructions"] == "first"
            ):
                await session.on_event(event)
                await session.on_event(event)
            await send(message)

        with patch.object(mock_model, "send_event", emit_before_return):
            operation = (
                session.on_event(
                    RealtimeModelToolCallEvent(
                        name=outer.tool_name, call_id="outer", arguments="{}"
                    )
                )
                if outer_handoff
                else session.update_agent(first)
            )
            await asyncio.wait_for(operation, timeout=2)
        callback.assert_awaited_once()
        assert [
            item.session_settings["instructions"]
            for item in mock_model.sent_events
            if isinstance(item, RealtimeModelSendSessionUpdate)
        ] == ["first", "target"]
        assert session._current_agent is target
        outputs = [
            (call.call_id, output, start) for call, output, start in mock_model.sent_tool_outputs
        ]
        expected = [("during", '{"assistant": "target"}', True)]
        if outer_handoff:
            expected.append(("outer", "Handoff superseded by a newer agent update.", False))
        assert outputs == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("handoff", [True, False])
    async def test_update_while_scripted_worker_is_delivering_inline_calls(self, handoff):
        started, release, submitted = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []

        async def pause():
            calls.append("pause")
            started.set()
            await release.wait()

        @function_tool
        async def first() -> str:
            await pause()
            return "first"

        @function_tool
        def second() -> str:
            calls.append("second")
            return "second"

        target = RealtimeAgent(name="target")
        route = realtime_handoff(target)

        async def transfer(ctx, arguments):
            await pause()
            return target

        route.on_invoke_handoff = transfer

        def match_update(event):
            if isinstance(event, RealtimeModelSendSessionUpdate):
                submitted.set()
                return True
            return False

        model = ScriptedRealtimeModel([RealtimeStep(expect=match_update)], strict=False)
        session = RealtimeSession(
            model,
            RealtimeAgent(name="source", tools=[first, second], handoffs=[route]),
            None,
            run_config={"async_tool_calls": False},
        )
        events = [
            RealtimeModelToolCallEvent(
                name=route.tool_name if handoff else "first", call_id="one", arguments="{}"
            )
        ]
        if not handoff:
            events.append(RealtimeModelToolCallEvent(name="second", call_id="two", arguments="{}"))
        async with session:
            delivery = asyncio.create_task(model.emit(*events))
            try:
                await started.wait()
                update = asyncio.create_task(session.update_agent(RealtimeAgent(name="newer")))
                await submitted.wait()
            finally:
                release.set()
            await asyncio.wait_for(asyncio.gather(delivery, update), timeout=2)
            assert session._current_agent.name == "newer"
            assert calls == (["pause"] if handoff else ["pause", "second"])
            assert [
                item.tool_call.call_id
                for item in model.sent_events
                if isinstance(item, RealtimeModelSendToolOutput)
            ] == (["one"] if handoff else ["one", "two"])

    @pytest.mark.asyncio
    async def test_inline_tool_rejects_only_reentrant_agent_update(self):
        nested = RealtimeAgent(name="nested", instructions="nested")
        errors = []

        @function_tool
        async def change_agent() -> str:
            try:
                await session.update_agent(nested)
            except UserError as exc:
                errors.append(str(exc))
                return "blocked"
            return "updated"

        event = RealtimeModelToolCallEvent(name="change_agent", call_id="nested", arguments="{}")
        model = ScriptedRealtimeModel(
            [RealtimeStep(expect=RealtimeModelSendSessionUpdate, emit=[event])], strict=False
        )
        source = RealtimeAgent(name="source", tools=[change_agent])
        target = RealtimeAgent(name="target", instructions="target", tools=[change_agent])
        async with RealtimeSession(
            model, source, None, run_config={"async_tool_calls": False}
        ) as session:
            await asyncio.wait_for(session.update_agent(target), timeout=2)
            assert session._current_agent is target
            assert len(errors) == 1 and "update_agent() from an inline tool" in errors[0]
            await model.emit(replace(event, call_id="later"))
            assert session._current_agent is nested
            assert [
                item.output
                for item in model.sent_events
                if isinstance(item, RealtimeModelSendToolOutput)
            ] == ["blocked", "updated"]
            assert [
                item.session_settings["instructions"]
                for item in model.sent_events
                if isinstance(item, RealtimeModelSendSessionUpdate)
            ] == ["target", "nested"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("busy_worker", [False, True])
    async def test_listener_reentry_does_not_block_independent_updates(self, busy_worker):
        event = RealtimeModelTurnStartedEvent(response_id="one")
        ready, sending, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        errors = []

        def match_update(message):
            sending.set()
            return isinstance(message, RealtimeModelSendSessionUpdate)

        model = ScriptedRealtimeModel(
            [RealtimeStep(expect=match_update, emit=[] if busy_worker else [event])], strict=False
        )
        session = RealtimeSession(model, RealtimeAgent(name="source"), None)

        class Listener(RealtimeModelListener):
            async def on_event(self, event):
                ready.set()
                await release.wait()
                try:
                    await session.update_agent(RealtimeAgent(name="nested"))
                except UserError as exc:
                    errors.append(str(exc))

        session.model.add_listener(Listener())
        async with session:
            tasks = []
            if busy_worker:
                tasks.append(asyncio.create_task(model.emit(event)))
                await ready.wait()
            first = RealtimeAgent(name="first", instructions="first")
            last = RealtimeAgent(name="last", instructions="last")
            tasks.append(asyncio.create_task(session.update_agent(first)))
            try:
                await sending.wait()
                await ready.wait()
                tasks.append(asyncio.create_task(session.update_agent(last)))
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
            assert len(errors) == 1 and "listener" in errors[0]
            assert session._current_agent is last
            assert [
                item.session_settings["instructions"]
                for item in model.sent_events
                if isinstance(item, RealtimeModelSendSessionUpdate)
            ] == ["first", "last"]

    @pytest.mark.asyncio
    async def test_custom_worker_marks_blocking_listener_delivery(self):
        # Use a pre-existing queue worker with no inherited send context.
        class QueuedModel(_DummyModel):
            async def send_event(self, event):
                await queue.put(event)
                await delivered.wait()

        queue: asyncio.Queue[Any] = asyncio.Queue()
        ready, delivered = asyncio.Event(), asyncio.Event()
        model = QueuedModel()
        session = RealtimeSession(model, RealtimeAgent(name="source"), None)
        target = RealtimeAgent(name="target")
        errors = []

        class Listener(RealtimeModelListener):
            async def on_event(self, event):
                try:
                    await session.update_agent(RealtimeAgent(name="nested"))
                except UserError as exc:
                    errors.append(str(exc))

        async def worker():
            ready.set()
            await queue.get()
            try:
                with model.blocking_delivery():
                    await Listener().on_event(RealtimeModelTurnStartedEvent(response_id="one"))
            finally:
                delivered.set()

        delivery = asyncio.create_task(worker())
        try:
            await ready.wait()
            await asyncio.wait_for(
                asyncio.gather(session.update_agent(target), delivery), timeout=2
            )
        finally:
            delivery.cancel()
            await asyncio.gather(delivery, return_exceptions=True)
        assert len(errors) == 1 and "listener" in errors[0]
        assert session._current_agent is target

    @pytest.mark.asyncio
    async def test_independent_inline_tool_update_waits_for_send(self, mock_model):
        started, sending, prepared, release = (asyncio.Event() for _ in range(4))
        send = mock_model.send_event

        async def instructions(ctx, agent):
            prepared.set()
            return "last"

        last = RealtimeAgent(name="last", instructions=instructions)

        @function_tool(failure_error_function=None)
        async def switch() -> str:
            started.set()
            await sending.wait()
            try:
                await session.update_agent(last)
            finally:
                prepared.set()
            return "switched"

        async def gated_send(event):
            if isinstance(event, RealtimeModelSendSessionUpdate) and not sending.is_set():
                sending.set()
                await release.wait()
            await send(event)

        session = RealtimeSession(
            mock_model,
            RealtimeAgent(name="source", tools=[switch]),
            None,
            run_config={"async_tool_calls": False},
        )
        with patch.object(mock_model, "send_event", gated_send):
            delivery = asyncio.create_task(
                session.on_event(
                    RealtimeModelToolCallEvent(name="switch", call_id="one", arguments="{}")
                )
            )
            await started.wait()
            update = asyncio.create_task(
                session.update_agent(RealtimeAgent(name="first", instructions="first"))
            )
            try:
                await asyncio.wait_for(prepared.wait(), timeout=2)
                assert not delivery.done()
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(update, delivery), timeout=2)
        assert session._current_agent is last
        assert [
            item.session_settings["instructions"]
            for item in mock_model.sent_events
            if isinstance(item, RealtimeModelSendSessionUpdate)
        ] == ["first", "last"]
        assert mock_model.sent_tool_outputs[0][1] == "switched"

    @pytest.mark.asyncio
    async def test_scripted_update_error_preserves_agent(self):
        model = ScriptedRealtimeModel(
            [RealtimeStep(expect=RealtimeModelSendSessionUpdate, error=RuntimeError("send failed"))]
        )
        source = RealtimeAgent(name="source")
        async with RealtimeSession(model, source, None) as session:
            with pytest.raises(RuntimeError, match="send failed"):
                await session.update_agent(RealtimeAgent(name="target"))
            assert session._current_agent is source

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", ["success", "cancel", "close"])
    async def test_agent_update_submission_order(self, mock_model, outcome):
        started, release, prepared = asyncio.Event(), asyncio.Event(), asyncio.Event()
        session = RealtimeSession(mock_model, RealtimeAgent(name="initial"), None)
        send = mock_model.send_event

        async def gated_send(event):
            if event.session_settings["instructions"] == "first":
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    mock_model.mark_session_update_unsent(event)
                    raise
            await send(event)

        async def second_instructions(ctx, agent):
            prepared.set()
            return "second"

        with patch.object(mock_model, "send_event", gated_send):
            first = asyncio.create_task(
                session.update_agent(RealtimeAgent(name="first", instructions="first"))
            )
            tasks = [first]
            try:
                await started.wait()
                if outcome == "close":
                    await session.close()
                else:
                    tasks.append(
                        asyncio.create_task(
                            session.update_agent(
                                RealtimeAgent(name="second", instructions=second_instructions)
                            )
                        )
                    )
                    await prepared.wait()
                    if outcome == "cancel":
                        first.cancel()
                assert session._current_agent.name == "initial"
            finally:
                release.set()
                results = await asyncio.gather(*tasks, return_exceptions=True)
        if outcome == "cancel":
            assert isinstance(results[0], asyncio.CancelledError)
            assert results[1] is None
        else:
            assert results == [None] * len(tasks)
        assert session._current_agent.name == ("initial" if outcome == "close" else "second")
        if outcome != "close":
            assert [event.session_settings["instructions"] for event in mock_model.sent_events] == (
                ["second"] if outcome == "cancel" else ["first", "second"]
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["settings", "settings_superseded", "output"])
    async def test_handoff_retry_resumes_at_failed_send(self, mock_model, failure):
        target = RealtimeAgent(name="target", instructions="target")
        callback = AsyncMock(return_value=target)
        route = realtime_handoff(target)
        route.on_invoke_handoff = callback
        session = RealtimeSession(
            mock_model,
            RealtimeAgent(name="source", handoffs=[route]),
            None,
            run_config={"async_tool_calls": False},
        )
        event = RealtimeModelToolCallEvent(name=route.tool_name, call_id="transfer", arguments="{}")
        send = mock_model.send_event

        async def fail_stage(message):
            if isinstance(
                message,
                RealtimeModelSendToolOutput
                if failure == "output"
                else RealtimeModelSendSessionUpdate,
            ):
                if isinstance(message, RealtimeModelSendSessionUpdate):
                    mock_model.mark_session_update_unsent(message)
                raise RuntimeError("send failed")
            await send(message)

        with patch.object(mock_model, "send_event", fail_stage):
            with pytest.raises(_PendingToolOutputSendError):
                await session.on_event(event)
        assert session._current_agent.name == ("target" if failure == "output" else "source")
        if failure != "settings":
            await session.update_agent(RealtimeAgent(name="newer", instructions="newer"))
        await session.on_event(event)
        callback.assert_awaited_once()
        events = [session._event_queue.get_nowait() for _ in range(session._event_queue.qsize())]
        handoffs = [item for item in events if isinstance(item, RealtimeHandoffEvent)]
        updates = [
            item.session_settings["instructions"]
            for item in mock_model.sent_events
            if isinstance(item, RealtimeModelSendSessionUpdate)
        ]
        assert (
            updates
            == {
                "settings": ["target"],
                "settings_superseded": ["newer"],
                "output": ["target", "newer"],
            }[failure]
        )
        assert session._current_agent.name == updates[-1]
        assert len(handoffs) == (0 if failure == "settings_superseded" else 1)
        assert len(mock_model.sent_tool_outputs) == 1
        assert mock_model.sent_tool_outputs[0][2] is (failure == "settings")

    @pytest.mark.asyncio
    async def test_suspended_handoff_cannot_replace_newer_agent(self, mock_model):
        started, release = asyncio.Event(), asyncio.Event()

        async def enabled(ctx, agent):
            started.set()
            await release.wait()
            return True

        route = realtime_handoff(RealtimeAgent(name="target"), is_enabled=enabled)
        session = RealtimeSession(mock_model, RealtimeAgent(name="source", handoffs=[route]), None)
        await session.on_event(
            RealtimeModelToolCallEvent(name=route.tool_name, call_id="slow", arguments="{}")
        )
        try:
            await started.wait()
            await session.update_agent(RealtimeAgent(name="newer", instructions="newer"))
        finally:
            release.set()
            await asyncio.gather(*session._tool_call_tasks)
        assert session._current_agent.name == "newer"
        assert [type(item) for item in mock_model.sent_events] == [
            RealtimeModelSendSessionUpdate,
            RealtimeModelSendToolOutput,
        ]
        assert mock_model.sent_tool_outputs[0][2] is False

    @pytest.mark.asyncio
    async def test_update_agent_creates_handoff_and_session_update_event(self, mock_model):
        first_agent = RealtimeAgent(name="first", instructions="first", tools=[], handoffs=[])
        second_agent = RealtimeAgent(name="second", instructions="second", tools=[], handoffs=[])

        session = RealtimeSession(mock_model, first_agent, None)

        await session.update_agent(second_agent)

        # Should have sent session update
        session_update_event = mock_model.sent_events[0]
        assert isinstance(session_update_event, RealtimeModelSendSessionUpdate)
        assert session_update_event.session_settings["instructions"] == "second"

        # Check that the current agent and session settings are updated
        assert session._current_agent == second_agent

    @pytest.mark.asyncio
    async def test_update_agent_validation_failure_keeps_current_agent(self, mock_model):
        first_agent = RealtimeAgent(name="first", instructions="first", tools=[], handoffs=[])
        invalid_agent = _agent_with_ambiguous_realtime_tools()
        session = RealtimeSession(mock_model, first_agent, None)

        with pytest.raises(UserError, match="Duplicate Realtime tool"):
            await session.update_agent(invalid_agent)

        assert session._current_agent is first_agent
        assert mock_model.sent_events == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("eager", [False, True], ids=["regular", "eager"])
@pytest.mark.parametrize("close_mode", ["ordinary", "direct", "shielded", "nested"])
async def test_immediate_connect_callback_close_owns_connect_task(eager: bool, close_mode: str):
    eager_factory = getattr(asyncio, "eager_task_factory", None)
    if eager and eager_factory is None:
        pytest.skip("Eager task factories require Python 3.12 or newer.")
    loop = asyncio.get_running_loop()
    original_factory = loop.get_task_factory()
    cancellation_counts: list[tuple[int, int]] = []

    class ImmediateModel(_DummyModel):
        # This injected model exercises user code before connect() first suspends.
        async def connect(self, options: RealtimeModelConfig) -> None:
            if close_mode == "direct":
                await session.close()
            elif close_mode == "shielded":
                await asyncio.shield(session.close())
            elif close_mode == "nested":

                class InnerModel(_DummyModel):
                    async def connect(self, inner_options: RealtimeModelConfig) -> None:
                        await asyncio.shield(session.close())
                        await super().connect(inner_options)

                async with RealtimeSession(InnerModel(), RealtimeAgent(name="inner"), None):
                    await super().connect(options)
                return
            await super().connect(options)

    model = ImmediateModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent"), None)

    async def enter_without_cancelling_caller() -> None:
        caller = asyncio.current_task()
        assert caller is not None
        cancelling = getattr(caller, "cancelling", lambda: 0)
        before = cancelling()
        try:
            await session.enter()
        finally:
            cancellation_counts.append((before, cancelling()))

    loop.set_task_factory(eager_factory if eager else None)
    try:
        if close_mode == "ordinary":
            await asyncio.wait_for(enter_without_cancelling_caller(), timeout=2)
        else:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(enter_without_cancelling_caller(), timeout=2)
        await session.close()
        assert not model.connected
        assert model.closed
        assert model.close_calls == 1
        assert cancellation_counts == [(0, 0)]
    finally:
        try:
            await session.close()
            await model.close()
        finally:
            loop.set_task_factory(original_factory)


def test_realtime_session_keeps_contextvar_import_private():
    namespace: dict[str, Any] = {}
    exec("from agents.realtime.session import *", namespace)
    assert "ContextVar" not in namespace


@pytest.mark.asyncio
@pytest.mark.parametrize("eager", [False, True], ids=["regular", "eager"])
@pytest.mark.parametrize(
    "schedule",
    ["completed", "suppressed", "overlapping-close", "repeated-cancel", "cleanup-failure"],
)
async def test_cancelled_entry_releases_connected_model(eager: bool, schedule: str):
    eager_factory = getattr(asyncio, "eager_task_factory", None)
    if eager and eager_factory is None:
        pytest.skip("Eager task factories require Python 3.12 or newer.")
    loop = asyncio.get_running_loop()
    original_factory = loop.get_task_factory()
    started = asyncio.Event()
    release = asyncio.Event()
    connected = asyncio.Event()
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    body_entered = False
    entry_pending_during_close: list[bool] = []
    closing: asyncio.Task[None] | None = None
    close_attempts = 0

    class ConnectingModel(_DummyModel):
        async def connect(self, options: RealtimeModelConfig) -> None:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                if schedule != "suppressed":
                    raise
            await super().connect(options)
            connected.set()

        async def close(self) -> None:
            nonlocal close_attempts
            close_attempts += 1
            if schedule == "cleanup-failure" and close_attempts == 1:
                raise RuntimeError("close failed once")
            if schedule in {"overlapping-close", "repeated-cancel"}:
                close_started.set()
                await release_close.wait()
            await super().close()

    model = ConnectingModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent"), None)

    async def use_session() -> None:
        nonlocal body_entered
        async with session:
            body_entered = True

    async def cancel_entry() -> None:
        nonlocal closing
        await (started if schedule == "suppressed" else connected).wait()
        if schedule in {"overlapping-close", "repeated-cancel"}:
            closing = asyncio.create_task(session.close())
        entering.cancel("cancel-entry")
        if schedule in {"overlapping-close", "repeated-cancel"}:
            await close_started.wait()
            if schedule == "repeated-cancel":
                entering.cancel("second-cancel")
            # Let entry observe cancellation before checking that it joins the blocked close.
            await asyncio.sleep(0)
            entry_pending_during_close.append(not entering.done())
            release_close.set()
            assert closing is not None
            await closing

    loop.set_task_factory(eager_factory if eager else None)
    cancelling = asyncio.create_task(cancel_entry())
    entering = asyncio.create_task(use_session())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if schedule != "suppressed":
            release.set()
        with pytest.raises(asyncio.CancelledError) as raised:
            await asyncio.wait_for(entering, timeout=2)
        if sys.version_info >= (3, 11):
            assert raised.value.args == ("cancel-entry",)
        await asyncio.wait_for(cancelling, timeout=2)
        assert not body_entered
        if schedule == "cleanup-failure":
            assert model.connected
            # Allow the existing cleanup-task completion callback to publish its retry state.
            await asyncio.sleep(0)
            await session.close()
            assert close_attempts == 2
        assert not model.connected
        assert model.closed
        assert model.close_calls == 1
        if schedule in {"overlapping-close", "repeated-cancel"}:
            assert entry_pending_during_close == [True]
    finally:
        release.set()
        release_close.set()
        for task in [entering, cancelling, closing]:
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in [entering, cancelling, closing] if task is not None),
            return_exceptions=True,
        )
        try:
            await session.close()
            await model.close()
        finally:
            loop.set_task_factory(original_factory)


@pytest.mark.asyncio
@pytest.mark.parametrize("eager", [False, True], ids=["regular", "eager"])
@pytest.mark.parametrize("failure", ["error", "cancelled-error", "task-cancelled"])
async def test_connect_error_preserves_error_and_allows_entry_retry(eager: bool, failure: str):
    eager_factory = getattr(asyncio, "eager_task_factory", None)
    if eager and eager_factory is None:
        pytest.skip("Eager task factories require Python 3.12 or newer.")
    loop = asyncio.get_running_loop()
    original_factory = loop.get_task_factory()
    error = (
        asyncio.CancelledError("model-cancelled")
        if failure == "cancelled-error"
        else RuntimeError("connection unavailable")
    )
    attempts = 0

    class RetryModel(_DummyModel):
        async def connect(self, options: RealtimeModelConfig) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                if failure == "task-cancelled":
                    task = asyncio.current_task()
                    assert task is not None
                    task.cancel("model-task-cancelled")
                    await asyncio.sleep(0)
                else:
                    raise error
            await super().connect(options)

    model = RetryModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent"), None)
    loop.set_task_factory(eager_factory if eager else None)
    try:
        expected = asyncio.CancelledError if failure == "task-cancelled" else type(error)
        with pytest.raises(expected) as raised:
            await session.enter()
        if failure == "error":
            assert raised.value is error
        elif sys.version_info >= (3, 11):
            assert raised.value.args == (
                "model-task-cancelled" if failure == "task-cancelled" else "model-cancelled",
            )
        assert model.close_calls == 0
        async with session:
            assert model.connected
        assert model.close_calls == 1
    finally:
        try:
            await session.close()
        finally:
            loop.set_task_factory(original_factory)


@pytest.mark.asyncio
@pytest.mark.parametrize("eager", [False, True], ids=["regular", "eager"])
@pytest.mark.parametrize("schedule", ["cancelled", "error", "repeated-cancel", "explicit-close"])
async def test_cancelled_entry_before_acquisition_preserves_retry(eager: bool, schedule: str):
    eager_factory = getattr(asyncio, "eager_task_factory", None)
    if eager and eager_factory is None:
        pytest.skip("Eager task factories require Python 3.12 or newer.")
    loop = asyncio.get_running_loop()
    original_factory = loop.get_task_factory()
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()
    attempts = 0

    class RetryModel(_DummyModel):
        async def connect(self, options: RealtimeModelConfig) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    if schedule == "repeated-cancel":
                        await release.wait()
                    if schedule == "error":
                        raise RuntimeError("credential resolution failed") from None
                    raise
            await super().connect(options)

    model = RetryModel()
    session = RealtimeSession(model, RealtimeAgent(name="agent"), None)
    loop.set_task_factory(eager_factory if eager else None)
    entering = asyncio.create_task(session.enter())
    closing: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if schedule == "explicit-close":
            closing = asyncio.create_task(session.close())
        entering.cancel("before-acquisition")
        await asyncio.wait_for(cancelled.wait(), timeout=2)
        if schedule == "repeated-cancel":
            entering.cancel("second-cancel")
            await asyncio.sleep(0)
            assert not entering.done()
            release.set()
        with pytest.raises(asyncio.CancelledError) as raised:
            await asyncio.wait_for(entering, timeout=2)
        if sys.version_info >= (3, 11):
            assert raised.value.args == ("before-acquisition",)
        assert not model.connected
        if closing is not None:
            await closing
            with pytest.raises(UserError, match="closed"):
                await session.enter()
        else:
            assert model.close_calls == 0
            async with session:
                assert model.connected
        assert model.close_calls == 1
    finally:
        release.set()
        if not entering.done():
            entering.cancel()
        await asyncio.gather(entering, return_exceptions=True)
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)
        try:
            await session.close()
        finally:
            loop.set_task_factory(original_factory)
