"""Run a synthetic two-turn workflow through the real Responses adapter, entirely offline."""

import asyncio
import json
from contextlib import closing
from typing import Any

import httpx
from openai import AsyncOpenAI
from openai.types.responses import Response
from split_secret_redactor import redactor
from turn_instructions import turn_instructions

from agents import (
    Agent,
    OpenAIResponsesModel,
    ResponseSpanData,
    RunConfig,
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
    events: list[dict[str, Any]] = [
        {
            "type": "response.output_text.delta",
            "item_id": "msg_reading",
            "output_index": 0,
            "content_index": 0,
            "delta": delta,
            "logprobs": [],
        }
        for delta in deltas
    ]
    events.append({"type": "response.completed", "response": response.model_dump(mode="json")})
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
        )
        instructions = turn_instructions({1: "Read the gauge."})
        agent = install_plugins(original, instructions, redactor, on_change=record)
        with closing(SQLiteSession("synthetic")) as session:
            result = Runner.run_streamed(
                agent,
                "What is the reading?",
                session=session,
                run_config=RunConfig(
                    call_model_input_filter=app_filter, trace_include_sensitive_data=False
                ),
            )
            client_chunks = [text async for text in result.stream_text()]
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

    wire = [body["instructions"] for body in requests]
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
    assert result.final_output == "Reading 21 C. DEMO-SECRET."
    assert history[-1]["role"] == "assistant"
    stored = history[-1]["content"][0]["text"]
    assert stored == "Reading 21 C. DEMO-SECRET."
    assert len(capture.traces) == 1
    assert capture.model_payloads == [{"has_input": False, "has_response": False}] * 2
    in_trace = "DEMO-SECRET" in json.dumps([capture.traces, capture.spans])
    assert not in_trace

    return {
        "request_bodies": requests,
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
