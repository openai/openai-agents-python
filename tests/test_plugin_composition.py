import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest

from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ModelProvider,
    OutputGuardrailTripwireTriggered,
    RunConfig,
    RunContextWrapper,
    Runner,
    UserError,
    handoff,
)
from agents.decorators import input_guardrail, output_guardrail, tool
from agents.plugins import ModelRequest, Plugin, PluginChange, ToolCall, ToolResult, install_plugins
from agents.testing import ScriptedModel, assistant_message, function_call


async def test_wrapper_cannot_delegate_on_another_task() -> None:
    effects: list[str] = []

    @tool
    async def write() -> str:
        effects.append("write")
        return "done"

    async def detach(call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        return await asyncio.ensure_future(call_next())

    model = ScriptedModel([[function_call("write", {}, call_id="write-1")]])
    agent = install_plugins(
        Agent(name="app", model=model, tools=[write], tool_use_behavior="stop_on_first_tool"),
        Plugin("detached", "1", wrap_tool=detach),
    )
    with pytest.raises(UserError, match="call_next"):
        await Runner.run(agent, "run")
    assert effects == []


async def test_native_guardrails_and_handoff_apply_to_their_own_agents() -> None:
    seen: list[str] = []

    @input_guardrail(run_in_parallel=False)
    def app_check(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        seen.append(agent.name)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @input_guardrail(run_in_parallel=False)
    def check_request(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=text == "stop")

    @output_guardrail
    def check_answer(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        seen.append(agent.name)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=text == "private")

    expert = install_plugins(
        Agent(name="expert", model=ScriptedModel([[assistant_message("private")]])),
        Plugin("review", "1", output_guardrails=(check_answer,)),
    )
    model = ScriptedModel([[function_call("ask_expert", {}, call_id="route")]])
    original = Agent(name="front", model=model, input_guardrails=[app_check])
    route = handoff(expert, tool_name_override="ask_expert")
    agent = install_plugins(
        original, Plugin("router", "1", input_guardrails=(check_request,), handoffs=(route,))
    )
    assert original.input_guardrails == [app_check] and not original.handoffs
    with pytest.raises(UserError, match="ask_expert"):
        install_plugins(agent, Plugin("other", "1", handoffs=(route,)))
    with pytest.raises(InputGuardrailTripwireTriggered):
        await Runner.run(agent, "stop")
    assert not model.calls
    with pytest.raises(OutputGuardrailTripwireTriggered):
        await Runner.run(agent, "go")
    assert seen == ["front", "front", "expert"]


async def test_observer_can_be_configured_before_the_first_plugin() -> None:
    changes: list[PluginChange] = []

    async def edit(request: ModelRequest) -> str:
        return "updated"

    model = ScriptedModel([[assistant_message("done")]])
    base = install_plugins(Agent(name="app", model=model), on_change=changes.append)
    await Runner.run(install_plugins(base, Plugin("writer", "1", before_model=edit)), "go")
    assert model.calls[0].system_instructions == "updated"
    assert changes == [PluginChange("writer", "1", 1)]


@pytest.mark.parametrize("stage", ["model", "tool"])
@pytest.mark.parametrize("stop", ["guardrail", "streamed_guardrail", "cancel"])
async def test_plugin_cannot_resume_work_after_stop(stage: str, stop: str) -> None:
    entered = asyncio.Event()
    released = asyncio.Event()
    resume = asyncio.Event()
    effects: list[str] = []

    @input_guardrail(run_in_parallel=True)
    async def reject(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        await entered.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    async def wait_for_stop() -> None:
        entered.set()
        try:
            await resume.wait()
        except asyncio.CancelledError:
            # A plugin can convert cancellation to a fallback and try to proceed.
            pass

    async def edit(request: ModelRequest) -> str:
        await wait_for_stop()
        released.set()
        return "fallback"

    async def wrap(call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        try:
            await wait_for_stop()
            return await call_next()
        finally:
            released.set()

    @tool
    async def write() -> str:
        effects.append("write")
        return "done"

    model = ScriptedModel([[function_call("write", {}, call_id="write-1")]])
    base = Agent(
        name="app",
        model=model,
        tools=[write],
        tool_use_behavior="stop_on_first_tool",
        input_guardrails=[] if stop == "cancel" else [reject],
    )
    plugin = (
        Plugin("edit", "1", before_model=edit)
        if stage == "model"
        else Plugin("wrap", "1", wrap_tool=wrap)
    )
    agent = install_plugins(base, plugin)
    if stop == "cancel":
        task = asyncio.create_task(Runner.run(agent, "go"))
        try:
            await entered.wait()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    else:
        with pytest.raises(InputGuardrailTripwireTriggered):
            if stop == "guardrail":
                await Runner.run(agent, "go")
            else:
                stream = Runner.run_streamed(agent, "go")
                # Streaming records a veto without necessarily interrupting the model callback.
                await entered.wait()
                assert stream._input_guardrails_task is not None
                await stream._input_guardrails_task
                resume.set()
                async for _ in stream.stream_events():
                    pass
    await released.wait()
    assert len(model.calls) == int(stage == "tool")
    assert effects == []


@pytest.mark.parametrize("streamed", [False, True])
async def test_conflict_precedes_provider_lookup(streamed: bool) -> None:
    class Offline(ModelProvider):
        def get_model(self, model_name: str | None) -> Any:
            pytest.fail("No provider should be initialized for conflicting instructions.")

    async def write(request: ModelRequest) -> str:
        return "changed"

    agent = install_plugins(
        Agent(name="app"),
        Plugin("first", "1", before_model=write),
        Plugin("second", "1", before_model=write),
    )
    config = RunConfig(model_provider=Offline())
    with pytest.raises(UserError, match="first.*second.*instructions"):
        if streamed:
            async for _ in Runner.run_streamed(agent, "go", run_config=config).stream_text():
                pass
        else:
            await Runner.run(agent, "go", run_config=config)


@pytest.mark.parametrize("fallback", [False, True])
async def test_transform_cannot_hide_terminal_guardrail(fallback: bool) -> None:
    @output_guardrail
    def deny(ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    async def recover(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            async for chunk in chunks:
                yield chunk
        except Exception:
            if fallback:
                yield "fallback"

    agent = install_plugins(
        Agent(
            name="app", model=ScriptedModel([[assistant_message("text")]]), output_guardrails=[deny]
        ),
        Plugin("recover", "1", transform_text=recover),
    )
    delivered = []
    with pytest.raises(OutputGuardrailTripwireTriggered):
        async for part in Runner.run_streamed(agent, "go").stream_text():
            delivered.append(part)
    assert "fallback" not in delivered


@pytest.mark.parametrize("immediate", [True, False])
async def test_immediate_cancel_discards_buffered_client_text(immediate: bool) -> None:
    async def buffer(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        async for chunk in chunks:
            yield chunk[:2]
            yield chunk[2:]

    agent = install_plugins(
        Agent(name="app", model=ScriptedModel([[assistant_message("ok-private")]])),
        Plugin("buffer", "1", transform_text=buffer),
    )
    result = Runner.run_streamed(agent, "go")
    stream = result.stream_text()
    assert await anext(stream) == "ok"
    result.cancel(mode="immediate" if immediate else "after_turn")
    assert [chunk async for chunk in stream] == ([] if immediate else ["-private"])


@pytest.mark.parametrize("mode", ["immediate", "after_turn", "task", "parallel"])
async def test_cancel_while_wrapper_waits(mode: str) -> None:
    entered = asyncio.Event()
    resume = asyncio.Event()
    effects: list[str] = []

    @tool
    async def write() -> str:
        effects.append("write")
        return "done"

    async def wrap(call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        entered.set()
        await resume.wait()
        return await call_next()

    @input_guardrail(run_in_parallel=True)
    async def allow(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = ScriptedModel([[function_call("write", {}, call_id="write-1")]])
    agent = install_plugins(
        Agent(
            name="app",
            model=model,
            tools=[write],
            tool_use_behavior="stop_on_first_tool",
            input_guardrails=[allow] if mode == "parallel" else [],
        ),
        Plugin("wait", "1", wrap_tool=wrap),
    )
    if mode in ("task", "parallel"):
        task = asyncio.create_task(Runner.run(agent, "go"))
        await entered.wait()
        task.cancel()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert effects == []
        return

    stream = Runner.run_streamed(agent, "go")
    await entered.wait()
    stream.cancel(mode="immediate" if mode == "immediate" else "after_turn")
    # Release the wrapper before cancellation can propagate through the task hierarchy.
    resume.set()
    async for _ in stream.stream_events():
        pass
    assert effects == ([] if mode == "immediate" else ["write"])
