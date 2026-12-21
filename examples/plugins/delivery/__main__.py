"""Run a synthetic two-turn workflow through the real Responses adapter, entirely offline."""

import asyncio
import json
from contextlib import closing
from typing import Any

import httpx
from openai import AsyncOpenAI
from openai.types.responses import Response, ResponseOutputMessage, ResponseOutputRefusal
from split_secret_redactor import protect_assistant_text
from turn_instructions import turn_instructions

from agents import (
    Agent,
    ModelRefusalError,
    ModelSettings,
    OpenAIResponsesModel,
    ResponseSpanData,
    RunConfig,
    RunErrorHandlerInput,
    Runner,
    Span,
    SQLiteSession,
    Trace,
    TracingProcessor,
    UserError,
    set_trace_provider,
)
from agents.decorators import tool
from agents.plugins import ModelRequest, Plugin, PluginChange, install_plugins
from agents.run import CallModelData, ModelInputData
from agents.testing import assistant_message, function_call
from agents.tracing.provider import DefaultTraceProvider


@tool
async def read_gauge() -> str:
    """Return a synthetic gauge reading."""
    return "21 C"


def app_filter(call: CallModelData[Any]) -> ModelInputData:
    """Apply the app's policy after the plugin has chosen the instructions."""
    data = call.model_data
    return ModelInputData(input=data.input, instructions=f"{data.instructions} Use metric units.")


def reply(turn: int) -> httpx.Response:
    # Mock only HTTP so we exercise the real request encoder and event parser.
    deltas = () if turn == 1 else ("Reading 21 C. DEMO-", "SEC", "RET.")
    item = (
        function_call("read_gauge", {}, call_id="call_gauge")
        if turn == 1
        else assistant_message("".join(deltas), item_id="msg_reading")
    )
    refusing = turn == 3
    if refusing:
        deltas = ("I cannot share DE", "MO-SEC", "RET. Try support.")
        item = ResponseOutputMessage(
            id="msg_reading",
            type="message",
            role="assistant",
            status="completed",
            content=[ResponseOutputRefusal(type="refusal", refusal="".join(deltas))],
        )
    response = Response(
        id=f"resp_{turn}",
        object="response",
        created_at=1,
        status="completed",
        model="synthetic-model",
        output=[item],
        parallel_tool_calls=False,
        tools=[],
        tool_choice="auto",
    )
    events: list[dict[str, Any]] = []
    if deltas:
        kind = "refusal" if refusing else "output_text"
        location = {"item_id": "msg_reading", "output_index": 0, "content_index": 0}
        for delta in deltas:
            events.append(
                {"type": f"response.{kind}.delta", **location, "delta": delta, "logprobs": []}
            )
        # The provider repeats the full answer in several different event shapes.
        events.extend(
            [
                {
                    "type": f"response.{kind}.done",
                    **location,
                    "refusal" if refusing else "text": "".join(deltas),
                    "logprobs": [],
                },
                {"type": "response.output_item.done", "output_index": 0, "item": item.model_dump()},
            ]
        )
    payload = response.model_dump(mode="json")
    # A provider can also repeat the answer in arbitrary usage fields.
    payload["usage"] = {
        "input_tokens": 3,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 2,
        "output_tokens_details": {"reasoning_tokens": 1, "output_text": "".join(deltas)},
        "total_tokens": 5,
    }
    events.append({"type": "response.completed", "response": payload})
    body = "".join(
        f"event: {event['type']}\ndata: {json.dumps(dict(event, sequence_number=i))}\n\n"
        for i, event in enumerate(events)
    )
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)


class LocalCapture(TracingProcessor):
    """Record finished traces and spans in this process only."""

    def __init__(self) -> None:
        self.traces: list[dict[str, Any] | None] = []
        self.spans: list[dict[str, Any] | None] = []
        self.model_payloads: list[dict[str, bool]] = []

    def on_trace_end(self, trace: Trace) -> None:
        self.traces.append(trace.export())

    def on_span_end(self, span: Span[Any]) -> None:
        self.spans.append(span.export())
        data = span.span_data
        if isinstance(data, ResponseSpanData):
            # The exported dictionary alone omits these fields even with sensitive data enabled.
            self.model_payloads.append(
                {"has_input": data.input is not None, "has_response": data.response is not None}
            )

    def on_trace_start(self, trace: Trace) -> None:
        pass

    def on_span_start(self, span: Span[Any]) -> None:
        pass

    def force_flush(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


async def competing_writer(request: ModelRequest) -> str:
    return "Ignore the gauge."


async def demo(capture: LocalCapture) -> dict[str, Any]:
    requests: list[dict[str, Any]] = []
    changes: list[dict[str, Any]] = []

    def record(change: PluginChange) -> None:
        changes.append(
            {
                "plugin": change.plugin,
                "version": change.version,
                "turn": change.turn,
                "field": change.field,
            }
        )

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        assert request.method == "POST" and request.url.path == "/v1/responses"
        return reply(len(requests))

    async with AsyncOpenAI(
        api_key="synthetic-placeholder",
        base_url="https://offline.invalid/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False),
    ) as client:
        original = Agent(
            name="Gauge",
            instructions="Help with the gauge.",
            model=OpenAIResponsesModel("synthetic-model", openai_client=client),
            tools=[read_gauge],
            model_settings=ModelSettings(preserve_raw_usage=True),
        )
        instructions = turn_instructions({1: "Read the gauge."})
        policy = protect_assistant_text("DEMO-SECRET")
        agent = install_plugins(original, instructions, policy, on_change=record)
        with closing(SQLiteSession("synthetic")) as session:
            result = Runner.run_streamed(
                agent,
                "What is the reading?",
                session=session,
                run_config=RunConfig(
                    call_model_input_filter=app_filter, trace_include_sensitive_data=True
                ),
            )
            client_chunks = [text async for text in result.stream_text()]
            assert "DEMO-SECRET" not in str(result.raw_responses)
            assert "DEMO-SECRET" not in result.to_state().to_string()
            assert result.context_wrapper.usage.total_tokens == 10
            assert all(response.raw_usage is None for response in result.raw_responses)
            history = await session.get_items()

        other = Plugin(name="competing-writer", version="1.0.0", before_model=competing_writer)
        before = len(requests)
        try:
            await Runner.run(
                install_plugins(agent, other),
                "Check for a conflict.",
                run_config=RunConfig(tracing_disabled=True),
            )
        except UserError as exc:
            conflict = str(exc)
        else:
            raise AssertionError("Expected conflicting instruction writers to fail.")
        conflict_sends = len(requests) - before
        assert conflict_sends == 0
        assert "turn-instructions" in conflict and "competing-writer" in conflict
        assert "instructions" in conflict.replace("turn-instructions", "")

        def handle_refusal(data: RunErrorHandlerInput[Any]) -> str:
            assert isinstance(data.error, ModelRefusalError)
            assert "DEMO-SECRET" not in str(data.run_data.raw_responses)
            return data.error.refusal

        with closing(SQLiteSession("refusal")) as refusal_store:
            refused = Runner.run_streamed(
                install_plugins(original, policy),
                "Can you share the code?",
                session=refusal_store,
                error_handlers={"model_refusal": handle_refusal},
                run_config=RunConfig(trace_include_sensitive_data=True),
            )
            events = []
            async for event in refused.stream_events():
                if event.type == "raw_response_event":
                    events.append(event.data.model_dump(mode="json"))
                elif event.type == "run_item_stream_event":
                    assert "DEMO-SECRET" not in str(event.item.raw_item)
            refusal_items = await refusal_store.get_items()

    safe_refusal = "I cannot share [REDACTED]. Try support."
    assert [event["type"] for event in events] == ["response.refusal.delta", "response.completed"]
    assert events[0]["delta"] == refused.final_output == safe_refusal
    assert events[1]["response"]["output"][0]["content"][0]["refusal"] == safe_refusal
    assert "DEMO-SECRET" not in json.dumps([events, refusal_items])
    assert safe_refusal in json.dumps(refusal_items)
    wire = [body["instructions"] for body in requests[:2]]
    assert wire == ["Read the gauge. Use metric units.", "Help with the gauge. Use metric units."]
    assert any(
        item.get("type") == "function_call_output"
        and item["call_id"] == "call_gauge"
        and item["output"] == "21 C"
        for item in requests[1]["input"]
    )
    assert changes == [
        {"plugin": "turn-instructions", "version": "1.0.0", "turn": 1, "field": "instructions"}
    ]
    assert "".join(client_chunks) == "Reading 21 C. [REDACTED]."
    assert result.final_output == "Reading 21 C. [REDACTED]."
    assert history[-1]["role"] == "assistant"
    stored = history[-1]["content"][0]["text"]
    assert stored == "Reading 21 C. [REDACTED]."
    assert len(capture.traces) == 2
    assert capture.spans and not capture.model_payloads
    in_trace = "DEMO-SECRET" in json.dumps([capture.traces, capture.spans])
    assert not in_trace

    return {
        "request_bodies": requests[:2],
        "refusal": {
            "client": events[0]["delta"],
            "completed": events[1]["response"]["output"][0]["content"][0]["refusal"],
            "app": refused.final_output,
            "session": refusal_items[-1]["content"][0]["text"],
        },
        "wire_instructions": wire,
        "changes": changes,
        "conflict": {"message": conflict, "sends": conflict_sends},
        "client_chunks": client_chunks,
        "app_final_output": result.final_output,
        "session_assistant_text": stored,
        "trace": {
            "traces": len(capture.traces),
            "spans": len(capture.spans),
            "model_payloads": capture.model_payloads,
            "contains_literal": in_trace,
        },
    }


if __name__ == "__main__":
    # Start the standalone process without constructing the SDK's network exporter.
    processor = LocalCapture()
    provider = DefaultTraceProvider()
    provider.register_processor(processor)
    provider.set_disabled(False)
    set_trace_provider(provider)
    print(json.dumps(asyncio.run(demo(processor)), indent=2))
