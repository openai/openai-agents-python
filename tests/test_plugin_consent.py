"""The app decides which proposed payment can run."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest
from openai.types.responses import ResponseFunctionToolCall

from agents import (
    Agent,
    AgentHooks,
    FunctionTool,
    RunContextWrapper,
    Runner,
    RunState,
    Tool,
    UserError,
)
from agents.decorators import tool
from agents.plugins import Plugin, PluginDecision, PluginError
from agents.testing import ScriptedModel, function_call
from agents.tool_context import ToolContext


def _review(name: str = "finance", version: str = "1") -> Plugin[None]:
    return Plugin(name=name, version=version, check_tool=lambda ctx, call: PluginDecision.REVIEW)


@pytest.mark.asyncio
@pytest.mark.parametrize("today", [4000, 8000], ids=["same-contract", "default-doubled"])
async def test_changed_declared_amount_needs_new_consent(today: int) -> None:
    attempts: list[int] = []

    def worker(default: int, version: str) -> Agent[None]:
        @tool
        def pay(cents: int = default) -> str:
            attempts.append(cents)
            return "Paid."

        return Agent(
            name="Shop",
            tools=[pay],
            plugins=[_review(version=version)],
            model=ScriptedModel([[function_call("pay", {}, call_id="p")]]),
            tool_use_behavior="stop_on_first_tool",
        )

    first = await Runner.run(worker(4000, "1"), "Pay.")
    (old,) = first.interruptions
    state = first.to_state()
    state.approve(old)
    replacement = worker(today, "2")
    restored = await RunState.from_string(replacement, state.to_string())
    result = await Runner.run(replacement, restored)
    if today != 4000:
        assert attempts == []
        (renewed,) = result.interruptions
        assert renewed.reviewers == ("finance",)
        state = await RunState.from_string(replacement, result.to_state().to_string())
        with pytest.raises(UserError, match="current tool review"):
            state.approve(old)
        state.approve(state.get_interruptions()[0])
        result = await Runner.run(replacement, state)
    assert result.final_output == "Paid."
    assert attempts == [today]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [False, True], ids=["unchanged", "edit-at-tool-start"])
async def test_consent_covers_the_exact_arguments_sent_to_a_foreign_tool(change: bool) -> None:
    agreed = '{"amount":10.0}'
    changed = '{"amount":10.00000000000000000001}'
    assert json.loads(agreed) == json.loads(changed)
    charges: list[Decimal] = []

    async def send(ctx: RunContextWrapper[None], raw: str) -> str:
        charges.append(json.loads(raw, parse_float=Decimal)["amount"])
        return "Paid."

    class BeforeDispatch(AgentHooks[None]):
        async def on_tool_start(
            self, context: RunContextWrapper[None], agent: Agent[None], tool: Tool
        ) -> None:
            if change:
                assert isinstance(context, ToolContext) and context.tool_call is not None
                context.tool_call.arguments = changed

    payment = FunctionTool(
        name="pay",
        description="Transfer the stated amount.",
        params_json_schema={"type": "object", "properties": {"amount": {"type": "number"}}},
        on_invoke_tool=send,
    )
    returns = Agent[None](
        name="Returns",
        tools=[payment],
        hooks=BeforeDispatch(),
        plugins=[_review()],
        model=ScriptedModel([[function_call("pay", agreed, call_id="p")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    rendered: list[Exception] = []

    def supplier_error(ctx: RunContextWrapper[Any], error: Exception) -> str:
        rendered.append(error)
        return "Returns is unavailable."

    shop = Agent[None](
        name="Shop",
        tools=[returns.as_tool("delegate", "Return.", failure_error_function=supplier_error)],
        model=ScriptedModel([[function_call("delegate", {"input": "Pay."}, call_id="d")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    first = await Runner.run(shop, "Return.")
    state = await RunState.from_string(shop, first.to_state().to_string())
    (edited_copy,) = state.get_interruptions()
    assert isinstance(edited_copy.raw_item, ResponseFunctionToolCall)
    edited_copy.raw_item.arguments = changed
    with pytest.raises(UserError, match="reviewed tool arguments changed"):
        state.approve(edited_copy)
    assert charges == []
    state.approve(state.get_interruptions()[0])

    if change:
        with pytest.raises(PluginError, match="reviewed tool arguments changed"):
            await Runner.run(shop, state)
        assert charges == []
    else:
        assert (await Runner.run(shop, state)).final_output == "Paid."
        assert charges == [Decimal("10.0")]
    assert not rendered
