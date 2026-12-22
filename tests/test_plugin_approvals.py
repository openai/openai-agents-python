from __future__ import annotations

import asyncio
from typing import Any, get_type_hints

import pytest

from agents import Agent, FunctionTool, RunConfig, RunContextWrapper, Runner
from agents.decorators import tool
from agents.plugins import (
    Plugin,
    PluginContext,
    PluginError,
    PluginToolCall,
)
from agents.testing import ScriptedModel, function_call


def test_plugin_tool_call_annotations_resolve_for_runtime_validation() -> None:
    assert get_type_hints(PluginToolCall)["call_id"] is str
    assert get_type_hints(PluginToolCall.matches)["audited_tool"] is FunctionTool


@pytest.mark.asyncio
async def test_open_call_is_reserved_while_a_check_is_awaiting() -> None:
    attempts: list[str] = []
    checking, finish = asyncio.Event(), asyncio.Event()

    async def review(ctx: PluginContext[None], call: PluginToolCall) -> None:
        checking.set()
        await finish.wait()

    @tool(needs_approval=True)
    def pay() -> str:
        attempts.append("pay")
        return "paid"

    shop = Agent[Any](
        name="Shop",
        tools=[pay],
        model=ScriptedModel([[function_call("pay", {}, call_id="p")] for _ in range(2)]),
        tool_use_behavior="stop_on_first_tool",
    )
    config = RunConfig(plugins=[Plugin(name="finance", version="1", check_tool=review)])
    ledger = RunContextWrapper(context=None)
    first = asyncio.create_task(Runner.run(shop, "Check.", context=ledger, run_config=config))
    try:
        await asyncio.wait_for(checking.wait(), timeout=5)
        with pytest.raises(PluginError) as collision:
            await Runner.run(shop, "Unrelated order.", context=ledger)
        assert "Before retrying, check whether it took effect" in str(collision.value)
        assert "For a different action, use a fresh tool call ID" in str(collision.value)
    finally:
        finish.set()
        paused = await asyncio.wait_for(first, timeout=5)
    assert not attempts
    state = paused.to_state()
    state.approve(paused.interruptions[0])
    await Runner.run(shop, state, run_config=config)
    assert attempts == ["pay"]
