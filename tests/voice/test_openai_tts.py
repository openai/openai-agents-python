# Tests for the OpenAI text-to-speech model (OpenAITTSModel).

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from openai import omit

from agents.models._openai_websocket import get_openai_websocket_logger

try:
    from agents.voice import OpenAITTSModel, TTSModelSettings
    from agents.voice.models.openai_model_provider import OpenAIVoiceModelProvider
except ImportError:
    pass


class _FakeStreamResponse:
    """A minimal async context manager to simulate streaming audio bytes."""

    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    async def __aenter__(self) -> "_FakeStreamResponse":
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        return None

    async def iter_bytes(self, chunk_size: int = 1024):
        for chunk in self._chunks:
            yield chunk


def _make_fake_openai_client(fake_create) -> SimpleNamespace:
    """Construct an object with nested audio.speech.with_streaming_response.create."""
    return SimpleNamespace(
        audio=SimpleNamespace(
            speech=SimpleNamespace(with_streaming_response=SimpleNamespace(create=fake_create))
        )
    )


@pytest.mark.asyncio
async def test_openai_tts_default_voice_and_instructions() -> None:
    """If no voice is specified, OpenAITTSModel uses its default voice and passes instructions."""
    chunks = [b"abc", b"def"]
    captured: dict[str, object] = {}

    def fake_create(
        *,
        model: str,
        voice: str,
        input: str,
        response_format: str,
        speed: Any,
        extra_body: dict[str, Any],
    ) -> _FakeStreamResponse:
        captured["model"] = model
        captured["voice"] = voice
        captured["input"] = input
        captured["response_format"] = response_format
        captured["speed"] = speed
        captured["extra_body"] = extra_body
        return _FakeStreamResponse(chunks)

    client = _make_fake_openai_client(fake_create)
    tts_model = OpenAITTSModel(model="test-model", openai_client=client)  # type: ignore[arg-type]
    settings = TTSModelSettings()
    out: list[bytes] = []
    async for b in tts_model.run("hello world", settings):
        out.append(b)
    assert out == chunks
    assert captured["model"] == "test-model"
    assert captured["voice"] == "ash"
    assert captured["input"] == "hello world"
    assert captured["response_format"] == "pcm"
    assert captured["speed"] is omit
    assert captured["extra_body"] == {"instructions": settings.instructions}


@pytest.mark.asyncio
async def test_openai_tts_custom_voice_and_instructions() -> None:
    """Specifying voice and instructions are forwarded to the API."""
    chunks = [b"x"]
    captured: dict[str, object] = {}

    def fake_create(
        *,
        model: str,
        voice: str,
        input: str,
        response_format: str,
        speed: Any,
        extra_body: dict[str, Any],
    ) -> _FakeStreamResponse:
        captured["model"] = model
        captured["voice"] = voice
        captured["input"] = input
        captured["response_format"] = response_format
        captured["speed"] = speed
        captured["extra_body"] = extra_body
        return _FakeStreamResponse(chunks)

    client = _make_fake_openai_client(fake_create)
    tts_model = OpenAITTSModel(model="my-model", openai_client=client)  # type: ignore[arg-type]
    settings = TTSModelSettings(voice="fable", instructions="Custom instructions")
    out: list[bytes] = []
    async for b in tts_model.run("hi", settings):
        out.append(b)
    assert out == chunks
    assert captured["voice"] == "fable"
    assert captured["extra_body"] == {"instructions": "Custom instructions"}


@pytest.mark.asyncio
async def test_openai_tts_forwards_speed() -> None:
    """A configured speed is forwarded to the OpenAI speech API."""
    chunks = [b"y"]
    captured: dict[str, object] = {}

    def fake_create(
        *,
        model: str,
        voice: str,
        input: str,
        response_format: str,
        speed: Any,
        extra_body: dict[str, Any],
    ) -> _FakeStreamResponse:
        captured["speed"] = speed
        return _FakeStreamResponse(chunks)

    client = _make_fake_openai_client(fake_create)
    tts_model = OpenAITTSModel(model="my-model", openai_client=client)  # type: ignore[arg-type]
    settings = TTSModelSettings(speed=1.5)
    out: list[bytes] = []
    async for b in tts_model.run("hi", settings):
        out.append(b)
    assert out == chunks
    assert captured["speed"] == 1.5


def _realtime_provider(*events: Any):
    client = MagicMock()
    connection = client.realtime.connect.return_value.__aenter__.return_value
    connection.session.update = AsyncMock()
    connection.response.create = AsyncMock()
    connection.recv = AsyncMock(side_effect=events)
    return OpenAIVoiceModelProvider(openai_client=client), client, connection


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "gpt-realtime-2.1-mini"])
async def test_realtime_speech_streams_pcm_and_keeps_settings(name: str | None) -> None:
    provider, client, connection = _realtime_provider(
        SimpleNamespace(type="session.updated"),
        SimpleNamespace(type="response.output_audio.delta", delta="AQI="),
        SimpleNamespace(type="response.output_audio.delta", delta="AwQ="),
        SimpleNamespace(type="response.done", response=SimpleNamespace(status="completed")),
    )
    model = provider.get_tts_model(name)
    settings = TTSModelSettings(voice={"id": "voice_test"}, speed=1.2, instructions="Speak slowly")
    assert [chunk async for chunk in model.run("Hello!", settings)] == [b"\x01\x02", b"\x03\x04"]
    assert client.realtime.connect.call_args.kwargs["model"] == "gpt-realtime-2.1-mini"
    options = client.realtime.connect.call_args.kwargs["websocket_connection_options"]
    assert options["logger"] is get_openai_websocket_logger()
    session = connection.session.update.await_args.kwargs["session"]
    assert session["audio"]["output"] == {
        "voice": {"id": "voice_test"},
        "format": {"type": "audio/pcm", "rate": 24000},
        "speed": 1.2,
    }
    response = connection.response.create.await_args.kwargs["response"]
    assert "Speak slowly" in response["instructions"]
    assert response["input"][0]["content"] == [{"type": "input_text", "text": "Hello!"}]
    client.realtime.connect.return_value.__aexit__.assert_awaited_once()
    assert provider.get_tts_model("my-deployment").model_name == "my-deployment"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event",
    [
        SimpleNamespace(type="error"),
        SimpleNamespace(type="response.done", response=SimpleNamespace(status="failed")),
        SimpleNamespace(type="response.done", response=SimpleNamespace(status="completed")),
    ],
)
async def test_realtime_speech_rejects_incomplete_audio(event: Any) -> None:
    provider, client, _ = _realtime_provider(SimpleNamespace(type="session.updated"), event)
    with pytest.raises(RuntimeError, match="Realtime"):
        async for _ in provider.get_tts_model(None).run("Hello", TTSModelSettings()):
            pytest.fail("Unexpected audio")
    client.realtime.connect.return_value.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
async def test_realtime_speech_closes_on_cancellation() -> None:
    provider, client, _ = _realtime_provider(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        async for _ in provider.get_tts_model(None).run("Hello", TTSModelSettings()):
            pytest.fail("Unexpected audio")
    client.realtime.connect.return_value.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [TTSModelSettings(voice="nova"), TTSModelSettings(speed=2.0)])
async def test_realtime_speech_rejects_unsupported_settings(settings: TTSModelSettings) -> None:
    provider, client, _ = _realtime_provider()
    with pytest.raises(ValueError, match="Realtime"):
        async for _ in provider.get_tts_model(None).run("Hello", settings):
            pytest.fail("Unexpected audio")
    client.realtime.connect.assert_not_called()


@pytest.mark.asyncio
async def test_realtime_speech_waits_for_session_acceptance() -> None:
    provider, client, connection = _realtime_provider(
        SimpleNamespace(type="session.created"), SimpleNamespace(type="error")
    )
    with pytest.raises(RuntimeError, match="configuration"):
        async for _ in provider.get_tts_model(None).run("Hello", TTSModelSettings()):
            pytest.fail("Unexpected audio")
    connection.response.create.assert_not_awaited()
    client.realtime.connect.return_value.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
async def test_realtime_speech_cancel_at_session_update() -> None:
    provider, client, connection = _realtime_provider()
    receiving = asyncio.Event()
    ready = asyncio.Event()

    async def receive():
        if receiving.is_set():
            return SimpleNamespace(type="error")
        receiving.set()
        await ready.wait()
        return SimpleNamespace(type="session.updated")

    connection.recv.side_effect = receive

    async def synthesize() -> None:
        async for _ in provider.get_tts_model(None).run("Hello", TTSModelSettings()):
            pytest.fail("Unexpected audio")

    task = asyncio.create_task(synthesize())
    await receiving.wait()
    ready.set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    connection.response.create.assert_not_awaited()
    client.realtime.connect.return_value.__aexit__.assert_awaited_once()
