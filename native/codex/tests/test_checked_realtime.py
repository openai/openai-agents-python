import asyncio
import base64
import json
from unittest.mock import AsyncMock, Mock

import pytest

from openai_agents.classic.guardrail import GuardrailFunctionOutput, OutputGuardrail
from openai_agents.classic.tool import function_tool
from openai_agents.realtime import (
    CheckedAudioPolicy,
    CheckedAudioRejected,
    OpenAIRealtimeWebSocketModel,
    RealtimeAgent,
    RealtimeModelListener,
    RealtimeModelSendInterrupt,
    RealtimeModelSendRawMessage,
    RealtimeModelSendSessionUpdate,
    RealtimePlaybackTracker,
)


class WireSocket:
    """Exercise provider-wire completion, ordering, and shutdown rather than normalized events."""

    def __init__(self):
        self.queue = asyncio.Queue()
        self.sent = []
        self.requested = asyncio.Event()
        self.closed = asyncio.Event()
        self.committing = asyncio.Event()

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.queue.get()
        while isinstance(item, asyncio.Event):
            item.set()
            item = await self.queue.get()
        if item is None:
            raise StopAsyncIteration
        return json.dumps(item)

    async def send(self, payload):
        event = json.loads(payload)
        self.sent.append(event)
        if event["type"] == "session.update":
            await self.queue.put(
                {"type": "session.updated", "event_id": "config", "session": event["session"]}
            )
        elif event["type"] == "response.create":
            self.requested.set()
        elif event["type"] == "conversation.item.create" and event["item"]["role"] == "assistant":
            self.committing.set()

    async def flush(self):
        reached = asyncio.Event()
        await self.queue.put(reached)
        await reached.wait()

    async def close(self):
        self.closed.set()
        await self.queue.put(None)


class Listener(RealtimeModelListener):
    def __init__(self):
        self.events = []
        self.ended = asyncio.Event()
        self.removed = asyncio.Event()

    async def on_event(self, event):
        self.events.append(event)
        if event.type == "turn_ended":
            self.ended.set()
        elif event.type == "item_deleted":
            self.removed.set()


def setup(monkeypatch, check, *, limit=100_000, agent=None, config=None, checked=True):
    socket = WireSocket()
    model = OpenAIRealtimeWebSocketModel(
        checked_audio=CheckedAudioPolicy(check=check, max_buffer_bytes=limit) if checked else None
    )
    monkeypatch.setattr(model, "_create_websocket_connection", AsyncMock(return_value=socket))
    listener = Listener()
    model.add_listener(listener)
    tracker = RealtimePlaybackTracker()
    session = (agent or RealtimeAgent(name="Speaker")).start(
        model=model,
        config=config if config is not None else {"tracing_disabled": True},
        model_config={
            "api_key": "synthetic-test-key",
            "playback_tracker": tracker,
            "initial_model_settings": {
                "turn_detection": None,
                "output_modalities": ["audio"],
                "tracing": None,
            },
        },
    )
    return socket, model, listener, tracker, session


async def request(socket, model):
    socket.requested.clear()
    await model.send_event(RealtimeModelSendRawMessage(message={"type": "response.create"}))
    await socket.requested.wait()


async def response(
    socket,
    *,
    response_id="first",
    transcript="Approved words",
    data=b"\0" * 96_000,
    status="completed",
    complete=True,
    final_content=None,
    part_type="audio",
):
    item_id = "audio_" + response_id
    await socket.queue.put(
        {
            "type": "response.created",
            "event_id": "created",
            "response": {
                "id": response_id,
                "object": "realtime.response",
                "status": "in_progress",
                "output": [],
            },
        }
    )
    part = {
        "response_id": response_id,
        "item_id": item_id,
        "output_index": 0,
        "content_index": 0,
    }
    await socket.queue.put(
        {
            **part,
            "type": "response.content_part.added",
            "event_id": "part",
            "part": {"type": part_type, "transcript": ""},
        }
    )
    await socket.queue.put(
        {
            "type": "response.output_audio.delta",
            "event_id": "audio",
            "response_id": response_id,
            "item_id": item_id,
            "output_index": 0,
            "content_index": 0,
            "delta": base64.b64encode(data).decode(),
        }
    )
    await socket.queue.put(
        {
            "type": "response.output_audio_transcript.delta",
            "event_id": "draft",
            "response_id": response_id,
            "item_id": item_id,
            "output_index": 0,
            "content_index": 0,
            "delta": "PRIVATE UNCHECKED DRAFT",
        }
    )
    await socket.queue.put(
        {
            "type": "response.output_audio_transcript.done",
            "event_id": "transcript",
            "response_id": response_id,
            "item_id": item_id,
            "output_index": 0,
            "content_index": 0,
            "transcript": transcript,
        }
    )
    await socket.queue.put(
        {
            "type": "response.output_audio.done",
            "event_id": "audio_done",
            "response_id": response_id,
            "item_id": item_id,
            "output_index": 0,
            "content_index": 0,
        }
    )
    await socket.queue.put(
        {
            **part,
            "type": "response.content_part.done",
            "event_id": "part_done",
            "part": {"type": part_type, "transcript": transcript},
        }
    )
    if complete:
        await socket.queue.put(
            {
                "type": "response.done",
                "event_id": "done",
                "response": {
                    "id": response_id,
                    "object": "realtime.response",
                    "status": status,
                    "output": [
                        {
                            "id": item_id,
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [
                                {"type": "output_audio", "transcript": transcript}
                                if final_content is None
                                else final_content
                            ],
                        }
                    ],
                },
            }
        )


async def response_with_audio_declarations(socket, created_fields, done_fields):
    """Keep provider declarations on the actual response lifecycle wire events."""
    script = WireSocket()
    await response(script)
    while not script.queue.empty():
        event = script.queue.get_nowait()
        if event["type"] == "response.created":
            event["response"].update(created_fields)
        elif event["type"] == "response.done":
            event["response"].update(done_fields)
        await socket.queue.put(event)


@pytest.mark.parametrize("boundary", ["response.created", "response.done"])
@pytest.mark.parametrize(
    "audio",
    [
        pytest.param({"output": {"format": {"type": "audio/pcmu"}}}, id="pcmu"),
        pytest.param({"output": {"format": {"type": "audio/pcma"}}}, id="pcma"),
        pytest.param(
            {"output": {"format": {"type": "audio/pcm", "rate": 16000}}}, id="changed-rate"
        ),
        pytest.param({"output": {"format": {"rate": 16000}}}, id="changed-rate-without-type"),
        pytest.param({"output": {"format": "pcm16"}}, id="malformed-format"),
        pytest.param({"output": []}, id="malformed-output"),
        pytest.param({"output": {"format": {"type": "audio/opus"}}}, id="unknown-format"),
    ],
)
def test_checked_response_rejects_unsupported_audio_declarations(monkeypatch, boundary, audio):
    async def run():
        check = AsyncMock(return_value=True)
        socket, model, listener, _, context = setup(monkeypatch, check, limit=200_000)
        async with context as session:
            await request(socket, model)
            valid = {"audio": {"output": {"format": {"type": "audio/pcm", "rate": 24000}}}}
            await response_with_audio_declarations(
                socket,
                {"audio": audio} if boundary == "response.created" else valid,
                {"audio": audio} if boundary == "response.done" else valid,
            )
            outcomes = [
                asyncio.create_task(socket.closed.wait()),
                asyncio.create_task(listener.ended.wait()),
            ]
            try:
                await asyncio.wait(outcomes, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in outcomes:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*outcomes, return_exceptions=True)
            assert socket.closed.is_set()
            check.assert_not_awaited()
            assert not [e for e in listener.events if e.type in {"audio", "transcript_delta"}]
            assert not session._history
            assert any(
                e.type == "exception" and isinstance(e.exception, CheckedAudioRejected)
                for e in listener.events
            )

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({}, id="absent"),
        pytest.param({"audio": None}, id="null-audio"),
        pytest.param({"audio": {}}, id="empty-audio"),
        pytest.param({"audio": {"output": None}}, id="null-output"),
        pytest.param({"audio": {"output": {}}}, id="empty-output"),
        pytest.param({"audio": {"output": {"format": None}}}, id="null-format"),
        pytest.param({"audio": {"output": {"format": {}}}}, id="empty-format"),
        pytest.param(
            {"audio": {"output": {"format": {"type": "audio/pcm"}}}}, id="pcm-default-rate"
        ),
        pytest.param({"audio": {"output": {"format": {"rate": 24000}}}}, id="pcm-default-type"),
        pytest.param(
            {"audio": {"output": {"format": {"type": "audio/pcm", "rate": 24000}}}},
            id="pcm-24khz",
        ),
    ],
)
@pytest.mark.parametrize("boundary", ["both", "created-only", "done-only"])
def test_checked_response_accepts_pcm_or_optional_audio_declarations(monkeypatch, fields, boundary):
    async def run():
        check = AsyncMock(return_value=True)
        socket, model, listener, _, context = setup(monkeypatch, check, limit=200_000)
        async with context as session:
            await request(socket, model)
            await response_with_audio_declarations(
                socket,
                {} if boundary == "done-only" else fields,
                {} if boundary == "created-only" else fields,
            )
            await listener.ended.wait()
            check.assert_awaited_once_with(bytes(96_000), "Approved words")
            assert b"".join(e.data for e in listener.events if e.type == "audio") == bytes(96_000)
            assert "Approved words" in repr(session._history)
            assert not socket.closed.is_set()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("encoding", ["audio/pcmu", "audio/pcma"])
def test_unchecked_response_audio_declarations_keep_existing_delivery(monkeypatch, encoding):
    async def run():
        check = AsyncMock()
        socket, model, listener, _, context = setup(monkeypatch, check, checked=False)
        async with context:
            await request(socket, model)
            fields = {"audio": {"output": {"format": {"type": encoding}}}}
            await response_with_audio_declarations(socket, fields, fields)
            await listener.ended.wait()
            check.assert_not_awaited()
            assert b"".join(e.data for e in listener.events if e.type == "audio") == bytes(96_000)
            declarations = [
                e.data["response"]["audio"]
                for e in listener.events
                if e.type == "raw_server_event"
                and e.data["type"] in {"response.created", "response.done"}
            ]
            assert declarations == [fields["audio"], fields["audio"]]
            assert not socket.closed.is_set()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("checked", [True, False])
def test_input_transcription_after_completed_audio_allows_continuation(monkeypatch, checked):
    async def run():
        check = AsyncMock(return_value=True)
        socket, model, listener, tracker, context = setup(
            monkeypatch, check, checked=checked, limit=200_000
        )
        async with context as session:
            configuration = next(m for m in socket.sent if m["type"] == "session.update")
            assert configuration["session"]["audio"]["input"]["transcription"] == {
                "model": "gpt-4o-mini-transcribe"
            }
            await request(socket, model)
            await response(socket)
            await listener.ended.wait()
            assert model._current_item_id == "audio_first"
            tracker.on_play_bytes("audio_first", 0, bytes(96_000))

            await session.send_audio(bytes(4800), commit=True)
            assert any(m["type"] == "input_audio_buffer.append" for m in socket.sent)
            assert any(m["type"] == "input_audio_buffer.commit" for m in socket.sent)
            if checked:
                committed = next(
                    m["item"] for m in socket.sent if m["type"] == "conversation.item.create"
                )
                await socket.queue.put(
                    {
                        "type": "conversation.item.done",
                        "event_id": "acknowledged",
                        "item": dict(committed, status="completed"),
                    }
                )
            await socket.queue.put(
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "event_id": "input_transcribed",
                    "item_id": "user_second",
                    "content_index": 0,
                    "transcript": "Please continue",
                    "usage": {
                        "type": "tokens",
                        "input_tokens": 10,
                        "output_tokens": 2,
                        "total_tokens": 12,
                    },
                }
            )
            await socket.flush()
            transcriptions = [
                e for e in listener.events if e.type == "input_audio_transcription_completed"
            ]
            assert [(e.item_id, e.transcript) for e in transcriptions] == [
                ("user_second", "Please continue")
            ]
            assert "Please continue" in repr(session._history)
            retrieves = [m for m in socket.sent if m["type"] == "conversation.item.retrieve"]
            assert [m["item_id"] for m in retrieves] == ([] if checked else ["audio_first"])
            assert not socket.closed.is_set()
            assert not any(e.type == "error" for e in listener.events)

            listener.ended.clear()
            await request(socket, model)
            await response(socket, response_id="second", transcript="Continuing")
            await listener.ended.wait()
            assert any(item.item_id == "audio_second" for item in session._history)
            assert [e.response_id for e in listener.events if e.type == "audio"] == [
                "first",
                "second",
            ]
            assert check.await_count == (2 if checked else 0)
            assert not socket.closed.is_set()

    asyncio.run(asyncio.wait_for(run(), 10))


def test_checked_audio_checks_bytes_and_transcript_before_any_listener_or_history(monkeypatch):
    async def run():
        checking = asyncio.Event()
        release = asyncio.Event()
        received = []

        async def check(audio, transcript):
            received.append((audio, transcript))
            checking.set()
            await release.wait()
            return True

        socket, model, listener, tracker, context = setup(monkeypatch, check, limit=200_000)
        async with context as session:
            await request(socket, model)
            await response(socket, part_type="output_audio")
            await checking.wait()
            assert not listener.events
            assert session._history == []
            with pytest.raises(CheckedAudioRejected):
                await model.send_event(
                    RealtimeModelSendRawMessage(message={"type": "response.create"})
                )
            release.set()
            await listener.ended.wait()
            audio = [event.data for event in listener.events if event.type == "audio"]
            assert b"".join(audio) == received[0][0] == bytes(96_000)
            assert received[0][1] == "Approved words"
            assert not [event for event in listener.events if event.type == "raw_server_event"]
            assert "PRIVATE UNCHECKED DRAFT" not in repr(listener.events)
            assert "PRIVATE UNCHECKED DRAFT" not in repr(session._history)
            assert "Approved words" in repr(session._history)
            tracker.on_play_ms("audio_first", 0, 500)
            await session.interrupt()
            assert listener.removed.is_set()
            assert not session._history
            assert not [m for m in socket.sent if m["type"] == "conversation.item.truncate"]
        assert socket.closed.is_set()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("accept_second", [True, False])
def test_checked_turn_ended_can_request_next_response(monkeypatch, accept_second):
    async def run():
        checking = asyncio.Event()
        release = asyncio.Event()
        first_finished = asyncio.Event()
        second_ended = asyncio.Event()
        checked = []

        async def check(_audio, transcript):
            checked.append(transcript)
            if transcript == "Second approved":
                checking.set()
                await release.wait()
                return accept_second
            asyncio.current_task().add_done_callback(lambda _: first_finished.set())
            return True

        socket, model, listener, _, context = setup(monkeypatch, check, limit=200_000)

        class Followup(RealtimeModelListener):
            async def on_event(self, event):
                if event.type != "turn_ended":
                    return
                if event.response_id == "first":
                    await request(socket, model)
                    await response(socket, response_id="second", transcript="Second approved")
                    # Keep the terminal callback active until the successor owns its approval.
                    await checking.wait()
                elif event.response_id == "second":
                    second_ended.set()

        model.add_listener(Followup())
        async with context as session:
            try:
                await request(socket, model)
                await response(socket)
                await first_finished.wait()
                assert checked == ["Approved words", "Second approved"]
                assert not socket.closed.is_set()
                assert "Second approved" not in repr(session._history)
                assert not any(
                    event.type == "audio" and event.response_id == "second"
                    for event in listener.events
                )
                with pytest.raises(CheckedAudioRejected, match="one manual response"):
                    await request(socket, model)
                assert sum(event["type"] == "response.create" for event in socket.sent) == 2
                release.set()
                if accept_second:
                    await second_ended.wait()
                    assert not socket.closed.is_set()
                    assert "Second approved" in repr(session._history)
                    assert [
                        event.response_id for event in listener.events if event.type == "audio"
                    ] == ["first", "second"]
                else:
                    await socket.closed.wait()
                    assert not second_ended.is_set()
                    assert "Second approved" not in repr(listener.events)
                    assert "Second approved" not in repr(session._history)
                    errors = [
                        event.exception for event in listener.events if event.type == "exception"
                    ]
                    assert len(errors) == 1
                    assert isinstance(errors[0], CheckedAudioRejected)
                    assert str(errors[0]) == "Checked audio was not accepted"
            finally:
                release.set()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize(
    "failure", ["deny", "exception", "cap", "incomplete", "disconnect", "mixed", "overlap"]
)
def test_checked_audio_failure_never_exposes_output_or_reuses_provider_history(
    monkeypatch, failure
):
    async def run():
        called = []

        async def check(audio, transcript):
            called.append((audio, transcript))
            if failure == "exception":
                raise ValueError("PRIVATE POLICY ERROR")
            return failure != "deny"

        socket, model, listener, _, context = setup(
            monkeypatch, check, limit=1000 if failure == "cap" else 200_000
        )
        async with context as session:
            await request(socket, model)
            if failure in {"mixed", "overlap"}:
                await response(socket, complete=False)
                if failure == "mixed":
                    await socket.queue.put(
                        {
                            "type": "response.output_text.delta",
                            "event_id": "mixed",
                            "response_id": "first",
                            "item_id": "other",
                            "output_index": 0,
                            "content_index": 0,
                            "delta": "PRIVATE MIXED OUTPUT",
                        }
                    )
                else:
                    await response(socket, response_id="other")
            else:
                await response(
                    socket,
                    status="incomplete" if failure == "incomplete" else "completed",
                    complete=failure != "disconnect",
                )
                if failure == "disconnect":
                    await socket.queue.put(None)
            await socket.closed.wait()
            assert not [
                event
                for event in listener.events
                if event.type in {"audio", "transcript_delta", "raw_server_event", "item_updated"}
            ]
            assert session._history == []
            assert "PRIVATE" not in repr(listener.events)
            assert [event.exception for event in listener.events if event.type == "exception"]
            with pytest.raises(CheckedAudioRejected):
                async for event in session:
                    assert "PRIVATE" not in repr(event)
            with pytest.raises(CheckedAudioRejected):
                await request(socket, model)
        if failure in {"deny", "exception"}:
            assert len(called) == 1
        else:
            assert not called

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("close_path", ["model", "session", "context"])
@pytest.mark.parametrize("observer", ["ok", "error", "reentrant_error"])
def test_checked_close_retracts_and_stops_owned_clips(monkeypatch, close_path, observer):
    async def run():
        socket, model, listener, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        device = Mock()
        queued = []
        stopped = []
        deleted = []

        class Observer(RealtimeModelListener):
            async def on_event(self, event):
                if event.type not in {"item_deleted", "audio_interrupted"}:
                    return
                if observer == "reentrant_error":
                    await model.close()
                    await session.close()
                    await asyncio.create_task(session.close())
                if observer != "ok":
                    raise RuntimeError("close observer failed")

        class Device(RealtimeModelListener):
            close = device.close

            async def on_event(self, event):
                if event.type == "audio":
                    queued.append(event.item_id)
                elif event.type == "item_deleted":
                    deleted.append(event.item_id)
                elif event.type == "audio_interrupted":
                    assert not session._history
                    assert not socket.closed.is_set()
                    queued.remove(event.item_id)
                    stopped.append(event.item_id)
                    device.stop(event.item_id)

        model.add_listener(Observer())
        playback = Device()
        model.add_listener(playback)
        session = await context.__aenter__()
        try:
            for name in ("first", "second", "third"):
                listener.ended.clear()
                await request(socket, model)
                await response(socket, response_id=name)
                await listener.ended.wait()
            assert queued == ["audio_first", "audio_second", "audio_third"]
            assert len(session._history) == 3
            if close_path == "model":
                closing = model.close()
            elif close_path == "session":
                closing = session.close()
            else:
                closing = context.__aexit__(None, None, None)
            if observer == "ok":
                await closing
            else:
                with pytest.raises(RuntimeError, match="close observer failed"):
                    await closing
            # A reentrant cleanup can still be joining the original failed model close.
            (settled,) = await asyncio.gather(session.close(), return_exceptions=True)
            if settled is not None:
                assert observer != "ok"
                assert isinstance(settled, RuntimeError) and "close observer failed" in str(settled)
            await model.close()
            await session.close()
            assert stopped == deleted == ["audio_first", "audio_second", "audio_third"]
            assert not queued and not session._history
            assert not model._checked_playback and model._checked_response is None
            assert session._closed and session not in model._listeners
            assert playback in model._listeners
            assert socket.closed.is_set()
            events = []
            while not session._event_queue.empty():
                events.append(session._event_queue.get_nowait())
            assert [
                e.item_id for e in events if getattr(e, "type", None) == "audio_interrupted"
            ] == stopped
            assert any(
                getattr(e, "type", None) == "history_updated" and not e.history for e in events
            )
            assert not [m for m in socket.sent if m["type"] == "conversation.item.truncate"]
            device.close.assert_not_called()
            assert device.stop.call_count == 3
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("close_path", ["model", "session"])
def test_checked_close_preserves_confirmed_playback_history(monkeypatch, close_path):
    async def run():
        socket, model, listener, tracker, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        async with context as session:
            await request(socket, model)
            await response(socket)
            await listener.ended.wait()
            tracker.on_play_bytes("audio_first", 0, bytes(96_000))
            await (model.close() if close_path == "model" else session.close())
            assert "Approved words" in repr(session._history)
            assert not [
                e for e in listener.events if e.type in {"item_deleted", "audio_interrupted"}
            ]
            assert not model._checked_playback
            assert socket.closed.is_set()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("close_path", ["model", "session"])
@pytest.mark.parametrize("cancel", ["caller", "observer"])
def test_checked_close_finishes_stop_delivery_after_cancellation(monkeypatch, close_path, cancel):
    async def run():
        socket, model, listener, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        entered = asyncio.Event()
        release = asyncio.Event()
        stopped = []

        class Observer(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "item_deleted" and event.item_id == "audio_first":
                    entered.set()
                    await release.wait()
                    if cancel == "observer":
                        raise asyncio.CancelledError

        class Device(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio_interrupted":
                    assert not session._history
                    stopped.append(event.item_id)

        model.add_listener(Observer())
        model.add_listener(Device())
        async with context as session:
            for name in ("first", "second"):
                listener.ended.clear()
                await request(socket, model)
                await response(socket, response_id=name)
                await listener.ended.wait()
            closing = asyncio.create_task(
                model.close() if close_path == "model" else session.close()
            )
            try:
                await entered.wait()
                if cancel == "caller":
                    closing.cancel()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await closing
                await session.close()
                assert stopped == ["audio_first", "audio_second"]
                assert not session._history and not model._checked_playback
                assert socket.closed.is_set()
            finally:
                release.set()
                await asyncio.gather(closing, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("close_path", ["model", "session"])
def test_checked_close_stops_audio_while_release_callback_is_suspended(monkeypatch, close_path):
    async def run():
        socket, model, _, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        received = asyncio.Event()
        suspended = asyncio.Event()
        stopped = []

        class Device(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio":
                    received.set()
                    await suspended.wait()
                elif event.type == "audio_interrupted":
                    stopped.append(event.item_id)

        model.add_listener(Device())
        async with context as session:
            try:
                await request(socket, model)
                await response(socket)
                await received.wait()
                await (model.close() if close_path == "model" else session.close())
                assert stopped == ["audio_first"]
                assert not session._history and not model._checked_playback
                assert socket.closed.is_set()
            finally:
                suspended.set()

    asyncio.run(asyncio.wait_for(run(), 10))


def test_unchecked_session_close_retains_transport_failure_retry(monkeypatch):
    async def run():
        socket, model, _, _, context = setup(monkeypatch, AsyncMock(), checked=False)
        session = await context.__aenter__()
        close = model.close
        attempts = 0

        async def fail_once():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transport close failed")
            await close()

        monkeypatch.setattr(model, "close", fail_once)
        with pytest.raises(RuntimeError, match="transport close failed"):
            await session.close()
        assert not session._closed and not socket.closed.is_set()
        await session.close()
        await session.close()
        assert session._closed and socket.closed.is_set()
        assert attempts == 2

    asyncio.run(asyncio.wait_for(run(), 10))


def test_checked_audio_close_discards_cancellation_resistant_late_approval(monkeypatch):
    async def run():
        checking = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def check(_audio, _transcript):
            checking.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            finished.set()
            return True

        socket, model, listener, _, context = setup(monkeypatch, check, limit=200_000)
        async with context as session:
            await request(socket, model)
            await response(socket)
            await checking.wait()
            await session.close()
            release.set()
            await finished.wait()
        assert socket.closed.is_set()
        assert not listener.events

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("phase", ["requested", "checking"])
def test_checked_audio_interruption_closes_without_publishing(monkeypatch, phase):
    async def run():
        checking = asyncio.Event()
        stopped = asyncio.Event()

        async def check(_audio, _transcript):
            checking.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
            return True

        socket, model, listener, _, context = setup(monkeypatch, check, limit=200_000)
        async with context as session:
            await request(socket, model)
            if phase == "checking":
                await response(socket)
                await checking.wait()
                with pytest.raises(CheckedAudioRejected, match="accepted audio"):
                    await model.send_event(
                        RealtimeModelSendRawMessage(
                            message={
                                "type": "conversation.item.truncate",
                                "other_data": {
                                    "item_id": "audio_first",
                                    "content_index": 0,
                                    "audio_end_ms": 0,
                                },
                            }
                        )
                    )
                assert not any(e["type"] == "conversation.item.truncate" for e in socket.sent)
            await session.interrupt()
            await socket.closed.wait()
            if phase == "checking":
                await stopped.wait()
            assert not [event for event in listener.events if event.type == "audio"]
            assert not [event for event in listener.events if event.type == "audio_interrupted"]
            assert session._history == []

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("event_type", ["audio", "transcript_delta", "item_updated"])
@pytest.mark.parametrize("action", ["close", "interrupt", "interrupt_empty"])
def test_checked_playback_rechecks_ownership_between_listeners(monkeypatch, event_type, action):
    async def run():
        settled = asyncio.Event()

        async def check(_audio, _transcript):
            asyncio.current_task().add_done_callback(lambda _: settled.set())
            return True

        socket, model, _, tracker, context = setup(monkeypatch, check, limit=200_000)
        downstream = Listener()

        class Stop(RealtimeModelListener):
            stopped = False

            async def on_event(self, event):
                if event.type != event_type or self.stopped:
                    return
                self.stopped = True
                downstream.events.clear()
                if action == "close":
                    await model.close()
                else:
                    tracker.on_play_ms("audio_first", 0, 0 if action == "interrupt_empty" else 500)
                    await session.interrupt()

        stop = Stop()
        model.add_listener(stop)
        model.add_listener(downstream)
        async with context as session:
            await request(socket, model)
            await response(socket)
            await settled.wait()
            assert stop.stopped
            if action == "close":
                assert socket.closed.is_set()
                assert [event.type for event in downstream.events] == [
                    "item_deleted",
                    "audio_interrupted",
                ]
            else:
                assert downstream.ended.is_set()
                assert not socket.closed.is_set()
                assert "Approved words" not in repr(session._history)
                assert "Approved words" not in repr(downstream.events)
                assert not any(e.type in {"audio", "audio_done"} for e in downstream.events)
                assert downstream.removed.is_set()
                assert not session._history

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("when", ["checking", "ended"])
def test_late_interruption_does_not_reject_next_checked_response(monkeypatch, when):
    async def run():
        checking = asyncio.Event()
        release = asyncio.Event()

        async def check(_audio, transcript):
            if transcript == "Second approved":
                checking.set()
                await release.wait()
            return True

        socket, model, listener, tracker, context = setup(monkeypatch, check, limit=200_000)
        async with context as session:
            await request(socket, model)
            await response(socket)
            await listener.ended.wait()
            listener.ended.clear()
            await request(socket, model)
            await response(socket, response_id="second", transcript="Second approved")
            await checking.wait()
            if when == "ended":
                release.set()
                await listener.ended.wait()
            tracker.on_play_ms("audio_first", 0, 500)
            await socket.queue.put(
                {
                    "type": "response.output_audio.delta",
                    "event_id": "late",
                    "response_id": "first",
                    "item_id": "audio_first",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": "AAAAAA==",
                }
            )
            await model.send_event(
                RealtimeModelSendInterrupt(force_response_cancel=True, response_id="first")
            )
            assert listener.removed.is_set()
            assert "Approved words" not in repr(session._history)
            assert not socket.closed.is_set()
            assert not [event for event in socket.sent if event["type"] == "response.cancel"]
            release.set()
            await listener.ended.wait()
            assert "Second approved" in repr(session._history)
            assert [event.response_id for event in listener.events if event.type == "audio"] == [
                "first",
                "second",
            ]

    asyncio.run(asyncio.wait_for(run(), 10))


def test_manual_truncate_withdraws_playback_without_sending_out_of_band_item(monkeypatch):
    async def run():
        async def check(_audio, _transcript):
            return True

        socket, model, _, _, context = setup(monkeypatch, check, limit=200_000)
        downstream = Listener()

        class Truncate(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio":
                    await model.send_event(
                        RealtimeModelSendRawMessage(
                            message={
                                "type": "conversation.item.truncate",
                                "other_data": {
                                    "item_id": "audio_first",
                                    "content_index": 0,
                                    "audio_end_ms": 500,
                                },
                            }
                        )
                    )

        model.add_listener(Truncate())
        model.add_listener(downstream)
        async with context as session:
            await request(socket, model)
            await response(socket)
            await downstream.ended.wait()
            assert downstream.removed.is_set()
            assert not [m for m in socket.sent if m["type"] == "conversation.item.truncate"]
            assert not [event for event in downstream.events if event.type == "audio"]
            assert "Approved words" not in repr(downstream.events)
            assert "Approved words" not in repr(session._history)

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("boundary", ["item_deleted", "audio_interrupted"])
@pytest.mark.parametrize("delivery", ["active", "delayed", "already_stopped"])
@pytest.mark.parametrize("owner", ["session", "model"])
def test_checked_reentrant_close_preserves_pending_stop_fanout(
    monkeypatch, boundary, delivery, owner
):
    async def run():
        socket, model, listener, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        armed = False
        requested = []
        stopped = []
        deleted = []
        received = asyncio.Event()
        resume = asyncio.Event()
        playback = set()
        delivered = []

        class ClosingObserver(RealtimeModelListener):
            async def on_event(self, event):
                nonlocal armed
                if armed and event.type == boundary:
                    armed = False
                    await (session.close() if owner == "session" else model.close())
                    requested.append(True)

        class Monitor(RealtimeModelListener):
            close = Mock()

            async def on_event(self, event):
                if event.type == "item_deleted":
                    deleted.append(event.item_id)
                elif event.type == "audio_interrupted":
                    stopped.append(event.item_id)

        monitor = Monitor()
        model.add_listener(ClosingObserver())
        model.add_listener(monitor)
        async with context as session:

            async def consume():
                async for event in session:
                    delivered.append(event)
                    if event.type == "audio":
                        playback.add(event.item_id)
                        if playback == {"audio_first", "audio_second"}:
                            received.set()
                            # Pause between reads to isolate model fanout from reader-exit timing.
                            await resume.wait()
                    elif event.type == "audio_interrupted":
                        playback.discard(event.item_id)

            consumer = asyncio.create_task(consume()) if delivery == "active" else None
            try:
                if delivery == "already_stopped":
                    await request(socket, model)
                    await response(socket, response_id="old")
                    await listener.ended.wait()
                    await model.send_event(RealtimeModelSendInterrupt(playback_only=True))
                for name in ("first", "second"):
                    listener.ended.clear()
                    await request(socket, model)
                    await response(socket, response_id=name)
                    await listener.ended.wait()
                if consumer is not None:
                    await received.wait()
                armed = True
                await model.send_event(RealtimeModelSendInterrupt(playback_only=True))
                if owner == "model":
                    # The callback's explicit close must run without a later session close.
                    await asyncio.wait_for(socket.closed.wait(), 2)
                await session.close()
                await model.close()
                assert requested == [True]
                expected = ["audio_old"] if delivery == "already_stopped" else []
                expected += ["audio_first", "audio_second"]
                assert stopped == deleted == expected
                assert not session._history
                resume.set()
                if consumer is None:
                    consumer = asyncio.create_task(consume())
                await consumer
                assert not playback
                assert [e.item_id for e in delivered if e.type == "audio_interrupted"] == expected
                if delivery != "active":
                    assert not [e for e in delivered if e.type in {"audio", "audio_end"}]
                    assert not [e for e in delivered if e.type == "history_updated" and e.history]
                histories = [e.history for e in delivered if e.type == "history_updated"]
                assert histories and not histories[-1]
                assert not model._checked_stop_deliveries
                assert socket.closed.is_set()
                monitor.close.assert_not_called()
                assert monitor in model._listeners
            finally:
                resume.set()
                if consumer is not None:
                    if not consumer.done():
                        consumer.cancel()
                    await asyncio.gather(consumer, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("boundary", ["item_deleted", "audio_interrupted"])
@pytest.mark.parametrize("failure", ["observer", "cancel_observer", "cancel_caller"])
def test_checked_reentrant_stop_fanout_retains_errors_and_cancellation(
    monkeypatch, boundary, failure
):
    async def run():
        socket, model, listener, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        entered = asyncio.Event()
        release = asyncio.Event()
        stopped = []
        deleted = []

        class ClosingObserver(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == boundary and not entered.is_set():
                    await session.close()
                    entered.set()
                    await release.wait()
                    if failure == "cancel_observer":
                        raise asyncio.CancelledError
                if failure == "observer" and event.type in {"item_deleted", "audio_interrupted"}:
                    raise RuntimeError("fanout observer failed")

        class Monitor(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "item_deleted":
                    deleted.append(event.item_id)
                elif event.type == "audio_interrupted":
                    stopped.append(event.item_id)

        model.add_listener(ClosingObserver())
        model.add_listener(Monitor())
        async with context as session:
            for name in ("first", "second"):
                listener.ended.clear()
                await request(socket, model)
                await response(socket, response_id=name)
                await listener.ended.wait()
            interrupt = asyncio.create_task(
                model.send_event(RealtimeModelSendInterrupt(playback_only=True))
            )
            try:
                await entered.wait()
                if failure == "cancel_caller":
                    interrupt.cancel()
                release.set()
                if failure == "observer":
                    with pytest.raises(RuntimeError, match="fanout observer failed") as error:
                        await interrupt
                    assert len(error.value.errors) == 4
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await interrupt
                await session.close()
                assert stopped == deleted == ["audio_first", "audio_second"]
                assert not session._history and socket.closed.is_set()
                assert not model._checked_playback
                assert not model._checked_stop_deliveries
            finally:
                release.set()
                await asyncio.gather(interrupt, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 10))


def test_checked_close_during_interrupted_history_removal(monkeypatch):
    async def run():
        async def check(_audio, _transcript):
            return True

        socket, model, listener, tracker, context = setup(monkeypatch, check, limit=200_000)
        closed = asyncio.Future()

        class Stop(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "item_deleted" and listener.removed.is_set():
                    try:
                        await model.close()
                    except BaseException as exc:
                        closed.set_exception(exc)
                    else:
                        closed.set_result(None)

        model.add_listener(Stop())
        async with context as session:
            await request(socket, model)
            await response(socket)
            await listener.ended.wait()
            tracker.on_play_ms("audio_first", 0, 500)
            await session.interrupt()
            await asyncio.shield(closed)
            await model.close()
            assert socket.closed.is_set()

    asyncio.run(asyncio.wait_for(run(), 10))


def test_checked_audio_rejects_unsafe_configuration_and_automatic_followups(monkeypatch):
    async def check(_audio, _transcript):
        return True

    async def run():
        model = OpenAIRealtimeWebSocketModel(
            checked_audio=CheckedAudioPolicy(check=check, max_buffer_bytes=1000)
        )
        connect = AsyncMock()
        monkeypatch.setattr(model, "_create_websocket_connection", connect)
        with pytest.raises(CheckedAudioRejected):
            await model.connect({"api_key": "synthetic"})
        assert not connect.called
        socket, model, _, _, context = setup(monkeypatch, check)
        async with context as session:
            before = len(socket.sent)
            with pytest.raises(CheckedAudioRejected):
                await session.send_message("Must not start automatically")
            with pytest.raises(CheckedAudioRejected):
                await model.send_event(
                    RealtimeModelSendSessionUpdate(
                        session_settings={"turn_detection": {"type": "server_vad"}}
                    )
                )
            assert len(socket.sent) == before

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("source", ["agent", "run_config", "instructions"])
@pytest.mark.parametrize("checked", [True, False])
def test_checked_audio_refuses_output_guardrails_before_connect(monkeypatch, source, checked):
    async def run():
        check = AsyncMock(return_value=True)
        reject = AsyncMock(
            return_value=GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)
        )
        guardrail = OutputGuardrail(guardrail_function=reject, name="reject")
        agent = RealtimeAgent(name="Speaker")
        config = {"tracing_disabled": True}
        if source == "agent":
            agent.output_guardrails.append(guardrail)
        elif source == "run_config":
            config["output_guardrails"] = [guardrail]
        else:

            async def instructions(_context, _agent):
                config["output_guardrails"] = [guardrail]
                return "Speak safely."

            agent.instructions = instructions
        socket, model, listener, _, context = setup(
            monkeypatch, check, agent=agent, config=config, checked=checked
        )
        if checked:
            with pytest.raises(CheckedAudioRejected, match="CheckedAudioPolicy.check"):
                async with context:
                    pytest.fail("Unsafe session connected")
            model._create_websocket_connection.assert_not_awaited()
            assert not socket.sent
            assert not listener.events
        else:
            async with context as session:
                await session.send_audio(b"\0\0")
                assert any(event["type"] == "input_audio_buffer.append" for event in socket.sent)
        check.assert_not_awaited()
        reject.assert_not_awaited()

    asyncio.run(asyncio.wait_for(run(), 10))


def test_checked_audio_refuses_guardrails_on_agent_update_without_replacing_agent(monkeypatch):
    async def run():
        check = AsyncMock(return_value=True)
        guardrail = OutputGuardrail(guardrail_function=AsyncMock(), name="reject")
        socket, _, _, _, context = setup(monkeypatch, check)
        async with context as session:
            before = list(socket.sent)
            with pytest.raises(CheckedAudioRejected, match="output guardrails"):
                await session.update_agent(
                    RealtimeAgent(name="Unsafe", output_guardrails=[guardrail])
                )
            assert socket.sent == before
            await session.send_audio(b"\0\0")
            assert socket.sent[-1]["type"] == "input_audio_buffer.append"
            assert not socket.closed.is_set()
        check.assert_not_awaited()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("source", ["agent", "run_config"])
@pytest.mark.parametrize("input_kind", ["audio", "message", "manual"])
def test_checked_audio_refuses_input_after_guardrail_configuration_changes(
    monkeypatch, source, input_kind
):
    async def run():
        check = AsyncMock(return_value=True)
        guardrail = OutputGuardrail(guardrail_function=AsyncMock(), name="reject")
        agent = RealtimeAgent(name="Speaker")
        config = {"tracing_disabled": True}
        socket, _, _, _, context = setup(monkeypatch, check, agent=agent, config=config)
        async with context as session:
            model = session.model
            if source == "agent":
                agent.output_guardrails.append(guardrail)
            else:
                config["output_guardrails"] = [guardrail]
            before = list(socket.sent)
            with pytest.raises(CheckedAudioRejected, match="output guardrails"):
                if input_kind == "audio":
                    await session.send_audio(b"\0\0", commit=True)
                elif input_kind == "message":
                    await session.send_message("Protected input")
                else:
                    await model.send_event(
                        RealtimeModelSendRawMessage(message={"type": "response.create"})
                    )
            assert session.model is model
            assert socket.sent == before
            assert not socket.closed.is_set()
        check.assert_not_awaited()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("source", ["agent", "run_config"])
def test_checked_audio_rechecks_guardrails_after_pending_approval(monkeypatch, source):
    async def run():
        checking = asyncio.Event()
        release = asyncio.Event()

        async def check(_audio, _transcript):
            checking.set()
            await release.wait()
            return True

        agent = RealtimeAgent(name="Speaker")
        config = {"tracing_disabled": True}
        guardrail = OutputGuardrail(guardrail_function=AsyncMock(), name="reject")
        socket, model, listener, _, context = setup(
            monkeypatch, check, agent=agent, config=config, limit=200_000
        )
        async with context as session:
            try:
                await request(socket, model)
                await response(socket)
                await checking.wait()
                if source == "agent":
                    agent.output_guardrails.append(guardrail)
                else:
                    config["output_guardrails"] = [guardrail]
                release.set()
                await socket.closed.wait()
                assert not any(
                    event.type in {"audio", "transcript_delta", "item_updated"}
                    for event in listener.events
                )
                assert session._history == []
                assert isinstance(listener.events[-1].exception, CheckedAudioRejected)
            finally:
                release.set()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("phase", ["requested", "checking"])
@pytest.mark.parametrize("action", ["repeat", "reenter", "close"])
def test_checked_interrupt_stops_accepted_playback_before_rejecting_pending_response(
    monkeypatch, phase, action
):
    async def run():
        checking = asyncio.Event()
        release = asyncio.Event()

        async def check(_audio, transcript):
            if transcript == "Second approved":
                checking.set()
                await release.wait()
            return True

        socket, model, listener, tracker, context = setup(monkeypatch, check, limit=200_000)
        async with context as session:
            try:
                await request(socket, model)
                await response(socket)
                await listener.ended.wait()
                events = session.__aiter__()
                async for event in events:
                    if event.type == "audio":
                        assert event.item_id == "audio_first"
                        break
                else:
                    pytest.fail("Accepted audio was not delivered")
                tracker.on_play_ms("audio_first", 0, 500)

                class OnStop(RealtimeModelListener):
                    async def on_event(self, event):
                        if event.type == "audio_interrupted":
                            if action == "reenter":
                                await session.interrupt()
                            elif action == "close":
                                await session.close()

                model.add_listener(OnStop())
                await request(socket, model)
                if phase == "checking":
                    await response(socket, response_id="second", transcript="Second approved")
                    await checking.wait()
                await session.interrupt()
                await socket.closed.wait()
                await session.interrupt()
                stops = [event for event in listener.events if event.type == "audio_interrupted"]
                assert [(event.item_id, event.content_index) for event in stops] == [
                    ("audio_first", 0)
                ]
                assert tracker.get_state()["current_item_id"] is None
                kinds = [event.type for event in listener.events]
                assert kinds.index("audio_interrupted") < kinds.index("exception")
                assert kinds.count("exception") == 1
                assert "Second approved" not in repr(listener.events)
                assert "Second approved" not in repr(session._history)
                received = []
                try:
                    async for event in events:
                        if event.type == "audio_interrupted":
                            received.append((event.item_id, event.content_index))
                except CheckedAudioRejected as exc:
                    assert str(exc) == "Checked audio was not accepted"
                    assert action != "close"
                else:
                    assert action == "close"
                assert received == [("audio_first", 0)]
            finally:
                release.set()
        before = list(listener.events)
        await session.interrupt()
        assert listener.events == before

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("failure", ["cancel", "listener_error", "provider_error"])
def test_checked_release_failure_stops_playback_before_rejection(monkeypatch, failure):
    async def run():
        check = AsyncMock(return_value=True)
        socket, model, _, tracker, context = setup(monkeypatch, check, limit=200_000)
        delivered = asyncio.Event()
        release = asyncio.Event()
        playback = Mock()

        class Playing(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio":
                    tracker.on_play_ms(event.item_id, event.content_index, 500)
                    playback.play(event.data)
                    delivered.set()
                    if failure == "listener_error":
                        raise RuntimeError("PRIVATE PLAYBACK ERROR")
                    await release.wait()
                elif event.type == "audio_interrupted":
                    playback.stop()

        model.add_listener(Playing())
        downstream = Listener()
        model.add_listener(downstream)
        async with context as session:
            try:
                await request(socket, model)
                await response(socket)
                await delivered.wait()
                if failure == "cancel":
                    assert model._checked_task is not None
                    model._checked_task.cancel()
                elif failure == "provider_error":
                    await socket.queue.put(
                        {
                            "type": "error",
                            "event_id": "release_error",
                            "error": {"type": "server_error", "message": "PRIVATE SERVER ERROR"},
                        }
                    )
                await socket.closed.wait()
                playback.play.assert_called_once_with(b"\0" * 96_000)
                playback.stop.assert_called_once_with()
                playback.close.assert_not_called()
                assert [event.type for event in downstream.events] == [
                    "turn_started",
                    "item_deleted",
                    "audio_interrupted",
                    "exception",
                ]
                assert session._history == []
                assert tracker.get_state()["current_item_id"] is None
                received = []
                with pytest.raises(CheckedAudioRejected, match="not accepted") as failure_info:
                    async for event in session:
                        received.append(event.type)
                assert received == ["history_updated", "audio_interrupted"]
                assert failure_info.value.__cause__ is None
                assert failure_info.value.__context__ is None
            finally:
                release.set()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("phase", ["turn_started", "audio"])
def test_checked_release_revalidates_checks_between_callbacks(monkeypatch, phase):
    async def run():
        check = AsyncMock(return_value=True)
        guardrail = OutputGuardrail(guardrail_function=AsyncMock(), name="late check")
        agent = RealtimeAgent(name="Speaker")
        socket, model, _, tracker, context = setup(monkeypatch, check, agent=agent, limit=200_000)

        class ChangeChecks(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == phase:
                    if phase == "audio":
                        tracker.on_play_ms(event.item_id, event.content_index, 500)
                    agent.output_guardrails.append(guardrail)

        model.add_listener(ChangeChecks())
        downstream = Listener()
        model.add_listener(downstream)
        async with context as session:
            await request(socket, model)
            await response(socket)
            await socket.closed.wait()
            check.assert_awaited_once_with(b"\0" * 96_000, "Approved words")
            guardrail.guardrail_function.assert_not_awaited()
            assert not any(
                event.type in {"audio", "transcript_delta", "item_updated", "audio_done"}
                for event in downstream.events
            )
            stops = [
                event.item_id for event in downstream.events if event.type == "audio_interrupted"
            ]
            assert stops == (["audio_first"] if phase == "audio" else [])
            assert isinstance(downstream.events[-1].exception, CheckedAudioRejected)
            assert session._history == []

    asyncio.run(asyncio.wait_for(run(), 10))


def test_checked_audio_app_can_restart_with_tools_off_and_fresh_history(monkeypatch):
    async def run():
        @function_tool
        def effect() -> str:
            """An effect that must never be dispatched in checked mode."""
            pytest.fail("Checked playback dispatched a tool")

        check = AsyncMock(return_value=False)
        agent = RealtimeAgent(name="Speaker", tools=[effect])
        socket, model, _, _, context = setup(monkeypatch, check, agent=agent)
        with pytest.raises(CheckedAudioRejected):
            async with context:
                pytest.fail("Checked session admitted tools")
        model._create_websocket_connection.assert_not_awaited()
        assert socket.sent == []
        check.assert_not_awaited()

        agent = agent.clone(tools=[], handoffs=[])
        socket, rejected_model, listener, _, context = setup(
            monkeypatch, check, agent=agent, limit=200_000
        )
        async with context as session:
            await request(socket, rejected_model)
            await response(socket, transcript="Rejected words")
            await socket.closed.wait()
            assert session._history == []
            assert not any(event.type == "audio" for event in listener.events)
            with pytest.raises(CheckedAudioRejected, match="cannot continue"):
                await rejected_model.send_event(
                    RealtimeModelSendRawMessage(message={"type": "response.create"})
                )

        check.return_value = True
        fresh_socket, fresh_model, listener, _, context = setup(
            monkeypatch, check, agent=agent, limit=200_000
        )
        async with context as session:
            assert session._history == []
            assert fresh_model is not rejected_model
            await request(fresh_socket, fresh_model)
            await response(fresh_socket, response_id="retry", transcript="Allowed retry")
            await listener.ended.wait()
            assert "Allowed retry" in repr(session._history)
            assert "Rejected words" not in repr(session._history)
            assert "Rejected words" not in repr(fresh_socket.sent)
            assert not any(
                event["type"] == "conversation.item.create" for event in fresh_socket.sent
            )
            assert not any(
                event["type"] == "session.update" and event["session"].get("tools")
                for event in fresh_socket.sent
            )
            assert [args.args[1] for args in check.await_args_list] == [
                "Rejected words",
                "Allowed retry",
            ]

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize(
    ("transcript", "final_content"),
    [
        (None, None),
        ("", None),
        (42, None),
        ("Approved words", {"type": "output_audio"}),
        ("Approved words", {"type": "output_audio", "transcript": "Different words"}),
    ],
    ids=["null", "empty", "invalid_type", "missing_final", "mismatch"],
)
def test_checked_audio_rejects_invalid_or_missing_final_transcript(
    monkeypatch, transcript, final_content
):
    async def run():
        check = AsyncMock(return_value=True)
        socket, model, listener, _, context = setup(monkeypatch, check, limit=200_000)
        async with context as session:
            await request(socket, model)
            await response(socket, transcript=transcript, final_content=final_content)
            await socket.closed.wait()
            check.assert_not_awaited()
            assert session._history == []
            assert not any(
                event.type in {"audio", "transcript_delta", "item_updated", "raw_server_event"}
                for event in listener.events
            )
            assert isinstance(listener.events[-1].exception, CheckedAudioRejected)
            with pytest.raises(CheckedAudioRejected, match="cannot continue"):
                await request(socket, model)

    asyncio.run(asyncio.wait_for(run(), 10))


def test_unchecked_audio_keeps_automatic_input_and_partial_streaming(monkeypatch):
    async def run():
        check = AsyncMock(return_value=False)
        socket, model, listener, _, context = setup(monkeypatch, check, checked=False)
        audio_received = asyncio.Event()

        class Signal(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio":
                    audio_received.set()

        model.add_listener(Signal())
        async with context as session:
            await session.send_message("Speak")
            await socket.requested.wait()
            assert "conversation" not in (socket.sent[-1].get("response") or {})
            await response(socket, complete=False)
            await audio_received.wait()
            check.assert_not_awaited()
            assert [event.data for event in listener.events if event.type == "audio"] == [
                b"\0" * 96_000
            ]
            assert any(event.type == "raw_server_event" for event in listener.events)
            assert not listener.ended.is_set()
            assert not socket.closed.is_set()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("outcome", ["accept", "drop", "mismatch", "interrupt"])
def test_checked_context_waits_for_acknowledgement_before_next_response(monkeypatch, outcome):
    async def run():
        socket, model, listener, tracker, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        async with context as session:
            await request(socket, model)
            first = socket.sent[-1]
            assert first["type"] == "response.create"
            assert first["response"] == {"conversation": "none"}
            await response(socket)
            await listener.ended.wait()
            tracker.on_play_bytes("audio_first", 0, bytes(96_000))
            assert not [m for m in socket.sent if m["type"] == "conversation.item.create"]
            socket.requested.clear()
            await session.send_audio(bytes(4800), commit=True)
            creates = [m for m in socket.sent if m["type"] == "conversation.item.create"]
            assert len(creates) == 1
            item = creates[0]["item"]
            assert item["role"] == "assistant"
            assert item["content"] == [{"type": "output_text", "text": "Approved words"}]
            assert socket.sent.index(creates[0]) < next(
                i for i, m in enumerate(socket.sent) if m["type"] == "input_audio_buffer.commit"
            )
            await model.send_event(RealtimeModelSendRawMessage(message={"type": "response.create"}))
            await socket.queue.put(
                {"type": "conversation.item.added", "event_id": "added", "item": item}
            )
            await socket.flush()
            assert not socket.requested.is_set()
            if outcome == "drop":
                await socket.queue.put(None)
            elif outcome == "interrupt":
                await session.interrupt()
            else:
                echoed = dict(item, status="completed")
                if outcome == "mismatch":
                    echoed["content"] = [{"type": "output_text", "text": "Unapproved"}]
                await socket.queue.put(
                    {"type": "conversation.item.done", "event_id": "done", "item": echoed}
                )
            if outcome == "accept":
                await socket.requested.wait()
                assert socket.sent[-1]["response"] == {"conversation": "none"}
                assert sum(m["type"] == "conversation.item.create" for m in socket.sent) == 1
                assert len(session._history) == 1
                assert "Approved words" in repr(session._history)
                assert sum(e.type == "item_updated" for e in listener.events) == 1
            else:
                await socket.closed.wait()
                assert not socket.requested.is_set()
                assert "Unapproved" not in repr(session._history)
                assert "Unapproved" not in repr(listener.events)
                assert isinstance(listener.events[-1].exception, CheckedAudioRejected)

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("played", ["all", "partial", "partial_interrupted", "unreported"])
def test_checked_context_uses_only_confirmed_playback(monkeypatch, played):
    async def run():
        socket, model, listener, tracker, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        async with context as session:
            await request(socket, model)
            await response(socket)
            await listener.ended.wait()
            if played != "unreported":
                tracker.on_play_ms("audio_first", 0, 2000 if played == "all" else 500)
            if played == "partial_interrupted":
                await session.interrupt()
                assert not session._history
            socket.requested.clear()
            await model.send_event(RealtimeModelSendRawMessage(message={"type": "response.create"}))
            if played == "all":
                await socket.committing.wait()
                assert not socket.requested.is_set()
                item = socket.sent[-1]["item"]
                await socket.queue.put(
                    {"type": "conversation.item.done", "event_id": "accepted", "item": item}
                )
            await socket.requested.wait()
            assert socket.sent[-1]["response"] == {"conversation": "none"}
            assert str(socket.sent).count("Approved words") == (1 if played == "all" else 0)
            assert "PRIVATE UNCHECKED DRAFT" not in str(socket.sent)

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("phase", ["created", "done", "history"])
def test_checked_audio_refuses_provider_history_before_approval(monkeypatch, phase):
    async def run():
        check = AsyncMock(return_value=True)
        socket, model, listener, _, context = setup(monkeypatch, check, limit=200_000)
        async with context as session:
            await request(socket, model)
            frames = WireSocket()
            await response(frames)
            while not frames.queue.empty():
                event = await frames.queue.get()
                if event["type"] == "response." + phase:
                    event["response"]["conversation_id"] = "in_band"
                await socket.queue.put(event)
                if phase == "history" and event["type"] == "response.created":
                    await socket.queue.put(
                        {
                            "type": "conversation.item.added",
                            "event_id": "early",
                            "item": {
                                "id": "audio_first",
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_audio", "transcript": "Draft"}],
                            },
                        }
                    )
            await socket.closed.wait()
            check.assert_not_awaited()
            assert not session._history
            assert [e.type for e in listener.events] == ["exception"]

    asyncio.run(asyncio.wait_for(run(), 10))


def test_checked_stop_before_first_sample_prevents_reentrant_context_commit(monkeypatch):
    async def run():
        socket, model, listener, tracker, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )

        class Stopping(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio_interrupted":
                    # A buffered player's late completion must not outrun the stop.
                    tracker.on_play_ms(event.item_id, event.content_index, 2000)
                    await session.send_audio(bytes(4800), commit=True)

        model.add_listener(Stopping())
        async with context as session:
            await request(socket, model)
            await response(socket)
            await listener.ended.wait()
            await session.interrupt()
            stops = [
                event.item_id for event in listener.events if event.type == "audio_interrupted"
            ]
            assert stops == ["audio_first"]
            assert not session._history
            assert not [m for m in socket.sent if m["type"] == "conversation.item.create"]
            assert socket.sent[-1]["type"] == "input_audio_buffer.commit"

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("stop", ["scoped", "global", "pending"])
def test_checked_stop_owns_every_queued_clip_before_first_playback_report(monkeypatch, stop):
    async def run():
        socket, model, listener, tracker, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        queued = []
        stopped = []

        class Device(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio":
                    queued.append(event.item_id)
                elif event.type == "audio_interrupted":
                    stopped.append(event.item_id)
                    queued.remove(event.item_id)

        model.add_listener(Device())
        async with context as session:
            for name in ("first", "second", "third"):
                listener.ended.clear()
                await request(socket, model)
                await response(socket, response_id=name, transcript=f"Clip {name}")
                await listener.ended.wait()
            assert queued == ["audio_first", "audio_second", "audio_third"]
            assert tracker.get_state()["current_item_id"] is None
            if stop == "scoped":
                await model.send_event(
                    RealtimeModelSendInterrupt(response_id="first", playback_only=True)
                )
                assert stopped == ["audio_first"]
                assert queued == ["audio_second", "audio_third"]
                assert "Clip first" not in repr(session._history)
                assert "Clip third" in repr(session._history)
                # The most recent surviving clip can still become confirmed context.
                tracker.on_play_ms("audio_third", 0, 2000)
                await session.send_audio(bytes(4800), commit=True)
                creates = [
                    e["item"] for e in socket.sent if e["type"] == "conversation.item.create"
                ]
                assert len(creates) == 1
                assert creates[0]["content"] == [{"type": "output_text", "text": "Clip third"}]
                await socket.queue.put(
                    {"type": "conversation.item.done", "event_id": "saved", "item": creates[0]}
                )
                await request(socket, model)
            else:
                if stop == "pending":
                    await request(socket, model)
                await session.interrupt()
                await session.interrupt()
                assert not queued
                assert stopped == ["audio_first", "audio_second", "audio_third"]
                assert not session._history
                assert not [e for e in socket.sent if e["type"] == "conversation.item.create"]
                assert not [e for e in socket.sent if e["type"] == "conversation.item.truncate"]
                if stop == "pending":
                    await socket.closed.wait()
                    assert isinstance(listener.events[-1].exception, CheckedAudioRejected)

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("multiple_errors", [False, True])
def test_checked_stop_fanout_survives_observers_and_reentrant_interrupt(
    monkeypatch, scoped, multiple_errors
):
    async def run():
        socket, model, listener, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        first_error, second_error = RuntimeError("first observer"), RuntimeError("second observer")
        stopped, queued = [], []

        class Observer(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio_interrupted" and event.item_id == "audio_first":
                    raise first_error

        class Reentrant(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio_interrupted" and event.item_id == "audio_first":
                    await model.send_event(
                        RealtimeModelSendInterrupt(response_id="first", playback_only=True)
                    )
                    if multiple_errors:
                        raise second_error

        class Device(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio":
                    queued.append(event.item_id)
                elif event.type == "audio_interrupted":
                    stopped.append(event.item_id)
                    queued.remove(event.item_id)

        model.add_listener(Observer())
        model.add_listener(Reentrant())
        device = Device()
        model.add_listener(device)
        async with context as session:
            for name in ("first", "second", "third"):
                listener.ended.clear()
                await request(socket, model)
                await response(socket, response_id=name)
                await listener.ended.wait()
            selected = ["audio_first"] if scoped else ["audio_first", "audio_second", "audio_third"]
            with pytest.raises(RuntimeError) as failure:
                await model.send_event(
                    RealtimeModelSendInterrupt(
                        response_id="first" if scoped else None, playback_only=True
                    )
                )
            if multiple_errors:
                assert failure.value.__cause__ is first_error
                assert [error for _, error in failure.value.errors] == [first_error, second_error]
            else:
                assert failure.value is first_error
            assert stopped == selected
            assert queued == (["audio_second", "audio_third"] if scoped else [])
            assert list(model._checked_playback) == queued
            received = []
            async for event in session:
                if event.type == "audio_interrupted":
                    received.append(event.item_id)
                    if len(received) == len(selected):
                        break
            assert received == selected
            await model.send_event(
                RealtimeModelSendInterrupt(
                    response_id="first" if scoped else None, playback_only=True
                )
            )
            assert stopped == selected
            assert device in model._listeners and not socket.closed.is_set()
            if scoped:
                assert "audio_second" in repr(session._history)
                assert "audio_first" not in repr(session._history)
                await session.interrupt()
                assert stopped == ["audio_first", "audio_second", "audio_third"]

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("failure", ["policy", "collection", "cancel_policy"])
def test_checked_later_failure_stops_older_queued_clips_before_rejection(monkeypatch, failure):
    async def run():
        entered = asyncio.Event()

        async def check(_data, transcript):
            if transcript == "Later rejection":
                if failure == "cancel_policy":
                    entered.set()
                    await asyncio.Event().wait()
                return False
            return True

        socket, model, listener, _, context = setup(monkeypatch, check, limit=200_000)
        queued, delivery = [], []

        class Observer(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio_interrupted":
                    raise RuntimeError("stop observer failed")

        class Device(RealtimeModelListener):
            close = Mock()

            async def on_event(self, event):
                if event.type == "audio":
                    queued.append(event.item_id)
                elif event.type == "audio_interrupted":
                    assert not socket.closed.is_set()
                    delivery.append(event.item_id)
                    queued.remove(event.item_id)
                elif event.type == "exception":
                    delivery.append("rejected")

        model.add_listener(Observer())
        device = Device()
        model.add_listener(device)
        async with context as session:
            for name in ("first", "second"):
                listener.ended.clear()
                await request(socket, model)
                await response(socket, response_id=name)
                await listener.ended.wait()
            assert queued == ["audio_first", "audio_second"]
            await request(socket, model)
            await response(
                socket,
                response_id="third",
                transcript="Later rejection",
                complete=failure != "collection",
            )
            if failure == "collection":
                await socket.queue.put(
                    {
                        "type": "error",
                        "event_id": "bad-later",
                        "error": {"type": "server_error", "message": "failure"},
                    }
                )
            elif failure == "cancel_policy":
                await entered.wait()
                assert model._checked_task is not None
                model._checked_task.cancel()
            await socket.closed.wait()
            assert delivery == ["audio_first", "audio_second", "rejected"]
            assert not queued and not model._checked_playback
            received = []
            with pytest.raises(CheckedAudioRejected) as rejection:
                async for event in session:
                    received.append(event.type)
            assert received == ["history_updated", "audio_interrupted", "audio_interrupted"]
            assert rejection.value.__cause__ is None and rejection.value.__context__ is None
            assert not session._history and session not in model._listeners
            device.close.assert_not_called()
            assert device in model._listeners
            await session.interrupt()
            await session.close()
            assert delivery == ["audio_first", "audio_second", "rejected"]

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("cancel", ["caller", "listener"])
@pytest.mark.parametrize("boundary", ["audio_interrupted", "item_deleted"])
def test_checked_stop_cancellation_attempts_every_remaining_consumer(monkeypatch, cancel, boundary):
    async def run():
        socket, model, listener, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        entered = asyncio.Event()
        queued, stopped = [], []

        class Observer(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio_interrupted" and event.item_id == "audio_first":
                    raise RuntimeError("earlier observer error")

        class Cancelling(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == boundary and event.item_id == "audio_first":
                    entered.set()
                    if cancel == "listener":
                        raise asyncio.CancelledError("listener cancellation")
                    await asyncio.Event().wait()

        class Device(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio":
                    queued.append(event.item_id)
                elif event.type == "audio_interrupted":
                    stopped.append(event.item_id)
                    queued.remove(event.item_id)

        model.add_listener(Observer())
        model.add_listener(Cancelling())
        model.add_listener(Device())
        async with context as session:
            for name in ("first", "second", "third"):
                listener.ended.clear()
                await request(socket, model)
                await response(socket, response_id=name)
                await listener.ended.wait()
            task = asyncio.create_task(
                model.send_event(RealtimeModelSendInterrupt(playback_only=True))
            )
            try:
                await entered.wait()
                if cancel == "caller":
                    task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert stopped == ["audio_first", "audio_second", "audio_third"]
                assert not queued and not model._checked_playback and model._checked_context is None
                assert not session._history
                received = []
                async for event in session:
                    if event.type == "audio_interrupted":
                        received.append(event.item_id)
                        if len(received) == 3:
                            break
                assert received == stopped
                await model.send_event(RealtimeModelSendInterrupt(playback_only=True))
                assert stopped == received and not socket.closed.is_set()
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize(
    "action", ["interrupt", "listener_error", "cancel_release", "cancel_consumer"]
)
def test_checked_released_transcript_retracts_before_stop_and_terminal_error(monkeypatch, action):
    async def run():
        socket, model, listener, tracker, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        entered, release = asyncio.Event(), asyncio.Event()
        device = Mock()

        class Playing(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio" and event.item_id == "audio_second":
                    tracker.on_play_ms(event.item_id, event.content_index, 500)
                    device.play(event.data)
                elif event.type == "audio_interrupted":
                    device.stop(event.item_id)

        class UnreliableCleanup(RealtimeModelListener):
            async def on_event(self, event):
                if event.type in {"item_deleted", "exception"}:
                    raise RuntimeError("PRIVATE cleanup observer failure")

        model.add_listener(Playing())
        if action in {"listener_error", "cancel_consumer"}:
            # Cleanup must reach the public session even past a failing observer.
            model.add_listener(UnreliableCleanup())
        async with context as session:
            await request(socket, model)
            await response(socket, transcript="Heard first")
            await listener.ended.wait()
            tracker.on_play_bytes("audio_first", 0, bytes(96_000))
            await session.send_audio(bytes(4800), commit=True)
            saved = [m["item"] for m in socket.sent if m["type"] == "conversation.item.create"]
            assert len(saved) == 1
            await socket.queue.put(
                {"type": "conversation.item.done", "event_id": "heard", "item": saved[0]}
            )
            await socket.flush()

            class TranscriptSink(RealtimeModelListener):
                async def on_event(self, event):
                    if event.type == "item_updated" and event.item.item_id == "audio_second":
                        entered.set()
                        await release.wait()
                        if action in {"listener_error", "cancel_consumer"}:
                            raise RuntimeError("PRIVATE transcript sink failure")

            model.add_listener(TranscriptSink())
            events = session.__aiter__()
            try:
                listener.ended.clear()
                await request(socket, model)
                await response(socket, response_id="second", transcript="Unheard remainder")
                await entered.wait()
                history = []
                async for event in events:
                    if event.type == "history_updated":
                        history = event.history
                    if "Unheard remainder" in repr(history):
                        break
                assert "Heard first" in repr(history)
                if action == "cancel_consumer":
                    waiting = asyncio.Event()

                    async def consume():
                        waiting.set()
                        return await anext(events)

                    consumer = asyncio.create_task(consume())
                    await waiting.wait()
                    consumer.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await consumer
                    events = session.__aiter__()
                if action == "interrupt":
                    await session.interrupt()
                elif action == "cancel_release":
                    assert model._checked_task is not None
                    model._checked_task.cancel()
                release.set()
                if action == "interrupt":
                    await listener.ended.wait()
                else:
                    await socket.closed.wait()
                if action == "cancel_consumer":
                    snapshot = await anext(events)
                    assert snapshot.type == "history_updated"
                    assert [item.item_id for item in snapshot.history] == ["audio_first"]
                    # Abandon delivery after taking the cleanup snapshot. A new
                    # consumer must still see current history before the stop.
                    await events.aclose()
                    events = session.__aiter__()
                received = []
                try:
                    async for event in events:
                        received.append(event.type)
                        assert event.type != "audio"
                        if event.type == "history_updated":
                            history = event.history
                        elif event.type == "audio_interrupted":
                            assert "Unheard remainder" not in repr(history)
                        elif event.type == "agent_end":
                            break
                except CheckedAudioRejected as exc:
                    assert action != "interrupt"
                    assert str(exc) == "Checked audio was not accepted"
                    assert exc.__cause__ is None and exc.__context__ is None
                else:
                    assert action == "interrupt"
                assert received.index("history_updated") < received.index("audio_interrupted")
                assert [item.item_id for item in history] == ["audio_first"]
                assert [item.item_id for item in session._history] == ["audio_first"]
                assert repr(history).count("Heard first") == 1
                device.stop.assert_called_once_with("audio_second")
                device.close.assert_not_called()
                if action == "interrupt":
                    await session.send_audio(bytes(4800), commit=True)
                else:
                    with pytest.raises(CheckedAudioRejected):
                        await session.send_audio(bytes(4800), commit=True)
                assert [
                    m["item"] for m in socket.sent if m["type"] == "conversation.item.create"
                ] == saved
                if action != "interrupt":
                    again = session.__aiter__()
                    snapshot = await anext(again)
                    assert snapshot.type == "history_updated"
                    assert [item.item_id for item in snapshot.history] == ["audio_first"]
                    with pytest.raises(CheckedAudioRejected):
                        await anext(again)
                await session.interrupt()
                device.stop.assert_called_once_with("audio_second")
            finally:
                release.set()
                await events.aclose()

    asyncio.run(asyncio.wait_for(run(), 10))


def test_checked_delayed_transcript_callback_cannot_restore_interrupted_output(monkeypatch):
    async def run():
        socket, model, listener, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        entered, release = asyncio.Event(), asyncio.Event()

        class Delayed(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "item_updated":
                    entered.set()
                    await release.wait()

        model.add_listener(Delayed())
        downstream = Listener()
        model.add_listener(downstream)
        async with context as session:
            try:
                await request(socket, model)
                await response(socket)
                await entered.wait()
                await session.interrupt()
                release.set()
                await listener.ended.wait()
                assert not session._history
                assert not any(e.type in {"item_updated", "audio_done"} for e in downstream.events)
                assert [e.item_id for e in downstream.events if e.type == "audio_interrupted"] == [
                    "audio_first"
                ]
                await session.send_audio(bytes(4800), commit=True)
                assert not [m for m in socket.sent if m["type"] == "conversation.item.create"]
            finally:
                release.set()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("action", ["repeat", "close"])
def test_checked_all_local_history_is_retracted_before_stop_callbacks(monkeypatch, action):
    async def run():
        socket, model, listener, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        device = Mock()
        stopped = []

        class Stop(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio_interrupted":
                    assert session._history == []
                    stopped.append(event.item_id)
                    device.stop(event.item_id)
                    if len(stopped) == 1:
                        if action == "repeat":
                            await session.interrupt()
                        else:
                            await session.close()

        model.add_listener(Stop())
        async with context as session:
            for name in ("first", "second", "third"):
                listener.ended.clear()
                await request(socket, model)
                await response(socket, response_id=name)
                await listener.ended.wait()
            await session.interrupt()
            assert stopped == ["audio_first", "audio_second", "audio_third"]
            assert not session._history
            assert not [m for m in socket.sent if m["type"] == "conversation.item.create"]
            device.close.assert_not_called()

    asyncio.run(asyncio.wait_for(run(), 10))


# Pending deliveries after nonterminal checked interruption.
async def _delayed_checked_deliveries(session):
    from openai_agents.realtime.model_events import (
        RealtimeModelInputAudioTranscriptionCompletedEvent,
    )

    # A user input at the tail makes the otherwise open iterator bounded and
    # checks that invalidating assistant output preserves user transcripts.
    await session.on_event(
        RealtimeModelInputAudioTranscriptionCompletedEvent(
            item_id="delayed_user", transcript="Retained user words"
        )
    )
    events = []
    async for event in session:
        events.append(event)
        if event.type == "history_added" and event.item.item_id == "delayed_user":
            break
    return events


@pytest.mark.parametrize("checked", [True, False])
def test_checked_delayed_iterator_invalidates_finished_clip_before_first_audio(
    monkeypatch, checked
):
    async def run():
        socket, model, listener, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000, checked=checked
        )
        async with context as session:
            await request(socket, model)
            await response(socket, transcript="Unheard delayed words")
            await listener.ended.wait()
            await session.interrupt()
            events = await _delayed_checked_deliveries(session)
            assert any(event.type == "audio" for event in events) is not checked
            assert ("Unheard delayed words" in repr(events)) is not checked
            if checked:
                assert not any(event.type == "audio_end" for event in events)
                assert [event.item_id for event in events if event.type == "audio_interrupted"] == [
                    "audio_first"
                ]
                assert [item.item_id for item in session._history] == ["delayed_user"]
            assert session._stored_exception is None
            assert not socket.closed.is_set()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("surface", ["raw_server_event", "other", "typed_raw"])
def test_checked_delayed_iterator_scopes_all_listener_surfaces(monkeypatch, scoped, surface):
    from openai.types.realtime import ResponseDoneEvent

    from openai_agents.realtime.model_events import (
        RealtimeModelOtherEvent,
        RealtimeModelRawServerEvent,
    )

    async def raw_done(session, name, transcript):
        payload = {
            "type": "response.done",
            "event_id": "delayed_" + name,
            "response": {
                "id": name,
                "object": "realtime.response",
                "status": "completed",
                "output": [
                    {
                        "id": "audio_" + name,
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_audio", "transcript": transcript}],
                    }
                ],
            },
        }
        # The checked websocket suppresses raw wire payloads. Other supported
        # listener producers can still call the session with these event shapes.
        if surface == "other":
            await session.on_event(RealtimeModelOtherEvent(data=payload))
        else:
            data = ResponseDoneEvent.model_validate(payload) if surface == "typed_raw" else payload
            await session.on_event(RealtimeModelRawServerEvent(data=data))

    async def run():
        socket, model, listener, tracker, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        entered, release = asyncio.Event(), asyncio.Event()
        async with context as session:
            await request(socket, model)
            await response(socket, transcript="Confirmed first words")
            await listener.ended.wait()
            await raw_done(session, "first", "Confirmed first words")
            tracker.on_play_ms("audio_first", 0, 2000)
            await session.send_audio(bytes(4800), commit=True)
            saved = [
                item["item"] for item in socket.sent if item["type"] == "conversation.item.create"
            ]
            await socket.queue.put(
                {"type": "conversation.item.done", "event_id": "heard", "item": saved[0]}
            )
            await socket.flush()
            listener.ended.clear()
            await request(socket, model)
            await response(socket, response_id="second", transcript="Interrupted second words")
            await listener.ended.wait()
            await raw_done(session, "second", "Interrupted second words")

            class ReleasingThird(RealtimeModelListener):
                async def on_event(self, event):
                    if event.type == "item_updated" and event.item.item_id == "audio_third":
                        entered.set()
                        await release.wait()

            model.add_listener(ReleasingThird())
            listener.ended.clear()
            await request(socket, model)
            await response(socket, response_id="third", transcript="Third queued words")
            await entered.wait()
            await raw_done(session, "third", "Third queued words")
            try:
                if scoped:
                    await model.send_event(
                        RealtimeModelSendInterrupt(response_id="second", playback_only=True)
                    )
                else:
                    await session.interrupt()
            finally:
                release.set()
            await listener.ended.wait()
            events = await _delayed_checked_deliveries(session)
            stopped = {event.item_id for event in events if event.type == "audio_interrupted"}
            assert stopped == ({"audio_second"} if scoped else {"audio_second", "audio_third"})
            audio = {event.item_id for event in events if event.type == "audio"}
            assert audio == ({"audio_first", "audio_third"} if scoped else {"audio_first"})
            assert "Interrupted second words" not in repr(events)
            assert ("Third queued words" in repr(events)) is scoped
            assert "Confirmed first words" in repr(events)
            assert "Retained user words" in repr(events)
            raw_outputs = []
            for event in events:
                if event.type == "raw_model_event" and event.data.type in {
                    "raw_server_event",
                    "other",
                }:
                    payload = event.data.data
                    if hasattr(payload, "model_dump"):
                        payload = payload.model_dump()
                    raw_outputs.extend(item["id"] for item in payload["response"]["output"])
            assert set(raw_outputs) == audio
            assert any(
                event.type == "raw_model_event"
                and event.data.type == "input_audio_transcription_completed"
                and event.data.transcript == "Retained user words"
                for event in events
            )
            histories = [event.history for event in events if event.type == "history_updated"]
            assert histories
            retained = {"audio_first", "delayed_user"} | ({"audio_third"} if scoped else set())
            assert all({item.item_id for item in history} == retained for history in histories)
            assert {item.item_id for item in session._history} == retained
            assert session._stored_exception is None

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("boundary", ["audio", "history_updated", "raw_model_event"])
def test_checked_delayed_iterator_rechecks_dequeued_delivery(monkeypatch, boundary):
    async def run():
        socket, model, listener, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        async with context as session:
            await request(socket, model)
            await response(socket, transcript="Dequeued unheard words")
            await listener.ended.wait()
            dequeued, release = asyncio.Event(), asyncio.Event()
            original_get = session._event_queue.get
            held = False
            interrupted = False
            received = []

            async def get():
                nonlocal held
                event = await original_get()
                targeted = event.type == boundary
                if targeted and boundary == "raw_model_event":
                    targeted = event.data.type == "transcript_delta"
                elif targeted and boundary == "history_updated":
                    targeted = any(item.item_id == "audio_first" for item in event.history)
                if not held and targeted:
                    held = True
                    dequeued.set()
                    await release.wait()
                return event

            monkeypatch.setattr(session._event_queue, "get", get)

            async def consume():
                async for event in session:
                    if interrupted:
                        received.append(event)
                    if event.type == "audio_interrupted":
                        return

            consumer = asyncio.create_task(consume())
            await dequeued.wait()
            await session.interrupt()
            interrupted = True
            release.set()
            await consumer
            assert not any(event.type in {"audio", "audio_end"} for event in received)
            assert "Dequeued unheard words" not in repr(received)
            assert any(event.type == "audio_interrupted" for event in received)

    asyncio.run(asyncio.wait_for(run(), 10))


# Public rejection traceback boundaries after interrupted queued playback.
@pytest.mark.parametrize("boundary", ["audio", "raw_audio", "delayed"])
@pytest.mark.parametrize("caller_exception", [False, True])
def test_checked_rejection_clears_iterator_frame_payloads(monkeypatch, boundary, caller_exception):
    def assert_public_rejection(error):
        assert error.args == ("Checked audio was not accepted",)
        assert error.__cause__ is None
        assert error.__context__ is None
        frames = []
        traceback = error.__traceback__
        while traceback is not None:
            frame = traceback.tb_frame
            if frame.f_code.co_name == "__aiter__" and frame.f_globals.get("__name__") == (
                "openai_agents.realtime.session"
            ):
                frames.append(frame)
            traceback = traceback.tb_next
        assert len(frames) == 1
        # These are the SDK's payload-bearing locals, not caller-owned frames.
        for name in ("self", "event", "delivery", "queued_event"):
            assert frames[0].f_locals.get(name) is None, name
        assert frames[0].f_locals["stored_exception"] is error
        return frames[0]

    async def run():
        socket, model, listener, tracker, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        async with context as session:
            await request(socket, model)
            await response(socket, data=b"synthetic-unplayed-pcm\0" * 2000)
            await listener.ended.wait()
            events = session.__aiter__()
            if boundary != "delayed":
                async for event in events:
                    if boundary == "audio" and event.type == "audio":
                        break
                    if (
                        boundary == "raw_audio"
                        and event.type == "raw_model_event"
                        and event.data.type == "audio"
                    ):
                        break
                else:
                    pytest.fail("Accepted audio was not delivered")
            assert tracker.get_state()["current_item_id"] is None
            await request(socket, model)
            await session.interrupt()
            await socket.closed.wait()

            async def reject(iterator, *, expect_stop):
                stops = []
                try:
                    async for event in iterator:
                        assert event.type not in {"audio", "audio_end"}
                        if event.type == "audio_interrupted":
                            stops.append(event.item_id)
                except CheckedAudioRejected as error:
                    assert error is session._stored_exception
                    frame = assert_public_rejection(error)
                    assert stops == (["audio_first"] if expect_stop else [])
                    return error, frame
                pytest.fail("Checked rejection was not raised")

            async def consume():
                first, first_frame = await reject(events, expect_stop=True)
                # Reusing the stored rejection must detach its earlier traceback,
                # which now also includes caller-owned frames.
                second, second_frame = await reject(session.__aiter__(), expect_stop=False)
                assert second is first
                assert second_frame is not first_frame
                assert session._closed
                assert session._history == []

            if caller_exception:
                try:
                    raise RuntimeError(b"synthetic caller media")
                except RuntimeError:
                    await consume()
            else:
                await consume()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("redacted", [False, True])
def test_iterator_rejection_privacy_preserves_ordinary_errors(monkeypatch, redacted):
    from openai_agents.classic.exceptions import (
        ModelBehaviorError,
        _mark_error_data_redacted,
    )
    from openai_agents.realtime.model_events import RealtimeModelExceptionEvent

    async def run():
        socket, model, listener, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), checked=False
        )
        error = ModelBehaviorError("Ordinary model failure")
        if redacted:
            _mark_error_data_redacted(error)
        async with context as session:
            await request(socket, model)
            await response(socket, data=b"ordinary-synthetic-pcm\0" * 1000)
            await listener.ended.wait()
            events = session.__aiter__()
            async for event in events:
                if event.type == "audio":
                    break
            await session.on_event(RealtimeModelExceptionEvent(exception=error))
            with pytest.raises(ModelBehaviorError) as caught:
                await anext(events)
            assert caught.value is error
            assert str(error) == "Ordinary model failure"
            traceback = error.__traceback__
            while traceback is not None:
                frame = traceback.tb_frame
                if frame.f_code.co_name == "__aiter__":
                    if redacted:
                        assert all(
                            frame.f_locals.get(name) is None
                            for name in ("self", "event", "delivery", "queued_event")
                        )
                    else:
                        assert frame.f_locals["self"] is session
                traceback = traceback.tb_next
            assert session._closed
            assert socket.closed.is_set()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("reader_state", ["suspended", "waiting", "cancelled_peers"])
def test_checked_close_keeps_active_readers_until_all_stops(monkeypatch, reader_state):
    async def run():
        socket, model, listener, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), limit=200_000
        )
        ready, resume = asyncio.Event(), asyncio.Event()
        stopping, release = asyncio.Event(), asyncio.Event()
        first_stop = asyncio.Event()
        queued, stopped = set(), []
        device = Mock()

        class Observer(RealtimeModelListener):
            async def on_event(self, event):
                if event.type == "audio_interrupted" and event.item_id == "audio_first":
                    stopping.set()
                    await release.wait()

        async with context as session:
            # Delay a later observer after Session has queued the first stop.
            model.add_listener(Observer())

            async def consume(started=None):
                if started is not None:
                    started.set()
                ended = 0
                async for event in session:
                    if event.type == "audio":
                        queued.add(event.item_id)
                        if event.item_id == "audio_third" and reader_state == "suspended":
                            ready.set()
                            await resume.wait()
                    elif event.type == "agent_end":
                        ended += 1
                        if ended == 3:
                            ready.set()
                    elif event.type == "audio_interrupted":
                        stopped.append(event.item_id)
                        queued.discard(event.item_id)
                        device.stop(event.item_id)
                        if event.item_id == "audio_first":
                            first_stop.set()

            consumer = asyncio.create_task(consume())
            closing = None
            peers = []
            try:
                for name in ("first", "second", "third"):
                    listener.ended.clear()
                    await request(socket, model)
                    await response(socket, response_id=name)
                    await listener.ended.wait()
                await ready.wait()
                assert queued == {"audio_first", "audio_second", "audio_third"}
                closing = asyncio.create_task(session.close())
                await stopping.wait()
                await session.interrupt()
                resume.set()
                await first_stop.wait()
                ended_early = consumer.done()
                if reader_state == "cancelled_peers":
                    started = [asyncio.Event() for _ in range(3)]
                    peers = [asyncio.create_task(consume(event)) for event in started]
                    await asyncio.gather(*(event.wait() for event in started))
                    assert not any(peer.done() for peer in peers)
                    peers[0].cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await peers[0]
                    closing.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await closing
                release.set()
                await session.close()
                await asyncio.gather(consumer, *peers[1:])
                assert not ended_early
                assert stopped == ["audio_first", "audio_second", "audio_third"]
                assert not queued
                assert socket.closed.is_set()
                device.close.assert_not_called()
            finally:
                resume.set()
                release.set()
                if closing is not None:
                    await asyncio.gather(closing, return_exceptions=True)
                for task in [consumer, *peers]:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(consumer, *peers, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 10))


def test_unchecked_close_finishes_reader_before_transport_teardown(monkeypatch):
    async def run():
        socket, model, _, _, context = setup(
            monkeypatch, AsyncMock(return_value=True), checked=False
        )
        closing_started, release = asyncio.Event(), asyncio.Event()
        reader_started = asyncio.Event()
        original_close = model.close

        async def delayed_close():
            closing_started.set()
            await release.wait()
            await original_close()

        monkeypatch.setattr(model, "close", delayed_close)
        async with context as session:

            async def consume():
                reader_started.set()
                async for _ in session:
                    pass

            consumer = asyncio.create_task(consume())
            closing = None
            try:
                await reader_started.wait()
                closing = asyncio.create_task(session.close())
                await closing_started.wait()
                await consumer
                assert session not in model._listeners
                assert not closing.done()
                assert not socket.closed.is_set()
                release.set()
                await closing
                assert socket.closed.is_set()
            finally:
                release.set()
                if closing is not None:
                    await asyncio.gather(closing, return_exceptions=True)
                if not consumer.done():
                    consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 10))
