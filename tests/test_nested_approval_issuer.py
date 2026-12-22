"""The same Agent or call ID can appear in independent model conversations."""

from __future__ import annotations

import pytest
from openai.types.responses.response_output_item import McpApprovalRequest

from agents import (
    Agent,
    FunctionTool,
    HostedMCPTool,
    RunConfig,
    Runner,
    RunState,
    UserError,
    function_tool,
    handoff,
)
from agents.testing import ScriptedModel, assistant_message, function_call


def help_desk(paid: list[int]) -> Agent:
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
    return desk


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [False, True])
@pytest.mark.parametrize("reopen", [False, True])
async def test_child_hands_back_to_the_callers_agent(approve: bool, reopen: bool) -> None:
    paid: list[int] = []
    desk = help_desk(paid)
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


@pytest.mark.asyncio
async def test_removed_issuer_holds_until_next_shift_restores_it() -> None:
    paid: list[int] = []
    desk = help_desk(paid)
    checkpoint = (await Runner.run(desk, "Too small!")).to_state().to_string()
    desk.tools.pop()
    for replacement in (False, True):
        if replacement:
            desk.tools.append(function_tool(lambda: 0, name_override="returns"))
        with pytest.raises(UserError, match="specialist could not|specialist that could not"):
            await RunState.from_string(desk, checkpoint)

    assert not paid
    approved = help_desk(paid)
    state = await RunState.from_string(approved, checkpoint)
    (question,) = state.get_interruptions()
    state.approve(question)
    assert (await Runner.run(approved, state)).final_output == "Paid"
    assert paid == [40]


@pytest.mark.asyncio
async def test_missing_local_tool_can_return_an_error_to_the_model() -> None:
    paid: list[int] = []
    desk = help_desk(paid)
    desk.model = ScriptedModel(
        [
            [function_call("refund", {"amount": 40}, call_id="payment")],
            [assistant_message("Refunds are closed.")],
        ]
    )
    desk.tool_use_behavior = "run_llm_again"
    checkpoint = (await Runner.run(desk, "Too small!")).to_state().to_string()
    desk.tools = []
    state = await RunState.from_string(desk, checkpoint)
    (question,) = state.get_interruptions()
    state.approve(question)
    settings = RunConfig(tool_not_found_behavior="return_error_to_model")
    result = await Runner.run(desk, state, run_config=settings)
    assert result.final_output == "Refunds are closed."
    assert not paid


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [False, True])
async def test_question_still_goes_to_finance_after_restart(approve: bool) -> None:
    from agents.plugins import Plugin, PluginDecision, RequiredChecks

    paid: list[int] = []
    desk = help_desk(paid)
    old = await Runner.run(desk, "Too small!")
    (stale,) = old.interruptions
    assert not stale.reviewers
    carry = old.to_state()
    carry.approve(stale)
    snapshot = carry.to_string()

    delegate = desk.tools[-1]
    assert isinstance(delegate, FunctionTool)
    finance = Plugin[None](
        name="finance.refunds",
        version="1",
        check_tool=lambda _, call: None if call.matches(delegate) else PluginDecision.REVIEW,
    )
    desk.plugins = [RequiredChecks(finance, policy_id="shop.finance")]
    held = await Runner.run(desk, await RunState.from_string(desk, snapshot))
    state = await RunState.from_string(desk, held.to_state().to_string())
    (shown,) = state.get_interruptions()
    assert shown.agent is desk and shown.reviewers == ("finance.refunds",)
    with pytest.raises(UserError, match="current tool review"):
        state.approve(stale)

    assert not paid
    (state.approve if approve else state.reject)(shown)
    assert not (await Runner.run(desk, state)).interruptions
    assert paid == ([40] if approve else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id", ["req-5", "delegate-5"])
async def test_reopen_manual_hosted_mcp_decision(request_id: str) -> None:
    till_model = ScriptedModel(
        [
            [
                McpApprovalRequest(
                    type="mcp_approval_request",
                    name="return",
                    server_label="warehouse",
                    arguments="{}",
                    id=request_id,
                )
            ],
            [assistant_message("Received your decision.")],
        ]
    )
    till = Agent(
        name="Till",
        model=till_model,
        tools=[
            HostedMCPTool(
                tool_config={
                    "type": "mcp",
                    "server_label": "warehouse",
                    "server_url": "https://example.com",
                    "require_approval": "always",
                }
            )
        ],
    )
    delegate = till.as_tool("ask", "Ask the till.")
    delegate.needs_approval = True
    desk = Agent(
        name="Help",
        tools=[delegate],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel(
            [[function_call("ask", {"input": "Can this go back?"}, call_id="delegate-5")]]
        ),
    )
    result = await Runner.run(desk, "No receipt")
    for action in ("approve", "decline"):
        state = await RunState.from_string(desk, result.to_state().to_string())
        (request,) = state.get_interruptions()
        if action == "approve":
            assert request.tool_name == "ask"
            state.approve(request)
        else:
            assert request.tool_name == "return"
            state.reject(request)
        result = await Runner.run(desk, state)
    assert result.final_output == "Received your decision." and not result.interruptions
    await RunState.from_string(desk, result.to_state().to_string())
