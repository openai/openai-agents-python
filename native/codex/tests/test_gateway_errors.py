import asyncio
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from openai_agents.codex import (
    Agent,
    EngineError,
    ModelProvider,
    RunError,
    RunResult,
    RunRetrying,
    function_tool,
    testing as harness,
)
from openai_agents.codex.events import _parse_event
from openai_agents.codex.testing import MockModel


@pytest.mark.parametrize(
    ("code", "status", "expected"),
    [
        ("http_connection_failed", 408, True),
        ("http_connection_failed", 429, True),
        ("response_too_many_failed_attempts", 500, True),
        ("http_connection_failed", 502, True),
        ("response_stream_disconnected", 503, True),
        ("http_connection_failed", 504, True),
        ("http_connection_failed", 400, False),
        ("http_connection_failed", 401, False),
        ("http_connection_failed", 403, False),
        ("http_connection_failed", 404, False),
        ("http_connection_failed", 422, False),
        ("rate_limit_exceeded", None, True),
        ("server_overloaded", None, True),
        ("internal_server_error", None, True),
        ("invalid_input", None, False),
        ("invalid_prompt", None, False),
        ("bad_request", None, False),
        ("unauthorized", None, False),
        ("invalid_prompt", 503, None),
        ("server_overloaded", 401, None),
        ("server_overloaded", 503, True),
        ("unauthorized", 401, False),
        ("future_code", 503, True),
        ("future_code", None, None),
        ("other", 200, None),
        ("other", 409, None),
        ("other", 501, None),
        ("http_connection_failed", None, None),
        ("response_stream_disconnected", None, None),
        ("response_too_many_failed_attempts", None, None),
        ("turn_aborted", None, None),
        ("tool_error", None, None),
    ],
)
def test_shared_retryability_advice(code: str, status: int | None, expected: bool | None) -> None:
    details = {"http_status_code": status}
    error = RunError("Synthetic failure", code=code, details=details)
    event = _parse_event(
        "turn/retrying",
        {"message": "Synthetic failure", "codex_error_info": {code: details}},
    )
    assert isinstance(event, RunRetrying)
    for failure in (error, event):
        assert failure.retryable is expected
        assert failure.code == code
        assert failure.details == details
        with pytest.raises(AttributeError):
            failure.retryable = True  # type: ignore[misc]


@pytest.mark.parametrize(
    "details",
    [
        {},
        {"http_status_code": None},
        {"http_status_code": "503"},
        {"http_status_code": 503.0},
        {"http_status_code": True},
        {"nested": {"http_status_code": 503}},
    ],
)
def test_retryability_ignores_prose_and_unstructured_status(details: dict[str, Any]) -> None:
    message = "503 server overloaded; retry this request"
    error = RunError(message, code="other", details=details)
    event = RunRetrying(message=message, code="other", additional_details=message, details=details)
    assert error.retryable is None
    assert event.retryable is None
    assert str(error) == message
    assert event.additional_details == message
    assert error.details == event.details == details


@pytest.mark.parametrize("status", [None, 503])
def test_retry_event_preserves_structured_status(status: int | None) -> None:
    event = _parse_event(
        "turn/retrying",
        {
            "message": "Reconnecting",
            "codex_error_info": {
                "response_stream_disconnected": {"http_status_code": status},
            },
            "additional_details": "Synthetic stream failure",
        },
    )
    assert isinstance(event, RunRetrying)
    assert event.code == "response_stream_disconnected"
    assert event.details == {"http_status_code": status}
    assert event.http_status_code == status
    assert event.additional_details == "Synthetic stream failure"


@pytest.mark.parametrize("details", [{}, {"http_status_code": 503, "nested": {"attempts": [1, 2]}}])
def test_retry_event_can_be_used_as_a_dictionary_key(details: dict[str, Any]) -> None:
    params = {
        "message": "Reconnecting",
        "codex_error_info": {"response_stream_disconnected": details},
        "additional_details": None,
    }
    event = _parse_event("turn/retrying", params)
    duplicate = _parse_event("turn/retrying", json.loads(json.dumps(params)))
    assert isinstance(event, RunRetrying)
    assert isinstance(duplicate, RunRetrying)
    events = {event: "observed"}
    assert events[duplicate] == "observed"
    assert duplicate in {event}
    assert event.details == details
    assert event.http_status_code == details.get("http_status_code")
    different = _parse_event(
        "turn/retrying",
        {**params, "codex_error_info": {"response_stream_disconnected": {"http_status_code": 429}}},
    )
    assert different != event
    assert different not in events


@pytest.mark.parametrize("status", [401, 429, 503, None], ids=["401", "429", "503", "dropped"])
def test_managed_session_gateway_status(tmp_path: Path, status: int | None) -> None:
    # The HTTP fake exercises the stock bridge without replacing its transport or retry loop.
    base_handler = harness._handler

    def handler(model: MockModel) -> Any:
        # The fixture supplies its HTTP handler class dynamically.
        class Handler(base_handler(model)):  # type: ignore[misc]
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                model.requests.append(json.loads(self.rfile.read(length)))
                body = json.dumps(
                    {
                        "error": {
                            "code": "runtime_instance_revoked"
                            if status == 401
                            else "gateway_error",
                            "message": "Synthetic gateway failure",
                        },
                    }
                ).encode()
                if status is None:
                    body = (
                        b'event: response.created\ndata: {"type":"response.created",'
                        b'"response":{"id":"resp_dropped"}}\n\n'
                    )
                self.send_response(status if status is not None else 200)
                self.send_header(
                    "Content-Type",
                    "application/json" if status is not None else "text/event-stream",
                )
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.send_header("x-request-id", "req_synthetic")
                self.end_headers()
                self.wfile.write(body)

        return Handler

    async def run(model: MockModel) -> None:
        async with Agent(model="offline-test").session() as session:
            before = session.snapshot()
            retries: list[RunRetrying] = []
            with pytest.raises(RunError) as raised:
                async for event in session.stream("Hello"):
                    if isinstance(event, RunRetrying):
                        retries.append(event)
            error = raised.value
            if status is None:
                assert error.code == "other"
                assert error.details == {}
            elif status == 401:
                # Revoked gateway access and bad keys are both authentication failures.
                assert error.code == "unauthorized"
                assert error.details == {"http_status_code": 401}
                assert len(model.requests) == 1
            else:
                assert error.code in ("http_connection_failed", "response_too_many_failed_attempts")
                assert error.details == {"http_status_code": status}
            assert error.http_status_code == status
            request_count = len(model.requests)
            expected = None if status is None else status != 401
            assert error.retryable is expected
            assert error.retryable is expected
            assert all(retry.retryable is expected for retry in retries)
            assert len(model.requests) == request_count
            assert error.turn_id
            assert error.new_items
            assert error.usage.turn is None
            assert error.state is None
            assert "request_id" not in error.details
            assert session.snapshot() == before
            if status == 401:
                assert not retries
            if status is None:
                assert retries
                assert all(retry.http_status_code is None for retry in retries)
                assert all(retry.details == {"http_status_code": None} for retry in retries)
            with pytest.raises(EngineError, match="closed"):
                await session.run("Do not retry")
        assert model.requests

    with patch.object(harness, "_handler", handler), harness.mock_responses(tmp_path) as model:
        asyncio.run(run(model))


@pytest.mark.parametrize(("stream", "limit"), [(True, 1), (False, 10), (False, None)])
def test_rejected_api_key_is_terminal(tmp_path: Path, stream: bool, limit: int | None) -> None:
    # A real HTTP 401 exercises auth recovery before a stream exists.
    base_handler = harness._handler

    def handler(model: MockModel) -> Any:
        class Handler(base_handler(model)):  # type: ignore[misc]
            def do_POST(self) -> None:
                model.requests.append(
                    json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                )
                self.respond(
                    401,
                    "application/json",
                    b'{"error":{"code":"invalid_api_key","message":"Rejected synthetic-secret"}}',
                )

        return Handler

    async def run(model: MockModel) -> None:
        provider = ModelProvider(base_url=os.environ["OPENAI_BASE_URL"], api_key="synthetic-secret")
        async with Agent(model="offline-test").session(provider=provider) as session:
            with pytest.raises(RunError) as raised:
                if stream:
                    async for event in session.stream("Hello", max_turns=limit):
                        assert not isinstance(event, RunRetrying)
                else:
                    await session.run("Hello", max_turns=limit)
            error = raised.value
            assert error.code == "unauthorized"
            assert error.http_status_code == 401
            assert error.retryable is False
            assert "synthetic-secret" not in str(error) + repr(error.details)
            assert len(model.requests) == 1

    with patch.object(harness, "_handler", handler), harness.mock_responses(tmp_path) as model:
        asyncio.run(run(model))


def test_failed_response_preserves_completed_usage_and_original_error(
    mock_model: MockModel,
) -> None:
    calls: list[str] = []

    @function_tool
    def record(value: str) -> str:
        calls.append(value)
        return value

    mock_model.call("record", {"value": "once"})
    mock_model.events(
        {
            "type": "response.failed",
            "response": {
                "id": "resp_failed",
                "error": {"code": "invalid_prompt", "message": "Synthetic refusal"},
            },
        }
    )

    async def run() -> None:
        async with Agent(model="offline-test", tools=[record]).session() as session:
            with pytest.raises(RunError) as raised:
                await session.run("Record once")
            error = raised.value
            assert error.code == "invalid_prompt"
            assert str(error) == "Synthetic refusal"
            assert error.details == {}
            assert error.http_status_code is None
            assert error.retryable is False
            assert error.turn_id
            assert len(error.usage.responses) == 1
            assert error.usage.responses[0].response_id == "resp_1"
            assert error.usage.turn is not None
            assert error.usage.turn.total_tokens == 2
            assert error.usage.thread is None
            assert error.state is None
            assert session.snapshot() is None

    asyncio.run(run())
    assert calls == ["once"]
    assert len(mock_model.requests) == 2


def test_response_failure_advice_preserves_native_retry_and_tool_count(
    mock_model: MockModel,
) -> None:
    calls: list[str] = []

    @function_tool
    def record(value: str) -> str:
        calls.append(value)
        return value

    mock_model.call("record", {"value": "once"})
    mock_model.events(
        {
            "type": "response.failed",
            "response": {
                "id": "resp_overloaded",
                "error": {"code": "server_overloaded", "message": "Synthetic overload"},
            },
        }
    )
    mock_model.reply("Continued")

    async def run() -> None:
        retries: list[RunRetrying] = []
        output: str | None = None
        async with Agent(model="offline-test", tools=[record]).session() as session:
            async for event in session.stream("Record once"):
                if isinstance(event, RunRetrying):
                    retries.append(event)
                    assert event.code == "response_stream_disconnected"
                    assert event.http_status_code is None
                    assert event.retryable is None
                if isinstance(event, RunResult):
                    output = event.final_output
            assert retries
            assert output == "Continued"

    asyncio.run(run())
    assert calls == ["once"]
    assert len(mock_model.requests) == 3


def test_requested_interruption_supplies_state_and_preserves_live_session(
    mock_model: MockModel,
) -> None:
    mock_model.call("wait", {})
    mock_model.reply("Continued")

    async def run() -> None:
        started = asyncio.Event()
        cancelled = asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.set()
            try:
                await asyncio.Future[None]()
            finally:
                cancelled.set()
            return "Done"

        async with Agent(model="offline-test", tools=[wait]).session() as session:
            pending = asyncio.create_task(session.run("Wait"))
            try:
                await asyncio.wait_for(started.wait(), timeout=10)
                await asyncio.wait_for(session.interrupt(), timeout=10)
                with pytest.raises(RunError) as raised:
                    await pending
                error = raised.value
                assert error.code == "turn_aborted"
                assert error.http_status_code is None
                assert error.retryable is None
                assert error.state is not None
                assert error.state == session.snapshot()
                assert error.turn_id
                assert error.usage.turn is not None
                assert error.usage.turn.total_tokens == 2
                assert cancelled.is_set()
                result = await session.run("Continue")
                assert result.final_output == "Continued"
                assert result.state.thread_id == error.state.thread_id
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(run())
