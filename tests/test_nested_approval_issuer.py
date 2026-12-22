"""The same Agent or call ID can appear in independent model conversations."""

from __future__ import annotations

import pytest

from agents import Agent, Runner, RunState, function_tool, handoff
from agents.testing import ScriptedModel, function_call


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [False, True])
@pytest.mark.parametrize("reopen", [False, True])
async def test_child_hands_back_to_the_callers_agent(approve: bool, reopen: bool) -> None:
    paid: list[int] = []

    @function_tool(needs_approval=True)
    def refund(amount: int) -> str:
        paid.append(amount)
        return "Paid"

    desk = Agent(
        name="Help",
        tools=[refund],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel(
            [
                [function_call("returns", {"input": "Check this receipt."}, call_id="ask")],
                [function_call("refund", {"amount": 40}, call_id="payment")],
            ]
        ),
    )
    back = handoff(desk)
    returns = Agent(
        name="Returns",
        handoffs=[back],
        model=ScriptedModel([[function_call(back.tool_name, {}, call_id="handoff")]]),
    )
    desk.tools.append(returns.as_tool("returns", "Verify returns."))
    result = await Runner.run(desk, "Too small!")
    state = result.to_state()
    (request,) = result.interruptions
    assert request.agent is desk and not paid
    if approve:
        state.approve(request)
    else:
        state.reject(request, rejection_message="Receipt expired.")
    if reopen:
        state = await RunState.from_string(desk, state.to_string())

    result = await Runner.run(desk, state)
    assert not result.interruptions
    assert result.final_output == ("Paid" if approve else "Receipt expired.")
    assert paid == ([40] if approve else [])
