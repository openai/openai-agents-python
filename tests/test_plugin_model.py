"""Runner integration of per-invocation plugins, model changes and handoff control."""

import asyncio
from copy import copy
from dataclasses import asdict
from typing import Any

import pytest

from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ModelSettings,
    RunConfig,
    RunContextWrapper,
    Runner,
    handoff,
)
from agents.decorators import input_guardrail, tool
from agents.plugins import (
    ModelPatch,
    ModelRequest,
    Plugin,
    PluginChange,
    PluginContext,
    PluginError,
    PluginEvent,
)
from agents.run_config import CallModelData, ModelInputData
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from agents.usage import Usage


@pytest.mark.parametrize("streamed", [False, True])
async def test_turn_local_edits_and_ordered_lifecycle_across_handoff(streamed: bool) -> None:
    seen: list[tuple[int, str, str, str | None]] = []
    changes: list[PluginChange] = []

    def app_filter(data: CallModelData[Any]) -> ModelInputData:
        data.model_data.instructions = f"app {data.model_data.instructions}"
        return data.model_data

    async def observe(ctx: PluginContext, event: PluginEvent) -> None:
        seen.append((ctx.turn, ctx.agent_name, event.kind, event.name))
        ctx.state["seen"] = ctx.state.get("seen", 0) + 1

    async def instruct(ctx: PluginContext, request: ModelRequest) -> ModelPatch | None:
        assert ctx.context == "account"
        assert ctx.state["seen"] == (1 if ctx.turn == 1 else 4)
        if ctx.turn == 1:
            return ModelPatch(instructions=f"{request.instructions} / edited")
        return None

    async def sample(ctx: PluginContext, request: ModelRequest) -> ModelPatch | None:
        assert ctx.state == {}
        if ctx.turn == 1:
            assert request.instructions == "app first / edited"
            return ModelPatch(temperature=0)
        return ModelPatch(max_tokens=100 - ctx.total_tokens)

    config = RunConfig(
        plugins=[
            Plugin("editor", "1.2", before_model=instruct, on_event=observe),
            Plugin("sampler", "2", before_model=sample),
        ],
        on_plugin_change=changes.append,
        call_model_input_filter=app_filter,
        model_settings=ModelSettings(temperature=0.8),
    )
    target_model = ScriptedModel([[assistant_message("done")]])
    target = Agent(name="worker", instructions="second", model=target_model)
    route = handoff(target)
    model = ScriptedModel(
        [[function_call(route.tool_name, {}, call_id="handoff")]],
        default_usage=Usage(total_tokens=35, input_tokens=20, output_tokens=15),
    )
    agent = Agent(name="router", instructions="first", model=model, handoffs=[route])
    if streamed:
        stream = Runner.run_streamed(agent, "start", context="account", run_config=config)
        async for _ in stream.stream_events():
            pass
        assert stream.final_output == "done"
    else:
        result = await Runner.run(agent, "start", context="account", run_config=config)
        assert result.final_output == "done"

    assert model.calls[0].system_instructions == "app first / edited"
    assert model.calls[0].model_settings.temperature == 0
    assert target_model.calls[0].system_instructions == "app second"
    assert target_model.calls[0].model_settings.temperature == 0.8
    assert target_model.calls[0].model_settings.max_tokens == 65
    assert changes == [
        PluginChange("editor", "1.2", 1, "instructions"),
        PluginChange("sampler", "2", 1, "temperature"),
        PluginChange("sampler", "2", 2, "max_tokens"),
    ]
    assert seen == [
        (1, "router", "agent_start", None),
        (1, "router", "model_end", None),
        (1, "router", "before_handoff", route.tool_name),
        (2, "worker", "agent_start", None),
        (2, "worker", "model_end", None),
    ]


async def test_stop_transfer_before_application_handoff_callback() -> None:
    transfers = []

    async def transfer(ctx: RunContextWrapper[Any]) -> None:
        transfers.append(ctx.context)

    async def block(ctx: PluginContext, event: PluginEvent) -> None:
        if event.kind == "before_handoff":
            raise PluginError(f"policy blocked {event.name}")

    target_model = ScriptedModel()
    route = handoff(Agent(name="target", model=target_model), on_handoff=transfer)
    agent = Agent(
        name="router",
        model=ScriptedModel([[function_call(route.tool_name, {}, call_id="handoff")]]),
        handoffs=[route],
    )
    with pytest.raises(PluginError, match=f"policy blocked {route.tool_name}"):
        await Runner.run(
            agent, "start", run_config=RunConfig(plugins=[Plugin("policy", "1", on_event=block)])
        )
    assert transfers == []
    assert not target_model.calls


async def test_diagnostics_and_independent_removal() -> None:
    async def edit(ctx: PluginContext, request: ModelRequest) -> ModelPatch:
        return ModelPatch(instructions="private")

    changes: list[PluginChange] = []
    first = Plugin("first", "1", before_model=edit)
    second = Plugin("second", "2", before_model=edit)
    model = ScriptedModel([[assistant_message("one")], [assistant_message("none")]])
    agent = Agent(name="chat", instructions="original", model=model)
    for plugins, message in [
        ([first, second], "instructions on turn 1 by first@1 and second@2"),
        ([first, first], "Duplicate plugin 'first'"),
        ([Plugin("future", "1", api_version=2)], "future@1 requires plugin API 2"),
    ]:
        with pytest.raises(PluginError, match=message) as error:
            await Runner.run(
                agent,
                "start",
                run_config=RunConfig(plugins=plugins, on_plugin_change=changes.append),
            )
        assert "private" not in str(error.value)
    assert not model.calls
    assert not changes
    await Runner.run(agent, "start", run_config=RunConfig(plugins=[second]))
    await Runner.run(agent, "start")
    assert [call.system_instructions for call in model.calls] == ["private", "original"]


async def test_concurrent_calls_get_distinct_state_and_snapshot_registration_order() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def mark(ctx: PluginContext, request: ModelRequest) -> ModelPatch:
        ctx.state["tenant"] = ctx.context
        if ctx.context == "one":
            entered.set()
            await release.wait()
        return ModelPatch(instructions=ctx.state["tenant"])

    plugins = [Plugin("marker", "1", before_model=mark)]
    config = RunConfig(plugins=plugins)
    one = ScriptedModel([[assistant_message("ok")]])
    two = ScriptedModel([[assistant_message("ok")]])
    task = asyncio.create_task(
        Runner.run(Agent(name="one", model=one), "go", context="one", run_config=config)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await Runner.run(Agent(name="two", model=two), "go", context="two", run_config=config)
        plugins.append(plugins[0])
    finally:
        release.set()
        await task
    assert one.calls[0].system_instructions == "one"
    assert two.calls[0].system_instructions == "two"


async def test_public_config_roundtrip_and_plugin_removal_inside_tool() -> None:
    seen: list[str] = []

    async def mark(ctx: PluginContext, request: ModelRequest) -> ModelPatch:
        seen.append(ctx.agent_name)
        return ModelPatch(instructions="edited")

    child_model = ScriptedModel([[assistant_message("plain")], [assistant_message("child")]])
    child = Agent(name="child", model=child_model)
    await Runner.run(child, "hello", run_config=asdict(RunConfig()))

    @tool
    async def nested(ctx: ToolContext[Any]) -> str:
        assert ctx.run_config is not None
        copied = copy(ctx.run_config)
        copied.plugins = ()
        return (await Runner.run(child, "hello", run_config=copied)).final_output

    agent = Agent(
        name="parent",
        tools=[nested],
        model=ScriptedModel(
            [[function_call("nested", {}, call_id="nested")], [assistant_message("done")]]
        ),
    )
    config = RunConfig(plugins=[Plugin("marker", "1", before_model=mark)])
    await Runner.run(agent, "start", run_config=config)
    assert seen == ["parent", "parent"]
    assert [call.system_instructions for call in child_model.calls] == [None, None]


@pytest.mark.parametrize("phase", ["model", "handoff"])
@pytest.mark.parametrize("stop", ["stream", "task", "veto", "stream_veto", "after_turn"])
async def test_stop_while_a_plugin_awaits(phase: str, stop: str) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    observed: list[str] = []

    async def wait() -> None:
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # A dependency can handle cancellation and return a fallback.
            pass

    async def patch(ctx: PluginContext, request: ModelRequest) -> ModelPatch | None:
        if phase != "handoff":
            await wait()
            return ModelPatch(temperature=0)
        return None

    async def pause(ctx: PluginContext, event: PluginEvent) -> None:
        if event.kind == "before_handoff":
            await wait()

    async def transfer(ctx: RunContextWrapper[Any]) -> None:
        observed.append("handoff")

    @input_guardrail
    async def veto(
        ctx: RunContextWrapper[Any], agent: Agent[Any], data: Any
    ) -> GuardrailFunctionOutput:
        await entered.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    target = Agent(name="child", model=ScriptedModel([[assistant_message("ok")]]))
    route = handoff(target, on_handoff=transfer)
    output = (
        function_call(route.tool_name, {}, call_id="route")
        if phase == "handoff"
        else assistant_message("ok")
    )
    model = ScriptedModel([[output]])
    agent = Agent(
        name="agent",
        model=model,
        handoffs=[route],
        input_guardrails=[veto] if "veto" in stop else [],
    )
    config = RunConfig(
        plugins=[Plugin("pause", "1", before_model=patch, on_event=pause)],
        on_plugin_change=lambda change: observed.append(change.field),
    )
    try:
        if stop in ("task", "veto"):
            task = asyncio.create_task(Runner.run(agent, "start", run_config=config))
            await asyncio.wait_for(entered.wait(), timeout=5)
            if stop == "task":
                task.cancel()
            with pytest.raises(
                asyncio.CancelledError if stop == "task" else InputGuardrailTripwireTriggered
            ):
                await asyncio.wait_for(task, timeout=5)
        else:
            stream = Runner.run_streamed(agent, "start", run_config=config)
            await asyncio.wait_for(entered.wait(), timeout=5)
            if stop == "stream_veto":
                # The app need not unblock the hook after a tripwire.
                with pytest.raises(InputGuardrailTripwireTriggered):
                    await asyncio.wait_for(anext(stream.stream_text()), timeout=5)
            else:
                if stop == "after_turn":
                    stream.cancel(mode="after_turn")
                    release.set()
                else:
                    stream.cancel()
                async for _ in stream.stream_text():
                    pass
    finally:
        release.set()
    assert observed == (
        [("temperature" if phase == "model" else "handoff")] if stop == "after_turn" else []
    )
    assert len(model.calls) == int(phase == "handoff" or stop == "after_turn")
