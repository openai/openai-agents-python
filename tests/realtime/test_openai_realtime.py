import asyncio
import base64
import json
import logging
import time
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import anyio
import pytest
import websockets
from openai.types.realtime.realtime_session_create_request import RealtimeSessionCreateRequest
from pydantic import TypeAdapter

from agents import Agent, WebSearchTool, function_tool
from agents.decorators import tool
from agents.exceptions import UserError
from agents.guardrail import GuardrailFunctionOutput, OutputGuardrail
from agents.handoffs import handoff
from agents.realtime import (
    RealtimeAgent,
    RealtimeRunner,
    RealtimeSession,
    RealtimeSessionModelSettings,
)
from agents.realtime.items import AssistantAudio, AssistantMessageItem
from agents.realtime.model import RealtimeModelConfig, RealtimePlaybackTracker
from agents.realtime.model_events import (
    RealtimeModelAudioEvent,
    RealtimeModelAudioInterruptedEvent,
    RealtimeModelConnectionStatusEvent,
    RealtimeModelErrorEvent,
    RealtimeModelExceptionEvent,
    RealtimeModelItemUpdatedEvent,
    RealtimeModelOutputTextDeltaEvent,
    RealtimeModelRawServerEvent,
    RealtimeModelToolCallEvent,
    RealtimeModelUsageEvent,
)
from agents.realtime.model_inputs import (
    RealtimeModelSendAudio,
    RealtimeModelSendInterrupt,
    RealtimeModelSendRawMessage,
    RealtimeModelSendSessionUpdate,
    RealtimeModelSendToolOutput,
    RealtimeModelSendUserInput,
)
from agents.realtime.openai_realtime import (
    OpenAIRealtimeWebSocketModel,
    TransportConfig,
    _RealtimeInterruptError,
)


async def _collect_session_events(session: RealtimeSession) -> list[Any]:
    return [event async for event in session]


class TestOpenAIRealtimeWebSocketModel:
    """Test suite for OpenAIRealtimeWebSocketModel connection and event handling."""

    @pytest.fixture
    def model(self):
        """Create a fresh model instance for each test."""
        return OpenAIRealtimeWebSocketModel()

    @pytest.fixture
    def mock_websocket(self):
        """Create a mock websocket connection."""
        mock_ws = AsyncMock()
        mock_ws.send = AsyncMock()
        mock_ws.close = AsyncMock()
        return mock_ws


class TestConnectionLifecycle(TestOpenAIRealtimeWebSocketModel):
    """Test connection establishment, configuration, and error handling."""

    @pytest.mark.asyncio
    async def test_connect_missing_api_key_raises_error(self, model):
        """Test that missing API key raises UserError."""
        config: dict[str, Any] = {"initial_model_settings": {}}

        with patch.dict("os.environ", {}, clear=True):
            with pytest.raises(UserError, match="API key is required"):
                await model.connect(config)

    @pytest.mark.asyncio
    async def test_connect_with_call_id_and_model_raises_error(self, model):
        """Test that specifying both call_id and model raises UserError."""
        config = {
            "api_key": "test-api-key-123",
            "call_id": "call-123",
            "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
        }

        with pytest.raises(UserError, match="Cannot specify both `call_id` and `model_name`"):
            await model.connect(config)

    @pytest.mark.asyncio
    async def test_connect_with_string_api_key(self, model, mock_websocket):
        """Test successful connection with string API key."""
        config = {
            "api_key": "test-api-key-123",
            "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
        }

        async def async_websocket(*args, **kwargs):
            return mock_websocket

        with patch("websockets.connect", side_effect=async_websocket) as mock_connect:
            with patch("asyncio.create_task") as mock_create_task:
                # Mock create_task to return a mock task and properly handle the coroutine
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    # Properly close the coroutine to avoid RuntimeWarning
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func

                await model.connect(config)

                # Verify WebSocket connection called with correct parameters
                mock_connect.assert_called_once()
                call_args = mock_connect.call_args
                assert (
                    call_args[0][0]
                    == "wss://api.openai.com/v1/realtime?model=gpt-4o-realtime-preview"
                )
                assert (
                    call_args[1]["additional_headers"]["Authorization"] == "Bearer test-api-key-123"
                )
                assert call_args[1]["additional_headers"].get("OpenAI-Beta") is None

                # Verify task was created for message listening
                mock_create_task.assert_called_once()

                # Verify internal state
                assert model._websocket == mock_websocket
        assert model._websocket_task is not None
        assert model.model == "gpt-4o-realtime-preview"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("runner_model", [None, "runner-default"], ids=["transport", "runner"])
    async def test_model_override_is_scoped_to_one_run(self, model, runner_model):
        model.model = "transport-default"
        runner = RealtimeRunner(
            RealtimeAgent(name="test"),
            model=model,
            config={"model_settings": {"model_name": runner_model}} if runner_model else None,
        )
        # ScriptedRealtimeModel cannot expose the WebSocket URL or serialized session settings.
        sockets = [AsyncMock(), AsyncMock()]
        with patch("websockets.connect", new=AsyncMock(side_effect=sockets)) as connect:
            async with await runner.run(
                model_config={
                    "api_key": "test-key",
                    "initial_model_settings": {"model_name": "override"},
                }
            ):
                assert model.model == "override"
            async with await runner.run(model_config={"api_key": "test-key"}):
                pass

        for call, socket, expected in zip(
            connect.await_args_list,
            sockets,
            ["override", runner_model or "transport-default"],
            strict=True,
        ):
            assert call.args[0] == f"wss://api.openai.com/v1/realtime?model={expected}"
            update = json.loads(socket.send.await_args_list[0].args[0])
            assert update["type"] == "session.update"
            assert update["session"]["model"] == expected
        assert model.model == "transport-default"

    @pytest.mark.asyncio
    async def test_connect_defaults_to_gpt_realtime_2_1(self, model, mock_websocket):
        """Test that connect() uses gpt-realtime-2.1 when no model is provided."""
        config = {
            "api_key": "test-api-key-123",
            "initial_model_settings": {},
        }

        async def async_websocket(*args, **kwargs):
            return mock_websocket

        with patch("websockets.connect", side_effect=async_websocket) as mock_connect:
            with patch("asyncio.create_task") as mock_create_task:
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func

                await model.connect(config)

                mock_connect.assert_called_once()
                call_args = mock_connect.call_args
                assert call_args[0][0] == "wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1"
                assert model.model == "gpt-realtime-2.1"

        assert model._websocket_task is not None

    @pytest.mark.asyncio
    async def test_session_update_includes_noise_reduction(self, model, mock_websocket):
        """Session.update should pass through input_audio_noise_reduction config."""
        config = {
            "api_key": "test-api-key-123",
            "initial_model_settings": {
                "model_name": "gpt-4o-realtime-preview",
                "input_audio_noise_reduction": {"type": "near_field"},
            },
        }

        sent_messages: list[dict[str, Any]] = []

        async def async_websocket(*args, **kwargs):
            async def send(payload: str):
                sent_messages.append(json.loads(payload))
                return None

            mock_websocket.send.side_effect = send
            return mock_websocket

        with patch("websockets.connect", side_effect=async_websocket):
            with patch("asyncio.create_task") as mock_create_task:
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func
                await model.connect(config)

        # Find the session.update events
        session_updates = [m for m in sent_messages if m.get("type") == "session.update"]
        assert len(session_updates) >= 1
        # Verify the last session.update contains the noise_reduction field
        session = session_updates[-1]["session"]
        assert session.get("audio", {}).get("input", {}).get("noise_reduction") == {
            "type": "near_field"
        }

    @pytest.mark.asyncio
    async def test_session_update_omits_noise_reduction_when_not_provided(
        self, model, mock_websocket
    ):
        """Session.update should omit input_audio_noise_reduction when not provided."""
        config = {
            "api_key": "test-api-key-123",
            "initial_model_settings": {
                "model_name": "gpt-4o-realtime-preview",
            },
        }

        sent_messages: list[dict[str, Any]] = []

        async def async_websocket(*args, **kwargs):
            async def send(payload: str):
                sent_messages.append(json.loads(payload))
                return None

            mock_websocket.send.side_effect = send
            return mock_websocket

        with patch("websockets.connect", side_effect=async_websocket):
            with patch("asyncio.create_task") as mock_create_task:
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func
                await model.connect(config)

        # Find the session.update events
        session_updates = [m for m in sent_messages if m.get("type") == "session.update"]
        assert len(session_updates) >= 1
        # Verify the last session.update omits the noise_reduction field
        session = session_updates[-1]["session"]
        assert "audio" in session and "input" in session["audio"]
        assert "noise_reduction" not in session["audio"]["input"]

    @pytest.mark.asyncio
    async def test_connect_with_custom_headers_overrides_defaults(self, model, mock_websocket):
        """If custom headers are provided, use them verbatim without adding defaults."""
        # Even when custom headers are provided, the implementation still requires api_key.
        config = {
            "api_key": "unused-because-headers-override",
            "headers": {"api-key": "azure-key", "x-custom": "1"},
            "url": "wss://custom.example.com/realtime?model=custom",
            # Use a valid realtime model name for session.update to validate.
            "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
        }

        async def async_websocket(*args, **kwargs):
            return mock_websocket

        with patch("websockets.connect", side_effect=async_websocket) as mock_connect:
            with patch("asyncio.create_task") as mock_create_task:
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func

                await model.connect(config)

                # Verify WebSocket connection used the provided URL
                called_url = mock_connect.call_args[0][0]
                assert called_url == "wss://custom.example.com/realtime?model=custom"

                # Verify headers are exactly as provided and no defaults were injected
                headers = mock_connect.call_args.kwargs["additional_headers"]
                assert headers == {"api-key": "azure-key", "x-custom": "1"}
                assert "Authorization" not in headers
                assert "OpenAI-Beta" not in headers

    @pytest.mark.asyncio
    async def test_connect_with_callable_api_key(self, model, mock_websocket):
        """Test connection with callable API key provider."""

        def get_api_key():
            return "callable-api-key"

        config = {"api_key": get_api_key}

        async def async_websocket(*args, **kwargs):
            return mock_websocket

        with patch("websockets.connect", side_effect=async_websocket):
            with patch("asyncio.create_task") as mock_create_task:
                # Mock create_task to return a mock task and properly handle the coroutine
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    # Properly close the coroutine to avoid RuntimeWarning
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func

                await model.connect(config)
                # Should succeed with callable API key
                assert model._websocket == mock_websocket

    @pytest.mark.asyncio
    async def test_connect_with_async_callable_api_key(self, model, mock_websocket):
        """Test connection with async callable API key provider."""

        async def get_api_key():
            return "async-api-key"

        config = {"api_key": get_api_key}

        async def async_websocket(*args, **kwargs):
            return mock_websocket

        with patch("websockets.connect", side_effect=async_websocket):
            with patch("asyncio.create_task") as mock_create_task:
                # Mock create_task to return a mock task and properly handle the coroutine
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    # Properly close the coroutine to avoid RuntimeWarning
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func

                await model.connect(config)
                assert model._websocket == mock_websocket

    @pytest.mark.asyncio
    async def test_connect_websocket_failure_propagates(self, model):
        """Test that WebSocket connection failures are properly propagated."""
        default_model = model.model
        config: RealtimeModelConfig = {
            "api_key": "test-key",
            "initial_model_settings": {"model_name": "failed-model"},
        }

        with patch(
            "websockets.connect", side_effect=websockets.exceptions.ConnectionClosed(None, None)
        ):
            with pytest.raises(websockets.exceptions.ConnectionClosed):
                await model.connect(config)

        assert model.model == default_model
        assert model._websocket is None
        assert model._websocket_task is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel", [False, True])
    async def test_reader_waits_for_agent_update_write(self, model, mock_websocket, cancel):
        # Only the native reader can consume a frame while the writer is draining.
        written, release = asyncio.Event(), asyncio.Event()
        calls = []

        @tool(name_override="shared")
        def original() -> str:
            calls.append("original")
            return "old"

        @tool(name_override="shared", needs_approval=True)
        def replacement() -> str:
            calls.append("replacement")
            return "new"

        async def messages():
            await written.wait()
            yield json.dumps(
                {"type": "session.updated", "event_id": "updated", "session": {"type": "realtime"}}
            )
            yield json.dumps(
                {
                    "type": "response.output_item.done",
                    "event_id": "done",
                    "response_id": "response",
                    "output_index": 0,
                    "item": {
                        "id": "item",
                        "type": "function_call",
                        "call_id": "fresh",
                        "name": "shared",
                        "arguments": "{}",
                        "status": "completed",
                    },
                }
            )
            await asyncio.Future()

        async def drain(payload):
            if json.loads(payload)["type"] == "session.update" and not written.is_set():
                written.set()
                await release.wait()

        mock_websocket.__aiter__.side_effect = messages
        source = RealtimeAgent(name="source", tools=[original])
        target = RealtimeAgent(name="target", tools=[replacement])
        session = RealtimeSession(
            model,
            source,
            None,
            model_config={"api_key": "test-key"},
            run_config={"async_tool_calls": not cancel},
        )
        with (
            anyio.fail_after(3),
            patch("websockets.connect", new=AsyncMock(return_value=mock_websocket)),
        ):
            async with session:
                mock_websocket.send.side_effect = drain
                events = session.__aiter__()
                update = asyncio.create_task(session.update_agent(target))
                tasks = [update]
                try:
                    async for event in events:
                        if event.type == "raw_model_event" and event.data.type == "function_call":
                            break
                    assert written.is_set()
                    if cancel:
                        update.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await update
                        assert not any(
                            e.type == "tool_approval_required" for e in [e async for e in events]
                        )
                    else:
                        # A later submission must not claim the reader's already received call.
                        tasks.append(asyncio.create_task(session.update_agent(source)))
                        await asyncio.sleep(0)
                        release.set()
                        await asyncio.gather(*tasks)
                        async for event in events:
                            if event.type == "tool_approval_required":
                                assert event.agent is target and event.tool is replacement
                                break
                        else:
                            pytest.fail("Missing replacement approval")
                finally:
                    release.set()
                    await asyncio.gather(*tasks, return_exceptions=True)
                assert calls == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", ["cancel", "error", "before_write"])
    async def test_agent_update_write_failure(self, model, mock_websocket, outcome):
        # Exercise the native adapter while controlling the interval between write and drain.
        written = asyncio.Event()
        calls = []

        @tool
        def previous_tool() -> str:
            calls.append("called")
            return "done"

        session = RealtimeSession(
            model,
            RealtimeAgent(name="source", tools=[previous_tool]),
            None,
            model_config={"api_key": "test-key"},
            run_config={"async_tool_calls": False},
        )
        call = RealtimeModelToolCallEvent(name="previous_tool", call_id="after", arguments="{}")

        async def write_then_drain(payload):
            if json.loads(payload)["type"] == "session.update":
                written.set()
                if outcome == "cancel":
                    await asyncio.Future()
                raise OSError("write interrupted")

        with patch("websockets.connect", new=AsyncMock(return_value=mock_websocket)):
            async with session:
                mock_websocket.send.side_effect = write_then_drain
                if outcome == "before_write":
                    with pytest.raises(UserError, match="Must be a function tool"):
                        await session.update_agent(
                            RealtimeAgent(name="invalid", tools=[WebSearchTool()])
                        )
                    assert not written.is_set()
                    await session.on_event(call)
                    assert calls == ["called"]
                    return

                update = asyncio.create_task(session.update_agent(RealtimeAgent(name="target")))
                try:
                    await asyncio.wait_for(written.wait(), timeout=2)
                    if outcome == "cancel":
                        update.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await update
                    else:
                        with pytest.raises(OSError, match="write interrupted"):
                            await update
                finally:
                    update.cancel()
                    await asyncio.gather(update, return_exceptions=True)
                await session.on_event(call)
                assert calls == []
                with pytest.raises(UserError, match="closed"):
                    await session.enter()
        mock_websocket.close.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("background", [False, True])
    async def test_failed_handoff_write_reports_terminal_error(
        self, model, mock_websocket, background
    ):
        # Keep the native reader open until the failed write initiates shutdown.
        async def messages():
            yield await asyncio.Future()

        mock_websocket.__aiter__.side_effect = messages
        source = RealtimeAgent(name="source", handoffs=[RealtimeAgent(name="target")])
        session = RealtimeSession(
            model,
            source,
            None,
            model_config={"api_key": "test-key"},
            run_config={"async_tool_calls": background},
        )
        with patch("websockets.connect", new=AsyncMock(return_value=mock_websocket)):
            async with session:
                mock_websocket.send.reset_mock()
                mock_websocket.send.side_effect = OSError("private transport detail")
                consumer = asyncio.create_task(_collect_session_events(session))
                try:
                    await asyncio.sleep(0)
                    call = RealtimeModelToolCallEvent(
                        name="transfer_to_target", call_id="transfer", arguments="{}"
                    )
                    await session.on_event(call)
                    events = await asyncio.wait_for(consumer, timeout=2)
                    await session.on_event(call)
                finally:
                    consumer.cancel()
                    await asyncio.gather(consumer, return_exceptions=True)

        assert [event.error for event in events if event.type == "error"] == [
            {"message": "Handoff settings write failed. Closing session."}
        ]
        assert not any(event.type == "handoff" for event in events)
        mock_websocket.send.assert_awaited_once()
        mock_websocket.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connect_session_config_failure_releases_websocket(self, model, mock_websocket):
        """A failed initial session update must release the connection."""
        default_model = model.model
        invalid_config: RealtimeModelConfig = {
            "api_key": "test-key",
            "initial_model_settings": {
                "model_name": "failed-model",
                "tools": [WebSearchTool()],
            },
        }

        async def async_websocket(*args, **kwargs):
            return mock_websocket

        with patch("websockets.connect", side_effect=async_websocket) as mock_connect:
            with pytest.raises(UserError, match="Must be a function tool"):
                await model.connect(invalid_config)

            assert model._websocket is None
            assert model._websocket_task is None
            assert model.model == default_model
            mock_websocket.close.assert_awaited_once()

            await model.connect({"api_key": "test-key"})
            assert mock_connect.call_count == 2
            assert mock_connect.call_args_list[1].args[0].endswith(f"?model={default_model}")

        await model.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model_redacted", "tool_redacted", "broken_handler"),
        [
            pytest.param(True, False, False, id="model"),
            pytest.param(False, True, False, id="tool"),
            pytest.param(True, True, False, id="both"),
            pytest.param(False, False, False, id="diagnostic"),
            pytest.param(True, True, True, id="broken-handler"),
        ],
    )
    async def test_connect_preserves_setup_error_when_websocket_close_fails(
        self,
        model,
        mock_websocket,
        monkeypatch,
        caplog,
        model_redacted,
        tool_redacted,
        broken_handler,
    ):
        """A cleanup failure must not mask the initial session update error."""
        monkeypatch.setattr("agents._debug.DONT_LOG_MODEL_DATA", model_redacted)
        monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", tool_redacted)
        caplog.set_level(logging.WARNING, logger="openai.agents")
        if broken_handler:
            monkeypatch.setattr(
                "agents.realtime.openai_realtime.logger.warning",
                Mock(side_effect=RuntimeError("handler failed")),
            )

        inspected = []

        class PrivateError(RuntimeError):
            def __str__(self):
                inspected.append("formatted")
                raise AssertionError("Redacted logging inspected the cleanup error")

            __repr__ = __str__

            def __getattribute__(self, name):
                if name == "__class__":
                    inspected.append(name)
                return super().__getattribute__(name)

        error_type = PrivateError if model_redacted and tool_redacted else RuntimeError
        cleanup_error = error_type("private-close-detail")
        cleanup_error.__cause__ = ValueError("private-cause-detail")

        # Fail the socket close itself so the real listener teardown and rollback run.
        async def fail_close():
            raise cleanup_error

        mock_websocket.close.side_effect = fail_close
        retry_websocket = AsyncMock()
        connections = iter((mock_websocket, retry_websocket))

        async def async_websocket(*args, **kwargs):
            return next(connections)

        invalid_config: RealtimeModelConfig = {
            "api_key": "test-key",
            "initial_model_settings": {"tools": [WebSearchTool()]},
        }

        with patch("websockets.connect", side_effect=async_websocket):
            with pytest.raises(UserError, match="Must be a function tool"):
                await model.connect(invalid_config)

            assert model._websocket is None
            assert model._websocket_task is None
            mock_websocket.close.assert_awaited_once()

            await model.connect({"api_key": "test-key"})

        assert model._websocket is retry_websocket
        await model.close()

        assert not inspected
        if broken_handler:
            return
        warning = "Failed to clean up after Realtime connection setup failure"
        (record,) = [r for r in caplog.records if warning in r.getMessage()]
        rendered = logging.Formatter().format(record)
        if model_redacted or tool_redacted:
            assert rendered == warning
            assert record.exc_info is None and record.exc_text is None
            assert record.args in ((), (warning,))
            assert "private-" not in repr(vars(record))
            assert all(value is not cleanup_error for value in vars(record).values())
        else:
            assert record.exc_info is not None and record.exc_info[1] is cleanup_error
            assert "private-close-detail" in rendered and "private-cause-detail" in rendered

    @pytest.mark.asyncio
    async def test_concurrent_connect_is_rejected_before_acquiring_another_websocket(
        self, model, mock_websocket
    ):
        """A connection attempt must own the model before its first suspension point."""
        connection_started = asyncio.Event()
        allow_connection = asyncio.Event()

        async def async_websocket(*args, **kwargs):
            connection_started.set()
            await allow_connection.wait()
            return mock_websocket

        config: RealtimeModelConfig = {"api_key": "test-key"}
        with patch("websockets.connect", side_effect=async_websocket) as mock_connect:
            first_connect = asyncio.create_task(model.connect(config))
            try:
                await asyncio.wait_for(connection_started.wait(), timeout=1)

                with pytest.raises(AssertionError, match="Already connected"):
                    await model.connect(config)

                mock_connect.assert_called_once()
            finally:
                allow_connection.set()

            await asyncio.wait_for(first_connect, timeout=1)

        assert model._websocket is mock_websocket
        await model.close()

    @pytest.mark.asyncio
    async def test_connect_with_empty_transport_config(self, mock_websocket):
        """Test that empty transport configuration works without error."""
        model = OpenAIRealtimeWebSocketModel(transport_config={})
        config: RealtimeModelConfig = {
            "api_key": "test-key",
        }

        async def async_websocket(*args, **kwargs):
            return mock_websocket

        with patch("websockets.connect", side_effect=async_websocket) as mock_connect:
            with patch("asyncio.create_task") as mock_create_task:
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func

                await model.connect(config)

                mock_connect.assert_called_once()
                kwargs = mock_connect.call_args.kwargs
                assert "ping_interval" not in kwargs
                assert "ping_timeout" not in kwargs
                assert "open_timeout" not in kwargs

    @pytest.mark.asyncio
    async def test_connect_already_connected_assertion(self, model, mock_websocket):
        """Test that connecting when already connected raises assertion error."""
        model._websocket = mock_websocket  # Simulate already connected

        config = {"api_key": "test-key"}

        with pytest.raises(AssertionError, match="Already connected"):
            await model.connect(config)

    @pytest.mark.asyncio
    async def test_session_update_disable_turn_detection(self, model, mock_websocket):
        """Session.update should allow users to disable turn-detection."""
        config: RealtimeModelConfig = {
            "api_key": "test-api-key-123",
            "initial_model_settings": {
                "model_name": "gpt-4o-realtime-preview",
                "turn_detection": None,
            },
        }

        sent_messages: list[dict[str, Any]] = []

        async def async_websocket(*args, **kwargs):
            async def send(payload: str):
                sent_messages.append(json.loads(payload))
                return None

            mock_websocket.send.side_effect = send
            return mock_websocket

        with patch("websockets.connect", side_effect=async_websocket):
            with patch("asyncio.create_task") as mock_create_task:
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func
                await model.connect(config)

        # Find the session.update events
        session_updates = [m for m in sent_messages if m.get("type") == "session.update"]
        assert len(session_updates) >= 1
        # Verify the last session.update omits the noise_reduction field
        session = session_updates[-1]["session"]
        assert "audio" in session and "input" in session["audio"]
        assert session["audio"]["input"]["turn_detection"] is None


class TestEventHandlingRobustness(TestOpenAIRealtimeWebSocketModel):
    """Test event parsing, validation, and error handling robustness."""

    @pytest.mark.asyncio
    async def test_raw_event_preserves_null_previous_item_id(self, model):
        """Validation compatibility must not mutate the retained raw server payload."""
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)
        server_event = {
            "type": "conversation.item.created",
            "event_id": "event_1",
            "previous_item_id": None,
            "item": {
                "id": "item_1",
                "type": "message",
                "status": "completed",
                "role": "user",
                "content": [{"type": "input_text", "text": "hello"}],
            },
        }

        await model._handle_ws_event(server_event)

        assert mock_listener.on_event.call_count == 2
        raw_event = mock_listener.on_event.call_args_list[0][0][0]
        assert isinstance(raw_event, RealtimeModelRawServerEvent)
        assert raw_event.data is server_event
        assert raw_event.data["previous_item_id"] is None

        item_updated_event = mock_listener.on_event.call_args_list[1][0][0]
        assert item_updated_event.item.previous_item_id == ""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("redact_model_data", [True, False], ids=["redacted", "opt-out"])
    async def test_malformed_frame_after_session_output(
        self, model, monkeypatch, redact_model_data
    ):
        monkeypatch.setattr("agents._debug.DONT_LOG_MODEL_DATA", redact_model_data)
        session = RealtimeSession(model=model, agent=RealtimeAgent(name="test"), context=None)
        model.add_listener(session)
        frame = '{"private_frame": "synthetic", invalid'

        # The real parser and the session iterator each own part of the diagnostic.
        class FrameWebSocket:
            async def __aiter__(self):
                yield frame

            async def close(self, *args, **kwargs):
                pass

        model._websocket = FrameWebSocket()
        await session.on_event(
            RealtimeModelOutputTextDeltaEvent(
                delta="synthetic_previous_delta", item_id="item", response_id="response"
            )
        )
        events = session.__aiter__()
        previous = await events.__anext__()
        assert previous.data.delta == "synthetic_previous_delta"
        await model._listen_for_messages()

        with pytest.raises(json.JSONDecodeError) as caught:
            await events.__anext__()

        error = caught.value
        assert session._closed
        assert error.doc == ("" if redact_model_data else frame)
        if redact_model_data:
            assert error.__cause__ is None
            assert error.__context__ is None
            traceback = error.__traceback__
            while traceback is not None:
                scope = traceback.tb_frame
                if scope.f_globals.get("__name__", "").startswith("agents."):
                    values = scope.f_locals
                    assert all(
                        value is not session and value is not previous for value in values.values()
                    )
                    assert "synthetic_previous_delta" not in repr(values)
                    assert "private_frame" not in repr(values)
                traceback = traceback.tb_next

    @pytest.mark.asyncio
    @pytest.mark.parametrize("redact_model_data", [True, False], ids=["redacted", "opt-out"])
    @pytest.mark.parametrize("binary_frame", [False, True], ids=["text", "binary"])
    async def test_malformed_frame_diagnostics_respect_model_data_redaction(
        self, model, monkeypatch, redact_model_data, binary_frame
    ):
        monkeypatch.setattr("agents._debug.DONT_LOG_MODEL_DATA", redact_model_data)
        frame = '{"synthetic_private_frame": "offline-only", invalid'
        original_errors: list[json.JSONDecodeError] = []
        original_loads = json.loads

        def record_decode_error(*args, **kwargs):
            try:
                return original_loads(*args, **kwargs)
            except json.JSONDecodeError as error:
                original_errors.append(error)
                raise

        monkeypatch.setattr("agents.realtime.openai_realtime.json.loads", record_decode_error)

        # A transport double preserves malformed frames that scripted model events cannot express.
        class FrameWebSocket:
            async def __aiter__(self):
                yield frame.encode() if binary_frame else frame
                yield '{"type": "input_audio_buffer.cleared", "event_id": "next-event"}'

        model._websocket = FrameWebSocket()
        listener = AsyncMock()
        model.add_listener(listener)

        await model._listen_for_messages()

        events = [call.args[0] for call in listener.on_event.call_args_list]
        errors = [event for event in events if isinstance(event, RealtimeModelExceptionEvent)]
        assert len(errors) == 1
        assert errors[0].context == "Failed to parse WebSocket message as JSON"
        error = errors[0].exception
        assert isinstance(error, json.JSONDecodeError)
        assert error.msg == "Expecting property name enclosed in double quotes"
        assert len(original_errors) == 1
        if redact_model_data:
            assert error is not original_errors[0]
            assert error.doc == ""
            assert error.__traceback__ is None
            assert error.__cause__ is None
            assert error.__context__ is None
            assert "synthetic_private_frame" not in repr(error)
        else:
            assert error is original_errors[0]
            assert error.doc == frame
            assert error.pos == frame.index("invalid")
            assert error.lineno == 1
            assert error.colno == frame.index("invalid") + 1
            assert error.__traceback__ is not None
        assert any(
            isinstance(event, RealtimeModelRawServerEvent)
            and event.data.get("event_id") == "next-event"
            for event in events
        )
        assert any(
            isinstance(event, RealtimeModelConnectionStatusEvent) and event.status == "disconnected"
            for event in events
        )

    @pytest.mark.asyncio
    async def test_handle_malformed_json_logs_error_continues(self, model):
        """Test that malformed JSON emits error event but doesn't crash."""
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)

        # Malformed JSON should not crash the handler
        await model._handle_ws_event("invalid json {")

        # Should emit raw server event and error event to listeners
        assert mock_listener.on_event.call_count == 2
        error_event = mock_listener.on_event.call_args_list[1][0][0]
        assert error_event.type == "error"

    @pytest.mark.asyncio
    async def test_handle_invalid_event_schema_logs_error(self, model):
        """Test that events with invalid schema emit error events but don't crash."""
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)

        invalid_event = {"type": "response.output_audio.delta"}  # Missing required fields

        await model._handle_ws_event(invalid_event)

        # Should emit raw server event and error event to listeners
        assert mock_listener.on_event.call_count == 2
        error_event = mock_listener.on_event.call_args_list[1][0][0]
        assert error_event.type == "error"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "policy", [(True, False), (False, True), (True, True)], ids=["model", "tool", "both"]
    )
    async def test_handle_invalid_event_schema_redacts_event_from_logs(
        self, model, monkeypatch, caplog, policy
    ):
        """Invalid event logs omit all event data when either policy redacts data."""
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)
        monkeypatch.setattr("agents._debug.DONT_LOG_MODEL_DATA", policy[0])
        monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", policy[1])
        caplog.set_level(logging.ERROR, logger="openai.agents")

        invalid_event = {
            "type": "SECRET_EVENT_TYPE",
            "event_id": "SECRET_EVENT_ID",
            "delta": "SECRET_EVENT_PAYLOAD",
        }

        await model._handle_ws_event(invalid_event)

        records = [
            record for record in caplog.records if record.msg == "Failed to validate server event"
        ]
        assert len(records) == 1
        record = records[0]
        assert record.args == ()
        assert record.exc_info is None
        assert record.exc_text is None
        assert "SECRET_" not in repr(vars(record))
        assert invalid_event not in record.__dict__.values()
        rendered = logging.Formatter().format(record)
        assert rendered == "Failed to validate server event"
        assert "SECRET_EVENT_TYPE" not in rendered
        assert "SECRET_EVENT_ID" not in rendered
        assert "SECRET_EVENT_PAYLOAD" not in rendered

        assert mock_listener.on_event.call_count == 2
        error_event = mock_listener.on_event.call_args_list[1][0][0]
        assert error_event.type == "error"

    @pytest.mark.asyncio
    async def test_handle_invalid_event_schema_preserves_diagnostics_when_enabled(
        self, model, monkeypatch, caplog
    ):
        """Invalid event logs retain event data when both policies allow data."""
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)
        monkeypatch.setattr("agents._debug.DONT_LOG_MODEL_DATA", False)
        monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", False)
        caplog.set_level(logging.ERROR, logger="openai.agents")

        invalid_event = {
            "type": "diagnostic.event",
            "event_id": "diagnostic_event_id",
            "delta": "diagnostic payload",
        }

        await model._handle_ws_event(invalid_event)

        records = [
            record
            for record in caplog.records
            if record.msg == "Failed to validate server event: %s"
        ]
        assert len(records) == 1
        record = records[0]
        assert record.args == invalid_event
        assert record.exc_info is not None
        rendered = logging.Formatter().format(record)
        assert "diagnostic.event" in rendered
        assert "diagnostic_event_id" in rendered
        assert "diagnostic payload" in rendered

        assert mock_listener.on_event.call_count == 2
        error_event = mock_listener.on_event.call_args_list[1][0][0]
        assert error_event.type == "error"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "policy", [(True, False), (False, True), (True, True)], ids=["model", "tool", "both"]
    )
    async def test_send_raw_message_conversion_failure_redacts_event_from_logs(
        self, model, monkeypatch, caplog, policy
    ):
        """A raw client message that fails to convert must not leak event data to logs."""
        monkeypatch.setattr("agents._debug.DONT_LOG_MODEL_DATA", policy[0])
        monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", policy[1])
        caplog.set_level(logging.ERROR, logger="openai.agents")
        raw = RealtimeModelSendRawMessage(
            message={
                "type": "SECRET_RAW_EVENT_TYPE",
                "other_data": {"transcript": "SECRET_RAW_EVENT_PAYLOAD"},
            }
        )

        await model.send_event(raw)

        records = [
            record for record in caplog.records if record.msg == "Failed to convert raw message"
        ]
        assert len(records) == 1
        record = records[0]
        assert record.args == ()
        assert record.exc_info is None
        assert record.exc_text is None
        assert "SECRET_" not in repr(vars(record))
        assert raw not in record.__dict__.values()
        rendered = logging.Formatter().format(record)
        assert rendered == "Failed to convert raw message"
        assert "SECRET_RAW_EVENT_TYPE" not in rendered
        assert "SECRET_RAW_EVENT_PAYLOAD" not in rendered

    @pytest.mark.asyncio
    async def test_send_raw_message_conversion_failure_preserves_diagnostics_when_enabled(
        self, model, monkeypatch, caplog
    ):
        """A raw conversion failure retains event data when both policies allow data."""
        monkeypatch.setattr("agents._debug.DONT_LOG_MODEL_DATA", False)
        monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", False)
        caplog.set_level(logging.ERROR, logger="openai.agents")
        raw = RealtimeModelSendRawMessage(
            message={
                "type": "diagnostic.raw.event",
                "other_data": {"transcript": "diagnostic transcript"},
            }
        )

        await model.send_event(raw)

        records = [
            record for record in caplog.records if record.msg == "Failed to convert raw message: %s"
        ]
        assert len(records) == 1
        record = records[0]
        assert record.args == (raw,)
        rendered = logging.Formatter().format(record)
        assert "diagnostic.raw.event" in rendered
        assert "diagnostic transcript" in rendered

    @pytest.mark.asyncio
    async def test_custom_voice_response_events_update_response_sequencer(self, model, monkeypatch):
        """Dict-shaped custom voices should not block response.create sequencing."""
        payload_types: list[str] = []

        async def fake_send_raw(event):
            payload_types.append(event.type)

        class CustomVoiceRejectingAdapter:
            _string_adapter = TypeAdapter(str)

            def validate_python(self, event):
                voice = event.get("response", {}).get("audio", {}).get("output", {}).get("voice")
                if isinstance(voice, dict):
                    self._string_adapter.validate_python(voice)
                if event["type"] == "response.done":
                    return SimpleNamespace(type=event["type"], response=SimpleNamespace(usage=None))
                if event["type"] == "response.created":
                    return SimpleNamespace(
                        type=event["type"], response=SimpleNamespace(id="response_1")
                    )
                return SimpleNamespace(type=event["type"])

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)
        model._server_event_type_adapter = CustomVoiceRejectingAdapter()
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)

        await model._send_user_input(RealtimeModelSendUserInput(user_input="hi"))
        await asyncio.sleep(0)

        assert payload_types == ["conversation.item.create", "response.create"]
        assert model._response_control == "create_requested"

        response_with_custom_voice = {
            "type": "response.created",
            "response": {"audio": {"output": {"voice": {"id": "voice_test"}}}},
        }
        await model._handle_ws_event(response_with_custom_voice)

        assert model._ongoing_response is True
        assert model._response_control == "free"

        await model._handle_ws_event(
            {
                "type": "response.done",
                "response": {"audio": {"output": {"voice": {"id": "voice_test"}}}},
            }
        )

        assert model._ongoing_response is False
        assert model._response_control == "free"
        raw_event = mock_listener.on_event.call_args_list[0][0][0]
        assert raw_event.data is response_with_custom_voice
        assert response_with_custom_voice["response"]["audio"]["output"]["voice"] == {
            "id": "voice_test"
        }

        await model._send_tool_output(
            RealtimeModelSendToolOutput(
                tool_call=SimpleNamespace(
                    id="item_1",
                    previous_item_id=None,
                    call_id="call_1",
                    arguments="{}",
                    name="lookup",
                ),
                output="ok",
                start_response=True,
            )
        )
        await asyncio.sleep(0)

        assert payload_types == [
            "conversation.item.create",
            "response.create",
            "conversation.item.create",
            "response.create",
        ]

    @pytest.mark.asyncio
    async def test_response_done_emits_typed_usage_before_turn_ended(self, model):
        class ResponseDoneAdapter:
            def validate_python(self, event):
                usage = {
                    "total_tokens": 20,
                    "input_tokens": 12,
                    "output_tokens": 8,
                    "input_token_details": {
                        "text_tokens": 2,
                        "audio_tokens": 10,
                        "cached_tokens": 4,
                    },
                    "output_token_details": {"text_tokens": 1, "audio_tokens": 7},
                }
                from openai.types.realtime.realtime_response_usage import RealtimeResponseUsage

                return SimpleNamespace(
                    type=event["type"],
                    response=SimpleNamespace(
                        id="response_1",
                        usage=RealtimeResponseUsage.model_validate(usage),
                    ),
                )

        model._server_event_type_adapter = ResponseDoneAdapter()
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)

        await model._handle_ws_event(
            {
                "type": "response.done",
                "response": {"status": "cancelled"},
            }
        )

        emitted = [call.args[0] for call in mock_listener.on_event.call_args_list]
        assert [event.type for event in emitted] == ["raw_server_event", "usage", "turn_ended"]
        assert isinstance(emitted[1], RealtimeModelUsageEvent)
        assert emitted[1].input_tokens_details is not None
        assert emitted[1].input_tokens_details.audio_tokens == 10
        assert emitted[2].response_id == "response_1"

    @pytest.mark.asyncio
    async def test_response_done_without_usage_skips_usage_event(self, model):
        class ResponseDoneAdapter:
            def validate_python(self, event):
                return SimpleNamespace(type=event["type"], response=SimpleNamespace(usage=None))

        model._server_event_type_adapter = ResponseDoneAdapter()
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)

        await model._handle_ws_event({"type": "response.done", "response": {}})

        emitted = [call.args[0] for call in mock_listener.on_event.call_args_list]
        assert [event.type for event in emitted] == ["raw_server_event", "turn_ended"]

    @pytest.mark.asyncio
    async def test_retrieved_completed_item_keeps_status(self, model, monkeypatch):
        """An item the server reports as completed must not flip back to in_progress.

        After assistant audio plays, the SDK retrieves that item when the user's next
        input transcription completes. The retrieved payload carries the item's real
        status, and discarding it would regress history entries every turn.
        """
        send_raw = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)

        await model._handle_ws_event(
            {
                "type": "response.output_audio.delta",
                "event_id": "event_1",
                "response_id": "resp_1",
                "item_id": "item_1",
                "output_index": 0,
                "content_index": 0,
                "delta": "dGVzdCBhdWRpbw==",
            }
        )
        await model._handle_ws_event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "event_id": "event_2",
                "item_id": "item_user",
                "content_index": 0,
                "transcript": "hello",
                "usage": {
                    "type": "tokens",
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "total_tokens": 2,
                },
            }
        )

        assert send_raw.await_count == 1
        retrieve_call = send_raw.await_args
        assert retrieve_call is not None
        retrieve_event = retrieve_call.args[0]
        assert retrieve_event.type == "conversation.item.retrieve"
        assert retrieve_event.item_id == "item_1"

        await model._handle_ws_event(
            {
                "type": "conversation.item.retrieved",
                "event_id": "event_3",
                "item": {
                    "id": "item_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_audio", "transcript": "hi there"}],
                },
            }
        )

        item_updated_events = [
            call.args[0]
            for call in mock_listener.on_event.call_args_list
            if isinstance(call.args[0], RealtimeModelItemUpdatedEvent)
        ]
        assert item_updated_events, "a retrieved conversation item should update listeners"
        assert item_updated_events[-1].item.status == "completed"

    @pytest.mark.asyncio
    async def test_retrieved_completed_item_keeps_status_in_session_history(
        self, model, monkeypatch
    ):
        """A retrieved item must not regress a known terminal item in session history.

        After assistant audio plays, the SDK retrieves that item when the user's next
        input transcription completes. The retrieved payload reports the item's real
        status but may omit the transcript, so the session must reconcile it into
        history without losing either the terminal status or the stored transcript.
        """
        send_raw = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        session = RealtimeSession(model, RealtimeAgent(name="agent"), None)
        model.add_listener(session)

        session._history = [
            AssistantMessageItem(
                item_id="item_1",
                role="assistant",
                status="completed",
                content=[AssistantAudio(audio=None, transcript="hi there")],
            )
        ]

        await model._handle_ws_event(
            {
                "type": "conversation.item.retrieved",
                "event_id": "event_1",
                "item": {
                    "id": "item_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_audio"}],
                },
            }
        )

        assert len(session._history) == 1
        stored = cast(AssistantMessageItem, session._history[0])
        assert stored.status == "completed"
        assert isinstance(stored.content[0], AssistantAudio)
        assert stored.content[0].transcript == "hi there"

    @pytest.mark.asyncio
    async def test_handle_unknown_event_type_ignored(self, model):
        """Test that unknown event types are ignored gracefully."""
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)

        # Create a well-formed but unknown event type
        unknown_event = {"type": "unknown.event.type", "data": "some data"}

        # Should not raise error or log anything for unknown types
        with patch("agents.realtime.openai_realtime.logger"):
            await model._handle_ws_event(unknown_event)

            # Should not log errors for unknown events (they're just ignored)
            # This will depend on the TypeAdapter validation behavior
            # If it fails validation, it should log; if it passes but type is
            # unknown, it should be ignored
            pass

    @pytest.mark.asyncio
    async def test_handle_audio_delta_event_success(self, model):
        """Test successful handling of audio delta events."""
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)

        # Set up audio format on the tracker before testing
        model._audio_state_tracker.set_audio_format("pcm16")

        # Valid audio delta event (minimal required fields for OpenAI spec)
        audio_event = {
            "type": "response.output_audio.delta",
            "event_id": "event_123",
            "response_id": "resp_123",
            "item_id": "item_456",
            "output_index": 0,
            "content_index": 0,
            "delta": "dGVzdCBhdWRpbw==",  # base64 encoded "test audio"
        }

        await model._handle_ws_event(audio_event)

        # Should emit raw server event and audio event to listeners
        assert mock_listener.on_event.call_count == 2
        emitted_event = mock_listener.on_event.call_args_list[1][0][0]
        assert isinstance(emitted_event, RealtimeModelAudioEvent)
        assert emitted_event.response_id == "resp_123"
        assert emitted_event.data == b"test audio"  # decoded from base64

        # Should update internal audio tracking state
        assert model._current_item_id == "item_456"

        # Test that audio state is tracked in the tracker
        audio_state = model._audio_state_tracker.get_state("item_456", 0)
        assert audio_state is not None
        assert audio_state.audio_length_ms > 0  # Should have some audio length

    @pytest.mark.asyncio
    async def test_audio_delta_event_skips_custom_voice_normalization(self, model, monkeypatch):
        """High-frequency audio delta events should not pay for custom voice normalization."""
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)
        model._audio_state_tracker.set_audio_format("pcm16")

        def fail_normalize(event):
            raise AssertionError("custom voice normalization should not run")

        monkeypatch.setattr(
            "agents.realtime.openai_realtime._normalize_custom_voice_for_server_event_validation",
            fail_normalize,
        )

        await model._handle_ws_event(
            {
                "type": "response.output_audio.delta",
                "event_id": "event_123",
                "response_id": "resp_123",
                "item_id": "item_456",
                "output_index": 0,
                "content_index": 0,
                "delta": "dGVzdCBhdWRpbw==",
            }
        )

        assert mock_listener.on_event.call_count == 2

    @pytest.mark.asyncio
    async def test_backward_compat_output_item_added_and_done(self, model):
        """response.output_item.added/done paths emit item updates."""
        listener = AsyncMock()
        model.add_listener(listener)

        msg_added = {
            "type": "response.output_item.added",
            "item": {
                "id": "m1",
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "hello"},
                    {"type": "audio", "audio": "...", "transcript": "hi"},
                ],
            },
        }
        await model._handle_ws_event(msg_added)

        msg_done = {
            "type": "response.output_item.done",
            "item": {
                "id": "m1",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "bye"}],
            },
        }
        await model._handle_ws_event(msg_done)

        # Ensure we emitted item_updated events for both cases
        types = [c[0][0].type for c in listener.on_event.call_args_list]
        assert types.count("item_updated") >= 2

    @pytest.mark.asyncio
    async def test_text_mode_output_item_content(self, model):
        """output_text content is properly handled in message items."""
        listener = AsyncMock()
        model.add_listener(listener)

        msg_added = {
            "type": "response.output_item.added",
            "item": {
                "id": "text_item_1",
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": "test data"},
                ],
            },
        }
        await model._handle_ws_event(msg_added)

        # Verify the item was updated with content
        assert listener.on_event.call_count >= 2
        item_updated_calls = [
            call for call in listener.on_event.call_args_list if call[0][0].type == "item_updated"
        ]
        assert len(item_updated_calls) >= 1

        item = item_updated_calls[0][0][0].item
        assert item.type == "message"
        assert item.role == "assistant"
        assert len(item.content) >= 1
        assert item.content[0].type == "text"
        assert item.content[0].text == "test data"

    @pytest.mark.asyncio
    async def test_output_text_delta_emits_normalized_event(self, model):
        listener = AsyncMock()
        model.add_listener(listener)

        await model._handle_ws_event(
            {
                "type": "response.output_text.delta",
                "event_id": "event_1",
                "response_id": "response_1",
                "item_id": "item_1",
                "output_index": 0,
                "content_index": 0,
                "delta": "hello",
            }
        )

        normalized_events = [
            call.args[0]
            for call in listener.on_event.call_args_list
            if isinstance(call.args[0], RealtimeModelOutputTextDeltaEvent)
        ]
        assert normalized_events == [
            RealtimeModelOutputTextDeltaEvent(
                item_id="item_1",
                delta="hello",
                response_id="response_1",
            )
        ]

    @pytest.mark.asyncio
    async def test_output_audio_content_type_normalized(self, model):
        """GA-style output_audio content parts on response.output_item.* are preserved.

        OpenAI's GA assistant message content uses `output_audio` (not `audio`).
        The dict-based fast path must normalize this to the SDK's `audio` type so
        the audio + transcript reach listeners.
        """
        listener = AsyncMock()
        model.add_listener(listener)

        msg_added = {
            "type": "response.output_item.added",
            "item": {
                "id": "audio_item_1",
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "output_audio", "audio": "base64data", "transcript": "hi"},
                ],
            },
        }
        await model._handle_ws_event(msg_added)

        item_updated_calls = [
            call for call in listener.on_event.call_args_list if call[0][0].type == "item_updated"
        ]
        assert len(item_updated_calls) >= 1
        item = item_updated_calls[0][0][0].item
        assert item.type == "message"
        assert len(item.content) == 1
        assert item.content[0].type == "audio"
        assert item.content[0].transcript == "hi"

    # Note: response.created/done require full OpenAI response payload which is
    # out-of-scope for unit tests here; covered indirectly via other branches.

    @pytest.mark.asyncio
    async def test_transcription_related_and_timeouts_and_speech_started(self, model, monkeypatch):
        listener = AsyncMock()
        model.add_listener(listener)

        # Prepare tracker state to simulate ongoing audio
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta("i1", 0, b"a" * 96)

        # Patch sending to avoid websocket dependency
        monkeypatch.setattr(
            model,
            "_send_raw_message",
            AsyncMock(),
        )

        # Speech started should emit interrupted and cancel the response
        await model._handle_ws_event(
            {
                "type": "input_audio_buffer.speech_started",
                "event_id": "es1",
                "item_id": "i1",
                "audio_start_ms": 0,
                "audio_end_ms": 1,
            }
        )

        truncate_events = [
            call.args[0]
            for call in model._send_raw_message.await_args_list
            if getattr(call.args[0], "type", None) == "conversation.item.truncate"
        ]
        assert truncate_events
        truncate_event = truncate_events[0]
        assert truncate_event.item_id == "i1"
        assert truncate_event.content_index == 0
        assert truncate_event.audio_end_ms == 1

        # Output transcript delta
        await model._handle_ws_event(
            {
                "type": "response.output_audio_transcript.delta",
                "event_id": "e3",
                "item_id": "i3",
                "response_id": "r3",
                "output_index": 0,
                "content_index": 0,
                "delta": "abc",
            }
        )

        # Timeout triggered
        await model._handle_ws_event(
            {
                "type": "input_audio_buffer.timeout_triggered",
                "event_id": "e4",
                "item_id": "i4",
                "audio_start_ms": 0,
                "audio_end_ms": 100,
            }
        )

        # raw + interrupted, raw + transcript delta, raw + timeout
        assert listener.on_event.call_count >= 6
        types = [call[0][0].type for call in listener.on_event.call_args_list]
        assert "audio_interrupted" in types
        assert "transcript_delta" in types
        assert "input_audio_timeout_triggered" in types

    @pytest.mark.asyncio
    async def test_speech_started_skips_truncate_when_audio_complete(self, model, monkeypatch):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta("i1", 0, b"a" * 48_000)
        state = model._audio_state_tracker.get_state("i1", 0)
        assert state is not None
        state.initial_received_time = time.monotonic() - 5

        monkeypatch.setattr(
            model,
            "_send_raw_message",
            AsyncMock(),
        )

        await model._handle_ws_event(
            {
                "type": "input_audio_buffer.speech_started",
                "event_id": "es2",
                "item_id": "i1",
                "audio_start_ms": 0,
                "audio_end_ms": 0,
            }
        )

        truncate_events = [
            call.args[0]
            for call in model._send_raw_message.await_args_list
            if getattr(call.args[0], "type", None) == "conversation.item.truncate"
        ]
        assert not truncate_events

    @pytest.mark.asyncio
    async def test_speech_started_truncates_when_response_ongoing(self, model, monkeypatch):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta("i1", 0, b"a" * 48_000)
        state = model._audio_state_tracker.get_state("i1", 0)
        assert state is not None
        state.initial_received_time = time.monotonic() - 5
        model._ongoing_response = True

        monkeypatch.setattr(
            model,
            "_send_raw_message",
            AsyncMock(),
        )

        await model._handle_ws_event(
            {
                "type": "input_audio_buffer.speech_started",
                "event_id": "es3",
                "item_id": "i1",
                "audio_start_ms": 0,
                "audio_end_ms": 0,
            }
        )

        truncate_events = [
            call.args[0]
            for call in model._send_raw_message.await_args_list
            if getattr(call.args[0], "type", None) == "conversation.item.truncate"
        ]
        assert truncate_events
        assert truncate_events[0].audio_end_ms == 1000


class TestParallelTextResponse(TestOpenAIRealtimeWebSocketModel):
    # A scripted model would bypass wire parsing and the WebSocket response sequencer.
    @pytest.fixture
    async def connected_session(self, model, mock_websocket):
        model._websocket = mock_websocket
        session = RealtimeSession(model, RealtimeAgent(name="voice"), None)
        model.add_listener(session)
        try:
            await model.send_event(
                RealtimeModelSendRawMessage(
                    message={
                        "type": "response.create",
                        "other_data": {
                            "response": {"conversation": "none", "output_modalities": ["text"]}
                        },
                    }
                )
            )
            await asyncio.gather(*model._response_create_tasks)
            assert (
                json.loads(mock_websocket.send.await_args.args[0])["response"]["conversation"]
                == "none"
            )
            mock_websocket.send.reset_mock()
            yield session
        finally:
            await session.close()

    async def boundary(self, model, response_id, phase="created", **extra):
        response = {"id": response_id, **extra}
        if response_id == "classifier":
            response.update(conversation_id=None, output_modalities=["text"])
        await model._handle_ws_event(
            {
                "type": f"response.{phase}",
                "event_id": f"{phase}_{response_id}",
                "response": response,
            }
        )

    def drain_events(self, session):
        while not session._event_queue.empty():
            yield session._event_queue.get_nowait()

    async def audio(self, model, response_id):
        await model._handle_ws_event(
            {
                "type": "response.output_audio.delta",
                "event_id": f"delta_{response_id}",
                "response_id": response_id,
                "item_id": f"item_{response_id}",
                "content_index": 0,
                "output_index": 0,
                "delta": "dGVzdA==",
            }
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("order", ["active", "done", "first", "already_interrupted"])
    async def test_parallel_text_preserves_voice_interrupt(
        self, connected_session, model, mock_websocket, order
    ):
        session = connected_session
        if order == "first":
            await self.boundary(model, "classifier")
        await self.boundary(model, "voice")
        if order == "already_interrupted":
            await session.interrupt()
        if order != "first":
            await self.boundary(model, "classifier")
        if order == "done":
            await self.boundary(model, "classifier", "done")

        await session.interrupt()
        if order != "done":
            await self.boundary(model, "classifier", "done")
        await self.audio(model, "voice")
        await session.send_message("next")
        await asyncio.sleep(0)

        def sent():
            return [json.loads(call.args[0]) for call in mock_websocket.send.await_args_list]

        assert [event for event in sent() if event["type"].startswith("response.")] == [
            {"type": "response.cancel"}
        ]
        await self.boundary(model, "voice", "done")
        await asyncio.gather(*model._response_create_tasks)
        assert [event["type"] for event in sent()].count("response.create") == 1
        await self.boundary(model, "next")
        await self.audio(model, "next")
        events = list(self.drain_events(session))
        assert [event.audio.response_id for event in events if event.type == "audio"] == ["next"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("finish_during_check", [False, True])
    async def test_parallel_text_keeps_voice_turn_and_guardrails(
        self, connected_session, model, mock_websocket, finish_during_check
    ):
        session = connected_session
        checked = []
        started = asyncio.Event()
        resume = asyncio.Event()

        async def guardrail(context, agent, output):
            checked.append(output)
            if output == "block" and finish_during_check:
                started.set()
                await resume.wait()
            return GuardrailFunctionOutput(output_info={}, tripwire_triggered=output == "block")

        session._current_agent.output_guardrails = [OutputGuardrail(guardrail_function=guardrail)]
        session._debounce_text_length = 5

        async def delta(response_id, text):
            kind = "output_text" if response_id == "classifier" else "output_audio_transcript"
            await model._handle_ws_event(
                {
                    "type": f"response.{kind}.delta",
                    "event_id": f"delta_{text}",
                    "response_id": response_id,
                    "item_id": f"item_{response_id}",
                    "content_index": 0,
                    "output_index": 0,
                    "delta": text,
                }
            )

        await self.boundary(model, "voice", conversation_id="conv")
        await delta("voice", "hel")
        await self.boundary(model, "classifier")
        await delta("classifier", "block")
        try:
            if finish_during_check:
                await asyncio.wait_for(started.wait(), 2)
            else:
                await asyncio.gather(*session._guardrail_tasks)
            await self.boundary(model, "classifier", "done", usage={"total_tokens": 7})
        finally:
            resume.set()
        await delta("voice", "lo")
        await asyncio.gather(*session._guardrail_tasks)
        assert checked == ["block", "hello"]
        expected = (
            []
            if finish_during_check
            else [{"type": "response.cancel", "response_id": "classifier"}]
        )
        assert [
            json.loads(call.args[0]) for call in mock_websocket.send.await_args_list
        ] == expected
        events = list(self.drain_events(session))
        assert events[-1].info.context.usage.total_tokens == 7
        assert any(
            event.type == "raw_model_event"
            and isinstance(event.data, RealtimeModelRawServerEvent)
            and event.data.data["type"] == "response.done"
            for event in events
        )
        assert [event.type for event in events if event.type.startswith("agent_")] == [
            "agent_start"
        ]
        assert sum(event.type == "guardrail_tripped" for event in events) == 1
        await self.boundary(model, "voice", "done")
        assert any(event.type == "agent_end" for event in self.drain_events(session))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "omit_modality,miss_start", [(False, False), (True, False), (False, True)]
    )
    async def test_parallel_text_done_without_id_checks_tail_and_keeps_voice(
        self, connected_session, model, mock_websocket, omit_modality, miss_start
    ):
        session = connected_session
        checked = []

        def guardrail(context, agent, output):
            checked.append(output)
            return GuardrailFunctionOutput(output_info={}, tripwire_triggered=True)

        session._current_agent.output_guardrails = [OutputGuardrail(guardrail_function=guardrail)]
        await self.boundary(model, "voice")
        if miss_start:
            # A raw observer can fail after the transport records B but before typed delivery.
            listener = AsyncMock()
            listener.on_event.side_effect = RuntimeError("observer failed")
            model.add_listener(listener)
            with pytest.raises(RuntimeError, match="observer failed"):
                await self.boundary(model, "classifier")
            model.remove_listener(listener)
        else:
            await self.boundary(model, "classifier")
        await model._handle_ws_event(
            {
                "type": "response.output_text.delta",
                "event_id": "short",
                "response_id": "classifier",
                "item_id": "text",
                "content_index": 0,
                "output_index": 0,
                "delta": "tail",
            }
        )
        response: dict[str, Any] = {"conversation_id": None}
        if not omit_modality:
            response["output_modalities"] = ["text"]
        await model._handle_ws_event(
            {"type": "response.done", "event_id": "done", "response": response}
        )
        await asyncio.gather(*session._guardrail_tasks)
        assert checked == ["tail"]
        assert sum(e.type == "guardrail_tripped" for e in self.drain_events(session)) == 1
        mock_websocket.send.assert_not_awaited()
        await session.interrupt()
        await session.send_message("next")
        await asyncio.sleep(0)
        assert [
            json.loads(call.args[0])["type"] for call in mock_websocket.send.await_args_list
        ] == ["response.cancel", "conversation.item.create"]
        await self.boundary(model, "voice", "done")
        await asyncio.gather(*model._response_create_tasks)
        assert json.loads(mock_websocket.send.await_args.args[0])["type"] == "response.create"

    @pytest.mark.asyncio
    async def test_parallel_text_done_does_not_release_a_new_create(
        self, connected_session, model, mock_websocket
    ):
        await self.boundary(model, "voice")
        await self.boundary(model, "classifier")
        await self.boundary(model, "voice", "done")
        await connected_session.send_message("next")
        await asyncio.sleep(0)
        await self.boundary(model, "classifier", "done")
        await connected_session.send_message("later")
        await asyncio.sleep(0)
        assert [
            json.loads(call.args[0])["type"] for call in mock_websocket.send.await_args_list
        ] == ["conversation.item.create", "response.create", "conversation.item.create"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response_id", ["classifier", None])
    async def test_standalone_out_of_band_text_still_sequences(
        self, connected_session, model, mock_websocket, response_id
    ):
        await self.boundary(model, response_id, conversation_id=None, output_modalities=["text"])
        await connected_session.send_message("next")
        await asyncio.sleep(0)
        assert mock_websocket.send.await_count == 1
        await self.boundary(model, response_id, "done")
        await asyncio.gather(*model._response_create_tasks)
        assert json.loads(mock_websocket.send.await_args.args[0])["type"] == "response.create"


class TestAudioResponseOwnership(TestOpenAIRealtimeWebSocketModel):
    @pytest.mark.asyncio
    @pytest.mark.parametrize("interrupt", [False, True], ids=["vad", "session-interrupt"])
    @pytest.mark.parametrize("use_playback_tracker", [False, True], ids=["clock", "tracker"])
    @pytest.mark.parametrize(
        ("start_second_response", "elapsed_ms", "expected_truncates"),
        [
            (True, 5000, []),
            (False, 5000, [("audio_1", 1000)]),
            (True, 500, [("audio_1", 500)]),
        ],
        ids=["heard-earlier-response", "same-response-streaming", "unplayed-earlier-audio"],
    )
    async def test_interrupt_truncates_only_unfinished_audio(
        self,
        model,
        monkeypatch,
        interrupt,
        use_playback_tracker,
        start_second_response,
        elapsed_ms,
        expected_truncates,
    ):
        model._websocket = AsyncMock()
        model._send_raw_message = AsyncMock()
        model._audio_state_tracker.set_audio_format("pcm16")
        listener = AsyncMock()
        model.add_listener(listener)

        def response(response_id, status):
            return {
                "id": response_id,
                "object": "realtime.response",
                "status": status,
                "output": [],
            }

        monkeypatch.setattr(time, "monotonic", lambda: 100.0)
        await model._handle_ws_event(
            {
                "type": "response.created",
                "event_id": "e1",
                "response": response("r1", "in_progress"),
            }
        )
        await model._handle_ws_event(
            {
                "type": "response.output_audio.delta",
                "event_id": "e2",
                "response_id": "r1",
                "item_id": "audio_1",
                "output_index": 0,
                "content_index": 0,
                # One second of PCM16 audio at 24 kHz.
                "delta": base64.b64encode(bytes(48_000)).decode(),
            }
        )
        if start_second_response:
            await model._handle_ws_event(
                {
                    "type": "response.done",
                    "event_id": "e3",
                    "response": response("r1", "completed"),
                }
            )
            await model._handle_ws_event(
                {
                    "type": "response.created",
                    "event_id": "e4",
                    "response": response("r2", "in_progress"),
                }
            )
            # A later response can generate tool arguments without producing audio.
            await model._handle_ws_event(
                {
                    "type": "response.function_call_arguments.delta",
                    "event_id": "e5",
                    "response_id": "r2",
                    "item_id": "tool_2",
                    "output_index": 0,
                    "call_id": "call_2",
                    "delta": '{"query":',
                }
            )

        if use_playback_tracker:
            model._playback_tracker = RealtimePlaybackTracker()
            model._playback_tracker.on_play_ms("audio_1", 0, min(elapsed_ms, 1000))
        monkeypatch.setattr(time, "monotonic", lambda: 100.0 + elapsed_ms / 1000)
        if interrupt:
            session = RealtimeSession(model=model, agent=RealtimeAgent(name="Test"), context=None)
            await session.interrupt()
        else:
            await model._handle_ws_event(
                {
                    "type": "input_audio_buffer.speech_started",
                    "event_id": "e6",
                    "item_id": "user_2",
                    "audio_start_ms": 0,
                }
            )

        sent = [call.args[0] for call in model._send_raw_message.await_args_list]
        assert [
            (event.item_id, event.audio_end_ms)
            for event in sent
            if event.type == "conversation.item.truncate"
        ] == expected_truncates
        assert sum(event.type == "response.cancel" for event in sent) == 1
        emitted = [call.args[0] for call in listener.on_event.await_args_list]
        assert not [event for event in emitted if event.type in {"error", "exception"}]
        assert [event.item_id for event in emitted if event.type == "audio_interrupted"] == [
            "audio_1"
        ]
        assert model._get_playback_state()["current_item_id"] is None


class TestSendEventAndConfig(TestOpenAIRealtimeWebSocketModel):
    @pytest.mark.asyncio
    async def test_send_event_dispatch(self, model, monkeypatch):
        send_raw = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)

        await model.send_event(RealtimeModelSendUserInput(user_input="hi"))
        await asyncio.sleep(0)
        await model._mark_response_done()
        await model.send_event(RealtimeModelSendAudio(audio=b"a", commit=False))
        await model.send_event(RealtimeModelSendAudio(audio=b"a", commit=True))
        await model.send_event(
            RealtimeModelSendToolOutput(
                tool_call=RealtimeModelToolCallEvent(name="t", call_id="c", arguments="{}"),
                output="ok",
                start_response=True,
            )
        )
        await asyncio.sleep(0)
        await model.send_event(RealtimeModelSendInterrupt())
        await model.send_event(RealtimeModelSendSessionUpdate(session_settings={"voice": "nova"}))

        # user_input -> 2 raw messages (item.create + response.create)
        # audio append -> 1, commit -> +1
        # tool output -> 1
        # interrupt -> 1
        # session update -> 1
        assert send_raw.await_count == 8

    @pytest.mark.asyncio
    @pytest.mark.parametrize("automatic_interrupt", [True, False])
    @pytest.mark.parametrize("response_active", [True, False])
    async def test_session_interrupt_cancels_active_text_response(
        self, model, monkeypatch, automatic_interrupt, response_active
    ):
        model._created_session = RealtimeSessionCreateRequest.model_validate(
            {
                "type": "realtime",
                "model": "gpt-realtime-2.1",
                "output_modalities": ["text"],
                "audio": {
                    "input": {
                        "turn_detection": {
                            "type": "semantic_vad",
                            "interrupt_response": automatic_interrupt,
                        }
                    }
                },
            }
        )
        await model._mark_response_created("response_1")
        if not response_active:
            await model._mark_response_done("response_1")
        send_raw = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        session = RealtimeSession(model, RealtimeAgent(name="agent"), None)

        # A text/button interruption supplies no speech event to trigger VAD cancellation.
        await session.interrupt()
        await session.interrupt()

        if response_active:
            send_raw.assert_awaited_once()
            assert send_raw.await_args is not None
            assert send_raw.await_args.args[0].model_dump(exclude_unset=True) == {
                "type": "response.cancel"
            }
        else:
            send_raw.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_interrupt_force_cancel_overrides_auto_cancellation(self, model, monkeypatch):
        """Interrupt should send response.cancel even when auto cancel is enabled."""
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta("item_1", 0, b"\x00" * 4800)
        await model._mark_response_created()
        model._created_session = SimpleNamespace(
            audio=SimpleNamespace(
                input=SimpleNamespace(turn_detection=SimpleNamespace(interrupt_response=True))
            )
        )

        send_raw = AsyncMock()
        emit_event = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", emit_event)

        await model._send_interrupt(RealtimeModelSendInterrupt(force_response_cancel=True))

        assert send_raw.await_count == 2
        payload_types = {call.args[0].type for call in send_raw.call_args_list}
        assert payload_types == {"conversation.item.truncate", "response.cancel"}
        cancel_event = next(
            call.args[0]
            for call in send_raw.call_args_list
            if call.args[0].type == "response.cancel"
        )
        assert cancel_event.model_dump(exclude_unset=True) == {"type": "response.cancel"}
        assert model._ongoing_response is True
        assert model._response_control == "cancel_requested"

        await model._mark_response_done()
        assert model._ongoing_response is False
        assert model._response_control == "free"
        assert model._audio_state_tracker.get_last_audio_item() is None

    @pytest.mark.asyncio
    async def test_interrupt_honors_falsy_present_session_auto_cancellation(
        self, model, monkeypatch
    ):
        class FalsySession(RealtimeSessionCreateRequest):
            def __bool__(self) -> bool:
                return False

        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta("item_1", 0, b"\x00" * 4800)
        await model._mark_response_created()
        model._created_session = FalsySession.model_construct(
            type="realtime",
            model="gpt-realtime-2.1",
            audio=SimpleNamespace(
                input=SimpleNamespace(turn_detection=SimpleNamespace(interrupt_response=True))
            ),
        )

        send_raw = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)

        await model._send_interrupt(RealtimeModelSendInterrupt())

        assert send_raw.await_count == 1
        sent = send_raw.await_args
        assert sent is not None
        assert sent.args[0].type == "conversation.item.truncate"

    @pytest.mark.asyncio
    async def test_response_only_interrupt_targets_response_without_touching_audio(
        self, model, monkeypatch
    ):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta("audio_item", 0, b"\x00" * 4800)
        await model._mark_response_created()

        send_raw = AsyncMock()
        emit_event = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", emit_event)

        await model._send_interrupt(
            RealtimeModelSendInterrupt(
                force_response_cancel=True,
                response_id="response_1",
                cancel_response_only=True,
            )
        )

        send_raw.assert_awaited_once()
        assert send_raw.await_args is not None
        cancel_event = send_raw.await_args.args[0]
        assert cancel_event.type == "response.cancel"
        assert cancel_event.response_id == "response_1"
        emit_event.assert_not_awaited()
        assert model._audio_state_tracker.get_last_audio_item() == ("audio_item", 0)

    @pytest.mark.asyncio
    async def test_concurrent_response_only_interrupts_cancel_response_once(
        self, model, monkeypatch
    ):
        await model._mark_response_created()
        send_started = asyncio.Event()
        allow_send = asyncio.Event()
        sent_events = []

        async def send_raw(event):
            sent_events.append(event)
            send_started.set()
            await allow_send.wait()

        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        interrupt = RealtimeModelSendInterrupt(
            force_response_cancel=True,
            response_id="response_1",
            cancel_response_only=True,
        )

        first = asyncio.create_task(model.send_event(interrupt))
        await send_started.wait()
        second = asyncio.create_task(model.send_event(interrupt))
        await asyncio.sleep(0)
        allow_send.set()
        await asyncio.gather(first, second)

        assert [(event.type, event.response_id) for event in sent_events] == [
            ("response.cancel", "response_1")
        ]
        assert model._response_control == "cancel_requested"
        await model._mark_response_done("response_1")
        assert model._response_control == "free"

    @pytest.mark.asyncio
    async def test_response_only_interrupt_stays_deduplicated_until_response_done(
        self, model, monkeypatch
    ):
        await model._mark_response_created("response_1")
        send_raw = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        first_interrupt = RealtimeModelSendInterrupt(
            force_response_cancel=True,
            response_id="response_1",
            cancel_response_only=True,
        )

        await model.send_event(first_interrupt)
        await model.send_event(first_interrupt)

        assert [call.args[0].response_id for call in send_raw.await_args_list] == ["response_1"]
        assert model._response_control == "cancel_requested"

        await model._mark_response_done("response_1")
        await model._mark_response_created("response_2")
        await model.send_event(
            RealtimeModelSendInterrupt(
                force_response_cancel=True,
                response_id="response_2",
                cancel_response_only=True,
            )
        )

        assert [call.args[0].response_id for call in send_raw.await_args_list] == [
            "response_1",
            "response_2",
        ]
        assert model._response_control == "cancel_requested"
        await model._mark_response_done("response_1")
        assert model._response_control == "cancel_requested"
        await model._mark_response_done("response_2")
        assert model._response_control == "free"

    @pytest.mark.asyncio
    async def test_response_only_interrupt_can_retry_after_send_failure(self, model, monkeypatch):
        await model._mark_response_created()
        send_error = RuntimeError("cancel failed")
        send_raw = AsyncMock(side_effect=[send_error, None])
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        interrupt = RealtimeModelSendInterrupt(
            force_response_cancel=True,
            response_id="response_1",
            cancel_response_only=True,
        )

        with pytest.raises(RuntimeError) as exc_info:
            await model.send_event(interrupt)
        await model.send_event(interrupt)

        assert exc_info.value is send_error
        assert send_raw.await_count == 2
        assert model._response_control == "cancel_requested"
        await model._mark_response_done("response_1")
        assert model._response_control == "free"

    @pytest.mark.asyncio
    async def test_response_only_interrupt_can_retry_after_send_cancellation(
        self, model, monkeypatch
    ):
        await model._mark_response_created()
        send_started = asyncio.Event()

        async def blocked_send(_event):
            send_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(model, "_send_raw_message", blocked_send)
        interrupt = RealtimeModelSendInterrupt(
            force_response_cancel=True,
            response_id="response_1",
            cancel_response_only=True,
        )

        first = asyncio.create_task(model.send_event(interrupt))
        await send_started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        assert model._response_control == "free"
        retry_send = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", retry_send)

        await model.send_event(interrupt)

        retry_send.assert_awaited_once()
        assert retry_send.await_args is not None
        assert retry_send.await_args.args[0].response_id == "response_1"

    @pytest.mark.asyncio
    async def test_response_only_interrupt_skips_cancel_after_response_done(
        self, model, monkeypatch
    ):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta("audio_item", 0, b"\x00" * 4800)
        await model._mark_response_created()
        await model._mark_response_done()

        send_raw = AsyncMock()
        emit_event = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", emit_event)

        await model._send_interrupt(
            RealtimeModelSendInterrupt(
                force_response_cancel=True,
                response_id="response_1",
                cancel_response_only=True,
            )
        )

        send_raw.assert_not_awaited()
        emit_event.assert_not_awaited()
        assert model._audio_state_tracker.get_last_audio_item() == ("audio_item", 0)

    @pytest.mark.asyncio
    async def test_normal_interrupt_targets_response_and_interrupts_audio(self, model, monkeypatch):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta(
            "audio_item", 0, b"\x00" * 4800, response_id="response_1"
        )
        await model._mark_response_created()

        send_raw = AsyncMock()
        emit_event = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", emit_event)

        await model._send_interrupt(
            RealtimeModelSendInterrupt(
                force_response_cancel=True,
                response_id="response_1",
            )
        )

        assert send_raw.await_count == 2
        truncate_event, cancel_event = [call.args[0] for call in send_raw.call_args_list]
        assert truncate_event.type == "conversation.item.truncate"
        assert cancel_event.type == "response.cancel"
        assert cancel_event.response_id == "response_1"
        emit_event.assert_awaited_once()
        assert emit_event.await_args is not None
        assert emit_event.await_args.args[0].type == "audio_interrupted"
        assert model._audio_state_tracker.get_last_audio_item() is None

    @pytest.mark.asyncio
    async def test_playback_only_interrupt_does_not_stop_newer_response_audio(
        self, model, monkeypatch
    ):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta(
            "old_audio_item",
            0,
            b"\x00" * 4800,
            response_id="old_response",
        )
        model._audio_state_tracker.on_audio_delta(
            "new_audio_item",
            0,
            b"\x00" * 4800,
            response_id="new_response",
        )
        model._playback_tracker = RealtimePlaybackTracker()
        model._playback_tracker.on_play_ms("new_audio_item", 0, 50)
        await model._mark_response_created()

        send_raw = AsyncMock()
        emit_event = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", emit_event)

        await model._send_interrupt(
            RealtimeModelSendInterrupt(
                response_id="old_response",
                playback_only=True,
            )
        )

        send_raw.assert_not_awaited()
        assert [call.args[0].item_id for call in emit_event.await_args_list] == ["old_audio_item"]
        assert model._ongoing_response is True
        assert model._response_control == "free"
        assert model._playback_tracker.get_state()["current_item_id"] == "new_audio_item"
        assert model._audio_state_tracker.get_audio_items_for_response("old_response") == ()

    @pytest.mark.asyncio
    async def test_response_scoped_interrupt_rechecks_playback_after_event_listener(
        self, model, monkeypatch
    ):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta(
            "old_audio_item",
            0,
            b"\x00" * 4800,
            response_id="old_response",
        )
        model._audio_state_tracker.on_audio_delta(
            "new_audio_item",
            0,
            b"\x00" * 4800,
            response_id="new_response",
        )
        model._playback_tracker = RealtimePlaybackTracker()
        model._playback_tracker.on_play_ms("old_audio_item", 0, 50)

        async def advance_playback(_event):
            model._playback_tracker.on_play_ms("new_audio_item", 0, 25)

        send_raw = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", AsyncMock(side_effect=advance_playback))

        await model._send_interrupt(
            RealtimeModelSendInterrupt(
                response_id="old_response",
                playback_only=True,
            )
        )

        assert send_raw.await_count == 1
        assert send_raw.await_args is not None
        assert send_raw.await_args.args[0].item_id == "old_audio_item"
        assert model._playback_tracker.get_state()["current_item_id"] == "new_audio_item"

    @pytest.mark.asyncio
    async def test_response_scoped_interrupt_rechecks_playback_before_skipping_source(
        self, model, monkeypatch
    ):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta(
            "old_audio_item",
            0,
            b"\x00" * 4800,
            response_id="old_response",
        )
        model._audio_state_tracker.on_audio_delta(
            "new_audio_item",
            0,
            b"\x00" * 4800,
            response_id="new_response",
        )
        model._playback_tracker = RealtimePlaybackTracker()
        model._playback_tracker.on_play_ms("new_audio_item", 0, 50)

        async def start_source_playback(_event):
            model._playback_tracker.on_play_ms("old_audio_item", 0, 25)

        send_raw = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", AsyncMock(side_effect=start_source_playback))

        await model._send_interrupt(
            RealtimeModelSendInterrupt(
                response_id="old_response",
                playback_only=True,
            )
        )

        send_raw.assert_awaited_once()
        assert send_raw.await_args is not None
        assert send_raw.await_args.args[0].item_id == "old_audio_item"
        assert model._playback_tracker.get_state()["current_item_id"] is None

    @pytest.mark.asyncio
    async def test_response_scoped_interrupt_does_not_consume_new_response_cancel_state(
        self, model, monkeypatch
    ):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta(
            "old_audio_item",
            0,
            b"\x00" * 4800,
            response_id="old_response",
        )
        model._audio_state_tracker.on_audio_delta(
            "new_audio_item",
            0,
            b"\x00" * 4800,
            response_id="new_response",
        )
        model._playback_tracker = RealtimePlaybackTracker()
        model._playback_tracker.on_play_ms("old_audio_item", 0, 50)
        await model._mark_response_created("old_response")

        async def advance_response(_event):
            await model._mark_response_done("old_response")
            await model._mark_response_created("new_response")
            model._playback_tracker.on_play_ms("new_audio_item", 0, 25)

        send_raw = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", AsyncMock(side_effect=advance_response))

        await model._send_interrupt(
            RealtimeModelSendInterrupt(
                force_response_cancel=True,
                response_id="old_response",
            )
        )

        assert model._response_control == "free"
        monkeypatch.setattr(model, "_emit_event", AsyncMock())

        await model._send_interrupt(
            RealtimeModelSendInterrupt(
                force_response_cancel=True,
                response_id="new_response",
            )
        )

        cancel_events = [
            call.args[0]
            for call in send_raw.await_args_list
            if call.args[0].type == "response.cancel"
        ]
        assert [event.response_id for event in cancel_events] == ["new_response"]

    @pytest.mark.asyncio
    async def test_interrupt_preserves_single_failure_after_attempting_cancel(
        self, model, monkeypatch
    ):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta(
            "audio_item",
            0,
            b"\x00" * 4800,
            response_id="response_1",
        )
        model._playback_tracker = RealtimePlaybackTracker()
        model._playback_tracker.on_play_ms("audio_item", 0, 50)
        await model._mark_response_created()

        listener_error = RuntimeError("listener failed")
        send_raw = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", AsyncMock(side_effect=listener_error))

        with pytest.raises(RuntimeError) as exc_info:
            await model._send_interrupt(
                RealtimeModelSendInterrupt(
                    force_response_cancel=True,
                    response_id="response_1",
                )
            )

        assert exc_info.value is listener_error
        assert [call.args[0].type for call in send_raw.await_args_list] == [
            "conversation.item.truncate",
            "response.cancel",
        ]

    @pytest.mark.asyncio
    async def test_interrupt_aggregates_failures_in_operation_order(self, model, monkeypatch):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta(
            "audio_item",
            0,
            b"\x00" * 4800,
            response_id="response_1",
        )
        model._playback_tracker = RealtimePlaybackTracker()
        model._playback_tracker.on_play_ms("audio_item", 0, 50)
        await model._mark_response_created()

        listener_error = RuntimeError("listener failed")
        truncate_error = RuntimeError("truncate failed")
        cancel_error = RuntimeError("cancel failed")

        async def fail_raw_message(event):
            if event.type == "conversation.item.truncate":
                raise truncate_error
            if event.type == "response.cancel":
                raise cancel_error
            raise AssertionError(f"Unexpected event type: {event.type}")

        monkeypatch.setattr(model, "_send_raw_message", AsyncMock(side_effect=fail_raw_message))
        monkeypatch.setattr(model, "_emit_event", AsyncMock(side_effect=listener_error))

        with pytest.raises(_RealtimeInterruptError) as exc_info:
            await model._send_interrupt(
                RealtimeModelSendInterrupt(
                    force_response_cancel=True,
                    response_id="response_1",
                )
            )

        assert exc_info.value.errors == (
            ("emit_audio_interrupted", listener_error),
            ("truncate_audio", truncate_error),
            ("cancel_response", cancel_error),
        )

    @pytest.mark.parametrize("advance_during_interrupt", [False, True])
    @pytest.mark.parametrize("custom_playback", [False, True])
    @pytest.mark.asyncio
    async def test_manual_interrupt_suppresses_in_flight_audio_from_current_response(
        self, model, monkeypatch, advance_during_interrupt, custom_playback
    ):
        session = RealtimeSession(model, RealtimeAgent(name="agent"), None)
        tracker = RealtimePlaybackTracker() if custom_playback else None
        model._playback_tracker = tracker

        async def play(event):
            if tracker and isinstance(event, RealtimeModelAudioEvent):
                tracker.on_play_ms(event.item_id, event.content_index, 0)

        emit = AsyncMock(side_effect=play)
        send = AsyncMock()
        monkeypatch.setattr(model, "_emit_event", emit)
        monkeypatch.setattr(model, "_send_raw_message", send)

        async def frame(response_id):
            await model._handle_audio_delta(
                SimpleNamespace(
                    response_id=response_id,
                    item_id=f"item_{response_id}",
                    content_index=0,
                    delta="dGVzdA==",
                )
            )

        async def advance():
            await frame("old")
            await model._mark_response_done("old")
            await model._mark_response_created("new")
            await frame("new")

        async def on_send(event):
            if event.type == "conversation.item.truncate" and advance_during_interrupt:
                await advance()

        send.side_effect = on_send
        await model._mark_response_created("old")
        await frame("old")
        await session.interrupt()
        if not advance_during_interrupt:
            await advance()

        events = [call.args[0] for call in emit.await_args_list]
        assert [(event.type, event.item_id) for event in events] == [
            ("audio", "item_old"),
            ("audio_interrupted", "item_old"),
            ("audio", "item_new"),
        ]
        sent = [call.args[0].type for call in send.await_args_list]
        assert sent == (
            ["conversation.item.truncate"]
            if advance_during_interrupt
            else ["conversation.item.truncate", "response.cancel"]
        )

        send.side_effect = None
        await session.interrupt()
        interrupted = emit.await_args_list[-1].args[0]
        truncate, cancel = [call.args[0] for call in send.await_args_list[-2:]]
        assert (interrupted.type, interrupted.item_id) == ("audio_interrupted", "item_new")
        assert (truncate.type, truncate.item_id) == ("conversation.item.truncate", "item_new")
        assert cancel.type == "response.cancel"

    @pytest.mark.asyncio
    async def test_response_scoped_interrupt_suppresses_late_source_audio_until_done(
        self, model, monkeypatch
    ):
        send_raw = AsyncMock()
        emit_event = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", emit_event)

        await model._send_interrupt(
            RealtimeModelSendInterrupt(
                force_response_cancel=True,
                response_id="source_response",
            )
        )

        await model._handle_audio_delta(
            SimpleNamespace(
                response_id="source_response",
                item_id="source_item",
                content_index=0,
                delta="dGVzdA==",
            )
        )
        await model._handle_audio_delta(
            SimpleNamespace(
                response_id="newer_response",
                item_id="newer_item",
                content_index=0,
                delta="dGVzdA==",
            )
        )

        assert model._audio_state_tracker.get_state("source_item", 0) is None
        assert model._audio_state_tracker.get_state("newer_item", 0) is not None
        assert [
            event.response_id for event in (call.args[0] for call in emit_event.await_args_list)
        ] == ["newer_response"]

        class ResponseDoneAdapter:
            def validate_python(self, event):
                return SimpleNamespace(
                    type=event["type"],
                    response=SimpleNamespace(id="source_response", usage=None),
                )

        model._server_event_type_adapter = ResponseDoneAdapter()
        await model._handle_ws_event({"type": "response.done", "response": {}})

        assert "source_response" not in model._interrupted_audio_response_ids

    def test_response_audio_indexes_are_bounded_after_retirement(self, model):
        model._audio_state_tracker.set_audio_format("pcm16")
        for response_number in range(20):
            response_id = f"response_{response_number}"
            item_id = f"item_{response_number}"
            model._audio_state_tracker.on_audio_delta(
                item_id,
                0,
                b"\x00" * 4800,
                response_id=response_id,
            )
            state = model._audio_state_tracker.get_state(item_id, 0)
            assert state is not None
            state.initial_received_time -= 1
            model._retire_response_audio(response_id)

        assert model._audio_state_tracker._audio_items_by_response_id == {}
        assert model._audio_state_tracker.get_state("item_19", 0) is not None

    def test_custom_playback_that_never_starts_releases_response_index(self, model):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta(
            "first_item",
            0,
            b"\x00" * 4800,
            response_id="response_1",
        )
        model._audio_state_tracker.on_audio_delta(
            "second_item",
            0,
            b"\x00" * 4800,
            response_id="response_1",
        )
        model._playback_tracker = RealtimePlaybackTracker()
        model._retire_response_audio("response_1")

        assert model._audio_state_tracker.get_audio_items_for_response("response_1") == ()

    @pytest.mark.asyncio
    async def test_close_releases_pending_response_audio_indexes(self, model):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta(
            "audio_item",
            0,
            b"\x00" * 4800,
            response_id="response_1",
        )
        model._interrupted_audio_response_ids.add("response_1")

        await model.close()

        assert model._audio_state_tracker.get_audio_items_for_response("response_1") == ()
        assert model._interrupted_audio_response_ids == set()

    @pytest.mark.asyncio
    async def test_close_failure_releases_pending_response_audio_indexes(self, model):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta(
            "audio_item",
            0,
            b"\x00" * 4800,
            response_id="response_1",
        )
        model._interrupted_audio_response_ids.add("response_1")
        playback_tracker = RealtimePlaybackTracker()
        playback_tracker.on_play_ms("audio_item", 0, 100)
        model._playback_tracker = playback_tracker
        close_error = RuntimeError("close failed")
        model._websocket = AsyncMock()
        model._websocket.close.side_effect = close_error

        with pytest.raises(RuntimeError) as exc_info:
            await model.close()

        assert exc_info.value is close_error
        assert model._audio_state_tracker.get_audio_items_for_response("response_1") == ()
        assert model._interrupted_audio_response_ids == set()
        assert playback_tracker.get_state()["current_item_id"] is None

    @pytest.mark.asyncio
    async def test_close_resets_per_connection_item_and_session_state(self, model):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta(
            "audio_item",
            0,
            b"\x00" * 4800,
            response_id="response_1",
        )
        model._current_item_id = "audio_item"
        model._update_created_session(
            {
                "type": "realtime",
                "model": "gpt-realtime",
                "audio": {"input": {"turn_detection": {"type": "semantic_vad"}}},
            }
        )
        assert model._created_session is not None

        await model.close()

        assert model._audio_state_tracker.get_last_audio_item() is None
        assert model._current_item_id is None
        assert model._created_session is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("use_playback_tracker", [False, True])
    async def test_reconnect_after_close_does_not_act_on_previous_session_items(
        self, monkeypatch, use_playback_tracker
    ):
        """A second connection on the same model instance must start with no memory of
        the first one's items. The runner reuses one model across runs, so this is the
        ordinary path for every application that runs more than one session."""

        class RecordingWebSocket:
            def __init__(self) -> None:
                self._closed = asyncio.Event()
                self.sent: list[dict[str, Any]] = []

            def __aiter__(self):
                return self

            async def __anext__(self) -> str:
                await self._closed.wait()
                raise StopAsyncIteration

            async def send(self, payload: str) -> None:
                self.sent.append(json.loads(payload))

            async def close(self) -> None:
                self._closed.set()

        model = OpenAIRealtimeWebSocketModel()
        listener = AsyncMock()
        model.add_listener(listener)
        sockets: list[RecordingWebSocket] = []

        async def fake_create_websocket_connection(*args, **kwargs):
            socket = RecordingWebSocket()
            sockets.append(socket)
            return socket

        monkeypatch.setattr(model, "_create_websocket_connection", fake_create_websocket_connection)
        session_created = {
            "type": "session.created",
            "event_id": "event_created",
            "session": {
                "type": "realtime",
                "model": "gpt-realtime",
                "audio": {
                    "input": {
                        "turn_detection": {"type": "semantic_vad", "interrupt_response": True}
                    },
                    "output": {"format": {"type": "audio/pcm", "rate": 24000}},
                },
            },
        }

        config: RealtimeModelConfig = {"api_key": "test-key", "initial_model_settings": {}}
        playback_tracker = RealtimePlaybackTracker() if use_playback_tracker else None
        if playback_tracker is not None:
            config["playback_tracker"] = playback_tracker

        await model.connect(config)
        await model._handle_ws_event(session_created)
        await model._handle_ws_event(
            {
                "type": "response.output_audio.delta",
                "event_id": "event_1",
                "response_id": "response_old",
                "item_id": "item_old",
                "output_index": 0,
                "content_index": 0,
                "delta": base64.b64encode(b"\x00\x01" * 2400).decode(),
            }
        )
        await model._handle_ws_event(
            {"type": "response.done", "event_id": "event_2", "response": {"id": "response_old"}}
        )
        if playback_tracker is not None:
            # Fully played audio still leaves the caller's tracker pointing at the item.
            playback_tracker.on_play_ms("item_old", 0, 100)
        await model.close()
        listener.on_event.reset_mock()

        await model.connect(config)
        await model._handle_ws_event(session_created)
        await model._handle_ws_event(
            {
                "type": "input_audio_buffer.speech_started",
                "event_id": "event_3",
                "audio_start_ms": 0,
                "item_id": "item_user_new",
            }
        )
        await model._handle_ws_event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "event_id": "event_4",
                "item_id": "item_user_new",
                "content_index": 0,
                "transcript": "hello",
                "usage": {
                    "type": "tokens",
                    "total_tokens": 1,
                    "input_tokens": 1,
                    "output_tokens": 0,
                },
            }
        )
        await model.send_event(RealtimeModelSendInterrupt())
        await model.close()

        emitted = [call.args[0] for call in listener.on_event.call_args_list]
        assert not any(isinstance(event, RealtimeModelAudioInterruptedEvent) for event in emitted)
        second_socket_messages = sockets[1].sent
        assert [
            m for m in second_socket_messages if m["type"] == "conversation.item.truncate"
        ] == []
        assert [
            m for m in second_socket_messages if m["type"] == "conversation.item.retrieve"
        ] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("use_playback_tracker", [False, True])
    async def test_cancelled_close_before_transport_teardown_keeps_connection_state(
        self, monkeypatch, use_playback_tracker
    ):
        """close() cancelled while it is still cancelling response.create tasks has not
        touched the transport: the websocket and its listener live on, so the item,
        audio and session state they depend on must survive as well."""

        # Keep playback incomplete regardless of scheduling delays during cancellation.
        clock = SimpleNamespace(monotonic=lambda: 0.0)
        monkeypatch.setattr("agents.realtime._default_tracker.time", clock)
        monkeypatch.setattr("agents.realtime.openai_realtime.time", clock)

        class RecordingWebSocket:
            def __init__(self) -> None:
                self._closed = asyncio.Event()
                self.sent: list[dict[str, Any]] = []

            def __aiter__(self):
                return self

            async def __anext__(self) -> str:
                await self._closed.wait()
                raise StopAsyncIteration

            async def send(self, payload: str) -> None:
                self.sent.append(json.loads(payload))

            async def close(self) -> None:
                self._closed.set()

        model = OpenAIRealtimeWebSocketModel()
        listener = AsyncMock()
        model.add_listener(listener)
        socket = RecordingWebSocket()

        async def fake_create_websocket_connection(*args, **kwargs):
            return socket

        monkeypatch.setattr(model, "_create_websocket_connection", fake_create_websocket_connection)

        config: RealtimeModelConfig = {"api_key": "test-key", "initial_model_settings": {}}
        playback_tracker = RealtimePlaybackTracker() if use_playback_tracker else None
        if playback_tracker is not None:
            config["playback_tracker"] = playback_tracker
        await model.connect(config)
        await model._handle_ws_event(
            {
                "type": "session.created",
                "event_id": "event_created",
                "session": {
                    "type": "realtime",
                    "model": "gpt-realtime",
                    "audio": {
                        "input": {
                            "turn_detection": {"type": "semantic_vad", "interrupt_response": True}
                        },
                        "output": {"format": {"type": "audio/pcm", "rate": 24000}},
                    },
                },
            }
        )
        await model._handle_ws_event(
            {
                "type": "response.output_audio.delta",
                "event_id": "event_1",
                "response_id": "response_live",
                "item_id": "item_live",
                "output_index": 0,
                "content_index": 0,
                "delta": base64.b64encode(b"\x00\x01" * 2400).decode(),
            }
        )
        created_session = model._created_session
        assert created_session is not None
        if playback_tracker is not None:
            playback_tracker.on_play_ms("item_live", 0, 50)

        cancellation_started = asyncio.Event()

        async def wait_until_cancelled():
            cancellation_started.set()
            await asyncio.Future()

        with patch.object(model, "_cancel_response_create_tasks", wait_until_cancelled):
            close_task = asyncio.create_task(model.close())
            await asyncio.wait_for(cancellation_started.wait(), timeout=1)
            close_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close_task

        assert model._websocket is socket
        assert model._current_item_id == "item_live"
        assert model._created_session is created_session
        assert model._audio_state_tracker.get_last_audio_item() == ("item_live", 0)
        if playback_tracker is not None:
            assert playback_tracker.get_state() == {
                "current_item_id": "item_live",
                "current_item_content_index": 0,
                "elapsed_ms": 50,
            }

        listener.on_event.reset_mock()
        await model._handle_ws_event(
            {
                "type": "input_audio_buffer.speech_started",
                "event_id": "event_2",
                "audio_start_ms": 0,
                "item_id": "item_user",
            }
        )

        emitted = [call.args[0] for call in listener.on_event.call_args_list]
        interruptions = [
            event for event in emitted if isinstance(event, RealtimeModelAudioInterruptedEvent)
        ]
        assert [event.item_id for event in interruptions] == ["item_live"]
        truncates = [m for m in socket.sent if m["type"] == "conversation.item.truncate"]
        assert [m["item_id"] for m in truncates] == ["item_live"]

        await model.close()
        assert model._current_item_id is None
        assert model._created_session is None

    @pytest.mark.asyncio
    async def test_response_only_interrupt_requires_response_id(self, model):
        with pytest.raises(ValueError, match="cancel_response_only requires response_id"):
            await model._send_interrupt(RealtimeModelSendInterrupt(cancel_response_only=True))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "cancellation_mode",
        [
            {"cancel_response_only": True},
            {"force_response_cancel": True},
        ],
    )
    async def test_interrupt_rejects_contradictory_modes_before_side_effects(
        self, model, monkeypatch, cancellation_mode
    ):
        send_raw = AsyncMock()
        emit_event = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", emit_event)

        with pytest.raises(
            ValueError,
            match="playback_only cannot be combined with explicit cancellation modes",
        ):
            await model._send_interrupt(
                RealtimeModelSendInterrupt(
                    response_id="response_1",
                    playback_only=True,
                    **cancellation_mode,
                )
            )

        send_raw.assert_not_awaited()
        emit_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_interrupt_truncates_at_zero_when_no_time_has_elapsed(self, model, monkeypatch):
        """An interrupt inside one clock tick still truncates, at position 0.

        Both readings are pinned to the same value, so ``elapsed_ms`` is exactly
        0. That is a real state rather than a contrived one: ``time.monotonic()``
        advances in ~15.6ms steps on Windows, so an interrupt arriving in the same
        tick as the audio it interrupts produces it. Treating 0 as "nothing to
        truncate" left the item holding audio the user never heard.
        """
        model._audio_state_tracker.set_audio_format("pcm16")
        with patch("agents.realtime._default_tracker.time.monotonic", return_value=1000.0):
            model._audio_state_tracker.on_audio_delta("item_1", 0, b"\x00" * 4800)

        send_raw = AsyncMock()
        emit_event = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", emit_event)

        with patch("agents.realtime.openai_realtime.time.monotonic", return_value=1000.0):
            await model._send_interrupt(RealtimeModelSendInterrupt())

        interrupted = [
            call.args[0]
            for call in emit_event.await_args_list
            if isinstance(call.args[0], RealtimeModelAudioInterruptedEvent)
        ]
        assert len(interrupted) == 1
        assert interrupted[0].item_id == "item_1"
        assert interrupted[0].content_index == 0

        truncates = [
            call.args[0]
            for call in send_raw.await_args_list
            if getattr(call.args[0], "type", None) == "conversation.item.truncate"
        ]
        assert len(truncates) == 1
        assert truncates[0].item_id == "item_1"
        assert truncates[0].content_index == 0
        assert truncates[0].audio_end_ms == 0

    @pytest.mark.asyncio
    async def test_interrupt_skips_truncate_when_elapsed_is_negative(self, model, monkeypatch):
        """A clock that went backwards is still not a truncation position."""
        model._audio_state_tracker.set_audio_format("pcm16")
        with patch("agents.realtime._default_tracker.time.monotonic", return_value=1000.0):
            model._audio_state_tracker.on_audio_delta("item_1", 0, b"\x00" * 4800)

        send_raw = AsyncMock()
        emit_event = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", emit_event)

        with patch("agents.realtime.openai_realtime.time.monotonic", return_value=999.0):
            await model._send_interrupt(RealtimeModelSendInterrupt())

        assert not [
            call.args[0]
            for call in send_raw.await_args_list
            if getattr(call.args[0], "type", None) == "conversation.item.truncate"
        ]
        assert not [
            call.args[0]
            for call in emit_event.await_args_list
            if isinstance(call.args[0], RealtimeModelAudioInterruptedEvent)
        ]

    @pytest.mark.asyncio
    async def test_interrupt_respects_auto_cancellation_when_not_forced(self, model, monkeypatch):
        """Interrupt should avoid sending response.cancel when relying on automatic cancellation."""
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta("item_1", 0, b"\x00" * 4800)
        model._ongoing_response = True
        model._created_session = SimpleNamespace(
            audio=SimpleNamespace(
                input=SimpleNamespace(turn_detection=SimpleNamespace(interrupt_response=True))
            )
        )

        send_raw = AsyncMock()
        emit_event = AsyncMock()
        monkeypatch.setattr(model, "_send_raw_message", send_raw)
        monkeypatch.setattr(model, "_emit_event", emit_event)

        await model._send_interrupt(RealtimeModelSendInterrupt())

        assert send_raw.await_count == 1
        assert send_raw.call_args_list[0].args[0].type == "conversation.item.truncate"
        assert all(call.args[0].type != "response.cancel" for call in send_raw.call_args_list)
        assert model._ongoing_response is True

    @pytest.mark.asyncio
    async def test_send_user_input_defers_response_create_without_blocking_caller(
        self, model, monkeypatch
    ):
        """Active turns should delay response.create without blocking the caller."""
        payload_types: list[str] = []

        async def fake_send_raw(event):
            payload_types.append(event.type)

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)
        await model._mark_response_created()

        task = asyncio.create_task(
            model._send_user_input(RealtimeModelSendUserInput(user_input="hi"))
        )
        await asyncio.sleep(0)

        assert payload_types == ["conversation.item.create"]
        assert task.done() is True

        await model._mark_response_done()
        await asyncio.sleep(0)

        assert payload_types == ["conversation.item.create", "response.create"]

    @pytest.mark.asyncio
    async def test_conditional_user_input_skips_when_response_create_is_already_pending(
        self, model, mock_websocket
    ):
        first_item_send_started = asyncio.Event()
        release_first_item_send = asyncio.Event()
        payload_types: list[str] = []

        async def send(payload: str):
            payload_type = json.loads(payload)["type"]
            if payload_type == "conversation.item.create" and not payload_types:
                first_item_send_started.set()
                await release_first_item_send.wait()
            payload_types.append(payload_type)

        mock_websocket.send.side_effect = send
        model._websocket = mock_websocket
        await model._mark_response_created()

        newer_input = asyncio.create_task(
            model._send_user_input(RealtimeModelSendUserInput(user_input="newer input"))
        )
        await first_item_send_started.wait()
        feedback = asyncio.create_task(
            model.send_event_if(
                RealtimeModelSendUserInput(user_input="guardrail feedback"),
                lambda: True,
            )
        )
        await asyncio.sleep(0)

        release_first_item_send.set()
        await newer_input
        assert await feedback is False
        assert payload_types == ["conversation.item.create"]

        await model._cancel_response_create_tasks()

    @pytest.mark.asyncio
    async def test_conditional_user_input_reserves_response_before_later_normal_input(
        self, model, mock_websocket
    ):
        feedback_send_started = asyncio.Event()
        release_feedback_send = asyncio.Event()
        normal_send_started = asyncio.Event()
        release_normal_send = asyncio.Event()
        payloads: list[dict[str, Any]] = []

        async def send(payload: str):
            parsed = json.loads(payload)
            if parsed["type"] == "conversation.item.create":
                if not payloads:
                    feedback_send_started.set()
                    await release_feedback_send.wait()
                else:
                    normal_send_started.set()
                    await release_normal_send.wait()
            payloads.append(parsed)

        mock_websocket.send.side_effect = send
        model._websocket = mock_websocket
        await model._mark_response_created()

        feedback = asyncio.create_task(
            model.send_event_if(
                RealtimeModelSendUserInput(user_input="guardrail feedback"),
                lambda: True,
            )
        )
        await feedback_send_started.wait()
        normal_input = asyncio.create_task(
            model._send_user_input(RealtimeModelSendUserInput(user_input="newer input"))
        )

        release_feedback_send.set()
        await normal_send_started.wait()

        assert feedback.done() is True
        assert feedback.result() is True
        assert await model._response_create_sequencer.has_pending_response_create() is True
        assert [payload["item"]["content"][0]["text"] for payload in payloads] == [
            "guardrail feedback"
        ]

        release_normal_send.set()
        await normal_input
        assert [payload["item"]["content"][0]["text"] for payload in payloads] == [
            "guardrail feedback",
            "newer input",
        ]

        await model._cancel_response_create_tasks()

    @pytest.mark.asyncio
    async def test_send_user_input_from_websocket_listener_defers_response_create_without_blocking(
        self, model, monkeypatch
    ):
        """Inline listener-triggered user input should not block the websocket loop."""
        payload_types: list[str] = []

        async def fake_send_raw(event):
            payload_types.append(event.type)

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)
        await model._mark_response_created()

        async def run_in_listener_task() -> None:
            model._websocket_task = asyncio.current_task()
            await model._send_user_input(RealtimeModelSendUserInput(user_input="hi"))

        task = asyncio.create_task(run_in_listener_task())
        await asyncio.sleep(0)

        assert task.done() is True
        assert payload_types == ["conversation.item.create"]

        await model._mark_response_done()
        await asyncio.sleep(0)

        assert payload_types == ["conversation.item.create", "response.create"]

    @pytest.mark.asyncio
    async def test_stacked_user_inputs_coalesce_to_one_response_create_per_turn(
        self, model, monkeypatch
    ):
        """Queued user inputs for the same turn should share one response.create."""
        payload_types: list[str] = []

        async def fake_send_raw(event):
            payload_types.append(event.type)

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)
        await model._mark_response_created()

        first_task = asyncio.create_task(
            model._send_user_input(RealtimeModelSendUserInput(user_input="first"))
        )
        second_task = asyncio.create_task(
            model._send_user_input(RealtimeModelSendUserInput(user_input="second"))
        )
        await asyncio.sleep(0)

        assert payload_types.count("conversation.item.create") == 2
        assert "response.create" not in payload_types
        assert first_task.done() is True
        assert second_task.done() is True

        await model._mark_response_done()
        await asyncio.sleep(0)

        assert payload_types.count("response.create") == 1
        assert payload_types[-1] == "response.create"

    @pytest.mark.asyncio
    async def test_user_input_after_sent_response_create_starts_follow_up_turn(
        self, model, monkeypatch
    ):
        """Inputs added after a response.create is sent should trigger a later turn."""
        payload_types: list[str] = []

        async def fake_send_raw(event):
            payload_types.append(event.type)

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)

        await model._send_user_input(RealtimeModelSendUserInput(user_input="first"))
        await asyncio.sleep(0)
        assert payload_types == ["conversation.item.create", "response.create"]

        await model._mark_response_created()

        second_task = asyncio.create_task(
            model._send_user_input(RealtimeModelSendUserInput(user_input="second"))
        )
        await asyncio.sleep(0)

        assert payload_types.count("conversation.item.create") == 2
        assert payload_types.count("response.create") == 1
        assert second_task.done() is True

        await model._mark_response_done()
        await asyncio.sleep(0)

        assert payload_types.count("response.create") == 2
        assert payload_types[-1] == "response.create"

    @pytest.mark.asyncio
    async def test_user_inputs_queued_during_response_create_send_start_a_follow_up_turn(
        self, model, monkeypatch
    ):
        """Requests queued after response.create starts sending need a later turn."""
        payload_types: list[str] = []
        response_create_started = asyncio.Event()
        allow_response_create_send = asyncio.Event()

        async def fake_send_raw(event):
            payload_types.append(event.type)
            if event.type == "response.create":
                response_create_started.set()
                await allow_response_create_send.wait()

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)

        first_task = asyncio.create_task(
            model._send_user_input(RealtimeModelSendUserInput(user_input="first"))
        )
        await response_create_started.wait()

        second_task = asyncio.create_task(
            model._send_user_input(RealtimeModelSendUserInput(user_input="second"))
        )
        await asyncio.sleep(0)

        assert payload_types.count("conversation.item.create") == 2
        assert payload_types.count("response.create") == 1
        assert first_task.done() is True
        assert second_task.done() is True

        allow_response_create_send.set()
        await asyncio.sleep(0)

        assert payload_types.count("response.create") == 1

        await model._mark_response_created()
        await asyncio.sleep(0)

        await model._mark_response_done()
        await asyncio.sleep(0)

        assert payload_types.count("response.create") == 2
        assert payload_types[-1] == "response.create"

    @pytest.mark.asyncio
    async def test_response_create_cancellation_releases_create_requested_state(
        self, model, monkeypatch
    ):
        """Cancelled response.create sends should not leave deferred sequencing stuck."""
        payload_types: list[str] = []
        first_response_create = True

        async def fake_send_raw(event):
            nonlocal first_response_create
            payload_types.append(event.type)
            if event.type == "response.create" and first_response_create:
                first_response_create = False
                raise asyncio.CancelledError()

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)

        await model._send_user_input(RealtimeModelSendUserInput(user_input="first"))
        await asyncio.sleep(0)

        assert model._response_control == "free"
        assert model._pending_response_create_event_id is None

        await model._send_user_input(RealtimeModelSendUserInput(user_input="second"))
        await asyncio.sleep(0)

        assert payload_types == [
            "conversation.item.create",
            "response.create",
            "conversation.item.create",
            "response.create",
        ]

    @pytest.mark.asyncio
    async def test_unrelated_error_does_not_release_in_flight_response_create(
        self, model, monkeypatch
    ):
        """Only the matching response.create error should release create_requested."""
        payload_types: list[str] = []

        async def fake_send_raw(event):
            payload_types.append(event.type)

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)
        monkeypatch.setattr(model, "_emit_event", AsyncMock())

        await model._send_user_input(RealtimeModelSendUserInput(user_input="first"))
        await asyncio.sleep(0)

        pending_event_id = model._pending_response_create_event_id
        assert pending_event_id is not None
        assert model._response_control == "create_requested"

        await model._handle_ws_event(
            {
                "type": "error",
                "event_id": "event_err_1",
                "error": {
                    "type": "invalid_request_error",
                    "code": "bad_item",
                    "message": "bad item",
                    "event_id": "other_event_id",
                },
            }
        )

        assert model._response_control == "create_requested"
        assert model._pending_response_create_event_id == pending_event_id

        waiting_task = asyncio.create_task(
            model._send_user_input(RealtimeModelSendUserInput(user_input="second"))
        )
        await asyncio.sleep(0)

        assert waiting_task.done() is True
        assert payload_types == [
            "conversation.item.create",
            "response.create",
            "conversation.item.create",
        ]

        await model._handle_ws_event(
            {
                "type": "error",
                "event_id": "event_err_2",
                "error": {
                    "type": "invalid_request_error",
                    "code": "bad_response_create",
                    "message": "bad response.create",
                    "event_id": pending_event_id,
                },
            }
        )
        await asyncio.sleep(0)

        assert payload_types == [
            "conversation.item.create",
            "response.create",
            "conversation.item.create",
            "response.create",
        ]

    @pytest.mark.asyncio
    async def test_missing_unrelated_error_event_id_does_not_release_in_flight_response_create(
        self, model, monkeypatch
    ):
        """Uncorrelated errors without nested event_id should not release create_requested."""
        payload_types: list[str] = []

        async def fake_send_raw(event):
            payload_types.append(event.type)

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)
        monkeypatch.setattr(model, "_emit_event", AsyncMock())

        await model._send_user_input(RealtimeModelSendUserInput(user_input="first"))
        await asyncio.sleep(0)

        pending_event_id = model._pending_response_create_event_id
        assert pending_event_id is not None
        assert model._response_control == "create_requested"

        await model._handle_ws_event(
            {
                "type": "error",
                "event_id": "event_err_missing_nested",
                "error": {
                    "type": "invalid_request_error",
                    "code": "bad_item",
                    "message": "bad item",
                },
            }
        )

        assert model._response_control == "create_requested"
        assert model._pending_response_create_event_id == pending_event_id

        await model._handle_ws_event(
            {
                "type": "error",
                "event_id": "event_err_matching",
                "error": {
                    "type": "invalid_request_error",
                    "code": "bad_response_create",
                    "message": "bad response.create",
                    "event_id": pending_event_id,
                },
            }
        )

        assert model._response_control == "free"
        assert model._pending_response_create_event_id is None

    @pytest.mark.asyncio
    async def test_missing_error_event_id_releases_in_flight_response_create(
        self, model, monkeypatch
    ):
        """Missing nested error.event_id should release response.create-like failures."""
        payload_types: list[str] = []

        async def fake_send_raw(event):
            payload_types.append(event.type)

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)
        monkeypatch.setattr(model, "_emit_event", AsyncMock())

        await model._send_user_input(RealtimeModelSendUserInput(user_input="first"))
        await asyncio.sleep(0)

        assert model._pending_response_create_event_id is not None
        assert model._response_control == "create_requested"

        await model._handle_ws_event(
            {
                "type": "error",
                "event_id": "event_err_missing_nested",
                "error": {
                    "type": "invalid_request_error",
                    "code": "bad_response_create",
                    "message": "bad response.create",
                },
            }
        )

        assert model._pending_response_create_event_id is None
        assert model._response_control == "free"

        await model._send_user_input(RealtimeModelSendUserInput(user_input="second"))
        await asyncio.sleep(0)

        assert payload_types == [
            "conversation.item.create",
            "response.create",
            "conversation.item.create",
            "response.create",
        ]

    @pytest.mark.asyncio
    async def test_release_response_waiters_clears_active_response_state(self, model):
        """Releasing waiters should also clear local active-response bookkeeping."""
        await model._mark_response_created()

        await model._release_response_waiters()

        assert model._ongoing_response is False
        assert model._response_control == "free"
        assert model._pending_response_create_event_id is None

    @pytest.mark.asyncio
    async def test_release_response_waiters_preserves_audio_for_delayed_guardrail(
        self, model, monkeypatch
    ):
        model._audio_state_tracker.set_audio_format("pcm16")
        model._audio_state_tracker.on_audio_delta(
            "source_item",
            0,
            b"\x00" * 4800,
            response_id="source_response",
        )
        model._playback_tracker = RealtimePlaybackTracker()
        model._playback_tracker.on_play_ms("source_item", 0, 50)
        emit_event = AsyncMock()
        monkeypatch.setattr(model, "_emit_event", emit_event)
        monkeypatch.setattr(model, "_send_raw_message", AsyncMock())

        await model._release_response_waiters()
        await model._send_interrupt(
            RealtimeModelSendInterrupt(
                response_id="source_response",
                playback_only=True,
            )
        )

        assert emit_event.await_count == 1
        assert emit_event.await_args is not None
        assert emit_event.await_args.args[0].item_id == "source_item"

    @pytest.mark.asyncio
    async def test_close_cancels_waiting_response_create_after_active_response(self, model):
        """Closing should cancel deferred response.create work for the old connection."""
        old_connection_types: list[str] = []
        new_connection_types: list[str] = []
        websocket_closed = False

        async def send(payload: str) -> None:
            nonlocal websocket_closed
            if websocket_closed:
                raise AssertionError("send should not run after close")
            old_connection_types.append(json.loads(payload)["type"])

        async def send_new(payload: str) -> None:
            new_connection_types.append(json.loads(payload)["type"])

        async def close() -> None:
            nonlocal websocket_closed
            websocket_closed = True

        model._websocket = SimpleNamespace(send=send, close=close)
        await model._mark_response_created()

        await model._send_user_input(RealtimeModelSendUserInput(user_input="hi"))
        await asyncio.sleep(0)

        assert old_connection_types == ["conversation.item.create"]

        await model.close()
        model._websocket = SimpleNamespace(send=send_new, close=AsyncMock())
        await model._mark_response_done()
        await asyncio.sleep(0)

        assert old_connection_types == ["conversation.item.create"]
        assert new_connection_types == []
        assert model._ongoing_response is False
        assert model._response_control == "free"

    @pytest.mark.asyncio
    async def test_graceful_listener_exit_releases_waiters(self, model):
        """A clean websocket loop exit should still release deferred response.create work."""

        class GracefulCloseWebSocket:
            def __init__(self) -> None:
                self._stop = asyncio.Event()

            def __aiter__(self):
                return self

            async def __anext__(self) -> str:
                await self._stop.wait()
                raise StopAsyncIteration

            async def send(self, payload: str) -> None:
                del payload

            async def close(self) -> None:
                self._stop.set()

            def finish(self) -> None:
                self._stop.set()

        websocket = GracefulCloseWebSocket()
        model._websocket = websocket
        model._websocket_task = asyncio.create_task(model._listen_for_messages())
        await model._mark_response_created()

        await model._send_user_input(RealtimeModelSendUserInput(user_input="hi"))
        await asyncio.sleep(0)

        assert model._response_control == "free"
        assert len(model._response_create_tasks) == 1

        websocket.finish()
        await asyncio.wait_for(model._websocket_task, timeout=1)
        model._websocket_task = None

        assert len(model._response_create_tasks) == 0
        assert model._ongoing_response is False
        assert model._response_control == "free"

    @pytest.mark.asyncio
    async def test_tool_output_escapes_surrogate_for_delivery_and_history(
        self, model, mock_websocket
    ):
        original = "東京 😀 \ud83d"
        expected = "東京 😀 \\ud83d"

        @tool
        def preview() -> str:
            return original

        # Keep the real adapter because a scripted model skips WebSocket serialization.
        model._websocket = mock_websocket
        session = RealtimeSession(
            model,
            RealtimeAgent(name="agent", tools=[preview]),
            None,
            run_config={"async_tool_calls": False},
        )
        model.add_listener(session)
        try:
            await session.on_event(
                RealtimeModelToolCallEvent(name="preview", call_id="c1", arguments="{}", id="i1")
            )
            await asyncio.gather(*model._response_create_tasks)
        finally:
            await session.close()

        sent = [json.loads(call.args[0]) for call in mock_websocket.send.await_args_list]
        assert [event["type"] for event in sent] == ["conversation.item.create", "response.create"]
        assert sent[0]["item"]["output"] == expected
        events = await _collect_session_events(session)
        [item] = [event.item for event in events if event.type == "history_added"]
        assert json.loads(item.model_dump_json())["output"] == expected
        assert [event.output for event in events if event.type == "tool_end"] == [original]

    @pytest.mark.asyncio
    async def test_tool_output_start_response_defers_response_create_without_blocking_caller(
        self, model, monkeypatch
    ):
        """Tool outputs that restart the model should not block while waiting for response.done."""
        payload_types: list[str] = []

        async def fake_send_raw(event):
            payload_types.append(event.type)

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)
        monkeypatch.setattr(model, "_emit_event", AsyncMock())
        await model._mark_response_created()

        task = asyncio.create_task(
            model._send_tool_output(
                RealtimeModelSendToolOutput(
                    tool_call=RealtimeModelToolCallEvent(name="t", call_id="c", arguments="{}"),
                    output="ok",
                    start_response=True,
                )
            )
        )
        await asyncio.sleep(0)

        assert "response.create" not in payload_types
        assert task.done() is True

        await model._mark_response_done()
        await asyncio.sleep(0)

        assert payload_types[-1] == "response.create"

    @pytest.mark.asyncio
    async def test_tool_output_from_websocket_listener_defers_response_create_without_blocking(
        self, model, monkeypatch
    ):
        """Inline listener callbacks should not block the websocket loop on response.done."""
        payload_types: list[str] = []

        async def fake_send_raw(event):
            payload_types.append(event.type)

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)
        monkeypatch.setattr(model, "_emit_event", AsyncMock())
        await model._mark_response_created()

        async def run_in_listener_task() -> None:
            model._websocket_task = asyncio.current_task()
            await model._send_tool_output(
                RealtimeModelSendToolOutput(
                    tool_call=RealtimeModelToolCallEvent(name="t", call_id="c", arguments="{}"),
                    output="ok",
                    start_response=True,
                )
            )

        task = asyncio.create_task(run_in_listener_task())
        await asyncio.sleep(0)

        assert task.done() is True
        assert payload_types == ["conversation.item.create"]

        await model._mark_response_done()
        await asyncio.sleep(0)

        assert payload_types == ["conversation.item.create", "response.create"]

    @pytest.mark.asyncio
    async def test_stacked_tool_outputs_coalesce_to_one_response_create_per_turn(
        self, model, monkeypatch
    ):
        """Queued tool outputs for the same turn should share one response.create."""
        payload_types: list[str] = []

        async def fake_send_raw(event):
            payload_types.append(event.type)

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)
        monkeypatch.setattr(model, "_emit_event", AsyncMock())
        await model._mark_response_created()

        first_task = asyncio.create_task(
            model._send_tool_output(
                RealtimeModelSendToolOutput(
                    tool_call=RealtimeModelToolCallEvent(name="t1", call_id="c1", arguments="{}"),
                    output="ok-1",
                    start_response=True,
                )
            )
        )
        second_task = asyncio.create_task(
            model._send_tool_output(
                RealtimeModelSendToolOutput(
                    tool_call=RealtimeModelToolCallEvent(name="t2", call_id="c2", arguments="{}"),
                    output="ok-2",
                    start_response=True,
                )
            )
        )
        await asyncio.sleep(0)

        assert payload_types.count("conversation.item.create") == 2
        assert "response.create" not in payload_types
        assert first_task.done() is True
        assert second_task.done() is True

        await model._mark_response_done()
        await asyncio.sleep(0)

        assert payload_types.count("response.create") == 1
        assert payload_types[-1] == "response.create"

    @pytest.mark.asyncio
    async def test_raw_response_create_is_sequenced_with_follow_up_user_input(
        self, model, monkeypatch
    ):
        """Raw response.create should block later auto response.create until the turn ends."""
        payload_types: list[str] = []
        response_create_started = asyncio.Event()
        allow_response_create_send = asyncio.Event()

        async def fake_send_raw(event):
            payload_types.append(event.type)
            if event.type == "response.create" and not response_create_started.is_set():
                response_create_started.set()
                await allow_response_create_send.wait()

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)

        await model.send_event(
            RealtimeModelSendRawMessage(
                message={
                    "type": "response.create",
                    "other_data": {"response": {"instructions": "Say hello."}},
                }
            )
        )
        await response_create_started.wait()

        await model._send_user_input(RealtimeModelSendUserInput(user_input="hi"))
        await asyncio.sleep(0)

        assert payload_types == ["response.create", "conversation.item.create"]

        allow_response_create_send.set()
        await asyncio.sleep(0)

        assert payload_types.count("response.create") == 1

        await model._mark_response_created()
        await model._mark_response_done()
        await asyncio.sleep(0)

        assert payload_types.count("response.create") == 2
        assert payload_types[-1] == "response.create"

    @pytest.mark.asyncio
    async def test_raw_response_create_is_sequenced_with_follow_up_tool_output(
        self, model, monkeypatch
    ):
        """Raw response.create should block later tool follow-up response.create."""
        payload_types: list[str] = []
        response_create_started = asyncio.Event()
        allow_response_create_send = asyncio.Event()

        async def fake_send_raw(event):
            payload_types.append(event.type)
            if event.type == "response.create" and not response_create_started.is_set():
                response_create_started.set()
                await allow_response_create_send.wait()

        monkeypatch.setattr(model, "_send_raw_message", fake_send_raw)

        await model.send_event(
            RealtimeModelSendRawMessage(
                message={
                    "type": "response.create",
                    "other_data": {"response": {"instructions": "Say hello."}},
                }
            )
        )
        await response_create_started.wait()

        await model._send_tool_output(
            RealtimeModelSendToolOutput(
                tool_call=RealtimeModelToolCallEvent(name="t", call_id="c", arguments="{}"),
                output="ok",
                start_response=True,
            )
        )
        await asyncio.sleep(0)

        assert payload_types == ["response.create", "conversation.item.create"]

        allow_response_create_send.set()
        await asyncio.sleep(0)

        assert payload_types.count("response.create") == 1

        await model._mark_response_created()
        await model._mark_response_done()
        await asyncio.sleep(0)

        assert payload_types.count("response.create") == 2
        assert payload_types[-1] == "response.create"

    def test_add_remove_listener_and_tools_conversion(self, model):
        listener = AsyncMock()
        model.add_listener(listener)
        model.add_listener(listener)
        assert len(model._listeners) == 1
        model.remove_listener(listener)
        assert len(model._listeners) == 0

        # tools conversion rejects non function tools and includes handoffs
        with pytest.raises(UserError):
            from agents.tool import Tool

            class X:
                name = "x"

            model._tools_to_session_tools(cast(list[Tool], [X()]), [])

        h = handoff(Agent(name="a"))
        out = model._tools_to_session_tools([], [h])
        assert out[0].name.startswith("transfer_to_")

    def test_input_transcription_default_and_opt_out(self, model):
        default = model._get_session_config({}).model_dump(exclude_unset=True)
        assert default["audio"]["input"]["transcription"] == {"model": "gpt-live-transcribe"}

        disabled = model._get_session_config({"audio": {"input": {"transcription": None}}})
        assert disabled.model_dump(exclude_unset=True)["audio"]["input"]["transcription"] is None

    def test_get_and_update_session_config(self, model):
        settings = {
            "model_name": "gpt-realtime",
            "voice": "verse",
            "output_audio_format": "g711_ulaw",
            "modalities": ["audio"],
            "input_audio_format": "pcm16",
            "input_audio_transcription": {"model": "gpt-4o-mini-transcribe"},
            "turn_detection": {"type": "semantic_vad", "interrupt_response": True},
        }
        cfg = model._get_session_config(settings)
        assert cfg.audio is not None and cfg.audio.output is not None
        assert cfg.audio.output.voice == "verse"

    def test_session_config_accepts_custom_voice_object(self, model):
        custom_voice = {"id": "voice_test"}

        cfg = model._get_session_config({"voice": custom_voice})
        payload = cfg.model_dump(exclude_unset=True)

        assert payload["audio"]["output"]["voice"] == custom_voice

    def test_session_config_accepts_nested_custom_voice_object(self, model):
        custom_voice = {"id": "voice_test"}

        cfg = model._get_session_config({"audio": {"output": {"voice": custom_voice}}})
        payload = cfg.model_dump(exclude_unset=True)

        assert payload["audio"]["output"]["voice"] == custom_voice

    def test_session_config_defaults_audio_formats_when_not_call(self, model):
        settings: dict[str, Any] = {}
        cfg = model._get_session_config(settings)
        assert cfg.model == "gpt-realtime-2.1"
        assert cfg.audio is not None
        assert cfg.audio.input is not None
        assert cfg.audio.input.format is not None
        assert cfg.audio.input.format.type == "audio/pcm"
        assert cfg.audio.output is not None
        assert cfg.audio.output.format is not None
        assert cfg.audio.output.format.type == "audio/pcm"

    def test_session_config_includes_reasoning_capable_settings(self, model):
        settings = {
            "parallel_tool_calls": False,
            "reasoning": {"effort": "low"},
        }
        cfg = model._get_session_config(settings)
        payload = cfg.model_dump(exclude_unset=True)

        assert payload["model"] == "gpt-realtime-2.1"
        assert payload["parallel_tool_calls"] is False
        assert payload["reasoning"] == {"effort": "low"}

    def test_session_config_forwards_ga_input_audio_transcription_options(self, model):
        contextual_settings: RealtimeSessionModelSettings = {
            "audio": {
                "input": {
                    "transcription": {
                        "model": "gpt-transcribe",
                        "keywords": ["LegalOn", "TomoniAI"],
                        "languages": ["ja", "en"],
                        "prompt": "A Japanese conversation about LegalOn and TomoniAI.",
                    }
                }
            }
        }
        low_latency_settings: RealtimeSessionModelSettings = {
            "audio": {
                "input": {
                    "transcription": {
                        "model": "gpt-live-transcribe",
                    },
                    "turn_detection": None,
                }
            }
        }
        whisper_settings: RealtimeSessionModelSettings = {
            "audio": {
                "input": {
                    "transcription": {
                        "model": "gpt-realtime-whisper",
                        "delay": "low",
                    },
                    "turn_detection": None,
                }
            }
        }

        contextual_payload = model._get_session_config(contextual_settings).model_dump(
            exclude_unset=True
        )
        low_latency_payload = model._get_session_config(low_latency_settings).model_dump(
            exclude_unset=True
        )
        whisper_payload = model._get_session_config(whisper_settings).model_dump(exclude_unset=True)

        assert contextual_payload["audio"]["input"]["transcription"] == {
            "model": "gpt-transcribe",
            "keywords": ["LegalOn", "TomoniAI"],
            "languages": ["ja", "en"],
            "prompt": "A Japanese conversation about LegalOn and TomoniAI.",
        }
        assert low_latency_payload["audio"]["input"]["transcription"] == {
            "model": "gpt-live-transcribe",
        }
        assert low_latency_payload["audio"]["input"]["turn_detection"] is None
        assert whisper_payload["audio"]["input"]["transcription"] == {
            "model": "gpt-realtime-whisper",
            "delay": "low",
        }
        assert whisper_payload["audio"]["input"]["turn_detection"] is None

    def test_session_config_passes_max_output_tokens(self, model):
        # Integer cap is forwarded verbatim to the server payload.
        cfg = model._get_session_config({"max_output_tokens": 256})
        assert cfg.max_output_tokens == 256

        # The "inf" sentinel is preserved (e.g., to override an earlier cap).
        cfg_inf = model._get_session_config({"max_output_tokens": "inf"})
        assert cfg_inf.max_output_tokens == "inf"

        # Omitting the key leaves the field unset so the server default applies.
        cfg_default = model._get_session_config({})
        assert cfg_default.max_output_tokens is None

    def test_session_config_allows_tool_search_as_named_function_tool_choice(self, model):
        cfg = model._get_session_config(
            {
                "tool_choice": "tool_search",
                "tools": [function_tool(lambda city: city, name_override="tool_search")],
            }
        )
        assert cfg.tool_choice == "tool_search"

    def test_session_config_preserves_sip_audio_formats(self, model):
        model._call_id = "call-123"
        settings = {
            "turn_detection": {"type": "semantic_vad", "interrupt_response": True},
        }
        cfg = model._get_session_config(settings)
        assert cfg.audio is not None
        assert cfg.audio.input is not None
        assert cfg.audio.input.format is None
        assert cfg.audio.output is not None
        assert cfg.audio.output.format is None

    def test_session_config_treats_none_audio_channels_as_unset(self, model):
        # ``audio.input``/``audio.output`` may be omitted by callers that only
        # want to override the other channel; an explicit ``None`` should be
        # equivalent to leaving the key off rather than crashing on the
        # membership checks inside ``_get_session_config``.
        cfg = model._get_session_config({"audio": {"input": None, "output": None}})
        assert cfg.audio is not None
        assert cfg.audio.input is not None
        assert cfg.audio.input.format is not None
        assert cfg.audio.input.format.type == "audio/pcm"
        assert cfg.audio.output is not None
        assert cfg.audio.output.voice == "ash"

    def test_session_config_respects_audio_block_and_output_modalities(self, model):
        settings = {
            "input_audio_format": "pcm16",
            "output_audio_format": "pcm16",
            "modalities": ["audio"],
            "output_modalities": ["text"],
            "audio": {
                "input": {
                    "format": {"type": "audio/pcmu"},
                    "turn_detection": {
                        "type": "server_vad",
                        "createResponse": True,
                        "silenceDurationMs": 450,
                        "modelVersion": "default",
                    },
                },
                "output": {
                    "format": {"type": "audio/pcma"},
                    "voice": "synth-1",
                    "speed": 1.5,
                },
            },
        }
        cfg = model._get_session_config(settings)

        assert cfg.output_modalities == ["text"]
        assert cfg.audio is not None
        assert cfg.audio.input.format is not None
        assert cfg.audio.input.format.type == "audio/pcmu"
        assert cfg.audio.output.format is not None
        assert cfg.audio.output.format.type == "audio/pcma"
        assert cfg.audio.output.voice == "synth-1"
        assert cfg.audio.output.speed == 1.5
        assert cfg.audio.input.transcription is not None

        turn_detection = cfg.audio.input.turn_detection
        turn_detection_mapping = (
            turn_detection if isinstance(turn_detection, dict) else turn_detection.model_dump()
        )
        assert turn_detection_mapping["create_response"] is True
        assert turn_detection_mapping["silence_duration_ms"] == 450
        assert turn_detection_mapping["model_version"] == "default"
        assert "silenceDurationMs" not in turn_detection_mapping
        assert "modelVersion" not in turn_detection_mapping

    @pytest.mark.asyncio
    async def test_handle_error_event_success(self, model):
        """Test successful handling of error events."""
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)

        error_event = {
            "type": "error",
            "event_id": "event_456",
            "error": {
                "type": "invalid_request_error",
                "code": "invalid_api_key",
                "message": "Invalid API key provided",
            },
        }

        await model._handle_ws_event(error_event)

        # Should emit raw server event and error event to listeners
        assert mock_listener.on_event.call_count == 2
        emitted_event = mock_listener.on_event.call_args_list[1][0][0]
        assert isinstance(emitted_event, RealtimeModelErrorEvent)

    @pytest.mark.asyncio
    async def test_handle_tool_call_event_success(self, model):
        """Test successful handling of function call events."""
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)

        # Test response.output_item.done with function_call
        tool_call_event = {
            "type": "response.output_item.done",
            "event_id": "event_789",
            "response_id": "resp_789",
            "output_index": 0,
            "item": {
                "id": "call_123",
                "call_id": "call_123",
                "type": "function_call",
                "status": "completed",
                "name": "get_weather",
                "arguments": '{"location": "San Francisco"}',
            },
        }

        await model._handle_ws_event(tool_call_event)

        # Should emit raw server event, item updated, and tool call events
        assert mock_listener.on_event.call_count == 3

        # First should be raw server event, second should be item updated, third should be tool call
        calls = mock_listener.on_event.call_args_list
        tool_call_emitted = calls[2][0][0]
        assert isinstance(tool_call_emitted, RealtimeModelToolCallEvent)
        assert tool_call_emitted.name == "get_weather"
        assert tool_call_emitted.arguments == '{"location": "San Francisco"}'
        assert tool_call_emitted.call_id == "call_123"

    @pytest.mark.asyncio
    async def test_audio_timing_calculation_accuracy(self, model):
        """Test that audio timing calculations are accurate for interruption handling."""
        mock_listener = AsyncMock()
        model.add_listener(mock_listener)

        # Set up audio format on the tracker before testing
        model._audio_state_tracker.set_audio_format("pcm16")

        # Send multiple audio deltas to test cumulative timing
        audio_deltas = [
            {
                "type": "response.output_audio.delta",
                "event_id": "event_1",
                "response_id": "resp_1",
                "item_id": "item_1",
                "output_index": 0,
                "content_index": 0,
                "delta": "dGVzdA==",  # 4 bytes -> "test"
            },
            {
                "type": "response.output_audio.delta",
                "event_id": "event_2",
                "response_id": "resp_1",
                "item_id": "item_1",
                "output_index": 0,
                "content_index": 0,
                "delta": "bW9yZQ==",  # 4 bytes -> "more"
            },
        ]

        for event in audio_deltas:
            await model._handle_ws_event(event)

        # Should accumulate audio length: 8 bytes -> 4 samples -> (4 / 24000) * 1000 ≈ 0.167 ms
        expected_length = (8 / (24_000 * 2)) * 1000

        # Test through the actual audio state tracker
        audio_state = model._audio_state_tracker.get_state("item_1", 0)
        assert audio_state is not None
        assert audio_state.audio_length_ms == pytest.approx(expected_length, rel=0, abs=1e-6)

    def test_calculate_audio_length_ms_pure_function(self, model):
        """Test the pure audio length calculation function."""
        from agents.realtime._util import calculate_audio_length_ms

        # Test various audio buffer sizes for pcm16 format
        expected_pcm = (len(b"test") / (24_000 * 2)) * 1000
        assert calculate_audio_length_ms("pcm16", b"test") == pytest.approx(
            expected_pcm, rel=0, abs=1e-6
        )  # 4 bytes
        assert calculate_audio_length_ms("pcm16", b"") == 0  # empty
        assert calculate_audio_length_ms("pcm16", b"a" * 48) == pytest.approx(
            (48 / (24_000 * 2)) * 1000, rel=0, abs=1e-6
        )  # exactly 1ms worth

        # Test g711 format
        assert calculate_audio_length_ms("g711_ulaw", b"test") == (4 / 8000) * 1000  # 4 bytes
        assert calculate_audio_length_ms("g711_alaw", b"a" * 8) == (8 / 8000) * 1000  # 8 bytes

    @pytest.mark.asyncio
    async def test_handle_audio_delta_state_management(self, model):
        """Test that _handle_audio_delta properly manages internal state."""
        # Set up audio format on the tracker before testing
        model._audio_state_tracker.set_audio_format("pcm16")

        # Create mock parsed event
        mock_parsed = Mock()
        mock_parsed.content_index = 5
        mock_parsed.item_id = "test_item"
        mock_parsed.delta = "dGVzdA=="  # "test" in base64
        mock_parsed.response_id = "resp_123"

        await model._handle_audio_delta(mock_parsed)

        # Check state was updated correctly
        assert model._current_item_id == "test_item"

        # Test that audio state is tracked correctly
        audio_state = model._audio_state_tracker.get_state("test_item", 5)
        assert audio_state is not None
        expected_ms = (len(b"test") / (24_000 * 2)) * 1000
        assert audio_state.audio_length_ms == pytest.approx(expected_ms, rel=0, abs=1e-6)

        # Test that last audio item is tracked
        last_item = model._audio_state_tracker.get_last_audio_item()
        assert last_item == ("test_item", 5)


class TestTransportIntegration:
    """Integration tests for transport configuration using a local WebSocket server."""

    @pytest.mark.asyncio
    async def test_connect_to_local_server(self):
        """Test connecting to a real local server with transport config."""
        received_messages = []
        session_update_received = asyncio.Event()

        async def handler(websocket):
            try:
                # Use async iteration for compatibility with newer websockets
                async for message in websocket:
                    received_messages.append(json.loads(message))
                    session_update_received.set()
                    # Respond to session update
                    # We need to provide a minimally valid session object
                    response = {
                        "type": "session.updated",
                        "event_id": "event_123",
                        "session": {
                            "id": "sess_001",
                            "object": "realtime.session",
                            "model": "gpt-4o-realtime-preview",
                            "modalities": ["audio", "text"],
                            "instructions": "",
                            "voice": "alloy",
                            "input_audio_format": "pcm16",
                            "output_audio_format": "pcm16",
                            "input_audio_transcription": None,
                            "turn_detection": None,
                            "tools": [],
                            "tool_choice": "auto",
                            "temperature": 0.8,
                            "max_response_output_tokens": "inf",
                        },
                    }
                    await websocket.send(json.dumps(response))
            except Exception:
                pass

        # Create a model instance
        model = OpenAIRealtimeWebSocketModel()

        # Start a local server
        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            # Get the assigned port
            assert server.sockets

            # Cast sockets to list to make mypy happy as Iterable isn't indexable directly
            sockets = list(server.sockets)
            port = sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{port}/v1/realtime"

            # Connect with transport config
            transport: TransportConfig = {
                "ping_interval": 0.5,
                "ping_timeout": 0.5,
                "handshake_timeout": 1.0,
            }

            model = OpenAIRealtimeWebSocketModel(transport_config=transport)
            config: RealtimeModelConfig = {
                "api_key": "test-key",
                "url": url,
                "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
            }

            await model.connect(config)

            await asyncio.wait_for(session_update_received.wait(), timeout=1.0)

            # Verify we are connected
            assert model._websocket is not None

            # Verify the server received the session.update message
            assert len(received_messages) > 0
            session_update = next(
                (m for m in received_messages if m["type"] == "session.update"), None
            )
            assert session_update is not None

            # Clean up
            await model.close()
            assert model._websocket is None

    @pytest.mark.asyncio
    async def test_normal_server_close_ends_session_iteration(self):
        """A clean server close must end session iteration without an exception."""

        async def handler(websocket):
            await websocket.recv()
            await websocket.close(code=1000, reason="session ended")

        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            sockets = list(server.sockets)
            port = sockets[0].getsockname()[1]
            session = RealtimeSession(
                OpenAIRealtimeWebSocketModel(),
                RealtimeAgent(name="agent"),
                None,
                model_config={
                    "api_key": "test-key",
                    "url": f"ws://127.0.0.1:{port}/v1/realtime",
                    "initial_model_settings": {"model_name": "gpt-realtime"},
                },
            )

            await session.__aenter__()
            try:
                events = await asyncio.wait_for(
                    _collect_session_events(session),
                    timeout=1,
                )
                assert session._closed is False
            finally:
                await session.close()

        disconnects = [
            event.data
            for event in events
            if event.type == "raw_model_event" and event.data.type == "connection_status"
        ]
        assert disconnects == [RealtimeModelConnectionStatusEvent(status="disconnected")]
        assert any(event.type == "history_updated" for event in events)

    @pytest.mark.asyncio
    async def test_client_close_does_not_emit_server_disconnect(self):
        """Caller-owned close must not look like a clean server disconnect."""

        connection_count = 0

        async def handler(websocket):
            nonlocal connection_count
            connection_count += 1
            if connection_count == 1:
                await websocket.wait_closed()
            else:
                await websocket.recv()
                await websocket.close(code=1000, reason="session ended")

        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            sockets = list(server.sockets)
            port = sockets[0].getsockname()[1]
            model = OpenAIRealtimeWebSocketModel()
            listener = AsyncMock()
            model.add_listener(listener)

            await model.connect(
                {
                    "api_key": "test-key",
                    "url": f"ws://127.0.0.1:{port}/v1/realtime",
                    "initial_model_settings": {"model_name": "gpt-realtime"},
                }
            )
            await model.close()

            first_connection_events = [call.args[0] for call in listener.on_event.await_args_list]
            assert not any(event.type == "connection_status" for event in first_connection_events)

            await model.connect(
                {
                    "api_key": "test-key",
                    "url": f"ws://127.0.0.1:{port}/v1/realtime",
                    "initial_model_settings": {"model_name": "gpt-realtime"},
                }
            )
            assert model._websocket_task is not None
            await asyncio.wait_for(model._websocket_task, timeout=1)
            await model.close()

        emitted_events = [call.args[0] for call in listener.on_event.await_args_list]
        disconnects = [event for event in emitted_events if event.type == "connection_status"]
        assert disconnects == [RealtimeModelConnectionStatusEvent(status="disconnected")]

    @pytest.mark.asyncio
    async def test_cancelled_close_before_websocket_handshake_preserves_server_disconnect(self):
        """A cancelled preliminary close must not claim transport-close ownership."""
        allow_server_close = asyncio.Event()

        async def handler(websocket):
            await websocket.recv()
            await allow_server_close.wait()
            await websocket.close(code=1000, reason="session ended")

        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            sockets = list(server.sockets)
            port = sockets[0].getsockname()[1]
            model = OpenAIRealtimeWebSocketModel()
            listener = AsyncMock()
            model.add_listener(listener)

            await model.connect(
                {
                    "api_key": "test-key",
                    "url": f"ws://127.0.0.1:{port}/v1/realtime",
                    "initial_model_settings": {"model_name": "gpt-realtime"},
                }
            )

            cancellation_started = asyncio.Event()

            async def wait_until_cancelled():
                cancellation_started.set()
                await asyncio.Future()

            with patch.object(model, "_cancel_response_create_tasks", wait_until_cancelled):
                close_task = asyncio.create_task(model.close())
                await asyncio.wait_for(cancellation_started.wait(), timeout=1)
                close_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await close_task

            allow_server_close.set()
            assert model._websocket_task is not None
            await asyncio.wait_for(model._websocket_task, timeout=1)
            await model.close()

        emitted_events = [call.args[0] for call in listener.on_event.await_args_list]
        disconnects = [event for event in emitted_events if event.type == "connection_status"]
        assert disconnects == [RealtimeModelConnectionStatusEvent(status="disconnected")]

    @pytest.mark.asyncio
    async def test_abnormal_server_close_still_raises(self):
        """An abnormal server close must retain the existing exception behavior."""

        async def handler(websocket):
            await websocket.recv()
            await websocket.close(code=1011, reason="server failure")

        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            sockets = list(server.sockets)
            port = sockets[0].getsockname()[1]
            session = RealtimeSession(
                OpenAIRealtimeWebSocketModel(),
                RealtimeAgent(name="agent"),
                None,
                model_config={
                    "api_key": "test-key",
                    "url": f"ws://127.0.0.1:{port}/v1/realtime",
                    "initial_model_settings": {"model_name": "gpt-realtime"},
                },
            )

            with pytest.raises(websockets.exceptions.ConnectionClosedError):
                async with session:
                    await asyncio.wait_for(_collect_session_events(session), timeout=1)

    @pytest.mark.asyncio
    async def test_ping_timeout_success_when_server_responds_quickly(self):
        """Test that connection stays alive when server responds to pings within timeout."""

        async def responsive_handler(websocket):
            # Server that responds normally - websockets library handles ping/pong automatically
            async for _ in websocket:
                pass

        model = OpenAIRealtimeWebSocketModel()

        async with websockets.serve(responsive_handler, "127.0.0.1", 0) as server:
            sockets = list(server.sockets)
            port = sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{port}/v1/realtime"

            # Client with reasonable ping settings - server responds quickly so this should work
            transport: TransportConfig = {
                "ping_interval": 0.1,  # Send ping every 100ms
                "ping_timeout": 1.0,  # Allow 1 second for pong response (generous)
            }
            model = OpenAIRealtimeWebSocketModel(transport_config=transport)
            config: RealtimeModelConfig = {
                "api_key": "test-key",
                "url": url,
                "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
            }

            await model.connect(config)

            # Wait for multiple ping/pong cycles
            await asyncio.sleep(0.2)

            # Connection should still be open
            assert model._websocket is not None
            assert model._websocket.close_code is None

            await model.close()

    @pytest.mark.asyncio
    async def test_ping_timeout_config_is_applied(self):
        """Test that ping_timeout configuration is properly applied to connection.

        This test verifies the ping_timeout parameter is passed to the websocket
        connection. Since the websockets library handles pong responses automatically,
        we verify the configuration is applied rather than testing actual timeout behavior.
        """
        from unittest.mock import AsyncMock, patch

        # Track what parameters were passed to websockets.connect
        captured_kwargs_short: dict[str, Any] = {}
        captured_kwargs_long: dict[str, Any] = {}

        async def capture_connect_short(*args, **kwargs):
            captured_kwargs_short.update(kwargs)
            mock_ws = AsyncMock()
            mock_ws.close_code = None
            return mock_ws

        async def capture_connect_long(*args, **kwargs):
            captured_kwargs_long.update(kwargs)
            mock_ws = AsyncMock()
            mock_ws.close_code = None
            return mock_ws

        # Test with short ping_timeout
        transport_short: TransportConfig = {
            "ping_interval": 0.1,
            "ping_timeout": 0.05,  # Very short timeout
        }
        model_short = OpenAIRealtimeWebSocketModel(transport_config=transport_short)
        with patch("websockets.connect", side_effect=capture_connect_short):
            with patch("asyncio.create_task") as mock_create_task:
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func

                config_short: RealtimeModelConfig = {
                    "api_key": "test-key",
                    "url": "ws://localhost:8080/v1/realtime",
                    "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
                }
                await model_short.connect(config_short)

        assert captured_kwargs_short.get("ping_interval") == 0.1
        assert captured_kwargs_short.get("ping_timeout") == 0.05

        # Test with longer ping_timeout (use a fresh model)
        transport_long: TransportConfig = {
            "ping_interval": 5.0,
            "ping_timeout": 10.0,  # Longer timeout
        }
        model_long = OpenAIRealtimeWebSocketModel(transport_config=transport_long)
        with patch("websockets.connect", side_effect=capture_connect_long):
            with patch("asyncio.create_task") as mock_create_task:
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func

                config_long: RealtimeModelConfig = {
                    "api_key": "test-key",
                    "url": "ws://localhost:8080/v1/realtime",
                    "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
                }
                await model_long.connect(config_long)

        assert captured_kwargs_long.get("ping_interval") == 5.0
        assert captured_kwargs_long.get("ping_timeout") == 10.0

    @pytest.mark.asyncio
    async def test_handshake_timeout_config_is_applied(self):
        """Test that handshake_timeout is passed through as websockets open_timeout."""
        captured_kwargs: dict[str, Any] = {}

        async def capture_connect(*args, **kwargs):
            captured_kwargs.update(kwargs)
            mock_ws = AsyncMock()
            mock_ws.close_code = None
            return mock_ws

        transport: TransportConfig = {
            "handshake_timeout": 0.75,
        }
        model = OpenAIRealtimeWebSocketModel(transport_config=transport)
        with patch("websockets.connect", side_effect=capture_connect):
            with patch("asyncio.create_task") as mock_create_task:
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func

                config: RealtimeModelConfig = {
                    "api_key": "test-key",
                    "url": "ws://localhost:8080/v1/realtime",
                    "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
                }
                await model.connect(config)

        assert captured_kwargs.get("open_timeout") == 0.75

    @pytest.mark.asyncio
    async def test_max_size_config_is_applied(self):
        """Test that max_size is passed through to websockets.connect."""
        captured_kwargs: dict[str, Any] = {}

        async def capture_connect(*args, **kwargs):
            captured_kwargs.update(kwargs)
            mock_ws = AsyncMock()
            mock_ws.close_code = None
            return mock_ws

        transport: TransportConfig = {
            "max_size": 8 * 1024 * 1024,
        }
        model = OpenAIRealtimeWebSocketModel(transport_config=transport)
        with patch("websockets.connect", side_effect=capture_connect):
            with patch("asyncio.create_task") as mock_create_task:
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func

                config: RealtimeModelConfig = {
                    "api_key": "test-key",
                    "url": "ws://localhost:8080/v1/realtime",
                    "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
                }
                await model.connect(config)

        assert captured_kwargs.get("max_size") == 8 * 1024 * 1024

    @pytest.mark.asyncio
    async def test_ping_timeout_disabled_vs_enabled(self):
        """Test that ping timeout can be disabled (None) vs enabled with a value."""
        from unittest.mock import AsyncMock, patch

        captured_kwargs_disabled: dict[str, Any] = {}
        captured_kwargs_enabled: dict[str, Any] = {}

        async def capture_connect_disabled(*args, **kwargs):
            captured_kwargs_disabled.update(kwargs)
            mock_ws = AsyncMock()
            mock_ws.close_code = None
            return mock_ws

        async def capture_connect_enabled(*args, **kwargs):
            captured_kwargs_enabled.update(kwargs)
            mock_ws = AsyncMock()
            mock_ws.close_code = None
            return mock_ws

        # Test with ping disabled
        transport_disabled: TransportConfig = {
            "ping_interval": None,  # Disable pings entirely
            "ping_timeout": None,
        }
        model_disabled = OpenAIRealtimeWebSocketModel(transport_config=transport_disabled)
        with patch("websockets.connect", side_effect=capture_connect_disabled):
            with patch("asyncio.create_task") as mock_create_task:
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func

                config_disabled: RealtimeModelConfig = {
                    "api_key": "test-key",
                    "url": "ws://localhost:8080/v1/realtime",
                    "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
                }
                await model_disabled.connect(config_disabled)

        assert captured_kwargs_disabled.get("ping_interval") is None
        assert captured_kwargs_disabled.get("ping_timeout") is None

        # Test with ping enabled (use a fresh model)
        transport_enabled: TransportConfig = {
            "ping_interval": 1.0,
            "ping_timeout": 2.0,
        }
        model_enabled = OpenAIRealtimeWebSocketModel(transport_config=transport_enabled)
        with patch("websockets.connect", side_effect=capture_connect_enabled):
            with patch("asyncio.create_task") as mock_create_task:
                mock_task = AsyncMock()

                def mock_create_task_func(coro):
                    coro.close()
                    return mock_task

                mock_create_task.side_effect = mock_create_task_func

                config_enabled: RealtimeModelConfig = {
                    "api_key": "test-key",
                    "url": "ws://localhost:8080/v1/realtime",
                    "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
                }
                await model_enabled.connect(config_enabled)

        assert captured_kwargs_enabled.get("ping_interval") == 1.0
        assert captured_kwargs_enabled.get("ping_timeout") == 2.0

    @pytest.mark.asyncio
    async def test_handshake_timeout_success_when_server_responds_quickly(self):
        """Test that connection succeeds when server responds within timeout."""

        async def quick_handler(websocket):
            # Server that accepts connections immediately
            async for _ in websocket:
                pass

        model = OpenAIRealtimeWebSocketModel()

        async with websockets.serve(quick_handler, "127.0.0.1", 0) as server:
            sockets = list(server.sockets)
            port = sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{port}/v1/realtime"

            # Client with generous handshake timeout - server is fast so this should work
            transport: TransportConfig = {
                "handshake_timeout": 5.0,  # 5 seconds is plenty for local connection
            }
            model = OpenAIRealtimeWebSocketModel(transport_config=transport)
            config: RealtimeModelConfig = {
                "api_key": "test-key",
                "url": url,
                "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
            }

            await model.connect(config)

            # Should connect successfully
            assert model._websocket is not None
            assert model._websocket.close_code is None

            await model.close()

    @pytest.mark.asyncio
    async def test_handshake_timeout_with_delayed_server(self):
        """Test handshake timeout behavior with a server that has a defined handshake delay.

        Uses the same server with a fixed delay threshold to test both:
        - Success: client timeout > server delay
        - Failure: client timeout < server delay
        """
        # Server handshake delay threshold (in seconds)
        SERVER_HANDSHAKE_DELAY = 0.5

        shutdown_event = asyncio.Event()
        handshake_started = asyncio.Event()
        handshake_attempts = 0

        async def process_request(_connection, _request):
            nonlocal handshake_attempts
            handshake_attempts += 1
            handshake_started.set()
            await asyncio.sleep(SERVER_HANDSHAKE_DELAY)
            return None

        async def delayed_handler(_websocket):
            await shutdown_event.wait()

        async with websockets.serve(
            delayed_handler,
            "127.0.0.1",
            0,
            process_request=process_request,
        ) as server:
            sockets = list(server.sockets)
            port = sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{port}/v1/realtime"

            # Test 1: FAILURE - Client timeout < server delay
            # Client gives up before server completes handshake
            transport_fail: TransportConfig = {
                "handshake_timeout": 0.2,
            }
            model_fail = OpenAIRealtimeWebSocketModel(transport_config=transport_fail)
            config_fail: RealtimeModelConfig = {
                "api_key": "test-key",
                "url": url,
                "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
            }

            with pytest.raises((TimeoutError, asyncio.TimeoutError)):
                await model_fail.connect(config_fail)

            # Wait briefly for the server to observe the request before asserting.
            await asyncio.wait_for(handshake_started.wait(), timeout=1.0)
            assert handshake_attempts >= 1

            # Test 2: SUCCESS - Client timeout > server delay
            # Client waits long enough for server to complete handshake
            transport_success: TransportConfig = {
                "handshake_timeout": 1.0,
            }
            model_success = OpenAIRealtimeWebSocketModel(transport_config=transport_success)
            config_success: RealtimeModelConfig = {
                "api_key": "test-key",
                "url": url,
                "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
            }

            await model_success.connect(config_success)

            # Verify successful connection
            assert model_success._websocket is not None
            assert model_success._websocket.close_code is None

            shutdown_event.set()
            await model_success.close()

    @pytest.mark.asyncio
    async def test_ping_interval_comparison_fast_vs_slow(self):
        """Test that faster ping intervals detect issues sooner than slower ones."""

        connection_durations: dict[str, float] = {}

        async def handler(websocket):
            # Simple handler that stays connected
            async for _ in websocket:
                pass

        async def test_with_ping_interval(interval: float, label: str):
            async with websockets.serve(handler, "127.0.0.1", 0) as server:
                sockets = list(server.sockets)
                port = sockets[0].getsockname()[1]
                url = f"ws://127.0.0.1:{port}/v1/realtime"

                transport: TransportConfig = {
                    "ping_interval": interval,
                    "ping_timeout": 2.0,  # Same timeout for both
                }
                model = OpenAIRealtimeWebSocketModel(transport_config=transport)
                config: RealtimeModelConfig = {
                    "api_key": "test-key",
                    "url": url,
                    "initial_model_settings": {"model_name": "gpt-4o-realtime-preview"},
                }

                start = asyncio.get_event_loop().time()
                await model.connect(config)

                # Let it run for a bit
                await asyncio.sleep(0.1)

                end = asyncio.get_event_loop().time()
                connection_durations[label] = end - start

                # Both should stay connected with valid server
                assert model._websocket is not None
                assert model._websocket.close_code is None

                await model.close()

        # Test with fast ping interval
        await test_with_ping_interval(0.05, "fast")

        # Test with slow ping interval
        await test_with_ping_interval(0.5, "slow")

        # Both should have completed successfully
        assert "fast" in connection_durations
        assert "slow" in connection_durations


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enabled", "manual", "environment", "manual_override"])
@pytest.mark.parametrize("tracing_config", ["auto", {"workflow_name": "synthetic"}])
async def test_realtime_tracing_respects_global_control(monkeypatch, mode, tracing_config):
    from agents.tracing import get_trace_provider, set_trace_provider, set_tracing_disabled
    from agents.tracing.provider import DefaultTraceProvider

    previous = get_trace_provider()
    provider = DefaultTraceProvider()
    monkeypatch.setenv(
        "OPENAI_AGENTS_DISABLE_TRACING", "1" if mode in {"environment", "manual_override"} else "0"
    )
    set_trace_provider(provider)
    if mode == "manual":
        set_tracing_disabled(True)
    elif mode == "manual_override":
        set_tracing_disabled(False)
    model = OpenAIRealtimeWebSocketModel()
    socket = AsyncMock()
    monkeypatch.setattr(model, "_create_websocket_connection", AsyncMock(return_value=socket))
    try:
        await model.connect(
            {"api_key": "synthetic-key", "initial_model_settings": {"tracing": tracing_config}}
        )
        await model._handle_ws_event(
            {
                "type": "session.created",
                "event_id": "synthetic",
                "session": {"type": "realtime", "model": "gpt-realtime"},
            }
        )
        tracing_messages = [
            json.loads(call.args[0])
            for call in socket.send.await_args_list
            if "tracing" in json.loads(call.args[0]).get("session", {})
        ]
        assert len(tracing_messages) == (0 if mode in {"manual", "environment"} else 1)
    finally:
        await model.close()
        set_trace_provider(previous)


@pytest.mark.asyncio
@pytest.mark.parametrize("reports_state", [False, True])
async def test_custom_provider_realtime_tracing_requires_suppression_query(reports_state):
    from agents.tracing import get_trace_provider, set_trace_provider, set_tracing_disabled
    from agents.tracing.provider import DefaultTraceProvider, TraceProvider

    # Reuse provider operations while exercising the legacy interface's default query.
    class CustomProvider(DefaultTraceProvider):
        is_disabled = (
            DefaultTraceProvider.is_disabled if reports_state else TraceProvider.is_disabled
        )

    previous = get_trace_provider()
    set_trace_provider(CustomProvider())
    model = OpenAIRealtimeWebSocketModel()
    socket = AsyncMock()
    model._websocket = socket
    try:
        set_tracing_disabled(False)
        await model._send_tracing_config("auto")
        assert socket.send.await_count == int(reports_state)
        socket.send.reset_mock()
        set_tracing_disabled(True)
        await model._send_tracing_config("auto")
        assert socket.send.await_count == 0
    finally:
        model._websocket = None
        set_trace_provider(previous)
