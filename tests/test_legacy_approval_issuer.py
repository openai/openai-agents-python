"""Load an older shop's exact votes on the next worker."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from agents import Agent, Runner, RunState, UserError, function_tool
from agents.testing import ScriptedModel, function_call


def caller_votes(state: dict[str, Any]) -> None:
    """Model the pre-ledger fields of a synthetic order."""
    state["$schemaVersion"] = "1.13"
    state.pop("current_response_generated_item_ownership", None)
    state["context"].pop("tool_invocations", None)
    state["context"].pop("function_tool_approvals", None)
    for action in state["last_processed_response"]["functions"]:
        if child := action.get("agent_run_state"):
            caller_votes(child)


def tills(paid: list[int], *, shared_id: bool, ask_first: bool = False) -> Agent:
    @function_tool(needs_approval=True)
    def refund(invoice: int) -> str:
        paid.append(invoice)
        return f"Paid {invoice}"

    desk = Agent(name="Desk", tool_use_behavior="stop_on_first_tool")
    calls = []
    for city, invoice in [("Boston", 14), ("Denver", 800)]:
        call = function_call(
            "refund", {"invoice": invoice}, call_id=f"r-{14 if shared_id else invoice}"
        )
        till = Agent(
            name=city,
            tools=[refund],
            model=ScriptedModel([[call]]),
            tool_use_behavior="stop_on_first_tool",
        )
        desk.tools.append(till.as_tool(city.lower(), f"Ask {city}.", needs_approval=ask_first))
        calls.append(function_call(city.lower(), {"input": "Return order"}, call_id=city))
    desk.model = ScriptedModel([calls])
    return desk


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [True, False])
@pytest.mark.parametrize("shared_id", [True, False])
async def test_original_vote_at_other_worker(approve: bool, shared_id: bool) -> None:
    paid: list[int] = []
    desk = tills(paid, shared_id=shared_id)
    paused = await Runner.run(desk, "Return both.")
    order = paused.to_state().to_json()
    caller_votes(order)

    unvoted = (await RunState.from_json(desk, order)).to_json()
    assert unvoted["context"]["approvals"] == unvoted["context"]["tool_invocations"] == {}
    for call in unvoted["last_processed_response"]["functions"]:
        till = call["agent_run_state"]["context"]
        assert till["approvals"] == till["tool_invocations"] == {}

    order["context"]["approvals"] = {
        "refund": {
            "approved": ["r-14"] if approve else [],
            "rejected": [] if approve else ["r-14"],
            "rejection_messages": {} if approve else {"r-14": "Receipt expired."},
        }
    }
    worker = tills(paid, shared_id=shared_id)
    if shared_id:
        with pytest.raises(UserError, match="cannot be attributed to one pending request"):
            await RunState.from_json(worker, order)
        assert not paid
        return

    saved = await RunState.from_json(worker, order)
    state = await RunState.from_string(worker, saved.to_string())
    state.reject(next(q for q in state.get_interruptions() if q.agent.name == "Denver"))
    closed = await Runner.run(worker, state)
    assert not closed.interruptions
    assert closed.final_output == ("Paid 14" if approve else "Receipt expired.")
    assert paid == ([14] if approve else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("standing", [True, False])
async def test_saved_child_proves_entry_independently_of_consent(standing: bool) -> None:
    paid: list[int] = []
    desk = tills(paid, shared_id=False, ask_first=True)
    first = await Runner.run(desk, "Return both.")
    cleared = first.to_state()
    for question in first.interruptions:
        cleared.approve(question)
    issued = await Runner.run(desk, cleared)

    order = issued.to_state().to_json()
    caller_votes(order)
    order["context"]["approvals"] = {
        name.lower(): {"approved": True if standing else [name], "rejected": []}
        for name in ("Boston", "Denver")
    }

    # Today's policy removes the approval requirement for delegation.
    worker = tills(paid, shared_id=False)
    entry = first.interruptions[0]
    entry = dataclasses.replace(entry, agent=worker)

    def check(state: RunState) -> None:
        context = state._context
        assert context is not None
        status = context._tool_invocation_status(entry.raw_item)
        assert status is not None and status[2]  # The delegate already started.
        consent = context.get_approval_status("boston", "Boston", current_invocation=entry)
        assert consent is (None if standing else True)

    state = await RunState.from_json(worker, order)
    check(state)
    assert not paid
    state = await RunState.from_string(worker, state.to_string())
    check(state)
    for question in state.get_interruptions():
        if question.agent.name == "Boston":
            state.approve(question)
        else:
            state.reject(question)

    closed = await Runner.run(worker, state)
    assert not closed.interruptions and paid == [14]
    end = closed.to_state()
    check(end)
    reopened = await RunState.from_string(worker, end.to_string())
    check(reopened)
    assert paid == [14]


@pytest.mark.asyncio
async def test_prior_caller_vote_has_no_question() -> None:
    paid: list[int] = []
    desk = tills(paid, shared_id=False)
    order = (await Runner.run(desk, "Return both.")).to_state().to_json()
    caller_votes(order)
    order["context"]["approvals"] = {"boston": {"approved": ["Boston"], "rejected": []}}
    with pytest.raises(UserError, match="decision and payment records"):
        await RunState.from_json(desk, order)
    assert not paid
