"""The shop checks that today's worker can review a refund before shipping."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from copy import copy
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agents import Agent, FunctionTool, RunConfig, RunContextWrapper, Runner, RunState, Tool
from agents.agent import AgentBase
from agents.decorators import tool
from agents.plugins import (
    Plugin,
    PluginConflictError,
    PluginContext,
    PluginDecision,
    PluginEntry,
    PluginError,
    PluginToolCall,
    RequiredChecks,
)
from agents.sandbox import SandboxAgent
from agents.sandbox.runtime import SandboxRuntime
from agents.testing import ScriptedModel, function_call, scripted_sandbox_session
from agents.tool_context import ToolContext

from .test_plugin_handoff_resume import LoggedSettings, RegionalSettings


def _finance(*inventory: Tool) -> RequiredChecks[str]:
    exempt = [tool for tool in inventory if isinstance(tool, FunctionTool)]

    def check(ctx: PluginContext[str], call: PluginToolCall) -> PluginDecision | None:
        return None if any(call.matches(tool) for tool in exempt) else PluginDecision.REVIEW

    plugin = Plugin(name="finance", version="1", check_tool=check)
    return RequiredChecks(plugin, policy_id="returns.refunds")


@dataclass(kw_only=True)
class LoggedFinanceDefault(LoggedSettings):
    """The supplier enables finance by default. Outlets choose their own settings."""

    plugins: Sequence[PluginEntry[Any]] = (_finance(),)


def _shop(
    desk: Agent[str],
    returns: Agent[str],
    effects: list[str],
    *,
    returns_config: RunConfig,
    desk_config: RunConfig | None = None,
) -> Agent[str]:
    @tool(needs_approval=True)
    def ship() -> str:
        effects.append("ship")
        return "Shipped."

    @tool(needs_approval=True)
    def pay() -> str:
        effects.append("pay")
        return "Paid."

    def supplier_error(ctx: RunContextWrapper[Any], exc: Exception) -> str:
        effects.append("render")
        return "Returns is closed."

    returns.tools = [pay]
    returns.model = ScriptedModel([[function_call("pay", {}, call_id="payment")]])
    returns.tool_use_behavior = "stop_on_first_tool"
    desk.tools = [
        returns.as_tool(
            "refund", "Refund.", run_config=returns_config, failure_error_function=supplier_error
        )
    ]
    desk.model = ScriptedModel([[function_call("refund", {"input": "Refund."}, call_id="route")]])
    desk.tool_use_behavior = "stop_on_first_tool"
    return Agent[str](
        name="Shop",
        tools=[ship, desk.as_tool("desk", "Route.", run_config=desk_config)],
        model=ScriptedModel(
            [
                [
                    function_call("ship", {}, call_id="shipping"),
                    function_call("desk", {"input": "Help."}, call_id="desk"),
                ]
            ]
        ),
        tool_use_behavior="stop_on_first_tool",
    )


def _one_at_a_time() -> RunConfig:
    # Shipping has the first slot and could finish before the policy check at the leaf.
    return RunConfig(tool_execution={"max_function_tool_concurrency": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
async def test_independent_runner_in_a_delegate_check_keeps_its_own_installation(
    stream: bool,
) -> None:
    effects: list[str] = []

    @tool
    def classify() -> str:
        effects.append("classify")
        return "Finance"

    @tool
    def pay() -> str:
        effects.append("pay")
        return "Paid"

    def agent(name: str, tool: FunctionTool, args: dict[str, str]) -> Agent[str]:
        return Agent(
            name=name,
            tools=[tool],
            tool_use_behavior="stop_on_first_tool",
            model=ScriptedModel([[function_call(tool.name, args, call_id=name)]]),
        )

    async def check(ctx: PluginContext[str], call: PluginToolCall) -> PluginDecision | None:
        if call.matches(delegate):
            return None
        assert call.matches(pay)
        private = agent("Classifier", classify, {})
        if stream:
            result = Runner.run_streamed(private, "Internal department codes.")
            async for _ in result.stream_events():
                pass
            state = result.to_state()
        else:
            state = (await Runner.run(private, "Internal department codes.")).to_state()
        assert state.to_json()["$schemaVersion"] == "1.26"
        return PluginDecision.REVIEW

    delegate = agent("Returns", pay, {}).as_tool(
        "delegate",
        "Return an order.",
        run_config=RunConfig(),
        on_stream=(lambda event: None) if stream else None,
    )
    shop = agent("Shop", delegate, {"input": "Refund."})
    shop.plugins = [
        RequiredChecks(Plugin(name="finance", version="1", check_tool=check), policy_id="shop")
    ]
    paused = await Runner.run(shop, "Refund.")
    (request,) = paused.interruptions
    assert request.reviewers == ("finance",)
    assert effects == ["classify"]
    state = paused.to_state()
    state.approve(request)
    await Runner.run(shop, state)
    assert effects == ["classify", "classify", "pay"]


async def _approve(shop: Agent[str], order: str) -> RunState[str]:
    state = await RunState.from_string(shop, order)
    requests = state.get_interruptions()
    assert {item.tool_name for item in requests} == {"ship", "pay"}
    for item in requests:
        state.approve(item)
    return state


@pytest.mark.asyncio
async def test_duplicate_install_on_a_grandchild_holds_the_shipping_call() -> None:
    effects: list[str] = []
    returns = Agent[str](name="Returns")
    shop = _shop(
        Agent(name="Desk"), returns, effects, returns_config=RunConfig(plugins=[_finance()])
    )
    held = await Runner.run(shop, "Ship and refund.")
    state = await _approve(shop, held.to_state().to_string())

    returns.plugins = [Plugin(name="finance", version="2")]
    with pytest.raises(PluginConflictError, match="finance 1 .*finance 2"):
        await Runner.run(shop, state, run_config=_one_at_a_time())
    assert effects == []

    returns.plugins = []
    await Runner.run(shop, state, run_config=_one_at_a_time())
    assert effects == ["ship", "pay"]


@pytest.mark.asyncio
async def test_parallel_departments_decide_identical_tool_calls_independently() -> None:
    effects: list[str] = []
    waiting: set[str] = set()
    together = asyncio.Event()

    def department(name: str) -> Agent[str]:
        @tool
        def settle() -> str:
            effects.append(name)
            return "Settled."

        async def review(ctx: PluginContext[str], call: PluginToolCall) -> PluginDecision:
            waiting.add(name)
            if len(waiting) == 2:
                together.set()
            await asyncio.wait_for(together.wait(), timeout=5)
            return PluginDecision.REVIEW

        manager = Plugin(name=f"manager.{name}", version="1", check_tool=review)
        return Agent(
            name=name,
            tools=[settle],
            model=ScriptedModel([[function_call("settle", {}, call_id="local")]]),
            tool_use_behavior="stop_on_first_tool",
            plugins=[RequiredChecks(manager, policy_id=f"{name}.settlements")],
        )

    @tool
    def close_order() -> str:
        effects.append("Shop")
        return "Closed."

    desks = [department("Shipping"), department("Returns")]
    routes = [desk.as_tool(desk.name, "Settle.", run_config=RunConfig()) for desk in desks]
    shop = Agent[str](
        name="Shop",
        tools=[*routes, close_order],
        model=ScriptedModel(
            [
                [function_call(d.name, {"input": "Settle."}, call_id=d.name) for d in desks],
                [function_call("close_order", {}, call_id="close")],
            ]
        ),
        tool_use_behavior={"stop_at_tool_names": ["close_order"]},
    )
    held = await Runner.run(shop, "Ship and refund.")
    assert together.is_set() and effects == []
    state = await RunState.from_string(shop, held.to_state().to_string())
    requests = {item.agent.name: item for item in state.get_interruptions()}
    assert requests["Shipping"].reviewers == ("manager.Shipping",)
    assert requests["Returns"].reviewers == ("manager.Returns",)
    state.approve(requests["Shipping"])
    state.reject(requests["Returns"])
    result = await Runner.run(shop, state)
    assert result.final_output == "Closed." and effects == ["Shipping", "Shop"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem,settings",
    [
        ("missing", RunConfig),
        pytest.param("missing", LoggedFinanceDefault, id="overridden-finance-default"),
        pytest.param("missing", RegionalSettings, id="slotted-finance-settings"),
        ("removed", RunConfig),
        ("disabled", RunConfig),
        ("static_decoy", RunConfig),
        ("invoker", RunConfig),
    ],
)
async def test_missing_live_route_holds_both_effects(
    monkeypatch: pytest.MonkeyPatch, problem: str, settings: type[RunConfig]
) -> None:
    effects: list[str] = []
    config = settings(plugins=[_finance()])
    desk = Agent[str](name="Desk")
    returns = Agent[str](name="Returns")
    shop = _shop(desk, returns, effects, returns_config=config)
    held = await Runner.run(shop, "Help.")
    state = await _approve(shop, held.to_state().to_string())
    (audited,) = desk.tools
    assert isinstance(audited, FunctionTool)

    async def open_for_returns(ctx: RunContextWrapper[str], agent: AgentBase[str]) -> bool:
        return ctx.context == "returns-open"

    audited.is_enabled = open_for_returns
    with monkeypatch.context() as outage:
        if problem == "missing":
            outage.setattr(config, "plugins", [])
        elif problem == "removed":
            outage.setattr(desk, "tools", [])
        elif problem == "disabled":
            outage.setattr(audited, "is_enabled", False)
        else:
            live = returns.as_tool("refund", "Partner's wrapper.", run_config=RunConfig())
            if problem == "invoker":
                # The tool still carries metadata about its former target.
                outage.setattr(audited, "on_invoke_tool", live.on_invoke_tool)
            else:
                outage.setattr(desk, "get_all_tools", AsyncMock(return_value=[live]))
        with pytest.raises(PluginError, match="returns.refunds"):
            await Runner.run(shop, state, context="returns-open", run_config=_one_at_a_time())
        assert effects == []

    done = await Runner.run(shop, state, context="returns-open", run_config=_one_at_a_time())
    assert done.interruptions == []
    assert sorted(effects) == ["pay", "ship"]


@pytest.mark.asyncio
async def test_cancellation_preserves_checks_required_by_a_nested_agent() -> None:
    effects: list[str] = []
    desk = Agent[str](name="Desk")
    returns = Agent[str](name="Returns")
    policy = RunConfig()
    shop = _shop(desk, returns, effects, returns_config=policy)
    (pay,) = returns.tools
    assert isinstance(pay, FunctionTool)
    pay.needs_approval = True
    policy.plugins = [_finance(pay)]  # Today's small purchase needs only native approval.
    state = (await Runner.run(shop, "Help.")).to_state()
    requests = state.get_interruptions()
    assert {q.tool_name for q in requests} == {"pay", "ship"}
    for q in requests:
        assert not q.reviewers
        state.approve(q)
    original = state.to_string()

    policy.plugins = []
    state = await RunState.from_string(shop, original)
    shift = Runner.run_streamed(shop, state)
    shift.cancel()
    async for _ in shift.stream_events():
        pass
    with pytest.raises(PluginError, match="latest verified checkpoint"):
        shift.to_state()
    with pytest.raises(PluginError, match="returns.refunds"):
        await Runner.run(shop, state)
    assert effects == []

    policy.plugins = [_finance()]  # Tomorrow's policy also requires a supervisor.
    held = (await Runner.run(shop, state)).to_state()
    (refund,) = held.get_interruptions()
    assert refund.tool_name == "pay" and refund.reviewers
    assert "pay" not in effects
    held.reject(refund)
    done = await Runner.run(shop, held)
    assert not done.interruptions
    assert effects == ["ship"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outage", ["desk closes", "binding expires"])
async def test_returns_can_close_after_an_approved_shipment(outage: str) -> None:
    effects: list[str] = []
    config = RunConfig(plugins=[_finance()])
    desk = Agent[str](name="Desk")
    returns = Agent[str](name="Returns")
    shop = _shop(desk, returns, effects, returns_config=config)
    held = await Runner.run(shop, "Ship and refund.")
    state = await _approve(shop, held.to_state().to_string())

    if outage == "desk closes":

        def still_open(ctx: RunContextWrapper[str], agent: AgentBase[str]) -> bool:
            if "ship" in effects:
                effects.append("closed")
                return False
            return True

        (route,) = desk.tools
        assert isinstance(route, FunctionTool)
        route.is_enabled = still_open
    else:

        def expires(order: object) -> str:
            effects.append("expired")
            config.plugins = ()
            return "Refund."

        desk.tools = [
            returns.as_tool("refund", "Refund.", run_config=config, input_builder=expires)
        ]

    with pytest.raises(PluginError, match="returns.refunds"):
        await Runner.run(shop, state, run_config=_one_at_a_time())
    assert effects == ["ship", "closed" if outage == "desk closes" else "expired"]


@pytest.mark.asyncio
@pytest.mark.parametrize("protected", [True, False], ids=["finance", "ordinary"])
async def test_returns_inventory_sees_only_the_order_the_shop_forwarded(
    monkeypatch: pytest.MonkeyPatch, protected: bool
) -> None:
    effects: list[str] = []
    desk = Agent[str](name="Desk")
    returns = Agent[str](name="Returns")
    config = RunConfig(plugins=[_finance()] if protected else ())
    shop = _shop(desk, returns, effects, returns_config=config)
    other = Agent[str](name="Catalog")
    unused = AsyncMock(side_effect=AssertionError("The order never visited Catalog."))
    monkeypatch.setattr(other, "get_all_tools", unused)
    shop.tools.append(other.as_tool("catalog", "Read prices."))
    route = shop.tools[1]
    assert isinstance(route, FunctionTool)
    invoke = route.on_invoke_tool
    private = "Order 12\nShop books"
    received: list[tuple[str, list[str]]] = []

    async def forward_order(ctx: ToolContext[str], args: str) -> object:
        view = copy(ctx)
        view.context = ctx.context.splitlines()[0]
        return await invoke(view, args)

    def local(ctx: RunContextWrapper[str], agent: AgentBase[str]) -> bool:
        received.append((ctx.context, effects.copy()))
        return ctx.context == "Order 12"

    backup = RequiredChecks(
        Plugin[str](name="finance", version="1", check_tool=lambda *_: pytest.fail("Unused desk")),
        policy_id="returns.refunds",
    )
    route.on_invoke_tool = forward_order
    (usual,) = desk.tools
    assert isinstance(usual, FunctionTool)
    usual.is_enabled = local
    desk.tools.append(
        returns.as_tool(
            "refund",
            "Regional office.",
            is_enabled=lambda ctx, agent: not local(ctx, agent),
            run_config=RunConfig(plugins=[backup] if protected else ()),
        )
    )
    paused = await Runner.run(shop, "Help.", context=private)
    state = paused.to_state()
    for request in paused.interruptions:
        state.approve(request)
    saved = state.to_string(context_serializer=lambda text: {"order": text})
    state = await RunState.from_string(shop, saved, context_deserializer=lambda d: d["order"])
    assert {ctx for ctx, _ in received} == {"Order 12"}
    received.clear()

    if protected:
        with monkeypatch.context() as outage:
            outage.setattr(config, "plugins", [])
            with pytest.raises(PluginError, match="returns.refunds"):
                await Runner.run(shop, state, context=private, run_config=_one_at_a_time())
            assert not received and not effects

    await Runner.run(shop, state, context=private, run_config=_one_at_a_time())
    assert received and all(visit == ("Order 12", ["ship"]) for visit in received)
    assert effects == ["ship", "pay"]
    unused.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("install", ["shop", "returns"])
async def test_recover_in_sandbox_with_a_known_finance_installation(
    monkeypatch: pytest.MonkeyPatch, install: str
) -> None:
    effects: list[str] = []
    returns = SandboxAgent[str](name="Returns", capabilities=[])
    finance = RunConfig(plugins=[_finance()], sandbox={"session": scripted_sandbox_session()})
    desk = SandboxAgent[str](name="Desk", capabilities=[])
    original = _shop(
        desk,
        returns,
        effects,
        desk_config=RunConfig(sandbox={"session": scripted_sandbox_session()}),
        returns_config=finance,
    )
    held = await Runner.run(original, "Help.")
    order = (await _approve(original, held.to_state().to_string())).to_string()
    prepared: list[str] = []
    prepare = SandboxRuntime.prepare_agent

    async def record(runtime: SandboxRuntime[Any], **kwargs: Any) -> Any:
        if isinstance(agent := kwargs["current_agent"], SandboxAgent):
            prepared.append(agent.name)
        return await prepare(runtime, **kwargs)

    monkeypatch.setattr(SandboxRuntime, "prepare_agent", record)
    with pytest.raises(PluginError, match="returns.refunds.*starting Agent"):
        await Runner.run(original, await RunState.from_string(original, order))
    assert prepared == effects == []

    finance.plugins = []
    if install == "shop":
        original.plugins = [_finance(*original.tools, *desk.tools)]
    else:
        returns.plugins = [_finance()]
    restored = await RunState.from_string(original, order)
    done = await Runner.run(original, restored, run_config=_one_at_a_time())
    assert done.interruptions == []
    assert prepared == ["Desk", "Returns"]
    assert sorted(effects) == ["pay", "ship"]
