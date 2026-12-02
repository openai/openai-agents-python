import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import httpx2
import pytest
from openai import APIConnectionError, AsyncOpenAI
from openai.types.responses import ResponseErrorEvent, ResponseFailedEvent, ResponseIncompleteEvent

from agents import (
    Agent,
    ModelBehaviorError,
    ModelRetrySettings,
    ModelSettings,
    OpenAIResponsesModel,
    RunConfig,
    Runner,
    Usage,
    retry_policies,
)
from agents.items import TResponseStreamEvent
from agents.testing import ModelCall, ModelStep, ScriptedModel

from .model_test_helpers import get_response_obj
from .testing_processor import fetch_ordered_spans


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["response.failed", "response.incomplete"])
@pytest.mark.parametrize("include_usage", [True, False], ids=["usage", "no-usage"])
@pytest.mark.parametrize("retry_first_attempt", [True, False], ids=["retry", "no-retry"])
async def test_streamed_terminal_failure_accounts_for_retry_attempts(
    event_type: str, include_usage: bool, retry_first_attempt: bool
) -> None:
    async def stream(
        _call: ModelCall,
    ) -> AsyncIterator[ResponseFailedEvent | ResponseIncompleteEvent]:
        response = get_response_obj(
            [], usage=Usage(input_tokens=10, output_tokens=5, total_tokens=15)
        )
        if not include_usage:
            response.usage = None
        if event_type == "response.failed":
            yield ResponseFailedEvent(type="response.failed", response=response, sequence_number=0)
        else:
            yield ResponseIncompleteEvent(
                type="response.incomplete", response=response, sequence_number=0
            )

    model = ScriptedModel()
    if retry_first_attempt:
        model.enqueue(APIConnectionError(request=httpx.Request("POST", "https://example.invalid")))
    model.enqueue(ModelStep.stream(stream))
    agent = Agent(
        name="test",
        model=model,
        model_settings=ModelSettings(
            retry=ModelRetrySettings(
                max_retries=1,
                policy=retry_policies.network_error(),
                backoff={"initial_delay": 0},
            )
        ),
    )
    result = Runner.run_streamed(agent, "test", run_config=RunConfig(tracing_disabled=True))

    with pytest.raises(ModelBehaviorError, match=event_type):
        async for _ in result.stream_events():
            pass

    assert len(model.calls) == (2 if retry_first_attempt else 1)
    usage = result.context_wrapper.usage
    assert usage.requests == (2 if retry_first_attempt else int(include_usage))
    assert len(usage.request_usage_entries) == usage.requests
    assert usage.input_tokens == (10 if include_usage else 0)
    assert usage.output_tokens == (5 if include_usage else 0)
    assert usage.total_tokens == (15 if include_usage else 0)
    if retry_first_attempt:
        assert usage.request_usage_entries[0].total_tokens == 0
        assert usage.request_usage_entries[1].total_tokens == (15 if include_usage else 0)


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings:UserWarning")
@pytest.mark.parametrize("raise_from_adapter", [False, True], ids=["event", "adapter-error"])
@pytest.mark.parametrize("tracing_disabled", [False, True], ids=["traced", "untraced"])
async def test_malformed_usage_preserves_stream_error(
    raise_from_adapter: bool, tracing_disabled: bool
) -> None:
    # Exercise the wire parser, which can retain an invalid nested count from a compatible endpoint.
    response = get_response_obj(
        [], usage=Usage(input_tokens=17, output_tokens=6, total_tokens=23)
    ).model_dump(mode="json")
    response["status"] = "failed"
    response["error"] = {"code": "server_error", "message": "provider diagnostic"}
    response["usage"]["output_tokens_details"]["reasoning_tokens"] = "invalid"
    event = {"type": "response.failed", "sequence_number": 0, "response": response}

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            text=f"event: response.failed\ndata: {json.dumps(event)}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    class RaisedFailure(OpenAIResponsesModel):
        async def stream_response(
            self, *args: Any, **kwargs: Any
        ) -> AsyncIterator[TResponseStreamEvent]:
            # Let the adapter raise its own error before the runner sees the failed event.
            async for item in super().stream_response(*args, **kwargs):
                if not isinstance(item, ResponseFailedEvent):
                    yield item

    async with AsyncOpenAI(
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        model_class = RaisedFailure if raise_from_adapter else OpenAIResponsesModel
        agent = Agent(name="test", model=model_class("gpt-x", client))
        result = Runner.run_streamed(
            agent, "hi", run_config=RunConfig(tracing_disabled=tracing_disabled)
        )
        with pytest.raises(ModelBehaviorError if raise_from_adapter else TypeError) as caught:
            async for _ in result.stream_events():
                pass

    assert caught.value.__context__ is None
    usage = result.context_wrapper.usage
    assert (usage.requests, usage.input_tokens, usage.output_tokens, usage.total_tokens) == (
        (0, 0, 0, 0) if raise_from_adapter else (1, 17, 6, 23)
    )
    assert usage.request_usage_entries == []

    spans = {}
    for span in fetch_ordered_spans():
        if span.span_data.type in ("task", "turn"):
            exported = span.export()
            assert exported
            spans[span.span_data.type] = exported["span_data"]["data"].get("usage")
    if tracing_disabled:
        assert spans == {}
    elif raise_from_adapter:
        assert spans == {"task": None, "turn": None}
    else:
        assert spans["task"]["requests"] == 1
        assert spans["task"]["total_tokens"] == 23
        for kind in ("task", "turn"):
            assert (spans[kind]["input_tokens"], spans[kind]["output_tokens"]) == (17, 6)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["transport", "error-event", "adapter-error"])
async def test_unreported_retry_does_not_add_usage_on_unrelated_error(ending: str) -> None:
    async def error_stream(_call: ModelCall) -> AsyncIterator[ResponseErrorEvent]:
        yield ResponseErrorEvent(
            type="error",
            code="invalid_request_error",
            message="bad request",
            param=None,
            sequence_number=0,
        )

    request = httpx.Request("POST", "https://example.invalid")
    model = ScriptedModel(
        [APIConnectionError(request=request), ModelBehaviorError("No reported usage")]
    )
    if ending == "transport":
        model.enqueue(APIConnectionError(request=request))
    elif ending == "error-event":
        model.enqueue(ModelStep.stream(error_stream))
    else:
        model.enqueue(ModelBehaviorError("Unrelated adapter error"))
    agent = Agent(
        name="test",
        model=model,
        model_settings=ModelSettings(
            retry=ModelRetrySettings(
                max_retries=2, policy=lambda ctx: True, backoff={"initial_delay": 0}
            )
        ),
    )
    result = Runner.run_streamed(agent, "test", run_config=RunConfig(tracing_disabled=True))
    with pytest.raises(APIConnectionError if ending == "transport" else ModelBehaviorError):
        async for _ in result.stream_events():
            pass

    assert len(model.calls) == 3
    assert result.context_wrapper.usage == Usage()
