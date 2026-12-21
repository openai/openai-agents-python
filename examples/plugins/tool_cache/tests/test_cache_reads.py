"""Exercise the packaged plugin through the SDK and an offline provider."""

import asyncio
from typing import Any

import pytest
from agents_tool_cache import ReadScope, cache_reads

from agents import (
    Agent,
    FunctionTool,
    Plugin,
    PluginError,
    RunConfig,
    RunContextWrapper,
    Runner,
    ToolCallOutputItem,
    ToolGuardrailFunctionOutput,
)
from agents.decorators import tool, tool_input_guardrail, tool_output_guardrail
from agents.testing import ScriptedModel, assistant_message, function_call

pytestmark = pytest.mark.asyncio


async def read(
    lookup: FunctionTool,
    cache: Plugin[Any],
    item: str = "A",
    *,
    tenant: str = "north",
    permission: str = "reader",
) -> Any:
    model = ScriptedModel([[function_call("lookup", {"item": item}, call_id="get")]])
    agent = Agent(
        name="Catalog",
        model=model,
        plugins=[cache],
        tools=[lookup],
        tool_use_behavior="stop_on_first_tool",
    )
    result = await Runner.run(
        agent, "Read", context=(tenant, permission), run_config=RunConfig(tracing_disabled=True)
    )
    model.assert_complete()
    return result.final_output


async def test_each_read_uses_the_app_scope_and_exact_tool() -> None:
    calls = 0

    def scope(ctx, call) -> ReadScope | None:
        return None if ctx.context[1] == "bypass" else ReadScope(lookup, *ctx.context)

    cache = cache_reads(scope)

    @tool
    async def lookup(ctx: RunContextWrapper[tuple[str, str]], item: str) -> str:
        nonlocal calls
        calls += 1
        tenant, permission = ctx.context
        return f"{tenant}/{permission}/{item}"

    @tool(name_override="lookup")
    async def other(item: str) -> str:
        return "different backend"

    assert await read(lookup, cache) == "north/reader/A"
    assert await read(lookup, cache) == "north/reader/A"
    assert calls == 1
    assert await read(lookup, cache, tenant="south") == "south/reader/A"
    assert await read(lookup, cache, permission="editor") == "north/editor/A"
    assert await read(lookup, cache, item="B") == "north/reader/B"
    assert await read(other, cache) == "different backend"
    assert calls == 4
    for _ in range(2):
        assert await read(lookup, cache, permission="bypass") == "north/bypass/A"
    assert calls == 6
    with pytest.raises(PluginError, match="openai.tool-cache") as exc:
        await read(lookup, cache, tenant="")
    assert isinstance(exc.value.__cause__, ValueError)
    assert calls == 6


async def test_same_turn_duplicates_and_warm_guardrails() -> None:
    calls = 0

    @tool_input_guardrail
    def check_input(data):
        if data.context.tool_call_id == "deny":
            return ToolGuardrailFunctionOutput.reject_content("denied")
        return ToolGuardrailFunctionOutput.allow()

    @tool_output_guardrail
    def check_output(data):
        if data.context.tool_call_id == "mask":
            return ToolGuardrailFunctionOutput.reject_content("masked")
        return ToolGuardrailFunctionOutput.allow()

    @tool(tool_input_guardrails=[check_input], tool_output_guardrails=[check_output])
    async def lookup() -> str:
        nonlocal calls
        calls += 1
        return "text"

    cache = cache_reads(lambda ctx, call: ReadScope(lookup, "north", "reader"))
    model = ScriptedModel(
        [
            [function_call("lookup", {}, call_id=i) for i in ("first", "second")],
            [function_call("lookup", {}, call_id=i) for i in ("deny", "mask")],
            [assistant_message("Done")],
        ]
    )
    agent = Agent(name="Catalog", model=model, tools=[lookup], plugins=[cache])
    run = await Runner.run(agent, "Read", run_config=RunConfig(tracing_disabled=True))
    model.assert_complete()
    outputs = [item.output for item in run.new_items if isinstance(item, ToolCallOutputItem)]
    assert outputs == ["text", "text", "denied", "masked"]
    assert calls == 1


async def test_warm_entry_still_requires_approval() -> None:
    calls = 0

    @tool(needs_approval=True)
    async def lookup() -> str:
        nonlocal calls
        calls += 1
        return "approved text"

    cache = cache_reads(lambda ctx, call: ReadScope(lookup, "north", "reader"))
    config = RunConfig(tracing_disabled=True)
    for decision in ["approve", "approve", "reject"]:
        model = ScriptedModel(
            [[function_call("lookup", {}, call_id="get")], [assistant_message("Done")]]
        )
        agent = Agent(name="Catalog", model=model, tools=[lookup], plugins=[cache])
        paused = await Runner.run(agent, "Read", run_config=config)
        (request,) = paused.interruptions
        state = paused.to_state()
        if decision == "approve":
            state.approve(request)
        else:
            state.reject(request, rejection_message="declined")
        await Runner.run(agent, state, run_config=config)
        model.assert_complete()
        assert model.last_call is not None
        outputs = [
            item["output"]
            for item in model.last_call.input
            if item.get("type") == "function_call_output"
        ]
        assert outputs == ["approved text" if decision == "approve" else "declined"]
        assert calls == 1


@pytest.mark.parametrize("scenario", ["share", "cancel-reader", "cancel-waiter", "change-tenant"])
async def test_simultaneous_reads(scenario: str) -> None:
    started = asyncio.Event()
    waiting = asyncio.Event()
    release = asyncio.Event()
    tenants = {"reader": "north", "waiter": "north"}
    calls = 0

    @tool
    async def lookup(ctx: RunContextWrapper[tuple[str, str]], item: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
        return tenants[ctx.context[1]]

    def scope(ctx, call) -> ReadScope:
        user = ctx.context[1]
        if user == "waiter":
            waiting.set()
        return ReadScope(lookup, tenants[user], "shared")

    cache = cache_reads(scope)
    tasks = {"reader": asyncio.create_task(read(lookup, cache, permission="reader"))}
    try:
        await asyncio.wait_for(started.wait(), 5)
        tasks["waiter"] = asyncio.create_task(read(lookup, cache, permission="waiter"))
        await asyncio.wait_for(waiting.wait(), 5)
        if scenario == "change-tenant":
            tenants["reader"] = "south"
        elif scenario.startswith("cancel-"):
            cancelled = tasks[scenario.removeprefix("cancel-")]
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
        release.set()
        for name, task in tasks.items():
            if scenario != f"cancel-{name}":
                assert await asyncio.wait_for(task, 5) == tenants[name]
        assert await read(lookup, cache, permission="waiter") == "north"
        assert calls == (2 if scenario in ("cancel-reader", "change-tenant") else 1)
    finally:
        release.set()
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


async def test_errors_and_mutable_results_do_not_populate_the_cache() -> None:
    calls = 0

    @tool
    async def lookup(item: str) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("Unavailable")
        return [item] if calls == 2 else ""

    cache = cache_reads(lambda ctx, call: ReadScope(lookup, "north", "reader"))
    await read(lookup, cache)
    await read(lookup, cache)
    assert await read(lookup, cache) == ""
    assert await read(lookup, cache) == ""
    assert calls == 3


async def test_expiration_and_least_recently_used_eviction(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0
    monkeypatch.setattr("agents_tool_cache.monotonic", lambda: now)
    calls = []

    @tool
    async def lookup(item: str) -> str:
        calls.append(item)
        return item

    cache = cache_reads(
        lambda ctx, call: ReadScope(lookup, "north", "reader"), max_entries=2, ttl_seconds=5
    )
    for item in "ABACB":
        assert await read(lookup, cache, item) == item
    assert calls == list("ABCB")
    now = 5
    assert await read(lookup, cache, "B") == "B"
    assert calls == list("ABCBB")
