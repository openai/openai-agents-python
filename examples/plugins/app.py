"""Run this synthetic app with verify.sh after installing the candidate wheels."""

import json
from contextlib import closing
from dataclasses import asdict, dataclass
from importlib.metadata import entry_points, version

from demo_lookup import lookup_tool
from demo_redact import redact
from fixtures import CHUNKS, SECRET, local_recorder, synthetic_client
from openai_agents_read_cache import ReadScope, read_cache

from agents import (
    Agent,
    OpenAIChatCompletionsModel,
    RunConfig,
    Runner,
    SQLiteSession,
    ToolGuardrailFunctionOutput,
)
from agents.decorators import tool_input_guardrail, tool_output_guardrail
from agents.plugins import PLUGIN_API_VERSION, Plugin, PluginError
from agents.testing import ScriptedModel, assistant_message, function_call


@dataclass(frozen=True)
class Access:
    tenant: str
    permission: str = "reader"
    allowed: bool = True
    ask: bool = False
    mask: bool = False


@tool_input_guardrail
def authorize(data):
    if data.context.context.allowed:
        return ToolGuardrailFunctionOutput.allow()
    return ToolGuardrailFunctionOutput.reject_content("denied")


@tool_output_guardrail
def check_output(data):
    if data.context.context.mask:
        return ToolGuardrailFunctionOutput.reject_content("hidden")
    return ToolGuardrailFunctionOutput.allow()


async def needs_approval(ctx, args, call_id):
    return ctx.context.ask


def install(agent, read):
    # Select by the live tool object. Never accept a tenant, role or policy from the model.
    def select(ctx, call):
        if call.tool is lookup:
            return ReadScope(ctx.context.tenant, ctx.context.permission, revision="catalog-v1")
        return None

    cache = read_cache(select, is_success=lambda text: text.startswith("record/"))
    lookup = lookup_tool(
        read, authorize=authorize, check_output=check_output, needs_approval=needs_approval
    )
    return agent.clone(tools=[*agent.tools, lookup]), cache


async def read_once(agent, cache, access):
    model = ScriptedModel(
        [[function_call("lookup", {"key": "42"}, call_id="new")], [assistant_message("done")]]
    )
    result = await Runner.run(
        agent.clone(model=model),
        "read",
        context=access,
        run_config=RunConfig(plugins=[cache], tracing_disabled=True),
    )
    if access.ask:
        assert len(result.interruptions) == 1 and len(model.calls) == 1
        return "approval required"
    model.assert_complete()
    return model.calls[-1].input[-1]["output"]


async def main():
    # This process uses only a local recorder. No external trace exporter receives data.
    from demo_turn import instruct_on

    recorder = local_recorder()
    reads = []
    changes = []
    bodies = []

    async def read(access, key):
        value = f"record/{access.tenant}/{access.permission}/{key}"
        reads.append(value)
        return value

    async with synthetic_client(bodies) as client:
        agent = Agent(
            name="Support",
            instructions="Help.",
            model=OpenAIChatCompletionsModel("synthetic", client),
        )
        support, cache = install(agent, read)
        plugins = [cache, instruct_on(2, "Check status."), redact(SECRET)]
        assert all(plugin.api_version == PLUGIN_API_VERSION for plugin in plugins)
        config = RunConfig(
            plugins=plugins,
            on_plugin_change=changes.append,
            tool_name_collision_policy="error",
            trace_include_sensitive_data=False,
        )
        with closing(SQLiteSession("synthetic")) as session:
            stream = Runner.run_streamed(
                support, "status", context=Access("A"), session=session, run_config=config
            )
            # Send only these strings to the client. Never forward raw events or exceptions.
            client_chunks = [text async for text in stream.stream_text()]
            stored = (await session.get_items())[-1]["content"][0]["text"]

    assert reads == ["record/A/reader/42"]
    assert len(bodies) == 3
    tool_messages = [m for m in bodies[-1]["messages"] if m["role"] == "tool"]
    assert [m["content"] for m in tool_messages] == reads * 2
    assert [m["tool_call_id"] for m in tool_messages] == ["call_1", "call_2"]
    assert [body["messages"][0]["content"] for body in bodies] == [
        "Help.",
        "Help.\nCheck status.",
        "Help.",
    ]
    assert [(edit.turn, edit.field, edit.plugin) for edit in changes] == [
        (2, "instructions", "demo.turn")
    ]
    assert "".join(client_chunks) == "Ticket: [redacted]. Ready."
    assert stream.final_output == stored == "".join(CHUNKS)
    spans = [item["span_data"] for item in recorder.records if "span_data" in item]
    generations = [span for span in spans if span["type"] == "generation"]
    assert len(generations) == 3, (
        "Expected three local generation spans. Check OPENAI_AGENTS_DISABLE_TRACING."
    )
    assert all(span["input"] is None and span["output"] is None for span in generations)
    assert SECRET not in json.dumps(recorder.records)

    denied = await read_once(support, cache, Access("A", allowed=False))
    masked = await read_once(support, cache, Access("A", mask=True))
    paused = await read_once(support, cache, Access("A", ask=True))
    assert (denied, masked, paused) == ("denied", "hidden", "approval required")
    assert len(reads) == 1
    second = await read_once(support, cache, Access("B"))
    limited = await read_once(support, cache, Access("A", permission="limited"))
    assert (second, limited) == ("record/B/reader/42", "record/A/limited/42")
    assert reads == ["record/A/reader/42", second, limited]

    # A second author claims the same field on the same turn.
    other = Plugin(
        name="app.tone", version="1.0.0", before_model=instruct_on(1, "Warm.").before_model
    )
    untouched = ScriptedModel()
    try:
        await Runner.run(
            agent.clone(model=untouched),
            "status",
            run_config=RunConfig(plugins=[instruct_on(1, "Formal."), other], tracing_disabled=True),
        )
    except PluginError as exc:
        conflict = str(exc)
        assert all(name in conflict for name in ("demo.turn", "app.tone", "instructions"))
        assert not untouched.calls
    else:
        raise AssertionError("Expected conflicting model edits to stop the run")

    print(
        json.dumps(
            {
                "sdk": version("openai-agents"),
                "versions": {
                    name: version(name)
                    for name in (
                        "openai-agents-read-cache",
                        "demo-lookup",
                        "demo-turn",
                        "demo-redact",
                    )
                },
                "api": PLUGIN_API_VERSION,
                "installed": sorted(ep.value for ep in entry_points(group="agents.plugins")),
                "two_reads": [m["content"] for m in tool_messages],
                "backend_calls": reads,
                "warm_cache_policy": [denied, masked, paused],
                "provider_bodies": bodies,
                "changes": [asdict(edit) for edit in changes],
                "conflict": conflict,
                "provider_chunks": CHUNKS,
                "client_chunks": client_chunks,
                "app": stream.final_output,
                "store": stored,
                "trace": spans,
            },
            indent=2,
        )
    )
