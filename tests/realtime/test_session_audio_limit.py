"""Exercise the optional byte limit through the Realtime session's public iterator."""

from __future__ import annotations

import asyncio
import json
import sys
import traceback
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, create_autospec

import pytest

from agents import GuardrailFunctionOutput, OutputGuardrail, UserError, function_tool
from agents.realtime import (
    RealtimeAgent,
    RealtimeModelConfig,
    RealtimeModelSendAudio,
    RealtimeModelSendInterrupt,
    RealtimeModelSendRawMessage,
    RealtimeModelSendUserInput,
    RealtimeRunConfig,
    RealtimeRunner,
)
from agents.realtime.model import RealtimeModel, RealtimeModelListener
from agents.realtime.model_events import (
    RealtimeModelAudioEvent,
    RealtimeModelAudioInterruptedEvent,
    RealtimeModelExceptionEvent,
    RealtimeModelRawServerEvent,
    RealtimeModelToolCallEvent,
    RealtimeModelTranscriptDeltaEvent,
    RealtimeModelTurnStartedEvent,
)
from agents.realtime.openai_realtime import OpenAIRealtimeWebSocketModel
from agents.realtime.testing import ScriptedRealtimeModel

pytestmark = pytest.mark.asyncio


def audio(data: bytes = b"abc") -> RealtimeModelAudioEvent:
    return RealtimeModelAudioEvent(data=data, response_id="r", item_id="i", content_index=0)


def raw_delta() -> RealtimeModelRawServerEvent:
    return RealtimeModelRawServerEvent(
        data={"type": "response.output_audio.delta", "delta": "YWJj"}
    )


def audio_frame() -> str:
    return json.dumps(
        {
            **raw_delta().data,
            "event_id": "audio",
            "item_id": "i",
            "response_id": "r",
            "output_index": 0,
            "content_index": 0,
        }
    )


def two_connections() -> tuple[OpenAIRealtimeWebSocketModel, AsyncMock, AsyncMock]:
    model = OpenAIRealtimeWebSocketModel()
    first, second = AsyncMock(), AsyncMock()
    model._create_websocket_connection = AsyncMock(side_effect=[first, second])
    return model, first, second


def runner(model: RealtimeModel, limit: int | None) -> RealtimeRunner:
    return RealtimeRunner(
        RealtimeAgent(name="voice"), model=model, config={"max_buffered_audio_bytes": limit}
    )


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, "4"])
async def test_invalid_audio_limit_fails_before_connect(limit: Any) -> None:
    model = ScriptedRealtimeModel()
    with pytest.raises(ValueError, match="max_buffered_audio_bytes") as caught:
        await runner(model, limit).run(model_config={"api_key": "SYNTHETIC_KEY"})
    assert_safe_error(caught.value)
    assert not model.connect_calls


@pytest.mark.parametrize("config", [{}, {"max_buffered_audio_bytes": None}])
async def test_default_still_drains_all_events_after_close(config: RealtimeRunConfig) -> None:
    assert "max_buffered_audio_bytes" in RealtimeRunConfig.__optional_keys__
    assert "max_buffered_audio_bytes" not in RealtimeRunConfig.__required_keys__
    model = ScriptedRealtimeModel()
    async with await RealtimeRunner(
        RealtimeAgent(name="voice"), model=model, config=config
    ).run() as session:
        await model.emit(*(audio(bytes([n])) for n in range(60)))
    assert [event.audio.data async for event in session if event.type == "audio"] == [
        bytes([n]) for n in range(60)
    ]


async def test_limit_uses_only_public_interface_of_a_model_proxy() -> None:
    model = create_autospec(OpenAIRealtimeWebSocketModel, instance=True, spec_set=True)
    run = runner(model, 2)
    async with await run.run() as session:
        await session.on_event(audio())
        with pytest.raises(BufferError):
            await anext(aiter(session))
    model.close.assert_awaited_once()


async def test_existing_subclass_method_does_not_intercept_sends() -> None:
    class Model(OpenAIRealtimeWebSocketModel):
        async def _dispatch_send_event(self, event: Any) -> None:
            raise AssertionError("Unrelated subclass method")

    model = Model()
    socket = AsyncMock()
    model._create_websocket_connection = AsyncMock(return_value=socket)
    run = RealtimeRunner(RealtimeAgent(name="voice"), model=model)
    async with await run.run(model_config={"api_key": "test"}) as session:
        await session.send_audio(b"abc")
        assert json.loads(socket.send.await_args.args[0])["audio"] == "YWJj"


async def test_budget_counts_raw_delta_and_one_copy_of_decoded_audio() -> None:
    model = ScriptedRealtimeModel()
    async with await runner(model, 7).run() as session:
        assert "max_buffered_audio_bytes" not in model.connect_calls[0]["initial_model_settings"]
        events = aiter(session)
        assert (await anext(events)).type == "history_updated"
        await model.emit(raw_delta(), audio())
        assert (await anext(events)).type == "raw_model_event"
        # Reading the base64 delta frees four bytes. The two remaining views share three bytes.
        await model.emit(raw_delta())
        raw = await anext(events)
        assert raw.type == "raw_model_event" and raw.data.type == "audio"
        playback = await anext(events)
        assert playback.type == "audio" and playback.audio is raw.data
        await model.emit(audio(b"def"), RealtimeModelAudioInterruptedEvent("i", 0))

    assert [event.type async for event in events] == [
        "raw_model_event",
        "raw_model_event",
        "audio",
        "raw_model_event",
        "audio_interrupted",
    ]


async def test_unread_playback_still_counts_after_reading_raw_audio() -> None:
    model = ScriptedRealtimeModel()
    async with await runner(model, 3).run() as session:
        events = aiter(session)
        assert (await anext(events)).type == "history_updated"
        await model.emit(audio())
        raw = await anext(events)
        assert raw.type == "raw_model_event" and raw.data.type == "audio"
        await model.emit(audio(b"d"))
        with pytest.raises(BufferError, match="max_buffered_audio_bytes"):
            await anext(events)


async def test_guardrail_suppressed_playback_still_counts_raw_audio() -> None:
    def block(*args: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    model = ScriptedRealtimeModel(strict=False)
    run = RealtimeRunner(
        RealtimeAgent(name="voice", output_guardrails=[OutputGuardrail(block)]),
        model=model,
        config={"max_buffered_audio_bytes": 2, "guardrails_settings": {"debounce_text_length": 1}},
    )
    async with await run.run() as session:
        await model.emit(
            RealtimeModelTurnStartedEvent(response_id="r"),
            RealtimeModelTranscriptDeltaEvent(item_id="i", delta="x", response_id="r"),
        )
        events = aiter(session)
        while (await asyncio.wait_for(anext(events), timeout=2)).type != "guardrail_tripped":
            pass
        await model.emit(audio())
        with pytest.raises(BufferError):
            await anext(events)


async def test_overflow_cancels_running_tool_without_starting_the_next_one() -> None:
    started, stopped = asyncio.Event(), asyncio.Event()
    calls = []

    @function_tool
    async def record() -> str:
        calls.append("started")
        started.set()
        try:
            await asyncio.Event().wait()
            return "unreachable"
        finally:
            stopped.set()

    model = ScriptedRealtimeModel(strict=False)
    run = RealtimeRunner(
        RealtimeAgent(name="voice", tools=[record]),
        model=model,
        config={"max_buffered_audio_bytes": 2},
    )
    async with await run.run() as session:
        await model.emit(RealtimeModelToolCallEvent(name=record.name, call_id="1", arguments="{}"))
        await asyncio.wait_for(started.wait(), timeout=2)
        await model.emit(
            audio(), RealtimeModelToolCallEvent(name=record.name, call_id="2", arguments="{}")
        )
        await asyncio.wait_for(stopped.wait(), timeout=2)
        with pytest.raises(BufferError):
            await anext(aiter(session))
    assert calls == ["started"]
    assert not model.sent_events


async def test_listener_before_entry_cannot_disconnect_another_session() -> None:
    model = ScriptedRealtimeModel(strict=False)
    run = runner(model, 2)
    async with await run.run() as current:
        unconnected = await run.run()
        await unconnected.on_event(audio())
        with pytest.raises(BufferError):
            await anext(aiter(unconnected))
        await unconnected.close()
        await current.send_audio(b"hello")
        assert model.close_calls == 0


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Requires eager task execution")
@pytest.mark.parametrize("overflow", [False, True])
async def test_shutdown_at_registration_stops_before_connect(overflow: bool) -> None:
    started, stopped = asyncio.Event(), asyncio.Event()

    async def check(*args: Any) -> GuardrailFunctionOutput:
        started.set()
        try:
            if overflow:
                await asyncio.Event().wait()
            else:
                await session.close()
        finally:
            stopped.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    class Model(ScriptedRealtimeModel):
        def add_listener(self, listener: RealtimeModelListener) -> None:
            super().add_listener(listener)

            async def deliver() -> None:
                await listener.on_event(
                    RealtimeModelTranscriptDeltaEvent(item_id="i", delta="x", response_id="r")
                )
                await listener.on_event(audio())

            self.delivery = asyncio.create_task(deliver())

    model = Model()
    run = RealtimeRunner(
        RealtimeAgent(name="voice", output_guardrails=[OutputGuardrail(check)]),
        model=model,
        config={"max_buffered_audio_bytes": 2, "guardrails_settings": {"debounce_text_length": 1}},
    )
    loop = asyncio.get_running_loop()
    original = loop.get_task_factory()
    try:
        loop.set_task_factory(asyncio.eager_task_factory)
        session = await run.run()
        with pytest.raises(BufferError if overflow else UserError):
            await session.enter()
        await session.close()
        await model.delivery
    finally:
        loop.set_task_factory(original)
    assert not model.listeners
    assert not model.connect_calls
    assert model.close_calls == 0
    assert started.is_set() and stopped.is_set()


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Requires eager task execution")
async def test_inline_overflow_during_guardrail_start_cancels_the_guardrail() -> None:
    stopped, release = asyncio.Event(), asyncio.Event()

    class Model(ScriptedRealtimeModel):
        async def send_event(self, event: Any) -> None:
            for listener in self.listeners:
                await listener.on_event(audio())

    async def check(*args: Any) -> GuardrailFunctionOutput:
        try:
            await session.send_message("intervene")
            await release.wait()
        finally:
            stopped.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = Model()
    run = RealtimeRunner(
        RealtimeAgent(name="voice", output_guardrails=[OutputGuardrail(check)]),
        model=model,
        config={"max_buffered_audio_bytes": 2, "guardrails_settings": {"debounce_text_length": 1}},
    )
    loop = asyncio.get_running_loop()
    original = loop.get_task_factory()
    try:
        loop.set_task_factory(asyncio.eager_task_factory)
        async with await run.run() as session:
            await model.emit(
                RealtimeModelTranscriptDeltaEvent(item_id="i", delta="x", response_id="r")
            )
            with pytest.raises(BufferError):
                await anext(aiter(session))
        assert stopped.is_set()
        assert model.close_calls == 1
    finally:
        release.set()
        loop.set_task_factory(original)


async def test_overflow_closes_without_a_reader_and_releases_pending_events() -> None:
    # The scripted model has no notification for transport shutdown.
    closed = asyncio.Event()

    class Model(ScriptedRealtimeModel):
        async def close(self) -> None:
            await super().close()
            closed.set()

    model = Model()
    async with await runner(model, 4).run() as session:
        await model.emit(raw_delta(), raw_delta())
        await asyncio.wait_for(closed.wait(), timeout=2)
        assert not model.listeners
        with pytest.raises(BufferError, match="max_buffered_audio_bytes"):
            await anext(aiter(session))
    assert model.close_calls == 1


@pytest.mark.parametrize("earlier_error", [False, True])
async def test_overflow_wakes_all_readers_before_transport_close(earlier_error: bool) -> None:
    closing, release = asyncio.Event(), asyncio.Event()

    class Model(ScriptedRealtimeModel):
        async def close(self) -> None:
            closing.set()
            await release.wait()
            await super().close()

    model = Model()
    async with await runner(model, 2).run() as session:
        assert (await anext(aiter(session))).type == "history_updated"
        ready = [asyncio.Event(), asyncio.Event()]

        async def read(started: asyncio.Event) -> None:
            started.set()
            with pytest.raises(ValueError if earlier_error else BufferError) as caught:
                await anext(aiter(session))
            assert ("first" if earlier_error else "max_buffered_audio_bytes") in str(caught.value)

        readers = [asyncio.create_task(read(started)) for started in ready]
        try:
            for started in ready:
                await started.wait()
            if earlier_error:
                await session.on_event(RealtimeModelExceptionEvent(ValueError("first")))
            await session.on_event(audio())
            await asyncio.wait_for(closing.wait(), timeout=2)
            await asyncio.wait_for(asyncio.gather(*readers), timeout=2)
        finally:
            release.set()
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)


@pytest.mark.parametrize("startup", ["success", "fail", "block"])
async def test_overflow_during_connection_releases_listener_once(startup: str) -> None:
    class Model(ScriptedRealtimeModel):
        async def connect(self, options: RealtimeModelConfig) -> None:
            await self.listeners[0].on_event(audio())
            if startup == "fail":
                raise RuntimeError("setup failed")
            if startup == "block":
                await asyncio.Event().wait()

        def remove_listener(self, listener: RealtimeModelListener) -> None:
            assert listener in self.listeners
            super().remove_listener(listener)

    model = Model()
    with pytest.raises(BufferError, match="max_buffered_audio_bytes"):
        await asyncio.wait_for((await runner(model, 2).run()).enter(), timeout=2)
    assert not model.listeners
    assert model.close_calls == 1


def assert_safe_error(error: Exception) -> None:
    source = (Path(__file__).parents[2] / "src" / "agents").resolve()
    assert error.__context__ is error.__cause__ is None
    assert "SYNTHETIC_" not in str(error)
    for frame, _ in traceback.walk_tb(error.__traceback__):
        if Path(frame.f_code.co_filename).resolve().is_relative_to(source):
            assert frame.f_locals.get("self") is None
            assert "SYNTHETIC_" not in repr(frame.f_locals)


async def test_overflow_does_not_expose_entry_or_send_data_in_traceback() -> None:
    agent = RealtimeAgent(name="agent", instructions="SYNTHETIC_INSTRUCTIONS")
    chunk = audio(b"SYNTHETIC_AUDIO")
    model = ScriptedRealtimeModel(connect_events=[chunk])
    run = RealtimeRunner(agent, model=model, config={"max_buffered_audio_bytes": 1})
    session = await run.run(model_config={"api_key": "SYNTHETIC_KEY"})
    with pytest.raises(BufferError) as caught:
        await session.enter()
    assert_safe_error(caught.value)

    async with await runner(ScriptedRealtimeModel(), len(chunk.data)).run() as active:
        events = aiter(active)
        await anext(events)
        await active.on_event(chunk)
        await anext(events)
        await active.on_event(chunk)
        with pytest.raises(BufferError) as caught:
            await anext(events)
        assert_safe_error(caught.value)
        with pytest.raises(BufferError) as caught:
            await active.send_message("SYNTHETIC_TEXT")
        assert_safe_error(caught.value)
        with pytest.raises(BufferError) as caught:
            await active.send_audio(chunk.data)
        assert_safe_error(caught.value)
        with pytest.raises(BufferError) as caught:
            await active.update_agent(agent)
        assert_safe_error(caught.value)


@pytest.mark.parametrize("deferred", [False, True])
async def test_background_overflow_does_not_expose_data_to_model_listeners(deferred: bool) -> None:
    # Deliver two frames together so the reader handles speech before cleanup starts.
    socket = AsyncMock()
    if not deferred:
        socket.__aiter__.return_value = [
            audio_frame(),
            json.dumps(
                {
                    "type": "input_audio_buffer.speech_started",
                    "audio_start_ms": 1,
                    "item_id": "SYNTHETIC_ITEM",
                    "event_id": "speech",
                }
            ),
        ]
    model = OpenAIRealtimeWebSocketModel()
    model._create_websocket_connection = AsyncMock(return_value=socket)
    observer = AsyncMock(spec=RealtimeModelListener)
    model.add_listener(observer)
    run = runner(model, 2)
    with pytest.raises(BufferError):
        async with await run.run(model_config={"api_key": "test"}) as session:
            if deferred:
                await model.send_event(
                    RealtimeModelSendRawMessage(
                        {
                            "type": "response.create",
                            "other_data": {"response": {"instructions": "SYNTHETIC_INSTRUCTIONS"}},
                        }
                    )
                )
                await session.on_event(audio())
            async for _ in session:
                pass
    failures = [
        call.args[0].exception
        for call in observer.on_event.await_args_list
        if call.args[0].type == "exception"
    ]
    assert len(failures) == 1
    assert isinstance(failures[0], BufferError)
    assert_safe_error(failures[0])


async def test_earlier_error_survives_overflow_during_connect() -> None:
    model = ScriptedRealtimeModel(
        connect_events=[RealtimeModelExceptionEvent(ValueError("first")), audio()]
    )
    with pytest.raises(ValueError, match="first"):
        async with await runner(model, 2).run():
            pytest.fail("A failed session cannot finish connecting")
    assert not model.listeners


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("direct", [False, True])
async def test_listener_cannot_close_its_own_transport_worker(deferred: bool, direct: bool) -> None:
    model, first, second = two_connections()
    run = runner(model, 2)
    config: RealtimeModelConfig = {"api_key": "test"}
    session = await run.run(model_config=config)
    stopping, release = asyncio.Event(), asyncio.Event()
    incoming: asyncio.Queue[str] = asyncio.Queue()

    async def frames() -> Any:
        yield await incoming.get()
        await asyncio.Event().wait()

    first.__aiter__.side_effect = frames
    observer = AsyncMock(spec=RealtimeModelListener)

    async def finish(event: Any) -> None:
        if event.type != ("exception" if deferred else "raw_server_event"):
            return
        try:
            if direct:
                await model.close()
            await asyncio.Event().wait()
        finally:
            stopping.set()
            await release.wait()
            if not direct:
                if deferred:
                    await asyncio.shield(session.close())
                else:
                    await session.close()

    observer.on_event.side_effect = finish

    async def consume() -> None:
        async with session:
            model.add_listener(observer)
            if deferred:
                await model.send_event(RealtimeModelSendRawMessage({"type": "response.create"}))
                await session.on_event(audio())
            else:
                incoming.put_nowait(audio_frame())
            async for _ in session:
                pass

    app = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(stopping.wait(), timeout=2)
        assert not app.done()
        with pytest.raises(AssertionError, match="Already connected"):
            await model.connect(config)
        release.set()
        with pytest.raises(BufferError):
            await asyncio.wait_for(app, timeout=2)
    finally:
        release.set()
        model.remove_listener(observer)
        app.cancel()
        await asyncio.gather(app, return_exceptions=True)
    first.close.assert_awaited_once()
    async with await run.run(model_config=config) as new:
        await new.send_audio(b"next")
    assert not any([event.type == "audio" async for event in new])


@pytest.mark.parametrize("stalled_tool", [False, True])
async def test_broken_logging_cannot_interrupt_overflow_cleanup(
    monkeypatch: pytest.MonkeyPatch, stalled_tool: bool
) -> None:
    first, second = AsyncMock(), AsyncMock()
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @function_tool
    async def slow() -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await release.wait()
            finished.set()
        return "ok"

    def broken_handler(*args: Any) -> None:
        raise RuntimeError("logging failed")

    monkeypatch.setattr("agents.realtime.session.logger.warning", broken_handler)
    if stalled_tool:
        monkeypatch.setattr("agents.realtime.session._BACKGROUND_TASK_CANCEL_GRACE_SECONDS", 0)
    else:
        first.close.side_effect = ConnectionError("transport failed")
    model = OpenAIRealtimeWebSocketModel()
    model._create_websocket_connection = AsyncMock(side_effect=[first, second])
    run = RealtimeRunner(
        RealtimeAgent(name="voice", tools=[slow]),
        model=model,
        config={"max_buffered_audio_bytes": 2},
    )
    config: RealtimeModelConfig = {"api_key": "test"}
    try:
        with pytest.raises(BufferError, match="max_buffered_audio_bytes"):
            async with await run.run(model_config=config) as session:
                if stalled_tool:
                    await session.on_event(
                        RealtimeModelToolCallEvent(name=slow.name, call_id="c", arguments="{}")
                    )
                    await asyncio.wait_for(started.wait(), timeout=2)
                await session.on_event(audio())
                await anext(aiter(session))
    finally:
        release.set()
        if started.is_set():
            await asyncio.wait_for(finished.wait(), timeout=2)
    first.close.assert_awaited_once()
    async with await run.run(model_config=config) as new:
        await new.send_audio(b"next")


async def test_retry_after_failed_entry_starts_with_the_full_audio_limit() -> None:
    model, _, _ = two_connections()
    key = AsyncMock(side_effect=[ConnectionError("try again"), "test"])
    session = await runner(model, 3).run(model_config={"api_key": key})
    with pytest.raises(ConnectionError, match="try again"):
        await session.enter()
    with pytest.raises(AssertionError, match="Not connected"):
        await session.send_audio(b"test")
    async with session:
        await session.on_event(audio())
        await session.send_audio(b"next")
        await session.on_event(audio())
        with pytest.raises(BufferError):
            await anext(aiter(session))
    assert key.await_count == 2


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_failed_close_before_overflow_can_retry(error: type[BaseException]) -> None:
    class Model(ScriptedRealtimeModel):
        attempts = 0

        def remove_listener(self, listener: RealtimeModelListener) -> None:
            assert listener in self.listeners
            super().remove_listener(listener)

        async def close(self) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise error()
            await super().close()

    model = Model(strict=False)
    run = runner(model, 7)
    session = await run.run()
    await session.enter()
    with pytest.raises(error):
        await session.close()
    assert model.connected
    assert not model.listeners
    await session.close()
    assert not model.connected
    async with await run.run() as new:
        await session.close()
        await new.send_audio(b"next")
    assert model.attempts == 3


@pytest.mark.parametrize(("owner_limit", "other_limit"), [(7, 7), (7, None), (None, 7)])
async def test_busy_session_cannot_send_to_or_close_owner(
    owner_limit: int | None, other_limit: int | None
) -> None:
    model, first, _ = two_connections()
    config: RealtimeModelConfig = {"api_key": "test"}
    async with await runner(model, owner_limit).run(model_config=config) as owner:
        other = await runner(model, other_limit).run(model_config=config)
        with pytest.raises(AssertionError, match="Already connected"):
            await other.enter()
        with pytest.raises(AssertionError, match="Not connected"):
            await other.send_audio(b"other")
        await other.close()
        first.close.assert_not_awaited()
        first.send.assert_awaited_once()
        await owner.send_audio(b"owner")


async def test_retry_after_socket_teardown_cannot_disconnect_next_session() -> None:
    model, first, second = two_connections()
    first.close.side_effect = ConnectionError("close failed")
    run = runner(model, 7)
    config: RealtimeModelConfig = {"api_key": "test"}
    old = await run.run(model_config=config)
    await old.enter()
    with pytest.raises(ConnectionError, match="close failed"):
        await old.close()
    async with await run.run(model_config=config) as new:
        await old.close()
        second.close.assert_not_awaited()
        await new.send_audio(b"next")
    second.close.assert_awaited_once()


async def test_cancelled_transport_close_cannot_disconnect_next_session() -> None:
    class Model(ScriptedRealtimeModel):
        async def close(self) -> None:
            await super().close()
            if self.close_calls == 1:
                raise asyncio.CancelledError

    model = Model(strict=False)
    run = runner(model, 2)
    with pytest.raises(BufferError):
        async with await run.run() as old:
            await model.emit(audio())
            await anext(aiter(old))
    async with await run.run() as new:
        await old.close()
        await new.send_audio(b"new")
        assert model.close_calls == 1


async def test_overflow_at_peer_disconnect_releases_deferred_response() -> None:
    model, first, second = two_connections()
    run = runner(model, 2)
    config: RealtimeModelConfig = {"api_key": "test"}
    active, release = asyncio.Event(), asyncio.Event()
    response_started = asyncio.Event()

    async def frames() -> Any:
        yield json.dumps(
            {
                "type": "response.created",
                "event_id": "begin",
                "response": {
                    "id": "r",
                    "object": "realtime.response",
                    "status": "in_progress",
                    "output": [],
                    "status_details": None,
                    "usage": None,
                },
            }
        )
        active.set()
        await release.wait()
        yield audio_frame()
        # The server disconnects before sending response.done.

    async def stay_connected() -> Any:
        await asyncio.Event().wait()
        yield ""

    async def record(payload: str) -> None:
        if json.loads(payload)["type"] == "response.create":
            response_started.set()

    first.__aiter__.side_effect = frames
    second.__aiter__.side_effect = stay_connected
    second.send.side_effect = record
    async with await run.run(model_config=config) as old:
        await asyncio.wait_for(active.wait(), timeout=2)
        await old.send_message("deferred")
        await asyncio.sleep(0)
        assert [json.loads(c.args[0])["type"] for c in first.send.await_args_list] == [
            "session.update",
            "conversation.item.create",
        ]
        release.set()
        with pytest.raises(BufferError):
            async for _ in old:
                pass
    async with await run.run(model_config=config) as new:
        await new.send_message("next")
        await asyncio.wait_for(response_started.wait(), timeout=2)
    assert [json.loads(c.args[0])["type"] for c in second.send.await_args_list] == [
        "session.update",
        "conversation.item.create",
        "response.create",
    ]


async def test_direct_close_cannot_reset_a_new_connection_after_overflow() -> None:
    model, first, second = two_connections()
    run = runner(model, 2)
    config: RealtimeModelConfig = {"api_key": "test"}
    started, release = asyncio.Event(), asyncio.Event()

    async def pause_first_close() -> None:
        if not started.is_set():
            started.set()
            await release.wait()

    first.close.side_effect = pause_first_close
    async with await run.run(model_config=config) as old:
        close = asyncio.create_task(old.model.close())
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            await old.on_event(audio())
            await old.close()
            with pytest.raises(AssertionError, match="Already connected"):
                await model.connect(config)
        finally:
            release.set()
            await close
    async with await run.run(model_config=config) as new:
        await new.send_audio(b"new")
    second.close.assert_awaited_once()


@pytest.mark.parametrize("overflow", [True, False])
async def test_old_session_cannot_send_to_a_reused_model(overflow: bool) -> None:
    model = ScriptedRealtimeModel(strict=False)
    run = runner(model, 2)
    started, resume = asyncio.Event(), asyncio.Event()

    async def instructions(*args: Any) -> str:
        started.set()
        await resume.wait()
        return "previous settings"

    async with await run.run() as old:
        update = asyncio.create_task(
            old.update_agent(RealtimeAgent(name="old", instructions=instructions))
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            if overflow:
                await model.emit(audio())
            await old.close()
        except BaseException:
            resume.set()
            await asyncio.gather(update, return_exceptions=True)
            raise
    async with await run.run() as new:
        resume.set()
        expected = BufferError if overflow else AssertionError
        with pytest.raises(expected):
            await update
        with pytest.raises(expected):
            await old.send_audio(b"old")
        assert not model.sent_events
        await new.send_message("new")
        assert len(model.sent_events) == 1


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Requires eager task execution")
async def test_completed_overflow_cleanup_allows_immediate_reconnect() -> None:
    model, _, _ = two_connections()
    run = runner(model, 2)
    loop = asyncio.get_running_loop()
    original = loop.get_task_factory()
    try:
        loop.set_task_factory(asyncio.eager_task_factory)
        async with await run.run(model_config={"api_key": "test"}) as session:
            await session.on_event(audio())
        # Cleanup can finish before asyncio dispatches the task's done callbacks.
        await model.connect({"api_key": "test"})
        await model.close()
    finally:
        loop.set_task_factory(original)


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("listener_closes_first", [False, True])
async def test_shutdown_cannot_move_an_inflight_interrupt_to_another_socket(
    direct: bool, listener_closes_first: bool
) -> None:
    # An interrupt can suspend in an app listener before the model sends the truncate.
    first, second = AsyncMock(), AsyncMock()
    started, resume = asyncio.Event(), asyncio.Event()
    incoming, stopped = asyncio.Event(), asyncio.Event()

    async def frames() -> Any:
        await incoming.wait()
        yield audio_frame()
        await asyncio.Event().wait()

    first.__aiter__.side_effect = frames
    model = OpenAIRealtimeWebSocketModel()
    connect = AsyncMock(side_effect=[first, second])
    model._create_websocket_connection = connect
    listener = AsyncMock(spec=RealtimeModelListener)

    async def pause(event: Any) -> None:
        if event.type == "audio_interrupted":
            started.set()
            await resume.wait()
        if listener_closes_first and event.type == "raw_server_event":
            await model.close()
            stopped.set()

    listener.on_event.side_effect = pause
    model.add_listener(listener)
    run = runner(model, 3)
    config: RealtimeModelConfig = {"api_key": "SYNTHETIC_KEY"}
    next_session = await run.run(model_config=config)
    refused = await run.run(model_config=config)
    async with await run.run(model_config=config) as old:
        model._audio_state_tracker.on_audio_delta("i", 0, b"abc", response_id="r")
        interrupt = asyncio.create_task(
            old.model.send_event(RealtimeModelSendInterrupt(force_response_cancel=True))
            if direct
            else old.interrupt()
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            if listener_closes_first:
                # The first listener requests shutdown before the session counts the bytes.
                incoming.set()
                await asyncio.wait_for(stopped.wait(), timeout=2)
            else:
                await old.on_event(raw_delta())
            await asyncio.wait_for(old.close(), timeout=2)
            first.close.assert_awaited_once()
            with pytest.raises(AssertionError, match="Already connected") as busy:
                await next_session.enter()
            assert_safe_error(busy.value)
            with pytest.raises(AssertionError, match="Already connected"):
                await refused.enter()
            with pytest.raises(AssertionError, match="Already connected") as busy:
                await model.connect(config)
            assert_safe_error(busy.value)
            assert connect.await_count == 1
        finally:
            resume.set()
            await asyncio.gather(interrupt, return_exceptions=True)
        expected = AssertionError if listener_closes_first else BufferError
        with pytest.raises(expected) as caught:
            await interrupt
        assert_safe_error(caught.value)
        with pytest.raises(expected) as caught:
            await model.send_event(RealtimeModelSendAudio(audio=b"SYNTHETIC_PCM"))
        assert_safe_error(caught.value)
        with pytest.raises(expected) as caught:
            await model.send_event_if(RealtimeModelSendUserInput("SYNTHETIC_INPUT"), lambda: True)
        assert_safe_error(caught.value)
    async with next_session:
        # A different caller can close its failed entry after the retry succeeds.
        with pytest.raises(AssertionError, match="Not connected") as rejected:
            await refused.send_audio(b"SYNTHETIC_PCM")
        assert_safe_error(rejected.value)
        await refused.close()
        second.close.assert_not_awaited()
        await next_session.send_audio(b"next")
    second.close.assert_awaited_once()
    assert all("truncate" not in call.args[0] for call in second.send.await_args_list)


async def test_overflow_during_entry_reserves_model_until_tool_cleanup_finishes() -> None:
    started, stopping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @function_tool
    async def record() -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopping.set()
            await release.wait()
        return "unreachable"

    # Suspend session.update so cancellation during connect closes the first socket.
    first, second = AsyncMock(), AsyncMock()
    updating = asyncio.Event()

    async def pause(_: str) -> None:
        updating.set()
        await asyncio.Event().wait()

    first.send.side_effect = pause
    model = OpenAIRealtimeWebSocketModel()
    model._create_websocket_connection = AsyncMock(side_effect=[first, second])
    run = RealtimeRunner(
        RealtimeAgent(name="voice", tools=[record]),
        model=model,
        config={"max_buffered_audio_bytes": 2},
    )
    old = await run.run(model_config={"api_key": "test"})
    new = await run.run(model_config={"api_key": "test"})
    entry = asyncio.create_task(old.enter())
    try:
        await asyncio.wait_for(updating.wait(), timeout=2)
        await old.on_event(
            RealtimeModelToolCallEvent(name=record.name, call_id="1", arguments="{}")
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        await old.on_event(audio())
        await asyncio.wait_for(stopping.wait(), timeout=2)
        first.close.assert_awaited_once()
        with pytest.raises(AssertionError, match="Already connected"):
            await new.enter()
    finally:
        release.set()
        await asyncio.gather(entry, return_exceptions=True)
    with pytest.raises(BufferError):
        await entry
    async with new:
        await new.send_audio(b"hello")
        second.close.assert_not_awaited()
    second.close.assert_awaited_once()
