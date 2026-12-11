"""Offline checks for listener admission at the native transport's busy boundary."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agents.realtime import RealtimeAgent, RealtimeRunner
from agents.realtime.events import RealtimeRawModelEvent
from agents.realtime.model import RealtimeModelListener
from agents.realtime.model_events import RealtimeModelEvent, RealtimeModelOtherEvent
from agents.realtime.openai_realtime import OpenAIRealtimeWebSocketModel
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
    runner = RealtimeRunner(RealtimeAgent(name="owner"), model=model)
    first = await runner.run(model_config={"api_key": "synthetic-key"})
    try:
        await first.enter()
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
