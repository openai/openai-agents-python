"""Follow split assistant text and refusals through the client, app, store and local traces."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from contextlib import closing
from typing import Any

import httpx2
from example_redactor import redact
from openai import AsyncOpenAI
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseRefusalDeltaEvent,
    ResponseTextDeltaEvent,
)

from agents import (
    Agent,
    ModelRefusalError,
    OpenAIResponsesModel,
    ResponseSpanData,
    RunConfig,
    Runner,
    Span,
    SQLiteSession,
    Trace,
    TracingProcessor,
    get_trace_processors,
    set_trace_processors,
)
from agents.items import TResponseStreamEvent

SECRET = "TICKET-42"


def provider_response(deltas: list[str], refusal: bool) -> httpx2.Response:
    """Send the same value in deltas, item.done and the completed response."""
    full = "".join(deltas)
    item = ResponseOutputMessage(
        id="msg_demo",
        role="assistant",
        type="message",
        status="completed",
        content=[
            ResponseOutputRefusal(type="refusal", refusal=full)
            if refusal
            else ResponseOutputText(type="output_text", text=full, annotations=[])
        ],
    )
    response = Response(
        id="resp_demo",
        created_at=0,
        model="demo",
        object="response",
        output=[item],
        parallel_tool_calls=False,
        tool_choice="none",
        tools=[],
        status="completed",
    )
    events: list[TResponseStreamEvent] = []
    for index, delta in enumerate(deltas):
        if refusal:
            events.append(
                ResponseRefusalDeltaEvent(
                    type="response.refusal.delta",
                    sequence_number=index,
                    delta=delta,
                    item_id=item.id,
                    output_index=0,
                    content_index=0,
                )
            )
        else:
            events.append(
                ResponseTextDeltaEvent(
                    type="response.output_text.delta",
                    sequence_number=index,
                    delta=delta,
                    item_id=item.id,
                    output_index=0,
                    content_index=0,
                    logprobs=[],
                )
            )
    events.append(
        ResponseOutputItemDoneEvent(
            type="response.output_item.done", sequence_number=len(events), item=item, output_index=0
        )
    )
    events.append(
        ResponseCompletedEvent(
            type="response.completed", sequence_number=len(events), response=response
        )
    )
    body = "".join(f"event: {e.type}\ndata: {e.model_dump_json()}\n\n" for e in events)
    return httpx2.Response(200, content=body, headers={"content-type": "text/event-stream"})


class LocalTrace(TracingProcessor):
    def __init__(self) -> None:
        self.records: list[dict[str, Any] | None] = []
        self.model_io: list[dict[str, Any]] = []

    def on_span_end(self, span: Span[Any]) -> None:
        self.records.append(span.export())
        # A processor can see input and response fields that span.export() omits.
        data = span.span_data
        if isinstance(data, ResponseSpanData):
            self.model_io.append({"input": data.input, "response": data.response})

    def on_trace_end(self, trace: Trace) -> None:
        self.records.append(trace.export())

    def on_span_start(self, span: Span[Any]) -> None:
        pass

    def on_trace_start(self, trace: Trace) -> None:
        pass

    def force_flush(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


async def deliver(*, refusal: bool) -> dict[str, Any]:
    deltas = ["Cannot share TIC" if refusal else "See TIC", "KET-", "42."]
    expected = "".join(deltas).replace(SECRET, "[redacted]")

    async def provider(request: httpx2.Request) -> httpx2.Response:
        assert json.loads(request.content)["stream"]
        return provider_response(deltas, refusal)

    def recover(data: Any) -> str:
        # Apps can surface a refusal as text while still recognizing the error.
        assert isinstance(data.error, ModelRefusalError)
        assert data.error.refusal == expected
        return data.error.refusal

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider)),
    ) as client:
        model = OpenAIResponsesModel(model="demo", openai_client=client)
        agent = Agent(name="Support", model=model, plugins=[redact(SECRET)])
        with closing(SQLiteSession("demo")) as session:
            # The plugin requests payload-free model spans even with this app setting.
            result = Runner.run_streamed(
                agent,
                "Which ticket?",
                session=session,
                error_handlers={"model_refusal": recover},
                run_config=RunConfig(trace_include_sensitive_data=True),
            )
            chunks = []
            events: list[Mapping[str, Any]] = []
            async for event in result.stream_events():
                if event.type == "raw_response_event":
                    events.append(event.data.model_dump(exclude_none=True))
                    if isinstance(event.data, (ResponseTextDeltaEvent, ResponseRefusalDeltaEvent)):
                        chunks.append(event.data.delta)
                elif event.type == "run_item_stream_event":
                    events.append(event.item.to_input_item())
            stored = await session.get_items()

    assert chunks == [expected] and result.final_output == expected
    assert expected in str(stored)
    assert any(frame["type"] == "response.completed" for frame in events)
    app = {
        "final_output": result.final_output,
        "events": events,
        "raw_responses": [reply.to_input_items() for reply in result.raw_responses],
    }
    assert SECRET not in json.dumps([app, chunks, stored])
    return {"provider_deltas": deltas, "client_chunks": chunks, "app": app, "store": stored}


async def main() -> None:
    trace = LocalTrace()
    previous = get_trace_processors()
    # This standalone process replaces the default exporter before starting either run.
    set_trace_processors([trace])
    try:
        text = await deliver(refusal=False)
        refusal = await deliver(refusal=True)
    finally:
        set_trace_processors(list(previous))

    assert trace.model_io == [{"input": None, "response": None}] * 2
    assert SECRET not in json.dumps(trace.records)
    report = {
        "text": text,
        "refusal": refusal,
        "trace_model_io": trace.model_io,
        "trace_exports": trace.records,
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
