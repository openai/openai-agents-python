"""Synthetic provider and in-memory trace collection for the installed app."""

import json
from typing import Any, Literal

import httpx2
from openai import AsyncOpenAI

from agents.tracing import TracingProcessor, set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

CHUNKS = ["Ticket: SY", "NTH-", "42. Ready."]
SECRET = "SYNTH-42"


def synthetic_client(
    bodies: list[dict[str, Any]], *, assistant_field: Literal["content", "refusal"] | None = None
) -> AsyncOpenAI:
    # Capture the serialized request after provider conversion. Never record headers.
    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/chat/completions"
        bodies.append(json.loads(request.content))
        turn = len(bodies)
        if assistant_field is not None:
            deltas = [{assistant_field: chunk} for chunk in CHUNKS]
            finish = "stop"
        elif turn <= 2:
            call = {
                "index": 0,
                "id": f"call_{turn}",
                "type": "function",
                "function": {"name": "lookup", "arguments": '{"key":"42"}'},
            }
            deltas = [{"role": "assistant", "tool_calls": [call]}]
            finish = "tool_calls"
        else:
            deltas = [{"content": chunk} for chunk in CHUNKS]
            finish = "stop"

        events = []
        for delta in [*deltas, {}]:
            choice = {"index": 0, "delta": delta, "finish_reason": None if delta else finish}
            event = {
                "id": f"chatcmpl-{turn}",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "synthetic",
                "choices": [choice],
            }
            events.append(f"data: {json.dumps(event)}\n\n")
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content="".join(events) + "data: [DONE]\n\n",
        )

    return AsyncOpenAI(
        api_key="synthetic-placeholder",
        base_url="https://example.invalid/v1",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )


class Recorder(TracingProcessor):
    def __init__(self):
        self.records = []

    def on_span_end(self, span):
        self.records.append(span.export())

    def on_trace_end(self, trace):
        self.records.append(trace.export())

    def on_trace_start(self, trace):
        pass

    def on_span_start(self, span):
        pass

    def shutdown(self):
        pass

    def force_flush(self):
        pass


def local_recorder() -> Recorder:
    """Install only a local processor in this dedicated example process."""
    recorder = Recorder()
    provider = DefaultTraceProvider()
    provider.register_processor(recorder)
    set_trace_provider(provider)
    return recorder
