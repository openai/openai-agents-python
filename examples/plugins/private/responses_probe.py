"""Run against installed packages. Model transport and trace processor stay in memory."""

import asyncio
import json
from contextlib import closing

import httpx2
from demo_redact import redact_assistant
from openai import AsyncOpenAI

from agents import Agent, ModelRefusalError, OpenAIResponsesModel, RunConfig, Runner, SQLiteSession
from agents.tracing import TracingProcessor, set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

PARTS = ["SYN", "THETIC-", "CODE997"]
PRIVATE = "".join(PARTS)
OUTPUT = "Try another " + PRIVATE + " request."
EXPECTED = "Try another [redacted] request."


class Recorder(TracingProcessor):
    def __init__(self):
        self.spans = []

    def on_span_end(self, span):
        if span.span_data.type == "response":
            assert span.span_data.response is None
        self.spans.append(span.export())

    def on_trace_end(self, trace):
        self.spans.append(trace.export())

    def on_trace_start(self, trace):
        pass

    def on_span_start(self, span):
        pass

    def shutdown(self):
        pass

    def force_flush(self):
        pass


def transport(refusal):
    def send(request):
        assert request.url.path == "/v1/responses"
        channel = "refusal" if refusal else "output_text"
        key = "refusal" if refusal else "text"
        content = {"type": channel, key: OUTPUT, "other_copy": OUTPUT}
        if not refusal:
            content.update(
                annotations=[], logprobs=[{"token": PRIVATE, "logprob": 0, "top_logprobs": []}]
            )
        msg = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [content],
            "other_copy": OUTPUT,
        }
        response = {
            "id": "resp_1",
            "object": "response",
            "model": "unit",
            "created_at": 1,
            "tools": [],
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "output": [msg],
            "status": "completed",
            "other_copy": OUTPUT,
        }
        if not json.loads(request.content).get("stream"):
            return httpx2.Response(200, json=response)
        events = []

        def event(kind, **data):
            payload = dict(type="response." + kind, sequence_number=len(events), **data)
            events.append(f"event: response.{kind}\ndata: {json.dumps(payload)}\n\n")

        event("created", response=response)
        event("output_item.added", output_index=0, item=msg)
        where = {"output_index": 0, "content_index": 0, "item_id": "msg_1"}
        event("content_part.added", **where, part=content)
        for delta in ["Try another ", *PARTS, " request."]:
            event(channel + ".delta", **where, delta=delta, logprobs=[])
        event(channel + ".done", **where, **{key: OUTPUT}, logprobs=[])
        event("content_part.done", **where, part=content)
        event("output_item.done", output_index=0, item=msg)
        event("completed", response=response, other_copy=OUTPUT)
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content="".join(events)
        )

    return httpx2.MockTransport(send)


async def probe(refusal, streamed):
    recorder = Recorder()
    provider = DefaultTraceProvider()
    provider.register_processor(recorder)
    set_trace_provider(provider)
    config = RunConfig(plugins=[redact_assistant(PRIVATE)], trace_include_sensitive_data=True)
    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://example.invalid/v1",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=transport(refusal)),
    ) as client:
        agent = Agent(name="test", model=OpenAIResponsesModel("unit", client))
        with closing(SQLiteSession("test")) as session:
            seen = []
            raw = []
            try:
                if streamed:
                    result = Runner.run_streamed(
                        agent, "status", run_config=config, session=session
                    )
                    async for event in result.stream_events():
                        if event.type == "raw_response_event":
                            raw.append(event.data.type)
                            seen.append(event.data.model_dump())
                        elif event.type == "run_item_stream_event":
                            seen.append(event.item.raw_item.model_dump())
                else:
                    result = await Runner.run(agent, "status", run_config=config, session=session)
                assert not refusal
                assert result.final_output == EXPECTED
                seen += [result.raw_responses, result.to_state().to_json(), result.to_input_list()]
            except ModelRefusalError as exc:
                assert refusal and exc.refusal == EXPECTED
                seen += [str(exc), exc.run_data]
            if streamed:
                assert raw == [
                    "response.refusal.delta" if refusal else "response.output_text.delta",
                    "response.completed",
                ], raw
                assert seen[0]["delta"] == EXPECTED
            stored = await session.get_items()
            if not refusal:
                assert EXPECTED in str(stored)
            assert any(s.get("span_data", {}).get("type") == "response" for s in recorder.spans)
            for destination in (seen, stored, recorder.spans):
                for part in PARTS:
                    assert part not in str(destination)
            print(
                json.dumps(
                    {
                        "refusal": refusal,
                        "stream": streamed,
                        "raw_events": raw,
                        "answer": EXPECTED,
                        "stored": stored,
                        "exported": len(recorder.spans),
                        "private_fragments": 0,
                    }
                )
            )


async def main():
    for refusal in (False, True):
        for stream in (False, True):
            await probe(refusal, stream)


if __name__ == "__main__":
    asyncio.run(main())
