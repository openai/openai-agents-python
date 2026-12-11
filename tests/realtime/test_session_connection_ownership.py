"""Offline checks for listener admission at the native transport's busy boundary."""

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, create_autospec

import pytest

from agents.decorators import tool
from agents.exceptions import UserError
from agents.realtime import RealtimeAgent, RealtimeRunner
from agents.realtime.events import RealtimeRawModelEvent
from agents.realtime.model import RealtimeModel, RealtimeModelConfig, RealtimeModelListener
from agents.realtime.model_events import (
    RealtimeModelEvent,
    RealtimeModelOtherEvent,
    RealtimeModelToolCallEvent,
)
from agents.realtime.model_inputs import RealtimeModelSendEvent, RealtimeModelSendUserInput
from agents.realtime.openai_realtime import OpenAIRealtimeSIPModel, OpenAIRealtimeWebSocketModel
from agents.realtime.testing import ScriptedRealtimeModel


class _OfflineModel(OpenAIRealtimeWebSocketModel):
    # The real native busy guard is needed; ScriptedRealtimeModel does not own a websocket.
    def __init__(self) -> None:
        super().__init__()
        self.registered: list[RealtimeModelListener] = []
        self.emissions: list[asyncio.Task[None]] = []
        self.socket = AsyncMock()
        self.socket_closed = asyncio.Event()
        self.connect_events: list[RealtimeModelEvent] = []

    def add_listener(self, listener: RealtimeModelListener) -> None:
        self.registered.append(listener)
        super().add_listener(listener)
        # Emit before the caller schedules connect() to expose the registration window.
        self.emissions.append(
            asyncio.create_task(self._emit_event(RealtimeModelOtherEvent(data="admission")))
        )

    async def _create_websocket_connection(self, *args: Any, **kwargs: Any) -> Any:
        return self.socket

    async def _listen_for_messages(self) -> None:
        await self.socket_closed.wait()

    async def _update_session_config(self, *args: Any, **kwargs: Any) -> None:
        for event in self.connect_events:
            await self._emit_event(event)


@pytest.mark.asyncio
@pytest.mark.parametrize("busy_phase", ["connecting", "connected"])
async def test_busy_session_never_registers_or_receives_events(busy_phase: str) -> None:
    model = _OfflineModel()
    observer = AsyncMock(spec=RealtimeModelListener)
    model.add_listener(observer)
    runner = RealtimeRunner(RealtimeAgent(name="owner"), model=model)
    rejected_key = AsyncMock(return_value="synthetic-key")
    second = await runner.run(model_config={"api_key": rejected_key})
    connecting = asyncio.Event()
    finish_connect = asyncio.Event()

    async def key() -> str:
        connecting.set()
        await finish_connect.wait()
        return "synthetic-key"

    first = await runner.run(model_config={"api_key": key})
    entry = asyncio.create_task(first.enter())
    try:
        await asyncio.wait_for(connecting.wait(), 2)
        if busy_phase == "connected":
            finish_connect.set()
            await asyncio.wait_for(entry, 2)
        before = list(model.registered)
        with pytest.raises(AssertionError, match="Already connected"):
            await second.enter()
        await asyncio.gather(*model.emissions)

        assert second._event_queue.empty()
        assert model.registered == before
        rejected_key.assert_not_awaited()
        assert first in model._listeners
        assert observer in model._listeners
        assert second not in model._listeners
        await model._emit_event(RealtimeModelOtherEvent(data="survivor"))
        assert observer.on_event.call_args.args[0].data == "survivor"
        assert not first._event_queue.empty()
        assert second._event_queue.empty()
        finish_connect.set()
        await asyncio.wait_for(entry, 2)
        assert model._websocket is model.socket
        model.socket.close.assert_not_awaited()
    finally:
        finish_connect.set()
        await asyncio.gather(entry, return_exceptions=True)
        await first.close()
        await asyncio.gather(*model.emissions)
        model.remove_listener(observer)


@pytest.mark.asyncio
async def test_reentering_connected_session_keeps_its_existing_listener() -> None:
    model = _OfflineModel()
    calls: list[str] = []

    @tool(name_override="shared_tool")
    def initial_tool() -> str:
        calls.append("initial override")
        return "initial override"

    @tool(name_override="shared_tool")
    def current_tool() -> str:
        calls.append("current agent")
        return "current agent"

    runner = RealtimeRunner(
        RealtimeAgent(name="owner"), model=model, config={"async_tool_calls": False}
    )
    first = await runner.run(
        model_config={
            "api_key": "synthetic-key",
            "initial_model_settings": {"tools": [initial_tool]},
        }
    )
    try:
        await first.enter()
        await first.update_agent(RealtimeAgent(name="current", tools=[current_tool]))
        before = list(model.registered)
        with pytest.raises(AssertionError, match="Already connected"):
            await first.enter()
        assert model.registered == before
        assert first in model._listeners
        while not first._event_queue.empty():
            first._event_queue.get_nowait()
        await model._emit_event(RealtimeModelOtherEvent(data="still listening"))
        event = first._event_queue.get_nowait()
        assert isinstance(event, RealtimeRawModelEvent)
        assert event.data.data == "still listening"
        await model._emit_event(
            RealtimeModelToolCallEvent(
                name="shared_tool", call_id="after_rejected_entry", arguments="{}"
            )
        )
        assert calls == ["current agent"]
    finally:
        await first.close()
        await asyncio.gather(*model.emissions)


@pytest.mark.asyncio
async def test_nested_attempt_preserves_connect_events_callbacks_and_sequential_reuse() -> None:
    model = _OfflineModel()
    model.connect_events = [RealtimeModelOtherEvent(data="during connect")]
    runner = RealtimeRunner(RealtimeAgent(name="owner"), model=model)
    nested = await runner.run()
    callbacks: list[str] = []

    async def key() -> str:
        callbacks.append("before nested")
        with pytest.raises(AssertionError, match="Already connected"):
            await nested.enter()
        callbacks.append("after nested")
        await model._emit_event(RealtimeModelOtherEvent(data="inside callback"))
        return "synthetic-key"

    first = await runner.run(model_config={"api_key": key})
    try:
        async with first:
            assert callbacks == ["before nested", "after nested"]
            assert model.registered == [first]
            assert nested._event_queue.empty()
            received = []
            while not first._event_queue.empty():
                event = first._event_queue.get_nowait()
                if isinstance(event, RealtimeRawModelEvent):
                    received.append(event.data.data)
            assert "inside callback" in received
            assert "during connect" in received

        async with await runner.run(model_config={"api_key": "synthetic-key"}) as reused:
            assert model._listeners == [reused]
            assert nested._event_queue.empty()
            assert model._websocket is model.socket
        model.socket.close.assert_awaited()
        assert model._listeners == []
    finally:
        await first.close()
        await model.close()
        await asyncio.gather(*model.emissions)


@pytest.mark.asyncio
async def test_custom_model_preserves_events_during_connect_and_reuse() -> None:
    model = ScriptedRealtimeModel(connect_events=[RealtimeModelOtherEvent(data="custom connect")])
    observer = AsyncMock(spec=RealtimeModelListener)
    model.add_listener(observer)
    runner = RealtimeRunner(RealtimeAgent(name="custom"), model=model)
    for _ in range(2):
        async with await runner.run() as session:
            event = await anext(session.__aiter__())
            assert isinstance(event, RealtimeRawModelEvent)
            assert event.data.data == "custom connect"
        assert model.listeners == (observer,)
    assert observer.on_event.await_count == 2
    assert len(model.connect_calls) == model.close_calls == 2


class _InterfaceOnlyModel:
    # This model deliberately implements only the released public model interface.
    def __init__(self) -> None:
        self.listeners: list[RealtimeModelListener] = []
        self.sent_events: list[RealtimeModelSendEvent] = []
        self.close_calls = 0

    def add_listener(self, listener: RealtimeModelListener) -> None:
        self.listeners.append(listener)

    def remove_listener(self, listener: RealtimeModelListener) -> None:
        self.listeners.remove(listener)

    async def connect(self, options: RealtimeModelConfig) -> None:
        for listener in self.listeners:
            await listener.on_event(RealtimeModelOtherEvent(data="custom startup"))

    async def send_event(self, event: RealtimeModelSendEvent) -> None:
        self.sent_events.append(event)

    async def close(self) -> None:
        self.close_calls += 1


class _RegisteredInterfaceOnlyModel(_InterfaceOnlyModel):
    pass


RealtimeModel.register(_RegisteredInterfaceOnlyModel)


class _CustomPrivateMethodModel(_InterfaceOnlyModel):
    def _check_connection_available(self) -> None:
        raise AssertionError("The custom model's private method must remain unused.")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_type", [_InterfaceOnlyModel, _RegisteredInterfaceOnlyModel, _CustomPrivateMethodModel]
)
async def test_custom_model_does_not_require_private_admission_hook(
    model_type: type[_InterfaceOnlyModel],
) -> None:
    model = model_type()
    observer = AsyncMock(spec=RealtimeModelListener)
    model.add_listener(observer)
    runner = RealtimeRunner(RealtimeAgent(name="custom"), model=cast(RealtimeModel, model))
    for _ in range(2):
        async with await runner.run() as session:
            event = await anext(session.__aiter__())
            assert isinstance(event, RealtimeRawModelEvent)
            assert event.data.data == "custom startup"
            await session.send_message("Hello")
        assert model.listeners == [observer]
    assert len(model.sent_events) == model.close_calls == 2
    assert all(isinstance(event, RealtimeModelSendUserInput) for event in model.sent_events)
    assert observer.on_event.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("busy_phase", ["connecting", "connected"])
async def test_busy_sip_session_preserves_missing_call_id_error(
    monkeypatch: pytest.MonkeyPatch, busy_phase: str
) -> None:
    # Native admission and SIP validation must run; only the network boundary is replaced.
    model = OpenAIRealtimeSIPModel()
    socket = AsyncMock()
    socket_closed = asyncio.Event()
    monkeypatch.setattr(model, "_create_websocket_connection", AsyncMock(return_value=socket))
    monkeypatch.setattr(model, "_listen_for_messages", socket_closed.wait)
    monkeypatch.setattr(model, "_update_session_config", AsyncMock())
    connecting = asyncio.Event()
    finish_connect = asyncio.Event()

    async def key() -> str:
        connecting.set()
        await finish_connect.wait()
        return "synthetic-key"

    runner = RealtimeRunner(RealtimeAgent(name="SIP"), model=model)
    first = await runner.run(model_config={"call_id": "synthetic-call", "api_key": key})
    missing_call_id = await runner.run(model_config={"api_key": "synthetic-key"})
    valid_busy = await runner.run(
        model_config={"call_id": "synthetic-call", "api_key": "synthetic-key"}
    )
    entry = asyncio.create_task(first.enter())
    try:
        await asyncio.wait_for(connecting.wait(), 2)
        if busy_phase == "connected":
            finish_connect.set()
            await asyncio.wait_for(entry, 2)
        with pytest.raises(UserError, match="requires `call_id`"):
            await missing_call_id.enter()
        with pytest.raises(AssertionError, match="Already connected"):
            await valid_busy.enter()
        assert model._listeners == [first]
        assert missing_call_id._event_queue.empty()
        assert valid_busy._event_queue.empty()
        finish_connect.set()
        await asyncio.wait_for(entry, 2)
        assert model._websocket is socket
        socket.close.assert_not_awaited()
    finally:
        finish_connect.set()
        await asyncio.gather(entry, return_exceptions=True)
        await first.close()


@pytest.mark.asyncio
async def test_failed_entry_releases_listener_before_next_connection_emits() -> None:
    class FailThenConnectModel(ScriptedRealtimeModel):
        # Controlled immediate failure exposes ordering between two connection tasks.
        attempts = 0

        async def connect(self, options: RealtimeModelConfig) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise ValueError("first connection failed")
            await super().connect(options)

    model = FailThenConnectModel(connect_events=[RealtimeModelOtherEvent(data="second startup")])
    runner = RealtimeRunner(RealtimeAgent(name="custom"), model=model)
    first = await runner.run()
    second = await runner.run()
    try:
        first_result, second_result = await asyncio.gather(
            first.enter(), second.enter(), return_exceptions=True
        )
        assert isinstance(first_result, ValueError)
        assert str(first_result) == "first connection failed"
        assert second_result is second
        assert first._event_queue.empty()
        event = await anext(second.__aiter__())
        assert isinstance(event, RealtimeRawModelEvent)
        assert event.data.data == "second startup"
        assert model.listeners == (second,)
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_custom_entry_preserves_concurrent_agent_update() -> None:
    model = _InterfaceOnlyModel()
    calls: list[str] = []

    @tool(name_override="shared_tool")
    def original_tool() -> str:
        calls.append("original agent")
        return "original agent"

    @tool(name_override="shared_tool")
    def replacement_tool() -> str:
        calls.append("replacement agent")
        return "replacement agent"

    runner = RealtimeRunner(
        RealtimeAgent(name="original", tools=[original_tool]),
        model=cast(RealtimeModel, model),
        config={"async_tool_calls": False},
    )
    session = await runner.run()
    entry = asyncio.create_task(session.enter())
    update = asyncio.create_task(
        session.update_agent(RealtimeAgent(name="replacement", tools=[replacement_tool]))
    )
    try:
        await asyncio.gather(entry, update)
        for listener in model.listeners:
            await listener.on_event(
                RealtimeModelToolCallEvent(
                    name="shared_tool", call_id="after_concurrent_update", arguments="{}"
                )
            )
        assert calls == ["replacement agent"]
    finally:
        await asyncio.gather(entry, update, return_exceptions=True)
        await session.close()


class _NativePrivateMethodModel(OpenAIRealtimeWebSocketModel):
    def _check_connection_available(self, options: RealtimeModelConfig) -> None:
        # This unrelated subclass method must not replace native admission.
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_path", ["session", "direct"])
async def test_native_subclass_private_method_cannot_replace_busy_guard(entry_path: str) -> None:
    model = _NativePrivateMethodModel()
    runner = RealtimeRunner(RealtimeAgent(name="owner"), model=model)
    connecting = asyncio.Event()
    finish = asyncio.Event()

    async def first_key() -> str:
        connecting.set()
        await finish.wait()
        raise RuntimeError("First connection stopped before networking.")

    rejected_key = AsyncMock(side_effect=RuntimeError("Rejected credential callback ran."))
    first = await runner.run(model_config={"api_key": first_key})
    second = await runner.run(model_config={"api_key": rejected_key})
    entry = asyncio.create_task(first.enter())
    try:
        await asyncio.wait_for(connecting.wait(), 2)
        with pytest.raises(AssertionError, match="Already connected"):
            if entry_path == "session":
                await second.enter()
            else:
                await model.connect({"api_key": rejected_key})
        rejected_key.assert_not_awaited()
        assert model._listeners == [first]
    finally:
        finish.set()
        await asyncio.gather(entry, return_exceptions=True)
    assert model._listeners == []


@pytest.mark.asyncio
@pytest.mark.parametrize("model_type", [OpenAIRealtimeWebSocketModel, OpenAIRealtimeSIPModel])
async def test_native_interface_stand_in_does_not_require_transport_state(
    model_type: type[OpenAIRealtimeWebSocketModel],
) -> None:
    # An interface stand-in advertises a native type without acquiring native transport state.
    model = create_autospec(model_type, instance=True, spec_set=True)
    runner = RealtimeRunner(RealtimeAgent(name="custom"), model=model)
    async with await runner.run(model_config={"call_id": "synthetic-call"}) as session:
        await session.send_message("Hello")
    model.connect.assert_awaited_once()
    model.send_event.assert_awaited_once()
    model.close.assert_awaited_once()
