from __future__ import annotations

import asyncio
import gc
import sys
import weakref
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any, cast

import numpy as np
import pytest

from agents import _debug
from agents.voice import (
    AudioInput,
    StreamedAudioInput,
    TTSModelSettings,
    VoicePipeline,
    VoicePipelineConfig,
    VoiceStreamEvent,
    VoiceStreamEventAudio,
    VoiceStreamEventLifecycle,
)
from agents.voice.testing import (
    ScriptedSTTModel,
    ScriptedTranscriptionSession,
    ScriptedTTSModel,
    ScriptedVoiceWorkflow,
    pcm16_samples,
)

from .helpers import extract_events


class GatedTTS(ScriptedTTSModel):
    # Scripted results alone cannot suspend individual calls or expose cancellation.
    def __init__(self, count: int, error: Exception | None = None) -> None:
        super().__init__([[pcm16_samples([i + 1])] for i in range(count)])
        self.gates = [asyncio.Event() for _ in range(count)]
        self.finished = [asyncio.Event() for _ in range(count)]
        self.started: asyncio.Queue[int] = asyncio.Queue()
        self.active = 0
        self.peak = 0
        self.count = 0
        self.errors = dict.fromkeys(range(count), error) if error is not None else {}
        self.failed: list[int] = []

    async def run(self, text: str, settings: TTSModelSettings) -> AsyncIterator[bytes]:
        index = self.count
        self.count += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.started.put_nowait(index)
        try:
            async for chunk in super().run(text, settings):
                await self.gates[index].wait()
                if index in self.errors:
                    self.failed.append(index)
                    raise self.errors[index]
                yield chunk
        finally:
            self.active -= 1
            self.finished[index].set()

    def release_all(self) -> None:
        for gate in self.gates:
            gate.set()


def pipeline(
    workflow: ScriptedVoiceWorkflow, tts: ScriptedTTSModel, **limits: Any
) -> VoicePipeline:
    return VoicePipeline(
        workflow=workflow,
        stt_model=ScriptedSTTModel("input", sessions=[["input"]]),
        tts_model=tts,
        config=VoicePipelineConfig(
            tracing_disabled=True,
            tts_settings=TTSModelSettings(buffer_size=1, text_splitter=lambda text: (text, "")),
        ),
        **limits,
    )


async def checkpoint() -> None:
    # Flush both completion callbacks and any provider calls they admit.
    for _ in range(2):
        ready = asyncio.Event()
        asyncio.get_running_loop().call_soon(ready.set)
        await ready.wait()


def audio() -> AudioInput:
    return AudioInput(buffer=np.zeros(1, dtype=np.int16))


@pytest.mark.parametrize("name", ["max_concurrent_tts_calls", "max_buffered_audio_bytes"])
@pytest.mark.parametrize("value", [True, False, 0, -1, 1.5, "2"])
def test_limits_reject_invalid_values(name: str, value: Any) -> None:
    with pytest.raises(ValueError, match=name):
        pipeline(ScriptedVoiceWorkflow(), ScriptedTTSModel(), **{name: value})


@pytest.mark.asyncio
async def test_omitted_limits_allow_producer_to_finish_before_reading() -> None:
    tts = ScriptedTTSModel([[pcm16_samples([1])], [pcm16_samples([2])]])
    result = await pipeline(ScriptedVoiceWorkflow([["first", "second"]]), tts).run(audio())
    assert result.text_generation_task is not None
    await asyncio.wait_for(result.text_generation_task, 5)
    events, chunks = await extract_events(result)
    assert events == ["turn_started", "audio", "audio", "turn_ended", "session_ended"]
    assert b"".join(chunks) == pcm16_samples([1, 2])


@pytest.mark.asyncio
@pytest.mark.parametrize("call_limit,buffer_limit", [(2, None), (2, 100), (None, 100), (2, 2)])
async def test_limits_preserve_audio_order(
    call_limit: int | None,
    buffer_limit: int | None,
) -> None:
    tts = GatedTTS(3)
    result = await pipeline(
        ScriptedVoiceWorkflow([["first", "second", "third"]]),
        tts,
        max_concurrent_tts_calls=call_limit,
        max_buffered_audio_bytes=buffer_limit,
    ).run(audio())
    assert result.text_generation_task is not None
    consumer: asyncio.Task[tuple[list[str], list[bytes]]] | None = None
    try:
        assert await asyncio.wait_for(tts.started.get(), 5) == 0
        if call_limit is None:
            tts.gates[0].set()
        assert await asyncio.wait_for(tts.started.get(), 5) == 1
        tts.gates[1].set()
        await asyncio.wait_for(tts.finished[1].wait(), 5)
        if buffer_limit == 2:
            await checkpoint()
            assert tts.count == 2
            tts.gates[0].set()
        consumer = asyncio.create_task(extract_events(result))
        assert await asyncio.wait_for(tts.started.get(), 5) == 2
        tts.gates[2].set()
        await asyncio.wait_for(tts.finished[2].wait(), 5)
        tts.gates[0].set()
        events, chunks = await asyncio.wait_for(consumer, 5)
        assert tts.peak == (call_limit or 1)
        assert b"".join(chunks) == pcm16_samples([1, 2, 3])
        assert events == ["turn_started", "audio", "audio", "audio", "turn_ended", "session_ended"]
    finally:
        tts.release_all()
        if consumer is not None:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
        result.text_generation_task.cancel()
        await asyncio.gather(result.text_generation_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("call_limit", [None, 1])
async def test_reader_pause_counts_transformed_audio(call_limit: int | None) -> None:
    tts = GatedTTS(2)
    second_offered = asyncio.Event()

    class Workflow(ScriptedVoiceWorkflow):
        async def run(self, transcription: str) -> AsyncIterator[str]:
            yield "first"
            await tts.finished[0].wait()
            second_offered.set()
            yield "second"

    voice = pipeline(
        Workflow(), tts, max_buffered_audio_bytes=8, max_concurrent_tts_calls=call_limit
    )
    voice.config.tts_settings.transform_data = lambda data: np.repeat(data, 4)
    result = await voice.run(audio())
    stream = cast(AsyncGenerator[VoiceStreamEvent, None], result.stream())
    assert result.text_generation_task is not None
    try:
        assert await asyncio.wait_for(tts.started.get(), 5) == 0
        tts.gates[0].set()
        await asyncio.wait_for(second_offered.wait(), 5)
        # Run an explicit scheduler checkpoint after the producer offers the second segment.
        await checkpoint()
        assert tts.count == 1
        assert not result.text_generation_task.done()
        started = await asyncio.wait_for(anext(stream), 5)
        assert isinstance(started, VoiceStreamEventLifecycle)
        assert started.event == "turn_started"
        first = await asyncio.wait_for(anext(stream), 5)
        assert isinstance(first, VoiceStreamEventAudio)
        assert first.data is not None
        assert first.data.tolist() == [1, 1, 1, 1]
        assert await asyncio.wait_for(tts.started.get(), 5) == 1
        tts.gates[1].set()

        async def read_remaining() -> list[VoiceStreamEvent]:
            return [event async for event in stream]

        remaining = await asyncio.wait_for(read_remaining(), 5)
        assert len(remaining) == 3
        assert isinstance(remaining[0], VoiceStreamEventAudio)
        assert remaining[0].data is not None
        assert remaining[0].data.tolist() == [2, 2, 2, 2]
        assert [
            event.event for event in remaining[1:] if isinstance(event, VoiceStreamEventLifecycle)
        ] == ["turn_ended", "session_ended"]
        assert tts.peak == 1
    finally:
        tts.release_all()
        await asyncio.wait_for(stream.aclose(), 5)
        result.text_generation_task.cancel()
        await asyncio.gather(result.text_generation_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_final_remainder_and_turns(streamed: bool) -> None:
    session = ScriptedTranscriptionSession(["one", "two"])
    tts = ScriptedTTSModel([[pcm16_samples([i])] for i in (1, 2)])
    voice = pipeline(
        ScriptedVoiceWorkflow(["unfinished", "also unfinished"]),
        tts,
        max_concurrent_tts_calls=1,
        max_buffered_audio_bytes=2,
    )
    voice.config.tts_settings.text_splitter = lambda text: ("", text)
    if streamed:
        voice.stt_model = ScriptedSTTModel(sessions=[session])
    result = await voice.run(StreamedAudioInput() if streamed else audio())
    events, chunks = await asyncio.wait_for(extract_events(result), 5)
    turns = 2 if streamed else 1
    assert events == ["turn_started", "audio", "turn_ended"] * turns + ["session_ended"]
    assert b"".join(chunks) == pcm16_samples([1, 2][:turns])
    if streamed:
        assert session.closed
        assert session.close_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("intro", [False, True])
async def test_tts_failure_stops_admission(intro: bool) -> None:
    error = RuntimeError("synthesis failed")
    tts = GatedTTS(3, error)
    workflow = ScriptedVoiceWorkflow(
        [["first", "second", "third"]], start=["hello", "more"] if intro else []
    )
    voice = pipeline(workflow, tts, max_concurrent_tts_calls=1)
    result = await voice.run(StreamedAudioInput() if intro else audio())
    assert result.text_generation_task is not None
    try:
        assert await asyncio.wait_for(tts.started.get(), 5) == 0
        tts.gates[0].set()
        with pytest.raises(RuntimeError) as caught:
            await asyncio.wait_for(extract_events(result), 5)
        assert caught.value is error
        if intro:
            assert isinstance(voice.stt_model, ScriptedSTTModel)
            assert voice.stt_model.session_calls == ()
        assert tts.count == 1
        assert tts.active == 0
        assert result.text_generation_task.done()
    finally:
        tts.release_all()
        result.text_generation_task.cancel()
        await asyncio.gather(result.text_generation_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("segments", [1, 2], ids=["gather", "waiting-admission"])
@pytest.mark.parametrize("fails", [False, True], ids=["audio-control", "provider-error"])
async def test_handled_tts_outcome_does_not_emit_unretrieved_exception(
    segments: int, fails: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", True)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", True)
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    diagnostics: list[tuple[str, str]] = []

    def record_diagnostic(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        # Retain only diagnostic text so the handler cannot keep failed tasks alive.
        diagnostics.append((context["message"], str(context.get("exception", ""))))

    async def run_and_release() -> weakref.ReferenceType[Any]:
        error = RuntimeError("synthetic private speech")
        tts = ScriptedTTSModel(
            [error] if fails else [[pcm16_samples([i + 1])] for i in range(segments)]
        )
        result = await pipeline(
            ScriptedVoiceWorkflow([["synthetic speech"] * segments]),
            tts,
            max_concurrent_tts_calls=1,
        ).run(audio())
        assert result.text_generation_task is not None
        # Awaiting the exposed producer is supported when audio buffering is unlimited.
        if fails:
            with pytest.raises(RuntimeError) as caught:
                await asyncio.wait_for(result.text_generation_task, 5)
            assert caught.value is error
            assert len(tts.calls) == 1
        else:
            await asyncio.wait_for(result.text_generation_task, 5)
            events, chunks = await extract_events(result)
            assert events == ["turn_started", *["audio"] * segments, "turn_ended", "session_ended"]
            assert b"".join(chunks) == pcm16_samples(list(range(1, segments + 1)))
        await checkpoint()
        return weakref.ref(result)

    gc.collect()
    loop.set_exception_handler(record_diagnostic)
    try:
        released = await run_and_release()
        # Error tracebacks form cycles; collect them while our loop handler is installed.
        gc.collect()
        assert released() is None
        assert diagnostics == []
        assert "synthetic private speech" not in caplog.text
        assert all(record.exc_info is None for record in caplog.records)
    finally:
        loop.set_exception_handler(previous_handler)


@pytest.mark.asyncio
async def test_first_tts_failure_survives_reverse_completion_order() -> None:
    earlier_call_error = RuntimeError("first call failed later")
    first_failure = RuntimeError("second call failed first")
    tts = GatedTTS(3)
    tts.errors = {0: earlier_call_error, 1: first_failure}
    result = await pipeline(
        ScriptedVoiceWorkflow([["first", "second", "third"]]),
        tts,
        max_concurrent_tts_calls=2,
    ).run(audio())
    assert result.text_generation_task is not None
    try:
        assert await asyncio.wait_for(tts.started.get(), 5) == 0
        assert await asyncio.wait_for(tts.started.get(), 5) == 1
        tts.gates[1].set()
        await asyncio.wait_for(tts.finished[1].wait(), 5)
        await asyncio.wait_for(
            asyncio.gather(result.text_generation_task, return_exceptions=True), 5
        )
        tts.gates[0].set()
        await asyncio.wait_for(tts.finished[0].wait(), 5)
        assert tts.failed == [1, 0]
        with pytest.raises(RuntimeError) as caught:
            await asyncio.wait_for(extract_events(result), 5)
        assert caught.value is first_failure
        assert tts.count == 2
        assert tts.active == 0
    finally:
        tts.release_all()
        result.text_generation_task.cancel()
        await asyncio.gather(result.text_generation_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("call_limit", [1, 2])
async def test_awaiting_producer_preserves_provider_cancellation(call_limit: int) -> None:
    class CancelledTTS(ScriptedTTSModel):
        async def run(self, text: str, settings: TTSModelSettings) -> AsyncIterator[bytes]:
            if text == "first":
                raise asyncio.CancelledError("provider stopped")
            yield pcm16_samples([1])

    result = await pipeline(
        ScriptedVoiceWorkflow([["first", "second"]]),
        CancelledTTS(),
        max_concurrent_tts_calls=call_limit,
    ).run(audio())
    assert result.text_generation_task is not None
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await asyncio.wait_for(result.text_generation_task, 5)
    # Python 3.11 added cancellation message propagation to callers awaiting a task.
    if sys.version_info >= (3, 11):
        assert cancelled.value.args == ("provider stopped",)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(extract_events(result), 5)


@pytest.mark.asyncio
async def test_cancelling_producer_while_waiting_preserves_reason() -> None:
    tts = GatedTTS(2)
    result = await pipeline(
        ScriptedVoiceWorkflow([["first", "second"]]), tts, max_concurrent_tts_calls=1
    ).run(audio())
    producer = result.text_generation_task
    assert producer is not None
    try:
        assert await asyncio.wait_for(tts.started.get(), 5) == 0
        producer.cancel("stop playback")
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await asyncio.wait_for(extract_events(result), 5)
        if sys.version_info >= (3, 11):
            assert cancelled.value.args == ("stop playback",)
        assert producer.cancelled()
        assert tts.count == 1
        assert tts.active == 0
    finally:
        tts.release_all()
        producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_reader", [False, True])
async def test_close_and_cancel_stop_synthesis(cancel_reader: bool) -> None:
    tts = GatedTTS(3)
    result = await pipeline(
        ScriptedVoiceWorkflow([["first", "second", "third"]]),
        tts,
        max_concurrent_tts_calls=1,
        max_buffered_audio_bytes=2,
    ).run(audio())
    stream = cast(AsyncGenerator[VoiceStreamEvent, None], result.stream())
    assert result.text_generation_task is not None
    try:
        assert await asyncio.wait_for(tts.started.get(), 5) == 0
        started = await asyncio.wait_for(anext(stream), 5)
        assert isinstance(started, VoiceStreamEventLifecycle)
        assert started.event == "turn_started"
        if cancel_reader:
            reading = asyncio.Event()

            async def read_next() -> VoiceStreamEvent:
                reading.set()
                return await anext(stream)

            reader = asyncio.create_task(read_next())
            await asyncio.wait_for(reading.wait(), 5)
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(reader, 5)
        else:
            await asyncio.wait_for(stream.aclose(), 5)
        assert tts.active == 0
        assert tts.count == 1
        assert result.text_generation_task.done()
    finally:
        tts.release_all()
        await asyncio.wait_for(stream.aclose(), 5)
        result.text_generation_task.cancel()
        await asyncio.gather(result.text_generation_task, return_exceptions=True)
