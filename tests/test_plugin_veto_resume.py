from __future__ import annotations

from dataclasses import replace

import pytest

from agents import (
    Agent,
    AgentHookContext,
    AgentHooks,
    RunConfig,
    RunContextWrapper,
    Runner,
    RunState,
    handoff,
)
from agents.decorators import tool
from agents.plugins import (
    Plugin,
    PluginDecision,
    PluginDeniedError,
    PluginError,
    RequiredChecks,
    VetoDecision,
)
from agents.testing import ScriptedModel, assistant_message, function_call

from .utils.hitl import consume_stream


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "hook, hold",
    [("before_handoff", True), ("before_output", True), ("before_output", False)],
    ids=["hold transfer", "hold email", "release"],
)
async def test_resume_uses_todays_checks_inside_a_delegate(
    streamed: bool, hook: str, hold: bool
) -> None:
    effects: list[str] = []

    @tool(needs_approval=True)
    def address() -> str:
        effects.append("address")
        return "Verified"

    async def transfer(ctx: RunContextWrapper[None]) -> None:
        effects.append("transfer")

    class Send(AgentHooks[None]):
        async def on_end(self, context: AgentHookContext[None], agent: Agent, output: str) -> None:
            effects.append(f"sent {output}")

    def worker(plugin: Plugin[None], model: ScriptedModel) -> Agent[None]:
        delivery = Agent[None](name="Delivery", model=model, hooks=Send())
        route = handoff(delivery, tool_name_override="dispatch", on_handoff=transfer)
        clerk = Agent[None](name="Clerk", model=model, tools=[address], handoffs=[route])
        return Agent[None](
            name="Shop",
            model=model,
            tools=[clerk.as_tool("ask", "Ask the clerk", run_config=RunConfig())],
            tool_use_behavior="stop_on_first_tool",
            plugins=[RequiredChecks(plugin, policy_id="shop.send.v1")],
        )

    yesterday = Plugin[None](
        name="release", version="1.0", before_handoff=lambda *_: None, before_output=lambda *_: None
    )
    model = ScriptedModel(
        [
            [function_call("ask", {"input": "Send a report"}, call_id="ask")],
            [
                function_call("address", {}, call_id="read"),
                function_call("dispatch", {}, call_id="refer"),
            ],
        ]
    )
    paused = await Runner.run(worker(yesterday, model), "Send")
    assert [i.tool_name for i in paused.interruptions] == ["address"]
    assert effects == []

    async def resume(shop: Agent[None], state: RunState) -> object:
        if streamed:
            result = Runner.run_streamed(shop, state)
            await consume_stream(result)
            return result.final_output
        return (await Runner.run(shop, state)).final_output

    def check(*_: object) -> VetoDecision:
        return PluginDecision.DENY if hold else None

    if hook == "before_handoff":
        incomplete = replace(yesterday, before_handoff=None)
        today = replace(yesterday, version="1.1", before_handoff=check)
    else:
        incomplete = replace(yesterday, before_output=None)
        today = replace(yesterday, version="1.1", before_output=check)

    unused = ScriptedModel([])
    missing = worker(incomplete, unused)
    state = await RunState.from_string(missing, paused.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    with pytest.raises(PluginError, match=rf"shop\.send\.v1.*{hook}"):
        await resume(missing, state)
    assert not unused.calls and effects == []

    current_model = ScriptedModel([[assistant_message("Report")]])
    current = worker(today, current_model)
    restored = await RunState.from_string(current, state.to_string())
    if hold:
        with pytest.raises(PluginDeniedError, match=rf"release 1\.1.*{hook}"):
            await resume(current, restored)
        if hook == "before_handoff":
            assert effects == ["address"] and not current_model.calls
        else:
            assert effects == ["address", "transfer"]
    else:
        assert await resume(current, restored) == "Report"
        assert effects == ["address", "transfer", "sent Report"]
