from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import nullcontext
from contextvars import ContextVar, Token
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from openai import AsyncOpenAI

from agents import custom_span, get_current_span, get_current_trace, trace
from agents.tracing.processors import BackendSpanExporter
from agents.tracing.provider import DefaultTraceProvider
from agents.tracing.setup import get_trace_provider, set_trace_provider
from agents.tracing.spans import Span, TSpanData
from agents.tracing.traces import NoOpTrace, Trace
from agents.voice import (
    AudioInput,
    StreamedAudioInput,
    STTModelSettings,
    TTSModelSettings,
    VoicePipeline,
    VoicePipelineConfig,
    VoiceStreamEvent,
    VoiceWorkflowBase,
)
from agents.voice.exceptions import STTWebsocketConnectionError
from agents.voice.models.openai_model_provider import OpenAIVoiceModelProvider
from agents.voice.models.openai_stt import OpenAISTTModel
from agents.voice.models.openai_tts import OpenAITTSModel
from agents.voice.testing import (
    ScriptedSTTModel,
    ScriptedTranscriptionSession,
    ScriptedTTSModel,
    ScriptedVoiceWorkflow,
)
from tests.testing_processor import (
    SPAN_PROCESSOR_TESTING,
    SpanProcessorForTests,
    fetch_events,
    fetch_ordered_spans,
    fetch_traces,
)

_PCM = np.array([1001, -1002, 1003, -1004], dtype=np.int16)
_ENCODED = base64.b64encode(_PCM.tobytes()).decode()
_TRANSCRIPT = "synthetic transcript sentinel"
_TEXT = "synthetic speech sentinel."
_PROMPT = "synthetic STT prompt sentinel"
_INSTRUCTIONS = "synthetic TTS instructions sentinel"


class _Workflow(VoiceWorkflowBase):
    async def run(self, transcription: str) -> AsyncIterator[str]:
        assert transcription == _TRANSCRIPT
        parent = get_current_span()
        if parent is not None:
            parent.set_error({"message": "workflow diagnostic", "data": {"text": transcription}})
        with custom_span("workflow", data={"transcript": transcription}, parent=parent):
            yield _TEXT


class _SpeechResponse:
    async def __aenter__(self) -> _SpeechResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        pass

    async def iter_bytes(self, chunk_size: int) -> AsyncIterator[bytes]:
        yield _PCM.tobytes()


class _Websocket:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.queue.put_nowait({"type": "session.created"})
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, message: str) -> None:
        payload = json.loads(message)
        self.sent.append(payload)
        if payload["type"] == "session.update":
            self.queue.put_nowait({"type": "session.updated"})
        else:
            assert payload["type"] == "input_audio_buffer.append"
            assert payload["audio"] == _ENCODED
            self.queue.put_nowait(
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "transcript": _TRANSCRIPT,
                }
            )
            self.queue.put_nowait(None)

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> _Websocket:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    def __aiter__(self) -> _Websocket:
        return self

    async def __anext__(self) -> str:
        item = await self.queue.get()
        if item is None:
            raise StopAsyncIteration
        return json.dumps(item)


@pytest.fixture
async def speech_client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, ...]]:
    async with AsyncOpenAI(api_key="synthetic-placeholder") as client:
        transcribe = AsyncMock(return_value=SimpleNamespace(text=_TRANSCRIPT))
        speech = MagicMock(return_value=_SpeechResponse())
        websocket = _Websocket()
        monkeypatch.setattr(client.audio.transcriptions, "create", transcribe)
        monkeypatch.setattr(client.audio.speech.with_streaming_response, "create", speech)
        monkeypatch.setattr(
            "agents.voice.models.openai_stt.websockets.connect",
            MagicMock(return_value=websocket),
        )
        yield client, transcribe, speech, websocket


async def _input(streamed: bool) -> AudioInput | StreamedAudioInput:
    if not streamed:
        return AudioInput(_PCM.copy())
    audio = StreamedAudioInput()
    await audio.add_audio(_PCM.copy())
    await audio.add_audio(None)
    return audio


def _pipeline(client: AsyncOpenAI, config: VoicePipelineConfig) -> VoicePipeline:
    return VoicePipeline(
        workflow=_Workflow(),
        stt_model=OpenAISTTModel("gpt-4o-transcribe", client),
        tts_model=OpenAITTSModel("gpt-4o-mini-tts", client),
        config=config,
    )


def _export_payload(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    http_client = MagicMock()
    http_client.post.return_value.status_code = 200
    monkeypatch.setattr("agents.tracing.processors.httpx2.Client", lambda **kwargs: http_client)
    exporter = BackendSpanExporter(api_key="synthetic-placeholder")
    exporter.export([*fetch_traces(), *fetch_ordered_spans()])
    return http_client.post.call_args.kwargs["json"]["data"] if http_client.post.called else []


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("include_audio", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_released_positional_privacy_controls_exported_voice_payloads(
    streamed: bool,
    include_audio: bool,
    legacy: bool,
    speech_client: tuple[Any, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, transcribe, speech, websocket = speech_client
    provider = OpenAIVoiceModelProvider()
    config = (
        VoicePipelineConfig(provider, False, False, include_audio)
        if legacy
        else VoicePipelineConfig(provider, False, None, False, include_audio)
    )
    result = await _pipeline(client, config).run(await _input(streamed))
    events = [event async for event in result.stream()]
    assert result.total_output_text == _TEXT
    assert (
        b"".join(
            cast(np.ndarray[Any, Any], event.data).tobytes()
            for event in events
            if event.type == "voice_stream_event_audio"
        )
        == _PCM.tobytes()
    )
    assert speech.call_args.kwargs["input"] == _TEXT
    if streamed:
        assert websocket.sent[1]["audio"] == _ENCODED
        assert websocket.closed
    else:
        assert transcribe.call_args.kwargs["file"][1].getvalue().endswith(_PCM.tobytes())

    voice_spans = [
        item["span_data"]
        for item in _export_payload(monkeypatch)
        if item["object"] == "trace.span"
        and item["span_data"]["type"] in {"transcription", "speech"}
    ]
    assert {span["type"] for span in voice_spans} == {"transcription", "speech"}
    for kind in ("transcription", "speech"):
        payload = json.dumps([span for span in voice_spans if span["type"] == kind])
        assert (_ENCODED in payload) is include_audio
        assert _TRANSCRIPT not in payload
        assert _TEXT not in payload


async def _record_failed_speech(
    pipeline: VoicePipeline,
    audio: AudioInput | StreamedAudioInput,
    failure: RuntimeError,
    *,
    fail_observer: bool = False,
) -> list[str]:
    ended: list[str] = []
    group_errors: list[type[BaseException]] = []

    class Recorder(SpanProcessorForTests):
        def on_span_exception(self, span: Span[Any], exception_type: type[BaseException]) -> None:
            if span.span_data.type == "speech_group":
                group_errors.append(exception_type)

        def on_span_end(self, span: Span[Any]) -> None:
            ended.append(span.span_data.type)
            if fail_observer and span.span_data.type == "speech_group":
                raise asyncio.CancelledError("observer cancelled")

        def on_trace_end(self, trace: Trace) -> None:
            ended.append("trace")

    provider = get_trace_provider()
    recorder = Recorder()
    provider.register_processor(recorder)
    try:
        result = await pipeline.run(audio)
        with pytest.raises(RuntimeError) as caught:
            async for _ in result.stream():
                pass
        assert caught.value is failure
        assert group_errors == [type(failure)]
        return ended
    finally:
        provider.remove_processor(recorder)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "streamed, fail_observer",
    [(False, False), (True, False), (False, True)],
    ids=["static", "streamed", "observer-cancelled"],
)
async def test_failed_speech_group_ends_before_trace(streamed: bool, fail_observer: bool) -> None:
    failure = RuntimeError("synthesis failed")
    pipeline = VoicePipeline(
        workflow=ScriptedVoiceWorkflow(_TEXT),
        stt_model=ScriptedSTTModel(_TRANSCRIPT, sessions=_TRANSCRIPT),
        tts_model=ScriptedTTSModel([failure]),
    )
    ended = await _record_failed_speech(
        pipeline, await _input(streamed), failure, fail_observer=fail_observer
    )
    assert ended == ["speech", "speech_group", "trace"]


@pytest.mark.asyncio
async def test_sibling_speech_finishes_during_session_close() -> None:
    # Coordinate the two models so the second segment can finish only during STT shutdown.
    closing = asyncio.Event()
    synthesized = asyncio.Event()
    failure = RuntimeError("first segment failed")

    class Session(ScriptedTranscriptionSession):
        async def close(self) -> None:
            closing.set()
            await asyncio.wait_for(synthesized.wait(), timeout=5)
            await super().close()

    class Speech(ScriptedTTSModel):
        async def run(self, text: str, settings: TTSModelSettings) -> AsyncIterator[bytes]:
            if text == "first":
                raise failure
            await asyncio.wait_for(closing.wait(), timeout=5)
            yield _PCM.tobytes()
            synthesized.set()

    session = Session(_TRANSCRIPT)
    pipeline = VoicePipeline(
        workflow=ScriptedVoiceWorkflow([["first", "second"]]),
        stt_model=ScriptedSTTModel(sessions=[session]),
        tts_model=Speech(),
        config=VoicePipelineConfig(tts_settings=TTSModelSettings(text_splitter=lambda s: (s, ""))),
    )
    ended = await _record_failed_speech(pipeline, StreamedAudioInput(), failure)
    assert session.closed
    assert ended == ["speech", "speech", "speech_group", "trace"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"trace_include_sensitive_data": False},
        {"trace_include_sensitive_audio_data": False},
        {"trace_include_sensitive_data": False, "trace_include_sensitive_audio_data": False},
        {"tracing_disabled": True},
    ],
)
async def test_voice_tracing_controls_under_caller_span(
    streamed: bool,
    settings: dict[str, Any],
    speech_client: tuple[Any, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, transcribe, speech, websocket = speech_client
    config = VoicePipelineConfig(
        **settings,
        stt_settings=STTModelSettings(prompt=_PROMPT),
        tts_settings=TTSModelSettings(instructions=_INSTRUCTIONS, buffer_size=1),
    )
    pipeline = _pipeline(client, config)
    with trace("caller") as caller, custom_span("parent") as parent:
        result = await pipeline.run(await _input(streamed))
        events = [event async for event in result.stream()]
        assert get_current_trace() is caller
        assert get_current_span() is parent
        assert "trace_end" not in fetch_events()
        with custom_span("sibling"):
            pass
    assert result.total_output_text == _TEXT
    assert (
        b"".join(
            cast(np.ndarray[Any, Any], event.data).tobytes()
            for event in events
            if event.type == "voice_stream_event_audio"
        )
        == _PCM.tobytes()
    )
    assert speech.call_args.kwargs["input"] == _TEXT
    assert speech.call_args.kwargs["extra_body"]["instructions"] == _INSTRUCTIONS
    if streamed:
        assert websocket.sent[0]["session"]["audio"]["input"]["transcription"]["prompt"] == _PROMPT
        assert websocket.closed
    else:
        assert transcribe.call_args.kwargs["prompt"] == _PROMPT
        assert transcribe.call_args.kwargs["file"][1].getvalue().endswith(_PCM.tobytes())

    payload = _export_payload(monkeypatch)
    assert len([item for item in payload if item["object"] == "trace"]) == 1
    spans = [item for item in payload if item["object"] == "trace.span"]
    sibling = next(item for item in spans if item["span_data"].get("name") == "sibling")
    assert sibling["trace_id"] == caller.trace_id
    assert sibling["parent_id"] == parent.span_id
    if config.tracing_disabled:
        assert parent.error is None
        assert {item["span_data"].get("name") for item in spans} == {"parent", "sibling"}
        assert all(value not in json.dumps(payload) for value in (_TRANSCRIPT, _TEXT, _ENCODED))
    else:
        voice_spans = [item for item in spans if item["span_data"]["type"] != "custom"]
        assert {item["span_data"]["type"] for item in voice_spans} == {
            "transcription",
            "speech",
            "speech_group",
        }
        assert all(item["trace_id"] == caller.trace_id for item in voice_spans)
        voice_payload = json.dumps(voice_spans)
        for sentinel in (_TRANSCRIPT, _TEXT, _PROMPT, _INSTRUCTIONS):
            assert (sentinel in voice_payload) == config.trace_include_sensitive_data
        assert (_ENCODED in voice_payload) == config.trace_include_sensitive_audio_data
        # Workflow telemetry has its own policy and is not redacted by the voice text flag.
        assert _TRANSCRIPT in json.dumps(payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
async def test_disabled_voice_pipeline_preserves_caller_lifecycle(
    streamed: bool,
    outcome: str,
    speech_client: tuple[Any, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _, websocket = speech_client
    entered = asyncio.Event()
    release = asyncio.Event()
    failure = RuntimeError("synthetic workflow failure")

    class ControlledWorkflow(VoiceWorkflowBase):
        async def run(self, transcription: str) -> AsyncIterator[str]:
            current_span = get_current_span()
            if current_span is not None:
                current_span.set_error({"message": "workflow diagnostic", "data": None})
            with custom_span("workflow", parent=current_span):
                entered.set()
                await release.wait()
                if outcome == "error":
                    raise failure
                yield _TEXT

    pipeline = _pipeline(client, VoicePipelineConfig(tracing_disabled=True))
    pipeline.workflow = ControlledWorkflow()
    # Success without a parent also checks the existing standalone opt-out.
    with (
        trace("caller") if outcome != "success" else nullcontext(),
        custom_span("parent") if outcome != "success" else nullcontext() as parent,
    ):
        caller = get_current_trace()
        result = await pipeline.run(await _input(streamed))

        async def consume() -> None:
            async for _ in result.stream():
                pass

        consumer = asyncio.create_task(consume())
        await asyncio.wait_for(entered.wait(), 2)
        assert get_current_trace() is caller
        assert get_current_span() is parent
        if caller is not None:
            with custom_span("concurrent sibling"):
                pass
        if outcome == "cancel":
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                _ = await consumer
        else:
            release.set()
            if outcome == "error":
                with pytest.raises(RuntimeError) as exc_info:
                    _ = await consumer
                assert exc_info.value is failure
            else:
                _ = await consumer
        assert get_current_trace() is caller
        assert get_current_span() is parent
        if parent is not None:
            assert parent.error is None
        if caller is not None:
            assert "trace_end" not in fetch_events()
            with custom_span("after sibling"):
                pass
    if streamed:
        assert websocket.closed
    payload = _export_payload(monkeypatch)
    spans = [item for item in payload if item["object"] == "trace.span"]
    assert {item["span_data"].get("name") for item in spans} == (
        {"parent", "concurrent sibling", "after sibling"} if caller is not None else set()
    )
    if caller is not None:
        assert all(item["trace_id"] == caller.trace_id for item in spans)
    else:
        assert not payload


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_disabled_voice_pipeline_uses_configured_provider(
    streamed: bool,
    speech_client: tuple[Any, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disabled_context: ContextVar[bool] = ContextVar("provider_disabled", default=False)
    automatic_span_contexts: list[bool] = []
    restored_contexts: list[bool] = []

    class DisabledTrace(NoOpTrace):
        token: Token[bool] | None = None

        def start(self, mark_as_current: bool = False) -> None:
            super().start(mark_as_current)
            if mark_as_current:
                self.token = disabled_context.set(True)

        def finish(self, reset_current: bool = False) -> None:
            try:
                super().finish(reset_current)
            finally:
                if reset_current and self.token is not None:
                    disabled_context.reset(self.token)
                    self.token = None
                    restored_contexts.append(disabled_context.get())

    class Provider(DefaultTraceProvider):
        def create_trace(self, *args: Any, **kwargs: Any) -> Trace:
            if kwargs.get("disabled"):
                return DisabledTrace()
            return super().create_trace(*args, **kwargs)

        def create_span(
            self,
            span_data: TSpanData,
            span_id: str | None = None,
            parent: Trace | Span[Any] | None = None,
            disabled: bool = False,
        ) -> Span[TSpanData]:
            if span_data.type in {"transcription", "speech", "speech_group"}:
                automatic_span_contexts.append(disabled_context.get())
            return super().create_span(
                span_data, span_id, parent, disabled or disabled_context.get()
            )

    original_provider = get_trace_provider()
    provider = Provider()
    provider.set_processors([SPAN_PROCESSOR_TESTING])
    set_trace_provider(provider)
    try:
        client, _, _, websocket = speech_client
        pipeline = _pipeline(client, VoicePipelineConfig(tracing_disabled=True))
        with trace("caller") as caller, custom_span("parent") as parent:
            result = await pipeline.run(await _input(streamed))
            _ = [event async for event in result.stream()]
            assert result.total_output_text == _TEXT
            assert automatic_span_contexts and all(automatic_span_contexts)
            assert get_current_trace() is caller
            assert get_current_span() is parent
            assert parent.error is None
            assert not disabled_context.get()
            with custom_span("sibling"):
                pass
        assert restored_contexts == [False]
        if streamed:
            assert websocket.closed
        payload = _export_payload(monkeypatch)
        assert {
            item["span_data"].get("name") for item in payload if item["object"] == "trace.span"
        } == {
            "parent",
            "sibling",
        }
        assert all(value not in json.dumps(payload) for value in (_TRANSCRIPT, _TEXT, _ENCODED))
    finally:
        set_trace_provider(original_provider)


@pytest.fixture
def failed_voice_spans() -> Iterator[list[tuple[str, type[BaseException]]]]:
    failures: list[tuple[str, type[BaseException]]] = []

    class Recorder(SpanProcessorForTests):
        def on_span_exception(self, span: Span[Any], exception_type: type[BaseException]) -> None:
            failures.append((span.span_id, exception_type))

    provider = get_trace_provider()
    recorder = Recorder()
    provider.register_processor(recorder)
    try:
        yield failures
    finally:
        provider.remove_processor(recorder)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [LookupError("workflow failed"), asyncio.CancelledError()])
async def test_interrupted_speech_group_reports_the_workflow_error(
    failed_voice_spans: list[tuple[str, type[BaseException]]], error: BaseException
) -> None:
    # Keep the fragment buffered so the failure occurs inside an open speech group.
    class Workflow(ScriptedVoiceWorkflow):
        async def run(self, transcription: str) -> AsyncIterator[str]:
            yield _TEXT
            raise error

    pipeline = VoicePipeline(
        workflow=Workflow(),
        stt_model=ScriptedSTTModel(_TRANSCRIPT),
        tts_model=ScriptedTTSModel(),
        config=VoicePipelineConfig(
            tts_settings=TTSModelSettings(text_splitter=lambda text: ("", text)),
            trace_include_sensitive_data=False,
        ),
    )
    result = await pipeline.run(AudioInput(_PCM.copy()))
    with pytest.raises(type(error)):
        async for _ in result.stream():
            pass
    [group] = [s for s in fetch_ordered_spans() if s.span_data.type == "speech_group"]
    assert failed_voice_spans == [(group.span_id, type(error))]
    assert _TEXT not in repr(group.export())


@pytest.mark.asyncio
@pytest.mark.parametrize("close_on_end", [False, True])
async def test_speech_group_keeps_the_failure_that_triggered_sibling_cleanup(
    failed_voice_spans: list[tuple[str, type[BaseException]]], close_on_end: bool
) -> None:
    started = asyncio.Event()
    failure = LookupError("synthesis failed")

    class Synthesis(ScriptedTTSModel):
        async def run(self, text: str, settings: TTSModelSettings) -> AsyncIterator[bytes]:
            if text == "first":
                await asyncio.wait_for(started.wait(), timeout=2)
                raise failure
            started.set()
            await asyncio.Event().wait()
            yield _PCM.tobytes()

    pipeline = VoicePipeline(
        workflow=ScriptedVoiceWorkflow([["first", "second"]]),
        stt_model=ScriptedSTTModel(_TRANSCRIPT),
        tts_model=Synthesis(),
        config=VoicePipelineConfig(tts_settings=TTSModelSettings(text_splitter=lambda s: (s, ""))),
    )
    result = await pipeline.run(AudioInput(_PCM.copy()))
    stream = cast(AsyncGenerator[VoiceStreamEvent, None], result.stream())
    events: list[str] = []
    with pytest.raises(LookupError) as caught:
        async for event in stream:
            assert event.type == "voice_stream_event_lifecycle"
            events.append(event.event)
            if close_on_end and event.event == "session_ended":
                await stream.aclose()
    assert caught.value is failure
    assert events == ["turn_started", "session_ended"]
    group, first, sibling = fetch_ordered_spans()
    assert failed_voice_spans == [
        (first.span_id, LookupError),
        (sibling.span_id, asyncio.CancelledError),
        (group.span_id, LookupError),
    ]


@pytest.mark.asyncio
async def test_cancelled_segment_reports_its_group_at_turn_end(
    failed_voice_spans: list[tuple[str, type[BaseException]]],
) -> None:
    class Interrupted(asyncio.CancelledError):
        pass

    class Synthesis(ScriptedTTSModel):
        async def run(self, text: str, settings: TTSModelSettings) -> AsyncIterator[bytes]:
            if text.startswith("First"):
                raise Interrupted("synthesis cancelled")
            yield _PCM.tobytes()

    # The default splitter starts two segments. The second still delivers its audio and turn end.
    pipeline = VoicePipeline(
        workflow=ScriptedVoiceWorkflow(["First sentence long enough to speak. Second sentence."]),
        stt_model=ScriptedSTTModel(_TRANSCRIPT),
        tts_model=Synthesis(),
    )
    result = await pipeline.run(AudioInput(_PCM.copy()))
    events: list[str] = []
    with pytest.raises(asyncio.CancelledError):
        async for event in result.stream():
            events.append(getattr(event, "event", "audio"))
    assert events == ["turn_started", "audio", "turn_ended", "session_ended"]
    group, first, second = fetch_ordered_spans()
    assert group.span_data.type == "speech_group"
    assert first.parent_id == second.parent_id == group.span_id
    assert failed_voice_spans == [(first.span_id, Interrupted), (group.span_id, Interrupted)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome,expected",
    [
        ("close", None),
        ("cancel", asyncio.CancelledError),
        ("fail", STTWebsocketConnectionError),
        ("fail_during_close", STTWebsocketConnectionError),
        ("malformed_during_close", KeyError),
    ],
)
async def test_only_the_open_transcription_can_report_a_failure(
    speech_client: tuple[Any, ...],
    failed_voice_spans: list[tuple[str, type[BaseException]]],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    expected: type[BaseException] | None,
) -> None:
    # Keep the socket open after one completed transcript to exercise the next span.
    client, _, _, websocket = speech_client

    async def send(message: str) -> None:
        if json.loads(message)["type"] == "session.update":
            websocket.queue.put_nowait({"type": "session.updated"})
        else:
            websocket.queue.put_nowait(
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "transcript": _TRANSCRIPT,
                }
            )

    monkeypatch.setattr(websocket, "send", send)
    audio = StreamedAudioInput()
    await audio.add_audio(_PCM.copy())
    session = await OpenAISTTModel("gpt-4o-transcribe", client).create_session(
        audio, STTModelSettings(), False, False
    )
    with trace("transcription"):
        turns = session.transcribe_turns()
        try:
            assert await asyncio.wait_for(anext(turns), timeout=2) == _TRANSCRIPT
            if expected is not None and outcome != "cancel":
                read = asyncio.ensure_future(anext(turns))
                websocket.queue.put_nowait(
                    {"type": "input_audio_buffer.committed"}
                    if outcome == "malformed_during_close"
                    else {"type": "conversation.item.input_audio_transcription.failed"}
                )
                if outcome.endswith("_during_close"):
                    # Hold the socket open until the reader processes the queued failure.
                    reader_closing = asyncio.Event()

                    async def close() -> None:
                        if websocket.closed:
                            reader_closing.set()
                        else:
                            websocket.closed = True
                            await asyncio.wait_for(reader_closing.wait(), timeout=2)

                    monkeypatch.setattr(websocket, "close", close)
                    await session.close()
                with pytest.raises(expected):
                    await asyncio.wait_for(read, timeout=2)
            elif outcome == "cancel":
                read = asyncio.ensure_future(anext(turns))
                await asyncio.sleep(0)
                read.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await read
            else:
                await cast(AsyncGenerator[str, None], turns).aclose()
        finally:
            await session.close()

    first, second = [s for s in fetch_ordered_spans() if s.span_data.type == "transcription"]
    assert first.ended_at is not None and second.ended_at is not None
    if expected is None:
        assert failed_voice_spans == []
    else:
        assert failed_voice_spans == [(second.span_id, expected)]
