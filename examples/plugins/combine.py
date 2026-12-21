"""Install a cache first, add a third-party tool, then swap one plugin at a time."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from agents_tool_cache import ReadScope, cache_reads
from example_lookup import record_lookup
from example_redactor import redact
from example_turn_note import turn_note

from agents import (
    Agent,
    ModelPatch,
    Plugin,
    PluginConflictError,
    PluginContext,
    PluginEvent,
    PluginToolCall,
    RunConfig,
    Runner,
    ToolCallOutputItem,
)
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call


@dataclass(frozen=True)
class Caller:
    tenant: str
    permission: str


def echo(call: ModelCall) -> ModelStep:
    """Simulate a provider repeating the actual tool output."""
    return ModelStep(output=[assistant_message(call.input[-1]["output"])])


async def main() -> None:
    calls: list[tuple[str, str]] = []
    reads: list[dict[str, Any]] = []

    async def backend(caller: Caller, key: str) -> str:
        calls.append((caller.tenant, key))
        return f"{caller.tenant}/{key} TICKET-42"

    def scope(ctx: PluginContext[Caller], call: PluginToolCall) -> ReadScope | None:
        # The app grants reuse only for this exact tool and set of authorized readers.
        if call.matches(lookup):
            return ReadScope(lookup, ctx.context.tenant, ctx.context.permission)
        return None

    existing = Agent[Caller](name="Records", instructions="Read one record.")
    cache = cache_reads(scope)
    cached = existing.clone(plugins=[*existing.plugins, cache])

    # The tool's package only knows about the SDK and the app's backend.
    catalog = record_lookup(backend)
    (lookup,) = catalog.tools
    note = turn_note(1, "Use the lookup tool.")
    private = redact("TICKET-42")
    app = cached.clone(plugins=[*cached.plugins, catalog, note, private])

    async def read(agent: Agent[Caller], caller: Caller) -> str:
        model = ScriptedModel(
            [
                [function_call("lookup", {"key": "A"}, call_id=f"read_{len(reads)}")],
                ModelStep.respond(echo),
            ]
        )
        events: list[PluginEvent] = []
        config = RunConfig(model=model, tracing_disabled=True, on_plugin_event=events.append)
        pending = await Runner.run(agent, "Read A", context=caller, run_config=config)
        (question,) = pending.interruptions
        assert question.tool_name == "lookup"
        state = pending.to_state()
        # In production the app checks the authenticated caller and requested record here.
        if caller.permission == "read" and json.loads(question.arguments or "{}") == {"key": "A"}:
            state.approve(question)
        else:
            state.reject(question, rejection_message="denied")
        result = Runner.run_streamed(agent, state, context=caller, run_config=config)
        client = "".join([part async for part in result.stream_text()])
        (output,) = [
            item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)
        ]
        assert result.final_output == client == output.replace("TICKET-42", "[redacted]")
        assert model.calls[0].system_instructions == "Read one record.\nUse the lookup tool."
        assert model.calls[1].system_instructions == existing.instructions
        model.assert_complete()
        reads.append(
            {
                "caller": caller.tenant,
                "permission": caller.permission,
                "tool_result": output,
                "client": client,
                "cache": [event.action for event in events if event.plugin_name == cache.name],
                "backend_calls": len(calls),
            }
        )
        return output

    north = Caller("north", "read")
    assert await read(app, north) == "north/A TICKET-42"
    assert await read(app, north) == "north/A TICKET-42"
    assert calls == [("north", "A")]
    assert reads[1]["cache"] == ["replaced"]
    assert await read(app, Caller("south", "read")) == "south/A TICKET-42"
    assert calls == [("north", "A"), ("south", "A")]
    assert await read(app, Caller("north", "blocked")) == "denied"
    assert reads[-1]["cache"] == [] and len(calls) == 2

    # Remove the cache alone. The original installation remains warm.
    uncached = app.clone(plugins=[p for p in app.plugins if p is not cache])
    assert await read(uncached, north) == await read(app, north)
    assert len(calls) == 3
    assert not existing.plugins
    assert not cached.tools

    def writer(name: str) -> Plugin[Caller]:
        return Plugin(name=name, version="1", before_model=lambda *_: ModelPatch(instructions=name))

    conflict = app.clone(plugins=[*app.plugins, writer("billing"), writer("support")])
    untouched = ScriptedModel([])
    try:
        await Runner.run(
            conflict,
            "A",
            context=north,
            run_config=RunConfig(model=untouched, tracing_disabled=True),
        )
    except PluginConflictError as error:
        assert not untouched.calls
        print(json.dumps({"reads": reads, "conflict_before_provider": str(error)}, indent=2))
    else:
        raise AssertionError("Conflicting replacements should have stopped the request.")


if __name__ == "__main__":
    asyncio.run(main())
