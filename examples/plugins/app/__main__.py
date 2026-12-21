"""A synthetic app with a real Responses adapter and an in-memory HTTP transport."""

import asyncio
import json
from dataclasses import asdict, dataclass, field, replace
from importlib.metadata import entry_points

import httpx2
from harbor_redact import protect, redact
from northstar_turn import turn_instruction
from openai import AsyncOpenAI
from openai_agents_read_cache import Scope, read_cache

from agents import Agent, FunctionTool, OpenAIResponsesModel, RunConfig, Runner, SQLiteSession
from agents.plugins import PLUGIN_API_VERSION, ToolCall
from agents.testing import assistant_message, function_call
from agents.tracing import ResponseSpanData, TracingProcessor, set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

SECRET = "violet-42"
CHUNKS = ["Code: viol", "et-", "42."]
ANSWER = "".join(CHUNKS)


@dataclass(frozen=True)
class Account:
    tenant: str
    backend_calls: list[str] = field(default_factory=list)

    def scope(self) -> Scope | None:
        if self.tenant in {"red", "blue", "protected"}:
            return Scope(self.tenant, "reader:catalog-v1")
        return None

    async def read(self, sku: str) -> str:
        # Keep policy at the backend too. Removing the cache must not grant access.
        if self.scope() is None:
            raise PermissionError("Read access denied")
        self.backend_calls.append(sku)
        return f"item:{self.tenant}:{sku}"


class LocalTrace(TracingProcessor):
    """Observe the actual response span, not an inference from the SDK result."""

    def __init__(self):
        self.responses = []
        self.exports = []

    def on_span_end(self, span):
        data = span.span_data
        self.exports.append(span.export())
        if isinstance(data, ResponseSpanData):
            self.responses.append(data.response.output_text if data.response else None)

    def on_span_start(self, span):
        pass

    def on_trace_start(self, trace):
        pass

    def on_trace_end(self, trace):
        pass

    def shutdown(self):
        pass

    def force_flush(self):
        pass


def reply(turn: int) -> httpx2.Response:
    # ScriptedModel cannot capture a serialized HTTP request or a provider response span.
    output = (
        [function_call("lookup", {"sku": "S1"}, call_id=cid) for cid in ("c1", "c2")]
        if turn == 1
        else [assistant_message(ANSWER, item_id="msg")]
    )
    response = {
        "id": f"resp_demo_{turn}",
        "model": "synthetic",
        "object": "response",
        "status": "completed",
        "created_at": 123,
        "tools": [],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "output": [item.model_dump(exclude_none=True) for item in output],
    }
    events = []
    if turn == 2:
        for i, chunk in enumerate(CHUNKS):
            events.append(
                {
                    "type": "response.output_text.delta",
                    "sequence_number": i,
                    "item_id": "msg",
                    "delta": chunk,
                    "output_index": 0,
                    "content_index": 0,
                    "logprobs": [],
                }
            )
    events.append(
        {"type": "response.completed", "sequence_number": len(events), "response": response}
    )
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx2.Response(200, text=body, headers={"content-type": "text/event-stream"})


async def main():
    group = f"openai.agents.plugins.v{PLUGIN_API_VERSION}"
    print("Installed factories:", sorted(ep.name for ep in entry_points(group=group)))
    checks = []
    changes = []
    bodies = []
    trace = LocalTrace()
    # This stand-alone process replaces all exporters. No headers or credentials are recorded.
    local_provider = DefaultTraceProvider()
    local_provider.register_processor(trace)
    set_trace_provider(local_provider)

    def authorize(call: ToolCall) -> Scope | None:
        account = call.context
        checks.append((account.tenant, call.call_id))
        return account.scope()

    def provider(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return reply(len(bodies))

    # Install once. The cache has no dependency on the tool package or its implementation.
    reads: list[FunctionTool] = []
    config = RunConfig(
        plugins=[
            read_cache(reads, authorize=authorize, is_success=lambda s: s.startswith("item:")),
            turn_instruction("Include a receipt.", turn=2),
            redact(SECRET),
        ],
        on_plugin_change=changes.append,
        trace_include_sensitive_data=False,
    )
    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://synthetic.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False),
    ) as client:
        agent = Agent[Account](
            name="Catalog",
            instructions="Find a product.",
            model=OpenAIResponsesModel("synthetic", client),
        )
        # Install another author's unchanged tool later. Allow only this exact instance.
        from orchard_lookup import lookup

        agent.tools.append(lookup)
        reads.append(lookup)

        for tenant in ("red", "blue", "protected"):
            # A third run opts into buffering at the model boundary. Keep the cache and
            # request writer, replacing only the client-only filter.
            protected = tenant == "protected"
            active = (
                replace(config, plugins=[*config.plugins[:-1], protect(SECRET)])
                if protected
                else config
            )
            account = Account(tenant)
            session = SQLiteSession(tenant)
            try:
                result = Runner.run_streamed(
                    agent, "Compare S1 twice", context=account, run_config=active, session=session
                )
                # Forward only this iterator to the client. Raw events include full responses.
                client_chunks = [chunk async for chunk in result.stream_text()]
                history = await session.get_items()
            finally:
                session.close()
            stored = history[-1]["content"][0]["text"]
            reads = [
                item["output"]
                for item in bodies[1]["input"]
                if item.get("type") == "function_call_output"
            ]
            assert reads == [f"item:{tenant}:S1"] * 2
            assert account.backend_calls == ["S1"]
            assert sorted(set(checks)) == [(tenant, "c1"), (tenant, "c2")]
            assert [body["instructions"] for body in bodies] == [
                "Find a product.",
                "Find a product.\nInclude a receipt.",
            ]
            assert len(changes) == 1
            assert (changes[0].plugin, changes[0].turn, changes[0].field) == (
                "northstar-turn",
                2,
                "instructions",
            )
            assert "".join(client_chunks) == "Code: █."
            assert result.final_output == stored == ("Code: █." if protected else ANSWER)
            assert trace.responses == ([] if protected else [None, None])
            if protected:
                assert SECRET not in str((history, result.raw_responses, result.to_input_list()))
                assert trace.exports
            assert SECRET not in json.dumps(trace.exports)
            print(
                json.dumps(
                    {
                        "tenant": tenant,
                        "access_checks": checks,
                        "backend_calls": account.backend_calls,
                        "provider_bodies": bodies,
                        "change": asdict(changes[0]),
                        "provider_deltas": CHUNKS,
                        "client": client_chunks,
                        "app": result.final_output,
                        "store": stored,
                        "trace_response_text": trace.responses,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            checks.clear()
            changes.clear()
            bodies.clear()
            trace.responses.clear()
            trace.exports.clear()


if __name__ == "__main__":
    asyncio.run(main())
