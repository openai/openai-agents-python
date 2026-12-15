"""Exercise provider normalization without sending data to a real service."""

from __future__ import annotations

import asyncio
import json
import traceback
from collections.abc import AsyncIterator
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import httpx2
import pytest
from openai import AsyncAzureOpenAI, AsyncOpenAI
from openai.types.responses import ResponseFileSearchToolCall
from openai.types.responses.response import IncompleteDetails
from openai.types.responses.response_error import ResponseError

from agents import (
    Agent,
    AgentHookContext,
    FileSearchTool,
    ModelProvider,
    ModelRefusalError,
    ModelRetryAdvice,
    ModelRetryAdviceRequest,
    ModelSettings,
    OpenAIChatCompletionsModel,
    OpenAIResponsesModel,
    RetryDecision,
    RetryPolicyContext,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    ToolSearchTool,
    TResponseInputItem,
    function_tool,
)
from agents.extensions.proactive import (
    Assistant,
    Changes,
    Check,
    CheckView,
    Decision,
    Delivery,
    DeliveryResult,
    Outcome,
    Scope,
    TurnRejected,
    decide,
)
from agents.models.default_models import get_default_model
from agents.testing import ScriptedModel, assistant_message, function_call
from tests.model_test_helpers import get_exact_output_stream_step, get_response_obj
from tests.models.test_any_llm_model import (
    _chat_completion,
    _chat_completion_with_tool_call,
    _response,
)

pytestmark = pytest.mark.allow_call_model_methods
OWNER = Scope(tenant="example", user="sam", case="support")


def _assert_redacted(error: Exception) -> None:
    assert isinstance(error, TurnRejected)
    assert "argument-marker" not in str(error)
    assert error.__cause__ is None and error.__context__ is None
    assert error.run_data is None
    for frame, _ in traceback.walk_tb(error.__traceback__):
        if frame.f_globals.get("__name__", "").startswith("agents."):
            assert "profile-marker" not in repr(frame.f_locals)
            assert "argument-marker" not in repr(frame.f_locals)
            assert "input-marker" not in repr(frame.f_locals)


@pytest.mark.parametrize("reason", ["length", None, "content_filter:SAFETY"])
async def test_truncated_function_call_cannot_execute_a_host_tool(
    tmp_path: Path, reason: str | None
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
        agent = Agent[Any](
            name="Support", model=OpenAIChatCompletionsModel("test", client), tools=[get_weather]
        )
        with pytest.raises(TurnRejected):
            await assistant.run(agent, "weather", scope=OWNER, channel="chat", request_id="one")
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("reason", ["length", "custom", "details", "error", "commentary"])
async def test_parseable_but_truncated_decision_never_reaches_delivery(
    tmp_path: Path, reason: str
) -> None:
    text = '{"action":"notify","message":"partial"}'
    chat = _chat_completion(text).model_dump(mode="json")
    chat["choices"][0]["finish_reason"] = "length"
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
        if reason in ("length", "custom"):
            return httpx2.Response(200, json=chat)
        return httpx2.Response(200, json=response.model_dump(mode="json", exclude_none=True))

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        if reason in ("length", "custom"):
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
async def test_stream_rejection_survives_failing_close(
    tmp_path: Path, adapter: type[OpenAIResponsesModel] | type[OpenAIChatCompletionsModel]
) -> None:
    closes: list[str] = []

    class BrokenStream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield (
                b'data: {"type":"error","sequence_number":1,"code":"server_error",'
                b'"param":null,"message":"argument-marker"}\n\n'
            )

        async def aclose(self) -> None:
            closes.append("closed")
            raise httpx2.CloseError("close failed")

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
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
    assert closes == ["closed"]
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
        "invalid_usage",
        "nested_usage",
        "nested_usage_without_count",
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
        elif source in ("nested_usage", "nested_usage_without_count"):
            if source == "nested_usage_without_count":
                del body["usage"]["input_tokens_details"]["cache_write_tokens"]
            body["usage"]["input_tokens_details"]["cache_write_tokens_details"] = {
                "ttl_12h_tokens": "argument-marker",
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
        (False, "extra_content", ["argument-marker"], None),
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
            elif field == "extra_content":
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
                "test", client, buffer_streamed_tool_calls=field.startswith("missing_")
            ),
            tools=[get_weather],
            model_settings={
                "retry": {"max_retries": 1 if retry is not None else 0, "policy": policy}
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
            with pytest.raises(TurnRejected) as caught:
                await turn
            _assert_redacted(caught.value)
            assert not await assistant.history(OWNER, "chat")
    assert not effects
    assert not any("argument-marker" in str(w.message) for w in recwarn)
    if retry is not None:
        (error,) = seen
        _assert_redacted(error)


async def test_chat_response_validation_is_local_to_the_assistant_run(tmp_path: Path) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def respond(request: httpx2.Request) -> httpx2.Response:
        if not entered.is_set():
            entered.set()
            await release.wait()
        body = _chat_completion("partial").model_dump(mode="json")
        body["choices"][0]["finish_reason"] = None
        return httpx2.Response(200, json=body)

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent = Agent[Any](name="Support", model=OpenAIChatCompletionsModel("test", client))
        checked = asyncio.create_task(
            Assistant(tmp_path / "state").run(
                agent, "hi", scope=OWNER, channel="chat", request_id="one"
            )
        )
        config = RunConfig(tracing_disabled=True)
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            assert (await Runner.run(agent, "hi", run_config=config)).final_output == "partial"
        finally:
            release.set()
            with pytest.raises(TurnRejected):
                await checked
        assert (await Runner.run(agent, "hi", run_config=config)).final_output == "partial"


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


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("adapter", "retry"),
    [
        (OpenAIResponsesModel, False),
        (OpenAIChatCompletionsModel, False),
        (OpenAIResponsesModel, True),
    ],
)
async def test_rejected_child_keeps_only_numeric_usage(
    tmp_path: Path,
    stream: bool,
    adapter: type[OpenAIResponsesModel] | type[OpenAIChatCompletionsModel],
    retry: bool,
) -> None:
    reports: list[tuple[int, int, list[int]]] = []
    rejected: list[Exception] = []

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

    def respond(request: httpx2.Request) -> httpx2.Response:
        if rejected:
            body = get_response_obj([assistant_message("success")]).model_dump(mode="json")
            body["status"] = "completed"
            body["usage"].update(input_tokens=5, output_tokens=3, total_tokens=8)
            return _as_stream(body) if stream else httpx2.Response(200, json=body)
        if adapter is OpenAIResponsesModel:
            body = get_response_obj([]).model_dump(mode="json")
            body["status"] = "incomplete"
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
            body["choices"][0]["finish_reason"] = "length"
            body["choices"][0]["message"]["content"] = None
            details = body["usage"]["prompt_tokens_details"]
        details.update(cached_tokens=2, extra="argument-marker")
        return _as_stream(body) if stream else httpx2.Response(200, json=body)

    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        child = Agent[Any](
            name="Child",
            model=adapter("test", client),
            model_settings={"retry": {"max_retries": 1, "policy": policy}},
        ).as_tool("lookup", "Look up", on_stream=(lambda event: None) if stream else None)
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
        )
        assert receipt.output == "done"
    assert reports == ([(4, 20, [12, 8])] if retry else [(3, 12, [12])])
    (error,) = rejected
    _assert_redacted(error)
    assert "argument-marker" not in repr(vars(error))


@pytest.mark.parametrize("status", ["incomplete", "completed"])
async def test_partial_streamed_call_keeps_terminal_usage_without_dispatch(
    tmp_path: Path, status: str
) -> None:
    reports: list[tuple[int, int]] = []
    rejected: list[Exception] = []

    def report(context: RunContextWrapper[Any], error: Exception) -> str:
        rejected.append(error)
        return "unavailable"

    class Hooks(RunHooks[Any]):
        async def on_agent_end(
            self, context: AgentHookContext[Any], agent: Agent[Any], output: Any
        ) -> None:
            reports.append((context.usage.requests, context.usage.total_tokens))

    @function_tool
    def act() -> str:
        pytest.fail("An incomplete tool call must never run")

    def respond(request: httpx2.Request) -> httpx2.Response:
        body = get_response_obj([]).model_dump(mode="json")
        body["status"] = status
        body["usage"].update(input_tokens=7, output_tokens=5, total_tokens=12)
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
        child = Agent[Any](
            name="Child", model=OpenAIResponsesModel("test", client), tools=[act]
        ).as_tool("lookup", "Look up", on_stream=lambda event: None, failure_error_function=report)
        parent = ScriptedModel(
            [
                [function_call("lookup", {"input": "hi"}, call_id="child")],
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
        )
        assert receipt.output == "done"
    assert reports == [(3, 12)]
    (error,) = rejected
    _assert_redacted(error)


@pytest.mark.parametrize("status", ["failed", "incomplete", "error"])
async def test_stream_retry_without_reported_usage(tmp_path: Path, status: str) -> None:
    requests: list[httpx2.Request] = []
    reports: list[tuple[int, list[int]]] = []

    class Hooks(RunHooks[Any]):
        async def on_agent_end(
            self, context: AgentHookContext[Any], agent: Agent[Any], output: Any
        ) -> None:
            usage = context.usage
            reports.append((usage.requests, [u.total_tokens for u in usage.request_usage_entries]))

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if len(requests) == 1:
            raise httpx2.ConnectError("offline", request=request)
        if status == "error":
            return httpx2.Response(
                200,
                text='data: {"type":"error","sequence_number":1,"code":"server_error",'
                '"param":null,"message":"unavailable"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        body = get_response_obj([]).model_dump(mode="json")
        body.update(status=status, usage=None)
        return _as_stream(body)

    async with AsyncOpenAI(
        api_key="test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        child = Agent[Any](
            name="Child",
            model=OpenAIResponsesModel("test", client),
            model_settings={
                "retry": {"max_retries": 1, "policy": lambda ctx: RetryDecision(True, delay=0)}
            },
        ).as_tool("lookup", "Look up", on_stream=lambda event: None)
        parent = ScriptedModel(
            [
                [function_call("lookup", {"input": "hi"}, call_id="child")],
                [assistant_message("done")],
            ]
        )
        await Assistant(tmp_path / "state").run(
            Agent(name="Parent", model=parent, tools=[child]),
            "hi",
            scope=OWNER,
            channel="chat",
            request_id="one",
            hooks=Hooks(),
        )
    assert len(requests) == 2
    assert reports == ([(2, [])] if status == "error" else [(4, [0, 0])])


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


@pytest.mark.parametrize("finish", ["length", "content_filter", "function_call", "tool_calls"])
async def test_partial_chat_answer_cannot_commit_a_proposal(
    tmp_path: Path, finish: str, monkeypatch: pytest.MonkeyPatch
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
        config = RunConfig(model=OpenAIChatCompletionsModel("test", client), tracing_disabled=True)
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
    assert await assistant.summarize(OWNER, model=ScriptedModel()) is None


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
        "response_details",
        "response_stream_details",
        "response_stream_complete",
        "response_stream_failed",
        "length",
        "content_filter",
        "tool_calls",
        "split_tool_calls",
        "split_buffered",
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
            return httpx2.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n",
            )
        call = {
            "index": 0,
            "id": "child",
            "type": "function",
            "function": {"name": "act", "arguments": "{}"},
        }
        choice = {
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [call]},
            "finish_reason": None if source.endswith("eof") else source,
        }
        chunk = {
            "id": "reply",
            "model": "test",
            "object": "chat.completion.chunk",
            "created": 1,
            "choices": [choice],
        }
        trailer = "" if source.endswith("eof") else "data: [DONE]\n\n"
        if source in ("split_tool_calls", "split_buffered"):
            choice["finish_reason"] = None
            delta = {}
            if source == "split_buffered":
                delta["tool_calls"] = [{"index": 0, "id": call.pop("id")}]
            finish = {"index": 0, "delta": delta, "finish_reason": "tool_calls"}
            end = {**chunk, "choices": [finish]}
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
        elif source.startswith("response_"):
            child_model = OpenAIResponsesModel("test", client)
        else:
            child_model = OpenAIChatCompletionsModel(
                "test", client, buffer_streamed_tool_calls=source == "split_buffered"
            )
        child = Agent[Any](name="Worker", tools=[act], model=child_model)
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
        "response_stream_complete",
    )
    assert effects == (["called"] if complete else [])
    if source.startswith("response_"):
        assert len(requests) == 1
    if source in ("litellm_eof", "any_llm"):
        assert not requests
