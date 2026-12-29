"""Responses WebSocket failure diagnostics and request data preservation.

Wire doubles are necessary to observe terminal-frame consumption, lock ownership,
continuation and diagnostic output without contacting a provider.
"""

import asyncio
import json
import traceback
import urllib.parse
from typing import Any, cast

import httpx2
import pytest
from websockets.exceptions import InvalidURI
from websockets.uri import parse_uri

from agents import Agent, ModelSettings, RunConfig, Runner
from agents.exceptions import ModelBehaviorError, UserError
from agents.models.interface import ModelTracing
from agents.models.openai_responses import OpenAIResponsesWSModel, ResponsesWebSocketError
from tests.models.test_openai_responses import (
    DummyWSClient,
    DummyWSConnection,
    _response_completed_frame,
    _response_event_frame,
)
from tests.testing_processor import fetch_ordered_spans

pytestmark = pytest.mark.allow_call_model_methods


def assert_owned_error_has_no_marker(error):
    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        assert "harmless-" not in str(current)
        assert "harmless-" not in repr(current.args)
        assert "harmless-" not in repr(vars(current))
        assert "harmless-" not in repr(getattr(current, "object", None))
        tb = current.__traceback__
        while tb is not None:
            frame = tb.tb_frame
            if not frame.f_globals.get("__name__", "").startswith("tests."):
                assert not any(
                    type(value) in (str, bytes) and "harmless-" in repr(value)
                    for value in frame.f_locals.values()
                )
            tb = tb.tb_next
        pending.extend(e for e in (current.__cause__, current.__context__) if e is not None)


class RecordingModel(OpenAIResponsesWSModel):
    def __init__(self, frames):
        self.client = DummyWSClient()
        super().__init__("synthetic-model", cast(Any, self.client))
        self.connection = DummyWSConnection(frames)
        self.iterators = []
        self.opened = []

    def _iter_websocket_response_events(self, kwargs):
        events = super()._iter_websocket_response_events(kwargs)
        self.iterators.append(events)
        return events

    async def _open_websocket_connection(self, url, headers, *, connect_timeout):
        self.opened.append((url, dict(headers)))
        return self.connection

    async def finish(self):
        for iterator in self.iterators:
            await iterator.aclose()
        await self.close()


async def call(
    model, text="hello", previous_response_id=None, settings=None, tracing=ModelTracing.DISABLED
):
    return await model.get_response(
        system_instructions=None,
        input=text,
        model_settings=settings or ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=tracing,
        previous_response_id=previous_response_id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["response.failed", "response.incomplete"])
async def test_terminal_cleanup_preserves_unread_frame_and_continuation(terminal):
    failed = json.loads(_response_event_frame(terminal, "resp-terminal", 1))
    failed["response"]["status"] = terminal.removeprefix("response.")
    failed["response"]["usage"] = {
        "input_tokens": 3,
        "output_tokens": 2,
        "total_tokens": 5,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 0},
    }
    model = RecordingModel([json.dumps(failed), _response_completed_frame("resp-next", 2)])
    try:
        with pytest.raises(ModelBehaviorError, match=terminal) as raised:
            await call(model)
        usage = raised.value._terminal_usage
        assert usage is not None
        assert usage.input_tokens == 3
        assert usage.output_tokens == 2
        assert model._ws_request_lock is not None
        assert not model._ws_request_lock.locked()
        assert model.iterators[0].ag_frame is None
        assert len(model.connection._frames) == 1
        assert model.connection.close_calls == 0
        response = await call(model, "next input remains intact", "resp-terminal")
        assert response.response_id == "resp-next"
        assert len(model.opened) == 1
        assert len(model.connection.sent_messages) == 2
        sent = model.connection.sent_messages[-1]
        assert sent["previous_response_id"] == "resp-terminal"
        assert sent["input"][0]["content"] == "next input remains intact"
    finally:
        await model.finish()


@pytest.mark.asyncio
async def test_provider_error_payload_and_classification_unchanged():
    payload = {
        "type": "error",
        "request_id": "request-synthetic",
        "error": {
            "code": "invalid_request",
            "type": "invalid_request_error",
            "message": "ordinary synthetic provider rejection",
        },
    }
    model = RecordingModel([json.dumps(payload)])
    try:
        with pytest.raises(ResponsesWebSocketError) as raised:
            await call(model)
        error = raised.value
        assert error.payload == payload
        assert error.request_id == "request-synthetic"
        assert error.code == "invalid_request"
        assert error.error_type == "invalid_request_error"
        assert error.__cause__ is None
        assert model._ws_request_lock is not None
        assert not model._ws_request_lock.locked()
        assert model.iterators[0].ag_frame is None
    finally:
        await model.finish()


@pytest.mark.asyncio
async def test_full_finding_requires_query_redaction_in_rejected_endpoint_diagnostic():
    client = DummyWSClient()
    client.websocket_base_url = "wss://example.invalid/v1#ordinary-config-mistake"
    client.default_query = {"token": "harmless-query-marker"}
    model = OpenAIResponsesWSModel("synthetic-model", client)
    try:
        # Real dependency constructor validation rejects this before any network await.
        with pytest.raises(InvalidURI) as raised:
            await call(model)
        diagnostic = "".join(traceback.format_exception_only(type(raised.value), raised.value))
        assert "harmless-query-marker" not in diagnostic
    finally:
        await model.close()


@pytest.mark.asyncio
async def test_full_finding_requires_queued_timeout_to_release_raw_header_locals():
    first_receiving = asyncio.Event()
    finish_first = asyncio.Event()

    class WaitingConnection(DummyWSConnection):
        async def recv(self):
            first_receiving.set()
            await finish_first.wait()
            return await super().recv()

    model = RecordingModel([])
    model.connection = WaitingConnection([_response_completed_frame("resp-first", 1)])
    first = asyncio.create_task(call(model))
    try:
        await asyncio.wait_for(first_receiving.wait(), timeout=1)
        settings = ModelSettings(
            extra_headers={"X-Synthetic": "harmless-header-marker"},
            extra_args={"timeout": httpx2.Timeout(None, pool=0.0)},
        )
        with pytest.raises(TimeoutError, match="request lock wait") as raised:
            await call(model, settings=settings)
        rendered = traceback.TracebackException.from_exception(raised.value, capture_locals=True)
        frame = next(f for f in rendered.stack if f.name == "_iter_websocket_response_events")
        finish_first.set()
        response = await asyncio.wait_for(first, timeout=1)
        assert response.response_id == "resp-first"
        assert model._ws_request_lock is not None
        assert not model._ws_request_lock.locked()
        assert "harmless-header-marker" not in (frame.locals or {}).get("create_kwargs", "")
        for owned in rendered.stack:
            if "/src/agents/" in owned.filename:
                assert "harmless-header-marker" not in (owned.locals or {}).get(
                    "model_settings", ""
                )
    finally:
        finish_first.set()
        if not first.done():
            first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await model.finish()


@pytest.mark.asyncio
async def test_preparation_rejection_does_not_retain_materialized_headers():
    model = RecordingModel([])
    model.client.auth_headers = {"Authorization": "Bearer harmless-header-marker"}
    model.client.default_query = cast(Any, [])
    try:
        with pytest.raises(UserError, match="default_query must be a mapping") as caught:
            await call(model)
        rendered = traceback.TracebackException.from_exception(caught.value, capture_locals=True)
        assert not any(f.name == "_prepare_websocket_request" for f in rendered.stack)
        assert model._ws_request_lock is not None
        assert not model._ws_request_lock.locked()
        assert not model.opened
    finally:
        await model.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("tracing", list(ModelTracing))
async def test_rejected_endpoint_preserves_reason_without_url_parser_credentials(
    streaming, tracing
):
    model = RecordingModel([])
    model.client.websocket_base_url = "wss://example.invalid/v1?token=harmless-query-marker\n"
    try:
        # Real URL parsing rejects the endpoint before the wire double can open a connection.
        with pytest.raises(httpx2.InvalidURL) as caught:
            if streaming:
                async for _ in model.stream_response(
                    None, "hello", ModelSettings(), [], None, [], tracing
                ):
                    raise AssertionError("Rejected endpoints must not yield a response.")
            else:
                await call(model, tracing=tracing)
        error = caught.value
        assert str(error) == ("Invalid non-printable ASCII character in URL, '\\n' at position 52.")
        frames = []
        tb = error.__traceback__
        while tb is not None:
            frame = tb.tb_frame
            frames.append(frame.f_code)
            # Client objects remain caller-owned; raw strings in owned frames do not.
            assert not any(
                type(value) is str and "harmless-query-marker" in value
                for value in frame.f_locals.values()
            )
            tb = tb.tb_next
        assert (
            test_rejected_endpoint_preserves_reason_without_url_parser_credentials.__code__
            in frames
        )
        if not streaming:
            assert call.__code__ in frames
        if model._ws_request_lock is not None:
            assert not model._ws_request_lock.locked()
        assert all(iterator.ag_frame is None for iterator in model.iterators)
        assert not model.opened
    finally:
        await model.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("explicit_key", [None, "agents-sdk:run:caller-supplied"])
async def test_metadata_uses_the_dispatched_websocket_endpoint(streaming, explicit_key):
    regional = "wss://eu.api.openai.com/v1"
    model = RecordingModel([])
    model.client.websocket_base_url = regional

    # Switch endpoints during request preparation and restore the original before completion.
    async def refresh():
        model.client.websocket_base_url = "wss://proxy.example.test/v1"

    class RestoringConnection(DummyWSConnection):
        async def recv(self):
            model.client.websocket_base_url = regional
            return await super().recv()

    model.client._refresh_api_key = refresh
    model.connection = RestoringConnection([_response_completed_frame("provider-id", 1)])
    settings = ModelSettings(
        extra_args={"prompt_cache_key": explicit_key} if explicit_key else None
    )
    agent = Agent(name="synthetic", model=model, model_settings=settings)
    config = RunConfig(trace_include_sensitive_data=False)
    try:
        if streaming:
            result = Runner.run_streamed(agent, "hello", run_config=config)
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(agent, "hello", run_config=config)

        assert result.last_response_id == "provider-id"
        assert model.opened[0][0] == "wss://proxy.example.test/v1/responses"
        [frame] = model.connection.sent_messages
        if explicit_key is None:
            assert "prompt_cache_key" not in frame
        else:
            assert frame["prompt_cache_key"] == explicit_key
        [span] = [s for s in fetch_ordered_spans() if s.span_data.type == "response"]
        assert span.span_data.export()["response_id"] is None
        assert model._ws_request_lock is not None
        assert not model._ws_request_lock.locked()
    finally:
        await model.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_post_response_endpoint_recheck_does_not_retain_url_credentials(streaming):
    model = RecordingModel([])
    model.client.websocket_base_url = "wss://api.openai.com/v1"

    class ReconfiguredConnection(DummyWSConnection):
        async def recv(self):
            # A caller may change client configuration while a response is in flight.
            model.client.websocket_base_url = "wss://example.invalid/?token=harmless-query-marker\n"
            return await super().recv()

    model.connection = ReconfiguredConnection([_response_completed_frame("resp-synthetic", 1)])
    try:
        with pytest.raises(httpx2.InvalidURL) as caught:
            if streaming:
                async for _ in model.stream_response(
                    None, "hello", ModelSettings(), [], None, [], ModelTracing.ENABLED_WITHOUT_DATA
                ):
                    pass
            else:
                await call(model, tracing=ModelTracing.ENABLED_WITHOUT_DATA)
        tb = caught.value.__traceback__
        while tb is not None:
            assert not any(
                type(value) is str and "harmless-query-marker" in value
                for value in tb.tb_frame.f_locals.values()
            )
            tb = tb.tb_next
        assert model._ws_request_lock is not None
        assert not model._ws_request_lock.locked()
        assert all(iterator.ag_frame is None for iterator in model.iterators)
        assert len(model.opened) == 1
    finally:
        await model.finish()


@pytest.mark.asyncio
async def test_runner_endpoint_inspection_preserves_safe_reason_without_credentials():
    model = RecordingModel([])
    model.client.websocket_base_url = "wss://[invalid/?token=harmless-query-marker"
    try:
        with pytest.raises(ValueError, match="^Invalid IPv6 URL$") as caught:
            await Runner.run(Agent(name="synthetic", model=model), "hello")
        assert type(caught.value) is ValueError
        tb = caught.value.__traceback__
        frames = []
        while tb is not None:
            frames.append(tb.tb_frame.f_code)
            assert not any(
                type(value) is str and "harmless-query-marker" in value
                for value in tb.tb_frame.f_locals.values()
            )
            tb = tb.tb_next
        assert (
            test_runner_endpoint_inspection_preserves_safe_reason_without_credentials.__code__
            in frames
        )
        assert not model.opened
    finally:
        await model.finish()


@pytest.mark.asyncio
async def test_runner_nfkc_endpoint_rejection_drops_password_from_exception():
    model = RecordingModel([])
    model.client.websocket_base_url = "wss://user:harmless-password-marker@example\uff0f.invalid/v1"
    try:
        with pytest.raises(ValueError) as caught:
            await Runner.run(Agent(name="synthetic", model=model), "hello")
        assert type(caught.value) is ValueError
        assert (
            str(caught.value) == "URL netloc contains invalid characters under NFKC normalization"
        )
        assert_owned_error_has_no_marker(caught.value)
        assert not model.opened
    finally:
        await model.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "endpoint,error_type,reason",
    [
        (
            "wss://user:%FFharmless-password-marker@example.invalid/v1",
            UnicodeDecodeError,
            "invalid start byte",
        ),
        (
            "wss://harmless-user-marker%FF:harmless-password-marker@example.invalid/v1",
            UnicodeDecodeError,
            "invalid start byte",
        ),
        (
            "wss://user:harmless-password-marker@example.invalid:harmless-port-marker",
            httpx2.InvalidURL,
            "Invalid port",
        ),
        (
            "wss://user:harmless-password-marker@harmless-host-marker\u200d.invalid",
            httpx2.InvalidURL,
            "Invalid IDNA hostname",
        ),
        (
            "wss://user:harmless-password-marker@[harmless-host-marker]",
            httpx2.InvalidURL,
            "Invalid IPv6 address",
        ),
        (
            "wss://example.invalid/?token=harmless-query-marker\ud800",
            UnicodeEncodeError,
            "surrogates not allowed",
        ),
    ],
)
async def test_owned_endpoint_parser_errors_hide_direct_and_chained_data(
    monkeypatch, streaming, endpoint, error_type, reason
):
    # Some supported websockets versions leave userinfo percent-encoded.
    # Exercise a connection failure instead when the parser accepts this URI.
    if error_type is UnicodeDecodeError:
        try:
            parse_uri(endpoint)
        except UnicodeDecodeError:
            pass
        else:
            error_type = ConnectionRefusedError
            reason = "Synthetic connection refusal"

    async def reject_network(*args, **kwargs):
        if error_type is ConnectionRefusedError:
            raise ConnectionRefusedError(reason)
        raise AssertionError("Malformed endpoints must fail before network use.")

    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", reject_network)
    client = DummyWSClient()
    client.websocket_base_url = endpoint
    model = OpenAIResponsesWSModel("synthetic-model", client)
    try:
        with pytest.raises(error_type) as caught:
            if streaming:
                async for _ in model.stream_response(
                    None, "hello", ModelSettings(), [], None, [], ModelTracing.DISABLED
                ):
                    raise AssertionError("Malformed endpoints must not yield a response.")
            else:
                await call(model)
        error = caught.value
        assert type(error) is error_type
        if isinstance(error, (UnicodeDecodeError, UnicodeEncodeError)):
            assert error.encoding == "utf-8"
            assert error.reason == reason
            assert error.args == (
                error.encoding,
                error.object,
                error.start,
                error.end,
                error.reason,
            )
        else:
            assert str(error) == reason
        assert_owned_error_has_no_marker(error)
        assert model._ws_request_lock is not None
        assert not model._ws_request_lock.locked()
    finally:
        await model.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("official", [False, True])
async def test_runner_endpoint_inspection_preserves_prompt_cache_selection(official):
    model = RecordingModel([_response_completed_frame("resp-synthetic", 1)])
    model.client.websocket_base_url = (
        "wss://api.openai.com/v1" if official else "wss://example.invalid/v1"
    )
    try:
        result = await Runner.run(Agent(name="synthetic", model=model), "hello")
        assert result.last_response_id == "resp-synthetic"
        sent = model.connection.sent_messages[0]
        assert ("prompt_cache_key" in sent) is official
        assert sent["input"][0]["content"] == "hello"
    finally:
        await model.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("parser", ["netloc", "userinfo", "idna"])
async def test_credential_callback_parser_payloads_remain_caller_owned(parser):
    class FailingClient(DummyWSClient):
        error = None
        original_args = None

        async def _refresh_api_key(self):
            try:
                if parser == "netloc":
                    urllib.parse.urlsplit(
                        "wss://user:harmless-password-marker@example\uff0f.invalid"
                    )
                elif parser == "userinfo":
                    urllib.parse.unquote("%FFharmless-password-marker", errors="strict")
                else:
                    httpx2.URL("wss://harmless-host-marker\u200d.invalid")
            except Exception as error:
                self.error = error
                self.original_args = error.args
                raise

    model = RecordingModel([])
    client = FailingClient()
    model._client = cast(Any, client)
    try:
        with pytest.raises(Exception) as caught:
            await call(model, tracing=ModelTracing.ENABLED_WITHOUT_DATA)
        assert caught.value is client.error
        assert caught.value.args == client.original_args
        assert "harmless-" in repr(caught.value.args)
        frames = []
        tb = caught.value.__traceback__
        while tb is not None:
            frames.append(tb.tb_frame.f_code)
            tb = tb.tb_next
        assert FailingClient._refresh_api_key.__code__ in frames
        assert not model.opened
    finally:
        await model.finish()


@pytest.mark.asyncio
async def test_queued_cancellation_keeps_owner_and_drops_request_diagnostics():
    queued = asyncio.Event()
    receiving = asyncio.Event()
    finish = asyncio.Event()

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                queued.set()
            return await super().acquire()

    lock = ObservedLock()

    class ObservedModel(RecordingModel):
        def _get_ws_request_lock(self):
            return lock

    class WaitingConnection(DummyWSConnection):
        async def recv(self):
            receiving.set()
            await finish.wait()
            return await super().recv()

    model = ObservedModel([])
    model.connection = WaitingConnection(
        [
            _response_completed_frame("resp-first", 1),
            _response_completed_frame("resp-next", 2),
        ]
    )
    first = asyncio.create_task(call(model))
    waiter = None
    try:
        await asyncio.wait_for(receiving.wait(), timeout=1)
        settings = ModelSettings(extra_headers={"X-Synthetic": "harmless-header-marker"})
        waiter = asyncio.create_task(call(model, settings=settings))
        await asyncio.wait_for(queued.wait(), timeout=1)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError) as caught:
            await waiter
        rendered = traceback.TracebackException.from_exception(caught.value, capture_locals=True)
        assert lock.locked() and not first.done()
        assert len(model.connection.sent_messages) == 1
        finish.set()
        assert (await asyncio.wait_for(first, timeout=1)).response_id == "resp-first"
        assert (await call(model, "next input", "resp-first")).response_id == "resp-next"
        for frame in rendered.stack:
            if "/src/agents/" in frame.filename:
                assert "harmless-header-marker" not in (frame.locals or {}).get("create_kwargs", "")
                assert "harmless-header-marker" not in (frame.locals or {}).get(
                    "model_settings", ""
                )
        assert settings.extra_headers == {"X-Synthetic": "harmless-header-marker"}
    finally:
        finish.set()
        for task in (first, waiter):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(t for t in (first, waiter) if t is not None), return_exceptions=True)
        await model.finish()


@pytest.mark.asyncio
async def test_credential_callback_invalid_uri_is_caller_owned():
    error = InvalidURI("wss://example.invalid/?token=harmless-query-marker", "caller rejection")
    original_args = error.args

    class FailingClient(DummyWSClient):
        async def _refresh_api_key(self):
            raise error

    model = RecordingModel([])
    model.client = FailingClient()
    model._client = cast(Any, model.client)
    try:
        with pytest.raises(InvalidURI) as caught:
            await call(model)
        assert caught.value is error
        assert error.args == original_args
        assert "harmless-query-marker" in error.uri
        frames = []
        tb = error.__traceback__
        while tb is not None:
            frames.append(tb.tb_frame.f_code)
            tb = tb.tb_next
        assert FailingClient._refresh_api_key.__code__ in frames
        assert not model.opened
        assert model._ws_request_lock is not None
        assert not model._ws_request_lock.locked()
    finally:
        await model.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_credential_callback_url_parser_failure_is_caller_owned(streaming):
    class FailingClient(DummyWSClient):
        error: httpx2.InvalidURL | None = None

        async def _refresh_api_key(self):
            try:
                httpx2.URL("wss://example.invalid/?token=harmless-callback-marker\n")
            except httpx2.InvalidURL as error:
                self.error = error
                raise

    model = RecordingModel([])
    client = FailingClient()
    model._client = cast(Any, client)
    try:
        with pytest.raises(httpx2.InvalidURL) as caught:
            if streaming:
                async for _ in model.stream_response(
                    None, "hello", ModelSettings(), [], None, [], ModelTracing.ENABLED_WITHOUT_DATA
                ):
                    raise AssertionError("Rejected credentials must not yield a response.")
            else:
                await call(model, tracing=ModelTracing.ENABLED_WITHOUT_DATA)
        assert caught.value is client.error
        frames = []
        parser_retains_caller_url = False
        tb = caught.value.__traceback__
        while tb is not None:
            frame = tb.tb_frame
            frames.append(frame.f_code)
            if frame.f_globals.get("__name__") == "httpx2._urlparse":
                parser_retains_caller_url = "harmless-callback-marker" in frame.f_locals["url"]
            tb = tb.tb_next
        assert FailingClient._refresh_api_key.__code__ in frames
        assert parser_retains_caller_url
        assert model._ws_request_lock is not None
        assert not model._ws_request_lock.locked()
        assert not model.opened
    finally:
        await model.finish()


@pytest.mark.asyncio
async def test_dynamic_configuration_preserves_wire_data_and_invalidates_reuse():
    connections = [
        DummyWSConnection(
            [
                _response_completed_frame("resp-one", 1),
                _response_completed_frame("resp-two", 2),
            ]
        ),
        DummyWSConnection([_response_completed_frame("resp-three", 3)]),
    ]

    class RotatingModel(RecordingModel):
        async def _open_websocket_connection(self, url, headers, *, connect_timeout):
            self.opened.append((url, dict(headers)))
            return connections[len(self.opened) - 1]

    model = RotatingModel([])
    try:
        assert (await call(model)).response_id == "resp-one"
        assert (await call(model, "second input", "resp-one")).response_id == "resp-two"
        assert len(model.opened) == 1
        assert type(model._ws_connection_identity) is bytes
        assert len(model._ws_connection_identity) == 32
        model.client.auth_headers = {"Authorization": "Bearer harmless-rotated-marker"}
        model.client.default_query = {"token": "harmless-query-marker"}
        assert (await call(model, "third input", "resp-two")).response_id == "resp-three"
        assert len(model.opened) == 2 and connections[0].close_calls == 1
        assert model.opened[-1][1]["Authorization"] == "Bearer harmless-rotated-marker"
        assert "token=harmless-query-marker" in model.opened[-1][0]
        assert connections[1].sent_messages[0]["previous_response_id"] == "resp-two"
        assert model.client.auth_headers == {"Authorization": "Bearer harmless-rotated-marker"}
        assert model.client.refresh_calls == 3
    finally:
        await model.finish()


@pytest.mark.asyncio
async def test_streaming_provider_error_drops_only_sdk_settings_references():
    payload = {
        "type": "error",
        "error": {"code": "invalid_request", "message": "synthetic rejection"},
    }
    model = RecordingModel([json.dumps(payload)])
    settings = ModelSettings(extra_headers={"X-Synthetic": "harmless-header-marker"})
    try:
        with pytest.raises(ResponsesWebSocketError) as caught:
            async for _ in model.stream_response(
                system_instructions=None,
                input="hello",
                model_settings=settings,
                tools=[],
                output_schema=None,
                handoffs=[],
                tracing=ModelTracing.DISABLED,
            ):
                raise AssertionError("Provider error must not yield a successful response.")
        assert caught.value.payload == payload
        rendered = traceback.TracebackException.from_exception(caught.value, capture_locals=True)
        for frame in rendered.stack:
            if "/src/agents/" in frame.filename:
                assert "harmless-header-marker" not in (frame.locals or {}).get(
                    "model_settings", ""
                )
                assert "harmless-header-marker" not in (frame.locals or {}).get("create_kwargs", "")
        assert settings.extra_headers == {"X-Synthetic": "harmless-header-marker"}
        assert model._ws_request_lock is not None
        assert not model._ws_request_lock.locked()
    finally:
        await model.finish()
