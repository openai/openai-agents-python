"""Exercise provider normalization without sending data to a real service."""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
import traceback
from collections.abc import AsyncGenerator, AsyncIterator
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import aclosing, nullcontext
from copy import copy
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, cast, get_args

import httpx2
import pytest
from anyio import create_task_group
from openai import (
    APIConnectionError,
    APIResponseValidationError,
    APIStatusError,
    APITimeoutError,
    AsyncAzureOpenAI,
    AsyncOpenAI,
    RateLimitError,
)
from openai.types.responses import (
    ResponseCompletedEvent,
    ResponseComputerToolCall,
    ResponseCreatedEvent,
    ResponseErrorEvent,
    ResponseFailedEvent,
    ResponseFileSearchToolCall,
    ResponseFunctionCallArgumentsDoneEvent,
    ResponseFunctionShellToolCallOutput,
    ResponseOutputItemDoneEvent,
    ResponseOutputRefusal,
)
from openai.types.responses.response import IncompleteDetails
from openai.types.responses.response_error import ResponseError
from openai.types.responses.response_output_item import McpCall
from pydantic import BaseModel
from websockets.exceptions import ConnectionClosedError

from agents import (
    Agent,
    AgentHookContext,
    AgentsException,
    ComputerTool,
    FileSearchTool,
    FunctionTool,
    GuardrailFunctionOutput,
    Model,
    ModelProvider,
    ModelRefusalError,
    ModelRetryAdvice,
    ModelRetryAdviceRequest,
    ModelSettings,
    ModelTimeoutError,
    ModelTracing,
    OpenAIChatCompletionsModel,
    OpenAIResponsesModel,
    RetryDecision,
    RetryPolicyContext,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    ShellTool,
    ToolOutputImage,
    ToolSearchTool,
    TResponseInputItem,
    Usage,
    UserError,
    function_tool,
    input_guardrail,
    retry_policies,
)
from agents.exceptions import BaseExceptionGroup
from agents.extensions.proactive import (
    Assistant,
    Changes,
    Check,
    CheckView,
    Conflict,
    Decision,
    Delivery,
    DeliveryResult,
    Outcome,
    Scope,
    TurnRejected,
    decide,
)
from agents.models.default_models import get_default_model
from agents.models.fake_id import FAKE_RESPONSES_ID
from agents.models.openai_responses import OpenAIResponsesWSModel
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from tests.extensions.proactive.test_inflight import fresh_tasks
from tests.model_test_helpers import get_exact_output_stream_step, get_response_obj
from tests.models.test_any_llm_model import (
    _chat_completion,
    _chat_completion_with_tool_call,
    _response,
)
from tests.models.test_chatcompletions_stream_eof import _sse_body
from tests.models.test_openai_responses import (
    DummyWSClient,
    DummyWSConnection,
    _connection_closed_error,
    _response_event_frame,
)
from tests.test_computer_action import LoggingAsyncComputer
from tests.testing_processor import fetch_ordered_spans

pytestmark = pytest.mark.allow_call_model_methods
OWNER = Scope(tenant="example", user="sam", case="support")


def _assert_redacted(error: Exception, expected: type[AgentsException] = TurnRejected) -> None:
    assert isinstance(error, expected)
    assert "argument-marker" not in str(error)
    assert error.__cause__ is None and error.__context__ is None
    assert error.run_data is None
    _assert_no_request_data(error)


def _assert_no_request_data(error: BaseException) -> None:
    for frame, _ in traceback.walk_tb(error.__traceback__):
        if frame.f_globals.get("__name__", "").startswith(("agents.", "openai.", "httpx2.")):
            assert "profile-marker" not in repr(frame.f_locals)
            assert "argument-marker" not in repr(frame.f_locals)
            assert "input-marker" not in repr(frame.f_locals)


@pytest.mark.skipif(sys.version_info < (3, 11), reason="Explicit task contexts need Python 3.11")
@pytest.mark.parametrize("deadline", [None, 10])
@pytest.mark.parametrize("route", ["direct", "task", "batch"])
async def test_overlapping_chat_requests_keep_their_response_checks(
    tmp_path: Path, deadline: int | None, route: str
) -> None:
    first, second, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    queued: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    reply: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

    class Chat(OpenAIChatCompletionsModel):
        async def get_response(self, *args: Any, **kwargs: Any) -> Any:
            if self.model == "first":
                first.set()
                if route == "batch":
                    queued.set_result(super().get_response(*args, **kwargs))
                    return await reply
                await second.wait()
            else:
                second.set()
                if route == "batch":
                    # Drain the earlier request inside this turn before sending our own.
                    try:
                        reply.set_result(await queued.result())
                    except Exception as error:
                        reply.set_exception(error)
                await finished.wait()
            request = super().get_response(*args, **kwargs)
            return await asyncio.shield(request) if route == "task" else await request

    def respond(request: httpx2.Request) -> httpx2.Response:
        body = _chat_completion("answer").model_dump(mode="json")
        if json.loads(request.content)["model"] == "first":
            body["error"] = {"message": "provider failure"}
        return httpx2.Response(200, json=body)

    app = Assistant(tmp_path / "state")
    other = OWNER.model_copy(update={"user": "pat"})
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:

        async def run(name: str, scope: Scope) -> str:
            agent = Agent(name=name, model=Chat(name, client), model_settings={"timeout": deadline})
            try:
                return (
                    await app.run(agent, "go", scope=scope, channel="chat", request_id="one")
                ).output
            finally:
                if name == "first":
                    finished.set()

        async def sibling() -> str:
            await first.wait()
            return await run("second", other)

        with fresh_tasks("all"):
            failed, valid = await asyncio.wait_for(
                asyncio.gather(run("first", OWNER), sibling(), return_exceptions=True), timeout=5
            )
    assert isinstance(failed, TurnRejected)
    assert valid == "answer"
    assert not await app.history(OWNER, "chat")
    assert len(await app.history(other, "chat")) == 2


@pytest.mark.parametrize("deadline", [None, 10])
async def test_forwarded_request_keeps_retry_limit_and_error_privacy(
    tmp_path: Path, deadline: int | None
) -> None:
    attempts = 0

    class Forwarded(OpenAIResponsesModel):
        async def get_response(self, *args: Any, **kwargs: Any) -> Any:
            return await asyncio.create_task(super().get_response(*args, **kwargs))

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        assert b"input-marker" in request.content
        return httpx2.Response(
            503, json={"error": {"message": "argument-marker"}}, headers={"retry-after-ms": "1"}
        )

    app = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test",
        max_retries=1,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="Support",
            model=Forwarded("test", client),
            model_settings={"retry": {"max_retries": 0}, "timeout": deadline},
        )
        with fresh_tasks(), pytest.raises(APIStatusError) as raised:
            await app.run(agent, "input-marker", scope=OWNER, channel="chat", request_id="one")
    assert attempts == 1
    assert raised.value.status_code == 503
    assert not raised.value.request.content and "authorization" not in raised.value.request.headers
    assert "argument-marker" not in str(raised.value)
    assert not await app.history(OWNER, "chat")


async def test_closed_forwarded_attempt_cannot_join_a_retry(tmp_path: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    prior: asyncio.Task[Any] | None = None
    sent: list[str] = []

    class Slow(OpenAIChatCompletionsModel):
        async def _fetch_response(self, *args: Any, **kwargs: Any) -> Any:
            entered.set()
            await release.wait()
            return await super()._fetch_response(*args, **kwargs)

    class Forwarded(OpenAIChatCompletionsModel):
        async def get_response(self, *args: Any, **kwargs: Any) -> Any:
            nonlocal prior
            if prior is None:
                prior = asyncio.create_task(Slow("first", client).get_response(*args, **kwargs))
                await entered.wait()
                raise RuntimeError("retry")
            release.set()
            await asyncio.gather(prior, return_exceptions=True)
            return await super().get_response(*args, **kwargs)

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content)["model"])
        return httpx2.Response(200, json=_chat_completion("answer").model_dump(mode="json"))

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent = Agent(
            name="Chat",
            model=Forwarded("second", client),
            model_settings={
                "retry": {"max_retries": 1, "policy": lambda _: RetryDecision(True, delay=0)}
            },
        )
        try:
            receipt = await asyncio.wait_for(
                Assistant(tmp_path / "state").run(
                    agent, "hi", scope=OWNER, channel="chat", request_id="one"
                ),
                timeout=5,
            )
        finally:
            release.set()
            if prior is not None:
                await asyncio.gather(prior, return_exceptions=True)
    assert receipt.output == "answer"
    assert sent == ["second"]


async def test_model_resolution_cannot_pass_a_forgotten_preference_to_start_hooks(
    tmp_path: Path,
) -> None:
    app = Assistant(tmp_path / "state")
    await app.set_memory(OWNER, "seat", "window", source_id="save", expected_revision=0)
    model = ScriptedModel([[assistant_message("stale")]])
    received: list[Any] = []

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> ScriptedModel:
            with ThreadPoolExecutor(max_workers=1) as worker:
                edit = app.set_memory(OWNER, "seat", None, source_id="forget", expected_revision=1)
                worker.submit(asyncio.run, edit).result()
            return model

    class Hooks(RunHooks[Any]):
        async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
            received.append(args[-1])

    with pytest.raises(Conflict):
        await app.run(
            Agent(name="Support"),
            "seat",
            scope=OWNER,
            channel="chat",
            request_id="one",
            hooks=Hooks(),
            run_config=RunConfig(model_provider=Provider()),
        )
    assert not received and not model.calls
    assert not await app.history(OWNER, "chat")


async def test_delayed_native_request_cannot_send_a_forgotten_preference(tmp_path: Path) -> None:
    app = Assistant(tmp_path / "state")
    await app.set_memory(OWNER, "seat", "window", source_id="save", expected_revision=0)
    requests: list[httpx2.Request] = []

    class Forwarded(OpenAIResponsesModel):
        async def get_response(self, *args: Any, **kwargs: Any) -> Any:
            await app.set_memory(OWNER, "seat", None, source_id="forget", expected_revision=1)
            return await asyncio.create_task(super().get_response(*args, **kwargs))

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json=_response("ok").model_dump(mode="json"))

    async with AsyncOpenAI(
        api_key="test",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        with pytest.raises(Conflict):
            await app.run(
                Agent(name="Support", model=Forwarded("test", client)),
                "seat",
                scope=OWNER,
                channel="chat",
                request_id="one",
            )
    assert not requests
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("deadline", [None, 10])
async def test_forwarded_stream_can_switch_tasks_between_events(
    tmp_path: Path, deadline: int | None
) -> None:
    messages: list[str] = []

    class Forwarded(OpenAIChatCompletionsModel):
        async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            async with aclosing(
                cast(AsyncGenerator[Any, None], super().stream_response(*args, **kwargs))
            ) as stream:
                while True:
                    try:
                        event = await asyncio.create_task(anext(stream))
                    except StopAsyncIteration:
                        return
                    if event.type == "response.output_text.delta":
                        messages.append(event.delta)
                    yield event

    def respond(request: httpx2.Request) -> httpx2.Response:
        return _as_stream(_chat_completion("window").model_dump(mode="json"))

    app = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        child = Agent(
            name="Helper", model=Forwarded("test", client), model_settings={"timeout": deadline}
        )
        model = ScriptedModel(
            [
                [function_call("helper", {"input": "seat"}, call_id="child")],
                [assistant_message("done")],
            ]
        )
        tool = child.as_tool(
            "helper", "Read seat", on_stream=lambda _: None, failure_error_function=None
        )
        result = await app.run(
            Agent(name="Parent", model=model, tools=[tool]),
            "seat",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert result.output == "done" and messages == ["window"]


@pytest.mark.parametrize("abort", [CancelledError, asyncio.CancelledError])
@pytest.mark.parametrize("group", ["none", "cause", "outer"])
async def test_redacted_connection_error_keeps_cancellation_veto(
    tmp_path: Path, abort: type[BaseException], group: str
) -> None:
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        failure = httpx2.ConnectError("argument-marker", request=request)
        if group == "outer":
            failure.__cause__ = abort()
            raise BaseExceptionGroup("Client", [failure])
        cause = BaseExceptionGroup("Client", [abort()]) if group == "cause" else abort()
        raise failure from cause

    def retry(ctx: RetryPolicyContext) -> RetryDecision:
        pytest.fail("Cancellation must bypass retry policy")

    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent[Any](
            name="Support",
            model=OpenAIResponsesModel("test", client),
            model_settings={"retry": {"policy": retry, "max_retries": 1}},
        )
        with pytest.raises((APIConnectionError, BaseExceptionGroup)) as error:
            await Assistant(tmp_path / "state").run(
                agent, "input-marker", scope=OWNER, channel="chat", request_id="one"
            )
    assert len(requests) == 1
    transport = error.value
    if isinstance(transport, BaseExceptionGroup):
        assert group == "outer"
        (transport,) = transport.exceptions
    assert isinstance(transport, APIConnectionError)
    assert transport.__cause__ is None and transport.__context__ is None
    assert transport.request.content == b""


@pytest.mark.parametrize("adapter", [OpenAIResponsesModel, OpenAIChatCompletionsModel])
@pytest.mark.parametrize("failure", ["status", "connection", "credential", "read"])
async def test_client_retry_cancellation_does_not_retain_the_request(
    tmp_path: Path,
    adapter: type[OpenAIResponsesModel] | type[OpenAIChatCompletionsModel],
    failure: str,
) -> None:
    started = asyncio.Event()
    host_error: BaseException | None = None

    async def api_key() -> str:
        nonlocal host_error
        if failure == "credential":
            # A separate HTTP retry belongs to the application callback.
            async with AsyncOpenAI(
                api_key="test",
                max_retries=1,
                http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
            ) as credential_client:
                try:
                    await credential_client.models.list()
                except asyncio.CancelledError as error:
                    host_error = error.__context__
                    raise
        return "test"

    class BrokenBody(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"{"
            raise httpx2.ReadError("Interrupted body")

        async def aclose(self) -> None:
            if not started.is_set():
                started.set()
                await asyncio.Event().wait()

    def respond(request: httpx2.Request) -> httpx2.Response:
        if failure == "read":
            return httpx2.Response(200, stream=BrokenBody())
        started.set()
        if failure == "connection":
            raise httpx2.ConnectError("Connection failed", request=request)
        return httpx2.Response(429, headers={"retry-after": "30"})

    app = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key=api_key,
        max_retries=1,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(name="Travel", model=adapter("test", client))
        task = asyncio.create_task(
            app.run(agent, "input-marker", scope=OWNER, channel="chat", request_id="one")
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
    error = caught.value
    while isinstance(error.__context__, asyncio.CancelledError):
        error = error.__context__
    if failure == "credential":
        assert isinstance(host_error, httpx2.HTTPStatusError)
    assert error.__context__ is host_error
    assert not await app.history(OWNER, "chat")


async def test_retry_processing_failure_protects_the_linked_response(tmp_path: Path) -> None:
    failure = OverflowError("Invalid retry delay")
    observed: list[BaseException | None] = []

    class RetryClient(AsyncOpenAI):
        async def _sleep_for_retry(self, **kwargs: Any) -> None:
            # Retry processing runs after the transport returns, inside the status handler.
            raise failure

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(429, text="private response")

    def decline(ctx: RetryPolicyContext) -> RetryDecision:
        observed.append(ctx.error.__context__)
        return RetryDecision(False)

    app = Assistant(tmp_path / "state")
    async with RetryClient(
        api_key="test",
        max_retries=1,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent[Any](
            name="Travel",
            model=OpenAIResponsesModel("test", client),
            model_settings={"retry": {"max_retries": 1, "policy": decline}},
        )
        with pytest.raises(OverflowError) as caught:
            await app.run(agent, "input-marker", scope=OWNER, channel="chat", request_id="one")
    assert caught.value is failure
    status = failure.__context__
    assert observed == [status]
    assert isinstance(status, APIStatusError) and status.status_code == 429
    assert not status.request.content and "authorization" not in status.request.headers
    assert not status.response.content and status.body is None
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("observer", ["on_retry", "on_call_finished"])
async def test_client_observer_interruption_protects_the_linked_failure(
    tmp_path: Path, observer: str
) -> None:
    signal = CancelledError()
    cause = LookupError("Application error")

    def interrupt(event: object) -> None:
        try:
            raise cause
        except LookupError:
            raise signal from cause

    def respond(request: httpx2.Request) -> httpx2.Response:
        if observer == "on_retry":
            raise httpx2.ConnectError("offline", request=request)
        return httpx2.Response(200, text="{private", headers={"Content-Type": "application/json"})

    class LegacyClient(AsyncOpenAI):
        async def _sleep_for_retry(self, **kwargs: Any) -> None:
            interrupt(None)

    options: dict[str, Any] = {}
    client_type = AsyncOpenAI
    if observer in inspect.signature(AsyncOpenAI).parameters:
        options[observer] = interrupt
    elif observer == "on_retry":
        client_type = LegacyClient
    else:
        pytest.skip("This client has no call completion observer")
    async with client_type(
        api_key="test",
        max_retries=1,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        **options,
    ) as client:
        app = Assistant(tmp_path / "state")
        with pytest.raises(CancelledError) as caught:
            await app.run(
                Agent(name="Support", model=OpenAIResponsesModel("test", client)),
                "input-marker",
                scope=OWNER,
                channel="chat",
                request_id="one",
            )
    assert caught.value is signal and signal.__cause__ is cause
    if cause.__context__ is not None:
        assert isinstance(cause.__context__, APIConnectionError)
        assert not cause.__context__.request.content
        assert "authorization" not in cause.__context__.request.headers
    assert not await app.history(OWNER, "chat")


async def test_an_independent_adapter_call_in_a_retry_policy_keeps_normal_behavior(
    tmp_path: Path,
) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        chat = _chat_completion("independent").model_dump(mode="json")
        chat["choices"][0]["message"]["function_call"] = {"name": "legacy", "arguments": "{}"}
        return httpx2.Response(200, json=chat)

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        adapter = OpenAIChatCompletionsModel("test", client)

        async def call(settings: ModelSettings | None = None) -> str:
            result = await adapter.get_response(
                None, "Hi", settings or ModelSettings(), [], None, [], ModelTracing.DISABLED
            )
            return str(result.output)

        ordinary = await call()
        assert "independent" in ordinary

        async def retry(ctx: RetryPolicyContext) -> RetryDecision:
            concurrent = await call()
            assert concurrent == ordinary
            return RetryDecision(True, delay=0)

        model = ScriptedModel([ConnectionError("retry"), [assistant_message("Recovered")]])
        receipt = await Assistant(tmp_path / "state").run(
            Agent(name="Support", model=model),
            "Hello",
            scope=OWNER,
            channel="chat",
            request_id="retry",
            run_config={"model_settings": {"retry": {"policy": retry, "max_retries": 1}}},
        )
        assert receipt.output == "Recovered"
        captured = model.calls[-1].model_settings
        reused = await call(captured)
        assert reused == ordinary
        result = await Runner.run(
            Agent(name="Ordinary", model=adapter, model_settings=captured),
            "Hi",
            run_config={"tracing_disabled": True},
        )
        assert result.final_output == "independent"


async def test_named_chat_function_can_finish_with_stop_until_choice_resets(tmp_path: Path) -> None:
    choices: list[object] = []
    visits: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        choices.append(json.loads(request.content).get("tool_choice"))
        chat = _chat_completion_with_tool_call(thought_signature="test").model_dump(mode="json")
        choice = chat["choices"][0]
        choice["finish_reason"] = "stop"
        choice["message"]["content"] = None
        choice["message"]["tool_calls"][0]["id"] = str(len(choices))
        return httpx2.Response(200, json=chat)

    @function_tool
    def get_weather(city: str) -> str:
        visits.append(city)
        return "Sun"

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent = Agent[Any](
            name="Weather",
            model=OpenAIChatCompletionsModel("test", client),
            model_settings=ModelSettings(tool_choice="get_weather"),
            tools=[get_weather],
        )
        with pytest.raises(TurnRejected):
            await Assistant(tmp_path / "state").run(
                agent, "weather", scope=OWNER, channel="chat", request_id="one"
            )
    assert choices == [{"type": "function", "function": {"name": "get_weather"}}, None]
    assert visits == ["Paris"]


class _CopyingChat(OpenAIChatCompletionsModel):
    """Forward settings but reconstruct the response from public fields."""

    async def get_response(self, *args: Any, **kwargs: Any) -> Any:
        result = await super().get_response(*args, **kwargs)
        return replace(result, request_id="wrapped")

    async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async for event in super().stream_response(*args, **kwargs):
            if isinstance(event, ResponseCompletedEvent):
                event = ResponseCompletedEvent.model_validate(event.model_dump())
            yield event


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("reason", ["length", None, "content_filter:SAFETY"])
async def test_truncated_function_call_cannot_execute_a_host_tool(
    tmp_path: Path, reason: str | None, wrapped: bool
) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        chat = _chat_completion_with_tool_call(thought_signature="test").model_dump(mode="json")
        chat["choices"][0]["finish_reason"] = reason
        return httpx2.Response(200, json=chat)

    @function_tool
    def get_weather(city: str) -> str:
        pytest.fail("Incomplete responses must not trigger side effects")

    assistant = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        adapter = _CopyingChat if wrapped else OpenAIChatCompletionsModel
        agent = Agent[Any](name="Support", model=adapter("test", client), tools=[get_weather])
        with pytest.raises(TurnRejected):
            await assistant.run(agent, "weather", scope=OWNER, channel="chat", request_id="one")
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize(
    "reason", ["length", "custom", "details", "error", "commentary", "chat_progress"]
)
async def test_parseable_but_truncated_decision_never_reaches_delivery(
    tmp_path: Path, reason: str
) -> None:
    text = '{"action":"notify","message":"partial"}'
    chat = _chat_completion(text).model_dump(mode="json")
    chat["choices"][0]["finish_reason"] = "length"
    if reason == "chat_progress":
        chat["choices"][0]["finish_reason"] = "stop"
        chat["choices"][0]["message"]["phase"] = "commentary"
    if reason == "custom":
        chat["choices"][0]["finish_reason"] = "tool_calls"
        chat["choices"][0]["message"]["tool_calls"] = [
            {"id": "c", "type": "custom", "custom": {"name": "status", "input": "ping"}}
        ]
    response = _response(text)
    if reason == "details":
        response.incomplete_details = IncompleteDetails(reason="content_filter")
    elif reason == "error":
        response.error = ResponseError(code="server_error", message="failed")
    elif reason == "commentary":
        response.output[0] = response.output[0].model_copy(update={"phase": "commentary"})
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    assistant = Assistant(tmp_path / "state", clock=lambda: now)
    check = await assistant.schedule(
        OWNER,
        request_id="check",
        when=now + timedelta(seconds=1),
        timezone="UTC",
        condition="offline",
    )
    now = check.due_at

    async def authorize(scope: Scope, current: Check, decision: Decision | None) -> bool:
        assert decision is None
        return True

    async def evaluate(view: CheckView) -> Decision:
        return await decide(view, facts={"online": False}, model=model)

    async def deliver(intent: Delivery) -> DeliveryResult:
        pytest.fail("A truncated decision cannot be delivered")

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert json.loads(request.content)["store"] is False
        if reason in ("length", "custom", "chat_progress"):
            return httpx2.Response(200, json=chat)
        return httpx2.Response(200, json=response.model_dump(mode="json", exclude_none=True))

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        model: Model
        if reason in ("length", "custom", "chat_progress"):
            model = OpenAIChatCompletionsModel("test", client)
        else:
            model = OpenAIResponsesModel("test", client)
        results = await assistant.drain_due(authorize=authorize, evaluate=evaluate, deliver=deliver)
    assert (await assistant.checks(OWNER)) == [check]
    assert results == [Outcome(check.occurrence_id, "retry", "TurnRejected")]


@pytest.mark.parametrize("source", ["defaults", "session", "hook"])
async def test_server_history_cannot_enter_a_local_request(tmp_path: Path, source: str) -> None:
    sent: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        pytest.fail("The request should have been rejected before dispatch")

    def add_reference(
        old: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        return [{"type": "item_reference", "id": "other"}, *new]

    class EditRequest(RunHooks[Any]):
        async def on_llm_start(
            self,
            context: Any,
            agent: Agent[Any],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            input_items.append({"id": "other"})

    class Defaults(OpenAIResponsesModel):
        def get_default_model_settings(self) -> ModelSettings:
            return (
                ModelSettings(extra_body={"previous_response_id": "other"})
                if source == "defaults"
                else ModelSettings()
            )

    assistant = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:

        class Provider(ModelProvider):
            def get_model(self, model_name: str | None) -> Defaults:
                return Defaults("test", client)

        config = RunConfig(
            model_provider=Provider(),
            session_input_callback=add_reference if source == "session" else None,
        )
        with pytest.raises(ValueError, match="local history"):
            await assistant.run(
                Agent(name="Support"),
                "hello",
                scope=OWNER,
                channel="chat",
                request_id="one",
                run_config=config,
                hooks=EditRequest() if source == "hook" else None,
            )
    assert not sent
    assert not await assistant.history(OWNER, "chat")


async def _assert_forwarded_model_rejected(app: Assistant, agent: Agent[Any], match: str) -> None:
    assert isinstance(agent.model, Model)
    delegate = agent.model

    class Wrapper(Model):
        async def get_response(self, *args: Any, **kwargs: Any) -> Any:
            return await asyncio.create_task(delegate.get_response(*args, **kwargs))

        async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            async for event in delegate.stream_response(*args, **kwargs):
                yield event

    child = agent.clone(model=Wrapper())
    with pytest.raises(ValueError, match=match):
        await app.run(child, "hi", scope=OWNER, channel="relay", request_id="direct")
    tool = child.as_tool("ask", "Ask", on_stream=lambda _: None, failure_error_function=None)
    parent = Agent(
        name="Parent",
        tools=[tool],
        model=ScriptedModel([[function_call("ask", {"input": "hi"}, call_id="child")]]),
    )
    with pytest.raises(UserError, match=match):
        await app.run(parent, "hi", scope=OWNER, channel="relay", request_id="stream")
    assert not await app.history(OWNER, "relay")


async def test_hosted_delegation_cannot_receive_assistant_tools(tmp_path: Path) -> None:
    from tests.extensions.experimental.hosted_multi_agent import test_model as hosted

    model, client = hosted._model(
        [
            hosted._created("one"),
            hosted._completed("one", [hosted._root_final_message()], sequence_number=2),
        ]
    )
    assistant = Assistant(tmp_path / "state")
    agent = Agent[Any](name="Support", model=model)
    with pytest.raises(ValueError, match="hosted multi-agent"):
        await assistant.run(agent, "hi", scope=OWNER, channel="chat", request_id="one")
    await _assert_forwarded_model_rejected(assistant, agent, "hosted multi-agent")
    assert not client.beta.responses.connect_calls
    assert not await assistant.history(OWNER, "chat")
    ordinary = await Runner.run(agent, "hi", run_config=RunConfig(tracing_disabled=True))
    assert ordinary.final_output == "done"


@pytest.mark.parametrize("adapter", [OpenAIResponsesModel, OpenAIChatCompletionsModel])
@pytest.mark.parametrize(
    "settings",
    [
        ModelSettings(extra_args={"stream": True}),
        ModelSettings(extra_body={"stream": False}),
        ModelSettings(extra_args={"extra_body": {"stream": True}}),
    ],
)
async def test_runner_owns_stream_selection(
    tmp_path: Path,
    adapter: type[OpenAIResponsesModel] | type[OpenAIChatCompletionsModel],
    settings: ModelSettings,
) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        pytest.fail("A stream override must fail before dispatch")

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent = Agent[Any](name="Support", model=adapter("test", client), model_settings=settings)
        with pytest.raises(ValueError, match="stream"):
            await Assistant(tmp_path / "state").run(
                agent, "hi", scope=OWNER, channel="chat", request_id="one"
            )


@pytest.mark.parametrize("adapter", [OpenAIResponsesModel, OpenAIChatCompletionsModel])
@pytest.mark.parametrize("payload", ["event", "error", "malformed", "cancelled_close", "done"])
async def test_stream_rejection_survives_failing_close(
    tmp_path: Path,
    adapter: type[OpenAIResponsesModel] | type[OpenAIChatCompletionsModel],
    payload: str,
) -> None:
    failed_closes = 0
    failures = 2 if payload == "cancelled_close" else 1

    class BrokenStream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            if payload == "done":
                yield b"data: [DONE]\n\n"
                return
            if payload in ("error", "cancelled_close"):
                yield b'data: {"error":{"message":"argument-marker"}}\n\n'
                return
            if payload == "malformed":
                yield b'data: {"argument-marker"\n\n'
                return
            yield (
                b'data: {"type":"error","sequence_number":1,"code":"server_error",'
                b'"param":null,"message":"argument-marker"}\n\n'
            )

        async def aclose(self) -> None:
            nonlocal failed_closes
            if failed_closes >= failures:
                return
            failed_closes += 1
            if payload in ("cancelled_close", "done"):
                closing = asyncio.get_running_loop().create_future()
                closing.cancel()
                try:
                    await closing
                except asyncio.CancelledError:
                    raise RuntimeError("close failed") from None
            if payload == "malformed":
                try:
                    raise OSError("transport closed")
                except OSError:
                    raise RuntimeError("close failed") from None
            if payload != "event":
                raise RuntimeError("close failed")
            raise httpx2.CloseError("close failed")

    class RetryingResponse(httpx2.Response):
        async def aclose(self) -> None:
            # Some HTTP client versions leave a failed close eligible for retry.
            if failed_closes < failures:
                self.is_closed = False
            await super().aclose()

    def respond(request: httpx2.Request) -> httpx2.Response:
        return RetryingResponse(
            200, stream=BrokenStream(), headers={"Content-Type": "text/event-stream"}
        )

    assistant = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        child = Agent[Any](name="Child", model=adapter("test", client)).as_tool(
            "lookup", "Look up", on_stream=lambda event: None, failure_error_function=None
        )
        parent = ScriptedModel(
            [[function_call("lookup", {"input": "input-marker"}, call_id="parent")]]
        )
        agent = Agent[Any](name="Parent", model=parent, tools=[child])
        with pytest.raises(TurnRejected) as caught:
            await assistant.run(agent, "hi", scope=OWNER, channel="chat", request_id="one")
    _assert_redacted(caught.value)
    assert failed_closes == failures
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("nested", [False, True])
async def test_request_overrides_cannot_enable_hosted_delegation(
    tmp_path: Path, nested: bool
) -> None:
    model = ScriptedModel([[assistant_message("unexpected")]])
    body = {"multi_agent": {"enabled": True}}
    settings = (
        ModelSettings(extra_args={"extra_body": body}) if nested else ModelSettings(extra_body=body)
    )
    agent = Agent[Any](name="Support", model=model, model_settings=settings)
    with pytest.raises(ValueError, match="hosted multi-agent"):
        await Assistant(tmp_path / "state").run(
            agent, "hi", scope=OWNER, channel="chat", request_id="one"
        )
    assert not model.calls


@pytest.mark.parametrize(
    "source",
    [
        "refusal",
        "call_id",
        "key",
        "value",
        "child",
        "overflow",
        "repeated_overflow",
        "metadata",
        "provider_data",
        "search",
        "bad_name",
        "failed_call",
        "failed_answer",
        "invalid_container",
        "invalid_item",
        "stream_invalid_item",
        "stream_fallback",
        "request_id",
        "stream_request_id",
        "invalid_usage",
        "nested_usage",
        "nested_usage_without_count",
        "negative_cache_usage",
        "empty_request_usages",
        "invalid_request_usages",
        "stream_request_count",
        "failed_usage",
        "stream_usage",
        "stream_failed_usage",
        "stream_incomplete_usage",
        "provider_error",
        "stream_error",
        "stream_failure",
        "missing_id",
        "raw_surrogate",
        "null",
        "object",
        "array",
        "empty",
    ],
)
async def test_invalid_response_cannot_run_tools_or_expose_the_profile(
    tmp_path: Path, source: str, recwarn: pytest.WarningsRecorder
) -> None:
    effects: list[str] = []
    worker = ScriptedModel([[assistant_message("unexpected")]])
    child = Agent(name="Worker", model=worker).as_tool("lookup", "Look up")

    @function_tool(defer_loading=True)
    def deferred() -> str:
        return "ok"

    @function_tool
    def act() -> str:
        effects.append("called")
        return "ok"

    async def approve(scope: Scope, changes: Changes) -> bool:
        effects.append("approved")
        return True

    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if len(requests) > 1:
            return httpx2.Response(
                200, json=get_response_obj([assistant_message("done")]).model_dump(mode="json")
            )
        response = get_response_obj(
            [assistant_message("ok"), function_call("act", {}, call_id="c")]
        )
        body = response.model_dump(mode="json")
        message, call = body["output"]
        marker = "argument-marker\udc00"
        if source == "refusal":
            message["content"] = [{"type": "refusal", "refusal": marker}]
        elif source == "call_id":
            call["call_id"] = marker
        elif source == "child":
            call.update(name="lookup", arguments=json.dumps({"input": marker, "x": float("nan")}))
        elif source == "overflow":
            call["arguments"] = '{"x": 1e999}'
        elif source == "repeated_overflow":
            # A tool can inspect all members, not just the last value in the dictionary.
            call["arguments"] = '{"x": {"delay": 1e999, "delay": 0}}'
        elif source in ("metadata", "provider_data"):
            call[source] = {"score": "overflow-marker"}
        elif source == "search":
            body["output"].insert(
                0,
                {
                    "type": "tool_search_call",
                    "id": "ts",
                    "status": "completed",
                    "execution": "server",
                    "arguments": {"score": "overflow-marker"},
                },
            )
        elif source == "bad_name":
            call["name"] = ["argument-marker"]
        elif source == "failed_call":
            call["status"] = "failed"
        elif source == "failed_answer":
            message["status"] = "failed"
            body["output"] = [message]
        elif source == "invalid_container":
            body["output"] = marker
        elif source in ("invalid_item", "stream_invalid_item", "stream_fallback"):
            body["output"].append(marker)
        elif source in ("request_id", "stream_request_id"):
            body["_request_id"] = {"name": "argument-marker"}
        elif source in ("provider_error", "stream_failure"):
            body["status"] = "failed"
            body["error"] = {"code": "server_error", "message": "argument-marker"}
        elif source == "stream_error":
            event = {
                "type": "error",
                "sequence_number": 0,
                "code": "server_error",
                "param": None,
                "message": "argument-marker",
            }
            return httpx2.Response(
                200,
                text=f"data: {json.dumps(event)}\n\n",
                headers={"content-type": "text/event-stream"},
            )
        elif source == "empty_request_usages":
            body["usage"]["_agents_sdk_request_usages"] = []
        elif source == "invalid_request_usages":
            body["usage"]["_agents_sdk_request_usages"] = [{"input_tokens": "argument-marker"}]
        elif source == "stream_request_count":
            body["usage"]["_agents_sdk_request_count"] = 8
        elif source in ("nested_usage", "nested_usage_without_count", "negative_cache_usage"):
            if source == "nested_usage_without_count":
                del body["usage"]["input_tokens_details"]["cache_write_tokens"]
            body["usage"]["input_tokens_details"]["cache_write_tokens_details"] = {
                "ttl_12h_tokens": -1 if source == "negative_cache_usage" else "argument-marker",
                "ttl_30m_tokens": 2,
            }
        elif source.endswith("_usage"):
            body["status"] = (
                "failed"
                if "failed" in source
                else "incomplete"
                if "incomplete" in source
                else "completed"
            )
            if source.startswith("stream_"):
                body["usage"]["output_tokens_details"]["reasoning_tokens"] = "argument-marker"
            else:
                body["usage"]["input_tokens_details"]["cached_tokens"] = "argument-marker"
        elif source == "missing_id":
            call["call_id"] = None
        elif source == "raw_surrogate":
            call["arguments"] = '{"x":"argument-marker\udc00"}'
        elif source in ("null", "object", "array", "empty"):
            call["arguments"] = {
                "null": None,
                "object": {"x": "argument-marker"},
                "array": "[]",
                "empty": "",
            }[source]
        else:
            edit = {"key": "tone", "value": "concise", "x": float("nan"), source: marker}
            call.update(name="remember", arguments=json.dumps(edit))
        if source.startswith("stream_"):
            events: list[dict[str, Any]] = []
            if source == "stream_fallback":
                for index, item in enumerate(body["output"]):
                    events.append(
                        {
                            "type": "response.output_item.done",
                            "sequence_number": index,
                            "output_index": index,
                            "item": item,
                        }
                    )
                body["output"] = []
            status = body.get("status") or "completed"
            events.append(
                {"type": f"response.{status}", "sequence_number": len(events), "response": body}
            )
            data = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
            return httpx2.Response(
                200, text=data + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"}
            )
        return httpx2.Response(
            200,
            content=json.dumps(body).replace('"overflow-marker"', "1e999"),
            headers={"content-type": "application/json"},
        )

    assistant = Assistant(tmp_path / "state")
    profile = await assistant.set_memory(
        OWNER, "name", "profile-marker", source_id="old", expected_revision=0
    )
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent = Agent[Any](
            name="Support",
            model=OpenAIResponsesModel("test", client),
            tools=[ToolSearchTool(), deferred, act] if source == "search" else [act, child],
            model_settings=ModelSettings(preserve_raw_usage=True),
        )
        if source.startswith("stream_"):
            tool = agent.as_tool(
                "worker", "Work", on_stream=lambda event: None, failure_error_function=None
            )
            parent = ScriptedModel(
                [[function_call("worker", {"input": "input-marker"}, call_id="parent")]]
            )
            agent = Agent(name="Parent", model=parent, tools=[tool])
        with pytest.raises(TurnRejected) as error:
            await assistant.run(
                agent, "hi", scope=OWNER, channel="chat", request_id="one", approve=approve
            )
    assert not effects and not worker.calls and len(requests) == 1
    assert not await assistant.history(OWNER, "chat")
    assert await assistant.profile(OWNER) == profile
    _assert_redacted(error.value)
    assert not any("argument-marker" in str(w.message) for w in recwarn)


@pytest.mark.parametrize(
    ("stream", "field", "value", "retry"),
    [
        *[
            (stream, "arguments", arguments, retry)
            for stream in (False, True)
            for arguments, retry in [
                (None, None),
                ('{"city":"argument-marker\udc00"}', None),
                ({"city": "argument-marker"}, False),
                ({"city": "argument-marker"}, True),
            ]
        ],
        (False, "envelope", "argument-marker", False),
        (False, "envelope", "argument-marker", True),
        (False, "provider_error", {"message": "argument-marker"}, False),
        (True, "provider_error", {}, False),
        (False, "duplicate_choice", 0, False),
        (True, "duplicate_choice", 0, False),
        (True, "extra_choice", 1, False),
        (True, "choice_index", 1, False),
        (False, "extra_content", ["argument-marker"], None),
        (False, "call_arguments", "argument-marker", None),
        (True, "function_input", "argument-marker", None),
        (False, "namespace", "other", None),
        (True, "function_namespace", "other", None),
        (True, "caller", {"type": "program", "caller_id": "other"}, None),
        (False, "function_id", "other", None),
        (False, "custom", {"name": "other", "input": "argument-marker"}, None),
        (True, "custom", {"name": "other", "input": "argument-marker"}, None),
        (False, "phase", "commentary", None),
        (True, "phase", "commentary", None),
        (False, "reasoning_content", ["argument-marker"], None),
        (True, "reasoning_content", ["argument-marker"], None),
        (False, "thinking_blocks", [{"signature": ["argument-marker"]}], None),
        (True, "thinking_blocks", [{"thinking": ["argument-marker"]}], None),
        (True, "missing_id", None, False),
        (True, "missing_name", None, False),
        (True, "missing_calls", None, False),
    ],
)
async def test_chat_rejects_invalid_output_without_exposing_inputs(
    tmp_path: Path,
    stream: bool,
    field: str,
    value: Any,
    retry: bool | None,
    recwarn: pytest.WarningsRecorder,
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(
        OWNER, "name", "profile-marker", source_id="old", expected_revision=0
    )
    effects: list[str] = []
    seen: list[Exception] = []

    class ObservedChat(OpenAIChatCompletionsModel):
        def get_retry_advice(self, request: ModelRetryAdviceRequest) -> ModelRetryAdvice | None:
            _assert_redacted(request.error)
            return super().get_retry_advice(request)

    def policy(ctx: RetryPolicyContext) -> RetryDecision:
        _assert_redacted(ctx.error)
        seen.append(ctx.error)
        return RetryDecision(retry is True, delay=0)

    @function_tool
    def get_weather(city: str) -> str:
        effects.append(city)
        return "ok"

    def respond(request: httpx2.Request) -> httpx2.Response:
        if field == "envelope" and not seen:
            return httpx2.Response(200, json=value)
        completion = (
            _chat_completion("done")
            if seen
            else _chat_completion_with_tool_call(thought_signature="test")
        )
        body = completion.model_dump(mode="json")
        choice = body["choices"][0]
        if not seen:
            message = choice["message"]
            call = message["tool_calls"][0]
            call["function"]["arguments"] = '{"city":"argument-marker"}'
            if field.startswith("missing_"):
                # Visible text would prevent the retry policy from running.
                message["content"] = None
            if field == "arguments":
                call["function"]["arguments"] = value
            elif field == "call_arguments":
                call["arguments"] = value
            elif field.startswith("function_"):
                call["function"][field.removeprefix("function_")] = value
            elif field == "custom":
                choice["finish_reason"] = "stop"
                message["content"] = None
                call["custom"] = value
            elif field == "provider_error":
                body["error"] = value
            elif field == "duplicate_choice":
                body["choices"].append(
                    {
                        "index": value,
                        "finish_reason": "content_filter",
                        "message": {"role": "assistant", "content": None},
                    }
                )
            elif field == "extra_choice":
                body["choices"].append({**choice, "index": value})
            elif field == "choice_index":
                choice["index"] = value
            elif field in ("extra_content", "namespace", "caller"):
                call[field] = value
            elif field == "missing_id":
                del call["id"]
            elif field == "missing_name":
                del call["function"]["name"]
            elif field == "missing_calls":
                message["tool_calls"] = None
            else:
                message[field] = value
            if stream:
                call["index"] = 0
        if stream:
            return _as_stream(body)
        return httpx2.Response(
            200, content=json.dumps(body), headers={"content-type": "application/json"}
        )

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent = Agent[Any](
            name="Weather",
            model=ObservedChat(
                "test",
                client,
                buffer_streamed_tool_calls=field.startswith("missing_"),
                strict_feature_validation=field in ("extra_choice", "choice_index"),
            ),
            tools=[get_weather],
            model_settings={
                "retry": {"max_retries": 1 if retry is not None else 0, "policy": policy},
                "timeout": 10 if field == "duplicate_choice" else None,
                "tool_choice": "get_weather" if field == "custom" else None,
            },
        )
        if stream:
            tool = agent.as_tool(
                "lookup", "Look up", on_stream=lambda event: None, failure_error_function=None
            )
            parent = ScriptedModel(
                [
                    [function_call("lookup", {"input": "input-marker"}, call_id="child")],
                    [assistant_message("done")],
                ]
            )
            agent = Agent(name="Parent", model=parent, tools=[tool])
        turn = assistant.run(agent, "hi", scope=OWNER, channel="chat", request_id="one")
        if retry:
            assert (await turn).output == "done"
        else:
            with (
                fresh_tasks() if field == "duplicate_choice" else nullcontext(),
                pytest.raises(TurnRejected) as caught,
            ):
                await turn
            _assert_redacted(caught.value)
            assert not await assistant.history(OWNER, "chat")
    assert not effects
    assert not any("argument-marker" in str(w.message) for w in recwarn)
    if retry is not None:
        (error,) = seen
        _assert_redacted(error)


@pytest.mark.parametrize("failure", ["image", "text", "header", "body", "argument", "transform"])
async def test_request_error_omits_tool_output_and_input(tmp_path: Path, failure: str) -> None:
    errors: list[Exception] = []
    requests: list[httpx2.Request] = []

    class Metadata(BaseModel):
        note: bytes

    extra_args: dict[str, Any] = {}
    if failure == "argument":
        extra_args["argument-marker"] = 64
    elif failure == "transform":
        extra_args["metadata"] = Metadata(note=b"argument-marker\xff")

    @function_tool
    def get_weather(city: str) -> ToolOutputImage | str:
        if failure == "text":
            return "argument-marker\udc80"
        return ToolOutputImage(file_id="argument-marker")

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        body = _chat_completion_with_tool_call(thought_signature="test").model_dump(mode="json")
        return httpx2.Response(200, json=body)

    def policy(ctx: RetryPolicyContext) -> RetryDecision:
        errors.append(ctx.error)
        _assert_redacted(ctx.error, UserError)
        return RetryDecision(False)

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent = Agent[Any](
            name="Weather",
            model=OpenAIChatCompletionsModel("test", client),
            tools=[get_weather],
            model_settings=ModelSettings(
                retry={"max_retries": 1, "policy": policy},
                extra_headers={"X-Label": "café"} if failure == "header" else None,
                extra_body={"score": float("nan")} if failure == "body" else None,
                extra_args=extra_args,
            ),
        )
        with pytest.raises(UserError) as error:
            await Assistant(tmp_path / "state").run(
                agent, "input-marker", scope=OWNER, channel="chat", request_id="one"
            )
    assert len(requests) == (1 if failure in ("image", "text") else 0)
    assert errors == [error.value]
    _assert_redacted(error.value, UserError)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("adapter", [OpenAIResponsesModel, OpenAIChatCompletionsModel])
@pytest.mark.parametrize("invalid_count", ["invalid", -1])
async def test_invalid_usage_cannot_replay_a_finished_response(
    tmp_path: Path,
    adapter: type[OpenAIResponsesModel] | type[OpenAIChatCompletionsModel],
    stream: bool,
    invalid_count: str | int,
) -> None:
    requests = 0

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal requests
        requests += 1
        if adapter is OpenAIResponsesModel:
            body = get_response_obj([assistant_message("done")]).model_dump(mode="json")
            body["status"] = "completed"
        else:
            body = _chat_completion("done").model_dump(mode="json")
        if requests == 1:
            body["usage"]["total_tokens"] = invalid_count
        return _as_stream(body) if stream else httpx2.Response(200, json=body)

    app = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent = Agent[Any](
            name="Travel",
            model=adapter("test", client),
            model_settings={
                "retry": {"max_retries": 1, "policy": lambda _: RetryDecision(True, delay=0)}
            },
        )
        if stream:
            tool = agent.as_tool(
                "lookup", "Look up", on_stream=lambda _: None, failure_error_function=None
            )
            parent = ScriptedModel([[function_call("lookup", {"input": "hi"}, call_id="one")]])
            agent = Agent(name="Parent", model=parent, tools=[tool])
        with pytest.raises(TurnRejected):
            await app.run(agent, "hi", scope=OWNER, channel="chat", request_id="one")
    assert requests == 1
    assert not await app.history(OWNER, "chat")


def _as_stream(body: dict[str, Any]) -> httpx2.Response:
    if body.get("object") == "chat.completion":
        body["object"] = "chat.completion.chunk"
        for choice in body["choices"]:
            if "message" in choice:
                choice["delta"] = choice.pop("message")
    else:
        body = {"type": f"response.{body['status']}", "response": body, "sequence_number": 1}
    return httpx2.Response(
        200,
        text=f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n",
        headers={"content-type": "text/event-stream"},
    )


def _broken_stream(
    failure: str, response: dict[str, Any] | None = None, *, reported: asyncio.Event | None = None
) -> httpx2.Response:
    class Stream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            if response is not None:
                event = {"type": "response.completed", "response": response, "sequence_number": 1}
                yield f"data: {json.dumps(event)}\n\n".encode()
                raise httpx2.ReadError("argument-marker")
            chunk = _chat_completion("status").model_dump(mode="json")
            chunk["object"] = "chat.completion.chunk"
            choice = chunk["choices"][0]
            choice["delta"] = choice.pop("message")
            usage = chunk.pop("usage")
            yield f"data: {json.dumps(chunk)}\n\n".encode()
            chunk.update(choices=[], usage=usage)
            yield f"data: {json.dumps(chunk)}\n\n".encode()
            # The last report was valid. The stream fails before [DONE].
            if failure == "read":
                raise httpx2.ReadError("argument-marker")
            if failure == "timeout":
                raise httpx2.ReadTimeout("argument-marker")
            if failure == "cancel":
                assert reported is not None
                reported.set()
                await asyncio.Event().wait()
            elif failure == "deadline":
                await asyncio.Event().wait()
            elif failure == "decode":
                yield b'data: {"argument-marker":\n\n'
            elif failure == "provider":
                yield b'data: {"error":{"message":"argument-marker"}}\n\n'
            else:
                if failure == "changed_id":
                    chunk["id"] = "other"
                    usage.update(prompt_tokens=101, completion_tokens=8, total_tokens=109)
                elif failure == "negative_usage":
                    usage["prompt_tokens_details"]["cached_tokens"] = -1
                else:
                    usage["prompt_tokens"] = "argument-marker"
                yield f"data: {json.dumps(chunk)}\n\n".encode()

    return httpx2.Response(200, stream=Stream(), headers={"content-type": "text/event-stream"})


@pytest.mark.parametrize(
    ("stream", "adapter", "retry", "failure"),
    [
        (stream, adapter, retry, failure)
        for stream in (False, True)
        for adapter, retry, failure in (
            (OpenAIResponsesModel, False, "incomplete"),
            (OpenAIChatCompletionsModel, False, "length"),
            (OpenAIResponsesModel, True, "incomplete"),
            (OpenAIResponsesModel, False, "arguments"),
            (OpenAIResponsesModel, True, "malformed"),
            (OpenAIChatCompletionsModel, True, "legacy"),
        )
    ]
    + [(True, OpenAIResponsesModel, False, "read")]
    + [
        (True, OpenAIChatCompletionsModel, False, failure)
        for failure in (
            "read",
            "timeout",
            "deadline",
            "cancel",
            "decode",
            "provider",
            "invalid_usage",
            "negative_usage",
            "changed_id",
        )
    ],
)
async def test_rejected_child_keeps_only_numeric_usage(
    tmp_path: Path,
    stream: bool,
    adapter: type[OpenAIResponsesModel] | type[OpenAIChatCompletionsModel],
    retry: bool,
    failure: str,
) -> None:
    reports: list[tuple[int, int, list[int]]] = []
    rejected: list[Exception] = []
    reported = asyncio.Event()
    guardrail_failure = RuntimeError("check failed")

    @input_guardrail
    async def stop_after_report(context: Any, agent: Any, text: Any) -> GuardrailFunctionOutput:
        await asyncio.wait_for(reported.wait(), timeout=10)
        raise guardrail_failure

    class Hooks(RunHooks[Any]):
        async def on_agent_end(
            self, context: AgentHookContext[Any], agent: Agent[Any], output: Any
        ) -> None:
            if agent.name != "Parent":
                return
            usage = context.usage
            reports.append(
                (
                    usage.requests,
                    usage.total_tokens,
                    [u.total_tokens for u in usage.request_usage_entries],
                )
            )
            assert usage.input_tokens_details.cached_tokens == 2
            if adapter is OpenAIResponsesModel:
                first = usage.request_usage_entries[0]
                writes = first.input_tokens_details.cache_write_tokens_details
                assert writes is not None
                assert (writes.ttl_12h_tokens, writes.ttl_30m_tokens) == (1, 3)
            assert "argument-marker" not in repr(usage)

    def policy(ctx: RetryPolicyContext) -> RetryDecision:
        rejected.append(ctx.error)
        return RetryDecision(retry, delay=0)

    def report(context: RunContextWrapper[Any], error: Exception) -> str:
        if not rejected:
            rejected.append(error)
        return "unavailable"

    def respond(request: httpx2.Request) -> httpx2.Response:
        if rejected:
            if adapter is OpenAIResponsesModel:
                body = get_response_obj([assistant_message("success")]).model_dump(mode="json")
                body["status"] = "completed"
                body["usage"].update(input_tokens=5, output_tokens=3, total_tokens=8)
            else:
                body = _chat_completion("success").model_dump(mode="json")
                body["usage"].update(prompt_tokens=5, completion_tokens=3, total_tokens=8)
                body["usage"]["prompt_tokens_details"] = None
            return _as_stream(body) if stream else httpx2.Response(200, json=body)
        if adapter is OpenAIResponsesModel:
            body = get_response_obj([]).model_dump(mode="json")
            body["status"] = "incomplete" if failure == "incomplete" else "completed"
            if failure == "read":
                body["output"] = [assistant_message("status").model_dump(mode="json")]
            elif failure != "incomplete":
                item = function_call("act", "[]", call_id="bad").model_dump(mode="json")
                if failure == "malformed":
                    item["arguments"] = {"argument-marker": True}
                body["output"] = [item]
            body["usage"].update(input_tokens=7, output_tokens=5, total_tokens=12)
            details = body["usage"]["input_tokens_details"]
            details["cache_write_tokens"] = 4
            details["cache_write_tokens_details"] = {
                "ttl_12h_tokens": 1,
                "ttl_30m_tokens": 3,
                "extra": "argument-marker",
            }
        else:
            body = _chat_completion("").model_dump(mode="json")
            if failure == "legacy":
                body["choices"][0]["message"]["function_call"] = {"name": "act", "arguments": "{}"}
            elif failure == "length":
                body["choices"][0]["finish_reason"] = "length"
                body["choices"][0]["message"]["content"] = None
            else:
                return _broken_stream(failure, reported=reported)
            details = body["usage"]["prompt_tokens_details"]
        details.update(cached_tokens=2, extra="argument-marker")
        if failure == "read":
            return _broken_stream(failure, body)
        return _as_stream(body) if stream else httpx2.Response(200, json=body)

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        child = Agent[Any](
            name="Child",
            model=adapter("test", client),
            input_guardrails=[stop_after_report] if failure == "cancel" else [],
            model_settings={
                "retry": {"max_retries": 1, "policy": policy},
                "timeout": 1 if failure == "deadline" else None,
            },
        ).as_tool(
            "lookup",
            "Look up",
            on_stream=(lambda event: None) if stream else None,
            failure_error_function=report,
        )
        parent = ScriptedModel(
            [
                [function_call("lookup", {"input": "input-marker"}, call_id="child")],
                [assistant_message("done")],
            ]
        )
        receipt = await Assistant(tmp_path / "state").run(
            Agent(name="Parent", model=parent, tools=[child]),
            "hi",
            scope=OWNER,
            channel="chat",
            request_id="one",
            hooks=Hooks(),
            run_config=RunConfig(tracing={}),
        )
        assert receipt.output == "done"
    spans = [span.export() for span in fetch_ordered_spans()]
    assert "argument-marker" not in repr(spans)
    assert any(
        span and (span["span_data"].get("usage") or {}).get("total_tokens") == 12 for span in spans
    )
    # A completed Responses request needs explicit replay approval, even on bad arguments.
    retried = retry and failure != "malformed"
    assert reports == ([(4, 20, [12, 8])] if retried else [(3, 12, [12])])
    (error,) = rejected
    if failure == "cancel":
        assert error is guardrail_failure
    elif failure in ("read", "timeout", "deadline"):
        expected = {
            "read": APIConnectionError,
            "timeout": APITimeoutError,
            "deadline": ModelTimeoutError,
        }
        assert isinstance(error, expected[failure])
        assert getattr(error, "run_data", None) is None
        assert error.__context__ is None and error.__cause__ is None
    else:
        _assert_redacted(error)
    assert "argument-marker" not in repr(vars(error))


class _CopyingResponses(OpenAIResponsesModel):
    async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async for event in super().stream_response(*args, **kwargs):
            if isinstance(event, ResponseCompletedEvent):
                event = ResponseCompletedEvent.model_validate_json(event.model_dump_json())
            yield event


async def _parent_usage(tmp_path: Path, child: FunctionTool) -> Usage:
    reports: list[Usage] = []

    class Hooks(RunHooks[Any]):
        async def on_agent_end(
            self, context: AgentHookContext[Any], agent: Agent[Any], output: Any
        ) -> None:
            if agent.name == "Parent":
                reports.append(context.usage)

    parent = ScriptedModel(
        [[function_call("lookup", {"input": "hi"}, call_id="child")], [assistant_message("done")]]
    )
    receipt = await Assistant(tmp_path / "state").run(
        Agent(name="Parent", model=parent, tools=[child]),
        "hi",
        scope=OWNER,
        channel="chat",
        request_id="one",
        hooks=Hooks(),
    )
    assert receipt.output == "done"
    (usage,) = reports
    return usage


@pytest.mark.parametrize("source", ["negative", "reserved", "adapter", "valid"])
async def test_child_stream_checks_usage_without_a_native_adapter(
    tmp_path: Path, source: str
) -> None:
    errors: list[Exception] = []

    def recover(context: RunContextWrapper[Any], error: Exception) -> str:
        errors.append(error)
        return "unavailable"

    counts = Usage(requests=1, input_tokens=7, output_tokens=5, total_tokens=12)
    if source == "adapter":
        # An SDK adapter can report a batch. A provider payload cannot set its request count.
        aggregate = Usage()
        aggregate.add(counts)
        aggregate.add(counts)
        step = ModelStep(output=[assistant_message("answer")], usage=aggregate)
    else:
        response = get_response_obj([assistant_message("answer")], usage=counts)
        response.status = "completed"
        assert response.usage is not None
        if source == "negative":
            response.usage.output_tokens_details.reasoning_tokens = -1
        if source == "reserved":
            response.usage = response.usage.model_copy(update={"_agents_sdk_request_count": 77})
        event = ResponseCompletedEvent(
            type="response.completed", response=response, sequence_number=0
        )
        step = ModelStep.stream([event])
    child = Agent[Any](name="Child", model=ScriptedModel([step])).as_tool(
        "lookup", "Look up", on_stream=lambda _: None, failure_error_function=recover
    )

    usage = await _parent_usage(tmp_path, child)
    expected = {"valid": [12], "adapter": [12, 12]}.get(source, [])
    assert [type(error) for error in errors] == ([] if expected else [TurnRejected])
    assert usage.requests == (4 if source == "adapter" else 3)
    assert usage.total_tokens == sum(expected)
    assert [entry.total_tokens for entry in usage.request_usage_entries] == expected
    assert usage.output_tokens_details.reasoning_tokens == 0


@pytest.mark.parametrize("source", ["http", "websocket", "scripted", "wrapper", "failed"])
async def test_child_rejects_usage_for_a_different_response(tmp_path: Path, source: str) -> None:
    errors: list[Exception] = []
    requests = 0

    def recover(context: RunContextWrapper[Any], error: Exception) -> str:
        errors.append(error)
        return "unavailable"

    start = get_response_obj([], response_id="first")
    start.status = "in_progress"
    start.usage = None
    other = get_response_obj(
        [assistant_message("answer")],
        response_id="argument-marker",
        usage=Usage(input_tokens=101, output_tokens=8, total_tokens=109),
    )
    other.status = "completed"
    created = ResponseCreatedEvent(type="response.created", response=start, sequence_number=0)
    completed = ResponseCompletedEvent(type="response.completed", response=other, sequence_number=1)
    frames = [created.model_dump_json(), completed.model_dump_json()]
    if source == "failed":
        other.status = "failed"
        other.output = []
        other.error = ResponseError(code="server_error", message="unavailable")
        frames[-1] = ResponseFailedEvent(
            type="response.failed", response=other, sequence_number=1
        ).model_dump_json()
    elif source == "wrapper":
        # The native adapter confirms a legitimate report before the wrapper switches IDs.
        original = _response("answer", response_id="first")
        original.status = "completed"
        frames[-1] = completed.model_copy(update={"response": original}).model_dump_json()

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal requests
        requests += 1
        return httpx2.Response(
            200,
            text="".join(f"data: {frame}\n\n" for frame in frames),
            headers={"content-type": "text/event-stream"},
        )

    class SocketModel(OpenAIResponsesWSModel):
        async def _open_websocket_connection(self, *args: Any, **kwargs: Any) -> DummyWSConnection:
            return DummyWSConnection(frames.copy())

    class Wrapper(OpenAIResponsesModel):
        async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            async with aclosing(
                cast(AsyncGenerator[Any, None], super().stream_response(*args, **kwargs))
            ) as stream:
                async for event in stream:
                    yield completed if isinstance(event, ResponseCompletedEvent) else event

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        # A direct WebSocket call consumes its events inside the adapter.
        model: Model
        if source == "websocket":
            model = SocketModel("test", cast(Any, DummyWSClient()))
        elif source == "scripted":
            model = ScriptedModel([ModelStep.stream([created, completed])])
        else:
            model = (Wrapper if source == "wrapper" else OpenAIResponsesModel)("test", client)
        child = Agent[Any](
            name="Child",
            model=model,
            model_settings={
                "retry": {"max_retries": 1, "policy": lambda _: RetryDecision(True, delay=0)}
            },
        ).as_tool(
            "lookup",
            "Look up",
            on_stream=None if source == "websocket" else lambda _: None,
            failure_error_function=recover,
        )
        usage = await _parent_usage(tmp_path, child)

    (error,) = errors
    _assert_redacted(error)
    if source in ("http", "wrapper", "failed"):
        assert requests == 1
    # A created event alone confirms no charge. Keep the wrapper's original report.
    assert (usage.requests, usage.total_tokens) == ((3, 24) if source == "wrapper" else (2, 0))


@pytest.mark.parametrize("deadline", [None, 5.0])
async def test_nested_stream_overflow_keeps_reported_usage(
    tmp_path: Path, deadline: float | None
) -> None:
    failures: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        # Chat can report usage before the SDK finishes emitting the converted events.
        body = _chat_completion("answer").model_dump(mode="json")
        body["usage"].update(prompt_tokens=7, completion_tokens=5, total_tokens=12)
        return _as_stream(body)

    async def block(payload: Any) -> None:
        if payload["event"].type == "raw_response_event":
            await asyncio.Event().wait()

    def report(context: RunContextWrapper[Any], error: Exception) -> str:
        failures.append(str(error))
        return "unavailable"

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        child = Agent(
            name="Child",
            model=OpenAIChatCompletionsModel("test", client),
            model_settings=ModelSettings(timeout=deadline),
        ).as_tool(
            "lookup",
            "Look up",
            on_stream=block,
            on_stream_max_pending_events=1,
            failure_error_function=report,
        )
        usage = await asyncio.wait_for(_parent_usage(tmp_path, child), timeout=10)

    (failure,) = failures
    assert "on_stream_max_pending_events=1" in failure
    assert (usage.requests, usage.total_tokens) == (3, 12)


@pytest.mark.parametrize("status", ["incomplete", "completed"])
@pytest.mark.parametrize("adapter", [OpenAIResponsesModel, _CopyingResponses])
async def test_partial_streamed_call_keeps_terminal_usage_without_dispatch(
    tmp_path: Path, status: str, adapter: type[OpenAIResponsesModel]
) -> None:
    rejected: list[Exception] = []

    def report(context: RunContextWrapper[Any], error: Exception) -> str:
        rejected.append(error)
        return "unavailable"

    @function_tool
    def act() -> str:
        pytest.fail("An incomplete tool call must never run")

    def respond(request: httpx2.Request) -> httpx2.Response:
        body = get_response_obj([]).model_dump(mode="json")
        body["status"] = status
        body["usage"].update(input_tokens=7, output_tokens=5, total_tokens=12)
        body["usage"]["input_tokens_details"]["extra"] = "argument-marker"
        item = function_call("act", '{"arg":', call_id="partial").model_dump(mode="json")
        item["status"] = "incomplete"
        if status == "incomplete":
            body["output"] = [item]
        # An empty completed response falls back to the streamed item.
        events = [
            {
                "type": "response.output_item.done",
                "item": item,
                "output_index": 0,
                "sequence_number": 0,
            },
            {"type": f"response.{status}", "response": body, "sequence_number": 1},
        ]
        return httpx2.Response(
            200,
            text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        child = Agent[Any](name="Child", model=adapter("test", client), tools=[act]).as_tool(
            "lookup", "Look up", on_stream=lambda event: None, failure_error_function=report
        )
        usage = await _parent_usage(tmp_path, child)
    assert (usage.requests, usage.total_tokens) == (3, 12)
    assert "argument-marker" not in repr(usage)
    (error,) = rejected
    _assert_redacted(error)


@pytest.mark.parametrize("failure", ["eof", "error", "failed"])
async def test_stream_that_never_completes_hides_child_input_and_provider_data(
    tmp_path: Path, failure: str
) -> None:
    errors: list[Exception] = []

    def report(context: RunContextWrapper[Any], error: Exception) -> str:
        errors.append(error)
        return "unavailable"

    response = get_response_obj([], response_id="argument-marker")
    event: ResponseFailedEvent | ResponseErrorEvent | ResponseCreatedEvent
    if failure == "failed":
        response.status = "failed"
        response.error = ResponseError(code="server_error", message="argument-marker")
        event = ResponseFailedEvent(type="response.failed", response=response, sequence_number=1)
    elif failure == "error":
        event = ResponseErrorEvent(
            type="error",
            code="server_error",
            param=None,
            message="argument-marker",
            sequence_number=1,
        )
    else:
        event = ResponseCreatedEvent(type="response.created", response=response, sequence_number=1)

    child = Agent(name="Child", model=ScriptedModel([ModelStep.stream([event])])).as_tool(
        "lookup", "Look up", on_stream=lambda event: None, failure_error_function=report
    )
    parent = ScriptedModel(
        [
            [function_call("lookup", {"input": "input-marker"}, call_id="child")],
            [assistant_message("done")],
        ]
    )
    await Assistant(tmp_path / "state").run(
        Agent(name="Parent", model=parent, tools=[child]),
        "hi",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    (error,) = errors
    _assert_redacted(error)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "failure",
    [
        "rate_limit",
        "invalid_date",
        "charset",
        "veto",
        "timeout",
        "client_deadline",
        "deadline",
        "invalid",
        "deep",
        "integer",
        "schema",
    ],
)
async def test_transport_failure_preserves_only_the_retry_signals(
    tmp_path: Path, stream: bool, failure: str
) -> None:
    observations: list[RetryPolicyContext] = []
    digit_limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
    if failure == "integer" and not digit_limit:
        pytest.skip("Python's integer string limit is disabled.")

    async def respond(request: httpx2.Request) -> httpx2.Response:
        if observations:
            if stream:
                return _as_stream(_chat_completion("success").model_dump(mode="json"))
            body = get_response_obj([assistant_message("success")]).model_dump(mode="json")
            body["status"] = "completed"
            return httpx2.Response(200, json=body)
        if failure == "deadline":
            await asyncio.Event().wait()
        if failure == "client_deadline":
            try:
                await asyncio.wait_for(asyncio.Event().wait(), timeout=0.001)
            except asyncio.TimeoutError as error:
                raise httpx2.ReadTimeout("argument-marker", request=request) from error
        if failure == "timeout":
            raise httpx2.ReadTimeout("argument-marker", request=request)
        if failure == "charset":
            return httpx2.Response(
                429,
                content=b'{"error":"argument-marker"}',
                headers={"content-type": "application/json; charset=utf-16"},
            )
        if failure in ("deep", "integer", "schema"):
            if failure == "schema":
                # Valid JSON can fail when the client constructs the response model.
                wire = (
                    '{"choices":[{"_fields_set":[],"index":1,"message":"argument-marker"}]}'
                    if stream
                    else '{"id":"argument-marker","created_at":' + "9" * 400 + "}"
                )
            else:
                # Leave the arrays open so decoding fails even if the parser accepts this depth.
                value = "[" * 12_000 + "0" if failure == "deep" else "9" * (digit_limit + 1)
                wire = '{"argument-marker":' + value + "}"
            return httpx2.Response(
                200,
                text=f"data: {wire}\n\n" if stream else wire,
                headers={"content-type": "text/event-stream" if stream else "application/json"},
            )
        if failure == "invalid":
            if stream:
                return httpx2.Response(
                    200,
                    text='data: {"error":{"message":"argument-marker"}}\n\n',
                    headers={"content-type": "text/event-stream"},
                )
            return httpx2.Response(
                200, content=b'{"argument-marker"', headers={"content-type": "application/json"}
            )
        return httpx2.Response(
            500 if failure == "veto" else 429,
            json={"error": {"code": "argument-marker", "message": "argument-marker"}},
            headers={
                "x-request-id": "argument-marker",
                **(
                    {"retry-after": "Sun, 06 Nov 999999999999999999999 08:49:37 GMT"}
                    if failure == "invalid_date"
                    else {"retry-after-ms": "125"}
                ),
                "x-should-retry": "false" if failure == "veto" else "true",
            },
        )

    def policy(ctx: RetryPolicyContext) -> RetryDecision:
        observations.append(ctx)
        return RetryDecision(True, delay=0)

    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        adapter = OpenAIChatCompletionsModel if stream else OpenAIResponsesModel
        agent = Agent[Any](
            name="Support",
            model=adapter("test", client),
            model_settings={
                "retry": {"max_retries": 1, "policy": policy},
                "timeout": 1 if failure == "deadline" else None,
            },
        )
        if stream:
            child = agent.as_tool("lookup", "Look up", on_stream=lambda event: None)
            agent = Agent(
                name="Parent",
                tools=[child],
                model=ScriptedModel(
                    [
                        [function_call("lookup", {"input": "input-marker"}, call_id="child")],
                        [assistant_message("success")],
                    ]
                ),
            )
        assistant = Assistant(tmp_path / "state")
        await assistant.set_memory(
            OWNER, "seat", "profile-marker", source_id="seat", expected_revision=0
        )
        receipt = await assistant.run(
            agent, "input-marker", scope=OWNER, channel="chat", request_id="one"
        )
        assert receipt.output == "success"
    (ctx,) = observations
    if failure in ("rate_limit", "invalid_date"):
        assert ctx.normalized.status_code == 429
        assert ctx.normalized.retry_after == (None if failure == "invalid_date" else 0.125)
        assert ctx.provider_advice and ctx.provider_advice.replay_safety == "safe"
    elif failure == "veto":
        assert ctx.normalized.status_code == 500 and ctx.normalized.retry_after == 0.125
        assert ctx.provider_advice and ctx.provider_advice.suggested is False
    elif failure in ("timeout", "client_deadline"):
        assert ctx.normalized.is_timeout and ctx.normalized.is_network_error
    elif failure == "deadline":
        assert ctx.normalized.is_timeout and isinstance(ctx.error, ModelTimeoutError)
    else:
        assert isinstance(ctx.error, TurnRejected)

    error = ctx.error
    assert error.__traceback__ is None and error.__cause__ is None and error.__context__ is None
    request = getattr(error, "request", None)
    if request is not None:
        assert not request.content and "authorization" not in request.headers
    assert "argument-marker" not in repr((ctx, vars(error)))


@pytest.mark.parametrize("adapter", [OpenAIResponsesModel, OpenAIChatCompletionsModel])
@pytest.mark.parametrize(
    ("failure", "grouped"),
    [
        ("direct", False),
        ("wrapped", False),
        ("cancel", False),
        ("secondary", False),
        ("transport", False),
        ("forwarded", False),
        ("redirected", False),
        ("redirected", True),
        ("mixed", False),
        ("direct", True),
        ("wrapped", True),
        ("secondary", True),
    ],
)
async def test_response_hook_status_does_not_retain_the_model_request(
    tmp_path: Path,
    adapter: type[OpenAIResponsesModel] | type[OpenAIChatCompletionsModel],
    failure: str,
    grouped: bool,
) -> None:
    waiting = asyncio.Event()
    observed: list[RetryPolicyContext] = []
    other = httpx2.Response(403, request=httpx2.Request("GET", "https://other.invalid"))
    wrapper = RuntimeError("Response rejected")
    stop = BaseException("Stop")

    async def respond(request: httpx2.Request) -> httpx2.Response:
        assert b"input-marker" in request.content
        if failure in ("forwarded", "redirected"):
            forwarded = httpx2.Request(
                request.method, request.url, headers=request.headers, stream=request.stream
            )

            def reply(post: httpx2.Request) -> httpx2.Response:
                if failure == "redirected" and post.method == "POST":
                    return httpx2.Response(303, headers={"Location": "/next"})
                return httpx2.Response(
                    429, text="argument-marker", headers={"retry-after-ms": "125"}
                )

            async def check_redirect(response: httpx2.Response) -> None:
                if response.request.method == "GET":
                    response.raise_for_status()

            async with httpx2.AsyncClient(
                transport=httpx2.MockTransport(reply),
                follow_redirects=True,
                event_hooks={"response": [check_redirect]},
            ) as relay:
                if grouped:
                    async with create_task_group() as tasks:
                        tasks.start_soon(relay.send, forwarded)
                    pytest.fail("The redirected status did not stop the relay")
                (await relay.send(forwarded)).raise_for_status()
        response = httpx2.Response(
            429, request=request, text="argument-marker", headers={"retry-after-ms": "125"}
        )
        if failure == "transport":
            response.raise_for_status()
        return response

    async def check_status(response: httpx2.Response) -> None:
        try:
            response.raise_for_status()
        except httpx2.HTTPStatusError as status:
            if failure == "mixed":
                raise BaseExceptionGroup("Stopped", [stop, status]) from None
            if failure == "wrapped":
                raise wrapper from status
            if failure == "cancel":
                waiting.set()
                await asyncio.Event().wait()
            if failure == "secondary":
                other.raise_for_status()
            raise

    async def hook(response: httpx2.Response) -> None:
        if grouped:
            async with create_task_group() as tasks:
                tasks.start_soon(check_status, response)
        else:
            await check_status(response)

    def policy(ctx: RetryPolicyContext) -> RetryDecision:
        observed.append(ctx)
        return RetryDecision(False)

    assistant = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(respond), event_hooks={"response": [hook]}
        ),
    ) as client:
        agent = Agent(
            name="Support",
            model=adapter("test", client),
            model_settings={"retry": {"max_retries": 1, "policy": policy}},
        )
        task = asyncio.create_task(
            assistant.run(agent, "input-marker", scope=OWNER, channel="chat", request_id="one")
        )
        if failure == "cancel":
            await asyncio.wait_for(waiting.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await task
            interrupted = cancelled.value
            while isinstance(interrupted.__context__, asyncio.CancelledError):
                interrupted = interrupted.__context__
            assert interrupted.__context__ is None
            assert not observed
        elif failure == "mixed":
            with pytest.raises(BaseExceptionGroup) as group:
                await task
            signal, status = group.value.exceptions
            assert signal is stop and isinstance(status, APIStatusError)
            assert not status.request.content and not status.response.content
            assert group.value.__context__ is status and group.value.__suppress_context__
            assert not observed
        else:
            with pytest.raises(
                (
                    APIStatusError,
                    APIConnectionError,
                    httpx2.HTTPStatusError,
                    RuntimeError,
                    BaseExceptionGroup,
                )
            ) as caught:
                await task
            (ctx,) = observed
            assert ctx.error is caught.value
            _assert_no_request_data(ctx.error)
            error = ctx.error
            if isinstance(error, BaseExceptionGroup):
                assert grouped
                assert error.__context__ is None and error.__cause__ is None
                (child,) = error.exceptions
                assert isinstance(child, Exception)
                error = child
            if not isinstance(error, APIConnectionError):
                assert (error is wrapper) == (failure == "wrapped")
            if error is wrapper:
                assert isinstance(error.__cause__, APIStatusError)
                assert error.__context__ is error.__cause__
                error = error.__cause__
            assert error.__cause__ is None and error.__context__ is None
            if isinstance(error, httpx2.HTTPStatusError):
                assert failure == "secondary" and error.response is other
            else:
                # Older clients wrap hook failures as connection errors.
                assert isinstance(error, (APIStatusError, APIConnectionError))
                assert not error.request.content
                assert "authorization" not in error.request.headers
                if isinstance(error, APIStatusError):
                    assert (
                        error.status_code == 429
                        and error.response.headers["retry-after"] == "0.125"
                    )
                    if not grouped:
                        assert (
                            ctx.normalized.status_code == 429
                            and ctx.normalized.retry_after == 0.125
                        )
                    assert not error.response.content
    assert not await assistant.history(OWNER, "chat")


async def test_relayed_authentication_and_redirect_protect_shared_failures(tmp_path: Path) -> None:
    errors: list[Exception] = []

    class Auth(httpx2.Auth):
        async def async_auth_flow(
            self, request: httpx2.Request
        ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
            response = yield request
            if response.status_code == 401:
                yield httpx2.Request(
                    "POST",
                    request.url.join("/auth"),
                    headers=request.headers,
                    content=request.content,
                )

    def reply(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST":
            return httpx2.Response(303, headers={"Location": "/final"})
        return httpx2.Response(429, text="argument-marker")

    async def check(response: httpx2.Response) -> None:
        if response.status_code == 429:
            response.raise_for_status()

    async def forward(request: httpx2.Request) -> httpx2.Response:
        if request.url.path != "/auth":
            return httpx2.Response(401)
        async with (
            httpx2.AsyncClient(
                transport=httpx2.MockTransport(reply),
                follow_redirects=True,
                event_hooks={"response": [check]},
            ) as client,
            create_task_group() as tasks,
        ):
            tasks.start_soon(client.send, request)
        pytest.fail("Expected a redirect error")

    async def relay(request: httpx2.Request) -> httpx2.Response:
        try:
            async with (
                httpx2.AsyncClient(transport=httpx2.MockTransport(forward), auth=Auth()) as client,
                create_task_group() as tasks,
            ):
                tasks.start_soon(client.send, request)
        except BaseExceptionGroup as group:
            (inner,) = group.exceptions
            assert isinstance(inner, BaseExceptionGroup)
            (status,) = inner.exceptions
            raise BaseExceptionGroup("Relay", [inner, status]) from None
        pytest.fail("Expected an authentication error")

    def policy(ctx: RetryPolicyContext) -> RetryDecision:
        errors.append(ctx.error)
        return RetryDecision(False)

    async with AsyncOpenAI(
        api_key="key-marker",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(relay)),
    ) as client:
        agent = Agent(
            name="Support",
            model=OpenAIResponsesModel("test", client),
            model_settings={"retry": {"max_retries": 1, "policy": policy}},
        )
        with pytest.raises((APIConnectionError, BaseExceptionGroup)) as caught:
            await Assistant(tmp_path / "state").run(
                agent, "input-marker", scope=OWNER, channel="chat", request_id="one"
            )
    (failure,) = errors
    assert failure is caught.value
    if isinstance(failure, BaseExceptionGroup):
        inner, status = failure.exceptions
        assert isinstance(inner, BaseExceptionGroup) and inner.exceptions[0] is status
        assert isinstance(status, APIStatusError) and status.status_code == 429
        assert not status.response.content
    else:
        # Older clients wrap transport errors.
        assert isinstance(failure, APIConnectionError)
        status = failure
    assert "authorization" not in status.request.headers and not status.request.content


@pytest.mark.parametrize("grouped", [False, True])
async def test_stream_read_failure_preserves_a_stop_signal(tmp_path: Path, grouped: bool) -> None:
    class Stop(BaseException):
        pass

    stop = Stop()
    cause = LookupError("Application cause")

    def respond(request: httpx2.Request) -> httpx2.Response:
        class Body(httpx2.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b": keep alive\n\n"
                try:
                    raise httpx2.ReadError("argument-marker", request=request)
                except httpx2.ReadError as failed:
                    if grouped:
                        raise BaseExceptionGroup("Stopped", [stop, failed]) from None
                    raise stop from cause

        return httpx2.Response(200, stream=Body())

    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        child = Agent(name="Child", model=OpenAIResponsesModel("test", client))
        tool = child.as_tool(
            "lookup", "Look up", on_stream=lambda _: None, failure_error_function=None
        )
        model = ScriptedModel([[function_call("lookup", {"input": "input-marker"}, call_id="one")]])
        with pytest.raises(BaseExceptionGroup if grouped else Stop) as caught:
            await Assistant(tmp_path / "state").run(
                Agent(name="Parent", model=model, tools=[tool]),
                "Help",
                scope=OWNER,
                channel="chat",
                request_id="one",
            )
    error = caught.value
    _assert_no_request_data(error)
    if isinstance(error, BaseExceptionGroup):
        assert error.exceptions == (stop, error.__context__)
    else:
        assert error is stop and error.__cause__ is cause
    assert isinstance(error.__context__, APIConnectionError)
    assert not error.__context__.request.content
    assert "authorization" not in error.__context__.request.headers


@pytest.mark.parametrize("adapter", [OpenAIResponsesModel, OpenAIChatCompletionsModel])
@pytest.mark.parametrize("mode", ["stop", "cancel", "group"])
async def test_interrupted_stream_cleanup_omits_the_parser_input(
    tmp_path: Path,
    adapter: type[OpenAIResponsesModel] | type[OpenAIChatCompletionsModel],
    mode: str,
) -> None:
    class Stop(BaseException):
        pass

    stop = CancelledError() if mode == "cancel" else Stop()
    cause = LookupError("Application cause")

    class Body(httpx2.AsyncByteStream):
        attempts = 0

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"argument-marker"\n\n'

        async def aclose(self) -> None:
            self.attempts += 1
            # Newer clients retry an interrupted close. Exercise both attempts
            # for groups and let final cleanup release the stream.
            if self.attempts > (2 if mode == "group" else 1):
                return
            if mode == "group":
                raise BaseExceptionGroup("Stopped", [stop, cause])
            raise stop from cause

    async with AsyncOpenAI(
        api_key="test",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _: httpx2.Response(200, stream=Body()))
        ),
    ) as client:
        child = Agent(name="Child", model=adapter("test", client))
        tool = child.as_tool(
            "lookup", "Look up", on_stream=lambda _: None, failure_error_function=None
        )
        model = ScriptedModel([[function_call("lookup", {"input": "hi"}, call_id="one")]])
        assistant = Assistant(tmp_path / "state")
        with pytest.raises((Stop, BaseExceptionGroup, UserError, CancelledError)) as caught:
            await assistant.run(
                Agent(name="Parent", model=model, tools=[tool]),
                "hi",
                scope=OWNER,
                channel="chat",
                request_id="one",
            )
    error: BaseException | None = caught.value
    while error is not None and isinstance(error, BaseExceptionGroup):
        assert error.exceptions == (stop, cause)
        error = error.__context__
    if mode != "group":
        if isinstance(error, UserError):
            error = error.__context__
        assert error is stop and stop.__cause__ is cause
        error = stop.__context__
    assert error is None or isinstance(error, TurnRejected)
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("failure", ["invalid", "copy", "decode", "network"])
async def test_response_hook_retries_only_network_failures(tmp_path: Path, failure: str) -> None:
    sends = 0

    async def hook(response: httpx2.Response) -> None:
        nonlocal sends
        sends += 1
        if failure == "network":
            raise APIConnectionError(request=response.request)
        if failure == "decode":
            raise httpx2.DecodingError("argument-marker", request=response.request)
        if failure == "copy":
            response = copy(response)
            response.request = copy(response.request)
        raise APIResponseValidationError(response, "argument-marker")

    assistant = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _: httpx2.Response(200)),
            event_hooks={"response": [hook]},
        ),
    ) as client:
        agent = Agent(
            name="Support",
            model=OpenAIResponsesModel("test", client),
            model_settings={"retry": {"max_retries": 1, "policy": retry_policies.network_error()}},
        )
        with pytest.raises(APIConnectionError if failure == "network" else TurnRejected) as caught:
            await assistant.run(
                agent, "input-marker", scope=OWNER, channel="chat", request_id="one"
            )
    assert sends == (2 if failure == "network" else 1)
    if isinstance(caught.value, APIConnectionError):
        assert not caught.value.request.content
    else:
        _assert_redacted(caught.value)
    assert not await assistant.history(OWNER, "chat")


async def test_forwarded_task_group_detaches_the_failed_request(tmp_path: Path) -> None:
    failures: list[BaseException] = []

    def check(error: BaseException) -> None:
        assert isinstance(error, BaseExceptionGroup)
        (child,) = error.exceptions
        assert isinstance(child, APIStatusError) and child.status_code == 503
        assert child.__context__ is None and child.__cause__ is None
        assert not child.request.content and not child.response.content
        failures.append(child)

    class Forwarded(OpenAIResponsesModel):
        async def get_response(self, *args: Any, **kwargs: Any) -> Any:
            call = super().get_response

            async def send() -> None:
                await call(*args, **kwargs)

            try:
                async with create_task_group() as group:
                    group.start_soon(send)
            except BaseExceptionGroup as error:
                check(error)
                raise

    def decline(ctx: RetryPolicyContext) -> RetryDecision:
        check(ctx.error)
        return RetryDecision(False)

    transport = httpx2.MockTransport(lambda _: httpx2.Response(503, text="argument-marker"))
    async with AsyncOpenAI(
        api_key="test", max_retries=0, http_client=httpx2.AsyncClient(transport=transport)
    ) as client:
        agent = Agent(
            name="Support",
            model=Forwarded("test", client),
            model_settings={"retry": {"max_retries": 1, "policy": decline}},
        )
        with pytest.raises(BaseExceptionGroup) as caught:
            await Assistant(tmp_path / "state").run(
                agent, "input-marker", scope=OWNER, channel="chat", request_id="one"
            )
    check(caught.value)
    assert len(failures) == 3
    _assert_no_request_data(failures[-1])


@pytest.mark.parametrize("secondary", [False, True])
@pytest.mark.parametrize("override", [False, True])
async def test_response_hook_distinguishes_two_clients_at_the_same_url(
    tmp_path: Path, secondary: bool, override: bool
) -> None:
    original: list[APIStatusError] = []

    async def hook(response: httpx2.Response) -> None:
        try:
            if not secondary:
                raise RateLimitError("busy", response=response, body=None)
            async with AsyncOpenAI(
                api_key="other",
                max_retries=0,
                http_client=httpx2.AsyncClient(
                    transport=httpx2.MockTransport(lambda _: httpx2.Response(429))
                ),
            ) as host:
                await host.responses.create(model="test", input="host")
        except APIStatusError as exc:
            original.append(exc)
            raise

    class CustomClient(httpx2.AsyncClient):
        async def send(self, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
            if override:
                await hook(httpx2.Response(429, request=request))
            return await super().send(request, **kwargs)

    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        http_client=CustomClient(
            transport=httpx2.MockTransport(lambda _: httpx2.Response(429)),
            event_hooks={"response": [hook]},
        ),
    ) as client:
        with pytest.raises((APIStatusError, APIConnectionError)) as caught:
            await Assistant(tmp_path / "state").run(
                Agent(name="Support", model=OpenAIResponsesModel("test", client)),
                "input-marker",
                scope=OWNER,
                channel="chat",
                request_id="one",
            )
    (source,) = original
    if secondary and isinstance(caught.value, APIStatusError):
        assert caught.value is source and b"host" in source.request.content
    else:
        assert caught.value is not source and not caught.value.request.content


@pytest.mark.parametrize(
    ("status", "forward"), [(401, False), (303, False), (429, False), (None, False), (None, True)]
)
async def test_http_auth_flow_protects_the_original_post(
    tmp_path: Path, status: int | None, forward: bool
) -> None:
    sent: list[httpx2.Request] = []

    class Auth(httpx2.Auth):
        async def async_auth_flow(
            self, request: httpx2.Request
        ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
            response = yield request
            if status == 401:
                response = yield copy(request)
            response.history[0].raise_for_status()

    def reject(response: httpx2.Response) -> httpx2.Response:
        raise APIConnectionError(request=response.request)

    class Client(httpx2.AsyncClient):
        async def send(self, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
            if forward:
                return reject(await super().send(copy(request), **kwargs))
            response = await super().send(request, **kwargs)
            if status is None:
                raise APIConnectionError(request=response.request)
            return response.raise_for_status()

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        if len(sent) == 1:
            if status == 401:
                return httpx2.Response(401)
            return httpx2.Response(303, headers={"Location": "/next"})
        return httpx2.Response(429 if status == 429 else 200)

    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        http_client=Client(
            transport=httpx2.MockTransport(respond),
            auth=Auth() if status in (401, 303) else None,
            follow_redirects=True,
        ),
    ) as client:
        with pytest.raises((APIStatusError, APIConnectionError)) as caught:
            await Assistant(tmp_path / "state").run(
                Agent(name="Support", model=OpenAIResponsesModel("test", client)),
                "input-marker",
                scope=OWNER,
                channel="chat",
                request_id="one",
            )
    assert len(sent) == 2 and b"input-marker" in sent[0].content
    assert not caught.value.request.content
    assert "authorization" not in caught.value.request.headers
    assert caught.value.request.url.path != "/next"
    if isinstance(caught.value, APIStatusError):
        assert caught.value.status_code == status
        assert not caught.value.response.history


@pytest.mark.parametrize("credential", [False, True])
async def test_http_auth_flow_preserves_a_separate_response(
    tmp_path: Path, credential: bool
) -> None:
    sent: list[httpx2.Request] = []
    host_errors: list[httpx2.HTTPStatusError] = []

    async def check_credential(response: httpx2.Response) -> None:
        try:
            response.raise_for_status()
        except httpx2.HTTPStatusError as exc:
            host_errors.append(exc)
            raise

    class Auth(httpx2.Auth):
        async def async_auth_flow(
            self, request: httpx2.Request
        ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
            if credential:
                async with httpx2.AsyncClient(
                    transport=httpx2.MockTransport(lambda _: httpx2.Response(403)),
                    event_hooks={"response": [check_credential]},
                ) as host:
                    await host.get("https://credential.invalid")
            response = yield request
            response.raise_for_status()

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(429)

    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond), auth=Auth()),
    ) as client:
        with pytest.raises((APIStatusError, APIConnectionError, httpx2.HTTPStatusError)) as caught:
            await Assistant(tmp_path / "state").run(
                Agent(name="Support", model=OpenAIResponsesModel("test", client)),
                "input-marker",
                scope=OWNER,
                channel="chat",
                request_id="one",
            )
    assert len(sent) == int(not credential)
    if isinstance(caught.value, APIConnectionError):
        assert not caught.value.request.content
    elif credential:
        assert host_errors == [caught.value]
    else:
        assert isinstance(caught.value, APIStatusError)
        assert caught.value.status_code == 429 and not caught.value.request.content


@pytest.mark.parametrize(
    "adapter", [OpenAIResponsesModel, OpenAIChatCompletionsModel, OpenAIResponsesWSModel]
)
@pytest.mark.parametrize("failure", ["json", "unicode", "connection"])
async def test_credential_errors_preserve_the_original(
    tmp_path: Path,
    adapter: type[OpenAIResponsesModel] | type[OpenAIChatCompletionsModel],
    failure: str,
) -> None:
    failures: list[Exception] = []
    observed: list[Exception] = []

    def policy(ctx: RetryPolicyContext) -> RetryDecision:
        observed.append(ctx.error)
        _assert_no_request_data(ctx.error)
        return RetryDecision(False)

    async def api_key() -> str:
        try:
            if failure == "unicode":
                return b"\x80".decode()
            if failure == "connection":
                raise httpx2.ConnectError("Credential store unavailable")
            httpx2.Response(200, text='{"key":').json()
        except Exception as error:
            failures.append(error)
            raise
        raise AssertionError("The credential lookup should fail.")

    async with AsyncOpenAI(api_key=api_key, max_retries=0) as client:
        agent = Agent(
            name="Support",
            model=adapter("test", client),
            model_settings={"retry": {"max_retries": 1, "policy": policy}},
        )
        with pytest.raises((ValueError, httpx2.ConnectError)) as caught:
            await Assistant(tmp_path / "state").run(
                agent, "input-marker", scope=OWNER, channel="chat", request_id="one"
            )
    assert failures == observed == [caught.value]
    _assert_no_request_data(caught.value)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["rate_limit", "timeout", "malformed", "legacy_timeout"])
async def test_unhandled_child_transport_failure_cannot_retain_the_parent_profile(
    tmp_path: Path, stream: bool, failure: str
) -> None:
    errors: list[Exception] = []

    def policy(ctx: RetryPolicyContext) -> RetryDecision:
        errors.append(ctx.error)
        return RetryDecision(False)

    def respond(request: httpx2.Request) -> httpx2.Response:
        if failure == "timeout":
            raise httpx2.ReadTimeout("argument-marker", request=request)
        if failure == "malformed":
            event = {"type": [], "delta": "argument-marker"}
            if stream:
                return httpx2.Response(
                    200,
                    text=f"data: {json.dumps(event)}\n\n",
                    headers={"content-type": "text/event-stream"},
                )
            return httpx2.Response(200, json={"output": [event]})
        return httpx2.Response(429, json={"error": {"message": "argument-marker"}})

    if failure == "legacy_timeout":
        pytest.importorskip("httpx")
        import httpx

        class BrokenBody(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b'{"error":"argument-marker'
                raise httpx.ReadTimeout("argument-marker")

        http_client: Any = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(429, stream=BrokenBody()))
        )
    else:
        http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))

    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        http_client=http_client,
    ) as client:
        assistant = Assistant(tmp_path / "state")
        await assistant.set_memory(
            OWNER, "seat", "profile-marker", source_id="initial", expected_revision=0
        )
        child = Agent[Any](
            name="Child",
            model=OpenAIResponsesModel("test", client),
            model_settings={"retry": {"max_retries": 1, "policy": policy}},
        ).as_tool(
            "lookup",
            "Look up",
            on_stream=(lambda event: None) if stream else None,
            failure_error_function=None,
        )
        model = ScriptedModel([[function_call("lookup", {"input": "input-marker"}, call_id="one")]])
        with pytest.raises(TurnRejected if failure == "malformed" else UserError) as exc:
            await assistant.run(
                Agent(name="Parent", model=model, tools=[child]),
                "hi",
                scope=OWNER,
                channel="chat",
                request_id="one",
                memory_keys=[],
            )
    (retained,) = errors
    if failure in ("timeout", "legacy_timeout"):
        assert isinstance(retained, APITimeoutError)
    assert exc.value.run_data is None
    for error in (retained, exc.value):
        assert error.__cause__ is None and error.__context__ is None
        assert "marker" not in repr((error, vars(error)))
        for frame, _ in traceback.walk_tb(error.__traceback__):
            if frame.f_globals.get("__name__", "").startswith("agents."):
                assert "marker" not in repr(frame.f_locals)


async def test_legacy_http_client_malformed_json_is_redacted(tmp_path: Path) -> None:
    httpx = pytest.importorskip("httpx")

    def respond(request: Any) -> Any:
        return httpx.Response(
            200, text='{"argument-marker":', headers={"content-type": "application/json"}
        )

    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as client:
        with pytest.raises(TurnRejected) as caught:
            await Assistant(tmp_path / "state").run(
                Agent(name="Travel", model=OpenAIResponsesModel("test", client)),
                "input-marker",
                scope=OWNER,
                channel="chat",
                request_id="one",
            )
    _assert_redacted(caught.value)


@pytest.mark.parametrize("route", ["runner", "checked", "forwarded", "forwarded_stream"])
async def test_websocket_model_timeout_after_first_event_blocks_network_retry(
    tmp_path: Path, route: str
) -> None:
    opened: list[DummyWSConnection] = []
    waiting_for_terminal = asyncio.Event()

    # Stall the native socket after the first event so the runner owns the timeout.
    class Socket(DummyWSConnection):
        async def recv(self) -> str:
            if not self._frames:
                waiting_for_terminal.set()
                await asyncio.Event().wait()
            return await super().recv()

    class Adapter(OpenAIResponsesWSModel):
        async def _open_websocket_connection(self, *args: Any, **kwargs: Any) -> Socket:
            socket = Socket([_response_event_frame("response.created", "argument-marker", 1)])
            opened.append(socket)
            return socket

    # A plain wrapper can forward unchanged settings without implementing retry advice.
    class Forwarded(Model):
        async def get_response(self, *args: Any, **kwargs: Any) -> Any:
            return await asyncio.create_task(adapter.get_response(*args, **kwargs))

        async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            async with aclosing(
                cast(AsyncGenerator[Any, None], adapter.stream_response(*args, **kwargs))
            ) as stream:
                while True:
                    try:
                        yield await asyncio.create_task(anext(stream))
                    except StopAsyncIteration:
                        return

    adapter = Adapter("test", cast(Any, DummyWSClient()))
    agent = Agent[Any](
        name="Travel",
        model=Forwarded() if route in ("forwarded", "forwarded_stream") else adapter,
        model_settings={
            "timeout": 1,
            "retry": {"max_retries": 1, "policy": retry_policies.network_error()},
        },
    )
    if route == "forwarded_stream":
        tool = agent.as_tool(
            "lookup", "Look up", on_stream=lambda _: None, failure_error_function=None
        )
        parent = ScriptedModel(
            [[function_call("lookup", {"input": "input-marker"}, call_id="one")]]
        )
        agent = Agent(name="Parent", model=parent, tools=[tool])
    try:
        with pytest.raises(ModelTimeoutError) as caught:
            if route == "runner":
                await Runner.run(agent, "hi", run_config=RunConfig(tracing_disabled=True))
            else:
                await Assistant(tmp_path / "state").run(
                    agent, "input-marker", scope=OWNER, channel="chat", request_id="one"
                )
    finally:
        await adapter.close()
    assert waiting_for_terminal.is_set()
    assert [len(socket.sent_messages) for socket in opened] == [1]
    if route != "runner":
        _assert_redacted(caught.value, ModelTimeoutError)


@pytest.mark.parametrize("disconnect", [False, True])
async def test_wrapper_timeout_cannot_replay_a_completed_websocket_request(
    tmp_path: Path, disconnect: bool
) -> None:
    response = get_response_obj([assistant_message("done")]).model_dump(mode="json")
    frame = json.dumps({"type": "response.completed", "sequence_number": 1, "response": response})
    opened: list[DummyWSConnection] = []
    timeout = ModelTimeoutError(10)

    class Wrapper(OpenAIResponsesWSModel):
        async def _open_websocket_connection(self, *args: Any, **kwargs: Any) -> DummyWSConnection:
            socket = DummyWSConnection([frame])
            opened.append(socket)
            return socket

        async def get_response(self, *args: Any, **kwargs: Any) -> Any:
            await super().get_response(*args, **kwargs)
            raise timeout from (ConnectionClosedError(None, None) if disconnect else None)

    adapter = Wrapper("test", cast(Any, DummyWSClient()))
    agent = Agent(
        name="Travel",
        model=adapter,
        model_settings={"retry": {"max_retries": 1, "policy": retry_policies.network_error()}},
    )
    try:
        with pytest.raises(ModelTimeoutError) as caught:
            await Assistant(tmp_path / "state").run(
                agent, "hi", scope=OWNER, channel="chat", request_id="one"
            )
    finally:
        await adapter.close()
    assert caught.value is timeout
    assert [len(socket.sent_messages) for socket in opened] == [1]


@pytest.mark.parametrize(
    ("adapter", "stream", "trailer_timeout"),
    [
        (OpenAIResponsesModel, False, False),
        (OpenAIResponsesModel, True, False),
        (OpenAIChatCompletionsModel, False, False),
        (OpenAIChatCompletionsModel, True, False),
        (OpenAIChatCompletionsModel, True, True),
    ],
)
async def test_wrapper_timeout_cannot_replay_a_completed_http_request(
    tmp_path: Path,
    adapter: type[OpenAIResponsesModel] | type[OpenAIChatCompletionsModel],
    stream: bool,
    trailer_timeout: bool,
) -> None:
    requests = 0
    timeout = ModelTimeoutError(10)

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal requests
        requests += 1
        if trailer_timeout and requests == 1:
            return _broken_stream("timeout")
        if adapter is OpenAIResponsesModel:
            body = get_response_obj([assistant_message("done")]).model_dump(mode="json")
            body["status"] = "completed"
        else:
            body = _chat_completion("done").model_dump(mode="json")
        return _as_stream(body) if stream else httpx2.Response(200, json=body)

    class Wrapper(Model):
        async def get_response(self, *args: Any, **kwargs: Any) -> Any:
            await native.get_response(*args, **kwargs)
            raise timeout

        async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            # Buffer the response so the runner hasn't observed any events yet.
            try:
                events = [event async for event in native.stream_response(*args, **kwargs)]
            except APITimeoutError:
                raise timeout from None
            assert events[-1].type == "response.completed"
            if requests == 1:
                raise timeout
            for event in events:
                yield event

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        native = adapter("test", client)
        agent = Agent[Any](
            name="Travel",
            model=Wrapper(),
            model_settings={"retry": {"max_retries": 1, "policy": retry_policies.network_error()}},
        )
        if stream:
            tool = agent.as_tool(
                "lookup", "Look up", on_stream=lambda _: None, failure_error_function=None
            )
            parent = ScriptedModel([[function_call("lookup", {"input": "hi"}, call_id="one")]])
            agent = Agent(name="Parent", model=parent, tools=[tool])
        with pytest.raises(ModelTimeoutError) as caught:
            await Assistant(tmp_path / "state").run(
                agent, "hi", scope=OWNER, channel="chat", request_id="one"
            )
        assert caught.value is timeout
        assert requests == 1


@pytest.mark.parametrize("guardrail", [False, True])
async def test_websocket_close_interruption_keeps_report_and_releases_transport(
    tmp_path: Path, guardrail: bool
) -> None:
    body = get_response_obj([assistant_message("done")]).model_dump(mode="json")
    body["status"] = "completed"
    body["usage"].update(input_tokens=7, output_tokens=5, total_tokens=12)
    frame = json.dumps({"type": "response.completed", "sequence_number": 1, "response": body})
    aborted = asyncio.Event()
    closing = asyncio.Event()
    reports: list[tuple[int, int]] = []

    class Socket(DummyWSConnection):
        @property
        def transport(self) -> Socket:
            return self

        def abort(self) -> None:
            aborted.set()

        async def close(self) -> None:
            closing.set()
            await asyncio.Event().wait()

    class Adapter(OpenAIResponsesWSModel):
        async def _open_websocket_connection(self, *args: Any, **kwargs: Any) -> DummyWSConnection:
            return Socket([frame])

    failure = RuntimeError("Guardrail failed")

    @input_guardrail
    async def interrupt(ctx: Any, agent: Agent[Any], text: Any) -> GuardrailFunctionOutput:
        await asyncio.wait_for(closing.wait(), timeout=5)
        raise failure

    def recover(context: RunContextWrapper[Any], error: Exception) -> str:
        assert error is failure if guardrail else isinstance(error, ModelTimeoutError)
        reports.append((context.usage.requests, context.usage.total_tokens))
        return "unavailable"

    child = Agent[Any](
        name="Travel",
        model=Adapter("test", cast(Any, DummyWSClient())),
        input_guardrails=[interrupt] if guardrail else [],
        model_settings={
            "timeout": None if guardrail else 1,
            "retry": {"max_retries": 1, "policy": retry_policies.network_error()},
        },
    ).as_tool("lookup", "Look up", failure_error_function=recover)
    parent = ScriptedModel(
        [[function_call("lookup", {"input": "hi"}, call_id="one")], [assistant_message("done")]]
    )
    await Assistant(tmp_path / "state").run(
        Agent(name="Parent", model=parent, tools=[child]),
        "hi",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    assert reports == [(2, 12)]
    assert aborted.is_set()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("forget", [False, True])
async def test_websocket_dispatch_rejection_bypasses_retry(
    tmp_path: Path, stream: bool, forget: bool
) -> None:
    unavailable = False
    retries: list[str] = []

    def clock() -> datetime:
        nonlocal unavailable
        if unavailable:
            unavailable = False
            raise OSError("unavailable")
        return datetime.now(timezone.utc)

    def policy(ctx: RetryPolicyContext) -> RetryDecision:
        retries.append("policy")
        return RetryDecision(True, delay=0)

    assistant = Assistant(tmp_path / "state", clock=clock)
    await assistant.set_memory(OWNER, "seat", "window", source_id="initial", expected_revision=0)
    body = get_response_obj([assistant_message("done")]).model_dump(mode="json")
    body["status"] = "completed"
    frame = json.dumps({"type": "response.completed", "sequence_number": 1, "response": body})
    socket = DummyWSConnection([frame, frame])
    waiting = asyncio.Event()
    release = asyncio.Event()

    class Adapter(OpenAIResponsesWSModel):
        def get_retry_advice(self, request: ModelRetryAdviceRequest) -> ModelRetryAdvice | None:
            retries.append("advice")
            return super().get_retry_advice(request)

        async def _open_websocket_connection(self, *args: Any, **kwargs: Any) -> DummyWSConnection:
            waiting.set()
            await release.wait()
            return socket

    adapter = Adapter("test", cast(Any, DummyWSClient()))
    agent = Agent[Any](
        name="Travel", model=adapter, model_settings={"retry": {"max_retries": 1, "policy": policy}}
    )
    if stream:
        agent = Agent(
            name="Parent",
            model=ScriptedModel(
                [
                    [function_call("lookup", {"input": "window"}, call_id="one")],
                    [assistant_message("done")],
                ]
            ),
            tools=[agent.as_tool("lookup", "Look up", on_stream=lambda event: None)],
        )
    task = asyncio.create_task(
        assistant.run(agent, "hi", scope=OWNER, channel="chat", request_id="one")
    )
    try:
        await asyncio.wait_for(waiting.wait(), timeout=10)
        if forget:
            await assistant.set_memory(OWNER, "seat", None, source_id="forget", expected_revision=1)
        else:
            unavailable = True
    finally:
        release.set()
    try:
        with pytest.raises(Conflict if forget else TurnRejected):
            await task
    finally:
        await adapter.close()
    assert not retries
    assert not socket.sent_messages
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("event", ["error", "malformed", "completed", "invalid_usage"])
async def test_websocket_close_signal_protects_the_frame_and_keeps_usage(
    tmp_path: Path, grouped: bool, event: str
) -> None:
    closing = asyncio.Event()
    aborted: list[bool] = []
    contexts: list[AgentHookContext[Any]] = []
    signal = BaseExceptionGroup("Stopped", [asyncio.CancelledError(), ValueError("host")])
    frame = json.dumps({"type": "error", "error": {"message": "private-marker"}})
    if event in ("completed", "invalid_usage"):
        body = get_response_obj([assistant_message("done")]).model_dump(mode="json")
        body["status"] = "completed"
        body["usage"].update(input_tokens=7, output_tokens=5, total_tokens=12)
        if event == "invalid_usage":
            body["usage"]["total_tokens"] = "invalid"
        frame = json.dumps({"type": "response.completed", "sequence_number": 1, "response": body})
    elif event == "malformed":
        frame = frame[:-1]

    class Hooks(RunHooks[Any]):
        async def on_agent_start(self, context: AgentHookContext[Any], agent: Agent[Any]) -> None:
            contexts.append(context)

    class Socket(DummyWSConnection):
        @property
        def transport(self) -> Socket:
            return self

        def abort(self) -> None:
            aborted.append(True)

        async def close(self) -> None:
            closing.set()
            if grouped:
                if event == "malformed":
                    try:
                        raise OSError("Host cleanup")
                    except OSError as cause:
                        raise signal from cause
                raise signal
            await asyncio.Event().wait()

    class Adapter(OpenAIResponsesWSModel):
        async def _open_websocket_connection(self, *args: Any, **kwargs: Any) -> DummyWSConnection:
            return Socket([frame])

    app = Assistant(tmp_path / "state")
    agent = Agent(name="Travel", model=Adapter("test", cast(Any, DummyWSClient())))
    task = asyncio.create_task(
        app.run(agent, "Hi", scope=OWNER, channel="chat", request_id="one", hooks=Hooks())
    )
    await asyncio.wait_for(closing.wait(), timeout=5)
    if not grouped:
        task.cancel()
    with pytest.raises(BaseExceptionGroup if grouped else asyncio.CancelledError) as caught:
        await task
    error = caught.value
    if grouped:
        assert error is signal
        if event == "malformed":
            assert isinstance(error.__context__, OSError)
            error = error.__context__
    while isinstance(error.__context__, asyncio.CancelledError):
        error = error.__context__
    assert error.__context__ is None
    assert aborted == [True]
    (context,) = contexts
    assert context.usage.requests == int(event in ("completed", "invalid_usage"))
    assert context.usage.total_tokens == (12 if event == "completed" else 0)
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("event_type", ["error", "response.error", "malformed", "peer", "timeout"])
async def test_websocket_errors_protect_request_data_and_preserve_retry_advice(
    tmp_path: Path, event_type: str
) -> None:
    frame = json.dumps(
        {
            "type": event_type,
            "request_id": "argument-marker",
            "error": {"code": "server_is_overloaded", "message": "argument-marker"},
        }
    )

    class Socket(DummyWSConnection):
        async def recv(self) -> str:
            if self._frames:
                return await super().recv()
            if event_type == "timeout":
                raise TimeoutError("argument-marker")
            raise _connection_closed_error("argument-marker")

    if event_type in ("peer", "timeout"):
        frame = _response_event_frame("response.created", "argument-marker", 1)
    socket = Socket([frame if event_type != "malformed" else frame[:-1]])
    advice: list[ModelRetryAdvice | None] = []
    errors: list[Exception] = []

    class Adapter(OpenAIResponsesWSModel):
        async def _open_websocket_connection(self, *args: Any, **kwargs: Any) -> DummyWSConnection:
            return socket

        def get_retry_advice(self, request: ModelRetryAdviceRequest) -> ModelRetryAdvice | None:
            errors.append(request.error)
            result = super().get_retry_advice(request)
            advice.append(result)
            return result

    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(
        OWNER, "seat", "profile-marker", source_id="seat", expected_revision=0
    )
    model = Adapter("test", cast(Any, DummyWSClient()))
    agent = Agent[Any](name="Support", model=model, model_settings={"retry": {"max_retries": 0}})
    with pytest.raises(TimeoutError if event_type == "timeout" else TurnRejected) as caught:
        await assistant.run(agent, "input-marker", scope=OWNER, channel="chat", request_id="one")
    (error,) = errors
    if event_type == "timeout":
        assert isinstance(error, TimeoutError)
        assert not error.__cause__ and not error.__context__
        assert "argument-marker" not in str(error)
    else:
        _assert_redacted(caught.value)
        _assert_redacted(error)
    assert "argument-marker" not in repr(vars(error))
    assert "argument-marker" not in repr(advice)
    assert len(socket.sent_messages) == 1 and socket.close_calls == 1
    (result,) = advice
    if event_type == "error":
        assert result and result.suggested and not result.response_started
    elif event_type in ("response.error", "peer", "timeout"):
        assert result and result.response_started and result.replay_safety == "unsafe"


@pytest.mark.parametrize(
    ("failure", "retry", "expected"),
    [
        ("failed", True, (4, [0, 0])),
        ("incomplete", True, (4, [0, 0])),
        ("error", True, (2, [])),
        ("read", False, (3, [])),
        ("read", True, (4, [0, 0])),
        ("error_envelope", False, (2, [])),
        ("queued", False, (2, [])),
        ("in_progress", False, (2, [])),
        ("cancelled", False, (2, [])),
        ("failure_details", False, (2, [])),
        ("chat_length", False, (3, [])),
        ("chat_length", True, (4, [0, 0])),
        ("chat_legacy", True, (4, [0, 12])),
        ("chat_cancel", True, (4, [0, 12])),
        ("chat_unknown_reason", False, (2, [])),
        ("chat_missing_choice", False, (2, [])),
        ("chat_missing_message", False, (2, [])),
        ("chat_missing_delta", False, (2, [])),
        ("chat_no_finish", False, (2, [])),
        ("chat_ambiguous_finish", False, (2, [])),
        ("chat_negative_index", False, (2, [])),
        ("invalid_usage", False, (3, [])),
        ("chat_invalid_usage", False, (3, [])),
        ("stream_invalid_usage", False, (3, [])),
        ("chat_stream_invalid_usage", False, (3, [])),
        ("arguments", False, (3, [])),
        ("arguments", True, (4, [0, 0])),
    ],
)
async def test_rejected_child_with_an_unreported_attempt(
    tmp_path: Path, failure: str, retry: bool, expected: tuple[int, list[int]]
) -> None:
    adapter = OpenAIChatCompletionsModel if failure.startswith("chat") else OpenAIResponsesModel
    stream = failure in (
        "failed",
        "incomplete",
        "error",
        "read",
        "chat_cancel",
        "chat_missing_delta",
        "chat_no_finish",
        "chat_ambiguous_finish",
        "stream_invalid_usage",
        "chat_stream_invalid_usage",
    )
    requests: list[httpx2.Request] = []
    errors: list[Exception] = []
    reported = asyncio.Event()

    @input_guardrail
    async def stop_after_report(context: Any, agent: Any, text: Any) -> GuardrailFunctionOutput:
        await asyncio.wait_for(reported.wait(), timeout=10)
        raise RuntimeError("check failed")

    def recover(context: RunContextWrapper[Any], error: Exception) -> str:
        errors.append(error)
        return "unavailable"

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if retry and len(requests) == 1:
            raise httpx2.ConnectError("offline", request=request)
        if failure.endswith("invalid_usage"):
            if adapter is OpenAIChatCompletionsModel:
                body = _chat_completion("done").model_dump(mode="json")
            else:
                body = get_response_obj([assistant_message("done")]).model_dump(mode="json")
                body["status"] = "completed"
            body["usage"]["total_tokens"] = "invalid"
            return _as_stream(body) if stream else httpx2.Response(200, json=body)
        if failure == "chat_cancel":
            return _broken_stream("cancel", reported=reported)
        if failure == "error":
            return httpx2.Response(
                200,
                text='data: {"type":"error","sequence_number":1,"code":"server_error",'
                '"param":null,"message":"unavailable"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        if adapter is OpenAIChatCompletionsModel:
            body = _chat_completion("").model_dump(mode="json")
            if failure == "chat_legacy":
                body["choices"][0]["message"]["function_call"] = {"name": "act", "arguments": "{}"}
                return httpx2.Response(200, json=body)
            body["choices"][0]["finish_reason"] = (
                "unknown" if failure == "chat_unknown_reason" else "length"
            )
            if failure == "chat_missing_choice":
                body["choices"] = [{}]
            if failure in ("chat_missing_message", "chat_missing_delta"):
                del body["choices"][0]["message"]
            if failure == "chat_no_finish":
                body["choices"][0]["finish_reason"] = None
                body["choices"][0]["message"]["content"] = "still working"
            if failure == "chat_ambiguous_finish":
                body["choices"].append({**body["choices"][0], "finish_reason": "stop"})
            if failure == "chat_negative_index":
                body["choices"][0].update(index=-1, finish_reason="stop")
                body["choices"][0]["message"]["content"] = "answer"
            body["usage"] = None
            return _as_stream(body) if stream else httpx2.Response(200, json=body)
        body = get_response_obj([assistant_message("done")]).model_dump(mode="json")
        # Only the adapter can mark a completed request.
        body.update(status="completed", usage=None, _agents_sdk_request_completed_without_usage=77)
        if failure == "error_envelope":
            return httpx2.Response(
                200, json={"error": {"code": "server_error", "message": "failed"}}
            )
        if failure == "failure_details":
            body["incomplete_details"] = {"reason": "max_output_tokens"}
            return httpx2.Response(200, json=body)
        if not stream and failure != "arguments":
            body["status"] = failure
            return httpx2.Response(200, json=body)
        if failure == "read":
            return _broken_stream("read", body)
        if failure == "arguments":
            item = function_call("act", {}, call_id="bad").model_dump(mode="json")
            item["arguments"] = {"bad": True}
            body["output"] = [item]
            return httpx2.Response(200, json=body)
        body.update(status=failure, output=[])
        return _as_stream(body)

    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        child = Agent[Any](
            name="Child",
            model=adapter("test", client),
            input_guardrails=[stop_after_report] if failure == "chat_cancel" else [],
            model_settings={
                "retry": {
                    "max_retries": int(retry),
                    "policy": lambda ctx: RetryDecision(True, delay=0),
                }
            },
        ).as_tool(
            "lookup",
            "Look up",
            on_stream=(lambda event: None) if stream else None,
            failure_error_function=recover,
        )
        usage = await _parent_usage(tmp_path, child)
    assert len(errors) == 1
    assert len(requests) == 1 + int(retry)
    assert (usage.requests, [u.total_tokens for u in usage.request_usage_entries]) == expected


async def test_stream_wrapper_omits_confirmed_usage(tmp_path: Path) -> None:
    class Wrapper(OpenAIResponsesModel):
        async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            async for event in super().stream_response(*args, **kwargs):
                if isinstance(event, ResponseCompletedEvent):
                    event = ResponseCompletedEvent.model_validate(
                        event.model_dump(exclude={"response": {"usage"}})
                    )
                yield event

    def respond(request: httpx2.Request) -> httpx2.Response:
        counts = Usage(requests=1, input_tokens=7, output_tokens=5, total_tokens=12)
        response = get_response_obj([assistant_message("answer")], usage=counts)
        response.status = "completed"
        return _as_stream(response.model_dump(mode="json"))

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        child = Agent[Any](name="Child", model=Wrapper("test", client)).as_tool(
            "lookup", "Look up", on_stream=lambda _: None, failure_error_function=None
        )
        usage = await _parent_usage(tmp_path, child)

    assert (usage.requests, usage.input_tokens, usage.output_tokens, usage.total_tokens) == (
        3,
        7,
        5,
        12,
    )
    assert [entry.total_tokens for entry in usage.request_usage_entries] == [12]


@pytest.mark.parametrize("answer", ["arriving", "  "])
@pytest.mark.parametrize("source", ["chat", "responses", "responses_extra", "synthetic"])
async def test_copied_completion_without_usage_counts_only_confirmed_requests(
    tmp_path: Path, source: str, answer: str
) -> None:
    errors: list[Exception] = []

    def recover(context: RunContextWrapper[Any], error: Exception) -> str:
        errors.append(error)
        return "unavailable"

    response = get_response_obj([assistant_message(answer)])
    response.status = "completed"
    response.usage = None

    def respond(request: httpx2.Request) -> httpx2.Response:
        body = (_chat_completion(answer) if source == "chat" else response).model_dump(mode="json")
        body.pop("usage", None)
        if source == "responses_extra":
            body["_agents_sdk_request_completed_without_usage"] = 77
        return _as_stream(body)

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        model: Model
        if source == "synthetic":
            event = ResponseCompletedEvent(
                type="response.completed", response=response, sequence_number=1
            )
            model = ScriptedModel([ModelStep.stream([event])])
        else:
            adapter = _CopyingChat if source == "chat" else _CopyingResponses
            model = adapter("test", client)
        child = Agent[Any](name="Child", model=model).as_tool(
            "lookup", "Look up", on_stream=lambda _: None, failure_error_function=recover
        )
        usage = await _parent_usage(tmp_path, child)
    assert [type(error) for error in errors] == ([] if answer.strip() else [TurnRejected])
    assert usage.requests == (2 if source == "synthetic" else 3)
    assert usage.total_tokens == 0
    assert not usage.request_usage_entries


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("refusal", "missing", "reason"),
    [
        ("Cannot help.", False, "content_filter"),
        (None, False, "content_filter"),
        (None, True, "content_filter"),
        (None, True, "content_filter:SAFETY"),
    ],
)
async def test_filtered_chat_refusal_keeps_sdk_exception(
    tmp_path: Path, stream: bool, refusal: str | None, missing: bool, reason: str
) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        body = _chat_completion("").model_dump(mode="json")
        choice = body["choices"][0]
        choice["finish_reason"] = reason
        if missing:
            del choice["message"]
        else:
            choice["message"].update(content=None, refusal=refusal)
        return _as_stream(body) if stream else httpx2.Response(200, json=body)

    assistant = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        model = OpenAIChatCompletionsModel(
            "test",
            client,
            recognize_extended_content_filter=missing,
            buffer_streamed_tool_calls=reason.endswith("SAFETY"),
        )
        agent = Agent[Any](name="Support", model=model)
        if stream:
            child = agent.as_tool(
                "lookup", "Look up", on_stream=lambda event: None, failure_error_function=None
            )
            parent = ScriptedModel([[function_call("lookup", {"input": "hi"}, call_id="child")]])
            agent = Agent(name="Parent", model=parent, tools=[child])
        with pytest.raises(ModelRefusalError) as error:
            await assistant.run(agent, "hi", scope=OWNER, channel="chat", request_id="one")
        suffix = " (SAFETY)" if reason.endswith("SAFETY") else ""
        assert error.value.refusal == (
            refusal or f"Response withheld by the provider's content filter{suffix}."
        )
    assert not await assistant.history(OWNER, "chat")


async def test_valid_refusal_keeps_sdk_exception(tmp_path: Path) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        body = get_response_obj([assistant_message("unused")]).model_dump(mode="json")
        body["output"][0]["content"] = [{"type": "refusal", "refusal": "Cannot help."}]
        return httpx2.Response(200, json=body)

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent = Agent[Any](name="Support", model=OpenAIResponsesModel("test", client))
        with pytest.raises(ModelRefusalError) as error:
            await Assistant(tmp_path / "state").run(
                agent, "hi", scope=OWNER, channel="chat", request_id="one"
            )
        assert error.value.refusal == "Cannot help."
        assert error.value.run_data is None


@pytest.mark.parametrize("status", ["searching", "completed", "failed"])
async def test_hosted_search_must_finish_before_local_action(
    tmp_path: Path, status: Literal["searching", "completed", "failed"]
) -> None:
    effects: list[str] = []

    @function_tool
    def act() -> str:
        effects.append("called")
        return "ok"

    def respond(request: httpx2.Request) -> httpx2.Response:
        search = ResponseFileSearchToolCall(
            id="fs", type="file_search_call", queries=["q"], status=status
        )
        response = get_response_obj(
            [assistant_message("done")]
            if effects
            else [search, function_call("act", {}, call_id="action")]
        )
        return httpx2.Response(200, json=response.model_dump(mode="json", exclude_none=True))

    assistant = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent = Agent[Any](
            name="Support",
            model=OpenAIResponsesModel("test", client),
            tools=[FileSearchTool(vector_store_ids=["store"]), act],
        )
        turn = assistant.run(agent, "hi", scope=OWNER, channel="chat", request_id="one")
        if status == "searching":
            with pytest.raises(TurnRejected):
                await turn
            assert not effects
            assert not await assistant.history(OWNER, "chat")
        else:
            assert (await turn).output == "done"
            assert effects == ["called"]


@pytest.mark.parametrize("stream", [False, True])
async def test_agent_tool_cannot_share_a_server_conversation(tmp_path: Path, stream: bool) -> None:
    sent: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(
            200, json=get_response_obj([assistant_message("unexpected")]).model_dump(mode="json")
        )

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        child = Agent[Any](
            name="Worker",
            model=OpenAIResponsesModel("test", client),
            model_settings=ModelSettings(extra_body={"previous_response_id": "other"}),
        )
        tool = child.as_tool("worker", "Check", on_stream=(lambda event: None) if stream else None)
        model = ScriptedModel(
            [
                [function_call("worker", {"input": "personal"}, call_id="child")],
                [assistant_message("I could not check.")],
            ]
        )
        await Assistant(tmp_path / "state").run(
            Agent(name="Support", model=model, tools=[tool]),
            "hello",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert len(model.calls) == 2
    assert not sent


@pytest.mark.parametrize("adapter", [OpenAIChatCompletionsModel, _CopyingChat])
@pytest.mark.parametrize("finish", ["length", "content_filter", "function_call", "tool_calls"])
async def test_partial_chat_answer_cannot_commit_a_proposal(
    tmp_path: Path,
    adapter: type[OpenAIChatCompletionsModel],
    finish: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_DEFAULT_MODEL", raising=False)
    requests: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        proposal = len(requests) == 2
        message: dict[str, Any] = {"role": "assistant", "content": "Try restarting your"}
        if finish == "function_call" and not proposal:
            message["function_call"] = {"name": "list_checks", "arguments": "{}"}
        if proposal:
            message["content"] = None
            message["tool_calls"] = [
                {
                    "id": "edit",
                    "type": "function",
                    "function": {
                        "name": "remember",
                        "arguments": json.dumps({"key": "tone", "value": "brief"}),
                    },
                }
            ]
        return httpx2.Response(
            200,
            json={
                "id": "reply",
                "object": "chat.completion",
                "created": 1,
                "model": "test",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls" if proposal else finish,
                        "message": message,
                    }
                ],
            },
        )

    async def approve(scope: Scope, changes: Changes) -> bool:
        pytest.fail("A partial answer cannot authorize an edit")

    assistant = Assistant(tmp_path / "state")
    agent = Agent[Any](name="Support", model=get_default_model())
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        config = RunConfig(model=adapter("test", client), tracing_disabled=True)
        ordinary = await Runner.run(agent, "hello", run_config=config)
        assert ordinary.final_output == "Try restarting your"
        assert "_provider_incomplete" not in asdict(ordinary.raw_responses[0])
        with pytest.raises(TurnRejected):
            await assistant.run(
                agent,
                "hello",
                scope=OWNER,
                channel="chat",
                request_id="one",
                case_note="test",
                run_config=config,
                approve=approve,
            )
    direct, first, last = requests
    for key in ("reasoning_effort", "verbosity"):
        assert first.get(key) == last.get(key) == direct.get(key)
    assert first["store"] is last["store"] is False
    assert not await assistant.history(OWNER, "chat")
    assert not (await assistant.profile(OWNER)).notes
    summary = await assistant.summarize(OWNER, model=ScriptedModel())
    assert summary is None


@pytest.mark.parametrize("api", ["responses", "chat_completions"])
async def test_missing_token_counts_do_not_invalidate_an_answer(tmp_path: Path, api: str) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        if api == "responses":
            body = get_response_obj([assistant_message("ok")]).model_dump()
            body["usage"]["input_tokens"] = None
            del body["usage"]["input_tokens_details"]["cache_write_tokens"]
        else:
            body = _chat_completion("ok").model_dump()
            body["usage"] = {"prompt_tokens": None, "completion_tokens": 5, "total_tokens": 12}
        body["usage"]["special_tokens"] = ["END"]
        return httpx2.Response(200, json=body)

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        adapter = OpenAIResponsesModel if api == "responses" else OpenAIChatCompletionsModel
        receipt = await Assistant(tmp_path / "state").run(
            Agent(name="Support", model=adapter("test", client)),
            "hello",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert receipt.output == "ok"


@pytest.mark.parametrize(
    ("adapter", "api"),
    [
        ("native", "responses"),
        ("native_run", "responses"),
        ("native", "chat_completions"),
        ("azureopenai", "chat_completions"),
    ],
)
@pytest.mark.parametrize("store", [None, False, True])
async def test_storage_keyword_reaches_the_provider_once(
    tmp_path: Path, adapter: str, api: Literal["responses", "chat_completions"], store: bool | None
) -> None:
    requests: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        response = _response("ok") if api == "responses" else _chat_completion("ok")
        return httpx2.Response(200, json=response.model_dump(mode="json"))

    assistant = Assistant(tmp_path / "state")
    endpoint = "https://example.invalid"
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    azure = adapter == "azureopenai"
    async with (
        AsyncAzureOpenAI(
            azure_endpoint=endpoint, api_version="preview", api_key="test", http_client=http
        )
        if azure
        else AsyncOpenAI(api_key="test", http_client=http)
    ) as client:
        extras: dict[str, Any] = {"store": store}
        model: Model
        if api == "responses":
            model = OpenAIResponsesModel("test", client)
        else:
            model = OpenAIChatCompletionsModel("test", client)
        settings = ModelSettings(extra_args=extras)
        agent = Agent[Any](name="Support", model=model)
        if adapter != "native_run":
            agent = agent.clone(model_settings=settings)
        config = RunConfig(model_settings=settings if adapter == "native_run" else None)
        receipt = await assistant.run(
            agent, "hello", scope=OWNER, channel="chat", request_id="one", run_config=config
        )
        assert receipt.output == "ok"
    (request,) = requests
    assert request["store"] is (store is True)
    assert settings.extra_args is not None and settings.extra_args["store"] is store


@pytest.mark.parametrize("api", [None, "responses", "chat_completions"])
async def test_any_llm_rejected_before_dispatch(
    tmp_path: Path,
    api: Literal["responses", "chat_completions"] | None,
    recwarn: pytest.WarningsRecorder,
) -> None:
    pytest.importorskip("any_llm")
    from agents.extensions.models.any_llm_model import AnyLLMModel

    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        body = _chat_completion_with_tool_call(thought_signature="test").model_dump(mode="json")
        body["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = {
            "city": "argument-marker"
        }
        return httpx2.Response(200, json=body)

    assistant = Assistant(tmp_path / "state")
    await assistant.run(
        Agent(name="Support", model=ScriptedModel([[assistant_message("ok")]])),
        "hello",
        scope=OWNER,
        channel="chat",
        request_id="one",
        case_note="Restarted",
    )
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        model = AnyLLMModel("openai/test", api=api, api_key="test")
        model._get_provider().client = client
        with pytest.raises(ValueError, match="AnyLLM"):
            await assistant.run(
                Agent(name="Support", model=model),
                "hi",
                scope=OWNER,
                channel="voice",
                request_id="two",
            )
        with pytest.raises(ValueError, match="AnyLLM"):
            await assistant.summarize(OWNER, model=model)
        await _assert_forwarded_model_rejected(
            assistant, Agent(name="Support", model=model), "AnyLLM"
        )
    assert not requests
    assert not any("argument-marker" in str(w.message) for w in recwarn)
    assert not await assistant.history(OWNER, "voice")
    assert await assistant.summary(OWNER) is None


@pytest.mark.parametrize("nested", [False, True])
async def test_null_body_cannot_mask_the_default(tmp_path: Path, nested: bool) -> None:
    model = ScriptedModel([[assistant_message("ok")]])
    body = {"store": None, "option": "keep"}
    settings = (
        ModelSettings(extra_args={"extra_body": body}) if nested else ModelSettings(extra_body=body)
    )
    agent = Agent[Any](name="Support", model=model, model_settings=settings)
    await Assistant(tmp_path / "state").run(
        agent, "hello", scope=OWNER, channel="chat", request_id="one"
    )
    (call,) = model.calls
    assert call.model_settings.store is False
    assert call.model_settings.extra_body == {"option": "keep"}
    assert body == {"store": None, "option": "keep"}


@pytest.mark.parametrize(
    "settings",
    [
        ModelSettings(store=False, extra_args={"store": True}),
        ModelSettings(extra_args={"store": True}, extra_body={"store": False}),
        ModelSettings(extra_args={"extra_body": {"store": "true"}}),
        ModelSettings(extra_body=[("store", True)]),
        ModelSettings(extra_body={"store": False}, extra_args={"extra_body": {"store": True}}),
    ],
)
async def test_ambiguous_storage_fails_before_dispatch(
    tmp_path: Path, settings: ModelSettings
) -> None:
    model = ScriptedModel([[assistant_message("unexpected")]])
    agent = Agent[Any](name="Support", model=model, model_settings=settings)
    with pytest.raises(ValueError, match="store|extra_body"):
        await Assistant(tmp_path / "state").run(
            agent, "hello", scope=OWNER, channel="chat", request_id="one"
        )
    assert not model.calls


@pytest.mark.parametrize(
    "failure",
    [
        {"status": "cancelled"},
        {"incomplete_details": {"reason": "max_output_tokens"}},
        {"error": {"code": "server_error", "message": "failed"}},
    ],
)
async def test_response_failure_prevents_committing_a_finished_message(
    tmp_path: Path, failure: dict[str, Any]
) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        response = get_response_obj([assistant_message("partial")])
        return httpx2.Response(
            200, json={**response.model_dump(mode="json", exclude_none=True), **failure}
        )

    assistant = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent = Agent[Any](name="Support", model=OpenAIResponsesModel("test", client))
        ordinary = await Runner.run(agent, "hello", run_config=RunConfig(tracing_disabled=True))
        assert ordinary.final_output == "partial"
        with pytest.raises(TurnRejected):
            await assistant.run(agent, "hello", scope=OWNER, channel="chat", request_id="one")
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("final", [False, True])
async def test_completed_commentary_needs_a_final_answer(tmp_path: Path, final: bool) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        progress = assistant_message("Checking").model_copy(update={"phase": "commentary"})
        response = get_response_obj([progress])
        response.status = "completed"
        if final:
            answer = assistant_message("Resolved", item_id="final")
            response.output.append(answer.model_copy(update={"phase": "final_answer"}))
        return httpx2.Response(200, json=response.model_dump(mode="json"))

    assistant = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent = Agent[Any](name="Support", model=OpenAIResponsesModel("test", client))
        ordinary = await Runner.run(agent, "hi", run_config=RunConfig(tracing_disabled=True))
        assert ordinary.final_output == ("Resolved" if final else "Checking")
        turn = assistant.run(agent, "hi", scope=OWNER, channel="chat", request_id="one")
        if final:
            assert (await turn).output == "Resolved"
        else:
            with pytest.raises(TurnRejected):
                await turn
            assert not await assistant.history(OWNER, "chat")


async def test_litellm_runs_normally_but_cannot_supply_checked_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    litellm = pytest.importorskip("litellm")
    from agents.extensions.models.litellm_model import LitellmModel

    requests: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        response = _chat_completion("ok").model_dump(mode="json")
        if len(requests) > 1:
            # LiteLLM can report stop even when the provider never did.
            response["choices"][0]["finish_reason"] = None
        return httpx2.Response(200, json=response)

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        model = LitellmModel(model="openai/test", api_key="test")
        agent = Agent[Any](
            name="Support",
            model=model,
            model_settings=ModelSettings(extra_args={"client": client}),
        )
        ordinary = await Runner.run(agent, "hello", run_config=RunConfig(tracing_disabled=True))
        assert ordinary.final_output == "ok"
        assistant = Assistant(tmp_path / "state")
        with pytest.raises(ValueError, match="LiteLLM"):
            await assistant.run(agent, "hello", scope=OWNER, channel="chat", request_id="one")
        await _assert_forwarded_model_rejected(assistant, agent, "LiteLLM")
        assert not await assistant.history(OWNER, "chat")
        (request,) = requests
        assert "store" not in request

    async def unexpected(**kwargs: Any) -> None:
        pytest.fail("A summary must not send case notes to this adapter")

    monkeypatch.setattr(litellm, "acompletion", unexpected)
    await assistant.run(
        Agent(name="Support", model=ScriptedModel([[assistant_message("ok")]])),
        "hello",
        scope=OWNER,
        channel="chat",
        request_id="two",
        case_note="Restarted",
    )
    with pytest.raises(ValueError, match="LiteLLM"):
        await assistant.summarize(OWNER, model=model)
    assert await assistant.summary(OWNER) is None


@pytest.mark.parametrize(
    "source",
    [
        "plain",
        "stream",
        "stream_repeated",
        "response_details",
        "response_stream_details",
        "response_stream_complete",
        "response_stream_failed",
        "response_stream_repeated",
        "response_stream_late_item",
        "length",
        "wrapped_length",
        "content_filter",
        "tool_calls",
        "split_tool_calls",
        "split_buffered",
        "split_repeated",
        "split_named",
        "split_named_buffered",
        "split_changed_id",
        "split_changed_id_buffered",
        "split_changed_completion",
        "split_changed_completion_buffered",
        "late_call",
        "late_fragment",
        "usage_trailer",
        "mixed_legacy",
        "other_eof",
        "litellm_eof",
        "any_llm",
    ],
)
async def test_agent_tool_checks_completion_before_running_a_child_action(
    tmp_path: Path, source: str
) -> None:
    effects: list[str] = []
    requests: list[httpx2.Request] = []

    @function_tool
    def act() -> str:
        effects.append("called")
        return "ok"

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        assert json.loads(request.content)["store"] is False
        if source.startswith("response_"):
            response = get_response_obj([function_call("act", {}, call_id="child")])
            if source.endswith("details"):
                response.incomplete_details = IncompleteDetails(reason="max_output_tokens")
            payload = response.model_dump(mode="json", exclude_none=True)
            if source == "response_stream_failed":
                payload["output"][0]["status"] = "failed"
            if source == "response_details":
                return httpx2.Response(200, json=payload)
            event = {"type": "response.completed", "sequence_number": 1, "response": payload}
            stream = f"data: {json.dumps(event)}\n\n"
            if source == "response_stream_repeated":
                stream += f"data: {json.dumps(dict(event, sequence_number=2))}\n\n"
            if source == "response_stream_late_item":
                late = {
                    "type": "response.output_item.done",
                    "sequence_number": 2,
                    "output_index": 1,
                    "item": assistant_message("Late").model_dump(mode="json"),
                }
                stream += f"data: {json.dumps(late)}\n\n"
            return httpx2.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                text=stream + "data: [DONE]\n\n",
            )
        call: dict[str, Any] = {
            "index": 0,
            "id": "child",
            "type": "function",
            "function": {"name": "act", "arguments": "{}"},
        }
        choice = {
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [call]},
            "finish_reason": None if source.endswith("eof") else source.removeprefix("wrapped_"),
        }
        chunk = {
            "id": "reply",
            "model": "test",
            "object": "chat.completion.chunk",
            "created": 1,
            "choices": [choice],
        }
        trailer = "" if source.endswith("eof") else "data: [DONE]\n\n"
        if source.startswith("split_"):
            choice["finish_reason"] = None
            delta = {}
            if source == "split_buffered":
                delta["tool_calls"] = [{"index": 0, "id": call.pop("id")}]
            elif source == "split_repeated" or source.startswith("split_changed_id"):
                call["function"]["arguments"] = "{"
                delta["tool_calls"] = [
                    {
                        "index": 0,
                        "id": "child" if source == "split_repeated" else "second",
                        "function": {"name": "act", "arguments": "}"},
                    }
                ]
            finish = {
                "index": 0,
                "delta": delta,
                "finish_reason": "stop" if source.startswith("split_named") else "tool_calls",
            }
            end = {**chunk, "choices": [finish]}
            if source.startswith("split_changed_completion"):
                end["id"] = "other"
            trailer = f"data: {json.dumps(end)}\n\n" + trailer
        if source in ("late_call", "late_fragment", "usage_trailer"):
            choice["finish_reason"] = "tool_calls"
            if source == "late_call":
                extra = {**call, "id": "late", "index": 1}
            elif source == "late_fragment":
                call["function"]["arguments"] = "{"
                extra = {"index": 0, "function": {"arguments": "}"}}
            end = {**chunk, "choices": []}
            if source == "usage_trailer":
                end["usage"] = {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12}
            else:
                end["choices"] = [{"index": 0, "delta": {"tool_calls": [extra]}}]
            trailer = f"data: {json.dumps(end)}\n\n" + trailer
        if source == "mixed_legacy":
            choice["finish_reason"] = "tool_calls"
            choice["delta"] = {
                "tool_calls": [call],
                "function_call": {"name": "discarded", "arguments": "{}"},
            }
        return httpx2.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=f"data: {json.dumps(chunk)}\n\n{trailer}",
        )

    async with AsyncOpenAI(
        base_url="https://example.invalid" if source == "other_eof" else None,
        api_key="test",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        incomplete = function_call("act", {}, call_id="child").model_copy(
            update={"status": "incomplete"}
        )
        child_model: Model
        if source == "any_llm":
            pytest.importorskip("any_llm")
            from agents.extensions.models.any_llm_model import AnyLLMModel

            child_model = AnyLLMModel("openai/test", api="chat_completions", api_key="test")
            child_model._get_provider().client = client
        elif source == "litellm_eof":
            pytest.importorskip("litellm")
            from agents.extensions.models.litellm_model import LitellmModel

            child_model = LitellmModel(model="openai/test", api_key="test")
        elif source == "plain":
            child_model = ScriptedModel([[incomplete]])
        elif source == "stream":
            child_model = ScriptedModel([get_exact_output_stream_step([incomplete])])
        elif source == "stream_repeated":
            completed = ResponseCompletedEvent(
                type="response.completed",
                sequence_number=1,
                response=get_response_obj([function_call("act", {}, call_id="child")]),
            )
            child_model = ScriptedModel([ModelStep.stream([completed, completed])])
        elif source.startswith("response_"):
            child_model = OpenAIResponsesModel("test", client)
        elif source == "wrapped_length":
            child_model = _CopyingChat("test", client)
        else:
            child_model = OpenAIChatCompletionsModel(
                "test",
                client,
                buffer_streamed_tool_calls=source.endswith("_buffered")
                or source == "late_fragment",
            )
        child = Agent[Any](name="Worker", tools=[act], model=child_model)
        if source.startswith("split_named"):
            child = child.clone(model_settings=ModelSettings(tool_choice="act"))
        if source == "litellm_eof":
            child = child.clone(model_settings=ModelSettings(extra_args={"client": client}))
        tool = child.as_tool(
            "worker",
            "Check",
            on_stream=None if source in ("plain", "response_details") else lambda event: None,
            max_turns=1,
        )
        model = ScriptedModel(
            [
                [function_call("worker", {"input": "check"}, call_id="parent")],
                [assistant_message("done")],
            ]
        )
        await Assistant(tmp_path / "state").run(
            Agent(name="Support", model=model, tools=[tool]),
            "hello",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    complete = source in (
        "tool_calls",
        "split_tool_calls",
        "split_buffered",
        "split_repeated",
        "split_named",
        "split_named_buffered",
        "usage_trailer",
        "response_stream_complete",
    )
    assert effects == (["called"] if complete else [])
    if source.startswith("response_"):
        assert len(requests) == 1
    if source in ("litellm_eof", "any_llm"):
        assert not requests


@pytest.mark.parametrize(
    ("case", "websocket", "accepted"),
    [
        ("terminal", False, True),
        ("terminal", True, True),
        ("terminal_repair", False, True),
        ("terminal_partial_input", False, True),
        ("terminal_refusal_part", False, False),
        ("terminal_text_part", True, False),
        ("terminal_refusal", True, False),
        ("terminal_summary_text", False, False),
        ("terminal_summary_part", True, False),
        ("terminal_summary_interrupted", False, False),
        ("terminal_summary_done", False, True),
        ("terminal_summary_snapshot", False, False),
        ("terminal_summary_item", False, False),
        ("terminal_summary_match", True, True),
        ("terminal_trailing_input", False, False),
        ("terminal_malformed_item", True, False),
        ("terminal_short_escape", False, False),
        ("terminal_partial_escape", True, True),
        ("terminal_partial_pair", False, True),
        ("terminal_broken_pair", True, False),
        ("terminal_function_spacing", True, True),
        ("terminal_changed_input", False, False),
        ("terminal_changed_input", True, False),
        ("terminal_missing_item", False, False),
        ("terminal_late_input", True, False),
        ("terminal_orphan_input", False, False),
        ("terminal_reused_id", True, False),
        ("terminal_changed_kind", False, False),
        ("terminal_custom_input", False, False),
        ("terminal_mcp_input", True, False),
        ("terminal_shell_match", False, True),
        ("terminal_shell_mismatch", False, False),
        ("terminal_shell_extra", True, False),
        ("terminal_shell_added", False, True),
        ("terminal_shell_added_extra", True, False),
        ("terminal_shell_delta", True, True),
        ("terminal_shell_delta_extra", False, False),
        ("terminal_result_delta", False, True),
        ("terminal_result_delta_extra", True, False),
        ("terminal_command_replaced", False, False),
        ("terminal_late_command", True, False),
        ("terminal_reroute", False, False),
        ("terminal_conflict", False, False),
        ("terminal_conflict", True, False),
        ("terminal_target", False, False),
        ("terminal_lost_namespace", False, False),
        ("terminal_lost_caller", True, False),
        ("terminal_bad_caller", False, False),
        ("terminal_changed_call", False, False),
        ("terminal_new_item_id", True, True),
        ("terminal_late_target", False, False),
        ("terminal_unplaced_target", True, False),
        ("terminal_missing_part", False, False),
        ("terminal_untyped_part", True, False),
        ("terminal_search_to_function", True, False),
        ("terminal_search_progress", False, False),
        ("terminal_mcp_fragment", True, False),
        ("terminal_text_fragment", False, False),
        ("terminal_tools_snapshot", True, False),
        ("terminal_hosted_progress", True, True),
        ("terminal_hosted", False, True),
        ("terminal_hosted_formatting", False, True),
        ("terminal_hosted_fallback", True, True),
        ("terminal_hosted_completed", False, True),
        ("terminal_hosted_failed", True, False),
        ("terminal_hosted_error_completed", False, False),
        ("terminal_hosted_error_failed", True, True),
        ("terminal_hosted_error_status", False, True),
        ("terminal_hosted_error_snapshot", False, False),
        ("terminal_hosted_error_added", True, False),
        ("terminal_hosted_listing_snapshot", True, False),
        ("terminal_hosted_matching_snapshot", False, True),
        ("terminal_hosted_moved", False, False),
        ("terminal_hosted_removed", False, False),
        ("terminal_hosted_input", True, False),
        ("terminal_hosted_target", False, False),
        ("terminal_shell_metadata", True, True),
        ("terminal_shell_result", False, False),
        ("terminal_shell_to_function", True, False),
        ("terminal_result_switched", False, False),
        ("terminal_result_matched", True, True),
        ("terminal_duplicate", False, False),
        ("terminal_invalid_text", False, False),
        ("terminal_invalid_text", True, False),
        ("terminal_item_id", True, False),
        ("terminal_omitted_id", False, False),
        ("terminal_placeholder_id", True, False),
        ("terminal_anonymous", False, True),
        ("fallback_provisional_id", False, True),
        ("fallback_provisional_id", True, True),
        ("fallback_completed_id", False, False),
        ("fallback_completed_id", True, False),
        ("incomplete", False, False),
        ("incomplete", True, False),
        ("failed_call", True, False),
        ("changed_response", False, False),
        ("changed_response", True, False),
        ("changed_item_response", False, False),
        ("complete", False, True),
        ("complete", True, True),
        ("gap", False, False),
        ("duplicate", False, False),
        ("duplicate_id", False, False),
        ("unfinished", False, False),
        ("orphan_delta", False, False),
        ("late_delta", False, False),
        ("changed_id", False, False),
        ("changed_call", False, False),
        ("lost_namespace", False, False),
        ("lost_caller", False, False),
        ("changed_input", False, False),
        ("custom_input", False, False),
        ("mcp_input", False, False),
        ("message_delta", False, False),
        ("function_input", False, True),
        ("function_spacing", False, True),
        ("terminal_input_target", False, False),
        ("terminal_late_caller", True, False),
        ("terminal_delta_target", False, False),
        ("terminal_added_incomplete", False, False),
        ("terminal_snapshot_incomplete", True, False),
        ("terminal_snapshot_target", True, False),
        ("terminal_unplaced_delta", False, False),
        ("terminal_snapshot_input", False, False),
        ("terminal_added_input", False, False),
        ("terminal_added_partial", True, True),
        ("terminal_snapshot_match", True, True),
        ("snapshot_fallback", True, True),
        ("snapshot_gap", False, False),
        ("snapshot_complete", True, True),
        ("terminal_snapshot_gap", True, True),
        ("snapshot_repair", False, False),
        ("terminal_snapshot_repair", True, True),
        ("added_repair", False, False),
        ("terminal_added_repair", True, True),
        ("early_snapshot_repair", True, False),
        ("terminal_competing_input", False, False),
        ("terminal_competing_fragment", True, False),
        ("matching_input_target", True, True),
        ("shell_match", False, True),
        ("shell_container", False, False),
        ("terminal_shell_container", True, False),
        ("shell_mismatch", False, False),
        ("shell_extra", False, False),
    ],
)
async def test_child_stream_requires_one_consistent_tool_completion(
    tmp_path: Path, case: str, websocket: bool, accepted: bool
) -> None:
    effects: list[str] = []

    @function_tool
    def act() -> str:
        effects.append("called")
        return "ok"

    async def execute(request: Any) -> str:
        effects.extend(request.data.action.commands)
        return "ok"

    call = function_call("act", {}, call_id="child").model_dump(mode="json", exclude_none=True)
    call.update(id="fc_1")
    call.pop("status", None)
    terminal = get_response_obj([]).model_dump(mode="json", exclude_none=True)
    if case.startswith("terminal") or case in ("changed_response", "incomplete", "failed_call"):
        terminal["output"] = [call]
    created = {"type": "response.created", "response": {**terminal, "output": []}}
    added: dict[str, Any] = {
        "type": "response.output_item.added",
        "output_index": 0,
        "item": {**call, "status": "in_progress", "arguments": ""},
    }
    done = {"type": "response.output_item.done", "output_index": 0, "item": call}
    delta = {
        "type": "response.function_call_arguments.delta",
        "output_index": 0,
        "item_id": "fc_1",
        "delta": "{",
    }
    position = {"output_index": 0, "item_id": "fc_1"}
    variants: dict[str, list[dict[str, Any]]] = {
        "terminal": [created, done],
        "terminal_snapshot_target": [
            {
                "type": "response.in_progress",
                "response": {**terminal, "output": [{**added["item"], "namespace": "other"}]},
            },
        ],
        "terminal_competing_input": [{**done, "item": {**call, "params": {"extra": True}}}],
        "terminal_unplaced_delta": [{**delta, "output_index": -1, "namespace": "other"}, done],
        "terminal_competing_fragment": [{**delta, "custom": {"input": "other"}}, done],
        "terminal_refusal_part": [
            {
                **position,
                "type": "response.content_part.done",
                "content_index": 0,
                "part": {"type": "refusal", "refusal": "Cannot help."},
            }
        ],
        "terminal_text_part": [
            {
                **position,
                "type": "response.output_text.done",
                "content_index": 0,
                "text": "Ready",
                "logprobs": [],
            }
        ],
        "terminal_refusal": [
            {
                **position,
                "type": "response.refusal.done",
                "content_index": 0,
                "refusal": "Cannot help.",
            }
        ],
        "terminal_repair": [{**done, "item": {**call, "arguments": "{"}}],
        "terminal_malformed_item": [{**done, "item": {**call, "arguments": '{"value":1]'}}],
        "terminal_short_escape": [{**done, "item": {**call, "arguments": r'{"value":"\uZ"}'}}],
        "terminal_partial_escape": [{**done, "item": {**call, "arguments": r'{"value":"\u12'}}],
        "terminal_partial_pair": [{**done, "item": {**call, "arguments": r'{"v":"\uD800\uD'}}],
        "terminal_broken_pair": [{**done, "item": {**call, "arguments": r'{"v":"\uD800\u3'}}],
        "terminal_reroute": [{**done, "item": {**call, "namespace": "other", "arguments": "{"}}],
        "terminal_conflict": [{**done, "item": {**call, "arguments": '{"value":"old"}'}}],
        "terminal_added_input": [
            {**added, "item": {**call, "status": "completed", "arguments": '{"value":"old"}'}}
        ],
        "terminal_added_partial": [{**added, "item": {**added["item"], "arguments": "{"}}],
        "terminal_target": [{**done, "item": {**call, "namespace": "other"}}],
        "terminal_duplicate": [done, {**done, "item": {**call, "arguments": '{"value":"old"}'}}],
        "terminal_invalid_text": [{**done, "item": {**call, "arguments": r'{"value":"\ud800"}'}}],
        "terminal_item_id": [{**done, "item": {**call, "id": "other"}}],
        "terminal_new_item_id": [{**added, "item": {**added["item"], "id": "early"}}],
        "terminal_unplaced_target": [
            {**added, "output_index": -1, "item": {**added["item"], "namespace": "other"}}
        ],
        "terminal_missing_part": [
            {**position, "type": "response.content_part.done", "content_index": 0, "part": None}
        ],
        "terminal_search_to_function": [{**position, "type": "response.web_search_call.completed"}],
        "terminal_search_progress": [{**position, "type": "response.web_search_call.in_progress"}],
        "terminal_mcp_fragment": [{**delta, "type": "response.mcp_call_arguments.delta"}, done],
        "terminal_text_fragment": [
            {**delta, "type": "response.output_text.delta", "content_index": 0, "logprobs": []},
            done,
        ],
        "terminal_bad_caller": [{**added, "item": {**added["item"], "caller": "program"}}],
        "terminal_late_target": [
            done,
            {**added, "item": {**added["item"], "name": "other"}},
        ],
        "complete": [added, delta, done],
        "incomplete": [{**done, "item": {**call, "status": "incomplete"}}],
        "failed_call": [{**done, "item": {**call, "status": "failed"}}],
        "changed_response": [{**created, "response": {**terminal, "id": "other"}}, done],
        "changed_item_response": [{**done, "response_id": "other"}],
        "gap": [{**done, "output_index": 1}],
        "duplicate": [done, {**done, "item": {**call, "call_id": "other"}}],
        "duplicate_id": [done, {**done, "output_index": 1, "item": {**call, "call_id": "other"}}],
        "unfinished": [done, {**added, "output_index": 1}],
        "orphan_delta": [{**delta, "output_index": 1}, done],
        "late_delta": [done, delta],
        "changed_id": [{**delta, "item_id": "fc_2"}, done],
        "changed_call": [{**added, "item": {**call, "call_id": "other"}}, done],
        "lost_namespace": [{**added, "item": {**added["item"], "namespace": "other"}}, done],
        "lost_caller": [
            {
                **added,
                "item": {**added["item"], "caller": {"type": "program", "caller_id": "other"}},
            },
            done,
        ],
        "custom_input": [
            {**position, "type": "response.custom_tool_call_input.done", "input": "{}"},
            done,
        ],
        "mcp_input": [
            {**position, "type": "response.mcp_call_arguments.done", "arguments": "{}"},
            done,
        ],
        "message_delta": [
            {**delta, "type": "response.output_text.delta", "content_index": 0, "logprobs": []},
            done,
        ],
        "function_input": [
            {**position, "type": "response.function_call_arguments.done", "arguments": "{}"},
            done,
        ],
        "function_spacing": [
            {**position, "type": "response.function_call_arguments.done", "arguments": "{ }"},
            done,
        ],
        "changed_input": [
            {
                **position,
                "type": "response.function_call_arguments.done",
                "arguments": '{"different":true}',
            },
            done,
        ],
    }
    if case in ("terminal_snapshot_input", "terminal_snapshot_match"):
        item = {**call, "status": "completed"}
        if case == "terminal_snapshot_input":
            item["arguments"] = '{"different":true}'
        variants[case] = [
            {"type": "response.in_progress", "response": {**terminal, "output": [item]}},
            done,
        ]
    snapshot = {
        "type": "response.in_progress",
        "response": {**terminal, "output": [{**call, "status": "completed"}]},
    }
    incomplete = {**call, "arguments": "{", "status": "incomplete"}
    variants["terminal_added_incomplete"] = [{**added, "item": incomplete}, done]
    variants["terminal_snapshot_incomplete"] = [
        {**snapshot, "response": {**terminal, "status": "in_progress", "output": [incomplete]}}
    ]
    tools_item = {"type": "additional_tools", "id": "extra", "role": "assistant", "tools": []}
    variants["terminal_tools_snapshot"] = [
        {**snapshot, "response": {**terminal, "status": "in_progress", "output": [tools_item]}}
    ]
    variants["snapshot_fallback"] = [done, snapshot]
    if case.endswith(("snapshot_gap", "snapshot_complete")):
        message = assistant_message("done", item_id="msg_2").model_dump(mode="json")
        pending = {**message, "status": "in_progress", "content": []}
        progress = {**snapshot, "response": {**terminal, "output": [call, pending]}}
        variants[case] = [progress, done]
        if case == "snapshot_complete":
            variants[case].append({**done, "output_index": 1, "item": message})
    variants["snapshot_repair"] = [{**done, "item": {**call, "arguments": "{"}}, snapshot]
    truncated = {**call, "status": "completed", "arguments": '{"old":'}
    variants["added_repair"] = [{**added, "item": truncated}, done]
    variants["early_snapshot_repair"] = [
        {**snapshot, "response": {**terminal, "output": [truncated]}},
        done,
    ]
    variants["partial_input"] = [{**variants["function_input"][0], "arguments": "{"}, done]
    variants["trailing_input"] = [{**variants["function_input"][0], "arguments": "{}{}"}, done]
    completed_input = variants["function_input"][0]
    anonymous = {key: value for key, value in call.items() if key != "id"}
    anonymous_done = {**done, "item": anonymous}
    variants["fallback_provisional_id"] = [added, anonymous_done]
    variants["fallback_completed_id"] = [completed_input, anonymous_done]
    variants["terminal_input_target"] = [{**completed_input, "namespace": "other"}]
    variants["terminal_late_caller"] = [
        done,
        {**completed_input, "caller": {"type": "program", "caller_id": "other"}},
    ]
    variants["terminal_delta_target"] = [{**delta, "call_id": "other"}, done]
    if case in ("terminal_omitted_id", "terminal_placeholder_id", "terminal_anonymous"):
        if case == "terminal_placeholder_id":
            anonymous["id"] = FAKE_RESPONSES_ID
        terminal["output"] = [anonymous]
        variants[case] = [anonymous_done if case == "terminal_anonymous" else done]
    if case in ("terminal_command_replaced", "terminal_late_command"):
        command = {
            "type": "response.shell_call_command.added",
            "output_index": 0,
            "command_index": 0,
            "command": "check",
        }
        variants[case] = [done, command] if case == "terminal_late_command" else [command]
    variants["matching_input_target"] = [
        {
            **completed_input,
            "name": "act",
            "call_id": "child",
            "keys": ["namespace"],
            "metadata": {"namespace": "other"},
        },
        done,
    ]
    variants["missing_item"] = variants["changed_input"][:1]
    variants["late_input"] = list(reversed(variants["changed_input"]))
    variants["terminal_orphan_input"] = [
        done,
        {**variants["function_input"][0], "output_index": 1, "item_id": "fc_2"},
    ]
    variants["terminal_changed_kind"] = [
        {
            **done,
            "item": assistant_message("Checking", item_id="fc_1").model_dump(
                mode="json", exclude_none=True
            ),
        }
    ]
    if case == "terminal_untyped_part":
        message = assistant_message("Ready", item_id="m1").model_dump(
            mode="json", exclude_none=True
        )
        variants[case] = [
            {
                "type": "response.content_part.done",
                "item_id": "m1",
                "output_index": 1,
                "content_index": 0,
                "part": {**message["content"][0], "type": "unknown"},
            }
        ]
        terminal["output"].append(message)
    if case.startswith("terminal_summary_"):
        first_part = {"type": "summary_text", "text": "Checking times"}
        next_part = {"type": "summary_text", "text": "Comparing routes"}
        reasoning = {
            "type": "reasoning",
            "id": "r1",
            "status": "completed",
            "summary": [first_part, next_part],
        }
        terminal["output"] = [reasoning, call]
        slot = {"item_id": "r1", "output_index": 0, "summary_index": 1}
        if case == "terminal_summary_text":
            variants[case] = [
                {**slot, "type": "response.reasoning_summary_text.done", "text": first_part["text"]}
            ]
        elif case in (
            "terminal_summary_part",
            "terminal_summary_interrupted",
            "terminal_summary_done",
        ):
            event = {**slot, "type": "response.reasoning_summary_part.done", "part": next_part}
            if case == "terminal_summary_part":
                reasoning["summary"] = [first_part]
            elif case == "terminal_summary_interrupted":
                event["status"] = "incomplete"
            variants[case] = [event]
        elif case == "terminal_summary_snapshot":
            earlier = {**reasoning, "summary": [first_part]}
            variants[case] = [{**snapshot, "response": {**terminal, "output": [earlier]}}]
        else:
            announced = {
                **reasoning,
                "content": [{"type": "reasoning_text", "text": "private"}],
                "encrypted_content": "opaque",
            }
            variants[case] = [{**done, "item": announced}]
            if case == "terminal_summary_item":
                reasoning["summary"] = [next_part, first_part]
    if case == "terminal_reused_id":
        variants[case] = [done]
        first = {**call}
        first.pop("id")
        terminal["output"] = [first, {**call, "call_id": "other"}]
    if case.startswith("terminal_hosted"):
        hosted: dict[str, Any] = {
            "type": "mcp_call",
            "id": "remote",
            "name": "read",
            "server_label": "board",
            "arguments": "{}",
            "status": "completed",
        }
        if case.startswith("terminal_hosted_error"):
            hosted.pop("status")
            # The minimum client represents an MCP error as text.
            hosted["error"] = (
                "HTTP 503"
                if str in get_args(McpCall.model_fields["error"].annotation)
                else {"type": "http_error", "code": 503, "message": "offline"}
            )
        event = added if case.endswith("_added") else done
        variants[case] = [done, {**event, "output_index": 1, "item": hosted}]
        if case.endswith("_snapshot"):
            if case != "terminal_hosted_error_snapshot":
                hosted = {
                    "type": "mcp_list_tools",
                    "id": "remote",
                    "server_label": "board",
                    "tools": [],
                    "error": "offline",
                }
            variants[case] = [
                {"type": "response.in_progress", "response": {**terminal, "output": [call, hosted]}}
            ]
        if case == "terminal_hosted_progress":
            # The provider can replace the provisional ID, but not the tool family.
            variants[case] = [
                done,
                {"type": "response.mcp_call.in_progress", "output_index": 1, "item_id": "early"},
            ]
        if case.endswith(("_completed", "_failed", "_moved")):
            variants[case] = [
                done,
                {
                    "type": "response.mcp_call.failed"
                    if case.endswith("_failed")
                    else "response.mcp_call.completed",
                    "output_index": 1,
                    "item_id": "earlier" if case == "terminal_hosted_moved" else "remote",
                },
            ]
        if case != "terminal_hosted_removed":
            final = hosted.copy()
            if case == "terminal_hosted_input":
                final["arguments"] = '{"trip":"another"}'
            if case == "terminal_hosted_target":
                final["server_label"] = "other"
            if case == "terminal_hosted_error_status":
                final["status"] = "failed"
            if case in (
                "terminal_hosted_error_snapshot",
                "terminal_hosted_listing_snapshot",
                "terminal_hosted_error_added",
            ):
                final.pop("error")
            terminal["output"].append(final)
            if case in ("terminal_hosted_formatting", "terminal_hosted_fallback"):
                hosted["arguments"] = r'{"key":"\u0076"}'
                final["arguments"] = '{"key":"v"}'
                variants[case].insert(
                    1,
                    {
                        "type": "response.mcp_call_arguments.done",
                        "output_index": 1,
                        "item_id": "remote",
                        "arguments": '{"key": "v"}',
                    },
                )
                if case == "terminal_hosted_fallback":
                    terminal["output"] = []
                    variants[case].insert(1, {**added, "output_index": 1, "item": hosted})
                    variants[case][-1] = {**done, "output_index": 1, "item": final}
    if case == "terminal_shell_to_function":
        shell_result = {
            "type": "shell_call_output",
            "id": "result",
            "call_id": "remote",
            "status": "in_progress",
            "output": [],
        }
        variants[case] = [{**added, "item": shell_result}]
    if case in ("terminal_result_switched", "terminal_result_matched"):
        search = {
            "type": "tool_search_output",
            "id": "result",
            "call_id": "remote",
            "execution": "server",
            "status": "in_progress",
            "tools": [],
        }
        variants[case] = [
            {"type": "response.in_progress", "response": {**terminal, "output": [call, search]}}
        ]
        call_id = "other" if case == "terminal_result_switched" else "remote"
        terminal["output"].append({**search, "status": "completed", "call_id": call_id})
    if case in ("terminal_shell_metadata", "terminal_shell_result") or case.startswith(
        "terminal_result_delta"
    ):
        chunk = {"stdout": "ok", "stderr": "", "outcome": {"type": "exit", "exit_code": 0}}
        result_item = {
            "type": "shell_call_output",
            "id": "result",
            "call_id": "shell",
            "status": "completed",
            "output": [chunk],
        }
        variants[case] = [done, {**done, "output_index": 1, "item": result_item}]
        if case.startswith("terminal_result_delta"):
            variants[case].insert(
                1,
                {
                    "type": "response.shell_call_output_content.delta",
                    "output_index": 1,
                    "item_id": "result",
                    "command_index": 1 if case.endswith("_extra") else 0,
                    "delta": {"stdout": "o"},
                },
            )
        stdout = "other" if case == "terminal_shell_result" else "ok"
        terminal["output"].append(
            {**result_item, "output": [{**chunk, "created_by": "host", "stdout": stdout}]}
        )
    if case.startswith("terminal_") and case not in variants:
        case = case.removeprefix("terminal_")
    shell = case.startswith("shell_")
    if shell:
        variants[case] = [
            done,
            {
                "type": "response.shell_call_command.done",
                "output_index": 1,
                **({"container_id": "remote"} if case == "shell_container" else {}),
                "command_index": 1 if case.endswith("_extra") else 0,
                "command": "other" if case == "shell_mismatch" else "check",
            },
            {
                **done,
                "output_index": 1,
                "item": {
                    "type": "shell_call",
                    "id": "sh_1",
                    "call_id": "shell",
                    "status": "completed",
                    "action": {"commands": ["check"]},
                },
            },
        ]
        command = variants[case][1]
        if case.startswith("shell_added"):
            command["type"] = "response.shell_call_command.added"
        elif case.startswith("shell_delta"):
            command["type"] = "response.shell_call_command.delta"
            command.pop("command")
            command["delta"] = "ch"
        if terminal["output"]:
            terminal["output"].append(variants[case][-1]["item"])
    events = [*variants[case], {"type": "response.completed", "response": terminal}]
    frames = [json.dumps({**part, "sequence_number": i}) for i, part in enumerate(events)]

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            text="".join(f"data: {frame}\n\n" for frame in frames) + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    class SocketModel(OpenAIResponsesWSModel):
        async def _open_websocket_connection(self, *args: Any, **kwargs: Any) -> DummyWSConnection:
            return DummyWSConnection(frames.copy())

    app = Assistant(tmp_path / "state")
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        adapter = (
            SocketModel("test", cast(Any, DummyWSClient()))
            if websocket
            else OpenAIResponsesModel("test", client)
        )
        child = Agent(
            name="Worker", model=adapter, tools=[act], tool_use_behavior="stop_on_first_tool"
        )
        if shell:
            child.tools.append(ShellTool(executor=execute))
        # A direct WebSocket request still assembles events inside the adapter.
        tool = child.as_tool(
            "work",
            "Work",
            on_stream=None if websocket else lambda _: None,
            failure_error_function=None,
        )
        parent = Agent(
            name="Parent",
            tools=[tool],
            model=ScriptedModel(
                [
                    [function_call("work", {"input": "go"}, call_id="parent")],
                    [assistant_message("done")],
                ]
            ),
        )
        try:
            with nullcontext() if accepted else pytest.raises(TurnRejected):
                result = await app.run(parent, "go", scope=OWNER, channel="chat", request_id="one")
                assert result.output == "done"
        finally:
            if isinstance(adapter, SocketModel):
                await adapter.close()
    expected = ["called", "check"] if shell else ["called"]
    assert sorted(effects) == (expected if accepted else [])
    assert len(await app.history(OWNER, "chat")) == (2 if accepted else 0)


@pytest.mark.parametrize("source", ["arguments", "item"])
@pytest.mark.parametrize(
    ("steps", "accepted"),
    [
        (r'{"\u0061":1.0,"b":2}', True),
        ('{"b":2,"a":1.0}', False),
        ('{"a":3,"a":1.0,"b":2}', False),
        ('{"a":1.0000000000000001,"b":2}', False),
    ],
)
async def test_completed_arguments_keep_dictionary_order(
    tmp_path: Path, source: str, steps: str, accepted: bool
) -> None:
    steps_seen: list[str] = []

    @function_tool(strict_mode=False)
    def record(steps: dict[str, float]) -> str:
        steps_seen.extend(steps)
        return "ok"

    arguments = '{"steps": {"a": 1.0, "b": 2}}'
    done: ResponseFunctionCallArgumentsDoneEvent | ResponseOutputItemDoneEvent
    if source == "arguments":
        done = ResponseFunctionCallArgumentsDoneEvent.model_validate(
            {
                "type": "response.function_call_arguments.done",
                "item_id": "work",
                "name": "record",
                "arguments": arguments,
                "sequence_number": 0,
                "output_index": 0,
            }
        )
    else:
        done = ResponseOutputItemDoneEvent(
            type="response.output_item.done",
            sequence_number=0,
            output_index=0,
            item=function_call("record", arguments, call_id="work"),
        )
    terminal = ResponseCompletedEvent(
        type="response.completed",
        sequence_number=1,
        response=get_response_obj(
            [function_call("record", '{"steps":' + steps + "}", call_id="work")]
        ),
    )
    child = Agent(
        name="Child",
        tools=[record],
        model=ScriptedModel([ModelStep.stream([done, terminal])]),
        tool_use_behavior="stop_on_first_tool",
    )
    tool = child.as_tool("ask", "Ask", on_stream=lambda _: None, failure_error_function=None)
    model = ScriptedModel(
        [[function_call("ask", {"input": "go"}, call_id="a")], [assistant_message("done")]]
    )
    app = Assistant(tmp_path / "state")
    with nullcontext() if accepted else pytest.raises(TurnRejected):
        await app.run(
            Agent(name="Parent", model=model, tools=[tool]),
            "go",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert steps_seen == (["a", "b"] if accepted else [])
    assert len(await app.history(OWNER, "chat")) == (2 if accepted else 0)


@pytest.mark.parametrize("case", ["drop", "replace", "commentary", "text", "retain"])
async def test_terminal_response_preserves_completed_messages(tmp_path: Path, case: str) -> None:
    answer = assistant_message("Ready", item_id="m1")
    message = answer.model_copy(
        update={"content": [ResponseOutputRefusal(type="refusal", refusal="Cannot help.")]}
    )
    if case == "commentary":
        message = answer.model_copy(update={"phase": "commentary"})
    elif case == "text":
        message = assistant_message("Different answer", item_id="m1")
    elif case == "drop":
        message = message.model_copy(update={"id": "m2"})
    done = ResponseOutputItemDoneEvent(
        type="response.output_item.done",
        sequence_number=0,
        output_index=int(case == "drop"),
        item=message,
    )
    terminal = ResponseCompletedEvent(
        type="response.completed",
        sequence_number=1,
        response=get_response_obj([message if case == "retain" else answer]),
    )
    child = Agent(name="Child", model=ScriptedModel([ModelStep.stream([done, terminal])]))
    tool = child.as_tool("ask", "Ask", on_stream=lambda _: None, failure_error_function=None)
    model = ScriptedModel(
        [[function_call("ask", {"input": "go"}, call_id="a")], [assistant_message("done")]]
    )
    app = Assistant(tmp_path / "state")
    with pytest.raises(ModelRefusalError if case == "retain" else TurnRejected):
        await app.run(
            Agent(name="Parent", model=model, tools=[tool]),
            "go",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert not await app.history(OWNER, "chat")


@pytest.mark.parametrize("stage", ["reordered", "fallback", "cleanup", "spacing"])
async def test_stream_keeps_the_call_as_yielded(tmp_path: Path, stage: str) -> None:
    effects: list[list[str]] = []

    @function_tool(strict_mode=False)
    def record(steps: dict[str, int]) -> str:
        effects.append(list(steps))
        return "ok"

    async def events(_: object) -> AsyncIterator[Any]:
        # A wrapper reuses a call across events and clears it during cleanup.
        call = function_call("record", {"steps": {"first": 1, "last": 2}}, call_id="record")
        assert call.type == "function_call"
        yield ResponseOutputItemDoneEvent(
            type="response.output_item.done", output_index=0, item=call, sequence_number=0
        )
        if stage in ("reordered", "fallback"):
            call.arguments = '{"steps":{"last":2,"first":1}}'
        elif stage == "spacing":
            call.arguments = '{"steps": {"first": 1, "last": 2}}'
        yield ResponseCompletedEvent(
            type="response.completed",
            response=get_response_obj([] if stage == "fallback" else [call]),
            sequence_number=1,
        )
        if stage == "cleanup":
            call.arguments = '{"steps":{}}'

    child = Agent(
        name="Child",
        model=ScriptedModel([ModelStep.stream(events)]),
        tools=[record],
        tool_use_behavior="stop_on_first_tool",
    )
    tool = child.as_tool("lookup", "Look up", on_stream=lambda _: None, failure_error_function=None)
    with pytest.raises(TurnRejected) if stage == "reordered" else nullcontext():
        await _parent_usage(tmp_path, tool)
    assert effects == ([] if stage == "reordered" else [["first", "last"]])


async def test_stream_display_edits_stay_out_of_tool_calls_and_model_input(tmp_path: Path) -> None:
    displayed = asyncio.Event()
    effects: list[int] = []
    child_inputs: list[Any] = []

    @function_tool
    def record(value: int) -> str:
        effects.append(value)
        return "ok"

    async def events(_: object) -> AsyncIterator[Any]:
        call = function_call("record", {"value": 1}, call_id="child")
        result = ResponseFunctionShellToolCallOutput.model_validate(
            {
                "type": "shell_call_output",
                "id": "result",
                "call_id": "shell",
                "status": "completed",
                "output": [
                    {"stdout": "ok", "stderr": "", "outcome": {"type": "exit", "exit_code": 0}}
                ],
            }
        )
        yield ResponseCompletedEvent(
            type="response.completed", sequence_number=0, response=get_response_obj([call, result])
        )
        await asyncio.wait_for(displayed.wait(), timeout=5)

    def redact(payload: Any) -> None:
        payload["tool_call"].arguments = '{"input":"redacted"}'
        event = payload["event"]
        if event.type == "raw_response_event" and isinstance(event.data, ResponseCompletedEvent):
            item = event.data.response.output[0]
            assert item.type == "function_call"
            item.arguments = '{"value":2}'
            displayed.set()
        elif event.type == "run_item_stream_event" and event.name == "tool_called":
            event.item.raw_item.arguments = '{"value":3}'
        elif event.type == "run_item_stream_event" and event.name == "tool_output":
            if event.item.raw_item["type"] == "shell_call_output":
                event.item.output[0]["stdout"] = "redacted"

    async def extract(result: Any) -> str:
        child_inputs.extend(result.to_input_list())
        return str(result.final_output)

    child = Agent(
        name="Child",
        model=ScriptedModel([ModelStep.stream(events)]),
        tools=[record],
        tool_use_behavior="stop_on_first_tool",
    )
    tool = child.as_tool(
        "ask", "Ask", on_stream=redact, custom_output_extractor=extract, failure_error_function=None
    )
    model = ScriptedModel(
        [[function_call("ask", {"input": "go"}, call_id="a")], [assistant_message("done")]]
    )
    await Assistant(tmp_path / "state").run(
        Agent(name="Parent", model=model, tools=[tool]),
        "go",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    assert effects == [1]
    call = next(item for item in child_inputs if item.get("type") == "function_call")
    assert json.loads(call["arguments"]) == {"value": 1}
    result = next(item for item in child_inputs if item.get("type") == "shell_call_output")
    assert result["output"][0]["stdout"] == "ok"
    assert model.last_call and "redacted" not in str(model.last_call.input)


@pytest.mark.parametrize("changed", [False, True])
async def test_terminal_response_must_match_batched_computer_actions(
    tmp_path: Path, changed: bool
) -> None:
    def batch(text: str) -> ResponseComputerToolCall:
        return ResponseComputerToolCall.model_validate(
            {
                "id": "cu1",
                "call_id": "batch",
                "type": "computer_call",
                "status": "completed",
                "pending_safety_checks": [],
                "actions": [{"type": "type", "text": text}],
            }
        )

    done = ResponseOutputItemDoneEvent(
        type="response.output_item.done", sequence_number=0, output_index=0, item=batch("first")
    )
    terminal = ResponseCompletedEvent(
        type="response.completed",
        sequence_number=1,
        response=get_response_obj([batch("other" if changed else "first")]),
    )
    computer = LoggingAsyncComputer()
    child = Agent(
        name="Child",
        tools=[ComputerTool(computer=computer)],
        model=ScriptedModel([ModelStep.stream([done, terminal]), [assistant_message("ok")]]),
    )
    tool = child.as_tool("ask", "Ask", on_stream=lambda _: None, failure_error_function=None)
    model = ScriptedModel(
        [[function_call("ask", {"input": "go"}, call_id="a")], [assistant_message("done")]]
    )
    app = Assistant(tmp_path / "state")
    with pytest.raises(TurnRejected) if changed else nullcontext():
        await app.run(
            Agent(name="Parent", model=model, tools=[tool]),
            "go",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert computer.calls == ([] if changed else [("type", ("first",)), ("screenshot", ())])


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("nested", [False, True])
async def test_chat_stream_keeps_late_reasoning_separate(
    tmp_path: Path, wrapped: bool, nested: bool
) -> None:
    requests: list[dict[str, Any]] = []
    deltas: list[tuple[int, str]] = []

    @function_tool
    def lookup() -> str:
        return "available"

    def respond(request: httpx2.Request) -> httpx2.Response:
        # Exercise the Chat adapter's conversion from provider deltas to output items.
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            call = {
                "index": 0,
                "id": "lookup",
                "type": "function",
                "function": {"name": "lookup", "arguments": "{}"},
            }
            body = _sse_body({"tool_calls": [call]}, None) + _sse_body(
                {"reasoning_content": "check"}, "tool_calls"
            )
        else:
            body = (
                _sse_body({"content": "In "}, None)
                + _sse_body({"reasoning_content": "answer"}, None)
                + _sse_body({"content": "stock"}, "stop")
            )
        return httpx2.Response(
            200, content=body + b"data: [DONE]\n\n", headers={"content-type": "text/event-stream"}
        )

    def observe(event: Any) -> None:
        if event.type == "raw_response_event" and event.data.type.endswith(".delta"):
            deltas.append((event.data.output_index, event.data.delta))

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        adapter = _CopyingChat if wrapped else OpenAIChatCompletionsModel
        chat = adapter("test", client, should_replay_reasoning_content=lambda _: True)
        child = Agent(name="Child", model=chat, tools=[lookup])
        if nested:
            tool = child.as_tool(
                "ask",
                "Ask",
                on_stream=lambda payload: observe(payload["event"]),
                failure_error_function=None,
            )
            model = ScriptedModel(
                [[function_call("ask", {"input": "go"}, call_id="a")], [assistant_message("ok")]]
            )
            await Assistant(tmp_path / "state").run(
                Agent(name="Parent", model=model, tools=[tool]),
                "go",
                scope=OWNER,
                channel="chat",
                request_id="one",
            )
            assert model.last_call and model.last_call.input[-1]["output"] == "In stock"
        else:
            result = Runner.run_streamed(child, "go", run_config=RunConfig(tracing_disabled=True))
            async for event in result.stream_events():
                observe(event)
            assert result.final_output == "In stock"
    assert deltas == [(0, "{}"), (1, "check"), (0, "In "), (1, "answer"), (0, "stock")]
    assert requests[1]["messages"][-2]["reasoning_content"] == "check"
    assert requests[1]["messages"][-1]["content"] == "available"


async def test_child_stream_uses_output_positions_when_terminal_output_is_empty(
    tmp_path: Path,
) -> None:
    events = [
        ResponseOutputItemDoneEvent(
            type="response.output_item.done",
            sequence_number=seq,
            output_index=1 - seq,
            item=assistant_message(text, item_id=f"message-{seq}"),
        )
        for seq, text in enumerate(("last", "first"))
    ]
    terminal = ResponseCompletedEvent(
        type="response.completed", sequence_number=2, response=get_response_obj([])
    )
    child = Agent(name="Child", model=ScriptedModel([ModelStep.stream([*events, terminal])]))
    answers: list[str] = []

    async def extract(result: Any) -> str:
        assert isinstance(result.final_output, str)
        answers.append(result.final_output)
        return result.final_output

    tool = child.as_tool("ask", "Ask", on_stream=lambda _: None, custom_output_extractor=extract)
    model = ScriptedModel(
        [[function_call("ask", {"input": "go"}, call_id="a")], [assistant_message("ok")]]
    )
    await Assistant(tmp_path / "state").run(
        Agent(name="Parent", model=model, tools=[tool]),
        "go",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    assert answers == ["last"]
