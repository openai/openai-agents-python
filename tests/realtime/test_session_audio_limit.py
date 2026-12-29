"""Exercise the optional byte limit through the Realtime session's public iterator."""

from __future__ import annotations

import asyncio
import gc
import json
import sys
import traceback
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, create_autospec

import pytest

from agents import GuardrailFunctionOutput, OutputGuardrail, UserError, function_tool
from agents.realtime import (
    RealtimeAgent,
    RealtimeModelConfig,
    RealtimeModelSendAudio,
    RealtimeModelSendInterrupt,
    RealtimeModelSendRawMessage,
    RealtimeModelSendToolOutput,
    RealtimeModelSendUserInput,
    RealtimePlaybackTracker,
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


async def test_empty_audio_counts_toward_limit_without_dropping_events() -> None:
    model = ScriptedRealtimeModel()
    delta = RealtimeModelRawServerEvent(data={"type": "response.output_audio.delta", "delta": ""})
    chunk = audio(b"")
    async with await runner(model, 2).run() as session:
        events = aiter(session)
        assert (await anext(events)).type == "history_updated"
        await model.emit(delta, chunk)
        raw = await anext(events)
        assert raw.type == "raw_model_event" and raw.data == delta
        decoded = await anext(events)
        assert decoded.type == "raw_model_event" and decoded.data == chunk
        playback = await anext(events)
        assert playback.type == "audio" and playback.audio is decoded.data

        # Reading both payloads frees the entire budget for the next frame.
        await model.emit(delta, chunk)
        assert (await anext(events)).type == "raw_model_event"
        await model.emit(delta, chunk)
        with pytest.raises(BufferError, match="max_buffered_audio_bytes"):
            await anext(events)


@pytest.mark.parametrize("data", [b"", b"x"], ids=["empty", "one-byte"])
async def test_tiny_audio_cannot_fill_the_queue_with_event_objects(data: bytes) -> None:
    model = ScriptedRealtimeModel()
    async with await runner(model, 2048).run() as session:
        events = aiter(session)
        assert (await anext(events)).type == "history_updated"
        # Four decoded payloads fit. Reading both views frees one slot.
        await model.emit(*(audio(data) for _ in range(4)))
        assert (await anext(events)).type == "raw_model_event"
        assert (await anext(events)).type == "audio"
        await model.emit(audio(data))
        assert (await anext(events)).type == "raw_model_event"
        # The unread playback view still holds its slot.
        await model.emit(audio(data))
        with pytest.raises(BufferError, match="max_buffered_audio_bytes"):
            await anext(events)


async def test_audio_identifier_budget_follows_the_last_shared_view() -> None:
    model = ScriptedRealtimeModel()

    def chunk(prefix: str) -> RealtimeModelAudioEvent:
        # Each pair of IDs occupies 1024 bytes of the metadata allowance.
        return RealtimeModelAudioEvent(
            data=b"x", item_id=prefix * 512, response_id="🎤" * 128, content_index=0
        )

    async with await runner(model, 2048).run() as session:
        events = aiter(session)
        assert (await anext(events)).type == "history_updated"
        await model.emit(chunk("a"), chunk("b"))
        raw = await anext(events)
        playback = await anext(events)
        assert raw.type == "raw_model_event" and playback.type == "audio"
        assert playback.audio is raw.data and playback.item_id == "a" * 512
        await model.emit(chunk("c"))
        assert (await anext(events)).type == "raw_model_event"
        # Reading the second raw view alone leaves its IDs queued for playback.
        await model.emit(chunk("d"))
        with pytest.raises(BufferError, match="max_buffered_audio_bytes"):
            await anext(events)


async def test_raw_audio_delta_includes_server_event_id_in_overhead() -> None:
    model = ScriptedRealtimeModel()
    async with await runner(model, 7).run() as session:
        events = aiter(session)
        assert (await anext(events)).type == "history_updated"
        # The audio fits exactly, but the three IDs together exceed the raw payload's allowance.
        frame = json.loads(audio_frame())
        frame["event_id"] = "e" * 511
        await model.emit(RealtimeModelRawServerEvent(data=frame), audio())
        with pytest.raises(BufferError, match="max_buffered_audio_bytes"):
            await anext(events)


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
    options: RealtimeModelConfig = {"api_key": "test"}
    if not deferred:
        # Keep the short audio frame unplayed so speech always triggers truncation.
        tracker = RealtimePlaybackTracker()
        tracker.on_play_ms("i", 0, 0)
        options["playback_tracker"] = tracker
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
        async with await run.run(model_config=options) as session:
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


@pytest.mark.parametrize("first_limit", [None, 7])
async def test_retry_after_socket_teardown_cannot_disconnect_next_session(
    first_limit: int | None,
) -> None:
    model, first, second = two_connections()
    first.close.side_effect = ConnectionError("close failed")
    run = runner(model, 7)
    config: RealtimeModelConfig = {"api_key": "test"}
    old = await runner(model, first_limit).run(model_config=config)
    await old.enter()
    with pytest.raises(ConnectionError, match="close failed"):
        await old.close()
    async with await run.run(model_config=config) as new:
        await old.close()
        second.close.assert_not_awaited()
        await new.send_audio(b"next")
    second.close.assert_awaited_once()


@pytest.mark.parametrize("next_limit", [None, 2])
async def test_cancelled_transport_close_cannot_disconnect_next_session(
    next_limit: int | None,
) -> None:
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
    # Custom models have no release signal other than a successful close.
    with pytest.raises(AssertionError, match="Already connected"):
        await (await runner(model, next_limit).run()).enter()
    await old.close()
    async with await runner(model, next_limit).run() as new:
        await old.close()
        await new.send_audio(b"new")
        assert model.close_calls == 2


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


async def test_overflow_close_retries_until_custom_transport_releases(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The scripted model normally releases the connection before raising a close error.
    failed, started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Model(ScriptedRealtimeModel):
        attempts = 0

        async def close(self) -> None:
            self.attempts += 1
            if self.attempts == 1:
                failed.set()
                raise ConnectionError("SYNTHETIC_CLOSE_DETAIL")
            if self.attempts == 2:
                started.set()
                await release.wait()
                raise asyncio.CancelledError
            await super().close()

    model = Model(strict=False)
    run = runner(model, 2)
    session = await run.run()
    await session.enter()
    await model.emit(audio())
    with pytest.raises(BufferError, match="max_buffered_audio_bytes"):
        await anext(aiter(session))
    await asyncio.wait_for(failed.wait(), timeout=2)
    assert model.connected and not model.listeners
    refused = await run.run()
    with pytest.raises(AssertionError, match="Already connected"):
        await refused.enter()
    await refused.close()
    assert model.connected

    retry = asyncio.create_task(session.close())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        with pytest.raises(AssertionError, match="Already connected"):
            await (await run.run()).enter()
    finally:
        release.set()
        await retry
    assert model.connected
    with pytest.raises(BufferError):
        await anext(aiter(session))
    await session.close()
    assert not model.connected
    assert model.attempts == 3
    assert all("SYNTHETIC_CLOSE_DETAIL" not in repr(vars(record)) for record in caplog.records)
    async with await run.run() as new:
        await session.close()
        await new.send_audio(b"new")
        assert model.connected


async def test_listener_failure_does_not_strand_overflow_during_connect() -> None:
    # Exercise cancellation while registration cleanup fails before releasing the listener.
    cancelled = asyncio.Event()

    class Model(ScriptedRealtimeModel):
        removals = 0

        async def connect(self, options: RealtimeModelConfig) -> None:
            try:
                await self.listeners[0].on_event(audio())
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        def remove_listener(self, listener: RealtimeModelListener) -> None:
            self.removals += 1
            if self.removals == 1:
                raise RuntimeError("SYNTHETIC_LISTENER_FAILURE")
            super().remove_listener(listener)

    model = Model()
    session = await runner(model, 2).run()
    with pytest.raises(BufferError) as caught:
        await asyncio.wait_for(session.enter(), timeout=2)
    assert_safe_error(caught.value)
    assert cancelled.is_set()
    await session.close()
    assert not model.listeners
    assert model.close_calls == 1


@pytest.mark.parametrize("other_limit", [None, 2])
async def test_pending_entry_cannot_update_another_custom_session(other_limit: int | None) -> None:
    started, resume = asyncio.Event(), asyncio.Event()

    async def instructions(*args: Any) -> str:
        started.set()
        await resume.wait()
        return "second"

    model = ScriptedRealtimeModel(strict=False)
    async with await runner(model, 2).run() as owner:
        peer = await RealtimeRunner(
            RealtimeAgent(name="peer", instructions=instructions),
            model=model,
            config={"max_buffered_audio_bytes": other_limit},
        ).run()
        entry = asyncio.create_task(peer.enter())
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            with pytest.raises(AssertionError, match="Not connected"):
                await peer.update_agent(RealtimeAgent(name="other"))
        finally:
            resume.set()
            await asyncio.gather(entry, return_exceptions=True)
        with pytest.raises(AssertionError, match="Already connected"):
            await entry
        await peer.close()
        assert not model.sent_events
        await owner.send_audio(b"still connected")


@pytest.mark.parametrize("next_limit", [None, 2])
@pytest.mark.parametrize("drop_session", [False, True])
async def test_failed_custom_close_blocks_entry_before_tool_delivery(
    next_limit: int | None,
    drop_session: bool,
) -> None:
    # The old connection can still deliver events until close succeeds.
    calls = []

    @function_tool
    async def record() -> str:
        calls.append("called")
        return "ok"

    class Model(ScriptedRealtimeModel):
        failed = False

        async def connect(self, options: RealtimeModelConfig) -> None:
            if self.connected:
                await self.emit(
                    RealtimeModelToolCallEvent(name=record.name, call_id="old", arguments="{}")
                )
            await super().connect(options)

        async def close(self) -> None:
            if not self.failed:
                self.failed = True
                raise ConnectionError("still connected")
            await super().close()

    model = Model(strict=False)

    async def overflow() -> None:
        with pytest.raises(BufferError):
            async with await runner(model, 2).run() as session:
                await model.emit(audio())
                await anext(aiter(session))

    old = None
    if drop_session:
        await overflow()
        # Let the cleanup task's done callbacks release the last transient references.
        await asyncio.sleep(0)
        gc.collect()
    else:
        old = await runner(model, 2).run()
        with pytest.raises(BufferError):
            async with old:
                await model.emit(audio())
                await anext(aiter(old))
    assert model.connected
    run = RealtimeRunner(
        RealtimeAgent(name="new", tools=[record]),
        model=model,
        config={"max_buffered_audio_bytes": next_limit, "async_tool_calls": False},
    )
    new = await run.run()
    with pytest.raises(AssertionError, match="Already connected"):
        await new.enter()
    assert not calls
    assert not model.sent_events
    assert not model.listeners
    if old is None:
        await model.close()
        return
    await old.close()
    assert not model.connected
    async with new:
        await old.close()
        await model.emit(
            RealtimeModelToolCallEvent(name=record.name, call_id="new", arguments="{}")
        )
        assert calls == ["called"]
        assert model.connected


class _SerializedModel(ScriptedRealtimeModel):
    """Queue connect calls behind a transport slot released only by close."""

    def __init__(self) -> None:
        super().__init__(strict=False)
        self.slot = asyncio.Lock()
        self.waiting = asyncio.Event()

    async def connect(self, options: RealtimeModelConfig) -> None:
        if self.slot.locked():
            self.waiting.set()
        await self.slot.acquire()
        await super().connect(options)

    async def close(self) -> None:
        await super().close()
        self.slot.release()


async def test_default_close_releases_a_waiting_custom_connection() -> None:
    model = _SerializedModel()
    run = runner(model, None)
    first = await run.run()
    second = await run.run()
    await first.enter()
    entry = asyncio.create_task(second.enter())
    try:
        await asyncio.wait_for(model.waiting.wait(), timeout=2)
        await asyncio.wait_for(first.close(), timeout=2)
        await asyncio.wait_for(entry, timeout=2)
        await second.send_audio(b"new")
        assert model.listeners == (second,)
        assert model.connected
    finally:
        entry.cancel()
        await asyncio.gather(entry, return_exceptions=True)
        if not entry.cancelled() and entry.exception() is None:
            await second.close()
    assert model.close_calls == 2
    assert not model.slot.locked()


async def test_closing_waiter_after_unregister_error_preserves_active_connection() -> None:
    class Model(_SerializedModel):
        fail_remove = True

        def remove_listener(self, listener: RealtimeModelListener) -> None:
            if self.fail_remove:
                self.fail_remove = False
                raise RuntimeError("unregister failed")
            super().remove_listener(listener)

    model = Model()
    run = runner(model, None)
    owner, waiter = await run.run(), await run.run()
    await owner.enter()
    entry = asyncio.create_task(waiter.enter())
    try:
        await asyncio.wait_for(model.waiting.wait(), timeout=2)
        with pytest.raises(RuntimeError, match="unregister failed"):
            await asyncio.wait_for(waiter.close(), timeout=2)
        with pytest.raises(asyncio.CancelledError):
            await entry
        await waiter.close()
        assert model.listeners == (owner,)
        assert model.close_calls == 0
        await owner.send_audio(b"still connected")
    finally:
        entry.cancel()
        await asyncio.gather(entry, return_exceptions=True)
        if model.connected:
            await owner.close()
    assert model.close_calls == 1
    assert not model.slot.locked()


@pytest.mark.parametrize("with_tool", [False, True], ids=["idle", "tool"])
async def test_failed_startup_releases_partial_connection_to_waiter(with_tool: bool) -> None:
    started, cancelled = asyncio.Event(), asyncio.Event()

    @function_tool
    async def startup() -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return "done"

    class Model(_SerializedModel):
        async def connect(self, options: RealtimeModelConfig) -> None:
            await super().connect(options)
            if len(self.connect_calls) == 1:
                if with_tool:
                    await self.emit(
                        RealtimeModelToolCallEvent(name="startup", call_id="old", arguments="{}")
                    )
                else:
                    started.set()
                await self.waiting.wait()
                raise ConnectionError("setup failed")

    model = Model()
    first = await RealtimeRunner(RealtimeAgent(name="first", tools=[startup]), model=model).run()
    second = await runner(model, None).run()
    opening = asyncio.create_task(first.enter())
    await asyncio.wait_for(started.wait(), timeout=2)
    entry = asyncio.create_task(second.enter())
    try:
        with pytest.raises(ConnectionError, match="setup failed"):
            await asyncio.wait_for(opening, timeout=2)
        await first.close()
        assert cancelled.is_set() is with_tool
        assert model.close_calls == 1
        await asyncio.wait_for(entry, timeout=2)
        await first.close()
        assert model.listeners == (second,)
        await second.send_audio(b"new")
    finally:
        entry.cancel()
        await asyncio.gather(entry, return_exceptions=True)
        if not entry.cancelled() and entry.exception() is None:
            await second.close()
    assert model.close_calls == 2
    assert not model.slot.locked()


async def test_cancelled_waiter_with_broadcast_work_cannot_take_over_close() -> None:
    started, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @function_tool
    async def hold() -> str:
        started.set()
        await asyncio.Event().wait()
        return "done"

    class Model(_SerializedModel):
        async def close(self) -> None:
            if not closing.is_set():
                closing.set()
                await release.wait()
            await super().close()

    model = Model()
    run = RealtimeRunner(RealtimeAgent(name="voice", tools=[hold]), model=model)
    owner, waiter = await run.run(), await run.run()
    await owner.enter()
    entry = asyncio.create_task(waiter.enter())
    await asyncio.wait_for(model.waiting.wait(), timeout=2)
    # The active connection broadcasts to both listeners before releasing its slot.
    await model.emit(RealtimeModelToolCallEvent(name="hold", call_id="broadcast", arguments="{}"))
    await asyncio.wait_for(started.wait(), timeout=2)
    teardown = asyncio.create_task(owner.close())
    try:
        await asyncio.wait_for(closing.wait(), timeout=2)
        entry.cancel()
        with pytest.raises(asyncio.CancelledError):
            await entry
        await asyncio.wait_for(waiter.close(), timeout=2)
        assert model.connected and model.slot.locked()
        assert model.close_calls == 0
    finally:
        release.set()
        await teardown
    assert model.close_calls == 1
    async with await run.run() as new:
        await waiter.close()
        await new.send_audio(b"new")


async def test_close_retry_after_slot_release_preserves_successful_waiter() -> None:
    class Model(_SerializedModel):
        fail_remove = True

        def remove_listener(self, listener: RealtimeModelListener) -> None:
            if self.fail_remove:
                self.fail_remove = False
                raise RuntimeError("unregister failed")
            super().remove_listener(listener)

        async def close(self) -> None:
            await super().close()
            if self.close_calls == 1:
                raise ConnectionError("failed after release")

    model = Model()
    run = runner(model, None)
    owner, waiter = await run.run(), await run.run()
    await owner.enter()
    entry = asyncio.create_task(waiter.enter())
    await asyncio.wait_for(model.waiting.wait(), timeout=2)
    with pytest.raises(ConnectionError, match="failed after release"):
        await owner.close()
    await asyncio.wait_for(entry, timeout=2)
    await owner.close()
    assert model.listeners == (waiter,)
    assert model.close_calls == 1 and model.slot.locked()
    await waiter.send_audio(b"new")
    await waiter.close()
    assert model.close_calls == 2 and not model.slot.locked()


async def test_model_rolls_back_partial_startup_during_previous_close() -> None:
    released, finish, started = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @function_tool
    async def startup() -> str:
        started.set()
        await asyncio.Event().wait()
        return "done"

    class Model(_SerializedModel):
        async def connect(self, options: RealtimeModelConfig) -> None:
            await super().connect(options)
            if len(self.connect_calls) == 2:
                await self.emit(
                    RealtimeModelToolCallEvent(name="startup", call_id="new", arguments="{}")
                )
                await started.wait()
                # Only the model knows it acquired the slot before the prior close returned.
                await super().close()
                raise ConnectionError("setup failed")

        async def close(self) -> None:
            await super().close()
            if self.close_calls == 1:
                released.set()
                await finish.wait()

    model = Model()
    run = runner(model, None)
    owner = await run.run()
    await owner.enter()
    second = await RealtimeRunner(RealtimeAgent(name="second", tools=[startup]), model=model).run()
    entry = asyncio.create_task(second.enter())
    await asyncio.wait_for(model.waiting.wait(), timeout=2)
    closing = asyncio.create_task(owner.close())
    try:
        await asyncio.wait_for(released.wait(), timeout=2)
        with pytest.raises(ConnectionError, match="setup failed"):
            await asyncio.wait_for(entry, timeout=2)
    finally:
        finish.set()
        await closing
    await second.close()
    assert model.close_calls == 2
    assert not model.slot.locked()
    async with await run.run() as third:
        await owner.close()
        await second.close()
        await third.send_audio(b"third")


async def test_successful_waiter_revokes_failed_startup_sends() -> None:
    started, stopping, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @function_tool
    async def startup() -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopping.set()
            await finish.wait()
        return "done"

    class Model(_SerializedModel):
        async def connect(self, options: RealtimeModelConfig) -> None:
            await super().connect(options)
            if len(self.connect_calls) == 1:
                await self.emit(
                    RealtimeModelToolCallEvent(name="startup", call_id="old", arguments="{}")
                )
                await self.waiting.wait()
                # The model releases its own failed attempt before reporting the failure.
                await self.close()
                raise ConnectionError("setup failed")

    model = Model()
    old = await RealtimeRunner(RealtimeAgent(name="old", tools=[startup]), model=model).run()
    new = await runner(model, None).run()
    opening = asyncio.create_task(old.enter())
    await asyncio.wait_for(started.wait(), timeout=2)
    try:
        await asyncio.wait_for(new.enter(), timeout=2)
        with pytest.raises(ConnectionError, match="setup failed"):
            await opening
        await asyncio.wait_for(stopping.wait(), timeout=2)
        with pytest.raises(AssertionError, match="Not connected"):
            await old.send_audio(b"stale")
        finish.set()
        await old.close()
        with pytest.raises(AssertionError, match="Not connected"):
            await old.interrupt()
        assert not model.sent_events
        await new.send_audio(b"new")
        assert model.close_calls == 1
    finally:
        finish.set()
        await old.close()
        await new.close()


async def test_cancelled_setup_rollback_releases_the_live_socket() -> None:
    # A transport double controls the settings write and cancellation of an early response.
    model, first, second = two_connections()
    writing, responding, joining = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def frames() -> Any:
        await asyncio.Event().wait()
        yield "{}"

    async def send(payload: str) -> None:
        if json.loads(payload)["type"] == "session.update":
            writing.set()
            await responding.wait()
            raise ConnectionError("setup failed")
        responding.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            joining.set()
            await asyncio.Event().wait()

    first.__aiter__.side_effect = frames
    first.send.side_effect = send
    run = runner(model, 3)
    config: RealtimeModelConfig = {"api_key": "test"}
    old = await run.run(model_config=config)
    entry = asyncio.create_task(old.enter())
    try:
        await asyncio.wait_for(writing.wait(), timeout=2)
        await old.model.send_event(RealtimeModelSendRawMessage({"type": "response.create"}))
        await asyncio.wait_for(joining.wait(), timeout=2)
        entry.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(entry, timeout=2)
    finally:
        responding.set()
        entry.cancel()
        await asyncio.gather(entry, return_exceptions=True)
        await asyncio.wait_for(old.close(), timeout=2)
    first.close.assert_awaited_once()
    async with await run.run(model_config=config) as new:
        await new.send_audio(b"next")
        assert second.send.await_count == 2


async def test_tool_output_resuming_after_overflow_cannot_start_a_response() -> None:
    # Suspend a direct public send after the item write and before response creation.
    model, first, second = two_connections()
    paused, resume = asyncio.Event(), asyncio.Event()
    listener = AsyncMock(spec=RealtimeModelListener)
    errors = []

    async def observe(event: Any) -> None:
        if event.type == "item_updated":
            paused.set()
            await resume.wait()
        if isinstance(event, RealtimeModelExceptionEvent):
            errors.append(event.exception)

    listener.on_event.side_effect = observe
    model.add_listener(listener)
    run = runner(model, 3)
    config: RealtimeModelConfig = {"api_key": "test"}
    async with await run.run(model_config=config) as old:
        call = RealtimeModelToolCallEvent(name="lookup", call_id="c", arguments="{}", id="item")
        send = asyncio.create_task(
            old.model.send_event(RealtimeModelSendToolOutput(call, "ok", start_response=True))
        )
        try:
            await asyncio.wait_for(paused.wait(), timeout=2)
            await old.on_event(raw_delta())
            await asyncio.wait_for(old.close(), timeout=2)
            first.close.assert_awaited_once()
        finally:
            resume.set()
        with pytest.raises(BufferError) as caught:
            await asyncio.wait_for(send, timeout=2)
        assert_safe_error(caught.value)
    async with await run.run(model_config=config) as new:
        await new.send_audio(b"next")
    assert [json.loads(c.args[0])["type"] for c in second.send.await_args_list] == [
        "session.update",
        "input_audio_buffer.append",
    ]
    assert not errors


@pytest.mark.parametrize("cancel", [False, True], ids=["error", "cancelled"])
async def test_failed_limited_entry_retains_partial_connection_until_close(cancel: bool) -> None:
    # The scripted model normally rolls back its connection on setup failure.
    connected, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Model(ScriptedRealtimeModel):
        def add_listener(self, listener: RealtimeModelListener) -> None:
            assert not self.connected, "A replacement could receive the previous conversation."
            super().add_listener(listener)

        async def connect(self, options: RealtimeModelConfig) -> None:
            await super().connect(options)
            if not connected.is_set():
                connected.set()
                if cancel:
                    await asyncio.Event().wait()
                raise ConnectionError("startup failed")

        async def close(self) -> None:
            if not closing.is_set():
                closing.set()
                await release.wait()
                raise ConnectionError("close failed")
            await super().close()

    model = Model(strict=False)
    old = await runner(model, 3).run()
    new = await runner(model, None).run()
    entry = asyncio.create_task(old.enter())
    try:
        await asyncio.wait_for(connected.wait(), timeout=2)
        if cancel:
            entry.cancel()
        with pytest.raises(
            asyncio.CancelledError if cancel else ConnectionError,
            match=None if cancel else "startup failed",
        ):
            await asyncio.wait_for(entry, timeout=2)
        await asyncio.wait_for(closing.wait(), timeout=2)
        assert model.connected and not model.listeners
        with pytest.raises(AssertionError, match="Already connected"):
            await new.enter()
        # Join the pending cleanup before allowing the first close to fail.
        asyncio.get_running_loop().call_soon(release.set)
        with pytest.raises(ConnectionError, match="close failed"):
            await old.close()
    finally:
        release.set()
        if not entry.done():
            entry.cancel()
        await asyncio.gather(entry, return_exceptions=True)

    with pytest.raises(AssertionError, match="Already connected"):
        await new.enter()
    await old.close()
    assert not model.connected
    async with new:
        await old.close()
        await new.send_audio(b"next")
        assert model.connected and model.listeners == (new,)
        assert model.close_calls == 1


# This interface-only adapter cannot participate in model-lifetime reservations.
class _SlottedModel:
    __slots__ = ("transport",)

    def __init__(self, transport: ScriptedRealtimeModel) -> None:
        self.transport = transport

    def add_listener(self, listener: RealtimeModelListener) -> None:
        self.transport.add_listener(listener)

    def remove_listener(self, listener: RealtimeModelListener) -> None:
        self.transport.remove_listener(listener)

    async def connect(self, options: RealtimeModelConfig) -> None:
        await self.transport.connect(options)

    async def send_event(self, event: Any) -> None:
        await self.transport.send_event(event)

    async def close(self) -> None:
        await self.transport.close()


@pytest.mark.parametrize(("limit", "slotted"), [(None, False), (None, True), (3, False)])
async def test_failed_entry_closes_transport_even_when_listener_removal_requires_it(
    limit: int | None,
    slotted: bool,
) -> None:
    # This transport cannot unregister a listener while its failed connection is live.
    closing, release = asyncio.Event(), asyncio.Event()

    class Model(ScriptedRealtimeModel):
        async def connect(self, options: RealtimeModelConfig) -> None:
            await super().connect(options)
            if len(self.connect_calls) == 1:
                raise ConnectionError("setup failed")

        def remove_listener(self, listener: RealtimeModelListener) -> None:
            if self.connected and len(self.connect_calls) == 1:
                raise RuntimeError("still connected")
            super().remove_listener(listener)

        async def close(self) -> None:
            closing.set()
            await release.wait()
            await super().close()

    model = Model(strict=False)
    run = runner(cast(RealtimeModel, _SlottedModel(model)) if slotted else model, limit)
    old = await run.run()
    try:
        with pytest.raises(ConnectionError, match="setup failed"):
            await old.enter()
        await asyncio.wait_for(closing.wait(), timeout=2)
        asyncio.get_running_loop().call_soon(release.set)
        with pytest.raises(RuntimeError, match="still connected"):
            await old.close()
    finally:
        release.set()

    assert not model.connected
    async with await run.run() as new:
        await old.close()
        assert model.listeners == (new,)
        await new.send_audio(b"next")
        assert model.close_calls == 1


@pytest.mark.parametrize("limit", [None, 3])
async def test_failed_entry_releases_reservation_even_when_unregister_fails(
    limit: int | None,
) -> None:
    # Simulate a custom transport rejecting setup and failing its first unregister.
    removed = asyncio.Event()

    class Model(ScriptedRealtimeModel):
        fail_connect = True
        fail_remove = True

        async def connect(self, options: RealtimeModelConfig) -> None:
            if self.fail_connect:
                self.fail_connect = False
                raise ConnectionError("failed setup")
            await super().connect(options)

        def remove_listener(self, listener: RealtimeModelListener) -> None:
            if self.fail_remove:
                self.fail_remove = False
                raise RuntimeError("failed unregister")
            super().remove_listener(listener)
            removed.set()

    model = Model(strict=False)
    old = await runner(model, limit).run()
    with pytest.raises(ConnectionError, match="failed setup"):
        await old.enter()
    await asyncio.wait_for(removed.wait(), timeout=2)
    assert model.close_calls == 1
    async with await runner(model, 3).run() as new:
        assert model.listeners == (new,)
        await old.close()
        await new.send_audio(b"next")
        assert model.connected
        assert model.close_calls == 1
    assert model.close_calls == 2


@pytest.mark.parametrize("slotted", [False, True])
async def test_failed_unlimited_entry_cannot_close_another_custom_session(slotted: bool) -> None:
    # The model rejects a second connection and fails the first attempt to unregister it.
    class Model(ScriptedRealtimeModel):
        fail_remove = True

        def remove_listener(self, listener: RealtimeModelListener) -> None:
            if self.fail_remove:
                self.fail_remove = False
                raise RuntimeError("failed unregister")
            super().remove_listener(listener)

    model = Model(strict=False)
    run = runner(cast(RealtimeModel, _SlottedModel(model)) if slotted else model, None)
    async with await run.run() as owner:
        other = await run.run()
        with pytest.raises(AssertionError, match="Already connected"):
            await other.enter()
        await other.close()
        assert model.listeners == (owner,)
        assert model.close_calls == 0
        await owner.send_audio(b"next")
    assert model.close_calls == 1


@pytest.mark.parametrize("first_failure", [0, 1])
async def test_failed_custom_attempts_retire_only_their_own_reservations(
    first_failure: int,
) -> None:
    # Control the completion order while retaining both failed sessions across recovery.
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]

    class Model(ScriptedRealtimeModel):
        attempts = 0

        async def connect(self, options: RealtimeModelConfig) -> None:
            index = self.attempts
            self.attempts += 1
            if index < 2:
                entered[index].set()
                await release[index].wait()
                raise ConnectionError("offline")
            await super().connect(options)

    model = Model(strict=False)
    default = runner(model, None)
    limited = runner(model, 3)
    sessions = [await default.run(), await default.run()]
    tasks = []
    try:
        for index, session in enumerate(sessions):
            tasks.append(asyncio.create_task(session.enter()))
            await asyncio.wait_for(entered[index].wait(), timeout=2)
        for index in (first_failure, 1 - first_failure):
            release[index].set()
            with pytest.raises(ConnectionError, match="offline"):
                await asyncio.wait_for(tasks[index], timeout=2)
            if index == first_failure:
                with pytest.raises(AssertionError, match="Already connected"):
                    await (await limited.run()).enter()
    finally:
        for event in release:
            event.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    async with await limited.run() as recovered:
        for session in sessions:
            await session.close()
        await recovered.send_audio(b"next")
        assert model.listeners == (recovered,)
        assert model.attempts == 3
        assert model.connected


async def test_slotted_custom_model_without_weakrefs_preserves_unlimited_reuse() -> None:
    model = _SlottedModel(ScriptedRealtimeModel(strict=False))
    transport = cast(RealtimeModel, model)
    with pytest.raises(ValueError, match="weak references") as caught:
        await runner(transport, 2).run(model_config={"api_key": "SYNTHETIC_KEY"})
    assert_safe_error(caught.value)
    assert not model.transport.connect_calls
    run = RealtimeRunner(RealtimeAgent(name="voice"), model=transport)
    for _ in range(2):
        async with await run.run() as session:
            await session.send_audio(b"ok")
    assert len(model.transport.sent_events) == model.transport.close_calls == 2
    assert not model.transport.listeners


@pytest.mark.parametrize("fail_unregister", [False, True])
async def test_partial_listener_registration_rolls_back_before_reuse(fail_unregister: bool) -> None:
    # A custom model can install the listener before startup delivery fails.
    class Model(ScriptedRealtimeModel):
        fail_registration = True
        retry_remove = fail_unregister

        def add_listener(self, listener: RealtimeModelListener) -> None:
            super().add_listener(listener)
            if self.fail_registration:
                self.fail_registration = False
                raise ConnectionError("startup delivery failed")

        def remove_listener(self, listener: RealtimeModelListener) -> None:
            if self.retry_remove:
                self.retry_remove = False
                raise RuntimeError("unregister failed")
            super().remove_listener(listener)

    model = Model(strict=False)
    run = runner(model, 3)
    old = await run.run()
    with pytest.raises(ConnectionError, match="startup delivery failed"):
        await old.enter()
    assert not model.connect_calls
    async with await run.run() as new:
        await old.close()
        assert model.listeners == (new,)
        assert model.close_calls == 0
        await new.send_audio(b"next")
        assert model.connected
    assert not model.listeners
    assert model.close_calls == 1


@pytest.mark.parametrize("phase", ["settings", "failed_connect"])
async def test_unlimited_close_before_acquisition_excludes_limited_entry(phase: str) -> None:
    # Hold teardown until a competing session has attempted to acquire the same transport.
    resolving, finish_settings = asyncio.Event(), asyncio.Event()
    closing, finish_close = asyncio.Event(), asyncio.Event()

    async def instructions(*args: Any) -> str:
        resolving.set()
        await finish_settings.wait()
        return "ready"

    class Model(ScriptedRealtimeModel):
        fail_connect = phase == "failed_connect"
        fail_close = True

        async def connect(self, options: RealtimeModelConfig) -> None:
            if self.fail_connect:
                self.fail_connect = False
                raise ConnectionError("setup failed")
            await super().connect(options)

        async def close(self) -> None:
            closing.set()
            await finish_close.wait()
            if self.fail_close:
                self.fail_close = False
                raise ConnectionError("teardown failed")
            await super().close()

    model = Model(strict=False)
    old = await RealtimeRunner(
        RealtimeAgent(name="old", instructions=instructions), model=model
    ).run()
    new = await runner(model, 3).run()
    entry = asyncio.create_task(old.enter())
    await asyncio.wait_for(resolving.wait(), timeout=2)
    if phase == "failed_connect":
        finish_settings.set()
        with pytest.raises(ConnectionError, match="setup failed"):
            await entry
    teardown = asyncio.create_task(old.close())
    try:
        await asyncio.wait_for(closing.wait(), timeout=2)
        with pytest.raises(AssertionError, match="Already connected"):
            await new.enter()
    finally:
        finish_close.set()
        finish_settings.set()
        await asyncio.gather(entry, teardown, return_exceptions=True)
    if phase == "settings":
        with pytest.raises(UserError, match="closed"):
            await entry
    with pytest.raises(ConnectionError, match="teardown failed"):
        await teardown
    with pytest.raises(AssertionError, match="Already connected"):
        await new.enter()
    await old.close()
    async with new:
        await old.close()
        await new.send_audio(b"next")
        assert model.connected
        assert model.listeners == (new,)


@pytest.mark.parametrize(("first_limit", "second_limit"), [(3, None), (None, 3), (3, 3)])
async def test_native_session_reserves_before_subclass_setup(
    first_limit: int | None, second_limit: int | None
) -> None:
    # A native subclass can suspend before delegating to the WebSocket implementation.
    started, resume = asyncio.Event(), asyncio.Event()

    class Model(OpenAIRealtimeWebSocketModel):
        async def connect(self, options: RealtimeModelConfig) -> None:
            if not started.is_set():
                started.set()
                await resume.wait()
            await asyncio.wait_for(super().connect(options), timeout=2)

    model = Model()
    socket = AsyncMock()
    model._create_websocket_connection = AsyncMock(return_value=socket)
    config: RealtimeModelConfig = {"api_key": "test"}
    first = await runner(model, first_limit).run(model_config=config)
    second = await runner(model, second_limit).run(model_config=config)
    entry = asyncio.create_task(first.enter())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        with pytest.raises(AssertionError, match="Already connected"):
            await second.enter()
        await second.close()
        with pytest.raises(AssertionError, match="Already connected"):
            await model.connect(config)
        resume.set()
        await asyncio.wait_for(entry, timeout=2)
        await first.send_audio(b"next")
        socket.close.assert_not_awaited()
        assert socket.send.await_count == 2
    finally:
        resume.set()
        await asyncio.gather(entry, return_exceptions=True)
        await first.close()
    socket.close.assert_awaited_once()


async def test_failed_unlimited_startup_cannot_send_tool_output_to_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A startup tool can outlive the cleanup grace period and finish after model reuse.
    monkeypatch.setattr("agents.realtime.session._BACKGROUND_TASK_CANCEL_GRACE_SECONDS", 0)
    started, cancelled, release, finished = (asyncio.Event() for _ in range(4))

    @function_tool
    async def slow_tool() -> str:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
        finished.set()
        return "old result"

    class Model(ScriptedRealtimeModel):
        fail = True

        async def connect(self, options: RealtimeModelConfig) -> None:
            await super().connect(options)
            if self.fail:
                self.fail = False
                await self.emit(
                    RealtimeModelToolCallEvent(name="slow_tool", call_id="old", arguments="{}")
                )
                await started.wait()
                raise ConnectionError("setup failed")

    model = Model(strict=False)
    old = await RealtimeRunner(RealtimeAgent(name="old", tools=[slow_tool]), model=model).run()
    try:
        with pytest.raises(ConnectionError, match="setup failed"):
            await asyncio.wait_for(old.enter(), timeout=2)
        await asyncio.wait_for(cancelled.wait(), timeout=2)
        await old.close()
        assert not model.connected
        assert model.close_calls == 1
        async with await runner(model, 3).run() as new:
            release.set()
            await asyncio.wait_for(finished.wait(), timeout=2)
            await old.close()
            assert not model.sent_events
            await new.send_audio(b"next")
            assert model.connected
    finally:
        release.set()
        await old.close()
