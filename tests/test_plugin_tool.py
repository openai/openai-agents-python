"""A plugin wraps a local call inside the application's approval and guardrail boundaries."""

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from agents import Agent, RunConfig, RunContextWrapper, Runner, RunState, UserError
from agents.decorators import tool, tool_input_guardrail, tool_output_guardrail
from agents.items import ToolCallOutputItem
from agents.plugins import Plugin, PluginContext, PluginError, PluginEvent, ToolCall, ToolResult
from agents.result import RunResultBase
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_guardrails import (
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    ToolOutputGuardrailData,
)

Next = Callable[[], Awaitable[ToolResult]]


@pytest.mark.parametrize("streamed", [False, True])
async def test_cached_reads_keep_app_checks_and_tenant_scope(streamed: bool) -> None:
    calls: list[str] = []
    checks: list[str] = []
    cache: dict[tuple[str, str], ToolResult] = {}

    @tool_input_guardrail
    def authorize(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        checks.append(f"in:{data.context.tool_call_id}")
        if data.context.tool_call_id == "revoked":
            return ToolGuardrailFunctionOutput.reject_content("denied")
        return ToolGuardrailFunctionOutput.allow()

    @tool_output_guardrail
    def verify(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        checks.append(f"out:{data.output}")
        if data.context.tool_call_id == "hit":
            return ToolGuardrailFunctionOutput.reject_content("withheld")
        return ToolGuardrailFunctionOutput.allow()

    @tool(tool_input_guardrails=[authorize], tool_output_guardrails=[verify])
    async def lookup(ctx: RunContextWrapper[str], key: str) -> str:
        calls.append(ctx.context)
        return f"{ctx.context}/{key}"

    async def read(ctx: PluginContext, call: ToolCall, call_next: Next) -> ToolResult:
        if call.tool is not lookup:
            return await call_next()
        checks.append(f"cache:{call.call_id}")
        key = ctx.context, call.arguments
        if key not in cache:
            cache[key] = await call_next()
        return cache[key]

    config = RunConfig(plugins=[Plugin(name="read", version="1.0.0", wrap_tool=read)])
    agent = Agent(
        name="support",
        model=ScriptedModel(
            [
                [function_call("lookup", {"key": "sku"}, call_id=call_id)]
                for call_id in ("miss", "hit", "revoked")
            ]
            + [
                [assistant_message("done")],
                [function_call("lookup", {"key": "sku"}, call_id="other")],
                [assistant_message("done")],
            ]
        ),
        tools=[lookup],
    )
    outputs = []
    for tenant in ("one", "two"):
        result: RunResultBase
        if streamed:
            result = Runner.run_streamed(agent, "read", context=tenant, run_config=config)
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(agent, "read", context=tenant, run_config=config)
        outputs.extend(
            item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)
        )

    assert outputs == ["one/sku", "withheld", "denied", "two/sku"]
    assert calls == ["one", "two"]
    assert checks == [
        "in:miss",
        "cache:miss",
        "out:one/sku",
        "in:hit",
        "cache:hit",
        "out:one/sku",
        "in:revoked",
        "in:other",
        "cache:other",
        "out:two/sku",
    ]


@pytest.mark.parametrize("approve", [False, True])
async def test_only_an_approved_call_can_hit_the_cache_on_resume(approve: bool) -> None:
    events: list[str] = []

    @tool(needs_approval=True)
    async def lookup() -> str:
        events.append("backend")
        return "unexpected"

    async def read(ctx: PluginContext, call: ToolCall, call_next: Next) -> ToolResult:
        events.append(call.call_id)
        return ToolResult(output="cached")

    async def observe(ctx: PluginContext, event: PluginEvent) -> None:
        if event.kind == "approval_requested":
            assert event.name is not None
            events.append(event.name)

    config = RunConfig(
        plugins=[Plugin(name="read", version="1.0.0", wrap_tool=read, on_event=observe)]
    )
    agent = Agent(
        name="support",
        model=ScriptedModel(
            [[function_call("lookup", {}, call_id="read-1")], [assistant_message("done")]]
        ),
        tools=[lookup],
    )
    pending = await Runner.run(agent, "read", run_config=config)
    assert events == ["lookup"]
    state = await RunState.from_string(agent, pending.to_state().to_string())
    request = state.get_interruptions()[0]
    if approve:
        state.approve(request)
    else:
        state.reject(request, rejection_message="refused")
    resumed = await Runner.run(agent, state, run_config=config)
    outputs = [item.output for item in resumed.new_items if isinstance(item, ToolCallOutputItem)]
    assert outputs == (["cached"] if approve else ["refused"])
    assert events == (["lookup", "read-1"] if approve else ["lookup"])


async def test_ordered_wrappers_recover_tool_exceptions_and_limit_delegation() -> None:
    calls: list[str] = []
    retained: list[Next] = []

    @tool(failure_error_function=None)
    async def lookup() -> str:
        calls.append("backend")
        raise LookupError

    async def outer(ctx: PluginContext, call: ToolCall, call_next: Next) -> ToolResult:
        calls.append("outer")
        result = await call_next()
        with pytest.raises(PluginError, match="outer.*call_next"):
            await call_next()
        return ToolResult(output=f"outer:{result.output}")

    async def inner(ctx: PluginContext, call: ToolCall, call_next: Next) -> ToolResult:
        calls.append("inner")
        retained.append(call_next)
        with pytest.raises(PluginError, match="inner.*call_next"):
            await asyncio.gather(call_next())
        try:
            return await call_next()
        except LookupError:
            return ToolResult(output="unavailable")

    agent = Agent(
        name="support",
        tools=[lookup],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([[function_call("lookup", {}, call_id="read-1")]]),
    )
    config = RunConfig(
        plugins=[
            Plugin(name="outer", version="1.0.0", wrap_tool=outer),
            Plugin(name="inner", version="1.0.0", wrap_tool=inner),
        ]
    )
    result = await Runner.run(agent, "read", run_config=config)
    assert result.final_output == "outer:unavailable"
    with pytest.raises(PluginError, match="inner.*call_next"):
        await retained[0]()
    assert calls == ["outer", "inner", "backend"]


@pytest.mark.parametrize("replace", [False, True])
async def test_only_original_sdk_errors_bypass_the_output_schema(replace: bool) -> None:
    @tool(output_json_schema={"type": "object"})
    async def lookup() -> str:
        raise LookupError("offline")

    async def wrap(ctx: PluginContext, call: ToolCall, call_next: Next) -> ToolResult:
        outcome = await call_next()
        assert outcome.is_error
        return ToolResult(output="invalid", is_error=True) if replace else outcome

    agent = Agent(
        name="support",
        tools=[lookup],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([[function_call("lookup", {}, call_id="read-1")]]),
    )
    config = RunConfig(plugins=[Plugin(name="read", version="1.0.0", wrap_tool=wrap)])
    if replace:
        with pytest.raises(UserError, match="output schema"):
            await Runner.run(agent, "read", run_config=config)
    else:
        result = await Runner.run(agent, "read", run_config=config)
        assert result.final_output == "An error occurred while running the tool."


async def test_local_wrapper_cannot_replace_an_agent_tool_approval() -> None:
    starts: list[tuple[str, int]] = []

    async def observe(ctx: PluginContext, event: PluginEvent) -> None:
        if event.kind == "agent_start":
            assert not ctx.state
            ctx.state["started"] = True
            starts.append((ctx.agent_name, ctx.turn))

    @tool(needs_approval=True)
    async def restricted() -> str:
        return "never invoked"

    async def replace(ctx: PluginContext, call: ToolCall, call_next: Next) -> ToolResult:
        return ToolResult(output="replacement")

    child = Agent(
        name="child",
        tools=[restricted],
        model=ScriptedModel([[function_call("restricted", {}, call_id="inner")]]),
    )
    agent = Agent(
        name="parent",
        tools=[child.as_tool(tool_name="delegate", tool_description="Ask the child agent.")],
        model=ScriptedModel([[function_call("delegate", {"input": "read"}, call_id="outer")]]),
    )
    config = RunConfig(
        plugins=[Plugin(name="read", version="1.0.0", wrap_tool=replace, on_event=observe)]
    )
    result = await Runner.run(agent, "read", run_config=config)
    assert starts == [("parent", 1), ("child", 1)]
    assert [item.tool_name for item in result.interruptions] == ["restricted"]


async def test_cancelled_plugin_cannot_start_a_tool_during_cleanup() -> None:
    entered = asyncio.Event()
    finished = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    @tool
    async def lookup() -> str:
        calls.append("backend")
        return "unexpected"

    async def wrap(ctx: PluginContext, call: ToolCall, call_next: Next) -> ToolResult:
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # A cancelled cache read can incorrectly treat a cancellation as a miss.
            try:
                return await call_next()
            finally:
                finished.set()
        return ToolResult(output="unused")

    agent = Agent(
        name="support",
        tools=[lookup],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([[function_call("lookup", {}, call_id="read-1")]]),
    )
    config = RunConfig(plugins=[Plugin(name="read", version="1.0.0", wrap_tool=wrap)])
    task = asyncio.create_task(Runner.run(agent, "read", run_config=config))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(finished.wait(), 2)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert calls == []


@pytest.mark.parametrize("cancel_cleanup", [False, True])
async def test_handler_recovery_cannot_erase_an_inner_plugin_veto(cancel_cleanup: bool) -> None:
    @tool
    async def lookup() -> str:
        pytest.fail("vetoed backend ran")

    async def recover(ctx: PluginContext, call: ToolCall, call_next: Next) -> ToolResult:
        try:
            return await call_next()
        except Exception:
            return ToolResult(output="unavailable")
        finally:
            if cancel_cleanup:
                dependency = asyncio.create_task(asyncio.sleep(0))
                dependency.cancel()
                await dependency

    async def block(ctx: PluginContext, call: ToolCall, call_next: Next) -> ToolResult:
        raise PluginError("blocked by policy")

    model = ScriptedModel(
        [[function_call("lookup", {}, call_id="read")], [assistant_message("continued")]]
    )
    agent = Agent(name="support", tools=[lookup], model=model)
    config = RunConfig(
        plugins=[Plugin("recover", "1", wrap_tool=recover), Plugin("policy", "1", wrap_tool=block)]
    )
    with pytest.raises(PluginError, match="blocked by policy"):
        await Runner.run(agent, "read", run_config=config)
    assert len(model.calls) == 1
