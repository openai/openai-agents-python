"""A checkpoint can require a check. Its contents cannot supply one."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import Mock

import pytest

from agents import Agent, RunConfig, Runner, RunState, UserError
from agents.decorators import tool
from agents.plugins import (
    Plugin,
    PluginConflictError,
    PluginDecision,
    PluginEntry,
    PluginError,
    RequiredChecks,
)
from agents.testing import ScriptedModel, function_call


def _policy(name: str, policy_id: str | None) -> PluginEntry[None]:
    plugin = Plugin[None](name=name, version="1", check_tool=lambda *_: PluginDecision.REVIEW)
    return RequiredChecks(plugin, policy_id=policy_id) if policy_id is not None else plugin


def test_app_must_name_a_requirement_and_select_a_check() -> None:
    with pytest.raises(PluginError, match="non-empty"):
        _policy("finance", "   ")
    edits = Plugin[None](name="style", version="1", before_model=lambda *_: None)
    with pytest.raises(PluginError, match="style has no check hook"):
        RequiredChecks(edits, policy_id="finance")


@pytest.mark.asyncio
@pytest.mark.parametrize("early_save", [False, True])
async def test_stream_owns_cleanup_for_a_conflicting_install(early_save: bool) -> None:
    model = ScriptedModel([])
    policy = _policy("finance", "shop.returns")
    shop = Agent[None](name="Shop", model=model, plugins=[policy])
    stream = Runner.run_streamed(shop, "Return.", run_config=RunConfig(plugins=[policy]))
    diagnostic = r"RunConfig.plugins\[0\].*Agent.plugins\[0\]"
    if early_save:
        with pytest.raises(PluginError, match="Finish reading the stream"):
            stream.to_state()
    with pytest.raises(PluginConflictError, match=diagnostic):
        async for _ in stream.stream_events():
            pass
    assert stream.is_complete and not model.calls


@pytest.mark.asyncio
async def test_two_publishers_cannot_claim_the_same_app_requirement() -> None:
    model = ScriptedModel([])
    shop = Agent[None](name="Shop", plugins=[_policy("finance", "app.refunds")], model=model)
    config = RunConfig(plugins=[_policy("risk", "app.refunds")])
    with pytest.raises(PluginConflictError) as error:
        await Runner.run(shop, "Return.", run_config=config)
    assert "finance 1 at Agent.plugins[0]" in str(error.value)
    assert "risk 1 at RunConfig.plugins[0]" in str(error.value)
    assert "app.refunds" in str(error.value)
    assert model.calls == ()


def _agent(debits: list[int] | None = None) -> Agent[None]:
    @tool(needs_approval=True)
    def pay(amount: int) -> str:
        if debits is not None:
            debits.append(amount)
        return "Paid"

    return Agent(
        name="Payments",
        tools=[pay],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([[function_call("pay", {"amount": 7}, call_id="P")]]),
    )


def _returns(payments: Agent[None]) -> Agent[None]:
    return Agent(
        name="Returns",
        tools=[payments.as_tool("ask", "Ask Payments.")],
        model=ScriptedModel([[function_call("ask", {"input": "Refund £7."}, call_id="D")]]),
        tool_use_behavior="stop_on_first_tool",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True], ids=["root", "child"])
@pytest.mark.parametrize(
    "damage", ["future_hook", "grant", "invalid_id", "missing_delegations", "downgrade"]
)
async def test_refuse_unknown_protections_before_restoring_app_context(
    nested: bool, damage: str
) -> None:
    agent = _agent()
    agent.plugins = [_policy("finance", "shop.refunds")]
    if nested:
        agent = _returns(agent)
    held = await Runner.run(agent, "Pay.")
    order = held.to_state().to_json()
    leaf: dict[str, Any] = order
    if nested:
        assert order["plugin_checks"] == {
            "active_agent": None,
            "requirements": [],
            "reviews": {},
            "reviewed_delegations": ["D"],
        }
        leaf = order["last_processed_response"]["functions"][0]["agent_run_state"]
    assert leaf["$schemaVersion"] == order["$schemaVersion"] == "1.29"
    finance = leaf["plugin_checks"]["requirements"][0]
    assert finance == {
        "required": "shop.refunds",
        "publisher": "finance",
        "hook": "check_tool",
        "owner": None,
    }
    extra = "future-private-value"
    if damage == "future_hook":
        leaf["plugin_checks"]["requirements"] = [finance, {**finance, "hook": extra}]
    elif damage == "grant":
        leaf["plugin_checks"]["grants"] = [extra]
    elif damage == "invalid_id":
        leaf["plugin_checks"]["reviewed_delegations"] = [""]
    elif damage == "missing_delegations":
        del leaf["plugin_checks"]["reviewed_delegations"]
    else:
        order["$schemaVersion"] = "1.28"
        if nested:
            del order["plugin_checks"]
    restore = Mock(side_effect=AssertionError("This worker cannot read the order."))
    with pytest.raises(UserError, match="plugin checks") as error:
        await RunState.from_json(agent, order, context_deserializer=restore)
    restore.assert_not_called()
    assert extra not in str(error.value)
    assert error.value.__context__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [True, False], ids=["required", "optional"])
@pytest.mark.parametrize("previous", ["always_approved", "unrecorded"])
async def test_add_finance_to_an_older_order_at_resume(required: bool, previous: str) -> None:
    debits: list[int] = []
    payments = _agent(debits)
    ordinary = (await Runner.run(payments, "Pay.")).to_state()
    if previous == "always_approved":
        ordinary.approve(ordinary.get_interruptions()[0], always_approve=True)
    order = ordinary.to_json()
    if previous == "unrecorded":
        # Re-saving an undecided v1.13 request in v1.26 leaves its approval unbound.
        order["context"]["tool_invocations"].clear()
    assert order["$schemaVersion"] == "1.26"

    config = RunConfig(plugins=[_policy("finance", "shop.refunds" if required else None)])
    state = await RunState.from_json(payments, order)
    if previous == "unrecorded":
        state = (await Runner.run(payments, state)).to_state()
    held = await Runner.run(payments, state, run_config=config)
    protected = held.to_state().to_json()
    assert protected["$schemaVersion"] == "1.29"
    (review,) = held.interruptions
    assert review.reviewers == ("finance",)
    assert debits == []
    state = await RunState.from_json(payments, protected)
    state.approve(state.get_interruptions()[0])
    if required:
        with pytest.raises(PluginError, match="shop.refunds"):
            await Runner.run(payments, state)
    else:
        config.plugins = []
    done = await Runner.run(payments, state, run_config=config)
    assert done.final_output == "Paid"
    assert debits == [7]
    assert done.to_state().to_json()["$schemaVersion"] == ("1.29" if required else "1.26")


async def _held_after_upgrade(debits: list[int]) -> tuple[Agent[None], dict[str, Any]]:
    payments = _agent(debits)
    shop = _returns(payments)
    old = (await Runner.run(shop, "Refund £7.")).to_state().to_json()
    child = old["last_processed_response"]["functions"][0]["agent_run_state"]
    for part in (old, child):
        part["context"]["tool_invocations"].clear()

    payments.plugins = [_policy("finance", "shop.refunds")]
    state = await RunState.from_json(shop, old)
    (native,) = state.get_interruptions()
    assert native.tool_name == "pay" and native.reviewers == ()
    state.approve(native)
    held = await Runner.run(shop, state)
    order = held.to_state().to_json()
    # Looking up the enclosing delegation must leave its native approval unbound.
    assert order["context"]["tool_invocations"] == {}
    assert order["plugin_checks"]["reviewed_delegations"] == ["D"]
    assert debits == []
    return shop, order


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [True, False], ids=["approve", "decline"])
async def test_new_finance_decides_one_saved_refund(approve: bool) -> None:
    debits: list[int] = []
    shop, order = await _held_after_upgrade(debits)
    state = await RunState.from_json(shop, order)
    (review,) = state.get_interruptions()
    assert review.tool_name == "pay" and review.reviewers == ("finance",)
    assert review.arguments and json.loads(review.arguments) == {"amount": 7}
    (state.approve if approve else state.reject)(review)
    done = await Runner.run(shop, state)
    assert not done.interruptions
    assert debits == ([7] if approve else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["amount", "collision", "specialist"])
async def test_saved_refund_has_to_reach_the_approved_specialist(change: str) -> None:
    debits: list[int] = []
    shop, order = await _held_after_upgrade(debits)
    if change == "amount":
        call = order["last_processed_response"]["functions"][0]["tool_call"]
        call["arguments"] = '{"input":"Refund £700."}'
    elif change == "collision":
        order["model_responses"][0]["output"].append(
            {"type": "custom_tool_call", "name": "print", "input": "Receipt", "call_id": "D"}
        )
    if change == "specialist":
        state = await RunState.from_json(shop, order)
        shop.tools = _returns(_agent(debits)).tools
        state.approve(state.get_interruptions()[0])
        with pytest.raises(PluginError, match="Cannot verify"):
            await Runner.run(shop, state)
    else:
        with pytest.raises(UserError, match="Cannot verify the reviewed delegation"):
            await RunState.from_json(shop, order)
    assert debits == []


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "wrong_kind"])
async def test_issued_finance_review_requires_its_own_record(damage: str) -> None:
    payments = _agent()
    payments.plugins = [_policy("finance", "shop.refunds")]
    order = (await Runner.run(payments, "Pay.")).to_state().to_json()
    calls = order["context"]["tool_invocations"]
    if damage == "missing":
        del calls["P"]
    else:
        calls["P"]["type"] = "custom_tool_call"
    with pytest.raises(UserError, match="Invalid saved plugin checks"):
        await RunState.from_json(payments, order)


@pytest.mark.parametrize("change", ["borrow_id", "wrong_kind", "undeclared", "completed"])
async def test_saved_delegation_identifies_an_open_call_in_this_order(change: str) -> None:
    payments = _agent()
    payments.plugins = [_policy("finance", "shop.refunds")]
    shop = _returns(payments)
    order = (await Runner.run(shop, "Pay.")).to_state().to_json()
    records = order["context"]["tool_invocations"]
    checks = order["plugin_checks"]
    if change == "borrow_id":
        checks["reviewed_delegations"] = ["P"]  # Belongs to the other desk.
    elif change == "wrong_kind":
        records["D"]["type"] = "computer_call"
    elif change == "undeclared":
        records["other"] = records["D"]
        checks["reviewed_delegations"] = ["other"]
    else:
        live = await RunState.from_json(shop, order)
        live.reject(live.get_interruptions()[0])
        order = (await Runner.run(shop, live)).to_state().to_json()
        order.update({"$schemaVersion": "1.29", "plugin_checks": checks})
    with pytest.raises(UserError, match="Cannot verify the reviewed delegation"):
        await RunState.from_json(shop, order)


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("delegate", [True, False], ids=["approve", "decline"])
async def test_review_a_delegation_after_its_specialist_bought_a_label(
    restart: bool, delegate: bool
) -> None:
    debits: list[int] = []

    @tool
    def label() -> str:
        debits.append(2)
        return "Tracked."

    payments = _agent(debits)
    payments.tools.append(label)
    payments.model = ScriptedModel(
        [
            [
                function_call("label", {}, call_id="L"),
                function_call("pay", {"amount": 7}, call_id="P"),
                function_call("pay", {"amount": 9}, call_id="Q"),
            ]
        ]
    )
    shop = _returns(payments)

    async def next_shift(state: RunState[None]) -> RunState[None]:
        return await RunState.from_string(shop, state.to_string()) if restart else state

    saved = (await Runner.run(shop, "Ship both returns.")).to_state()
    shop.model = payments.model = closed = ScriptedModel([])
    shop.plugins = [_policy("finance", "shop.refunds")]

    state = await next_shift(saved)
    _, second = state.get_interruptions()
    assert second.arguments and json.loads(second.arguments) == {"amount": 9}
    state.reject(second)

    state = await next_shift((await Runner.run(shop, state)).to_state())
    (route,) = state.get_interruptions()
    assert route.tool_name == "ask" and route.reviewers == ("finance",)
    assert debits == [2]
    (state.approve if delegate else state.reject)(route)
    if delegate:
        state = await next_shift((await Runner.run(shop, state)).to_state())
        (refund,) = state.get_interruptions()
        assert refund.tool_name == "pay" and refund.reviewers == ("finance",)
        assert refund.arguments and json.loads(refund.arguments) == {"amount": 7}
        assert debits == [2]
        state.approve(refund)
    done = await Runner.run(shop, state)
    assert not done.interruptions and not closed.calls
    assert debits == ([2, 7] if delegate else [2])
