from __future__ import annotations

import json
import logging
import traceback
from collections.abc import AsyncIterator
from typing import Any, cast

import httpx2
import pytest
from openai import APIConnectionError, APIStatusError, AsyncOpenAI, omit
from openai._models import add_request_id
from openai.types.chat.chat_completion import ChatCompletion, Choice, ChoiceLogprobs
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk
from openai.types.chat.chat_completion_message import ChatCompletionMessage
from openai.types.chat.chat_completion_message_custom_tool_call import (
    ChatCompletionMessageCustomToolCall,
    Custom,
)
from openai.types.chat.chat_completion_message_tool_call import (  # type: ignore[attr-defined]
    ChatCompletionMessageFunctionToolCall,
    Function,
)
from openai.types.chat.chat_completion_token_logprob import (
    ChatCompletionTokenLogprob,
    TopLogprob,
)
from openai.types.completion_usage import (
    CompletionUsage,
    PromptTokensDetails,
)
from openai.types.responses import (
    Response,
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
)
from openai.types.shared import Reasoning

from agents import (
    Agent,
    HandoffInputData,
    HostedMCPTool,
    ModelResponse,
    ModelRetryAdviceRequest,
    ModelSettings,
    ModelTracing,
    OpenAIChatCompletionsModel,
    OpenAIConversationsSession,
    OpenAIProvider,
    ReasoningItem,
    RunConfig,
    RunErrorHandlerInput,
    Runner,
    RunState,
    TResponseInputItem,
    __version__,
    function_tool,
    generation_span,
    handoff,
    trace,
)
from agents.decorators import tool
from agents.exceptions import ModelBehaviorError, ModelRefusalError, UserError
from agents.models._retry_runtime import provider_managed_retries_disabled
from agents.models.chatcmpl_helpers import HEADERS_OVERRIDE, ChatCmplHelpers
from agents.models.fake_id import FAKE_RESPONSES_ID
from agents.tool import Tool
from agents.usage import Usage
from tests.testing_processor import fetch_ordered_spans


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("include_data", [False, True])
async def test_hosted_tool_error_omits_settings(
    stream: bool, include_data: bool, caplog: pytest.LogCaptureFixture
) -> None:
    # Exercise the real converter and fail if the adapter reaches the transport.
    def handler(request: httpx2.Request) -> httpx2.Response:
        pytest.fail("Unsupported tools must fail before sending a request.")

    hosted = HostedMCPTool(
        tool_config={
            "type": "mcp",
            "server_label": "dummy_label",
            "server_url": "https://dummy-server.invalid",
            "headers": {"X-Test": "dummy-header"},
            "authorization": "dummy-authorization",
        }
    )
    caplog.set_level(logging.DEBUG, logger="openai.agents")
    async with AsyncOpenAI(
        api_key="test-placeholder",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        agent = Agent(name="test", model=OpenAIChatCompletionsModel("fake", client), tools=[hosted])
        config = RunConfig(trace_include_sensitive_data=include_data)
        with pytest.raises(UserError) as caught:
            if stream:
                async for _ in Runner.run_streamed(agent, "hi", run_config=config).stream_events():
                    pass
            else:
                await Runner.run(agent, "hi", run_config=config)

    error = caught.value
    spans = fetch_ordered_spans()
    (agent_span,) = [span for span in spans if span.span_data.type == "agent"]
    assert agent_span.error is not None
    diagnostics = [
        repr(error),
        "".join(traceback.format_exception(error)),
        caplog.text,
        repr([span.export() for span in spans]),
    ]
    for marker in ("dummy_label", "dummy-server", "dummy-header", "dummy-authorization"):
        assert all(marker not in output for output in diagnostics)
    assert error.__cause__ is error.__context__ is None
    assert "HostedMCPTool" in str(error)
    assert "Responses API" in str(error)
    assert ("HostedMCPTool" in repr(agent_span.error)) == include_data


def _minimal_chat_completion(content: str = "ok") -> ChatCompletion:
    return ChatCompletion(
        id="resp-id",
        created=0,
        model="fake",
        object="chat.completion",
        choices=[
            Choice(
                index=0,
                finish_reason="stop",
                message=ChatCompletionMessage(role="assistant", content=content),
            )
        ],
    )


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("explicit_output", [False, True])
async def test_file_search_history_has_one_tool_reply(explicit_output: bool) -> None:
    history: list[TResponseInputItem] = [
        {"role": "user", "content": "What is the policy?"},
        {
            "type": "file_search_call",
            "id": "fs_1",
            "queries": ["policy"],
            "status": "completed",
            "results": [{"filename": "private.txt", "text": "private excerpt"}],
        },
        {
            "type": "message",
            "role": "assistant",
            "id": "msg_1",
            "status": "completed",
            "content": [{"type": "output_text", "text": "One week.", "annotations": []}],
        },
    ]
    if explicit_output:
        history.append({"type": "function_call_output", "call_id": "fs_1", "output": "Summary"})
    history.append({"role": "user", "content": "Does it apply to everyone?"})

    # Capture the serialized request to check what the receiving provider sees.
    requests: list[bytes] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request.content)
        return httpx2.Response(200, json=_minimal_chat_completion().model_dump())

    async with AsyncOpenAI(
        api_key="test-placeholder",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        agent = Agent(name="assistant", model=OpenAIChatCompletionsModel("fake", client))
        await Runner.run(agent, history)

    (body,) = requests
    messages = json.loads(body)["messages"]
    assert [msg["role"] for msg in messages] == ["user", "assistant", "tool", "user"]
    assert messages[1]["content"] == "One week."
    assert messages[1]["tool_calls"][0]["id"] == "fs_1"
    assert messages[2] == {
        "role": "tool",
        "tool_call_id": "fs_1",
        "content": "Summary" if explicit_output else "[tool output omitted]",
    }
    assert b"private" not in body


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    ("content", "reasoning"),
    [("Checking now", "Second"), (None, "Second"), (None, None)],
    ids=["text-first", "tool-only", "tool-only-without-reasoning"],
)
async def test_chained_runs_replay_reasoning_on_the_correct_assistant(
    content: str | None, reasoning: str | None
) -> None:
    requests: list[list[dict[str, Any]]] = []
    call = {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}

    # Mock the transport to exercise provider metadata capture and inspect the serialized replay.
    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content)["messages"])
        payload = _minimal_chat_completion().model_dump()
        payload["id"] = f"chatcmpl-{len(requests)}"
        choice = payload["choices"][0]
        if len(requests) == 1:
            choice["message"].update(content="Previous answer", reasoning_content="First")
        elif len(requests) == 2:
            choice["finish_reason"] = "tool_calls"
            choice["message"].update(content=content, tool_calls=[call])
            if reasoning is not None:
                choice["message"]["reasoning_content"] = reasoning
        return httpx2.Response(200, json=payload)

    @tool
    def lookup() -> str:
        return "42"

    async with AsyncOpenAI(
        api_key="test-placeholder",
        base_url="https://provider.example/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        model = OpenAIChatCompletionsModel("deepseek-v4-pro", client)
        first = await Runner.run(Agent(name="first", model=model), "Check the value")
        second = Agent(name="second", model=model, tools=[lookup])
        result = await Runner.run(second, first.to_input_list())
        saved = json.loads(json.dumps(result.to_input_list()))
        await Runner.run(second, [*saved, {"role": "user", "content": "Next"}])

    expected = [
        {"role": "user", "content": "Check the value"},
        {"role": "assistant", "content": "Previous answer", "reasoning_content": "First"},
        {
            "role": "assistant",
            "content": content,
            **({"reasoning_content": reasoning} if reasoning is not None else {}),
            "tool_calls": [call],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "42"},
    ]
    assert requests[2] == expected
    assert requests[3] == [
        *expected,
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "Next"},
    ]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_handoff_replays_redacted_reasoning_content() -> None:
    requests: list[dict[str, Any]] = []

    # Use the wire adapter to create a real plaintext reasoning item and inspect its replay.
    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        payload = _minimal_chat_completion().model_dump()
        if len(requests) == 1:
            payload["choices"][0]["message"] = {
                "role": "assistant",
                "content": None,
                "reasoning": "Private reasoning",
                "tool_calls": [
                    {
                        "id": "call_handoff",
                        "type": "function",
                        "function": {"name": "transfer", "arguments": "{}"},
                    }
                ],
            }
            payload["choices"][0]["finish_reason"] = "tool_calls"
        return httpx2.Response(200, json=payload)

    def redact(data: HandoffInputData) -> HandoffInputData:
        forwarded = []
        for item in data.new_items:
            if isinstance(item, ReasoningItem):
                redacted = item.raw_item.model_copy()
                redacted.content = None
                item = ReasoningItem(agent=item.agent, raw_item=redacted)
            forwarded.append(item)
        return data.clone(input_items=tuple(forwarded))

    async with AsyncOpenAI(
        api_key="test-placeholder",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        model = OpenAIChatCompletionsModel(model="fake", openai_client=client)
        receiver = Agent(name="receiver", model=model)
        sender = Agent(
            name="sender",
            model=model,
            handoffs=[handoff(receiver, tool_name_override="transfer", input_filter=redact)],
        )
        result = await Runner.run(sender, "hi")

    assert result.final_output == "ok"
    assistant = next(m for m in requests[1]["messages"] if m["role"] == "assistant")
    assert "reasoning" not in assistant
    assert assistant["tool_calls"][0]["id"] == "call_handoff"


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("include_data", [True, False])
async def test_runner_traces_offered_tools_when_enabled(include_data: bool) -> None:
    # Capture the HTTP body to compare the processor's view with the actual adapter request.
    requests: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(200, json=_minimal_chat_completion().model_dump())

    @tool
    def lookup_inventory(sku: str) -> str:
        """Look up a product by SKU."""
        return "available"

    async with AsyncOpenAI(
        api_key="test-placeholder",
        base_url="https://provider.example/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        agent = Agent(
            name="test",
            model=OpenAIChatCompletionsModel("fake", client),
            tools=[lookup_inventory],
            handoffs=[Agent(name="support")],
        )
        result = await Runner.run(
            agent, "hi", run_config=RunConfig(trace_include_sensitive_data=include_data)
        )

    assert result.final_output == "ok"
    (request,) = requests
    offered = request["tools"]
    assert [entry["function"]["name"] for entry in offered] == [
        "lookup_inventory",
        "transfer_to_support",
    ]
    assert "sku" in offered[0]["function"]["parameters"]["properties"]
    (generation,) = [span for span in fetch_ordered_spans() if span.span_data.type == "generation"]
    exported = generation.export()
    assert exported is not None
    if include_data:
        assert generation.span_data.tools == offered
        assert exported["span_data"]["tools"] == offered
    else:
        assert generation.span_data.tools is None
        assert "tools" not in exported["span_data"]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
@pytest.mark.parametrize("include_status", [True, False], ids=["with-status", "statusless"])
async def test_runner_replays_openai_conversation_assistant_history(
    stream: bool, include_status: bool
) -> None:
    # Mock the transport so the real session sanitizer and provider converter both run.
    history = [
        {
            "id": "msg_user",
            "type": "message",
            "role": "user",
            "status": "completed",
            "content": [{"type": "input_text", "text": "My name is Ada."}],
        },
        {
            "id": "msg_assistant",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "Hello, Ada!", "annotations": []}],
        },
    ]
    if not include_status:
        history[1].pop("status")
    requests: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/v1/conversations/conv_test/items":
            assert request.method in {"GET", "POST"}
            return httpx2.Response(
                200,
                json={
                    "object": "list",
                    "data": history if request.method == "GET" else [],
                    "has_more": False,
                },
            )
        assert request.method == "POST"
        assert request.url.path == "/v1/chat/completions"
        requests.append(json.loads(request.content))
        if stream:
            chunk = {
                "id": "chatcmpl-test",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "fake",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "delta": {"role": "assistant", "content": "Your name is Ada."},
                    }
                ],
            }
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
            )
        return httpx2.Response(200, json=_minimal_chat_completion("Your name is Ada.").model_dump())

    async with AsyncOpenAI(
        api_key="test-placeholder",
        base_url="https://provider.example/v1",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        session = OpenAIConversationsSession(conversation_id="conv_test", openai_client=client)
        agent = Agent(
            name="test", model=OpenAIChatCompletionsModel(model="fake", openai_client=client)
        )
        config = RunConfig(tracing_disabled=True)
        if stream:
            result = Runner.run_streamed(
                agent, "What is my name?", session=session, run_config=config
            )
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(agent, "What is my name?", session=session, run_config=config)

    assert result.final_output == "Your name is Ada."
    assert len(requests) == 1
    assert requests[0]["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "My name is Ada."}]},
        {"role": "assistant", "content": "Hello, Ada!"},
        {"role": "user", "content": "What is my name?"},
    ]
    assert history[1]["id"] == "msg_assistant"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_runner_replays_checkpoint_assistant_text() -> None:
    requests: list[list[dict[str, Any]]] = []

    @function_tool(needs_approval=True)
    def record_receipt() -> str:
        return "Recorded."

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content)["messages"])
        completion = _minimal_chat_completion("Done.")
        if len(requests) == 1:
            completion.choices[0].message = ChatCompletionMessage(
                role="assistant",
                tool_calls=[
                    ChatCompletionMessageFunctionToolCall(
                        id="call_1",
                        type="function",
                        function=Function(name="record_receipt", arguments="{}"),
                    )
                ],
            )
            completion.choices[0].finish_reason = "tool_calls"
        return httpx2.Response(200, json=completion.model_dump())

    async with AsyncOpenAI(
        api_key="test-placeholder",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        agent = Agent(
            name="test", model=OpenAIChatCompletionsModel("fake", client), tools=[record_receipt]
        )
        history: list[TResponseInputItem] = [
            {"role": "user", "content": "Record a receipt."},
            {"role": "assistant", "content": "I will record it."},
        ]
        config = RunConfig(tracing_disabled=True)
        paused = await Runner.run(agent, history, run_config=config)
        original = paused.to_state()
        restored = await RunState.from_string(agent, original.to_string())

        for state in (original, restored):
            state.approve(state.get_interruptions()[0])
            result = await Runner.run(agent, state, run_config=config)
            assert result.final_output == "Done."

    initial, in_memory, round_trip = requests
    assert in_memory[:2] == initial == history
    assert in_memory[2]["tool_calls"][0]["id"] == "call_1"
    assert in_memory[3]["tool_call_id"] == "call_1"
    assert round_trip == in_memory


async def _run_chat_completions_model_with_custom_base_url(
    model_settings: ModelSettings | dict[str, Any] | None = None,
    tools: list[Tool] | None = None,
) -> dict[str, Any]:
    class DummyCompletions:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        async def create(self, **kwargs: Any) -> Any:
            self.kwargs = kwargs
            return ChatCompletion(
                id="resp-id",
                created=0,
                model="fake",
                object="chat.completion",
                choices=[
                    Choice(
                        index=0,
                        finish_reason="stop",
                        message=ChatCompletionMessage(role="assistant", content="ok"),
                    )
                ],
            )

    class DummyClient:
        def __init__(self, completions: DummyCompletions) -> None:
            self.chat = type("_Chat", (), {"completions": completions})()
            self.base_url = httpx2.URL("https://custom.example.test/v1/")

    completions = DummyCompletions()
    model = OpenAIChatCompletionsModel(
        model="gpt-4",
        openai_client=DummyClient(completions),  # type: ignore[arg-type]
    )
    agent = Agent(
        name="test",
        model=model,
        model_settings=model_settings or ModelSettings(),
        tools=tools or [],
    )

    await Runner.run(agent, "hi")

    return completions.kwargs


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ((None, 5, 12), (0, 5, 12)),
        ((7, None, 12), (7, 0, 12)),
        ((7, 5, None), (7, 5, 0)),
        ((None, None, None), (0, 0, 0)),
        ((7, 5, 12), (7, 5, 12)),
        (None, (0, 0, 0)),
    ],
    ids=["null-input", "null-output", "null-total", "all-null", "valid", "no-usage"],
)
async def test_runner_normalizes_nullable_chat_usage(
    counts: tuple[int | None, int | None, int | None] | None,
    expected: tuple[int, int, int],
) -> None:
    usage = (
        {
            "prompt_tokens": counts[0],
            "completion_tokens": counts[1],
            "total_tokens": counts[2],
            "prompt_tokens_details": {"cached_tokens": 3},
            "completion_tokens_details": {"reasoning_tokens": 2},
        }
        if counts is not None
        else None
    )

    async def handler(request: httpx2.Request) -> httpx2.Response:
        payload = _minimal_chat_completion("Hello").model_dump()
        payload["usage"] = usage
        return httpx2.Response(200, json=payload)

    async with AsyncOpenAI(
        api_key="test-key",
        base_url="https://provider.example/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        agent = Agent(
            name="test",
            model=OpenAIChatCompletionsModel(model="fake", openai_client=client),
            model_settings=ModelSettings(preserve_raw_usage=True),
        )
        result = await Runner.run(agent, "hi")

    assert result.final_output == "Hello"
    normalized = result.context_wrapper.usage
    assert normalized.requests == 1
    assert (normalized.input_tokens, normalized.output_tokens, normalized.total_tokens) == expected
    assert normalized.input_tokens_details.cached_tokens == (3 if counts is not None else 0)
    assert normalized.output_tokens_details.reasoning_tokens == (2 if counts is not None else 0)
    assert result.raw_responses[0].raw_usage == usage


def _chat_usage_client(usage: dict[str, int | None], *, truncated: bool = False) -> AsyncOpenAI:
    # Exercise the client's field-presence handling for both JSON and SSE.
    def handler(request: httpx2.Request) -> httpx2.Response:
        content = None if truncated else "Hello"
        reason = "length" if truncated else "stop"
        if not json.loads(request.content).get("stream"):
            payload = _minimal_chat_completion().model_dump()
            payload["choices"][0]["message"]["content"] = content
            payload["choices"][0]["finish_reason"] = reason
            payload["usage"] = usage
            return httpx2.Response(200, json=payload)

        base = {"id": "resp-id", "created": 0, "model": "fake", "object": "chat.completion.chunk"}
        choice = {"index": 0, "delta": {"content": content}, "finish_reason": reason}
        chunks = [{**base, "choices": [choice]}, {**base, "choices": [], "usage": usage}]
        body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
        return httpx2.Response(
            200, content=body + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"}
        )

    return AsyncOpenAI(
        api_key="test-key",
        base_url="https://provider.example/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler), trust_env=False),
    )


def _assert_chat_usage_total(normalized: Usage, expected: int) -> None:
    assert normalized.requests == 1
    assert normalized.total_tokens == expected
    assert [entry.total_tokens for entry in normalized.request_usage_entries] == [expected]
    spans = fetch_ordered_spans()
    for kind in ("generation", "task"):
        span = next(span for span in spans if span.span_data.type == kind)
        assert span.span_data.usage is not None
        assert span.span_data.usage["total_tokens"] == expected


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    ("stream", "usage", "expected"),
    [
        (False, {"prompt_tokens": 11, "completion_tokens": 7}, 18),
        (True, {"prompt_tokens": 11, "completion_tokens": 7}, 18),
        (True, {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": None}, 0),
        (True, {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 0}, 0),
        (False, {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 20}, 20),
        (False, {"prompt_tokens": 11}, 0),
    ],
    ids=["json", "sse", "null", "zero", "reported", "partial"],
)
async def test_runner_chat_usage_total(
    stream: bool, usage: dict[str, int | None], expected: int
) -> None:
    async with _chat_usage_client(usage) as client:
        agent = Agent(
            name="test",
            model=OpenAIChatCompletionsModel("fake", client),
            model_settings=ModelSettings(preserve_raw_usage=True),
        )
        if stream:
            result = Runner.run_streamed(agent, "hi")
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(agent, "hi")

    assert result.final_output == "Hello"
    assert result.raw_responses[0].raw_usage == usage
    assert result.raw_responses[0].usage.total_tokens == expected
    normalized = result.context_wrapper.usage
    assert (normalized.input_tokens, normalized.output_tokens) == (
        11,
        usage.get("completion_tokens", 0),
    )
    _assert_chat_usage_total(normalized, expected)


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
async def test_truncated_chat_usage_without_total(stream: bool) -> None:
    usage: dict[str, int | None] = {"prompt_tokens": 11, "completion_tokens": 7}
    async with _chat_usage_client(usage, truncated=True) as client:
        agent = Agent(name="test", model=OpenAIChatCompletionsModel("fake", client))
        with pytest.raises(ModelBehaviorError, match="finish_reason='length'") as exc:
            if stream:
                result = Runner.run_streamed(agent, "hi")
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, "hi")

    assert exc.value.run_data is not None
    _assert_chat_usage_total(exc.value.run_data.context_wrapper.usage, 18)


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_falsy_reasoning_is_forwarded() -> None:
    class FalsyReasoning(Reasoning):
        def __bool__(self) -> bool:
            return False

    kwargs = await _run_chat_completions_model_with_custom_base_url(
        ModelSettings(reasoning=FalsyReasoning(effort="low"))
    )

    assert kwargs["reasoning_effort"] == "low"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_provider_native_extra_args_reach_the_request() -> None:
    kwargs = await _run_chat_completions_model_with_custom_base_url(
        ModelSettings(temperature=0.2, extra_args={"timeout": httpx2.Timeout(30.0)})
    )

    assert kwargs["timeout"] == httpx2.Timeout(30.0)


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_with_text_message(monkeypatch) -> None:
    """
    When the model returns a ChatCompletionMessage with plain text content,
    `get_response` should produce a single `ResponseOutputMessage` containing
    a `ResponseOutputText` with that content, and a `Usage` populated from
    the completion's usage.
    """
    msg = ChatCompletionMessage(role="assistant", content="Hello")
    choice = Choice(index=0, finish_reason="stop", message=msg)
    chat = ChatCompletion(
        id="resp-id",
        created=0,
        model="fake",
        object="chat.completion",
        choices=[choice],
        usage=CompletionUsage(
            completion_tokens=5,
            prompt_tokens=7,
            total_tokens=12,
            # completion_tokens_details left blank to test default
            prompt_tokens_details=PromptTokensDetails.model_validate(
                {"cached_tokens": 3, "cache_write_tokens": 4}
            ),
        ),
    )

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    resp: ModelResponse = await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )
    # Should have produced exactly one output message with one text part
    assert isinstance(resp, ModelResponse)
    assert len(resp.output) == 1
    assert isinstance(resp.output[0], ResponseOutputMessage)
    msg_item = resp.output[0]
    assert len(msg_item.content) == 1
    assert isinstance(msg_item.content[0], ResponseOutputText)
    assert msg_item.content[0].text == "Hello"
    # Usage should be preserved from underlying ChatCompletion.usage
    assert resp.usage.input_tokens == 7
    assert resp.usage.output_tokens == 5
    assert resp.usage.total_tokens == 12
    assert resp.usage.input_tokens_details.cached_tokens == 3
    assert getattr(resp.usage.input_tokens_details, "cache_write_tokens", None) == 4
    assert resp.usage.output_tokens_details.reasoning_tokens == 0
    assert resp.response_id is None
    assert resp.raw_usage is None


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt_tokens_details", "expected_details"),
    [({}, {}), ({"cached_tokens": 0}, {"cached_tokens": 0})],
    ids=["omitted-cached-tokens", "explicit-zero-cached-tokens"],
)
async def test_get_response_preserves_raw_usage_field_presence(
    monkeypatch: pytest.MonkeyPatch,
    prompt_tokens_details: dict[str, int],
    expected_details: dict[str, int],
) -> None:
    chat = _minimal_chat_completion()
    chat.usage = CompletionUsage.model_validate(
        {
            "completion_tokens": 5,
            "prompt_tokens": 7,
            "total_tokens": 12,
            "prompt_tokens_details": prompt_tokens_details,
        }
    )

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")

    response = await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(preserve_raw_usage=True),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )

    assert response.raw_usage == {
        "completion_tokens": 5,
        "prompt_tokens": 7,
        "total_tokens": 12,
        "prompt_tokens_details": expected_details,
    }
    assert response.usage.input_tokens_details.cached_tokens == 0


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_raw_usage_is_none_when_provider_omits_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = _minimal_chat_completion()

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")

    response = await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(preserve_raw_usage=True),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )

    assert response.raw_usage is None
    assert response.usage.total_tokens == 0


async def _get_response_for_choice(
    monkeypatch: pytest.MonkeyPatch,
    choice: Choice,
    tracing: ModelTracing = ModelTracing.DISABLED,
) -> ModelResponse:
    chat = ChatCompletion(
        id="resp-id",
        created=0,
        model="fake",
        object="chat.completion",
        choices=[choice],
    )

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    return await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=tracing,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_surfaces_empty_content_filter_as_refusal(monkeypatch) -> None:
    resp = await _get_response_for_choice(
        monkeypatch,
        Choice(
            index=0,
            finish_reason="content_filter",
            message=ChatCompletionMessage(role="assistant", content=None),
        ),
    )

    assert len(resp.output) == 1
    assert isinstance(resp.output[0], ResponseOutputMessage)
    assert len(resp.output[0].content) == 1
    assert isinstance(resp.output[0].content[0], ResponseOutputRefusal)
    assert (
        resp.output[0].content[0].refusal == "Response withheld by the provider's content filter."
    )


def _return_refusal(data: RunErrorHandlerInput[Any]) -> str:
    assert isinstance(data.error, ModelRefusalError)
    return data.error.refusal


def _filtered_completion_client(
    finish_reason: str, output: dict[str, Any] | None = None
) -> AsyncOpenAI:
    # Use the wire format because validated choices require a message/delta and a standard reason.
    def respond(request: httpx2.Request) -> httpx2.Response:
        usage = {"prompt_tokens": 14, "completion_tokens": 0, "total_tokens": 14}
        choice: dict[str, Any] = {"index": 0, "finish_reason": finish_reason}
        if not json.loads(request.content).get("stream"):
            if output is not None:
                choice["message"] = {"role": "assistant", **output}
            return httpx2.Response(200, json={"choices": [choice], "usage": usage})

        chunks: list[dict[str, Any]] = []
        if output is not None:
            chunks.append({"choices": [{"index": 0, "delta": output}]})
        chunks.extend([{"choices": [choice]}, {"choices": [], "usage": usage}])
        data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=data + "data: [DONE]\n\n"
        )

    return AsyncOpenAI(
        api_key="test-placeholder",
        base_url="https://example.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["nonstream", "stream", "buffered"])
@pytest.mark.parametrize(
    ("enabled", "finish_reason", "expected"),
    [
        (False, "content_filter: OTHER", ""),
        (True, "content_filter", "Response withheld by the provider's content filter."),
        (
            True,
            "content_filter: OTHER",
            "Response withheld by the provider's content filter (OTHER).",
        ),
        (
            True,
            "content_filter: private\ntext",
            "Response withheld by the provider's content filter.",
        ),
        (True, "content_filtered", ""),
    ],
)
async def test_content_filter_without_message_or_delta(
    mode: str, enabled: bool, finish_reason: str, expected: str
) -> None:
    async with _filtered_completion_client(finish_reason) as client:
        model = OpenAIChatCompletionsModel(
            "fake",
            client,
            buffer_streamed_tool_calls=mode == "buffered",
            **({"recognize_extended_content_filter": True} if enabled else {}),
        )
        agent = Agent(name="test", model=model)

        if mode == "nonstream":
            result = await Runner.run(
                agent, "hi", error_handlers={"model_refusal": _return_refusal}
            )
        else:
            result = Runner.run_streamed(
                agent, "hi", error_handlers={"model_refusal": _return_refusal}
            )
            deltas = [
                event.data.delta
                async for event in result.stream_events()
                if event.type == "raw_response_event"
                and event.data.type == "response.refusal.delta"
            ]
            assert deltas == ([expected] if expected else [])

        assert result.final_output == expected
        assert result.context_wrapper.usage.requests == 1
        assert result.context_wrapper.usage.input_tokens == 14


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_extended_content_filter_raises_for_empty_message() -> None:
    async with _filtered_completion_client("content_filter:SAFETY", {"content": ""}) as client:
        model = OpenAIChatCompletionsModel("fake", client, recognize_extended_content_filter=True)
        with pytest.raises(ModelRefusalError) as exc:
            await Runner.run(Agent(name="test", model=model), "hi")
        assert exc.value.refusal == "Response withheld by the provider's content filter (SAFETY)."


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ({"content": "partial"}, "partial"),
        ({"refusal": "original refusal"}, "original refusal"),
        (
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "answer", "arguments": "{}"},
                    }
                ]
            },
            "tool output",
        ),
    ],
)
async def test_extended_content_filter_preserves_output(
    stream: bool, output: dict[str, Any], expected: str
) -> None:
    @tool
    def answer() -> str:
        return "tool output"

    async with _filtered_completion_client("content_filter: OTHER", output) as client:
        model = OpenAIChatCompletionsModel(
            "fake", client, recognize_extended_content_filter=True, buffer_streamed_tool_calls=True
        )
        agent = Agent(
            name="test", model=model, tools=[answer], tool_use_behavior="stop_on_first_tool"
        )
        if stream:
            result = Runner.run_streamed(
                agent, "hi", error_handlers={"model_refusal": _return_refusal}
            )
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(
                agent, "hi", error_handlers={"model_refusal": _return_refusal}
            )
        assert result.final_output == expected


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_traces_synthesized_content_filter_refusal(monkeypatch) -> None:
    with trace(workflow_name="content-filter-refusal"):
        await _get_response_for_choice(
            monkeypatch,
            Choice(
                index=0,
                finish_reason="content_filter",
                message=ChatCompletionMessage(role="assistant", content=None),
            ),
            tracing=ModelTracing.ENABLED,
        )

    generation_spans = [
        span for span in fetch_ordered_spans() if span.span_data.type == "generation"
    ]
    assert len(generation_spans) == 1
    exported_span = generation_spans[0].export()
    assert exported_span is not None
    assert exported_span["span_data"]["output"][0]["refusal"] == (
        "Response withheld by the provider's content filter."
    )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "expected_output_type", "expected_content_type"),
    [
        (
            ChatCompletionMessage(role="assistant", content="partial"),
            ResponseOutputMessage,
            ResponseOutputText,
        ),
        (
            ChatCompletionMessage(role="assistant", content=None, refusal="provider refusal"),
            ResponseOutputMessage,
            ResponseOutputRefusal,
        ),
        (
            ChatCompletionMessage(
                role="assistant",
                content=None,
                tool_calls=[
                    ChatCompletionMessageFunctionToolCall(
                        id="call-1",
                        type="function",
                        function=Function(name="do_thing", arguments="{}"),
                    )
                ],
            ),
            ResponseFunctionToolCall,
            None,
        ),
    ],
)
async def test_get_response_preserves_nonempty_content_filter_output(
    monkeypatch,
    message: ChatCompletionMessage,
    expected_output_type: type[object],
    expected_content_type: type[object] | None,
) -> None:
    resp = await _get_response_for_choice(
        monkeypatch,
        Choice(index=0, finish_reason="content_filter", message=message),
    )

    assert len(resp.output) == 1
    assert isinstance(resp.output[0], expected_output_type)
    if expected_content_type is not None:
        assert isinstance(resp.output[0], ResponseOutputMessage)
        assert len(resp.output[0].content) == 1
        assert isinstance(resp.output[0].content[0], expected_content_type)
    if isinstance(resp.output[0], ResponseOutputMessage) and isinstance(
        resp.output[0].content[0], ResponseOutputRefusal
    ):
        assert resp.output[0].content[0].refusal == "provider refusal"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_preserves_empty_nonfiltered_output(monkeypatch) -> None:
    resp = await _get_response_for_choice(
        monkeypatch,
        Choice(
            index=0,
            finish_reason="stop",
            message=ChatCompletionMessage(role="assistant", content=None),
        ),
    )

    assert resp.output == []


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_raises_on_truncated_empty_turn(monkeypatch) -> None:
    with pytest.raises(ModelBehaviorError, match="finish_reason='length'"):
        await _get_response_for_choice(
            monkeypatch,
            Choice(
                index=0,
                finish_reason="length",
                message=ChatCompletionMessage(role="assistant", content=None),
            ),
        )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_raises_on_truncated_empty_string_turn(monkeypatch) -> None:
    with pytest.raises(ModelBehaviorError, match="finish_reason='length'"):
        await _get_response_for_choice(
            monkeypatch,
            Choice(
                index=0,
                finish_reason="length",
                message=ChatCompletionMessage(role="assistant", content=""),
            ),
        )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_traces_error_on_truncated_empty_turn(monkeypatch) -> None:
    with trace(workflow_name="truncation-error"):
        with pytest.raises(ModelBehaviorError, match="finish_reason='length'"):
            await _get_response_for_choice(
                monkeypatch,
                Choice(
                    index=0,
                    finish_reason="length",
                    message=ChatCompletionMessage(role="assistant", content=None),
                ),
                tracing=ModelTracing.ENABLED,
            )

    generation_spans = [
        span for span in fetch_ordered_spans() if span.span_data.type == "generation"
    ]
    assert len(generation_spans) == 1
    generation = generation_spans[0]
    exported_span = generation.export()
    assert exported_span is not None
    assert exported_span["error"] is not None
    # The request and any reported tokens must be preserved on the span even though the call raised.
    assert generation.span_data.usage is not None
    assert generation.span_data.usage["requests"] == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_traces_usage_on_truncated_empty_turn(monkeypatch) -> None:
    """The token usage reported before a truncated empty completion raises must be
    preserved on the generation span, alongside the request."""
    chat = ChatCompletion(
        id="resp-id",
        created=0,
        model="fake",
        object="chat.completion",
        choices=[
            Choice(
                index=0,
                finish_reason="length",
                message=ChatCompletionMessage(role="assistant", content=None),
            )
        ],
        usage=CompletionUsage(
            completion_tokens=0,
            prompt_tokens=7,
            total_tokens=7,
            prompt_tokens_details=PromptTokensDetails(cached_tokens=2),
        ),
    )

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")

    with trace(workflow_name="truncation-usage"):
        with pytest.raises(ModelBehaviorError, match="finish_reason='length'"):
            await model.get_response(
                system_instructions=None,
                input="",
                model_settings=ModelSettings(),
                tools=[],
                output_schema=None,
                handoffs=[],
                tracing=ModelTracing.ENABLED,
                previous_response_id=None,
                conversation_id=None,
                prompt=None,
            )

    generation = next(span for span in fetch_ordered_spans() if span.span_data.type == "generation")
    assert generation.span_data.usage is not None
    assert generation.span_data.usage["requests"] == 1
    assert generation.span_data.usage["input_tokens"] == 7
    assert generation.span_data.usage["total_tokens"] == 7


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "expected_output_type", "expected_content_type"),
    [
        (
            ChatCompletionMessage(role="assistant", content="partial"),
            ResponseOutputMessage,
            ResponseOutputText,
        ),
        (
            ChatCompletionMessage(role="assistant", content=None, refusal="provider refusal"),
            ResponseOutputMessage,
            ResponseOutputRefusal,
        ),
        (
            ChatCompletionMessage(
                role="assistant",
                content=None,
                tool_calls=[
                    ChatCompletionMessageFunctionToolCall(
                        id="call-1",
                        type="function",
                        function=Function(name="do_thing", arguments="{}"),
                    )
                ],
            ),
            ResponseFunctionToolCall,
            None,
        ),
    ],
)
async def test_get_response_preserves_nonempty_truncated_output(
    monkeypatch,
    message: ChatCompletionMessage,
    expected_output_type: type[object],
    expected_content_type: type[object] | None,
) -> None:
    resp = await _get_response_for_choice(
        monkeypatch,
        Choice(index=0, finish_reason="length", message=message),
    )

    assert len(resp.output) == 1
    assert isinstance(resp.output[0], expected_output_type)
    if expected_content_type is not None:
        assert isinstance(resp.output[0], ResponseOutputMessage)
        assert len(resp.output[0].content) == 1
        assert isinstance(resp.output[0].content[0], expected_content_type)
    if isinstance(resp.output[0], ResponseOutputMessage) and isinstance(
        resp.output[0].content[0], ResponseOutputRefusal
    ):
        assert resp.output[0].content[0].refusal == "provider refusal"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous_response_id", "conversation_id", "expected_param"),
    [
        ("resp_123", None, "previous_response_id"),
        (None, "conv_123", "conversation_id"),
    ],
)
async def test_get_response_warns_and_ignores_server_managed_conversation_state_by_default(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    previous_response_id: str | None,
    conversation_id: str | None,
    expected_param: str,
) -> None:
    called = False

    async def patched_fetch_response(self, *args, **kwargs):
        nonlocal called
        called = True
        return _minimal_chat_completion()

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    caplog.set_level(logging.WARNING, logger="openai.agents")

    await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=previous_response_id,
        conversation_id=conversation_id,
        prompt=None,
    )

    assert expected_param in caplog.text
    assert "Ignoring unsupported server-managed conversation state" in caplog.text
    assert called is True


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_warns_and_ignores_prompt_by_default(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    captured_prompt: Any = None

    async def patched_fetch_response(self, *args, **kwargs):
        nonlocal captured_prompt
        captured_prompt = kwargs.get("prompt")
        return _minimal_chat_completion()

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    caplog.set_level(logging.WARNING, logger="openai.agents")

    await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=cast(Any, {"id": "pmpt_123"}),
    )

    assert "saved_prompts_deprecated" in caplog.text
    assert "Remove `prompt`" in caplog.text
    assert "Ignoring `prompt`" in caplog.text
    assert captured_prompt is None


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous_response_id", "conversation_id", "expected_param"),
    [
        ("resp_123", None, "previous_response_id"),
        (None, "conv_123", "conversation_id"),
    ],
)
async def test_get_response_rejects_server_managed_conversation_state_in_strict_mode(
    monkeypatch: pytest.MonkeyPatch,
    previous_response_id: str | None,
    conversation_id: str | None,
    expected_param: str,
) -> None:
    called = False

    async def patched_fetch_response(self, *args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("_fetch_response should not be called")

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(
        use_responses=False,
        strict_feature_validation=True,
    ).get_model("gpt-4")

    with pytest.raises(UserError, match="server-managed conversation state") as exc_info:
        await model.get_response(
            system_instructions=None,
            input="",
            model_settings=ModelSettings(),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            prompt=None,
        )

    assert expected_param in str(exc_info.value)
    assert called is False


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_rejects_prompt_in_strict_mode(monkeypatch) -> None:
    async def patched_fetch_response(self, *args, **kwargs):
        raise AssertionError("_fetch_response should not run when prompt is unsupported")

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(
        use_responses=False,
        strict_feature_validation=True,
    ).get_model("gpt-4")

    with pytest.raises(UserError, match=r"Reusable prompts.*saved_prompts_deprecated"):
        await model.get_response(
            system_instructions=None,
            input="",
            model_settings=ModelSettings(),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
            previous_response_id=None,
            conversation_id=None,
            prompt=cast(Any, {"id": "pmpt_123"}),
        )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("call_id_fields", [{}, {"call_id": None}], ids=["omitted", "null"])
@pytest.mark.parametrize("stream", [False, True], ids=["non_streaming", "streaming"])
@pytest.mark.parametrize("strict_feature_validation", [False, True], ids=["default", "strict"])
async def test_unpaired_function_output_rejected_before_chat_request(
    call_id_fields: dict[str, None], stream: bool, strict_feature_validation: bool
) -> None:
    """Unpaired Responses context cannot become a Chat Completions tool message."""
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        raise AssertionError("Unpaired outputs must not reach Chat Completions")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        model = OpenAIChatCompletionsModel(
            model="gpt-4",
            openai_client=AsyncOpenAI(api_key="test-key", http_client=http_client),
            strict_feature_validation=strict_feature_validation,
        )
        request_kwargs: dict[str, Any] = {
            "system_instructions": None,
            "input": [
                {
                    "type": "function_call_output",
                    "name": "notifications",
                    "namespace": "slack",
                    "output": "Alice mentioned you in #deployments.",
                    **call_id_fields,
                }
            ],
            "model_settings": ModelSettings(),
            "tools": [],
            "output_schema": None,
            "handoffs": [],
            "tracing": ModelTracing.DISABLED,
        }

        with pytest.raises(
            UserError,
            match="Unpaired function outputs.*Chat Completions.*Use a Responses model",
        ):
            if stream:
                async for _ in model.stream_response(**request_kwargs):
                    pass
            else:
                await model.get_response(**request_kwargs)

    assert requests == []


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_rejects_non_text_tool_output_in_strict_mode() -> None:
    class DummyCompletions:
        async def create(self, **kwargs: Any) -> Any:
            raise AssertionError("chat.completions.create should not run")

    class DummyClient:
        def __init__(self) -> None:
            self.chat = type("_Chat", (), {"completions": DummyCompletions()})()
            self.base_url = httpx2.URL("http://fake")

    model = OpenAIChatCompletionsModel(
        model="gpt-4",
        openai_client=DummyClient(),  # type: ignore[arg-type]
        strict_feature_validation=True,
    )

    with pytest.raises(UserError, match="cannot be empty or contain only non-text content"):
        await model.get_response(
            system_instructions=None,
            input=[
                {
                    "type": "function_call_output",
                    "call_id": "call_image",
                    "output": [
                        {
                            "type": "input_image",
                            "image_url": "https://example.com/image.png",
                        }
                    ],
                }
            ],
            model_settings=ModelSettings(),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
            previous_response_id=None,
            conversation_id=None,
            prompt=None,
        )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_warns_and_sends_placeholder_for_non_text_tool_output(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class DummyCompletions:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        async def create(self, **kwargs: Any) -> Any:
            self.kwargs = kwargs
            return _minimal_chat_completion()

    class DummyClient:
        def __init__(self) -> None:
            self.completions = DummyCompletions()
            self.chat = type("_Chat", (), {"completions": self.completions})()
            self.base_url = httpx2.URL("http://fake")

    client = DummyClient()
    model = OpenAIChatCompletionsModel(
        model="gpt-4",
        openai_client=client,  # type: ignore[arg-type]
    )

    with caplog.at_level(logging.WARNING, logger="openai.agents"):
        await model.get_response(
            system_instructions=None,
            input=[
                {
                    "type": "function_call_output",
                    "call_id": "call_image",
                    "output": [
                        {
                            "type": "input_image",
                            "image_url": "https://example.com/image.png",
                        }
                    ],
                }
            ],
            model_settings=ModelSettings(),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
            previous_response_id=None,
            conversation_id=None,
            prompt=None,
        )

    assert client.completions.kwargs["messages"] == [
        {
            "role": "tool",
            "tool_call_id": "call_image",
            "content": "[tool output omitted]",
        }
    ]
    assert "Replacing the tool output with a placeholder" in caplog.text


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_attaches_logprobs(monkeypatch) -> None:
    class FalsyChoiceLogprobs(ChoiceLogprobs):
        def __bool__(self) -> bool:
            return False

    class FalsyCompletionUsage(CompletionUsage):
        def __bool__(self) -> bool:
            return False

    msg = ChatCompletionMessage(role="assistant", content="Hi!")
    choice = Choice(
        index=0,
        finish_reason="stop",
        message=msg,
        logprobs=FalsyChoiceLogprobs(
            content=[
                ChatCompletionTokenLogprob(
                    token="Hi",
                    logprob=-0.5,
                    bytes=[1],
                    top_logprobs=[TopLogprob(token="Hi", logprob=-0.5, bytes=[1])],
                ),
                ChatCompletionTokenLogprob(
                    token="!",
                    logprob=-0.1,
                    bytes=[2],
                    top_logprobs=[TopLogprob(token="!", logprob=-0.1, bytes=[2])],
                ),
            ]
        ),
    )
    chat = ChatCompletion(
        id="resp-id",
        created=0,
        model="fake",
        object="chat.completion",
        choices=[choice],
        usage=FalsyCompletionUsage(
            completion_tokens=2,
            prompt_tokens=3,
            total_tokens=5,
        ),
    )

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    resp: ModelResponse = await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )
    assert len(resp.output) == 1
    assert isinstance(resp.output[0], ResponseOutputMessage)
    text_part = resp.output[0].content[0]
    assert isinstance(text_part, ResponseOutputText)
    assert text_part.logprobs is not None
    assert [lp.token for lp in text_part.logprobs] == ["Hi", "!"]
    assert resp.usage.input_tokens == 3
    assert resp.usage.output_tokens == 2
    assert resp.usage.total_tokens == 5


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_with_refusal(monkeypatch) -> None:
    """
    When the model returns a ChatCompletionMessage with a `refusal` instead
    of normal `content`, `get_response` should produce a single
    `ResponseOutputMessage` containing a `ResponseOutputRefusal` part.
    """
    msg = ChatCompletionMessage(role="assistant", refusal="No thanks")
    choice = Choice(index=0, finish_reason="stop", message=msg)
    chat = ChatCompletion(
        id="resp-id",
        created=0,
        model="fake",
        object="chat.completion",
        choices=[choice],
        usage=None,
    )

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    resp: ModelResponse = await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )
    assert len(resp.output) == 1
    assert isinstance(resp.output[0], ResponseOutputMessage)
    refusal_part = resp.output[0].content[0]
    assert isinstance(refusal_part, ResponseOutputRefusal)
    assert refusal_part.refusal == "No thanks"
    # With no usage from the completion, token counts default to zeros, but the request itself
    # still happened and is counted.
    assert resp.usage.requests == 1
    assert resp.usage.input_tokens == 0
    assert resp.usage.output_tokens == 0
    assert resp.usage.input_tokens_details.cached_tokens == 0
    assert resp.usage.output_tokens_details.reasoning_tokens == 0


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_with_tool_call(monkeypatch) -> None:
    """
    If the ChatCompletionMessage includes one or more tool_calls, `get_response`
    should append corresponding `ResponseFunctionToolCall` items after the
    assistant message item with matching name/arguments.
    """
    tool_call = ChatCompletionMessageFunctionToolCall(
        id="call-id",
        type="function",
        function=Function(name="do_thing", arguments="{'x':1}"),
    )
    msg = ChatCompletionMessage(role="assistant", content="Hi", tool_calls=[tool_call])
    choice = Choice(index=0, finish_reason="stop", message=msg)
    chat = ChatCompletion(
        id="resp-id",
        created=0,
        model="fake",
        object="chat.completion",
        choices=[choice],
        usage=None,
    )

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    resp: ModelResponse = await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )
    # Expect a message item followed by a function tool call item.
    assert len(resp.output) == 2
    assert isinstance(resp.output[0], ResponseOutputMessage)
    fn_call_item = resp.output[1]
    assert isinstance(fn_call_item, ResponseFunctionToolCall)
    assert fn_call_item.call_id == "call-id"
    assert fn_call_item.name == "do_thing"
    assert fn_call_item.arguments == "{'x':1}"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_rejects_custom_tool_call_in_strict_mode(monkeypatch) -> None:
    tool_call = ChatCompletionMessageCustomToolCall(
        id="tool1",
        type="custom",
        custom=Custom(name="raw_tool", input="payload"),
    )
    msg = ChatCompletionMessage(role="assistant", tool_calls=[tool_call])
    chat = ChatCompletion(
        id="resp-id",
        created=0,
        model="fake",
        object="chat.completion",
        choices=[Choice(index=0, finish_reason="tool_calls", message=msg)],
        usage=None,
    )

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False, strict_feature_validation=True).get_model("gpt-4")

    with pytest.raises(UserError, match="Custom tool calls are not supported"):
        await model.get_response(
            system_instructions=None,
            input="",
            model_settings=ModelSettings(),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
            previous_response_id=None,
            conversation_id=None,
            prompt=None,
        )


def test_get_client_disables_provider_managed_retries_on_runner_retry() -> None:
    class DummyChatCompletionsClient:
        def __init__(self) -> None:
            self.base_url = httpx2.URL("https://api.openai.com/v1/")
            self.chat = type("ChatNamespace", (), {"completions": object()})()
            self.with_options_calls: list[dict[str, Any]] = []

        def with_options(self, **kwargs):
            self.with_options_calls.append(kwargs)
            return self

    client = DummyChatCompletionsClient()
    model = OpenAIChatCompletionsModel(model="gpt-4", openai_client=client)  # type: ignore[arg-type]

    assert cast(object, model._get_client()) is client
    with provider_managed_retries_disabled(True):
        assert cast(object, model._get_client()) is client

    assert client.with_options_calls == [{"max_retries": 0}]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_with_no_message(monkeypatch) -> None:
    """If the model returns no message, get_response should return an empty output."""
    msg = ChatCompletionMessage(role="assistant", content="ignored")
    choice = Choice(index=0, finish_reason="content_filter", message=msg)
    choice.message = None  # type: ignore[assignment]
    chat = ChatCompletion(
        id="resp-id",
        created=0,
        model="fake",
        object="chat.completion",
        choices=[choice],
        usage=None,
    )

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    resp: ModelResponse = await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )
    assert resp.output == []


@pytest.mark.asyncio
async def test_fetch_response_non_stream(monkeypatch) -> None:
    """
    Verify that `_fetch_response` builds the correct OpenAI API call when not
    streaming and returns the ChatCompletion object directly. We supply a
    dummy ChatCompletion through a stubbed OpenAI client and inspect the
    captured kwargs.
    """

    # Dummy completions to record kwargs
    class DummyCompletions:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        async def create(self, **kwargs: Any) -> Any:
            self.kwargs = kwargs
            return chat

    class DummyClient:
        def __init__(self, completions: DummyCompletions) -> None:
            self.chat = type("_Chat", (), {"completions": completions})()
            self.base_url = httpx2.URL("http://fake")

    msg = ChatCompletionMessage(role="assistant", content="ignored")
    choice = Choice(index=0, finish_reason="stop", message=msg)
    chat = ChatCompletion(
        id="resp-id",
        created=0,
        model="fake",
        object="chat.completion",
        choices=[choice],
    )
    completions = DummyCompletions()
    dummy_client = DummyClient(completions)
    model = OpenAIChatCompletionsModel(model="gpt-4", openai_client=dummy_client)  # type: ignore
    # Execute the private fetch with a system instruction and simple string input.
    with generation_span(disabled=True) as span:
        result = await model._fetch_response(
            system_instructions="sys",
            input="hi",
            model_settings=ModelSettings(
                reasoning=Reasoning(effort="xhigh"),
                prompt_cache_retention="24h",
                prompt_cache_options={"mode": "explicit", "ttl": "30m"},
            ),
            tools=[],
            output_schema=None,
            handoffs=[],
            span=span,
            tracing=ModelTracing.DISABLED,
            stream=False,
        )
    assert result is chat
    # Ensure expected args were passed through to OpenAI client.
    kwargs = completions.kwargs
    assert kwargs["stream"] is omit
    assert kwargs["store"] is omit
    assert kwargs["model"] == "gpt-4"
    assert kwargs["messages"][0]["role"] == "system"
    assert kwargs["messages"][0]["content"] == "sys"
    assert kwargs["messages"][1]["role"] == "user"
    # Defaults for optional fields become the omit sentinel
    assert kwargs["tools"] is omit
    assert kwargs["tool_choice"] is omit
    assert kwargs["response_format"] is omit
    assert kwargs["stream_options"] is omit
    assert kwargs["reasoning_effort"] == "xhigh"
    assert kwargs["prompt_cache_retention"] == "24h"
    assert kwargs["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}


def test_chat_completions_warns_once_for_responses_only_reasoning_settings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    model = OpenAIChatCompletionsModel(
        model="gpt-5.6-sol",
        openai_client=cast(Any, object()),
    )
    model_settings = ModelSettings(
        reasoning=Reasoning(mode="pro", effort="max", context="all_turns")
    )
    caplog.set_level(logging.WARNING, logger="openai.agents")

    model._handle_unsupported_reasoning_settings(model_settings)
    model._handle_unsupported_reasoning_settings(model_settings)

    assert caplog.text.count("Ignoring unsupported reasoning settings") == 1
    assert "reasoning.mode" in caplog.text
    assert "reasoning.context" in caplog.text


def test_chat_completions_rejects_responses_only_reasoning_settings_in_strict_mode() -> None:
    model = OpenAIChatCompletionsModel(
        model="gpt-5.6-sol",
        openai_client=cast(Any, object()),
        strict_feature_validation=True,
    )

    with pytest.raises(UserError, match="reasoning.mode"):
        model._handle_unsupported_reasoning_settings(
            ModelSettings(reasoning=Reasoning(mode="pro", context="all_turns"))
        )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("use_dictionary", [False, True], ids=["model-settings", "dictionary"])
async def test_chat_completions_requests_normalize_dictionary_agent_settings(
    use_dictionary: bool,
) -> None:
    settings: dict[str, Any] = {
        "reasoning": {"effort": "high"},
        "prompt_cache_options": {"mode": "explicit", "ttl": "30m"},
        "prompt_cache_retention": "24h",
        "verbosity": "low",
        "store": False,
        "temperature": 0.3,
        "top_p": 1.0,
        "frequency_penalty": 0.0,
        "presence_penalty": 0.0,
        "max_tokens": 64,
        "parallel_tool_calls": False,
        "extra_headers": {"x-model-settings-parity": "preserved"},
        "extra_query": {"model_settings_parity": "verified"},
        "extra_body": {"prompt_cache_key": "extra-body-cache-key"},
        "retry": {
            "max_retries": 0,
            "backoff": {"initial_delay": 0.0, "jitter": False},
        },
    }
    kwargs = await _run_chat_completions_model_with_custom_base_url(
        model_settings=settings if use_dictionary else ModelSettings(**settings),
        # parallel_tool_calls is only forwarded alongside tools, so this parity check
        # needs a tool for that setting to reach the request.
        tools=[function_tool(lambda: "ok", name_override="test_tool")],
    )

    assert kwargs["reasoning_effort"] == "high"
    assert kwargs["prompt_cache_options"] == settings["prompt_cache_options"]
    assert kwargs["prompt_cache_retention"] == "24h"
    assert kwargs["verbosity"] == "low"
    assert kwargs["store"] is False
    assert kwargs["temperature"] == 0.3
    assert kwargs["top_p"] == 1.0
    assert kwargs["frequency_penalty"] == 0.0
    assert kwargs["presence_penalty"] == 0.0
    assert kwargs["max_tokens"] == 64
    assert "max_output_tokens" not in kwargs
    assert kwargs["parallel_tool_calls"] is False
    assert kwargs["extra_headers"]["x-model-settings-parity"] == "preserved"
    assert kwargs["extra_query"] == {"model_settings_parity": "verified"}
    assert kwargs["extra_body"] == {"prompt_cache_key": "extra-body-cache-key"}
    assert "retry" not in kwargs


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "model", "settings", "expected_tokens"),
    [
        pytest.param(
            "https://api.openai.com/v1",
            "o4-mini",
            ModelSettings(max_tokens=256),
            {"max_completion_tokens": 256},
            id="official",
        ),
        pytest.param(
            "https://api.openai.com/v1",
            "o4-mini",
            ModelSettings(max_tokens=0),
            {"max_completion_tokens": 0},
            id="zero-cap",
        ),
        pytest.param(
            "https://provider.example/v1",
            "o4-mini",
            ModelSettings(max_tokens=256),
            {"max_tokens": 256},
            id="compatible-provider",
        ),
        pytest.param(
            "https://api.openai.com/v1",
            "o4-mini",
            ModelSettings(extra_args={"max_tokens": 100}),
            {"max_tokens": 100},
            id="explicit-legacy-only",
        ),
        pytest.param(
            "https://api.openai.com/v1",
            "o4-mini",
            ModelSettings(max_tokens=256, extra_args={"max_completion_tokens": 512}),
            {"max_tokens": 256, "max_completion_tokens": 512},
            id="explicit-pair-keeps-both-values",
        ),
        pytest.param(
            "https://api.openai.com/v1",
            "o4-mini",
            ModelSettings(max_tokens=256, extra_args={"max_completion_tokens": omit}),
            {"max_tokens": 256},
            id="omitted-extra-keeps-cap",
        ),
        pytest.param(
            "https://api.openai.com/v1",
            "o4-mini",
            ModelSettings(max_tokens=256, extra_args={"max_completion_tokens": None}),
            {"max_tokens": 256, "max_completion_tokens": None},
            id="explicit-null-keeps-cap",
        ),
        pytest.param(
            "https://api.openai.com/v1",
            "o4-mini",
            ModelSettings(max_tokens=256, extra_body={"max_tokens": 100}),
            {"max_tokens": 100},
            id="raw-body-overrides-legacy-cap",
        ),
        pytest.param(
            "https://api.openai.com/v1",
            "o4-mini",
            ModelSettings(max_tokens=256, extra_body={"max_completion_tokens": omit}),
            {"max_tokens": 256},
            id="raw-body-omission-keeps-cap",
        ),
        pytest.param(
            "https://api.openai.com/v1",
            "gpt-4o",
            ModelSettings(
                max_tokens=256, extra_args={"prediction": {"type": "content", "content": "ok"}}
            ),
            {"max_tokens": 256},
            id="predicted-outputs",
        ),
        pytest.param(
            "https://api.openai.com/v1",
            "gpt-4o",
            ModelSettings(max_tokens=256, extra_body={"prompt_cache_key": "key"}),
            {"max_tokens": 256},
            id="raw-body-pass-through",
        ),
    ],
)
async def test_chat_completions_max_tokens_request_parameter(
    base_url: str, model: str, settings: ModelSettings, expected_tokens: dict[str, int | None]
) -> None:
    requests: list[dict[str, Any]] = []

    # Inspect the final JSON after the OpenAI client merges extra_body and removes omitted keys.
    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(200, json=_minimal_chat_completion().model_dump())

    async with AsyncOpenAI(
        api_key="test-placeholder",
        base_url=base_url,
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        agent = Agent(
            name="test",
            model=OpenAIChatCompletionsModel(model=model, openai_client=client),
            model_settings=settings,
        )
        await Runner.run(agent, "hi", run_config=RunConfig(tracing_disabled=True))

    assert len(requests) == 1
    assert {
        key: requests[0][key]
        for key in ("max_tokens", "max_completion_tokens")
        if key in requests[0]
    } == expected_tokens


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_official_duplicate_max_tokens_rejected_before_request() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(200, json=_minimal_chat_completion().model_dump())

    async with AsyncOpenAI(
        api_key="test-placeholder",
        base_url="https://api.openai.com/v1",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        agent = Agent(
            name="test",
            model=OpenAIChatCompletionsModel(model="o4-mini", openai_client=client),
            model_settings=ModelSettings(max_tokens=256, extra_args={"max_tokens": 128}),
        )
        with pytest.raises(TypeError, match="multiple values.*max_tokens"):
            await Runner.run(agent, "hi", run_config=RunConfig(tracing_disabled=True))

    assert requests == []


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_custom_base_url_prompt_cache_key_uses_model_settings_only() -> None:
    default_kwargs = await _run_chat_completions_model_with_custom_base_url()
    explicit_kwargs = await _run_chat_completions_model_with_custom_base_url(
        model_settings=ModelSettings(extra_args={"prompt_cache_key": "cache-key"})
    )

    assert "prompt_cache_key" not in default_kwargs
    assert explicit_kwargs["prompt_cache_key"] == "cache-key"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_extra_args_prompt_cache_options_allowed_when_direct_field_is_omitted() -> None:
    prompt_cache_options = {"mode": "explicit", "ttl": "30m"}

    kwargs = await _run_chat_completions_model_with_custom_base_url(
        model_settings=ModelSettings(extra_args={"prompt_cache_options": prompt_cache_options})
    )

    assert kwargs["prompt_cache_options"] == prompt_cache_options


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_duplicate_prompt_cache_options_rejected() -> None:
    with pytest.raises(TypeError, match="multiple values.*prompt_cache_options"):
        await _run_chat_completions_model_with_custom_base_url(
            model_settings=ModelSettings(
                prompt_cache_options={"mode": "explicit", "ttl": "30m"},
                extra_args={"prompt_cache_options": {"mode": "implicit"}},
            )
        )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_accepts_raw_chat_completions_image_content() -> None:
    """
    Raw Chat Completions content parts should be accepted on the SDK input path
    when using the Chat Completions backend.
    """

    class DummyCompletions:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        async def create(self, **kwargs: Any) -> Any:
            self.kwargs = kwargs
            return chat

    class DummyClient:
        def __init__(self, completions: DummyCompletions) -> None:
            self.chat = type("_Chat", (), {"completions": completions})()
            self.base_url = httpx2.URL("https://api.openai.com/v1/")

    msg = ChatCompletionMessage(role="assistant", content="ok")
    choice = Choice(index=0, finish_reason="stop", message=msg)
    chat = ChatCompletion(
        id="resp-id",
        created=0,
        model="fake",
        object="chat.completion",
        choices=[choice],
        usage=None,
    )
    completions = DummyCompletions()
    dummy_client = DummyClient(completions)
    model = OpenAIChatCompletionsModel(model="gpt-4", openai_client=dummy_client)  # type: ignore[arg-type]

    await model.get_response(
        system_instructions=None,
        input=[
            # Cast the fixture because the raw chat-style alias is intentionally outside the
            # canonical TypedDict shape that mypy expects for ordinary SDK inputs.
            cast(
                Any,
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "What is in this image?"},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64,AAAA",
                                "detail": "high",
                            },
                        },
                    ],
                },
            )
        ],
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )

    assert completions.kwargs["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "What is in this image?"},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": "data:image/png;base64,AAAA",
                        "detail": "high",
                    },
                },
            ],
        }
    ]


@pytest.mark.asyncio
async def test_fetch_response_stream(monkeypatch) -> None:
    """
    When `stream=True`, `_fetch_response` should return a bare `Response`
    object along with the underlying async stream. The OpenAI client call
    should include `stream_options` to request usage-delimited chunks.
    """

    async def event_stream() -> AsyncIterator[ChatCompletionChunk]:
        if False:  # pragma: no cover
            yield  # pragma: no cover

    class DummyCompletions:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        async def create(self, **kwargs: Any) -> Any:
            self.kwargs = kwargs
            return event_stream()

    class DummyClient:
        def __init__(self, completions: DummyCompletions) -> None:
            self.chat = type("_Chat", (), {"completions": completions})()
            self.base_url = httpx2.URL("http://fake")

    completions = DummyCompletions()
    dummy_client = DummyClient(completions)
    model = OpenAIChatCompletionsModel(model="gpt-4", openai_client=dummy_client)  # type: ignore
    with generation_span(disabled=True) as span:
        response, stream = await model._fetch_response(
            system_instructions=None,
            input="hi",
            model_settings=ModelSettings(),
            tools=[],
            output_schema=None,
            handoffs=[],
            span=span,
            tracing=ModelTracing.DISABLED,
            stream=True,
        )
    # Check OpenAI client was called for streaming
    assert completions.kwargs["stream"] is True
    assert completions.kwargs["store"] is omit
    assert completions.kwargs["stream_options"] is omit
    # Response is a proper openai Response
    assert isinstance(response, Response)
    assert response.id == FAKE_RESPONSES_ID
    assert response.model == "gpt-4"
    assert response.object == "response"
    assert response.output == []
    # We returned the async iterator produced by our dummy.
    assert hasattr(stream, "__aiter__")


def test_store_param():
    """Should default to True for OpenAI API calls, and False otherwise."""

    model_settings = ModelSettings()
    client = AsyncOpenAI()
    assert ChatCmplHelpers.get_store_param(client, model_settings) is True, (
        "Should default to True for OpenAI API calls"
    )

    model_settings = ModelSettings(store=False)
    assert ChatCmplHelpers.get_store_param(client, model_settings) is False, (
        "Should respect explicitly set store=False"
    )

    model_settings = ModelSettings(store=True)
    assert ChatCmplHelpers.get_store_param(client, model_settings) is True, (
        "Should respect explicitly set store=True"
    )


def test_clean_gemini_tool_call_id_removes_thought_suffix() -> None:
    assert (
        ChatCmplHelpers.clean_gemini_tool_call_id(
            "call_123__thought__signature",
            model="gemini-2.5-pro",
        )
        == "call_123"
    )


def test_get_retry_advice_uses_openai_headers() -> None:
    request = httpx2.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx2.Response(
        429,
        request=request,
        headers={
            "x-should-retry": "true",
            "retry-after-ms": "500",
            "x-request-id": "req_123",
        },
        json={"error": {"code": "rate_limit"}},
    )
    error = APIStatusError(
        "rate limited", response=response, body={"error": {"code": "rate_limit"}}
    )
    model = OpenAIChatCompletionsModel(model="gpt-4", openai_client=cast(Any, object()))

    advice = model.get_retry_advice(
        ModelRetryAdviceRequest(
            error=error,
            attempt=1,
            stream=False,
        )
    )

    assert advice is not None
    assert advice.suggested is True
    assert advice.retry_after == 0.5
    assert advice.replay_safety == "safe"
    assert advice.normalized is not None
    assert advice.normalized.error_code == "rate_limit"
    assert advice.normalized.status_code == 429
    assert advice.normalized.request_id == "req_123"


def test_get_retry_advice_keeps_stateful_transport_failures_ambiguous() -> None:
    model = OpenAIChatCompletionsModel(model="gpt-4", openai_client=cast(Any, object()))
    error = APIConnectionError(
        message="connection error",
        request=httpx2.Request("POST", "https://api.openai.com/v1/chat/completions"),
    )

    advice = model.get_retry_advice(
        ModelRetryAdviceRequest(
            error=error,
            attempt=1,
            stream=False,
            previous_response_id="resp_prev",
        )
    )

    assert advice is not None
    assert advice.suggested is True
    assert advice.replay_safety is None
    assert advice.normalized is not None
    assert advice.normalized.is_network_error is True


def test_get_retry_advice_marks_stateful_http_failures_replay_safe() -> None:
    request = httpx2.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx2.Response(
        429,
        request=request,
        json={"error": {"code": "rate_limit"}},
    )
    error = APIStatusError(
        "rate limited", response=response, body={"error": {"code": "rate_limit"}}
    )
    model = OpenAIChatCompletionsModel(model="gpt-4", openai_client=cast(Any, object()))

    advice = model.get_retry_advice(
        ModelRetryAdviceRequest(
            error=error,
            attempt=1,
            stream=False,
            previous_response_id="resp_prev",
        )
    )

    assert advice is not None
    assert advice.suggested is True
    assert advice.replay_safety == "safe"
    assert advice.normalized is not None
    assert advice.normalized.status_code == 429


def test_get_client_disables_provider_managed_retries_when_requested() -> None:
    class DummyClient:
        def __init__(self):
            self.calls: list[dict[str, int]] = []

        def with_options(self, **kwargs):
            self.calls.append(kwargs)
            return "retry-client"

    client = DummyClient()
    model = OpenAIChatCompletionsModel(model="gpt-4", openai_client=cast(Any, client))

    assert cast(object, model._get_client()) is client

    with provider_managed_retries_disabled(True):
        assert cast(object, model._get_client()) == "retry-client"

    assert client.calls == [{"max_retries": 0}]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("override_ua", [None, "test_user_agent"])
async def test_user_agent_header_chat_completions(override_ua):
    called_kwargs: dict[str, Any] = {}
    expected_ua = override_ua or f"Agents/Python {__version__}"

    class DummyCompletions:
        async def create(self, **kwargs):
            nonlocal called_kwargs
            called_kwargs = kwargs
            msg = ChatCompletionMessage(role="assistant", content="Hello")
            choice = Choice(index=0, finish_reason="stop", message=msg)
            return ChatCompletion(
                id="resp-id",
                created=0,
                model="fake",
                object="chat.completion",
                choices=[choice],
                usage=None,
            )

    class DummyChatClient:
        def __init__(self):
            self.chat = type("_Chat", (), {"completions": DummyCompletions()})()
            self.base_url = "https://api.openai.com"

    model = OpenAIChatCompletionsModel(model="gpt-4", openai_client=DummyChatClient())  # type: ignore

    if override_ua is not None:
        token = HEADERS_OVERRIDE.set({"User-Agent": override_ua})
    else:
        token = None

    try:
        await model.get_response(
            system_instructions=None,
            input="hi",
            model_settings=ModelSettings(),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
            previous_response_id=None,
            conversation_id=None,
        )
    finally:
        if token is not None:
            HEADERS_OVERRIDE.reset(token)

    assert "extra_headers" in called_kwargs
    assert called_kwargs["extra_headers"]["User-Agent"] == expected_ua

    client = AsyncOpenAI(base_url="http://www.notopenai.com")
    model_settings = ModelSettings()
    assert ChatCmplHelpers.get_store_param(client, model_settings) is None, (
        "Should default to None for non-OpenAI API calls"
    )

    model_settings = ModelSettings(store=False)
    assert ChatCmplHelpers.get_store_param(client, model_settings) is False, (
        "Should respect explicitly set store=False"
    )

    model_settings = ModelSettings(store=True)
    assert ChatCmplHelpers.get_store_param(client, model_settings) is True, (
        "Should respect explicitly set store=True"
    )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_propagates_request_id(monkeypatch) -> None:
    """The OpenAI request ID must reach `ModelResponse.request_id` on the non-streamed path.

    The OpenAI SDK records the `x-request-id` header on every parsed response object, so
    Chat Completions runs can expose the same debugging handle as Responses runs.
    """
    chat = _minimal_chat_completion()
    add_request_id(chat, "req_nonstreamed_123")

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    resp: ModelResponse = await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )

    assert resp.request_id == "req_nonstreamed_123"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_request_id_is_none_when_absent(monkeypatch) -> None:
    """Clients and test doubles that never set `_request_id` keep returning `None`."""
    chat = _minimal_chat_completion()

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    resp: ModelResponse = await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )

    assert resp.request_id is None


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_request_is_counted_when_provider_omits_usage(monkeypatch) -> None:
    """A completed call counts as one request even when the provider reports no usage.

    Some OpenAI-compatible providers and gateways return no `usage` block. Counting those as
    zero requests understates `Usage.requests`, which is documented as the number of requests
    made to the LLM API, and is inconsistent with the retry path, which already forces the
    successful attempt to count via `max(usage.requests, 1)`.
    """
    msg = ChatCompletionMessage(role="assistant", content="hello")
    chat = ChatCompletion(
        id="resp-id",
        created=0,
        model="fake",
        object="chat.completion",
        choices=[Choice(index=0, finish_reason="stop", message=msg)],
        usage=None,
    )

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    resp: ModelResponse = await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )

    assert resp.usage.requests == 1
    # Token counts stay at zero, since the provider genuinely did not report them.
    assert resp.usage.input_tokens == 0
    assert resp.usage.output_tokens == 0
    assert resp.usage.total_tokens == 0


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("with_usage", [True, False], ids=["usage", "no-usage"])
async def test_runner_counts_usage_for_truncated_empty_turn(with_usage: bool) -> None:
    """Exercise the Chat Completions wire response that carries usage on an empty turn."""
    payload = _minimal_chat_completion().model_dump()
    payload["choices"][0]["finish_reason"] = "length"
    payload["choices"][0]["message"]["content"] = None
    if with_usage:
        payload["usage"] = {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
            "completion_tokens_details": {"reasoning_tokens": 50},
        }

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=payload)

    async with AsyncOpenAI(
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        agent = Agent(name="test", model=OpenAIChatCompletionsModel("gpt-x", client))
        with pytest.raises(ModelBehaviorError, match="finish_reason='length'") as exc_info:
            await Runner.run(agent, "hi")

    assert exc_info.value.run_data is not None
    usage = exc_info.value.run_data.context_wrapper.usage
    assert (
        usage.requests,
        usage.input_tokens,
        usage.output_tokens,
        usage.total_tokens,
    ) == ((1, 100, 50, 150) if with_usage else (0, 0, 0, 0))
    assert usage.output_tokens_details.reasoning_tokens == (50 if with_usage else 0)
    assert [entry.total_tokens for entry in usage.request_usage_entries] == (
        [150] if with_usage else []
    )
