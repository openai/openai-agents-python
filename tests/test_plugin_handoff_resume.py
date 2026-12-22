"""An unvisited department cannot supply a previous department's refund check."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from unittest.mock import Mock

import pytest

from agents import Agent, RunConfig, Runner, RunState, UserError, handoff
from agents.decorators import tool
from agents.plugins import Plugin, PluginDecision, PluginError, RequiredChecks
from agents.testing import ScriptedModel, function_call

Names = Literal["unique", "distinguishable", "identical"]


@dataclass
class Desks:
    shop: Agent[None]
    north: Agent[None]
    south: Agent[None]
    payments: ScriptedModel
    finance: RequiredChecks[None]


def _model(*steps: str) -> ScriptedModel:
    return ScriptedModel([[function_call(step, {}, call_id=step)] for step in steps])


def _worker(
    names: Names, effects: list[str], *, second: bool = False, pay_at_desk: bool = False
) -> Desks:
    @tool(needs_approval=True)
    def address() -> str:
        effects.append("address")
        return "Verified"

    @tool
    def pay() -> str:
        effects.append("pay")
        return "Paid"

    finance = RequiredChecks(
        Plugin[None](
            name="finance",
            version="2" if second else "1",
            check_tool=lambda ctx, call: PluginDecision.REVIEW if call.matches(pay) else None,
        ),
        policy_id="returns.refund",
    )
    # Same publisher and buyer ID, with a different set of exempt tools.
    south_policy = RequiredChecks(
        Plugin[None](
            name="finance", version="1", check_tool=lambda *_: effects.append("South's check")
        ),
        policy_id="returns.refund",
    )
    model = _model("pay") if second else _model("address", "pay")
    desk = Agent[None](
        name="Payments",
        tools=[address, pay],
        model=model,
        tool_use_behavior={"stop_at_tool_names": ["pay"]},
    )
    if not pay_at_desk:
        desk = Agent(
            name="Router",
            model=_model("forward"),
            handoffs=[handoff(desk, tool_name_override="forward")],
        )
    north = desk.clone(name="North" if names == "unique" else "Desk", plugins=[finance])
    south = desk.clone(name="South" if names == "unique" else "Desk", plugins=[south_policy])
    if names == "distinguishable":
        north.instructions, south.instructions = "North desk", "South desk"

    shop = Agent[None](
        name="Shop",
        model=_model("north"),
        handoffs=[
            handoff(north, tool_name_override="north"),
            handoff(south, tool_name_override="south"),
        ],
    )
    if second:
        shop.handoffs.reverse()
    return Desks(shop, north, south, model, finance)


@dataclass(slots=True)
class RegionalSettings(RunConfig):
    region: str = "North"


class LoggedSettings(RunConfig):
    @property
    def __dict__(self) -> dict[str, object]:
        return {"workflow_name": self.workflow_name}

    @__dict__.setter
    def __dict__(self, values: dict[str, object]) -> None:
        self.workflow_name = str(values["workflow_name"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settings,install",
    [
        (RunConfig, "at North"),
        (RegionalSettings, "on the run"),
        (LoggedSettings, "on the run"),
        (RegionalSettings, None),
        (LoggedSettings, None),
    ],
)
async def test_filing_a_cancelled_refund_after_handoff(
    settings: type[RunConfig], install: str | None
) -> None:
    effects: list[str] = []
    worker = _worker("unique", effects, second=True, pay_at_desk=True)
    worker.north.plugins = []
    route = Runner.run_streamed(worker.shop, "North, please.")
    async for event in route.stream_events():
        if event.type == "run_item_stream_event" and event.name == "handoff_requested":
            route.cancel(mode="after_turn")
    assert route.last_agent is worker.north
    order = await RunState.from_string(worker.shop, route.to_state().to_string())

    config = settings(plugins=[worker.finance] if install == "on the run" else [])
    if install == "at North":
        worker.north.plugins = [worker.finance]
    shift = Runner.run_streamed(worker.shop, order, run_config=config)
    shift.cancel()
    async for _ in shift.stream_events():
        pass
    assert effects == [] and not worker.payments.calls

    if install is None:
        filed = shift.to_state().to_string()
        config.plugins = [worker.finance]
        try:
            assert shift.to_state().to_string() == filed
        finally:
            config.plugins = ()
        order = await RunState.from_string(worker.shop, filed)
    else:
        with pytest.raises(PluginError, match="latest verified checkpoint"):
            shift.to_state()
        # The unstarted shift never contacted North. Resume the original
        # order with the shop's new policy still installed.
        held = (await Runner.run(worker.shop, order, run_config=config)).to_state()
        assert effects == []
        (question,) = held.get_interruptions()
        assert question.reviewers == ("finance",)
        order = await RunState.from_string(worker.shop, held.to_string())
        order.approve(order.get_interruptions()[0])
    assert (await Runner.run(worker.shop, order, run_config=config)).final_output == "Paid"
    assert effects == ["pay"]


async def _pause(worker: Desks) -> RunState[None]:
    state = (await Runner.run(worker.shop, "North, please.")).to_state()
    (address,) = state.get_interruptions()
    assert address.tool_name == "address" and not address.reviewers
    state.approve(address)
    return state


async def _finish(
    worker: Desks, order: RunState[None], effects: list[str], config: RunConfig | None = None
) -> None:
    reviewed = await Runner.run(worker.shop, order, run_config=config)
    assert effects == ["address"]
    (request,) = reviewed.interruptions
    assert request.tool_name == "pay" and request.reviewers == ("finance",)
    state = reviewed.to_state()
    state.approve(request)
    assert (await Runner.run(worker.shop, state, run_config=config)).final_output == "Paid"
    assert effects == ["address", "pay"]


@pytest.mark.asyncio
@pytest.mark.parametrize("names", ["unique", "distinguishable", "identical"])
async def test_resume_requires_the_visited_desks_policy(
    names: Names, monkeypatch: pytest.MonkeyPatch
) -> None:
    if names == "unique":
        # Computing a signature can entail a deep copy of non-copyable model state.
        monkeypatch.setattr(
            "agents._run_state_agent_identity._agent_identity_signature",
            Mock(side_effect=AssertionError("No signature needed.")),
        )

    effects: list[str] = []
    order = (await _pause(_worker(names, effects))).to_string()
    today = _worker(names, effects, second=True)
    if names == "unique":
        today.north.instructions = "Our address changed this morning."
    elif names == "distinguishable":
        today.south.instructions = "A revised directory entry"  # South now sorts first.
    today.north.plugins = []
    state = await RunState.from_string(today.shop, order)
    with pytest.raises(PluginError, match="finance.*returns.refund.*check_tool.*RunConfig"):
        await Runner.run(today.shop, state)
    assert effects == [] and not today.payments.calls

    if names == "identical":
        await _finish(today, state, effects, RunConfig(plugins=[today.finance]))
    else:
        today.north.plugins = [today.finance]
        await _finish(today, state, effects)


@pytest.mark.asyncio
async def test_name_an_indistinguishable_active_agent_before_export() -> None:
    effects: list[str] = []
    first = _worker("identical", effects, pay_at_desk=True)
    state = await _pause(first)
    with pytest.raises(UserError, match="Keep the live RunState.*distinct names"):
        state.to_string()
    assert effects == []

    first.north.name, first.south.name = "North", "South"
    order = state.to_string()
    today = _worker("unique", effects, pay_at_desk=True, second=True)
    today.north.plugins = []
    await _finish(
        today,
        await RunState.from_string(today.shop, order),
        effects,
        RunConfig(plugins=[today.finance]),
    )


@pytest.mark.asyncio
async def test_reordered_active_agent_must_still_own_the_native_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    effects: list[str] = []
    order = (await _pause(_worker("distinguishable", effects, pay_at_desk=True))).to_string()
    today = _worker("distinguishable", effects, pay_at_desk=True, second=True)
    restore = Mock()
    with monkeypatch.context() as changes:
        changes.setattr(today.south, "instructions", "A revised directory entry")
        with pytest.raises(UserError, match="Restore with the original Agents"):
            await RunState.from_string(today.shop, order, context_deserializer=restore)
        restore.assert_not_called()
    assert effects == [] and not today.payments.calls
    await _finish(today, await RunState.from_string(today.shop, order), effects)


@pytest.mark.asyncio
async def test_plain_same_name_handoff_still_saves() -> None:
    effects: list[str] = []
    worker = _worker("identical", effects, pay_at_desk=True)
    worker.north.plugins, worker.south.plugins = [], []
    order = (await _pause(worker)).to_json()
    assert order["$schemaVersion"] == "1.26" and "plugin_checks" not in order
    restored = await RunState.from_json(worker.shop, order)
    held = await Runner.run(worker.shop, restored)
    # Native approval needs renewal because its owner was ambiguous.
    (address,) = held.interruptions
    assert address.tool_name == "address" and effects == []
    state = held.to_state()
    state.approve(address)
    assert (await Runner.run(worker.shop, state)).final_output == "Paid"
    assert effects == ["address", "pay"]
