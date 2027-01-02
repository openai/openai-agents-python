from __future__ import annotations

import asyncio
import gc
import logging
import sys
import weakref
from collections.abc import AsyncGenerator, AsyncIterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal, cast
from unittest.mock import patch

import numpy as np
import numpy.typing as npt
import pytest

import agents._debug as _debug
from agents import trace
from agents.exceptions import UserError
from tests.testing_processor import fetch_events, fetch_ordered_spans, fetch_span_errors

try:
    from agents.voice import (
        AudioInput,
        StreamedAudioInput,
        StreamedAudioResult,
        STTModelSettings,
        TTSModelSettings,
        VoicePipeline,
        VoicePipelineConfig,
        VoiceStreamEvent,
        VoiceStreamEventAudio,
        VoiceStreamEventLifecycle,
    )
    from agents.voice.testing import ScriptedSTTModel, ScriptedTTSModel, ScriptedVoiceWorkflow

    from .helpers import extract_events
    from .pipeline_test_models import (
        QueuedSTTModel,
        QueuedTranscriptionSession,
        QueuedVoiceWorkflow,
        StreamedAudioInputFactory,
        ZeroPcmTTSModel,
    )
except ImportError:
    pass


@dataclass
class _ProviderSTTModelSettings(STTModelSettings):
    provider_language: str | None = None


@dataclass
class _ProviderTTSModelSettings(TTSModelSettings):
    provider_voice: str | None = None


@dataclass
class _ProviderVoicePipelineConfig(VoicePipelineConfig):
    stt_settings: _ProviderSTTModelSettings = field(default_factory=_ProviderSTTModelSettings)
    tts_settings: _ProviderTTSModelSettings = field(default_factory=_ProviderTTSModelSettings)


def test_streamed_audio_result_odd_length_buffer_int16() -> None:
    result = StreamedAudioResult(
        ZeroPcmTTSModel(),
        TTSModelSettings(dtype=np.int16),
        VoicePipelineConfig(),
    )

    transformed = result._transform_audio_buffer([b"\x01"], np.int16)

    assert transformed.dtype == np.int16
    assert transformed.tolist() == [1]


@pytest.mark.asyncio
async def test_streamed_audio_result_raises_falsy_task_exception() -> None:
    class FalsyError(RuntimeError):
        def __bool__(self) -> bool:
            return False

    result = StreamedAudioResult(
        ZeroPcmTTSModel(),
        TTSModelSettings(),
        VoicePipelineConfig(),
    )
    error = FalsyError("failed")

    async def fail() -> None:
        raise error

    task = asyncio.create_task(fail())
    result._tasks.append(task)
    await asyncio.gather(task, return_exceptions=True)
    await result._queue.put(cast(Any, None))

    with pytest.raises(FalsyError) as exc_info:
        async for _ in result.stream():
            pass

    assert exc_info.value is error


@pytest.mark.asyncio
async def test_streamed_audio_result_propagates_consumer_cancellation(monkeypatch) -> None:
    result = StreamedAudioResult(
        ZeroPcmTTSModel(),
        TTSModelSettings(),
        VoicePipelineConfig(),
    )
    get_started = asyncio.Event()
    never_finishes = asyncio.Event()
    producer_started = asyncio.Event()
    producer_stopped = asyncio.Event()

    async def wait_for_event() -> VoiceStreamEvent:
        get_started.set()
        await never_finishes.wait()
        raise AssertionError("Unreachable")

    async def produce_events() -> None:
        producer_started.set()
        try:
            await never_finishes.wait()
        finally:
            producer_stopped.set()

    producer = asyncio.create_task(produce_events())
    result._tasks.append(producer)
    monkeypatch.setattr(result._queue, "get", wait_for_event)
    consumer = asyncio.ensure_future(anext(result.stream()))
    await asyncio.gather(get_started.wait(), producer_started.wait())
    consumer.cancel()

    with pytest.raises(asyncio.CancelledError):
        await consumer
    await producer_stopped.wait()
    assert producer.cancelled()


@pytest.mark.asyncio
async def test_streamed_audio_result_preserves_consumer_cancel_during_producer_wait() -> None:
    result = StreamedAudioResult(
        ZeroPcmTTSModel(),
        TTSModelSettings(),
        VoicePipelineConfig(),
    )
    producer_release = asyncio.Event()

    async def produce_events() -> None:
        await producer_release.wait()

    producer = asyncio.create_task(produce_events())
    result._set_task(producer)
    await result._queue.put(VoiceStreamEventLifecycle(event="session_ended"))

    stream = cast(AsyncGenerator[VoiceStreamEvent, None], result.stream())
    event = await anext(stream)
    assert isinstance(event, VoiceStreamEventLifecycle)
    assert event.event == "session_ended"

    observed: list[asyncio.CancelledError] = []

    async def close_stream() -> None:
        try:
            await stream.aclose()
        except asyncio.CancelledError as exc:
            observed.append(exc)
            raise

    close_task = asyncio.create_task(close_stream())
    await asyncio.sleep(0)
    producer.cancel("producer cancellation")
    close_task.cancel("consumer cancellation")

    try:
        await asyncio.gather(close_task, return_exceptions=True)
        assert observed and observed[0].args == ("consumer cancellation",)
    finally:
        producer_release.set()
        if not producer.done():
            producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)


@pytest.mark.asyncio
async def test_streamed_audio_result_preserves_consumer_cancel_during_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = StreamedAudioResult(
        ZeroPcmTTSModel(),
        TTSModelSettings(),
        VoicePipelineConfig(),
    )

    async def cancel_producer() -> None:
        raise asyncio.CancelledError("producer cancellation")

    producer = asyncio.create_task(cancel_producer())
    result._set_task(producer)
    await asyncio.gather(producer, return_exceptions=True)
    await result._queue.put(VoiceStreamEventLifecycle(event="session_ended"))

    stream = cast(AsyncGenerator[VoiceStreamEvent, None], result.stream())
    event = await anext(stream)
    assert isinstance(event, VoiceStreamEventLifecycle)
    assert event.event == "session_ended"

    cleanup_entered = asyncio.Event()
    cleanup_cancellations: list[asyncio.CancelledError] = []
    original_cleanup = result._cleanup_tasks

    async def gated_cleanup() -> None:
        cleanup_entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as exc:
            cleanup_cancellations.append(exc)
            await original_cleanup()
            raise

    monkeypatch.setattr(result, "_cleanup_tasks", gated_cleanup)
    observed: list[asyncio.CancelledError] = []

    async def close_stream() -> None:
        try:
            await stream.aclose()
        except asyncio.CancelledError as exc:
            observed.append(exc)
            raise

    close_task = asyncio.create_task(close_stream())
    await cleanup_entered.wait()
    close_task.cancel("consumer cancellation")
    await asyncio.gather(close_task, return_exceptions=True)

    assert observed and cleanup_cancellations
    assert observed[0] is cleanup_cancellations[0]
    assert observed[0].args == ("consumer cancellation",)


@pytest.mark.asyncio
async def test_streamed_audio_result_preserves_cancellation_when_cleanup_fails(
    monkeypatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    result = StreamedAudioResult(
        ZeroPcmTTSModel(),
        TTSModelSettings(),
        VoicePipelineConfig(),
    )
    get_started = asyncio.Event()
    never_finishes = asyncio.Event()

    async def wait_for_event() -> VoiceStreamEvent:
        get_started.set()
        await never_finishes.wait()
        raise AssertionError("Unreachable")

    async def fail_cleanup() -> None:
        raise RuntimeError("sensitive cleanup detail")

    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", False)
    monkeypatch.setattr(result._queue, "get", wait_for_event)
    monkeypatch.setattr(result, "_cleanup_tasks", fail_cleanup)
    with caplog.at_level(logging.WARNING, logger="openai.agents"):
        consumer = asyncio.ensure_future(anext(result.stream()))
        await get_started.wait()
        consumer.cancel()

        with pytest.raises(asyncio.CancelledError):
            await consumer

    message = "Voice stream finalization failed while preserving another exception"
    record = caplog.records[-1]
    assert record.msg == message
    assert record.args == ()
    assert record.exc_info is None
    assert record.exc_text is None
    assert record.getMessage() == message
    assert logging.Formatter().format(record) == message
    assert all(
        not isinstance(value, RuntimeError | asyncio.CancelledError)
        for value in record.__dict__.values()
    )


@pytest.mark.asyncio
async def test_streamed_audio_result_closes_owned_tasks_after_yield() -> None:
    result = StreamedAudioResult(
        ZeroPcmTTSModel(),
        TTSModelSettings(),
        VoicePipelineConfig(),
    )
    never_finishes = asyncio.Event()
    started = [asyncio.Event() for _ in range(3)]
    stopped = [asyncio.Event() for _ in range(3)]

    async def hold_open(index: int) -> None:
        started[index].set()
        try:
            await never_finishes.wait()
        finally:
            stopped[index].set()

    synthesis_task = asyncio.create_task(hold_open(0))
    dispatcher_task = asyncio.create_task(hold_open(1))
    producer_task = asyncio.create_task(hold_open(2))
    result._tasks.append(synthesis_task)
    result._dispatcher_task = dispatcher_task
    result._set_task(producer_task)
    await asyncio.gather(*(event.wait() for event in started))
    await result._queue.put(VoiceStreamEventLifecycle(event="turn_started"))

    stream = cast(AsyncGenerator[VoiceStreamEvent, None], result.stream())
    event = await anext(stream)
    assert isinstance(event, VoiceStreamEventLifecycle)
    assert event.event == "turn_started"

    owned_tasks = (synthesis_task, dispatcher_task, producer_task)
    try:
        await stream.aclose()
        await asyncio.wait_for(
            asyncio.gather(*(event.wait() for event in stopped)),
            timeout=1,
        )
        assert all(task.cancelled() for task in owned_tasks)
    finally:
        for task in owned_tasks:
            task.cancel()
        await asyncio.gather(*owned_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_streamed_audio_result_closes_gracefully_after_session_end_yield() -> None:
    result = StreamedAudioResult(
        ZeroPcmTTSModel(),
        TTSModelSettings(),
        VoicePipelineConfig(),
    )
    producer_started = asyncio.Event()
    allow_producer_finish = asyncio.Event()
    producer_completed = asyncio.Event()
    producer_cancelled = asyncio.Event()

    async def produce_session() -> None:
        producer_started.set()
        try:
            await allow_producer_finish.wait()
        except asyncio.CancelledError:
            producer_cancelled.set()
            raise
        else:
            producer_completed.set()

    producer_task = asyncio.create_task(produce_session())
    result._set_task(producer_task)
    await producer_started.wait()
    await result._queue.put(VoiceStreamEventLifecycle(event="session_ended"))

    stream = cast(AsyncGenerator[VoiceStreamEvent, None], result.stream())
    event = await anext(stream)
    assert isinstance(event, VoiceStreamEventLifecycle)
    assert event.event == "session_ended"

    close_task = asyncio.create_task(stream.aclose())
    try:
        await asyncio.sleep(0)
        assert not close_task.done()
        assert not producer_cancelled.is_set()
        allow_producer_finish.set()
        await asyncio.wait_for(close_task, timeout=1)
        assert producer_completed.is_set()
        assert not producer_cancelled.is_set()
        assert not producer_task.cancelled()
    finally:
        allow_producer_finish.set()
        if not close_task.done():
            close_task.cancel()
        if not producer_task.done():
            producer_task.cancel()
        await asyncio.gather(close_task, producer_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_streamed_audio_result_propagates_cancellation_when_terminal_cleanup_fails(
    monkeypatch,
) -> None:
    result = StreamedAudioResult(
        ZeroPcmTTSModel(),
        TTSModelSettings(),
        VoicePipelineConfig(),
    )
    producer_started = asyncio.Event()
    producer_release = asyncio.Event()

    async def produce_session() -> None:
        producer_started.set()
        await producer_release.wait()

    async def fail_cleanup() -> None:
        raise RuntimeError("cleanup failed")

    producer_task = asyncio.create_task(produce_session())
    result._set_task(producer_task)
    monkeypatch.setattr(result, "_cleanup_tasks", fail_cleanup)
    await producer_started.wait()
    await result._queue.put(VoiceStreamEventLifecycle(event="session_ended"))

    stream = cast(AsyncGenerator[VoiceStreamEvent, None], result.stream())
    event = await anext(stream)
    assert isinstance(event, VoiceStreamEventLifecycle)
    assert event.event == "session_ended"

    # aclose() blocks in the finally awaiting asyncio.shield(text_generation_task). Cancelling
    # that cleanup (as asyncio.wait_for would on timeout) must surface the cancellation instead
    # of reporting a successful close.
    close_task = asyncio.create_task(stream.aclose())
    try:
        await asyncio.sleep(0)
        assert not close_task.done()
        close_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close_task
    finally:
        producer_release.set()
        if not producer_task.done():
            producer_task.cancel()
        await asyncio.gather(producer_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_streamed_audio_result_aclose_surfaces_terminal_producer_error(
    cleanup_fails: bool,
    monkeypatch,
) -> None:
    result = StreamedAudioResult(
        ZeroPcmTTSModel(),
        TTSModelSettings(),
        VoicePipelineConfig(),
    )
    producer_started = asyncio.Event()
    producer_release = asyncio.Event()
    producer_error = RuntimeError("producer-failed-after-terminal")

    async def produce_session() -> None:
        producer_started.set()
        try:
            await producer_release.wait()
        except asyncio.CancelledError:
            raise
        raise producer_error

    async def fail_cleanup() -> None:
        raise RuntimeError("cleanup failed")

    producer_task = asyncio.create_task(produce_session())
    result._set_task(producer_task)
    if cleanup_fails:
        monkeypatch.setattr(result, "_cleanup_tasks", fail_cleanup)
    await producer_started.wait()
    await result._queue.put(VoiceStreamEventLifecycle(event="session_ended"))

    stream = cast(AsyncGenerator[VoiceStreamEvent, None], result.stream())
    event = await anext(stream)
    assert isinstance(event, VoiceStreamEventLifecycle)
    assert event.event == "session_ended"

    # The producer can fail after the terminal event has been delivered but while aclose() is
    # waiting for graceful finalization. The public stream boundary must surface that outcome.
    close_task = asyncio.create_task(stream.aclose())
    try:
        await asyncio.sleep(0)
        assert not close_task.done()
        producer_release.set()
        with pytest.raises(RuntimeError, match="producer-failed-after-terminal") as exc_info:
            await asyncio.wait_for(close_task, timeout=1)
        assert exc_info.value is producer_error
    finally:
        producer_release.set()
        if not close_task.done():
            close_task.cancel()
        if not producer_task.done():
            producer_task.cancel()
        await asyncio.gather(close_task, producer_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("close_early", [False, True])
async def test_streamed_audio_result_surfaces_completed_terminal_producer_error(
    close_early: bool,
) -> None:
    result = StreamedAudioResult(
        ZeroPcmTTSModel(),
        TTSModelSettings(),
        VoicePipelineConfig(),
    )
    producer_error = RuntimeError("completed producer error")

    async def fail_producer() -> None:
        raise producer_error

    producer_task = asyncio.create_task(fail_producer())
    result._set_task(producer_task)
    await asyncio.wait({producer_task})
    await result._queue.put(VoiceStreamEventLifecycle(event="session_ended"))

    stream = cast(AsyncGenerator[VoiceStreamEvent, None], result.stream())
    event = await anext(stream)
    assert isinstance(event, VoiceStreamEventLifecycle)
    assert event.event == "session_ended"

    try:
        with pytest.raises(RuntimeError, match="completed producer error") as exc_info:
            if close_early:
                await stream.aclose()
            else:
                await anext(stream)
        assert exc_info.value is producer_error
    finally:
        await asyncio.gather(producer_task, return_exceptions=True)


def test_voice_pipeline_config_normalizes_dictionary_settings() -> None:
    config = VoicePipelineConfig(
        stt_settings={"language": "ja", "temperature": 0.0},
        tts_settings={"voice": "alloy", "buffer_size": 1},
    )

    assert isinstance(config.stt_settings, STTModelSettings)
    assert config.stt_settings.language == "ja"
    assert config.stt_settings.temperature == 0.0
    assert isinstance(config.tts_settings, TTSModelSettings)
    assert config.tts_settings.voice == "alloy"
    assert config.tts_settings.buffer_size == 1


def test_voice_pipeline_config_subclass_uses_declared_settings_types() -> None:
    config = _ProviderVoicePipelineConfig(
        stt_settings={"provider_language": "ja"},  # type: ignore[arg-type]
        tts_settings={"provider_voice": "voice"},  # type: ignore[arg-type]
    )

    assert isinstance(config.stt_settings, _ProviderSTTModelSettings)
    assert config.stt_settings.provider_language == "ja"
    assert isinstance(config.tts_settings, _ProviderTTSModelSettings)
    assert config.tts_settings.provider_voice == "voice"


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"stt_settings": {"languge": "ja"}}, "Unknown voice.stt settings: languge"),
        ({"tts_settings": {"voce": "alloy"}}, "Unknown voice.tts settings: voce"),
    ],
)
def test_voice_pipeline_config_rejects_unknown_dictionary_settings(
    settings: dict[str, Any], message: str
) -> None:
    with pytest.raises(TypeError, match=message):
        VoicePipelineConfig(**settings)


@pytest.mark.asyncio
async def test_voicepipeline_normalizes_nested_dictionary_config() -> None:
    fake_stt = QueuedSTTModel(["first"])
    fake_tts = ZeroPcmTTSModel()
    pipeline = VoicePipeline(
        workflow=QueuedVoiceWorkflow([["out_1"]]),
        stt_model=fake_stt,
        tts_model=fake_tts,
        config={
            "stt_settings": {"language": "ja"},
            "tts_settings": {"voice": "alloy", "buffer_size": 1},
        },
    )

    result = await pipeline.run(AudioInput(buffer=np.zeros(2, dtype=np.int16)))
    events, audio_chunks = await extract_events(result)

    assert isinstance(pipeline.config, VoicePipelineConfig)
    assert events == ["turn_started", "audio", "turn_ended", "session_ended"]
    await fake_tts.verify_audio("out_1", audio_chunks[0])


@pytest.mark.asyncio
async def test_queued_stt_model_shares_static_and_streamed_transcription_queue() -> None:
    stt = QueuedSTTModel(["static", "streamed"])

    transcription = await stt.transcribe(
        AudioInput(buffer=np.zeros(2, dtype=np.int16)),
        settings=STTModelSettings(),
        trace_include_sensitive_data=False,
        trace_include_sensitive_audio_data=False,
    )
    session = await stt.create_session(
        StreamedAudioInput(),
        settings=STTModelSettings(),
        trace_include_sensitive_data=False,
        trace_include_sensitive_audio_data=False,
    )
    streamed_transcriptions = [turn async for turn in session.transcribe_turns()]

    assert transcription == "static"
    assert streamed_transcriptions == ["streamed"]


def test_streamed_audio_result_odd_length_buffer_float32() -> None:
    result = StreamedAudioResult(
        ZeroPcmTTSModel(),
        TTSModelSettings(dtype=np.float32),
        VoicePipelineConfig(),
    )

    transformed = result._transform_audio_buffer([b"\x01"], np.float32)

    assert transformed.dtype == np.float32
    assert transformed.shape == (1, 1)
    assert transformed[0, 0] == pytest.approx(1 / 32767.0)


@pytest.mark.asyncio
async def test_streamed_audio_result_preserves_cross_chunk_sample_boundaries() -> None:
    class SplitSampleTTS(ZeroPcmTTSModel):
        async def run(self, text: str, settings: TTSModelSettings):
            del text, settings
            yield b"\x01"
            yield b"\x00"

    result = StreamedAudioResult(
        SplitSampleTTS(),
        TTSModelSettings(buffer_size=1, dtype=np.int16),
        VoicePipelineConfig(),
    )
    local_queue: asyncio.Queue[VoiceStreamEvent | None] = asyncio.Queue()

    await result._stream_audio("hello", local_queue, finish_turn=True)

    audio_chunks: list[bytes] = []
    while True:
        event = await local_queue.get()
        assert event is not None
        if isinstance(event, VoiceStreamEventAudio) and event.data is not None:
            audio_chunks.append(event.data.tobytes())
        if isinstance(event, VoiceStreamEventLifecycle) and event.event == "turn_ended":
            break

    assert audio_chunks == [np.array([1], dtype=np.int16).tobytes()]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trace_include_sensitive_data", "expected_error"),
    [
        (False, "Error details are redacted."),
        (True, "sensitive-tts-error"),
    ],
)
async def test_streamed_audio_error_respects_sensitive_data_setting(
    trace_include_sensitive_data: bool,
    expected_error: str,
) -> None:
    class FailingTTS(ZeroPcmTTSModel):
        async def run(self, text: str, settings: TTSModelSettings):
            del text, settings
            raise RuntimeError("sensitive-tts-error")
            yield b""  # pragma: no cover

    result = StreamedAudioResult(
        FailingTTS(),
        TTSModelSettings(),
        VoicePipelineConfig(trace_include_sensitive_data=trace_include_sensitive_data),
    )
    local_queue: asyncio.Queue[VoiceStreamEvent | None] = asyncio.Queue()

    with trace("tts-error"):
        with pytest.raises(RuntimeError, match="sensitive-tts-error"):
            await result._stream_audio("sensitive input", local_queue)

    assert fetch_span_errors("speech") == [
        {
            "message": expected_error,
            "data": {
                "text": "sensitive input" if trace_include_sensitive_data else "",
            },
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("trace_include_sensitive_data", [True, False])
async def test_speech_span_redacts_tts_instructions(
    trace_include_sensitive_data: bool,
) -> None:
    """TTS instructions are author-written prompt text, so they follow the same gate as input."""
    instructions = "sensitive-style-instructions"
    received: list[str] = []

    class RecordingTTS(ZeroPcmTTSModel):
        async def run(self, text: str, settings: TTSModelSettings) -> AsyncIterator[bytes]:
            received.append(settings.instructions)
            yield np.zeros(2, dtype=np.int16).tobytes()

    result = StreamedAudioResult(
        RecordingTTS(),
        TTSModelSettings(instructions=instructions),
        VoicePipelineConfig(trace_include_sensitive_data=trace_include_sensitive_data),
    )
    local_queue: asyncio.Queue[VoiceStreamEvent | None] = asyncio.Queue()

    with trace("tts-instructions"):
        await result._stream_audio("spoken text", local_queue)

    speech_spans = [span for span in fetch_ordered_spans() if span.span_data.type == "speech"]
    assert len(speech_spans) == 1
    model_config = cast(dict[str, Any], speech_spans[0].span_data.model_config)

    if trace_include_sensitive_data:
        assert model_config["instructions"] == instructions
        assert speech_spans[0].span_data.input == "spoken text"
    else:
        assert model_config["instructions"] is None
        assert speech_spans[0].span_data.input == ""

    # Non-sensitive settings stay visible either way, and the model still gets the real value.
    assert model_config["speed"] == TTSModelSettings().speed
    assert received == [instructions]


@pytest.mark.asyncio
async def test_streamed_audio_dispatcher_handles_stream_failure() -> None:
    """A failed _stream_audio task must not leave _dispatch_audio blocked forever."""

    class FailingTTS(ZeroPcmTTSModel):
        async def run(self, text: str, settings: TTSModelSettings):
            del text, settings
            raise RuntimeError("tts-failure")
            yield b""  # pragma: no cover

    result = StreamedAudioResult(
        FailingTTS(),
        TTSModelSettings(),
        VoicePipelineConfig(trace_include_sensitive_data=False),
    )

    await result._add_text("This is the first sentence. This is the second one.")

    with pytest.raises(RuntimeError, match="tts-failure"):
        await result._turn_done()

    # The single-turn pipeline queues the error and re-raises without calling _done(),
    # so _completed_session stays false. The dispatcher must return as soon as it
    # forwards the session_ended sentinel from the failed segment instead of blocking
    # on the dead queue (or spinning in the outer wait loop).
    dispatcher_task = result._dispatcher_task
    assert dispatcher_task is not None
    await asyncio.wait_for(dispatcher_task, timeout=5.0)
    assert dispatcher_task.done()

    # The failed segment's session_ended is forwarded once; the dispatcher's normal
    # epilogue must not queue a second terminal event.
    events: list[VoiceStreamEvent] = []
    while True:
        try:
            events.append(result._queue.get_nowait())
        except asyncio.QueueEmpty:
            break
    terminal_events = [
        event
        for event in events
        if isinstance(event, VoiceStreamEventLifecycle) and event.event == "session_ended"
    ]
    assert len(terminal_events) == 1


@pytest.mark.asyncio
async def test_voice_pipeline_awaits_task_cleanup_after_tts_failure() -> None:
    """A public pipeline stream must await sibling task cleanup when TTS fails."""

    second_segment_started = asyncio.Event()
    second_segment_stopped = asyncio.Event()
    finished_spans_at_stop: list[str] = []

    class FailingTTS(ZeroPcmTTSModel):
        async def run(self, text: str, settings: TTSModelSettings):
            del settings
            if text == "first":
                await second_segment_started.wait()
                raise RuntimeError("tts-failure")
                yield b""  # pragma: no cover

            second_segment_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                finished_spans_at_stop.extend(span.span_data.type for span in fetch_ordered_spans())
                second_segment_stopped.set()

    def split_immediately(text: str) -> tuple[str, str]:
        return text, ""

    pipeline = VoicePipeline(
        workflow=QueuedVoiceWorkflow([["first", "second"]]),
        stt_model=QueuedSTTModel(["user input"]),
        tts_model=FailingTTS(),
        config=VoicePipelineConfig(tts_settings=TTSModelSettings(text_splitter=split_immediately)),
    )
    result = await pipeline.run(AudioInput(buffer=np.zeros(2, dtype=np.int16)))

    with pytest.raises(RuntimeError, match="tts-failure"):
        async for _event in result.stream():
            pass

    assert second_segment_stopped.is_set()
    assert "speech_group" not in finished_spans_at_stop
    assert [s.span_data.type for s in fetch_ordered_spans()].count("speech_group") == 1
    assert all(task.done() for task in result._tasks)
    assert result._dispatcher_task is not None
    assert result._dispatcher_task.done()
    assert result._tracing_span is None
    assert result.text_generation_task is not None
    assert result.text_generation_task.done()


@pytest.mark.asyncio
async def test_streamed_audio_dispatcher_blocks_until_work_is_available() -> None:
    """The dispatcher must block while idle without losing a pre-wait notification."""

    class PausingEvent(asyncio.Event):
        def __init__(self) -> None:
            super().__init__()
            self.wait_calls = 0
            self.wait_started = asyncio.Event()
            self.second_wait_started = asyncio.Event()
            self.allow_wait = asyncio.Event()

        async def wait(self) -> Literal[True]:
            self.wait_calls += 1
            if self.wait_calls == 1:
                self.wait_started.set()
                await self.allow_wait.wait()
            elif self.wait_calls == 2:
                self.second_wait_started.set()
            return await super().wait()

    def split_immediately(text: str) -> tuple[str, str]:
        return text, ""

    fake_tts = ZeroPcmTTSModel()
    result = StreamedAudioResult(
        fake_tts,
        TTSModelSettings(buffer_size=1, text_splitter=split_immediately),
        VoicePipelineConfig(),
    )
    dispatcher_event = PausingEvent()
    result._dispatcher_event = dispatcher_event
    dispatcher_task = asyncio.create_task(result._dispatch_audio())
    result._dispatcher_task = dispatcher_task

    try:
        await asyncio.wait_for(dispatcher_event.wait_started.wait(), timeout=1.0)
        for _ in range(10):
            await asyncio.sleep(0)
        assert dispatcher_event.wait_calls == 1
        assert not dispatcher_task.done()

        await result._add_text("ok")
        assert dispatcher_event.is_set()
        dispatcher_event.allow_wait.set()
        await result._turn_done()
        await asyncio.wait_for(dispatcher_event.second_wait_started.wait(), timeout=1.0)
        await result._done()
    finally:
        dispatcher_event.allow_wait.set()
        if not dispatcher_task.done():
            dispatcher_task.cancel()
        await asyncio.gather(dispatcher_task, return_exceptions=True)

    events, audio_chunks = await extract_events(result)

    assert events == ["turn_started", "audio", "turn_ended", "session_ended"]
    assert len(audio_chunks) == 1
    await fake_tts.verify_audio("ok", audio_chunks[0])


@pytest.mark.asyncio
async def test_streamed_audio_result_synthesizes_short_custom_splitter_chunk() -> None:
    texts: list[str] = []

    class RecordingTTS(ZeroPcmTTSModel):
        async def run(self, text: str, settings: TTSModelSettings):
            texts.append(text)
            yield np.zeros(2, dtype=np.int16).tobytes()

    def split_immediately(text: str) -> tuple[str, str]:
        return text, ""

    result = StreamedAudioResult(
        RecordingTTS(),
        TTSModelSettings(buffer_size=1, text_splitter=split_immediately),
        VoicePipelineConfig(),
    )

    await result._add_text("ok")
    await result._turn_done()
    await result._done()

    events, audio_chunks = await extract_events(result)

    assert texts == ["ok"]
    assert events == ["turn_started", "audio", "turn_ended", "session_ended"]
    assert audio_chunks == [np.zeros(2, dtype=np.int16).tobytes()]


@pytest.mark.asyncio
async def test_streamed_audio_result_ignores_empty_custom_splitter_chunk() -> None:
    texts: list[str] = []

    class RecordingTTS(ZeroPcmTTSModel):
        async def run(self, text: str, settings: TTSModelSettings):
            texts.append(text)
            yield np.zeros(2, dtype=np.int16).tobytes()

    def discard_text(_text: str) -> tuple[str, str]:
        return "", ""

    result = StreamedAudioResult(
        RecordingTTS(),
        TTSModelSettings(buffer_size=1, text_splitter=discard_text),
        VoicePipelineConfig(),
    )

    await result._add_text("ok")
    await result._turn_done()
    await result._done()

    events, audio_chunks = await extract_events(result)

    assert texts == []
    assert events == ["turn_started", "turn_ended", "session_ended"]
    assert audio_chunks == []


@pytest.mark.asyncio
async def test_voicepipeline_run_single_turn() -> None:
    # Single turn. Should produce a single audio output, which is the TTS output for "out_1".

    fake_stt = QueuedSTTModel(["first"])
    workflow = QueuedVoiceWorkflow([["out_1"]])
    fake_tts = ZeroPcmTTSModel()
    config = VoicePipelineConfig(tts_settings=TTSModelSettings(buffer_size=1))
    pipeline = VoicePipeline(
        workflow=workflow, stt_model=fake_stt, tts_model=fake_tts, config=config
    )
    audio_input = AudioInput(buffer=np.zeros(2, dtype=np.int16))
    result = await pipeline.run(audio_input)
    events, audio_chunks = await extract_events(result)
    assert events == [
        "turn_started",
        "audio",
        "turn_ended",
        "session_ended",
    ]
    await fake_tts.verify_audio("out_1", audio_chunks[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("आपका ऑर्डर आज भेज दिया गया है।", "यह कल पहुँचेगा।"),
        ("আপনার অর্ডার আজ পাঠানো হয়েছে।", "এটি কাল পৌঁছাবে।"),
        ("آپ کا آرڈر آج بھیج دیا گیا ہے۔", "یہ کل پہنچے گا۔"),
        ("هل تريد تتبع طلبك الحالي؟", "أم تريد إلغاء الطلب؟"),
        ("Ձեր պատվերն այսօր ուղարկվել է։", "Այն կհասնի վաղը։"),
    ],
    ids=["hindi", "bengali", "urdu", "arabic", "armenian"],
)
async def test_voicepipeline_streams_audio_before_the_turn_finishes(
    first: str, second: str
) -> None:
    audio_received = asyncio.Event()

    class Workflow(ScriptedVoiceWorkflow):
        async def run(self, transcription: str) -> AsyncIterator[str]:
            # Hold back the rest of the reply until the consumer receives the first audio.
            yield f"{first} {second[0]}"
            await asyncio.wait_for(audio_received.wait(), timeout=5)
            yield second[1:]

    tts = ScriptedTTSModel([[b"\x01\x00"], [b"\x02\x00"]])
    pipeline = VoicePipeline(
        workflow=Workflow(), stt_model=ScriptedSTTModel("order status"), tts_model=tts
    )
    result = await pipeline.run(AudioInput(buffer=np.zeros(2, dtype=np.int16)))
    audio = []
    async for event in result.stream():
        if isinstance(event, VoiceStreamEventAudio) and event.data is not None:
            audio.append(event.data.tobytes())
            audio_received.set()

    assert audio == [b"\x01\x00", b"\x02\x00"]
    assert [call.text for call in tts.calls] == [first, second]


@pytest.mark.asyncio
async def test_voicepipeline_streamed_audio_input() -> None:
    # Multi turn. Should produce 2 audio outputs, which are the TTS outputs of "out_1" and "out_2"

    fake_stt = QueuedSTTModel(["first", "second"])
    workflow = QueuedVoiceWorkflow([["out_1"], ["out_2"]])
    fake_tts = ZeroPcmTTSModel()
    pipeline = VoicePipeline(workflow=workflow, stt_model=fake_stt, tts_model=fake_tts)

    streamed_audio_input = await StreamedAudioInputFactory.get(count=2)

    result = await pipeline.run(streamed_audio_input)
    events, audio_chunks = await extract_events(result)
    assert events == [
        "turn_started",
        "audio",  # out_1
        "turn_ended",
        "turn_started",
        "audio",  # out_2
        "turn_ended",
        "session_ended",
    ]
    assert len(audio_chunks) == 2
    await fake_tts.verify_audio("out_1", audio_chunks[0])
    await fake_tts.verify_audio("out_2", audio_chunks[1])


@pytest.mark.asyncio
async def test_voicepipeline_releases_completed_turn_contexts() -> None:
    class TurnContext:
        pass

    current_turn: ContextVar[TurnContext] = ContextVar("current_turn")
    refs: list[weakref.ref[TurnContext]] = []
    retained: int | None = None

    class Workflow(QueuedVoiceWorkflow):
        async def run(self, text: str) -> AsyncIterator[str]:
            nonlocal retained
            if text == "check":
                # Let the last gather callback release its references before checking
                # which contexts are still reachable in the open session.
                await asyncio.sleep(0)
                gc.collect()
                retained = sum(ref() is not None for ref in refs)
                return

            context = TurnContext()
            refs.append(weakref.ref(context))
            token = current_turn.set(context)
            try:
                yield text
            finally:
                current_turn.reset(token)

    pipeline = VoicePipeline(
        workflow=Workflow(),
        stt_model=QueuedSTTModel(["first", "second", "third", "check"]),
        tts_model=ZeroPcmTTSModel(),
        config=VoicePipelineConfig(
            tts_settings=TTSModelSettings(text_splitter=lambda text: (text, ""))
        ),
    )
    result = await pipeline.run(StreamedAudioInput())
    events, _ = await extract_events(result)
    assert events == ["turn_started", "audio", "turn_ended"] * 3 + ["session_ended"]
    # The dispatcher can retain its starting context for the lifetime of the session.
    assert retained is not None and retained <= 1


@pytest.mark.asyncio
@pytest.mark.skipif(sys.version_info >= (3, 12), reason="gather can finish inline on Python 3.12+")
async def test_voicepipeline_cancellation_after_silent_turn() -> None:
    turns: list[str] = []

    class Workflow(QueuedVoiceWorkflow):
        async def run(self, text: str) -> AsyncIterator[str]:
            turns.append(text)
            if text == "silent":
                task = asyncio.current_task()
                assert task is not None
                asyncio.get_running_loop().call_soon(task.cancel)
                return
            yield text

    pipeline = VoicePipeline(
        workflow=Workflow(),
        stt_model=QueuedSTTModel(["spoken", "silent", "unexpected"]),
        tts_model=ZeroPcmTTSModel(),
    )
    result = await pipeline.run(StreamedAudioInput())
    with pytest.raises(asyncio.CancelledError):
        await extract_events(result)
    assert turns == ["spoken", "silent"]


def _never_complete(text: str) -> tuple[str, str]:
    """A splitter that never returns a complete sentence, so everything stays buffered."""
    return "", text


class _RecordingTTS(ZeroPcmTTSModel):
    """Records every text handed to TTS so a test can assert no work was started."""

    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []

    async def run(self, text: str, settings: TTSModelSettings) -> AsyncIterator[bytes]:
        self.texts.append(text)
        yield np.zeros(2, dtype=np.int16).tobytes()


@pytest.mark.asyncio
async def test_voicepipeline_streamed_audio_input_without_turns() -> None:
    # Zero turns. The session still has to end, otherwise `stream()` waits on the queue forever.

    fake_stt = QueuedSTTModel([])
    workflow = QueuedVoiceWorkflow()
    fake_tts = ZeroPcmTTSModel()
    pipeline = VoicePipeline(workflow=workflow, stt_model=fake_stt, tts_model=fake_tts)

    streamed_audio_input = await StreamedAudioInputFactory.get(count=0)

    result = await pipeline.run(streamed_audio_input)
    # The timeout bounds the failure mode under test, which is a stream that never terminates.
    events, audio_chunks = await asyncio.wait_for(extract_events(result), timeout=5)
    assert events == ["session_ended"]
    assert audio_chunks == []


@pytest.mark.asyncio
async def test_voicepipeline_delivers_on_start_output_during_startup() -> None:
    # A greeting belongs to startup, so it must reach the consumer while the transcription
    # session is still open rather than being held until the session ends.

    intro_delivered = asyncio.Event()

    class GatedSession(QueuedTranscriptionSession):
        async def transcribe_turns(self) -> AsyncIterator[str]:
            # Released only once the greeting has been fully delivered. If the intro turn were
            # left open until session end, this would never be released and the test times out.
            await intro_delivered.wait()
            for t in self.outputs:
                yield t

    class GatedSTT(QueuedSTTModel):
        async def create_session(self, *args: Any, **kwargs: Any) -> GatedSession:
            session = GatedSession()
            session.outputs = self.outputs
            return session

    class GreetingWorkflow(QueuedVoiceWorkflow):
        async def on_start(self) -> AsyncIterator[str]:
            yield "Hello there"

    config = VoicePipelineConfig(
        tts_settings=TTSModelSettings(buffer_size=1, text_splitter=_never_complete)
    )
    pipeline = VoicePipeline(
        workflow=GreetingWorkflow(),
        stt_model=GatedSTT([]),
        tts_model=_RecordingTTS(),
        config=config,
    )
    result = await pipeline.run(await StreamedAudioInputFactory.get(count=0))

    events: list[str] = []

    async def consume() -> None:
        async for event in result.stream():
            if event.type == "voice_stream_event_lifecycle":
                events.append(event.event)
                if event.event == "turn_ended":
                    intro_delivered.set()
            elif event.type == "voice_stream_event_audio":
                events.append("audio")

    await asyncio.wait_for(consume(), timeout=5)

    assert events == ["turn_started", "audio", "turn_ended", "session_ended"]
    assert cast(_RecordingTTS, pipeline.tts_model).texts == ["Hello there"]


@pytest.mark.asyncio
async def test_voicepipeline_on_start_output_is_its_own_turn() -> None:
    # The same guarantee as the test above, but with a transcription session that produces a turn
    # immediately rather than waiting for the greeting to be delivered. Nothing serializes the two,
    # so this pins that the greeting is finalized as its own turn and the first user response still
    # gets its own turn_started rather than being folded into an intro that is still open.

    class ImmediateSession(QueuedTranscriptionSession):
        async def transcribe_turns(self) -> AsyncIterator[str]:
            yield "hello"

    class ImmediateSTT(QueuedSTTModel):
        async def create_session(self, *args: Any, **kwargs: Any) -> ImmediateSession:
            return ImmediateSession()

    class GreetingWorkflow(QueuedVoiceWorkflow):
        async def on_start(self) -> AsyncIterator[str]:
            yield "Hello there"

        async def run(self, _: str) -> AsyncIterator[str]:
            yield "the reply"

    recording_tts = _RecordingTTS()
    config = VoicePipelineConfig(
        tts_settings=TTSModelSettings(buffer_size=1, text_splitter=_never_complete)
    )
    pipeline = VoicePipeline(
        workflow=GreetingWorkflow(),
        stt_model=ImmediateSTT([]),
        tts_model=recording_tts,
        config=config,
    )
    result = await pipeline.run(await StreamedAudioInputFactory.get(count=1))

    events, _ = await asyncio.wait_for(extract_events(result), timeout=5)

    assert events == [
        "turn_started",
        "audio",
        "turn_ended",
        "turn_started",
        "audio",
        "turn_ended",
        "session_ended",
    ]
    assert recording_tts.texts == ["Hello there", "the reply"]


@pytest.mark.asyncio
async def test_voicepipeline_failed_turn_closes_the_session_without_further_tts() -> None:
    # A failing turn must still close the transcription session, and must not send the text it
    # had buffered to TTS. The consumer stops at the error, so that audio is unobservable.

    closed = asyncio.Event()

    class ClosingSession(QueuedTranscriptionSession):
        async def close(self) -> None:
            closed.set()

    class ClosingSTT(QueuedSTTModel):
        async def create_session(self, *args: Any, **kwargs: Any) -> ClosingSession:
            session = ClosingSession()
            session.outputs = self.outputs
            return session

    error = RuntimeError("workflow blew up")

    class FailingWorkflow(QueuedVoiceWorkflow):
        async def run(self, _: str) -> AsyncIterator[str]:
            yield "partial"
            raise error

    recording_tts = _RecordingTTS()
    config = VoicePipelineConfig(
        tts_settings=TTSModelSettings(buffer_size=1, text_splitter=_never_complete)
    )
    pipeline = VoicePipeline(
        workflow=FailingWorkflow(),
        stt_model=ClosingSTT(["hello"]),
        tts_model=recording_tts,
        config=config,
    )
    result = await pipeline.run(await StreamedAudioInputFactory.get(count=1))

    with pytest.raises(RuntimeError) as exc_info:
        await asyncio.wait_for(extract_events(result), timeout=5)

    assert exc_info.value is error
    assert closed.is_set()
    assert recording_tts.texts == []


@pytest.mark.asyncio
async def test_voicepipeline_error_waits_for_the_session_close_before_cleanup() -> None:
    # An error is a terminal event, but the producer still has to close the transcription session
    # after reporting it. `stream()` has to wait for that instead of cancelling the producer, or
    # the session is torn down mid-close.

    turn_error = RuntimeError("workflow blew up")
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    close_finished = asyncio.Event()

    class BlockingCloseSession(QueuedTranscriptionSession):
        async def close(self) -> None:
            close_started.set()
            await release_close.wait()
            close_finished.set()

    class BlockingCloseSTT(QueuedSTTModel):
        async def create_session(self, *args: Any, **kwargs: Any) -> BlockingCloseSession:
            session = BlockingCloseSession()
            session.outputs = self.outputs
            return session

    class FailingWorkflow(QueuedVoiceWorkflow):
        async def run(self, _: str) -> AsyncIterator[str]:
            yield "partial"
            raise turn_error

    recording_tts = _RecordingTTS()
    config = VoicePipelineConfig(
        tts_settings=TTSModelSettings(buffer_size=1, text_splitter=_never_complete)
    )
    pipeline = VoicePipeline(
        workflow=FailingWorkflow(),
        stt_model=BlockingCloseSTT(["hello"]),
        tts_model=recording_tts,
        config=config,
    )
    result = await pipeline.run(await StreamedAudioInputFactory.get(count=1))

    consumer = asyncio.create_task(extract_events(result))
    await asyncio.wait_for(close_started.wait(), timeout=5)

    # The consumer has the error and is inside its finally. It must be parked on the producer
    # rather than cancelling it, so the close is still running and neither side has finished.
    await asyncio.sleep(0)
    producer = result.text_generation_task
    assert producer is not None
    assert not producer.cancelled()
    assert not producer.done()
    assert not consumer.done()

    release_close.set()

    with pytest.raises(RuntimeError) as exc_info:
        await asyncio.wait_for(consumer, timeout=5)

    assert exc_info.value is turn_error
    assert close_finished.is_set()
    assert recording_tts.texts == []


@pytest.mark.asyncio
async def test_voicepipeline_failing_close_does_not_replace_the_turn_error() -> None:
    # When a turn fails and closing the transcription session fails too, the consumer must still
    # see the error that actually broke the run, not the cleanup error that followed it.

    turn_error = RuntimeError("workflow blew up")
    close_error = RuntimeError("close blew up")

    class FailingCloseSession(QueuedTranscriptionSession):
        async def close(self) -> None:
            raise close_error

    class FailingCloseSTT(QueuedSTTModel):
        async def create_session(self, *args: Any, **kwargs: Any) -> FailingCloseSession:
            session = FailingCloseSession()
            session.outputs = self.outputs
            return session

    class FailingWorkflow(QueuedVoiceWorkflow):
        async def run(self, _: str) -> AsyncIterator[str]:
            raise turn_error
            yield ""

    pipeline = VoicePipeline(
        workflow=FailingWorkflow(),
        stt_model=FailingCloseSTT(["hello"]),
        tts_model=ZeroPcmTTSModel(),
    )
    result = await pipeline.run(await StreamedAudioInputFactory.get(count=1))

    with pytest.raises(RuntimeError) as exc_info:
        await asyncio.wait_for(extract_events(result), timeout=5)

    assert exc_info.value is turn_error


@pytest.mark.asyncio
async def test_voicepipeline_failing_close_after_a_clean_run_reaches_the_consumer() -> None:
    # A clean run has no error to report, so a failing close is the only thing left that can
    # release the consumer. Unreported, the result stream waits on a terminal event forever.

    close_error = RuntimeError("close blew up")

    class FailingCloseSession(QueuedTranscriptionSession):
        async def close(self) -> None:
            raise close_error

    class FailingCloseSTT(QueuedSTTModel):
        async def create_session(self, *args: Any, **kwargs: Any) -> FailingCloseSession:
            session = FailingCloseSession()
            session.outputs = self.outputs
            return session

    pipeline = VoicePipeline(
        workflow=QueuedVoiceWorkflow([["hello"]]),
        stt_model=FailingCloseSTT(["hello"]),
        tts_model=ZeroPcmTTSModel(),
    )
    result = await pipeline.run(await StreamedAudioInputFactory.get(count=1))

    with pytest.raises(RuntimeError) as exc_info:
        await asyncio.wait_for(extract_events(result), timeout=5)

    assert exc_info.value is close_error


@pytest.mark.asyncio
async def test_voicepipeline_producer_cancellation_releases_the_consumer() -> None:
    session_started = asyncio.Event()
    session_closed = asyncio.Event()

    class CancellingSession(QueuedTranscriptionSession):
        async def transcribe_turns(self) -> AsyncIterator[str]:
            session_started.set()
            raise asyncio.CancelledError("provider cancelled")
            yield ""  # pragma: no cover

        async def close(self) -> None:
            session_closed.set()

    class CancellingSTT(QueuedSTTModel):
        async def create_session(self, *args: Any, **kwargs: Any) -> CancellingSession:
            del args, kwargs
            return CancellingSession()

    pipeline = VoicePipeline(
        workflow=QueuedVoiceWorkflow(),
        stt_model=CancellingSTT([]),
        tts_model=ZeroPcmTTSModel(),
    )
    result = await pipeline.run(await StreamedAudioInputFactory.get(count=1))
    events: list[str] = []

    async def consume() -> None:
        async for event in result.stream():
            if isinstance(event, VoiceStreamEventLifecycle):
                events.append(event.event)

    await asyncio.wait_for(session_started.wait(), timeout=5)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consume(), timeout=5)

    assert events == ["session_ended"]
    assert session_closed.is_set()
    producer = result.text_generation_task
    assert producer is not None and producer.cancelled()


@pytest.mark.asyncio
async def test_voicepipeline_single_turn_cancellation_releases_the_consumer() -> None:
    transcription_started = asyncio.Event()

    class BlockingSTT(QueuedSTTModel):
        async def transcribe(self, *args: Any, **kwargs: Any) -> str:
            del args, kwargs
            transcription_started.set()
            await asyncio.Event().wait()
            raise AssertionError("Unreachable")

    pipeline = VoicePipeline(
        workflow=QueuedVoiceWorkflow([["unused"]]),
        stt_model=BlockingSTT([]),
        tts_model=ZeroPcmTTSModel(),
    )
    result = await pipeline.run(AudioInput(buffer=np.zeros(2, dtype=np.int16)))
    producer = result.text_generation_task
    assert producer is not None
    consumer = asyncio.create_task(extract_events(result))

    await asyncio.wait_for(transcription_started.wait(), timeout=5)
    producer.cancel("single-turn provider cancelled")

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consumer, timeout=5)
    assert producer.cancelled()


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["recorded", "streamed"])
@pytest.mark.parametrize("join_later", [False, True], ids=["waiting", "joining_later"])
async def test_voicepipeline_cancellation_before_producer_starts_releases_reader(
    streamed: bool, join_later: bool
) -> None:
    stt = ScriptedSTTModel()
    pipeline = VoicePipeline(
        workflow=ScriptedVoiceWorkflow(), stt_model=stt, tts_model=ScriptedTTSModel()
    )
    audio = StreamedAudioInput() if streamed else AudioInput(buffer=np.zeros(2, dtype=np.int16))
    events: list[VoiceStreamEvent] = []

    async def consume() -> None:
        # Schedule cancellation ahead of the producer's first step, when the reader yields.
        asyncio.get_running_loop().call_soon(lambda: producer.cancel())
        result = await pipeline.run(audio)
        assert result.text_generation_task is not None
        producer: asyncio.Task[None] = result.text_generation_task
        if join_later:
            await asyncio.wait((producer,))
        async for event in result.stream():
            events.append(event)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consume(), timeout=1)
    assert events == [VoiceStreamEventLifecycle(event="session_ended")]
    assert not stt.calls and not stt.session_calls


@pytest.mark.asyncio
async def test_voicepipeline_cancellation_releases_synthesis_queue_before_task_starts() -> None:
    fake_tts = ZeroPcmTTSModel()

    def split_immediately(text: str) -> tuple[str, str]:
        return text, ""

    class CancellingWorkflow(QueuedVoiceWorkflow):
        async def run(self, _: str) -> AsyncIterator[str]:
            yield "complete"
            raise asyncio.CancelledError("workflow cancelled")
            yield ""  # pragma: no cover

    pipeline = VoicePipeline(
        workflow=CancellingWorkflow(),
        stt_model=QueuedSTTModel(["first"]),
        tts_model=fake_tts,
        config=VoicePipelineConfig(tts_settings=TTSModelSettings(text_splitter=split_immediately)),
    )
    result = await pipeline.run(AudioInput(buffer=np.zeros(2, dtype=np.int16)))
    events: list[str] = []

    async def consume() -> None:
        async for event in result.stream():
            if isinstance(event, VoiceStreamEventLifecycle):
                events.append(event.event)
            elif isinstance(event, VoiceStreamEventAudio):
                events.append("audio")

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consume(), timeout=5)

    assert events == ["turn_started", "session_ended"]
    assert fake_tts.calls == ()
    assert all(task.done() for task in result._tasks)


@pytest.mark.asyncio
async def test_voicepipeline_cancellation_preserves_ordered_output_and_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_started = asyncio.Event()
    session_closed = asyncio.Event()
    release_dispatcher = asyncio.Event()

    class CancellingSession(QueuedTranscriptionSession):
        async def transcribe_turns(self) -> AsyncIterator[str]:
            session_started.set()
            raise asyncio.CancelledError("provider cancelled")
            yield ""  # pragma: no cover

        async def close(self) -> None:
            session_closed.set()

    class CancellingSTT(QueuedSTTModel):
        async def create_session(self, *args: Any, **kwargs: Any) -> CancellingSession:
            del args, kwargs
            return CancellingSession()

    class GreetingWorkflow(QueuedVoiceWorkflow):
        async def on_start(self) -> AsyncIterator[str]:
            yield "Hello there"

    pipeline = VoicePipeline(
        workflow=GreetingWorkflow(),
        stt_model=CancellingSTT([]),
        tts_model=_RecordingTTS(),
    )
    result = await pipeline.run(await StreamedAudioInputFactory.get(count=1))
    original_dispatch_audio = result._dispatch_audio

    async def delayed_dispatch_audio() -> None:
        await release_dispatcher.wait()
        await original_dispatch_audio()

    monkeypatch.setattr(result, "_dispatch_audio", delayed_dispatch_audio)
    await asyncio.wait_for(session_started.wait(), timeout=5)
    events: list[str] = []

    async def consume() -> None:
        async for event in result.stream():
            if isinstance(event, VoiceStreamEventLifecycle):
                events.append(event.event)
            elif isinstance(event, VoiceStreamEventAudio):
                events.append("audio")

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0)
    assert not consumer.done()
    release_dispatcher.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consumer, timeout=5)

    assert events == ["turn_started", "audio", "turn_ended", "session_ended"]
    assert session_closed.is_set()
    assert fetch_events()[-2:] == ["span_end", "trace_end"]


@pytest.mark.asyncio
async def test_voicepipeline_cancellation_during_session_close_completes_cleanup() -> None:
    close_started = asyncio.Event()
    close_completed = asyncio.Event()
    release_close = asyncio.Event()

    class BlockingCloseSession(QueuedTranscriptionSession):
        async def transcribe_turns(self) -> AsyncIterator[str]:
            if False:
                yield ""

        async def close(self) -> None:
            close_started.set()
            await release_close.wait()
            close_completed.set()

    class BlockingCloseSTT(QueuedSTTModel):
        async def create_session(self, *args: Any, **kwargs: Any) -> BlockingCloseSession:
            del args, kwargs
            return BlockingCloseSession()

    pipeline = VoicePipeline(
        workflow=QueuedVoiceWorkflow(),
        stt_model=BlockingCloseSTT([]),
        tts_model=ZeroPcmTTSModel(),
    )
    result = await pipeline.run(await StreamedAudioInputFactory.get(count=1))
    producer = result.text_generation_task
    assert producer is not None
    consumer = asyncio.create_task(extract_events(result))

    await asyncio.wait_for(close_started.wait(), timeout=5)
    producer.cancel("provider cancelled during close")
    await asyncio.sleep(0)
    producer.cancel("second cancellation during close")
    await asyncio.sleep(0)
    assert not close_completed.is_set()
    assert not consumer.done()
    release_close.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consumer, timeout=5)
    assert close_completed.is_set()


@pytest.mark.asyncio
async def test_voicepipeline_cancellation_keeps_primary_error_when_close_fails() -> None:
    close_error = RuntimeError("close failed")

    class CancellingSession(QueuedTranscriptionSession):
        async def transcribe_turns(self) -> AsyncIterator[str]:
            raise asyncio.CancelledError("provider cancelled")
            yield ""  # pragma: no cover

        async def close(self) -> None:
            raise close_error

    class CancellingSTT(QueuedSTTModel):
        async def create_session(self, *args: Any, **kwargs: Any) -> CancellingSession:
            del args, kwargs
            return CancellingSession()

    pipeline = VoicePipeline(
        workflow=QueuedVoiceWorkflow(),
        stt_model=CancellingSTT([]),
        tts_model=ZeroPcmTTSModel(),
    )
    result = await pipeline.run(await StreamedAudioInputFactory.get(count=1))

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(extract_events(result), timeout=5)


@pytest.mark.asyncio
async def test_voicepipeline_cancelled_consumer_closes_the_session_without_further_tts() -> None:
    # Cancelling the consumer tears down the producer. The transcription session still has to be
    # closed, and the turn the producer had open must not be sent to TTS on the way out.

    closed = asyncio.Event()
    buffered = asyncio.Event()

    class ClosingSession(QueuedTranscriptionSession):
        async def transcribe_turns(self) -> AsyncIterator[str]:
            yield "hello"
            await asyncio.Event().wait()

        async def close(self) -> None:
            closed.set()

    class ClosingSTT(QueuedSTTModel):
        async def create_session(self, *args: Any, **kwargs: Any) -> ClosingSession:
            return ClosingSession()

    class BufferingWorkflow(QueuedVoiceWorkflow):
        async def run(self, _: str) -> AsyncIterator[str]:
            yield "partial"
            buffered.set()
            await asyncio.Event().wait()

    recording_tts = _RecordingTTS()
    config = VoicePipelineConfig(
        tts_settings=TTSModelSettings(buffer_size=1, text_splitter=_never_complete)
    )
    pipeline = VoicePipeline(
        workflow=BufferingWorkflow(),
        stt_model=ClosingSTT([]),
        tts_model=recording_tts,
        config=config,
    )
    result = await pipeline.run(await StreamedAudioInputFactory.get(count=1))

    consumer = asyncio.create_task(extract_events(result))
    await asyncio.wait_for(buffered.wait(), timeout=5)
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer

    assert closed.is_set()
    assert recording_tts.texts == []


@pytest.mark.asyncio
async def test_voicepipeline_run_single_turn_split_words() -> None:
    # Single turn. Should produce multiple audio outputs, which are the TTS outputs of "foo bar baz"
    # split into words and then "foo2 bar2 baz2" split into words.

    fake_stt = QueuedSTTModel(["first"])
    workflow = QueuedVoiceWorkflow([["foo bar baz"]])
    fake_tts = ZeroPcmTTSModel(strategy="split_words")
    config = VoicePipelineConfig(tts_settings=TTSModelSettings(buffer_size=1))
    pipeline = VoicePipeline(
        workflow=workflow, stt_model=fake_stt, tts_model=fake_tts, config=config
    )
    audio_input = AudioInput(buffer=np.zeros(2, dtype=np.int16))
    result = await pipeline.run(audio_input)
    events, audio_chunks = await extract_events(result)
    assert events == [
        "turn_started",
        "audio",  # foo
        "audio",  # bar
        "audio",  # baz
        "turn_ended",
        "session_ended",
    ]
    await fake_tts.verify_audio_chunks("foo bar baz", audio_chunks)


@pytest.mark.asyncio
async def test_voicepipeline_run_multi_turn_split_words() -> None:
    # Multi turn. Should produce multiple audio outputs, which are the TTS outputs of "foo bar baz"
    # split into words.

    fake_stt = QueuedSTTModel(["first", "second"])
    workflow = QueuedVoiceWorkflow([["foo bar baz"], ["foo2 bar2 baz2"]])
    fake_tts = ZeroPcmTTSModel(strategy="split_words")
    config = VoicePipelineConfig(tts_settings=TTSModelSettings(buffer_size=1))
    pipeline = VoicePipeline(
        workflow=workflow, stt_model=fake_stt, tts_model=fake_tts, config=config
    )
    streamed_audio_input = await StreamedAudioInputFactory.get(count=6)
    result = await pipeline.run(streamed_audio_input)
    events, audio_chunks = await extract_events(result)
    assert events == [
        "turn_started",
        "audio",  # foo
        "audio",  # bar
        "audio",  # baz
        "turn_ended",
        "turn_started",
        "audio",  # foo2
        "audio",  # bar2
        "audio",  # baz2
        "turn_ended",
        "session_ended",
    ]
    assert len(audio_chunks) == 6
    await fake_tts.verify_audio_chunks("foo bar baz", audio_chunks[:3])
    await fake_tts.verify_audio_chunks("foo2 bar2 baz2", audio_chunks[3:])


@pytest.mark.asyncio
@pytest.mark.parametrize("turns", [[[""], ["Hello there."]], [["Hi."], [""], ["Hello there."]]])
async def test_voicepipeline_turn_after_silent_output_has_own_lifecycle(
    turns: list[list[str]],
) -> None:
    # Adapted from @Gaja1595's regression in #6623: queued transcripts must keep separate turns.
    tts = ScriptedTTSModel([[b"\x01\x00"] for turn in turns if turn != [""]])
    pipeline = VoicePipeline(
        workflow=ScriptedVoiceWorkflow(turns),
        stt_model=ScriptedSTTModel(sessions=[[str(i) for i in range(len(turns))]]),
        tts_model=tts,
    )
    result = await pipeline.run(StreamedAudioInput())
    events, _ = await asyncio.wait_for(extract_events(result), timeout=5)

    expected: list[str] = []
    for turn in turns:
        expected.extend(["turn_started", *(["audio"] if turn != [""] else []), "turn_ended"])
    assert events == [*expected, "session_ended"]
    groups = [s for s in fetch_ordered_spans() if s.span_data.type == "speech_group"]
    assert [s.span_data.input for s in groups] == ["".join(turn) for turn in turns]
    assert all(s.ended_at is not None for s in groups)
    tts.assert_complete()


@pytest.mark.asyncio
async def test_voicepipeline_waits_for_flushed_turn_close(monkeypatch) -> None:
    # Scripted models provide the public pipeline; this gate controls dispatcher completion order.
    release_dispatcher = asyncio.Event()
    first_turn_returned = asyncio.Event()
    second_turn_started = asyncio.Event()
    original_dispatch = StreamedAudioResult._dispatch_audio

    async def delayed_dispatch(result: StreamedAudioResult) -> None:
        await release_dispatcher.wait()
        await original_dispatch(result)

    class Workflow(ScriptedVoiceWorkflow):
        async def run(self, transcription: str) -> AsyncIterator[str]:
            if transcription == "two":
                second_turn_started.set()
            async for fragment in super().run(transcription):
                yield fragment
            first_turn_returned.set()

    monkeypatch.setattr(StreamedAudioResult, "_dispatch_audio", delayed_dispatch)
    tts = ScriptedTTSModel([[b"\x01\x00"], [b"\x02\x00"]])
    pipeline = VoicePipeline(
        workflow=Workflow([["Hi."], ["Hello there."]]),
        stt_model=ScriptedSTTModel(sessions=[["one", "two"]]),
        tts_model=tts,
        config=VoicePipelineConfig(
            tts_settings=TTSModelSettings(text_splitter=lambda text: (text, ""))
        ),
    )
    result = await pipeline.run(StreamedAudioInput())
    consumer = asyncio.create_task(extract_events(result))
    try:
        await asyncio.wait_for(first_turn_returned.wait(), timeout=5)
        # A loop callback marks the point after synthesis can finish, without a wall-clock delay.
        barrier = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(barrier.set_result, None)
        await barrier
        assert not second_turn_started.is_set()
        release_dispatcher.set()
        events, audio = await asyncio.wait_for(consumer, timeout=5)
    finally:
        release_dispatcher.set()
        if not consumer.done():
            consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)

    assert events == ["turn_started", "audio", "turn_ended"] * 2 + ["session_ended"]
    assert audio == [b"\x01\x00", b"\x02\x00"]
    groups = [s for s in fetch_ordered_spans() if s.span_data.type == "speech_group"]
    assert [s.span_data.input for s in groups] == ["Hi.", "Hello there."]
    tts.assert_complete()


@pytest.mark.asyncio
async def test_voicepipeline_dispatch_failure_while_closing_silent_turn(monkeypatch) -> None:
    failure = RuntimeError("dispatcher failed")

    async def fail_dispatch(result: StreamedAudioResult) -> None:
        raise failure

    monkeypatch.setattr(StreamedAudioResult, "_dispatch_audio", fail_dispatch)
    pipeline = VoicePipeline(
        workflow=ScriptedVoiceWorkflow([[""]]),
        stt_model=ScriptedSTTModel(sessions=[["one"]]),
        tts_model=ScriptedTTSModel([]),
    )
    result = await pipeline.run(StreamedAudioInput())
    with pytest.raises(RuntimeError) as exc_info:
        await asyncio.wait_for(extract_events(result), timeout=5)
    assert exc_info.value is failure
    assert result.text_generation_task is not None and result.text_generation_task.done()
    assert result._tracing_span is None


@pytest.mark.asyncio
async def test_voicepipeline_cancellation_while_closing_silent_turn(monkeypatch) -> None:
    dispatcher_started = asyncio.Event()
    release_dispatcher = asyncio.Event()
    original_dispatch = StreamedAudioResult._dispatch_audio

    async def delayed_dispatch(result: StreamedAudioResult) -> None:
        dispatcher_started.set()
        await release_dispatcher.wait()
        await original_dispatch(result)

    monkeypatch.setattr(StreamedAudioResult, "_dispatch_audio", delayed_dispatch)
    pipeline = VoicePipeline(
        workflow=ScriptedVoiceWorkflow([[""]]),
        stt_model=ScriptedSTTModel(sessions=[["one"]]),
        tts_model=ScriptedTTSModel([]),
    )
    result = await pipeline.run(StreamedAudioInput())
    consumer = asyncio.create_task(extract_events(result))
    try:
        await asyncio.wait_for(dispatcher_started.wait(), timeout=5)
        producer = result.text_generation_task
        assert producer is not None
        producer.cancel()
        release_dispatcher.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consumer, timeout=5)
        assert producer.done()
        assert result._tracing_span is None
        assert result._terminal_event_enqueued
    finally:
        release_dispatcher.set()
        if not consumer.done():
            consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_voicepipeline_no_workflow_fragments_completes(streamed: bool) -> None:
    tts = ScriptedTTSModel([])
    pipeline = VoicePipeline(
        workflow=ScriptedVoiceWorkflow([[]]),
        stt_model=ScriptedSTTModel(transcriptions=["one"], sessions=[["one"]]),
        tts_model=tts,
    )
    audio_input = StreamedAudioInput() if streamed else AudioInput(np.zeros(2, dtype=np.int16))
    result = await pipeline.run(audio_input)
    events, audio = await asyncio.wait_for(extract_events(result), timeout=5)
    assert events == ["session_ended"]
    assert audio == []
    tts.assert_complete()


@pytest.mark.asyncio
async def test_voicepipeline_float32() -> None:
    # Single turn. Should produce a single audio output, which is the TTS output for "out_1".

    fake_stt = QueuedSTTModel(["first"])
    workflow = QueuedVoiceWorkflow([["out_1"]])
    fake_tts = ZeroPcmTTSModel()
    config = VoicePipelineConfig(tts_settings=TTSModelSettings(buffer_size=1, dtype=np.float32))
    pipeline = VoicePipeline(
        workflow=workflow, stt_model=fake_stt, tts_model=fake_tts, config=config
    )
    audio_input = AudioInput(buffer=np.zeros(2, dtype=np.int16))
    result = await pipeline.run(audio_input)
    events, audio_chunks = await extract_events(result)
    assert events == [
        "turn_started",
        "audio",
        "turn_ended",
        "session_ended",
    ]
    await fake_tts.verify_audio("out_1", audio_chunks[0], dtype=np.float32)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dtype_spelling", "expected_dtype"),
    [
        ("float32", np.float32),
        ("int16", np.int16),
        ("f4", np.float32),
        (np.dtype("float32"), np.float32),
    ],
    ids=["float32-string", "int16-string", "alias-spelling", "already-supported-spelling"],
)
async def test_voicepipeline_accepts_numpy_dtype_spellings(
    dtype_spelling: npt.DTypeLike, expected_dtype: type[np.int16] | type[np.float32]
) -> None:
    """Dictionary settings carry ``dtype`` as the spelling NumPy resolves, not the type object.

    The string cases are the ones that fail before this change, and the alias holds the
    property the fix rests on: the value is resolved the way NumPy resolves it rather than
    matched against a fixed set of names. The resolved-dtype case is a pin on the spelling
    that already worked rather than new coverage, since every accepted spelling now resolves
    to the same dtype and takes the same branch.
    """
    fake_stt = QueuedSTTModel(["first"])
    workflow = QueuedVoiceWorkflow([["out_1"]])
    fake_tts = ZeroPcmTTSModel()
    pipeline = VoicePipeline(
        workflow=workflow,
        stt_model=fake_stt,
        tts_model=fake_tts,
        config={"tts_settings": {"buffer_size": 1, "dtype": dtype_spelling}},
    )
    result = await pipeline.run(AudioInput(buffer=np.zeros(2, dtype=np.int16)))

    events: list[str] = []
    audio_dtypes: list[np.dtype[Any]] = []
    async for event in result.stream():
        if isinstance(event, VoiceStreamEventAudio):
            assert event.data is not None
            audio_dtypes.append(event.data.dtype)
            events.append("audio")
        elif isinstance(event, VoiceStreamEventLifecycle):
            events.append(event.event)

    assert events == ["turn_started", "audio", "turn_ended", "session_ended"]
    assert audio_dtypes == [np.dtype(expected_dtype)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dtype_spelling", "expected_cause"),
    [
        ("int32", None),
        ({"names": ["x"], "formats": []}, ValueError),
        ("not-a-dtype", TypeError),
        (np.dtype(np.int16).newbyteorder("S"), None),
    ],
    ids=[
        "resolvable-but-unsupported",
        "unresolvable-structured-dtype",
        "unparseable-string",
        "non-native-byte-order",
    ],
)
async def test_voicepipeline_rejects_unsupported_output_dtype(
    dtype_spelling: npt.DTypeLike, expected_cause: type[Exception] | None
) -> None:
    """An unsupported dtype keeps the SDK error, whether or not NumPy can parse it.

    A non-native byte order is rejected on purpose. The emitted samples are read from the
    PCM stream in native order, so honoring a byte-swapped request would need the samples
    converted rather than relabeled, and returning them as they are would hand back
    different values than the caller asked to read. That case is swapped from the running
    host's own order so the expectation holds on a big-endian machine too.

    A value NumPy cannot parse keeps the parse failure attached as the cause, since it names
    the spelling that failed. A value NumPy resolves to an unsupported dtype has no cause,
    because nothing was raised on the way to rejecting it.
    """
    fake_stt = QueuedSTTModel(["first"])
    workflow = QueuedVoiceWorkflow([["out_1"]])
    fake_tts = ZeroPcmTTSModel()
    pipeline = VoicePipeline(
        workflow=workflow,
        stt_model=fake_stt,
        tts_model=fake_tts,
        config={"tts_settings": {"buffer_size": 1, "dtype": dtype_spelling}},
    )
    result = await pipeline.run(AudioInput(buffer=np.zeros(2, dtype=np.int16)))

    with pytest.raises(UserError, match="Invalid output dtype") as raised:
        async for _ in result.stream():
            pass

    if expected_cause is None:
        assert raised.value.__cause__ is None
    else:
        assert isinstance(raised.value.__cause__, expected_cause)


@pytest.mark.asyncio
async def test_voicepipeline_transform_data() -> None:
    # Single turn. Should produce a single audio output, which is the TTS output for "out_1".

    def _transform_data(
        data_chunk: npt.NDArray[np.int16 | np.float32],
    ) -> npt.NDArray[np.int16]:
        return data_chunk.astype(np.int16)

    fake_stt = QueuedSTTModel(["first"])
    workflow = QueuedVoiceWorkflow([["out_1"]])
    fake_tts = ZeroPcmTTSModel()
    config = VoicePipelineConfig(
        tts_settings=TTSModelSettings(
            buffer_size=1,
            dtype=np.float32,
            transform_data=_transform_data,
        )
    )
    pipeline = VoicePipeline(
        workflow=workflow, stt_model=fake_stt, tts_model=fake_tts, config=config
    )
    audio_input = AudioInput(buffer=np.zeros(2, dtype=np.int16))
    result = await pipeline.run(audio_input)
    events, audio_chunks = await extract_events(result)
    assert events == [
        "turn_started",
        "audio",
        "turn_ended",
        "session_ended",
    ]
    await fake_tts.verify_audio("out_1", audio_chunks[0], dtype=np.int16)


class _BlockingWorkflow(QueuedVoiceWorkflow):
    def __init__(self, gate: asyncio.Event):
        super().__init__()
        self._gate = gate

    async def run(self, _: str):
        await self._gate.wait()
        yield "out_1"


class _FailingWorkflow(QueuedVoiceWorkflow):
    def __init__(self, error: BaseException):
        super().__init__()
        self.error = error

    async def run(self, _: str):
        raise self.error
        yield ""  # pragma: no cover


class _OnStartYieldThenFailWorkflow(QueuedVoiceWorkflow):
    def __init__(self, outputs: list[list[str]], error: BaseException | None = None):
        super().__init__(outputs)
        self.error = error or RuntimeError("boom")

    async def on_start(self):
        yield "intro"
        raise self.error


@pytest.mark.asyncio
async def test_voicepipeline_trace_not_finished_before_single_turn_completes() -> None:
    fake_stt = QueuedSTTModel(["first"])
    fake_tts = ZeroPcmTTSModel()
    gate = asyncio.Event()
    workflow = _BlockingWorkflow(gate)
    config = VoicePipelineConfig(tts_settings=TTSModelSettings(buffer_size=1))
    pipeline = VoicePipeline(
        workflow=workflow, stt_model=fake_stt, tts_model=fake_tts, config=config
    )

    audio_input = AudioInput(buffer=np.zeros(2, dtype=np.int16))
    result = await pipeline.run(audio_input)
    await asyncio.sleep(0)

    events_before_unblock = fetch_events()
    assert "trace_start" in events_before_unblock
    assert "trace_end" not in events_before_unblock

    gate.set()
    await extract_events(result)
    assert fetch_events()[-1] == "trace_end"


@pytest.mark.asyncio
async def test_voicepipeline_trace_finishes_after_multi_turn_processing() -> None:
    fake_stt = QueuedSTTModel(["first", "second"])
    workflow = QueuedVoiceWorkflow([["out_1"], ["out_2"]])
    fake_tts = ZeroPcmTTSModel()
    pipeline = VoicePipeline(workflow=workflow, stt_model=fake_stt, tts_model=fake_tts)

    streamed_audio_input = await StreamedAudioInputFactory.get(count=2)
    result = await pipeline.run(streamed_audio_input)
    await extract_events(result)
    assert fetch_events()[-1] == "trace_end"


@pytest.mark.asyncio
async def test_voicepipeline_multi_turn_on_start_exception_does_not_abort() -> None:
    fake_stt = QueuedSTTModel(["first"])
    workflow = _OnStartYieldThenFailWorkflow([["out_1"]])
    fake_tts = ZeroPcmTTSModel()
    pipeline = VoicePipeline(workflow=workflow, stt_model=fake_stt, tts_model=fake_tts)

    streamed_audio_input = await StreamedAudioInputFactory.get(count=1)
    result = await pipeline.run(streamed_audio_input)
    events, _ = await extract_events(result)

    assert events[-1] == "session_ended"
    assert "error" not in events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_redacted", "tool_redacted", "redacted"),
    [
        (True, False, True),
        (False, True, True),
        (False, False, False),
    ],
)
async def test_voice_on_start_errors_apply_model_and_tool_logging_policies(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    model_redacted: bool,
    tool_redacted: bool,
    redacted: bool,
) -> None:
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", model_redacted)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", tool_redacted)
    cause = ValueError("SECRET_VOICE_ON_START_TOOL_PAYLOAD")
    error = RuntimeError("Voice startup failed")
    error.__cause__ = cause
    pipeline = VoicePipeline(
        workflow=_OnStartYieldThenFailWorkflow([["out_1"]], error),
        stt_model=QueuedSTTModel(["first"]),
        tts_model=ZeroPcmTTSModel(),
    )
    streamed_audio_input = await StreamedAudioInputFactory.get(count=1)
    caplog.set_level(logging.WARNING, logger="openai.agents")

    result = await pipeline.run(streamed_audio_input)
    events, _ = await extract_events(result)

    assert events[-1] == "session_ended"
    records = [
        record
        for record in caplog.records
        if record.name == "openai.agents"
        and (
            record.msg
            in {
                "Voice workflow on_start failed",
                "Voice workflow on_start failed: %s",
            }
            or (
                isinstance(record.args, tuple)
                and record.args
                and record.args[0] == "Voice workflow on_start failed"
            )
        )
    ]
    assert len(records) == 1
    record = records[0]
    if redacted:
        assert record.msg == "%s"
        assert record.args == ("Voice workflow on_start failed",)
        assert record.exc_info is None
        assert record.exc_text is None
        assert error not in record.__dict__.values()
        assert cause not in record.__dict__.values()
        assert "SECRET_VOICE_ON_START_TOOL_PAYLOAD" not in logging.Formatter().format(record)
    else:
        assert record.msg == "%s: %s"
        assert isinstance(record.args, tuple)
        assert error in record.args
        assert record.exc_info is not None
        assert record.exc_info[1] is error
        assert "SECRET_VOICE_ON_START_TOOL_PAYLOAD" in logging.Formatter().format(record)


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    ("model_redacted", "tool_redacted", "redacted"),
    [
        (True, False, True),
        (False, True, True),
        (False, False, False),
    ],
)
async def test_voice_workflow_errors_apply_model_and_tool_logging_policies(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    streamed: bool,
    model_redacted: bool,
    tool_redacted: bool,
    redacted: bool,
) -> None:
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", model_redacted)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", tool_redacted)
    error = RuntimeError("SECRET_VOICE_TOOL_PAYLOAD")
    pipeline = VoicePipeline(
        workflow=_FailingWorkflow(error),
        stt_model=QueuedSTTModel(["first"]),
        tts_model=ZeroPcmTTSModel(),
    )
    audio_input = (
        await StreamedAudioInputFactory.get(count=1)
        if streamed
        else AudioInput(buffer=np.zeros(2, dtype=np.int16))
    )
    caplog.set_level(logging.ERROR, logger="openai.agents")

    result = await pipeline.run(audio_input)
    with pytest.raises(RuntimeError, match="SECRET_VOICE_TOOL_PAYLOAD"):
        await extract_events(result)
    assert result.text_generation_task is not None
    assert result.text_generation_task.exception() is error

    expected_pipeline_message = (
        "Error processing voice turns" if streamed else "Error processing single voice turn"
    )
    records = [
        record
        for record in caplog.records
        if record.name == "openai.agents"
        and isinstance(record.args, tuple)
        and record.args
        and record.args[0] in {expected_pipeline_message, "Error processing voice output"}
    ]
    assert len(records) == 2
    for record in records:
        if redacted:
            assert record.msg == "%s"
            assert record.args in {
                (expected_pipeline_message,),
                ("Error processing voice output",),
            }
            assert record.exc_info is None
            assert "SECRET_VOICE_TOOL_PAYLOAD" not in logging.Formatter().format(record)
        else:
            assert record.msg == "%s: %s"
            assert isinstance(record.args, tuple)
            assert error in record.args
            assert record.exc_info is not None
            assert record.exc_info[1] is error


class _WeakrefableChunk(bytearray):
    """A buffer subclass that supports weak references, unlike ``bytes`` itself."""


class RetentionProbeTTSModel(ScriptedTTSModel):
    """Report whether the previous chunk survived after the pipeline consumed it."""

    def __init__(self, chunk_count: int = 4) -> None:
        super().__init__(model_name="retention-probe-tts")
        self.chunk_count = chunk_count
        self.retained_after_consumption: list[bool] = []

    async def run(self, text: str, settings: TTSModelSettings) -> AsyncIterator[bytes]:
        chunk_refs: list[weakref.ref[_WeakrefableChunk]] = []
        for _ in range(self.chunk_count):
            chunk = _WeakrefableChunk(np.zeros(2, dtype=np.int16).tobytes())
            chunk_refs.append(weakref.ref(chunk))
            yield cast(bytes, chunk)
            # Control returns here only once the consumer has finished with the chunk.
            del chunk
            gc.collect()
            # The consumer's `async for` variable still holds the chunk just yielded, so
            # probe the one before it: by now only the span accumulator could keep it alive.
            if len(chunk_refs) >= 2:
                self.retained_after_consumption.append(chunk_refs[-2]() is not None)


@pytest.mark.asyncio
@pytest.mark.parametrize("trace_include_sensitive_audio_data", [False, True])
async def test_segment_audio_is_retained_only_for_audio_tracing(
    trace_include_sensitive_audio_data: bool,
) -> None:
    tts_model = RetentionProbeTTSModel()
    result = StreamedAudioResult(
        tts_model,
        # A buffer size of 1 flushes every chunk immediately, so the only thing that can
        # still hold one afterwards is the span's audio accumulator.
        TTSModelSettings(buffer_size=1),
        VoicePipelineConfig(
            trace_include_sensitive_audio_data=trace_include_sensitive_audio_data,
        ),
    )
    collected: list[list[bytes]] = []

    def fake_audio_to_base64(audio_data: list[bytes]) -> str:
        collected.append(list(audio_data))
        return ""

    local_queue: asyncio.Queue[VoiceStreamEvent | None] = asyncio.Queue()
    with trace("test"):
        with patch("agents.voice.result._audio_to_base64", fake_audio_to_base64):
            await result._stream_audio("one two three", local_queue)

    expected_chunk = np.zeros(2, dtype=np.int16).tobytes()
    if trace_include_sensitive_audio_data:
        assert tts_model.retained_after_consumption == [True, True, True]
        assert collected == [[expected_chunk] * tts_model.chunk_count]
    else:
        assert tts_model.retained_after_consumption == [False, False, False]
        assert collected == []

    # The emitted audio is identical either way.
    emitted: list[bytes] = []
    while not local_queue.empty():
        event = local_queue.get_nowait()
        if event is None:
            continue
        if isinstance(event, VoiceStreamEventAudio) and event.data is not None:
            emitted.append(event.data.tobytes())
    assert emitted == [expected_chunk] * tts_model.chunk_count
