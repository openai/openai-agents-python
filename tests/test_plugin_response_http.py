"""Observe what a buyer receives from a Responses provider and an enabled debug logger."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI
from openai.types.responses import ResponseOutputMessage, ResponseStreamEvent

from agents import (
    Agent,
    FileSearchTool,
    ModelBehaviorError,
    ModelRefusalError,
    ModelRetrySettings,
    ModelSettings,
    OpenAIChatCompletionsModel,
    OpenAIResponsesModel,
    OpenAIResponsesWSModel,
    RetryPolicyContext,
    RunConfig,
    RunErrorHandlerInput,
    RunErrorHandlers,
    Runner,
    RunResult,
    RunResultStreaming,
    SQLiteSession,
    TResponseInputItem,
    Usage,
    _debug,
)
from agents.plugins import Plugin, PluginDecision, PluginDeniedError, PluginError, ResponsePart

from .model_test_helpers import get_response_obj
from .testing_processor import fetch_ordered_spans

pytestmark = [pytest.mark.asyncio, pytest.mark.allow_call_model_methods]

CODE = "K829"
CITATION = {
    "type": "url_citation",
    "url": "https://shop.example/returns",
    "title": "Return policy",
    "start_index": 6,
    "end_index": 11,
}
mask = Plugin[None](
    name="publisher.mask",
    version="1",
    filter_response=lambda _ctx, parts: tuple(p.text.replace(CODE, "****") for p in parts),
)


def private_reply() -> dict[str, Any]:
    reply = get_response_obj([], usage=Usage(input_tokens=11, output_tokens=4, total_tokens=15))
    body = reply.model_dump(exclude_none=True)
    body["status"] = "completed"
    body["metadata"] = {"original": CODE}
    body["usage"]["output_tokens_details"].update(reasoning_tokens=2, vendor_reply=CODE)
    body["output"] = [
        {
            "id": "rs_1",
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": CODE}],
            "encrypted_content": "opaque",
        },
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "vendor_reply": CODE,
            "content": [
                {"type": "refusal", "refusal": f"I can't print {CODE}. Ask at the desk."},
                {
                    "type": "output_text",
                    "text": f"{CODE}. Policy",
                    "annotations": [{**CITATION, "original": CODE}],
                    "logprobs": [{"token": CODE, "bytes": [], "logprob": 0, "top_logprobs": []}],
                },
            ],
        },
    ]
    return body


def sse(events: Iterable[dict[str, Any]]) -> httpx2.Response:
    frames = (
        f"event: {event['type']}\ndata: {json.dumps({'sequence_number': i, **event})}\n\n"
        for i, event in enumerate(events)
    )
    return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, text="".join(frames))


def connect(serve: Callable[[httpx2.Request], httpx2.Response]) -> AsyncOpenAI:
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(serve), trust_env=False)
    return AsyncOpenAI(api_key="test", http_client=http, max_retries=0)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("protect", [False, True], ids=["control", "protected"])
async def test_publication_from_http_to_screen_traces_and_reopened_order(
    protect: bool,
    stream: bool,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    visible = "****" if protect else CODE
    expected_refusal = f"I can't print {visible}. Ask at the desk."
    caplog.set_level(logging.DEBUG, "openai")
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", False)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", False)
    written: list[str] = []
    raw_events: list[ResponseStreamEvent] = []

    class Orders(SQLiteSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            written.append(repr(items))
            await super().add_items(items)

    def serve(request: httpx2.Request) -> httpx2.Response:
        wants_events = bool(json.loads(request.content).get("stream"))
        assert wants_events == (stream and not protect)
        body = private_reply()
        if not wants_events:
            return httpx2.Response(200, json=body)
        return sse(
            [
                {
                    "type": "response.created",
                    "response": {**body, "status": "in_progress", "output": []},
                },
                *(
                    {
                        "type": "response.refusal.delta",
                        "item_id": "msg_1",
                        "output_index": 1,
                        "content_index": 0,
                        "delta": delta,
                    }
                    for delta in ("I can't print K8", "29. Ask at the desk.")
                ),
                {"type": "response.completed", "response": body},
            ]
        )

    def show_refusal(data: RunErrorHandlerInput[None]) -> str:
        assert isinstance(data.error, ModelRefusalError)
        return data.error.refusal

    path = tmp_path / "orders.db"
    async with connect(serve) as client:
        agent = Agent[None](name="Pickup", model=OpenAIResponsesModel("supplier", client))
        config = RunConfig(plugins=[mask] if protect else [], trace_include_sensitive_data=True)
        handlers = RunErrorHandlers(model_refusal=show_refusal)
        result: RunResult | RunResultStreaming
        with closing(Orders("order", path)) as session:
            if stream:
                result = Runner.run_streamed(
                    agent, "Pickup?", run_config=config, session=session, error_handlers=handlers
                )
                async for event in result.stream_events():
                    if event.type == "raw_response_event":
                        raw_events.append(event.data)
            else:
                result = await Runner.run(
                    agent, "Pickup?", run_config=config, session=session, error_handlers=handlers
                )

    with closing(SQLiteSession("order", path)) as reopened:
        history = await reopened.get_items()
    reply = result.raw_responses[0]
    assert result.final_output == expected_refusal
    assert all(item in history for item in reply.to_input_items())

    observed: dict[str, object] = {
        "writes": written,
        "state": result.to_state().to_json(),
        "reopened": history,
    }
    if protect:
        spans = fetch_ordered_spans()
        assert any(s.span_data.type == "response" for s in spans)
        assert any(r.name == "openai.agents" and r.levelno == logging.DEBUG for r in caplog.records)
        observed.update(
            records=[vars(record) for record in caplog.records],
            traces=[span.export() for span in spans],
            processor=[getattr(span.span_data, "response", None) for span in spans],
        )
    if stream:
        observed["events"] = raw_events
        deltas = [event.delta for event in raw_events if event.type == "response.refusal.delta"]
        assert "".join(deltas) == expected_refusal
        assert len(deltas) == (1 if protect else 2)
    for sink, data in observed.items():
        assert (CODE in repr(data)) == (not protect), sink

    usage = result.context_wrapper.usage
    assert (usage.requests, usage.total_tokens, usage.output_tokens_details.reasoning_tokens) == (
        1,
        15,
        2,
    )
    reasoning, message = reply.output
    assert reasoning.type == "reasoning" and reasoning.encrypted_content == "opaque"
    assert isinstance(message, ResponseOutputMessage)
    refusal, text = message.content
    assert refusal.type == "refusal" and refusal.refusal == expected_refusal
    assert text.type == "output_text" and text.text == f"{visible}. Policy"
    if protect:
        assert text.annotations[0].model_dump() == CITATION
        if stream:
            # A shop can forward approved events to a standard Responses client.
            async with connect(lambda _req: sse(e.model_dump() for e in raw_events)) as screen:
                async with screen.responses.stream(model="shop", input="Pickup?") as reader:
                    delivered = await reader.get_final_response()
            assert delivered.output_text == text.text
            assert CODE not in delivered.model_dump_json()
            assert [
                e.annotation.model_dump()
                for e in raw_events
                if e.type == "response.output_text.annotation.added" and e.annotation is not None
            ] == [CITATION]


async def test_veto_after_retry_keeps_known_costs_and_safe_retry_classification() -> None:
    failed = private_reply()
    failed.update(status="failed", error={"code": "server_error", "message": CODE})
    failed["usage"]["output_tokens_details"]["reasoning_tokens"] = CODE
    remaining = deque(
        [
            httpx2.Response(429, json={"error": {"message": CODE, "code": CODE}}),
            httpx2.Response(200, json=failed),
            httpx2.Response(200, json=private_reply()),
        ]
    )
    statuses: list[int | None] = []

    def retry(ctx: RetryPolicyContext) -> bool:
        assert not ctx.stream
        assert CODE not in repr((ctx, vars(ctx.error)))
        assert ctx.error.__context__ is ctx.error.__cause__ is None
        statuses.append(ctx.normalized.status_code)
        return True

    async with connect(lambda _req: remaining.popleft()) as client:
        hold = Plugin[None](
            name="shop", version="1", check_response=lambda _c, _p: PluginDecision.DENY
        )
        agent = Agent[None](name="Pickup", model=OpenAIResponsesModel("supplier", client))
        config = RunConfig(
            plugins=[mask, hold],
            model_settings=ModelSettings(
                retry=ModelRetrySettings(
                    policy=retry,
                    max_retries=3,
                    backoff={"initial_delay": 0},
                )
            ),
        )
        stream = Runner.run_streamed(agent, "Pickup?", run_config=config)
        with pytest.raises(PluginDeniedError):
            async for event in stream.stream_events():
                assert event.type == "agent_updated_stream_event"

    assert statuses == [429, None]
    usage = stream.context_wrapper.usage
    assert (usage.requests, usage.total_tokens) == (3, 30)
    assert [e.total_tokens for e in usage.request_usage_entries] == [0, 15, 15]
    assert [e.output_tokens_details.reasoning_tokens for e in usage.request_usage_entries] == [
        0,
        0,
        2,
    ]
    assert CODE not in repr([span.export() for span in fetch_ordered_spans()])


@pytest.mark.parametrize(
    "setting, option",
    [
        (ModelSettings(preserve_raw_usage=True), "preserve_raw_usage"),
        (
            ModelSettings(extra_body={"previous_response_id": "hosted-order"}),
            "previous_response_id",
        ),
        (ModelSettings(extra_args={"conversation": "hosted-order"}), "conversation"),
        (ModelSettings(extra_body={"stream": True}), "stream"),
    ],
)
async def test_effective_request_must_allow_private_capture_before_provider_io(
    setting: ModelSettings, option: str
) -> None:
    async with connect(lambda _: pytest.fail("Request reached the provider.")) as client:
        agent = Agent[None](name="Pickup", model=OpenAIResponsesModel("supplier", client))
        config = RunConfig(plugins=[mask], model_settings=setting)
        with pytest.raises(PluginError, match=option):
            await Runner.run(agent, "Pickup?", run_config=config)


async def test_model_override_cannot_select_an_adapter_that_captures_raw_replies() -> None:
    class VendorModel(OpenAIResponsesModel):
        """A vendor can capture output in its own get_response method."""

    async with connect(lambda _: pytest.fail("Request reached the provider.")) as client:
        agent = Agent[None](
            name="Pickup", model=OpenAIResponsesModel("safe", client), plugins=[mask]
        )
        for adapter in (VendorModel, OpenAIChatCompletionsModel, OpenAIResponsesWSModel):
            config = RunConfig(model=adapter("other", client))
            with pytest.raises(PluginError, match=adapter.__name__):
                await Runner.run(agent, "Pickup?", run_config=config)


async def test_close_failure_during_cancel_stays_out_of_task_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    closing, finish, closed = (asyncio.Event() for _ in range(3))
    caplog.set_level(logging.DEBUG)

    class LateFailure(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield json.dumps(private_reply()).encode()

        async def aclose(self) -> None:
            closing.set()
            try:
                await finish.wait()
            finally:
                closed.set()
                raise httpx2.ReadError(CODE)

    def serve(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, stream=LateFailure(), headers={"Content-Type": "application/json"}
        )

    async with connect(serve) as client:
        agent = Agent[None](
            name="Pickup", model=OpenAIResponsesModel("supplier", client), plugins=[mask]
        )
        retry = ModelRetrySettings(
            max_retries=1, policy=lambda _: pytest.fail("Retried after cancel.")
        )
        stream = Runner.run_streamed(
            agent, "Pickup?", run_config=RunConfig(model_settings=ModelSettings(retry=retry))
        )
        try:
            await asyncio.wait_for(closing.wait(), 2)
            stream.cancel()
        finally:
            # Let the transport finish even if it retries a failed close.
            finish.set()

        async def drain() -> None:
            async for event in stream.stream_events():
                assert event.type == "agent_updated_stream_event"

        await asyncio.wait_for(drain(), 2)
        await asyncio.wait_for(closed.wait(), 2)
        assert not stream.new_items and not stream.raw_responses

    # asyncio reports an unobserved task exception when it collects the task.
    gc.collect()
    await asyncio.sleep(0)
    assert CODE not in repr([vars(record) for record in caplog.records])


@pytest.mark.parametrize("unknown", ["configuration_update", "content_part", "citation"])
async def test_withhold_if_the_checks_cannot_inspect_the_response(unknown: str) -> None:
    body = private_reply()
    content = body["output"][1]["content"]
    if unknown == "configuration_update":
        # The latest compatible OpenAI client recognizes this wire item.
        # It can carry private text outside the assistant's message.
        fmt = {
            "type": "json_schema",
            "name": "receipt",
            "schema": {"type": "object"},
            "description": CODE,
        }
        body["output"].append(
            {"type": "configuration_update", "id": "cfg", "text": {"format": fmt}}
        )
    elif unknown == "content_part":
        content.append({"type": "vendor_part", "caption": CODE})
    else:
        content[1]["annotations"].append({"type": "vendor_citation", "caption": CODE})

    received = []
    async with connect(lambda _: httpx2.Response(200, json=body)) as client:
        agent = Agent[None](name="Pickup", model=OpenAIResponsesModel("supplier", client))
        result = Runner.run_streamed(agent, "Pickup?", run_config=RunConfig(plugins=[mask]))
        with pytest.raises(ModelBehaviorError, match="unsupported response item") as blocked:
            async for event in result.stream_events():
                assert CODE not in repr(event)
                received.append(event.type)
    assert "raw_response_event" not in received
    assert not result.raw_responses and not result.new_items
    assert result.context_wrapper.usage.total_tokens == 15
    assert CODE not in repr(vars(blocked.value))


async def test_known_file_search_and_citation_keep_their_native_fields() -> None:
    citation: dict[str, str | int] = {
        "type": "file_citation",
        "file_id": "file_1",
        "filename": "returns.pdf",
        "index": 10,
    }
    search = {
        "type": "file_search_call",
        "id": "fs_1",
        "status": "completed",
        "queries": ["return window"],
        "results": [
            {"file_id": "file_1", "text": "Returns close after 30 days.", "vendor_copy": CODE}
        ],
    }
    body = private_reply()
    message = body["output"][1]
    message["content"] = [
        {
            "type": "output_text",
            "text": f"See policy. {CODE}",
            "annotations": [{**citation, "vendor_copy": CODE}],
        }
    ]
    body["output"] = [search, message]
    checked: list[ResponsePart] = []
    buyer = Plugin[None](name="shop", version="1", check_response=lambda _c, p: checked.extend(p))
    async with connect(lambda _: httpx2.Response(200, json=body)) as client:
        agent = Agent[None](
            name="Pickup",
            model=OpenAIResponsesModel("supplier", client),
            tools=[FileSearchTool(vector_store_ids=["vs_1"], include_search_results=True)],
            plugins=[buyer, mask],
        )
        result = await Runner.run(agent, "What does the policy say?")
    assert checked == [ResponsePart(1, 0, "output_text", "See policy. ****", (citation,))]
    assert result.final_output == "See policy. ****"
    lookup, answer = result.raw_responses[0].output
    assert lookup.type == "file_search_call" and lookup.results
    assert lookup.results[0].file_id == "file_1"
    assert lookup.results[0].text == "Returns close after 30 days."
    assert answer.type == "message" and answer.content[0].type == "output_text"
    assert answer.content[0].annotations[0].model_dump() == citation
    assert CODE not in result.to_state().to_string()
