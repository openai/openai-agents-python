"""Exercise terminal detection through the production OpenAI SSE parser and Runner."""

import json
import sys
import traceback
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI, AsyncStream
from openai.types.chat import ChatCompletionChunk
from openai.types.responses import ToolChoiceFunction

from agents import Agent, ModelRetrySettings, ModelSettings, RunConfig, Runner
from agents.decorators import tool
from agents.exceptions import AgentsException, ModelBehaviorError
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from tests.testing_processor import fetch_ordered_spans

pytestmark = [pytest.mark.asyncio, pytest.mark.allow_call_model_methods]


def _sse_body(delta: dict[str, Any] | None, finish_reason: str | None) -> bytes:
    # Mock only the HTTP transport: parsing and adapter finalization stay real.
    chunks = []
    if delta is not None:
        chunks.append({"index": 0, "delta": delta, "finish_reason": None})
    if finish_reason is not None:
        chunks.append({"index": 0, "delta": {}, "finish_reason": finish_reason})
    payloads = [
        {
            "id": "chatcmpl-synthetic",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "gpt-4o-mini",
            "choices": [choice],
        }
        for choice in chunks
    ]
    if finish_reason is not None:
        payloads.append(
            {
                "id": "chatcmpl-synthetic",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "gpt-4o-mini",
                "choices": [],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            }
        )
    body = "".join(f"data: {json.dumps(payload)}\n\n" for payload in payloads)
    return body.encode()


@pytest.mark.parametrize("live_stream", [False, True], ids=["buffered", "live"])
async def test_non_streaming_run_rejects_unexpected_sse(live_stream: bool) -> None:
    response = httpx2.Response(
        200,
        stream=httpx2.ByteStream(
            _sse_body({"content": "private response"}, "stop") + b"data: [DONE]\n\n"
        ),
        headers={"content-type": "text/event-stream"},
    )
    requests = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content).get("stream", False))
        return response

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.example/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler), trust_env=False),
    ) as client:
        agent = Agent(
            name="Synthetic",
            model=OpenAIChatCompletionsModel("provider-model", client),
            model_settings=ModelSettings(extra_args={"stream": True} if live_stream else None),
        )
        try:
            with pytest.raises(AttributeError) as exc:
                await Runner.run(agent, "hi", run_config=RunConfig(tracing_disabled=True))
            message = "'tuple' object has no attribute 'choices'"
            assert type(exc.value) is AttributeError
            assert str(exc.value) == message
            assert exc.value.args == (message,)
            assert exc.value.name == "choices"
            assert exc.value.obj is None
            assert exc.value.__cause__ is None
            assert exc.value.__context__ is None
            if sys.version_info >= (3, 11):
                (note,) = exc.value.__notes__
                assert "non-streaming Chat Completions" in note
                assert "ChatCompletion" in note
                assert "provider" in note.lower()
                assert "Runner.run_streamed()" in note
            else:
                assert not hasattr(exc.value, "__notes__")
            error = traceback.TracebackException.from_exception(exc.value, capture_locals=True)
            assert "private response" not in "".join(error.format())
            assert requests == [live_stream]
            assert response.is_closed
            assert response.is_stream_consumed is not live_stream
        finally:
            await response.aclose()


@pytest.mark.parametrize(
    ("retry_on", "expected_requests"),
    [
        (AttributeError, [False, False, True]),
        (ModelBehaviorError, [False, True]),
        (AgentsException, [False, True]),
    ],
)
async def test_non_streaming_sse_retry_and_caller_streamed_fallback(
    retry_on: type[Exception], expected_requests: list[bool]
) -> None:
    requests = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content).get("stream", False))
        return httpx2.Response(
            200,
            content=_sse_body({"content": "Answer"}, "stop") + b"data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.example/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler), trust_env=False),
    ) as client:
        agent = Agent(
            name="Synthetic",
            model=OpenAIChatCompletionsModel("provider-model", client),
            model_settings=ModelSettings(
                retry=ModelRetrySettings(
                    max_retries=1,
                    backoff={"initial_delay": 0},
                    policy=lambda context: isinstance(context.error, retry_on),
                ),
            ),
        )
        config = RunConfig(tracing_disabled=True)
        try:
            await Runner.run(agent, "hi", run_config=config)
        except AttributeError:
            result = Runner.run_streamed(agent, "hi", run_config=config)
            async for _ in result.stream_events():
                pass
            assert result.final_output == "Answer"

    assert requests == expected_requests


@pytest.mark.parametrize("tool_name", ["web_search", "mcp", "file_search"])
async def test_streamed_function_choice_named_like_a_hosted_tool(tool_name: str) -> None:
    # Exercise the request, placeholder events, and transport cleanup through the real runner.
    body = _sse_body({"content": "done"}, "stop") + b"data: [DONE]\n\n"
    response = httpx2.Response(
        200, stream=httpx2.ByteStream(body), headers={"content-type": "text/event-stream"}
    )
    requests = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return response

    @tool(name_override=tool_name)
    def lookup(query: str) -> str:
        return query

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.example/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler), trust_env=False),
    ) as client:
        agent = Agent(
            name="Synthetic",
            model=OpenAIChatCompletionsModel("provider-model", client),
            tools=[lookup],
            model_settings=ModelSettings(tool_choice=tool_name),
        )
        result = Runner.run_streamed(agent, "search", run_config=RunConfig(tracing_disabled=True))
        choices = [
            event.data.response.tool_choice
            async for event in result.stream_events()
            if event.type == "raw_response_event"
            and event.data.type in ("response.created", "response.completed")
        ]

    assert requests[0]["tool_choice"] == {"type": "function", "function": {"name": tool_name}}
    assert choices == [ToolChoiceFunction(type="function", name=tool_name)] * 2
    assert result.final_output == "done"
    assert response.is_closed


@pytest.mark.parametrize("buffered", [False, True])
@pytest.mark.parametrize(
    ("host", "output", "retry"),
    [
        ("api.openai.com", "text", False),
        ("api.openai.com", "tool", False),
        ("api.openai.com", "empty", False),
        ("eu.api.openai.com", "text", False),
        pytest.param("eu.api.openai.com", "tool", True, id="retry-to-regional-tool"),
    ],
)
async def test_official_stream_rejects_eof_before_terminal_choice(
    host: str, buffered: bool, output: str, retry: bool
) -> None:
    calls = []

    @tool
    def lookup() -> str:
        calls.append("lookup")
        return "result"

    delta = {
        "text": {"content": "The answer is "},
        "tool": {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call-synthetic",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"},
                }
            ]
        },
        "empty": None,
    }[output]
    initial_host = "provider.example" if retry else host
    hosts = []
    http_response = httpx2.Response(
        200,
        stream=httpx2.ByteStream(_sse_body(delta, None)),
        headers={"content-type": "text/event-stream"},
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        hosts.append(request.url.host)
        if retry and len(hosts) == 1:
            client.base_url = f"https://{host}/v1"
            return httpx2.Response(429, headers={"retry-after-ms": "1"})
        if host == "eu.api.openai.com":
            # Reconfigure the shared client after dispatch but before headers arrive.
            client.base_url = "https://provider.example/v1"
        return http_response

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url=f"https://{initial_host}/v1",
        max_retries=1,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler), trust_env=False),
    ) as client:
        agent = Agent(
            name="Synthetic",
            tools=[lookup],
            tool_use_behavior="stop_on_first_tool",
            model=OpenAIChatCompletionsModel(
                "gpt-4o-mini", client, buffer_streamed_tool_calls=buffered
            ),
        )
        result = Runner.run_streamed(
            agent, "Answer", run_config=RunConfig(trace_include_sensitive_data=False)
        )
        raw_types = []
        with pytest.raises(ModelBehaviorError, match="before receiving a finish_reason"):
            async for event in result.stream_events():
                if event.type == "raw_response_event":
                    raw_types.append(event.data.type)

    assert hosts == ([initial_host, host] if retry else [host])
    assert "response.completed" not in raw_types
    assert "response.output_item.done" not in raw_types
    assert result.final_output is None
    assert calls == []
    assert http_response.is_closed
    generation = next(span for span in fetch_ordered_spans() if span.span_data.type == "generation")
    assert generation.span_data.usage is not None
    assert generation.span_data.usage["requests"] == 1
    assert generation.span_data.usage["total_tokens"] == 0


@pytest.mark.parametrize(
    ("host", "stream_options"),
    [
        ("eu.api.openai.com", None),
        ("us.api.openai.com", None),
        ("eu.api.openai.com", {"include_usage": True, "include_obfuscation": False}),
    ],
)
async def test_regional_stream_request_defaults(
    host: str, stream_options: dict[str, bool] | None
) -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(
            200,
            content=_sse_body({"content": "Answer"}, "stop") + b"data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url=f"https://{host}/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler), trust_env=False),
    ) as client:
        result = Runner.run_streamed(
            Agent(
                name="Synthetic",
                model=OpenAIChatCompletionsModel("o4-mini", client),
                model_settings=ModelSettings(
                    max_tokens=256,
                    extra_args={"stream_options": stream_options} if stream_options else None,
                ),
            ),
            "Answer",
            run_config=RunConfig(tracing_disabled=True),
        )
        async for _ in result.stream_events():
            pass

    [body] = requests
    assert body["max_completion_tokens"] == 256
    assert "max_tokens" not in body
    assert body["stream_options"] == (stream_options or {"include_usage": True})
    assert body["prompt_cache_key"].startswith("agents-sdk:run:")
    assert "store" not in body
    assert result.context_wrapper.usage.total_tokens == 5


@pytest.mark.parametrize("buffered", [False, True])
@pytest.mark.parametrize("finish_reason", ["stop", "length"])
async def test_official_stream_accepts_terminal_choice_with_usage_trailer(
    buffered: bool, finish_reason: str
) -> None:
    body = _sse_body({"content": "Answer"}, finish_reason) + b"data: [DONE]\n\n"
    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://api.openai.com/v1",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda request: httpx2.Response(
                    200, content=body, headers={"content-type": "text/event-stream"}
                )
            ),
            trust_env=False,
        ),
    ) as client:
        result = Runner.run_streamed(
            Agent(
                name="Synthetic",
                model=OpenAIChatCompletionsModel(
                    "gpt-4o-mini", client, buffer_streamed_tool_calls=buffered
                ),
                model_settings=ModelSettings(preserve_raw_usage=True),
            ),
            "Answer",
            run_config=RunConfig(tracing_disabled=True),
        )
        events = [event async for event in result.stream_events()]

    assert result.final_output == "Answer"
    assert (
        sum(
            event.type == "raw_response_event" and event.data.type == "response.completed"
            for event in events
        )
        == 1
    )
    assert result.context_wrapper.usage.total_tokens == 5


@pytest.mark.parametrize(
    ("route", "buffered"),
    [("direct", False), ("direct", True), ("retry", False), ("redirect", False)],
)
async def test_third_party_stream_preserves_eof_completion(buffered: bool, route: str) -> None:
    body = _sse_body({"content": "Answer"}, None)
    regional = "https://eu.api.openai.com/v1"
    compatible = "https://provider.example/v1"
    hosts = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        hosts.append(request.url.host)
        if len(hosts) == 1 and route == "retry":
            client.base_url = compatible
            return httpx2.Response(429, headers={"retry-after-ms": "1"})
        if len(hosts) == 1 and route == "redirect":
            return httpx2.Response(307, headers={"location": f"{compatible}/chat/completions"})
        client.base_url = regional
        return httpx2.Response(200, content=body, headers={"content-type": "text/event-stream"})

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url=compatible if route == "direct" else regional,
        max_retries=1,
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler), trust_env=False, follow_redirects=True
        ),
    ) as client:
        result = Runner.run_streamed(
            Agent(
                name="Synthetic",
                model=OpenAIChatCompletionsModel(
                    "provider-model", client, buffer_streamed_tool_calls=buffered
                ),
            ),
            "Answer",
            run_config=RunConfig(tracing_disabled=True),
        )
        async for _ in result.stream_events():
            pass

    assert hosts == (
        ["provider.example"] if route == "direct" else ["eu.api.openai.com", "provider.example"]
    )
    assert result.final_output == "Answer"


@pytest.mark.parametrize("regional", [True, False], ids=["bare-regional", "compatible-no-request"])
async def test_stream_without_response_url_uses_dispatch_endpoint(
    regional: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    official = "https://eu.api.openai.com/v1"
    compatible = "https://provider.example/v1"

    # Custom clients can return a bare iterator or a response without a bound HTTP request.
    async def create(**kwargs: Any) -> AsyncIterator[ChatCompletionChunk]:
        client.base_url = compatible if regional else official
        stream = AsyncStream[ChatCompletionChunk](
            cast_to=ChatCompletionChunk,
            response=httpx2.Response(
                200,
                content=_sse_body({"content": "Answer"}, None),
                headers={"content-type": "text/event-stream"},
            ),
            client=client,
        )
        return aiter(stream) if regional else stream

    async with AsyncOpenAI(
        api_key="synthetic", base_url=official if regional else compatible
    ) as client:
        monkeypatch.setattr(client.chat.completions, "create", create)
        result = Runner.run_streamed(
            Agent(name="Synthetic", model=OpenAIChatCompletionsModel("gpt-4o-mini", client)),
            "Answer",
            run_config=RunConfig(tracing_disabled=True),
        )
        if regional:
            with pytest.raises(ModelBehaviorError, match="before receiving a finish_reason"):
                async for _ in result.stream_events():
                    pass
        else:
            async for _ in result.stream_events():
                pass
            assert result.final_output == "Answer"


@pytest.mark.parametrize("buffered", [False, True])
async def test_official_stream_executes_tool_after_terminal_choice(buffered: bool) -> None:
    calls = []

    @tool
    def lookup() -> str:
        calls.append("lookup")
        return "result"

    body = (
        _sse_body(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call-synthetic",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": "{}"},
                    }
                ]
            },
            "tool_calls",
        )
        + b"data: [DONE]\n\n"
    )
    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://api.openai.com/v1",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda request: httpx2.Response(
                    200, content=body, headers={"content-type": "text/event-stream"}
                )
            ),
            trust_env=False,
        ),
    ) as client:
        result = Runner.run_streamed(
            Agent(
                name="Synthetic",
                tools=[lookup],
                tool_use_behavior="stop_on_first_tool",
                model=OpenAIChatCompletionsModel(
                    "gpt-4o-mini", client, buffer_streamed_tool_calls=buffered
                ),
            ),
            "Answer",
            run_config=RunConfig(tracing_disabled=True),
        )
        async for _ in result.stream_events():
            pass

    assert calls == ["lookup"]
    assert result.final_output == "result"
    assert result.context_wrapper.usage.total_tokens == 5
