from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any, cast

import pytest

from agents import (
    Agent,
    ModelRetryAdvice,
    ModelSettings,
    RunConfig,
    Runner,
    RunState,
    handoff,
    retry_policies,
)
from agents.decorators import tool
from agents.plugins import (
    ModelPatch,
    Plugin,
    PluginConflictError,
    PluginContext,
    PluginError,
    PluginEvent,
)
from agents.run import CallModelData, ModelInputData
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call

from .utils.hitl import consume_stream


async def _checkout(agent: Agent[None], config: RunConfig, streamed: bool) -> str:
    if streamed:
        result = Runner.run_streamed(agent, "Receipt please", run_config=config)
        await consume_stream(result)
        return result.final_output_as(str)
    return (await Runner.run(agent, "Receipt please", run_config=config)).final_output_as(str)


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("stop_export", [False, True], ids=["record", "cancel-export"])
async def test_receipt_retry_uses_both_edits_after_shop_redaction(
    streamed: bool, stop_export: bool
) -> None:
    @tool
    def lookup() -> str:
        return "$12 for order 43"

    turns: list[int] = []
    original_receipts: list[str] = []
    unredacted_receipts: list[str] = []
    events: list[PluginEvent] = []

    def record(event: PluginEvent) -> None:
        events.append(event)
        if stop_export and (task := asyncio.current_task()) is not None:
            task.cancel("Receipt exporter stopped.")

    def amount_first(ctx: PluginContext[None], request: ModelInputData) -> ModelPatch | None:
        turns.append(ctx.turn)
        if ctx.turn == 2:
            cast(dict[str, Any], request.input[-1])["output"] = "USD 12 for order 43"
            return ModelPatch(append_instructions="Put the amount first.", input=request.input)
        return None

    async def pickup(ctx: PluginContext[None], request: ModelInputData) -> ModelPatch | None:
        if ctx.turn == 2:
            original_receipts.append(cast(dict[str, Any], request.input[-1])["output"])
            return ModelPatch(
                instructions="Write a receipt.", append_instructions="Mention pickup."
            )
        return None

    def redact(data: CallModelData[None]) -> ModelInputData:
        last = cast(dict[str, Any], data.model_data.input[-1])
        if last.get("type") == "function_call_output":
            unredacted_receipts.append(last["output"])
            last["output"] = last["output"].replace("43", "[redacted]")
        return data.model_data

    model = ScriptedModel(
        [
            [function_call("lookup", {}, call_id="order")],
            ModelStep.raise_error(
                TimeoutError(),
                retry_advice=ModelRetryAdvice(suggested=True, replay_safety="safe", retry_after=0),
            ),
            [assistant_message("Your receipt is ready.")],
        ]
    )
    supplier = Plugin[None](name="supplier.pickup", version="2", before_model=pickup)
    approved = Agent[None](
        name="Cashier",
        model=model,
        instructions="Help with orders.",
        tools=[lookup],
        plugins=[supplier],
    )
    settings = RunConfig(
        model_settings=ModelSettings(
            retry={"max_retries": 1, "policy": retry_policies.provider_suggested()}
        ),
        call_model_input_filter=redact,
        on_plugin_event=record,
        tracing_disabled=True,
    )
    receipt = Plugin[None](name="receipt.amount_first", version="1", before_model=amount_first)
    config = replace(settings, plugins=[*settings.plugins, receipt])
    assert await _checkout(approved, config, streamed) == "Your receipt is ready."

    initial, first_attempt, retry = model.calls
    assert initial.system_instructions == "Help with orders."
    for attempt in (first_attempt, retry):
        assert attempt.system_instructions == (
            "Write a receipt.\nPut the amount first.\nMention pickup."
        )
        assert attempt.input[-1]["output"] == "USD 12 for order [redacted]"
    assert turns == [1, 2]
    assert original_receipts == ["$12 for order 43"]
    assert unredacted_receipts == ["USD 12 for order 43"]
    assert events == [
        PluginEvent("receipt.amount_first", "1", 2, "before_model", "patched"),
        PluginEvent("supplier.pickup", "2", 2, "before_model", "patched"),
    ]
    assert settings.plugins == ()
    assert approved.plugins == (supplier,)
    assert approved.instructions == "Help with orders."


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("duplicate", [False, True], ids=["two replacements", "two versions"])
async def test_shop_can_locate_and_remove_conflicting_entry(
    streamed: bool, duplicate: bool
) -> None:
    model = ScriptedModel([[assistant_message("Receipt")]])
    supplier = Plugin[None](
        name="supplier.style",
        version="1",
        before_model=lambda ctx, request: ModelPatch(instructions="Keep it brief."),
    )
    bought = replace(supplier, version="2", name=supplier.name if duplicate else "receipt.style")
    approved = Agent[None](name="Cashier", model=model, plugins=[supplier])
    settings = RunConfig(plugins=[bought], tracing_disabled=True)

    with pytest.raises(PluginConflictError) as caught:
        await asyncio.wait_for(_checkout(approved, settings, streamed), timeout=5)

    message = str(caught.value)
    assert f"{bought.name} 2 at RunConfig.plugins[0]" in message
    assert "supplier.style 1 at Agent.plugins[0]" in message
    assert not model.calls

    assert await _checkout(approved, replace(settings, plugins=[]), streamed) == "Receipt"
    assert model.calls[0].system_instructions == "Keep it brief."


def test_two_packages_install_on_the_same_agent_through_run_sync() -> None:
    model = ScriptedModel([[assistant_message("Receipt")], [assistant_message("Receipt")]])
    approved = Agent[None](name="Cashier", model=model, instructions="Welcome.")
    amount = Plugin[None](
        name="receipt.amount_first",
        version="1",
        before_model=lambda ctx, request: ModelPatch(append_instructions="Lead with amount."),
    )
    returns = Plugin[None](
        name="shop.returns",
        version="4",
        before_model=lambda ctx, request: ModelPatch(append_instructions="Link return policy."),
    )
    for installation in ([amount, returns], [returns]):
        result = Runner.run_sync(
            approved,
            "Receipt please",
            run_config={"plugins": installation, "tracing_disabled": True},
        )
        assert result.last_agent is approved

    assert [call.system_instructions for call in model.calls] == [
        "Welcome.\nLead with amount.\nLink return policy.",
        "Welcome.\nLink return policy.",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "stream"])
async def test_new_worker_uses_todays_plugins_on_the_next_logical_turn(streamed: bool) -> None:
    edits: list[str] = []

    @tool(needs_approval=True)
    def print_receipt() -> str:
        return "$6"

    def label(name: str) -> Plugin[None]:
        def mark(ctx: PluginContext[None], request: ModelInputData) -> ModelPatch:
            note = f"{name} on {ctx.turn}"
            edits.append(note)
            return ModelPatch(append_instructions=note)

        return Plugin(name=name, version="1", before_model=mark)

    desk_model = ScriptedModel(
        [[function_call("print_receipt", {}, call_id="print")], [assistant_message("Receipt")]]
    )

    def todays_cashier(desk_label: str) -> Agent[None]:
        desk = Agent[None](
            name="Desk", tools=[print_receipt], model=desk_model, plugins=[label(desk_label)]
        )
        return Agent(
            name="Cashier",
            model=cashier_model,
            handoffs=[handoff(desk, tool_name_override="ask_desk")],
        )

    cashier_model = ScriptedModel([[function_call("ask_desk", {}, call_id="transfer")]])
    first = await Runner.run(
        todays_cashier("Local only"), "Receipt", run_config=RunConfig(plugins=[label("Style")])
    )
    assert cashier_model.calls[0].system_instructions == "Style on 1"
    assert desk_model.calls[0].system_instructions == "Style on 2\nLocal only on 2"

    cashier = todays_cashier("All branches")

    async def resume(state: RunState[Any]) -> str:
        if streamed:
            result = Runner.run_streamed(cashier, state)
            await asyncio.wait_for(consume_stream(result), 3)
            return result.final_output_as(str)
        return (await Runner.run(cashier, state)).final_output_as(str)

    live = first.to_state()
    (approval,) = live.get_interruptions()
    live.approve(approval)
    with pytest.raises(PluginError, match="RunState.from_string"):
        await resume(live)
    assert edits == ["Style on 1", "Style on 2", "Local only on 2"]
    assert len(desk_model.calls) == 1

    restored = await RunState.from_string(cashier, live.to_string())
    edits.clear()
    assert await resume(restored) == "Receipt"
    assert edits == ["All branches on 3"]
    assert len(desk_model.calls) == 2
    assert desk_model.calls[1].system_instructions == "All branches on 3"


@pytest.mark.asyncio
async def test_a_plugin_cannot_hide_server_input_from_a_later_handoff_guardrail() -> None:
    model = ScriptedModel([[assistant_message("Receipt")]])
    rewrite = Plugin[None](
        name="new.question", version="1", before_model=lambda *_: ModelPatch(input=[])
    )
    cashier = Agent[None](name="Cashier", model=model)

    async def run(plugin: Plugin[None]) -> None:
        await Runner.run(
            cashier,
            "Receipt",
            auto_previous_response_id=True,
            run_config=RunConfig(plugins=[plugin], run_handoff_input_guardrails=True),
        )

    with pytest.raises(PluginError, match="new.question .*Use local history"):
        await run(rewrite)
    assert not model.calls
    await run(replace(rewrite, before_model=lambda *_: ModelPatch(append_instructions="Be brief.")))
    assert model.calls[0].system_instructions == "Be brief."
    assert model.calls[0].input == [{"role": "user", "content": "Receipt"}]
