"""Exercise real handshake parsing with inert socket acquisition.

Scripted models bypass the provider handshake and cannot test traceback ownership,
typed transport failures, cancellation, or the parser's exception/response cycle.
"""

from __future__ import annotations

import asyncio
import json
import ssl
from contextlib import asynccontextmanager
from types import MethodType, SimpleNamespace
from typing import Any

import httpx2
import pytest
from openai import AsyncAzureOpenAI, AsyncOpenAI
from openai.types.responses import Response
from websockets.asyncio.client import ClientConnection, connect
from websockets.client import ClientProtocol
from websockets.exceptions import (
    InvalidHeaderValue,
    InvalidMessage,
    InvalidProxy,
    InvalidStatus,
    InvalidURI,
)
from websockets.uri import parse_uri

from agents import ModelSettings, ModelTracing
from agents.models.openai_responses import OpenAIResponsesWSModel
from agents.realtime.openai_realtime import OpenAIRealtimeWebSocketModel

pytestmark = pytest.mark.allow_call_model_methods
_LABEL = "SYNTHETIC_WEBSOCKET_LABEL"


@pytest.fixture
async def client():
    async with AsyncOpenAI(
        api_key=_LABEL, timeout=None, http_client=httpx2.AsyncClient(trust_env=False)
    ) as value:
        yield value


class _Handshake:
    def __init__(self, mode: str):
        self.mode = mode
        self.protocol = ClientProtocol(parse_uri("wss://example.invalid/synthetic"))
        self.transport = SimpleNamespace(abort=lambda: None)
        self.response_rcvd = asyncio.get_running_loop().create_future()
        self.response_rcvd.set_result(None)
        self.connection_lost_waiter = asyncio.get_running_loop().create_future()
        self.reached = asyncio.Event()
        self.cancellation: asyncio.CancelledError | None = None
        self.handshake = MethodType(ClientConnection.handshake, self)

    @asynccontextmanager
    async def send_context(self, **kwargs):
        yield
        if self.mode == "status":
            self.protocol.receive_data(
                b"HTTP/1.1 503 Synthetic unavailable\r\nRetry-After: 1\r\nContent-Length: 0\r\n\r\n"
            )
        elif self.mode == "eof":
            self.protocol.receive_eof()
        elif self.mode == "malformed":
            self.protocol.receive_data(b"SYNTHETIC malformed status\r\n\r\n")
        else:
            self.reached.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as error:
                self.cancellation = error
                raise


def _replace_acquisition(monkeypatch, acquire):
    # websockets renamed this internal TCP boundary within the supported 15-17 range.
    method = (
        "open_tcp_connection" if hasattr(connect, "open_tcp_connection") else "create_connection"
    )
    monkeypatch.setattr(connect, method, acquire)


async def _call(surface: str, client: AsyncOpenAI, sessions: list[Any]) -> None:
    if surface == "responses":
        await OpenAIResponsesWSModel("synthetic-model", client).get_response(
            system_instructions=None,
            input="hello",
            model_settings=ModelSettings(extra_headers={"Authorization": f"Bearer {_LABEL}"}),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
        )
    elif surface == "tts":
        pytest.importorskip("numpy")
        from agents.voice import OpenAIVoiceModelProvider, TTSModelSettings

        model = OpenAIVoiceModelProvider(openai_client=client).get_tts_model(None)
        _ = [chunk async for chunk in model.run("hello", TTSModelSettings())]
    elif surface == "realtime":
        await OpenAIRealtimeWebSocketModel().connect({"api_key": _LABEL})
    else:
        pytest.importorskip("numpy")
        from agents.voice import OpenAISTTModel, StreamedAudioInput, STTModelSettings

        session = await OpenAISTTModel("synthetic-model", client).create_session(
            StreamedAudioInput(), STTModelSettings(), False, False
        )
        sessions.append(session)
        _ = [turn async for turn in session.transcribe_turns()]


def _errors(error: BaseException):
    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending.extend(
            value for value in (current.__cause__, current.__context__) if value is not None
        )


def _contains_label(value: Any, seen: set[int]) -> bool:
    if type(value) is str:
        return _LABEL in value
    if type(value) is bytes:
        return _LABEL.encode() in value
    if id(value) in seen:
        return False
    seen.add(id(value))
    if type(value) is dict:
        return any(_contains_label(item, seen) for item in value.values())
    if type(value) in (tuple, list, set, frozenset):
        return any(_contains_label(item, seen) for item in value)
    # Caller-owned model/client objects are not traversed or changed.
    return False


def _error_facts(error: BaseException):
    nodes = list(_errors(error))
    positions = {id(value): index for index, value in enumerate(nodes)}
    return [
        (
            type(value),
            value.args,
            positions.get(id(value.__cause__)),
            positions.get(id(value.__context__)),
            value.__suppress_context__,
        )
        for value in nodes
    ]


def _assert_no_owned_handshake_material(error: BaseException) -> None:
    for current in _errors(error):
        traceback = current.__traceback__
        while traceback is not None:
            frame = traceback.tb_frame
            owner = frame.f_globals.get("__name__", "")
            if owner.startswith(
                (
                    "agents.",
                    "websockets.",
                    "asyncio.",
                    "openai.resources.realtime.",
                    "openai.lib.",
                )
            ) or owner in (
                "collections.abc",
                "ssl",
                "socket",
            ):
                assert frame.f_code is not ClientConnection.handshake.__code__
                assert not any(_contains_label(value, set()) for value in frame.f_locals.values())
            traceback = traceback.tb_next


@pytest.mark.parametrize("surface", ["responses", "realtime", "stt", "tts"])
@pytest.mark.parametrize("mode", ["status", "eof", "malformed"])
async def test_public_handshake_failures_preserve_errors_without_owned_credentials(
    surface, mode, client, monkeypatch
):
    connections = []

    async def acquire(_connector):
        connection = _Handshake(mode)
        connections.append(connection)
        return connection

    _replace_acquisition(monkeypatch, acquire)
    with pytest.raises(Exception) as caught:
        await _call(surface, client, [])

    original = connections[-1].protocol.handshake_exc
    error = caught.value
    if mode == "eof" and surface == "responses":
        assert type(error) is RuntimeError
        assert error.__cause__ is original
        assert len(connections) == 2
    else:
        assert error is original
        assert len(connections) == 1
    if mode == "status":
        assert type(original) is InvalidStatus
        assert original.response.status_code == 503
        assert original.response.headers["Retry-After"] == "1"
        assert original.response._exception is original
    else:
        assert type(original) is InvalidMessage
        assert isinstance(original.__cause__, EOFError if mode == "eof" else ValueError)
    assert connections[-1].request.headers["Authorization"] == f"Bearer {_LABEL}"
    _assert_no_owned_handshake_material(error)


@pytest.mark.parametrize("surface", ["responses", "realtime", "stt", "tts"])
async def test_public_handshake_cancellation_preserves_task_and_message(
    surface, client, monkeypatch
):
    connection = _Handshake("cancel")
    sessions = []

    async def acquire(_connector):
        return connection

    _replace_acquisition(monkeypatch, acquire)
    operation = asyncio.create_task(_call(surface, client, sessions))
    ready = asyncio.create_task(connection.reached.wait())
    try:
        completed, _ = await asyncio.wait((operation, ready), return_when=asyncio.FIRST_COMPLETED)
        if operation in completed:
            await operation
            pytest.fail("The connection attempt ended before the controlled handshake wait")
        operation.cancel("SYNTHETIC_CANCEL")
        with pytest.raises(asyncio.CancelledError) as caught:
            await operation
        assert operation.cancelled()
        if hasattr(operation, "cancelling"):
            assert operation.cancelling() == 1
        assert any(error.args == ("SYNTHETIC_CANCEL",) for error in _errors(caught.value))
        assert isinstance(connection.cancellation, asyncio.CancelledError)
        if surface == "stt":
            task = sessions[0]._connection_task
            assert task.cancelled()
            with pytest.raises(asyncio.CancelledError) as owned:
                task.exception()
            assert any(error is connection.cancellation for error in _errors(owned.value))
            _assert_no_owned_handshake_material(owned.value)
        else:
            assert any(error is connection.cancellation for error in _errors(caught.value))
        _assert_no_owned_handshake_material(caught.value)
    finally:
        for task in (operation, ready):
            if not task.done():
                task.cancel()
        await asyncio.gather(operation, ready, return_exceptions=True)


@pytest.mark.parametrize("surface", ["responses", "realtime", "stt", "tts"])
async def test_public_handshake_timeout_preserves_native_cancellation_cause(
    surface, client, monkeypatch
):
    connections = []
    attempt_tasks = []
    original_init = connect.__init__

    def init(self, *args, **kwargs):
        kwargs["open_timeout"] = 0
        original_init(self, *args, **kwargs)

    async def acquire(_connector):
        connection = _Handshake("timeout")
        connections.append(connection)
        attempt_tasks.append(asyncio.current_task())
        return connection

    monkeypatch.setattr(connect, "__init__", init)
    _replace_acquisition(monkeypatch, acquire)

    async def library_baseline():
        await connect(
            "wss://example.invalid/synthetic", additional_headers={"Authorization": _LABEL}
        )

    with pytest.raises((TimeoutError, asyncio.TimeoutError)) as baseline:
        await asyncio.create_task(library_baseline())
    baseline_task = attempt_tasks[-1]
    with pytest.raises((TimeoutError, asyncio.TimeoutError)) as caught:
        await asyncio.create_task(_call(surface, client, []))
    connection = connections[-1]
    assert _error_facts(caught.value) == _error_facts(baseline.value)
    assert "timed out during opening handshake" in str(caught.value)
    assert any(error is connection.cancellation for error in _errors(caught.value))
    if hasattr(baseline_task, "cancelling"):
        assert attempt_tasks[-1].cancelling() == baseline_task.cancelling()
    _assert_no_owned_handshake_material(caught.value)


@pytest.mark.parametrize("surface", ["responses", "realtime", "stt", "tts"])
async def test_public_tls_failure_preserves_native_diagnostics(surface, client, monkeypatch):
    error = ssl.SSLCertVerificationError(1, "SYNTHETIC certificate failure")
    error.verify_code = 62
    error.verify_message = "SYNTHETIC hostname mismatch"
    error.library = "SSL"
    error.reason = "CERTIFICATE_VERIFY_FAILED"

    async def acquire(protocol_factory, *args, **kwargs):
        del protocol_factory
        raise error

    monkeypatch.setattr(asyncio.get_running_loop(), "create_connection", acquire)
    with pytest.raises(ssl.SSLCertVerificationError) as caught:
        await _call(surface, client, [])
    assert caught.value is error
    assert (error.verify_code, error.verify_message, error.library, error.reason) == (
        62,
        "SYNTHETIC hostname mismatch",
        "SSL",
        "CERTIFICATE_VERIFY_FAILED",
    )
    _assert_no_owned_handshake_material(error)


@pytest.mark.parametrize("surface", ["responses", "realtime", "stt", "tts"])
async def test_callback_failure_preserves_application_traceback_and_prior_cause(
    surface, client, monkeypatch
):
    state = {"benign": "SYNTHETIC_CALLER_STATE"}

    def previous_failure():
        raise ValueError("SYNTHETIC prior cause")

    try:
        previous_failure()
    except ValueError as cause:
        error = RuntimeError("SYNTHETIC caller failure")
        error.__cause__ = cause
        cause_traceback = cause.__traceback__

    async def acquire(_connector):
        caller_state = state  # noqa: F841 - inspected through the preserved application traceback
        raise error

    _replace_acquisition(monkeypatch, acquire)
    with pytest.raises(RuntimeError) as caught:
        await _call(surface, client, [])
    assert caught.value is error
    assert error.__cause__ is not None
    assert error.__cause__.__traceback__ is cause_traceback
    traceback = error.__traceback__
    preserved = False
    while traceback is not None:
        if traceback.tb_frame.f_code is acquire.__code__:
            assert traceback.tb_frame.f_locals["caller_state"] is state
            assert (
                traceback.tb_frame.f_locals["_connector"].additional_headers["Authorization"]
                == f"Bearer {_LABEL}"
            )
            preserved = True
        traceback = traceback.tb_next
    assert preserved
    assert state == {"benign": "SYNTHETIC_CALLER_STATE"}


@pytest.mark.parametrize("surface", ["responses", "realtime", "stt", "tts"])
async def test_connection_constructor_failure_has_no_owned_authorization_locals(surface, client):
    client.websocket_base_url = "ftp://example.invalid/synthetic"
    with pytest.raises(InvalidURI) as caught:
        if surface == "realtime":
            await OpenAIRealtimeWebSocketModel().connect(
                {"api_key": _LABEL, "url": "ftp://example.invalid/synthetic"}
            )
        else:
            await _call(surface, client, [])
    if surface in ("responses", "tts"):
        assert caught.value.uri == "<redacted endpoint>"
        assert caught.value.msg == "scheme isn't ws or wss"
        assert caught.value.args == (caught.value.uri, caught.value.msg)
    else:
        assert caught.value.uri.startswith("ftp://example.invalid/")
    _assert_no_owned_handshake_material(caught.value)


async def test_tts_rejected_header_redacts_credentials(client, monkeypatch):
    async def acquire(_connector):
        return _Handshake("status")

    _replace_acquisition(monkeypatch, acquire)
    # A lone surrogate fails header validation on websockets 17 or UTF-8 encoding on 15–16.
    client.api_key = _LABEL + "\ud800"
    with pytest.raises((InvalidHeaderValue, UnicodeEncodeError)) as caught:
        await _call("tts", client, [])
    error = caught.value
    assert _LABEL not in str(error)
    assert not _contains_label(error.args, set())
    assert not _contains_label(vars(error), set())
    _assert_no_owned_handshake_material(error)


async def test_tts_invalid_azure_endpoint_drops_owned_auth_locals():
    async with AsyncAzureOpenAI(
        api_key=_LABEL,
        azure_endpoint="https://example.invalid",
        api_version="2025-04-01-preview",
        websocket_base_url="wss://example.invalid:badport",
        http_client=httpx2.AsyncClient(trust_env=False),
    ) as client:
        with pytest.raises(httpx2.InvalidURL) as caught:
            await _call("tts", client, [])
        _assert_no_owned_handshake_material(caught.value)


async def test_tts_rejected_endpoint_redacts_query(client):
    client.websocket_base_url = "wss://example.invalid/v1#invalid"
    client = client.with_options(default_query={"token": _LABEL})
    with pytest.raises(InvalidURI) as caught:
        await _call("tts", client, [])
    assert _LABEL not in str(caught.value)
    assert caught.value.uri == "<redacted endpoint>"
    _assert_no_owned_handshake_material(caught.value)


async def test_tts_rejected_proxy_redacts_credentials(client, monkeypatch):
    monkeypatch.setenv("wss_proxy", f"https://user:{_LABEL}@example.invalid/path")
    monkeypatch.setenv("no_proxy", "")
    with pytest.raises(InvalidProxy) as caught:
        await _call("tts", client, [])
    assert _LABEL not in str(caught.value)
    assert caught.value.proxy == "<redacted proxy>"
    assert caught.value.args == (caught.value.proxy, caught.value.msg)
    _assert_no_owned_handshake_material(caught.value)


async def test_stt_setup_error_after_entry_keeps_existing_context_cleanup(client, monkeypatch):
    pytest.importorskip("numpy")
    from agents.voice import OpenAISTTModel, StreamedAudioInput, STTModelSettings

    error = RuntimeError("SYNTHETIC session setup error")
    socket = object()
    entered = []
    exited = []

    class Context:
        async def __aenter__(self):
            entered.append(socket)
            return socket

        async def __aexit__(self, exc_type, exc, traceback):
            exited.append((exc_type, exc, traceback))
            return False

    monkeypatch.setattr("websockets.connect", lambda *args, **kwargs: Context())
    session = await OpenAISTTModel("synthetic-model", client).create_session(
        StreamedAudioInput(), STTModelSettings(), False, False
    )

    async def fail_setup(connection):
        assert connection is socket
        raise error

    monkeypatch.setattr(session, "_setup_connection", fail_setup)
    with pytest.raises(RuntimeError) as caught:
        _ = [turn async for turn in session.transcribe_turns()]
    assert caught.value is error
    assert entered == [socket]
    assert len(exited) == 1
    assert exited[0][0] is RuntimeError
    assert exited[0][1] is error
    assert exited[0][2] is not None


async def test_responses_connection_identity_keeps_reuse_and_detects_changed_credentials(
    client, monkeypatch
):
    response = Response(
        id="synthetic-response",
        created_at=123,
        model="synthetic-model",
        object="response",
        output=[],
        tool_choice="none",
        tools=[],
        parallel_tool_calls=False,
        top_p=None,
    )
    frame = json.dumps(
        {"type": "response.completed", "response": response.model_dump(), "sequence_number": 0}
    )
    connections = []

    class Connection:
        closed = False

        async def send(self, payload):
            assert json.loads(payload)["type"] == "response.create"

        async def recv(self):
            return frame

        async def close(self):
            self.closed = True

    async def connect_without_network(*args, **kwargs):
        connection = Connection()
        connections.append(connection)
        return connection

    monkeypatch.setattr("websockets.asyncio.client.connect", connect_without_network)
    model = OpenAIResponsesWSModel("synthetic-model", client)

    async def respond():
        return await model.get_response(
            system_instructions=None,
            input="hello",
            model_settings=ModelSettings(),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
        )

    try:
        assert (await respond()).response_id == response.id
        assert (await respond()).response_id == response.id
        assert len(connections) == 1
        assert not _contains_label(model._ws_connection_identity, set())
        client.api_key = "SYNTHETIC_REPLACEMENT"
        assert (await respond()).response_id == response.id
        assert len(connections) == 2
        assert connections[0].closed
        assert not connections[1].closed
    finally:
        await model.close()
    assert connections[-1].closed
