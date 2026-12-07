import asyncio
import base64
import io
import json
import wave

import pytest

from openai_agents.codex import (
    Agent,
    InMemorySessionStorage,
    PythonModelProvider,
    RunError,
    RunHooks,
    RunResult,
    Session,
    WavInput,
)

from .test_chat_completions import chat_server, completion


def recording(frames=160):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\0\0" * frames)
    return buffer.getvalue()


@pytest.mark.parametrize("entrypoint", ["run", "stream"])
def test_wav_input_remains_audio_through_stream_history_filters_and_resume(mock_model, entrypoint):
    encoded = base64.b64encode(recording()).decode("ascii")
    observed, filtered = [], []

    class Watch(RunHooks):
        async def on_model_request(self, _context, _agent, request):
            observed.append(request.input)

    def identity(data):
        filtered.append(data.input)
        return data

    with chat_server(completion("Heard."), completion("Recalled.")) as (
        provider,
        requests,
        _headers,
        _paths,
    ):

        async def run():
            storage = InMemorySessionStorage()
            agent = Agent(model="test", subagents=False, provider=provider)
            if entrypoint == "run":
                first = await agent.run(
                    WavInput(text="Listen.", data=recording()),
                    storage=storage,
                    hooks=Watch(),
                    model_input_filter=identity,
                )
                identity_id = first.session_id
            else:
                async with agent.session(
                    storage=storage, hooks=Watch(), model_input_filter=identity
                ) as session:
                    events = [
                        event
                        async for event in session.stream(
                            WavInput(text="Listen.", data=recording())
                        )
                    ]
                    first = events[-1]
                    assert isinstance(first, RunResult)
                    identity_id = session.id
            assert first.output_text == "Heard."
            assert encoded in first.state.to_json()
            assert '"input_audio"' in first.state.to_json()
            async with Session.resume(identity_id, storage=storage, provider=provider) as session:
                assert (await session.run("Remember the recording.")).output_text == "Recalled."

        asyncio.run(run())
        for request in requests:
            audio_parts = [
                part
                for message in request["messages"]
                if isinstance(message.get("content"), list)
                for part in message["content"]
                if part.get("type") == "input_audio"
            ]
            assert audio_parts == [
                {"type": "input_audio", "input_audio": {"data": encoded, "format": "wav"}}
            ]
        assert "input_audio" in json.dumps(observed)
        assert "input_audio" in json.dumps(filtered)
        assert not mock_model.requests


def test_wav_rejects_text_only_policy_before_provider_request(mock_model):
    with chat_server() as (provider, requests, _headers, _paths):
        with pytest.raises(ValueError, match="guardrails"):
            asyncio.run(
                Agent(model="test", subagents=False).run(
                    WavInput(text="Listen.", data=recording()),
                    provider=provider,
                    input_guardrail=lambda _text: True,
                )
            )
        assert not requests
        assert not mock_model.requests


def test_wav_requires_explicit_supported_provider(mock_model):
    with pytest.raises(ValueError, match="ChatCompletionsProvider"):
        asyncio.run(Agent(model="test").run(WavInput(text="Listen.", data=recording())))
    assert not mock_model.requests


@pytest.mark.parametrize("data", [b"not audio", b"", b"RIFFxxxxWAVE"])
def test_wav_requires_pcm_recording(data):
    with pytest.raises(ValueError, match="WAV"):
        WavInput(text="Listen.", data=data)


def test_wav_rejects_oversized_pcm_recording_at_construction():
    data = recording(frames=6 * 1024 * 1024)
    with pytest.raises(ValueError, match="12 MiB"):
        WavInput(text="Listen.", data=data)


def test_wav_size_limit_includes_bytes_after_the_audio_frames():
    data = recording().ljust(12 * 1024 * 1024, b"\0")
    with pytest.raises(ValueError, match="12 MiB"):
        WavInput(text="Listen.", data=data)


def _with_metadata(chunks: bytes) -> bytes:
    wav = recording()
    size = len(wav) - 8 + len(chunks)
    offset = wav.index(b"data")
    return wav[:4] + size.to_bytes(4, "little") + wav[8:offset] + chunks + wav[offset:]


def test_wav_limits_chunks_up_to_and_including_the_audio_header():
    # The format and data chunks count toward the same limit as empty metadata.
    empty = b"JUNK\0\0\0\0"
    data = _with_metadata(empty * 126)
    assert WavInput(text="Listen.", data=data).data == data
    with pytest.raises(ValueError, match="128"):
        WavInput(text="Listen.", data=_with_metadata(empty * 127))


def test_wav_skips_large_metadata_and_its_odd_byte_padding():
    payload = b"data" + b"x" * 100_001
    data = _with_metadata(b"JUNK" + len(payload).to_bytes(4, "little") + payload + b"\0")
    assert WavInput(text="Listen.", data=data).data == data


@pytest.mark.parametrize("short_file", [True, False], ids=["file", "riff"])
def test_wav_requires_audio_to_fit_inside_the_file_and_riff_container(short_file):
    data = recording()
    if short_file:
        data = data[:-2]
    else:
        data = data[:4] + (len(data) - 10).to_bytes(4, "little") + data[8:]
    with pytest.raises(ValueError, match="WAV"):
        WavInput(text="Listen.", data=data)


def test_resume_cannot_silently_replace_recording_with_text(mock_model):
    called = []

    async def text_only(request):
        called.append(request)
        yield {"type": "response.created", "response": {"id": "unexpected"}}

    with chat_server(completion("Heard.")) as (chat, requests, _headers, _paths):

        async def run():
            first = await Agent(model="test", provider=chat, subagents=False).run(
                WavInput(text="Listen.", data=recording())
            )
            actor = Agent(
                model="test", provider=PythonModelProvider(adapter=text_only), subagents=False
            )
            with pytest.raises(RunError, match="WAV history"):
                await actor.run("Again.", state=first.state)

        asyncio.run(run())
        assert len(requests) == 1
        assert not called
        assert not mock_model.requests
