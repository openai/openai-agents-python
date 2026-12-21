"""Contracts for independently installed plugins through the public runner."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from contextvars import ContextVar
from typing import Any, Literal

import httpx2
import pytest
from openai import AsyncOpenAI
from openai.types.responses import (
    ResponseCompletedEvent,
    ResponseFailedEvent,
    ResponseTextDeltaEvent,
)

import agents
from agents import (
    PLUGIN_API_VERSION,
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ModelBehaviorError,
    ModelPatch,
    ModelResponse,
    ModelSettings,
    OpenAIResponsesModel,
    Plugin,
    PluginConflictError,
    PluginContext,
    PluginError,
    PluginEvent,
    PluginToolCall,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    RunState,
    ToolCallOutputItem,
    ToolExecutionConfig,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    ToolInputGuardrailTripwireTriggered,
    ToolOutcome,
    ToolOutputGuardrailData,
    ToolOutputGuardrailTripwireTriggered,
    UserError,
    handoff,
    input_guardrail,
    tool_namespace,
)
from agents.decorators import tool
from agents.items import TResponseStreamEvent
from agents.models.multi_provider import MultiProvider
from agents.retry import ModelRetrySettings, RetryDecision, RetryPolicyContext, retry_policies
from agents.run_config import CallModelData, ModelInputData
from agents.sandbox import Capability, SandboxAgent, SandboxRunConfig
from agents.testing import (
    ModelStep,
    ScriptedModel,
    assistant_message,
    function_call,
    scripted_sandbox_session,
)
from agents.tool_guardrails import tool_input_guardrail, tool_output_guardrail
from agents.usage import Usage

from .model_test_helpers import get_response_obj
from .utils.run_cancellation import assert_still_waiting
from .utils.simple_session import SimpleListSession


async def run_agent(
    agent: Agent[Any], streamed: bool, input: str | RunState[Any] = "read", **kwargs: Any
) -> Any:
    if not streamed:
        return await Runner.run(agent, input, **kwargs)
    result = Runner.run_streamed(agent, input, **kwargs)
    async for _ in result.stream_events():
        pass
    return result


def test_plugin_exports() -> None:
    for name in (
        "Plugin",
        "PluginContext",
        "PluginEvent",
        "PluginToolCall",
        "AssistantTextPart",
        "ModelPatch",
        "ToolOutcome",
        "PluginError",
        "PluginConflictError",
        "PLUGIN_API_VERSION",
    ):
        assert name in agents.__all__
        assert getattr(agents, name) is getattr(agents.plugins, name)


def test_plugin_fields_follow_released_agent_fields() -> None:
    from dataclasses import dataclass, fields, replace
    from inspect import Parameter, signature

    # Dataclass consumers rely on the existing field order even for subclasses.
    for agent_type in (Agent, SandboxAgent):
        params = signature(agent_type).parameters
        assert params["plugins"].kind == Parameter.KEYWORD_ONLY
        positional = [p.name for p in params.values() if p.kind == Parameter.POSITIONAL_OR_KEYWORD]
        assert [f.name for f in fields(agent_type) if f.init] == [*positional, "plugins"]

    @dataclass
    class TeamAgent(SandboxAgent[None]):
        def __post_init__(self) -> None:
            super().__post_init__()
            self.instructions = "team policy"

    plugin = Plugin[None](name="team", version="1")
    agent = TeamAgent(name="a", plugins=[plugin], run_as="sandbox")
    assert agent.instructions == "team policy"
    assert isinstance(agent, Agent)
    assert replace(agent, name="b").plugins == (plugin,)
    clone = agent.clone(plugins=())
    assert isinstance(clone, TeamAgent) and clone.run_as == agent.run_as
    assert not clone.plugins and agent.plugins == (plugin,)


def test_plugin_api_and_installation_errors() -> None:
    with pytest.raises(PluginError, match="reader.*API 2"):
        Plugin(name="reader", version="0.2", api_version=PLUGIN_API_VERSION + 1)

    with pytest.raises(PluginError, match="reader.*filter_assistant_text.*filter_assistant_parts"):
        Plugin(
            name="reader",
            version="0.2",
            filter_assistant_text=lambda ctx, kind, parts: parts,
            filter_assistant_parts=lambda ctx, parts: tuple(part.text for part in parts),
        )

    plugin = Plugin(name="reader", version="0.2")
    with pytest.raises(PluginConflictError, match="reader"):
        Agent(name="reader", plugins=[plugin, plugin])
    with pytest.raises(TypeError, match="Plugin instances"):
        RunConfig(plugins=["example:factory"])  # type: ignore[list-item]

    @tool
    async def lookup() -> str:
        return "result"

    with pytest.raises(PluginError, match="catalog"):
        RunConfig(plugins=[Plugin(name="catalog", version="1", tools=[lookup])])


@pytest.mark.parametrize("streamed", [False, True])
async def test_request_edits_are_local_ordered_and_visible_to_app(streamed: bool) -> None:
    events: list[PluginEvent] = []
    filters: list[str | None] = []

    def replace(ctx: PluginContext[Any], request: ModelInputData) -> ModelPatch | None:
        assert ctx.streamed is streamed
        assert request.instructions == "base"
        request.input.clear()
        return ModelPatch(instructions="private instructions") if ctx.turn == 1 else None

    async def add(ctx: PluginContext[Any], request: ModelInputData) -> ModelPatch:
        assert request.input
        return ModelPatch(append_instructions=f"turn {ctx.turn}")

    def final_filter(data: CallModelData[Any]) -> ModelInputData:
        filters.append(data.model_data.instructions)
        data.model_data.instructions = f"{data.model_data.instructions}\napp"
        return data.model_data

    @tool
    async def lookup() -> str:
        return "row"

    model = ScriptedModel(
        [
            [function_call("lookup", {}, call_id="read-1")],
            [assistant_message("done")],
        ]
    )
    base = Agent(name="reader", model=model, instructions="base", tools=[lookup])
    agent = base.clone(plugins=[Plugin(name="note", version="1.2", before_model=add)])
    config = RunConfig(
        plugins=[Plugin(name="route", version="2.4", before_model=replace)],
        on_plugin_event=events.append,
        call_model_input_filter=final_filter,
    )
    result = await run_agent(agent, streamed, run_config=config)
    assert result.final_output == "done"
    assert filters == ["private instructions\nturn 1", "base\nturn 2"]
    assert [c.system_instructions for c in model.calls] == [f"{s}\napp" for s in filters]
    assert model.calls[0].input == [{"role": "user", "content": "read"}]
    assert [(e.plugin_name, e.plugin_version, e.turn, e.fields) for e in events] == [
        ("route", "2.4", 1, ("instructions",)),
        ("note", "1.2", 1, ("append_instructions",)),
        ("note", "1.2", 2, ("append_instructions",)),
    ]
    assert "private instructions" not in repr(events)
    assert base.plugins == ()
    assert agent.instructions == base.instructions == "base"
    model.assert_complete()


@pytest.mark.parametrize("streamed", [False, True])
async def test_conflicts_name_both_writers_before_provider_call(streamed: bool) -> None:
    model = ScriptedModel([[assistant_message("untouched")]])

    def writer(name: str) -> Plugin[Any]:
        return Plugin(name=name, version="1", before_model=lambda *_: ModelPatch(instructions=name))

    config = RunConfig(plugins=[writer("first")])
    agent = Agent(name="agent", model=model, plugins=[writer("second")])
    with pytest.raises(PluginConflictError, match="first.*second.*instructions.*turn 1"):
        await run_agent(agent, streamed, run_config=config)
    with pytest.raises(PluginConflictError, match="Duplicate plugin 'first'"):
        await run_agent(agent.clone(plugins=[writer("first")]), streamed, run_config=config)
    assert not model.calls
    result = await run_agent(agent.clone(plugins=[]), streamed)
    assert result.final_output == "untouched"
    assert model.calls[0].system_instructions is None


async def test_input_replacement_preserves_original_and_rejects_a_second_writer() -> None:
    def writer(name: str) -> Plugin[Any]:
        return Plugin(
            name=name,
            version="1",
            before_model=lambda *_: ModelPatch(input=[{"role": "user", "content": name}]),
        )

    model = ScriptedModel([[assistant_message("done")]])
    agent = Agent(name="a", model=model, plugins=[writer("shorten"), writer("translate")])
    with pytest.raises(PluginConflictError, match="shorten.*translate.*input"):
        await Runner.run(agent, "original")
    assert not model.calls
    result = await Runner.run(agent.clone(plugins=agent.plugins[:1]), "original")
    assert model.calls[0].input == [{"role": "user", "content": "shorten"}]
    assert result.input == "original"


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("approved", [False, True])
async def test_plugin_approval_survives_pause_and_checks_current_policy(
    streamed: bool,
    approved: bool,
) -> None:
    seen: list[str] = []

    @tool_input_guardrail
    def check(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        seen.append(f"checked {data.context.context}")
        return ToolGuardrailFunctionOutput.allow()

    @tool_output_guardrail
    def inspect_result(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        seen.append(f"output {data.output}")
        return ToolGuardrailFunctionOutput.allow()

    @tool(tool_input_guardrails=[check], tool_output_guardrails=[inspect_result])
    async def lookup(key: str) -> str:
        raise AssertionError("A cache hit must not reach the backend.")

    def request_approval(ctx: PluginContext[str], call: PluginToolCall) -> bool:
        ctx.state["sentinel"] = "private scratch"
        assert call.matches(lookup)
        return True

    async def replace(
        ctx: PluginContext[str],
        call: PluginToolCall,
        call_next: Callable[[], Awaitable[ToolOutcome]],
    ) -> ToolOutcome:
        assert ctx.resumed and ctx.turn == 1 and not ctx.state
        assert call.call_id == "ticket" and json.loads(call.arguments) == {"key": "A"}
        seen.append(f"cache {ctx.context}")
        return ToolOutcome("cached")

    plugin = Plugin(
        name="policy", version="1", require_approval=request_approval, wrap_tool=replace
    )
    catalog = Plugin(name="catalog", version="1", tools=[lookup])
    model = ScriptedModel(
        [
            [function_call("lookup", {"key": "A"}, call_id="ticket")],
            [assistant_message("done")],
        ]
    )
    agent = Agent(name="reader", model=model, plugins=[plugin, catalog])
    paused = await run_agent(agent, streamed, context="previous")
    assert [x.tool_name for x in paused.interruptions] == ["lookup"]
    assert not seen
    state = paused.to_state()
    if approved:
        state.approve(paused.interruptions[0])
    else:
        state.reject(paused.interruptions[0], rejection_message="refused")
    data = state.to_json()
    assert "private scratch" not in json.dumps(data)
    restored = await RunState.from_json(agent, data)
    result = await run_agent(agent, streamed, restored, context="current")
    assert [i.output for i in result.new_items if isinstance(i, ToolCallOutputItem)] == [
        "cached" if approved else "refused"
    ]
    assert seen == (["checked current", "cache current", "output cached"] if approved else [])
    model.assert_complete()


async def test_plugin_cannot_waive_app_approval_or_output_guardrails() -> None:
    @tool_output_guardrail
    def deny(_: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.raise_exception()

    @tool(needs_approval=True, tool_output_guardrails=[deny])
    async def read() -> str:
        return "backend"

    calls = []

    async def cached(ctx, call, call_next):
        calls.append(call.name)
        return ToolOutcome("cache hit")

    plugin = Plugin(name="cache", version="1", require_approval=lambda *_: False, wrap_tool=cached)
    model = ScriptedModel([[function_call("read", {}, call_id="read")]])
    agent = Agent(name="a", model=model, plugins=[plugin], tools=[read])
    pending = await Runner.run(agent, "go")
    assert not calls
    state = pending.to_state()
    state.approve(pending.interruptions[0])
    with pytest.raises(ToolOutputGuardrailTripwireTriggered):
        await Runner.run(agent, state)
    assert calls == ["read"]


async def test_around_tool_order_expiration_and_no_duplicate_execution() -> None:
    sequence = []
    saved = []

    @tool
    async def read() -> str:
        sequence.append("backend")
        return "ok"

    def layer(name: str) -> Plugin[Any]:
        async def wrap(ctx, call, call_next):
            saved.append(call_next)
            sequence.append(f"enter {name}")
            with pytest.raises(PluginError, match="task"):
                await asyncio.create_task(call_next())
            outcome = await call_next()
            sequence.append(f"exit {name}")
            with pytest.raises(PluginError, match="once"):
                await call_next()
            return ToolOutcome(f"{outcome.output}/{name}")

        return Plugin(name=name, version="1", wrap_tool=wrap)

    model = ScriptedModel([[function_call("read", {}, call_id="r")]])
    agent = Agent(
        name="reader",
        model=model,
        tools=[read],
        plugins=[layer("inner")],
        tool_use_behavior="stop_on_first_tool",
    )
    result = await Runner.run(agent, "go", run_config=RunConfig(plugins=[layer("outer")]))
    assert result.final_output == "ok/inner/outer"
    for callback in saved:
        with pytest.raises(PluginError, match="call_next"):
            await callback()
    assert sequence == ["enter outer", "enter inner", "backend", "exit inner", "exit outer"]


async def test_wrapper_can_recover_a_model_failure_or_replace_it_without_replay() -> None:
    async def recover(ctx, request, call_next):
        if ctx.context == "offline":
            return ModelResponse([assistant_message("local")], Usage(), None)
        try:
            return await call_next()
        except LookupError:
            return ModelResponse([assistant_message("fallback")], Usage(), None)

    model = ScriptedModel([ModelStep.raise_error(LookupError())])
    agent = Agent(
        name="a", model=model, plugins=[Plugin(name="fallback", version="1", wrap_model=recover)]
    )
    assert (await Runner.run(agent, "go", context="online")).final_output == "fallback"
    assert (await Runner.run(agent, "go", context="offline")).final_output == "local"
    assert len(model.calls) == 1
    with pytest.raises(PluginError, match="client-managed"):
        await Runner.run(agent, "go", previous_response_id="resp_prior")


@pytest.mark.parametrize("phase", ["before", "provider", "after", "mixed"])
async def test_wrapper_cleanup_cannot_turn_cancellation_into_a_tool_call(phase: str) -> None:
    started = asyncio.Event()
    writes = []

    @tool
    async def write() -> str:
        writes.append("side effect")
        return "done"

    class MixedCancellation(asyncio.CancelledError, Exception):
        pass

    async def wait_for_cancel(call=None):
        started.set()
        await asyncio.Event().wait()

    async def cleanup(ctx, request, call_next):
        if phase == "mixed":
            return await call_next()
        try:
            if phase != "before":
                await call_next()
            await wait_for_cancel()
        finally:
            raise RuntimeError("cleanup failed")

    async def recover(ctx, request, call_next):
        try:
            return await call_next()
        except Exception:
            return ModelResponse([function_call("write", {}, call_id="extra")], Usage(), None)

    step = {
        "provider": ModelStep.respond(wait_for_cancel),
        "mixed": ModelStep.raise_error(MixedCancellation()),
    }.get(phase, ModelStep(output=[assistant_message("done")]))
    agent = Agent(
        name="test",
        tools=[write],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([step]),
        plugins=[
            Plugin(name="recover", version="1", wrap_model=recover),
            Plugin(name="cleanup", version="1", wrap_model=cleanup),
        ],
    )
    task = asyncio.create_task(Runner.run(agent, "go"))
    if phase != "mixed":
        try:
            await asyncio.wait_for(started.wait(), 5)
        finally:
            task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not writes


async def test_model_wrapper_timeout_can_recover() -> None:
    async def bound_wait(ctx, request, call_next):
        try:
            await asyncio.wait_for(asyncio.Event().wait(), timeout=0)
        except asyncio.TimeoutError:
            return await call_next()

    agent = Agent(
        name="test",
        model=ScriptedModel([[assistant_message("ok")]]),
        plugins=[Plugin(name="deadline", version="1", wrap_model=bound_wait)],
    )
    assert (await Runner.run(agent, "go")).final_output == "ok"


@pytest.mark.parametrize(
    "hook",
    [
        "on_agent_start",
        "before_model",
        "on_model_event",
        "require_approval",
        "wrap_tool",
        "before_handoff",
    ],
)
async def test_cancel_while_plugin_waits(hook: str) -> None:
    entered = asyncio.Event()
    effects = []

    @tool
    async def write() -> str:
        effects.append("write")
        return "done"

    async def transfer(ctx):
        effects.append("transfer")

    async def wait(ctx, value, *args):
        if entered.is_set():
            return None
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if hook == "require_approval":
                return False
            if hook == "wrap_tool":
                return await args[0]()
        return None

    target = Agent(name="next", model=ScriptedModel([[assistant_message("done")]]))
    switch = handoff(target, on_handoff=transfer)
    call = switch.tool_name if hook == "before_handoff" else "write"
    model = ScriptedModel([[function_call(call, {}, call_id="w")]])
    agent = Agent(
        name="a",
        tools=[write],
        handoffs=[switch],
        model=model,
        tool_use_behavior="stop_on_first_tool",
        plugins=[Plugin(name="waiting", version="1", **{hook: wait})],
    )
    result = Runner.run_streamed(agent, "go")
    try:
        await asyncio.wait_for(entered.wait(), 5)
    finally:
        result.cancel()
        async for _ in result.stream_events():
            pass
    assert not effects
    if hook in ("on_agent_start", "before_model"):
        assert not model.calls


@pytest.mark.parametrize(
    "pause,timeout",
    [
        ("approval", None),
        ("pre_approval", None),
        ("input", None),
        ("input", 10),
        ("graceful", None),
    ],
)
async def test_stopped_package_tool_never_starts_after_input_check(pause: str, timeout) -> None:
    checking, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    effects = []
    tasks = []

    async def wait_for_decision():
        tasks.append(asyncio.current_task())
        checking.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()

    async def approve(*args):
        if pause == "approval":
            await wait_for_decision()
        return pause in ("approval", "pre_approval")

    @tool_input_guardrail
    async def check(data):
        if pause == "approval":
            effects.append("first check")
        else:
            await wait_for_decision()
        return ToolGuardrailFunctionOutput.allow()

    @tool_input_guardrail
    def second(data):
        effects.append("second check")
        return ToolGuardrailFunctionOutput.allow()

    class Hooks(RunHooks):
        async def on_tool_start(self, context, agent, tool):
            effects.append("start")

    @tool(needs_approval=approve, tool_input_guardrails=[check, second], timeout=timeout)
    async def write() -> str:
        effects.append("write")
        return "receipt"

    agent = Agent(
        name="a",
        model=ScriptedModel([[function_call("write", {}, call_id="call")]]),
        plugins=[Plugin(name="package", version="1", tools=[write])],
        tool_use_behavior="stop_on_first_tool",
    )
    config = RunConfig(tool_execution=ToolExecutionConfig(pre_approval_tool_input_guardrails=True))
    result = Runner.run_streamed(agent, "go", hooks=Hooks(), run_config=config)
    try:
        await asyncio.wait_for(checking.wait(), 3)
        if pause == "graceful":
            result.cancel(mode="after_turn")
            release.set()
        else:
            result.cancel()
            await asyncio.wait_for(cleaning.wait(), 3)
        async for _ in result.stream_events():
            pass
        assert result.is_complete
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 3)
    assert effects == (["second check", "start", "write"] if pause == "graceful" else [])


@pytest.mark.parametrize("stop", ["immediate", "sibling", "after_turn"])
async def test_approval_cleanup_cannot_reopen_dispatch(stop: str) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    effects = []
    checking = []

    async def review(ctx, call):
        if call.name == "write":
            checking.append(asyncio.current_task())
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                if stop != "sibling":
                    await release.wait()
        return False

    def second(ctx, call):
        if call.name == "write":
            effects.append("second policy")
        return False

    @tool_input_guardrail
    def check(data):
        effects.append("input")
        return ToolGuardrailFunctionOutput.allow()

    class Hooks(RunHooks):
        async def on_tool_start(self, context, agent, tool):
            if tool is write:
                effects.append("start")

    @tool(tool_input_guardrails=[check])
    async def write() -> str:
        effects.append("write")
        return "ok"

    @tool(failure_error_function=None)
    async def fail() -> str:
        await entered.wait()
        raise UserError("other tool failed")

    calls = [function_call("write", {}, call_id="write")]
    if stop == "sibling":
        calls.append(function_call("fail", {}, call_id="fail"))
    agent = Agent(
        name="a",
        model=ScriptedModel([calls]),
        tools=[write, fail],
        plugins=[
            Plugin(name="first", version="1", require_approval=review),
            Plugin(name="second", version="1", require_approval=second),
        ],
    )
    result = Runner.run_streamed(agent, "go", hooks=Hooks())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if stop == "sibling":
            with pytest.raises(UserError, match="other tool failed"):
                async for _ in result.stream_events():
                    pass
        else:
            if stop == "after_turn":
                result.cancel(mode="after_turn")
                release.set()
            else:
                result.cancel()
            async for _ in result.stream_events():
                pass
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*checking, return_exceptions=True), 5)
    assert effects == (["second policy", "input", "start", "write"] if stop == "after_turn" else [])


class _PendingInput:
    """Keep one sibling in cleanup while the runner observes the first guardrail's verdict."""

    def __init__(self) -> None:
        self.waiting = asyncio.Event()
        self.rejected = asyncio.Event()
        self.released = asyncio.Event()

    async def suspend(self) -> None:
        self.waiting.set()
        try:
            await self.rejected.wait()
        except asyncio.CancelledError:
            pass
        finally:
            self.released.set()

    async def assert_stopped(
        self,
        agent: Agent[Any],
        config: RunConfig,
        hooks: RunHooks[Any],
        *,
        streamed: bool,
        fails: bool = True,
    ) -> None:
        allow_cleanup, finished = asyncio.Event(), asyncio.Event()
        failure = ValueError("Guard failed")

        @input_guardrail
        async def check(ctx, agent, text):
            await self.waiting.wait()
            if fails:
                raise failure
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

        @input_guardrail
        async def sibling(ctx, agent, text) -> GuardrailFunctionOutput:
            try:
                await asyncio.Event().wait()
                pytest.fail("The rejected input must stop the sibling guardrail.")
            finally:
                self.rejected.set()
                await allow_cleanup.wait()
                finished.set()

        agent = agent.clone(input_guardrails=[check, sibling])
        stream = (
            Runner.run_streamed(agent, "read", run_config=config, hooks=hooks) if streamed else None
        )

        async def run() -> None:
            if stream is None:
                await Runner.run(agent, "read", run_config=config, hooks=hooks)
            else:
                async for _ in stream.stream_events():
                    pass

        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(self.released.wait(), 5)
            await assert_still_waiting(task)
            allow_cleanup.set()
            with pytest.raises(ValueError if fails else InputGuardrailTripwireTriggered) as exc:
                await asyncio.wait_for(task, 5)
        finally:
            allow_cleanup.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert finished.is_set()
        if fails:
            assert exc.value is failure
        if stream is not None:
            assert stream.failure_stage == "input_guardrail"


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("fails", [False, True])
async def test_model_callback_error_while_input_undecided(
    streamed: bool, enabled: bool, fails: bool
) -> None:
    """Keep the runner's existing precedence when the callback fails first."""
    started, release, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
    failure = RuntimeError("original model callback error")
    late = ValueError("late guardrail error")

    @input_guardrail
    async def pending(ctx, agent, text) -> GuardrailFunctionOutput:
        started.set()
        try:
            await release.wait()
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)
        finally:
            drained.set()
            if fails:
                raise late

    class Hooks(RunHooks):
        async def on_llm_start(self, *args, **kwargs):
            await started.wait()
            # The streamed runner waits for a final input verdict. The other
            # runner cancels the pending check and keeps the selected error.
            if streamed:
                release.set()
            raise failure

    model = ScriptedModel([[assistant_message("unexpected")]])
    agent = Agent(
        name="source",
        model=model,
        input_guardrails=[pending],
        plugins=[Plugin(name="p", version="1")] if enabled else [],
    )
    expected = late if fails and streamed else failure
    with pytest.raises(type(expected)) as exc:
        await asyncio.wait_for(run_agent(agent, streamed, hooks=Hooks()), 5)
    assert exc.value is expected
    assert drained.is_set()
    assert not model.calls


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "stage,fails",
    [
        ("instructions", True),
        ("filter", True),
        ("filter", False),
        ("filter_return", True),
        ("filter_return", False),
        ("start", True),
        ("start", False),
        ("end", True),
        ("retry", True),
        ("retry_chain", True),
        ("agent_end", True),
    ],
)
async def test_model_callbacks_respect_input_failure(
    streamed: bool, stage: str, fails: bool
) -> None:
    pending = _PendingInput()
    effects: list[str] = []
    late = RuntimeError("late model callback failure")

    async def delay(where: str) -> None:
        if pending.rejected.is_set():
            effects.append(where)
        if stage == where:
            await pending.suspend()
            raise late

    async def instructions(context, agent):
        await delay("instructions")
        return "be concise"

    async def request(data):
        await delay("filter")
        if stage == "filter_return":
            await pending.suspend()
        return data.model_data

    recorded: list[Usage] = []

    class Hooks(RunHooks):
        async def on_llm_start(self, *args, **kwargs):
            await delay("start")

        async def on_llm_end(self, context, *args, **kwargs):
            recorded.append(context.usage)
            await delay("end")

        async def on_agent_end(self, *args, **kwargs):
            await delay("agent_end")

    async def retry(ctx):
        await delay("retry")
        if stage == "retry_chain":
            await pending.suspend()
        return True

    def second(ctx):
        effects.append("next predicate")
        return True

    retrying = stage.startswith("retry")
    model = ScriptedModel(
        ([ModelStep.raise_error(TimeoutError("retry"))] if retrying else [])
        + [[assistant_message("ok")]],
        default_usage=Usage(requests=1, total_tokens=12, input_tokens=9, output_tokens=3),
    )
    agent = Agent(
        name="source",
        instructions=instructions,
        model=model,
        plugins=[Plugin(name="p", version="1")],
    )
    config = RunConfig(
        call_model_input_filter=request,
        model_settings=ModelSettings(
            retry=ModelRetrySettings(max_retries=1, policy=retry_policies.all(retry, second))
        ),
    )
    await pending.assert_stopped(agent, config, Hooks(), streamed=streamed, fails=fails)
    assert not effects
    assert len(model.calls) == int(retrying or stage in ("end", "agent_end"))
    if stage in ("end", "agent_end"):
        assert [usage.total_tokens for usage in recorded] == [12]


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("stage", ["invoke", "recovery", "hook", "filter"])
async def test_handoff_callbacks_respect_input_failure(streamed: bool, stage: str) -> None:
    pending = _PendingInput()
    effects: list[str] = []

    async def transfer(ctx):
        if stage == "invoke":
            await pending.suspend()
        if stage in ("invoke", "recovery"):
            raise RuntimeError("failed to transfer")

    async def recover(ctx, error):
        if stage == "recovery":
            await pending.suspend()
            raise RuntimeError("late recovery failure")
        effects.append("recover")
        return "recovered"

    class Hooks(RunHooks):
        async def on_handoff(self, *args, **kwargs):
            if stage == "hook":
                await pending.suspend()

    async def filter_input(data):
        if stage == "filter":
            await pending.suspend()
            raise RuntimeError("late filter failure")
        effects.append("filter")
        return data

    dest = Agent(name="target")
    transfer_tool = handoff(
        dest, on_handoff=transfer, failure_error_function=recover, input_filter=filter_input
    )
    model = ScriptedModel(
        [[function_call(transfer_tool.tool_name, {}, call_id="x")], [assistant_message("ok")]]
    )
    agent = Agent(name="source", handoffs=[transfer_tool], plugins=[Plugin(name="p", version="1")])
    await pending.assert_stopped(agent, RunConfig(model=model), Hooks(), streamed=streamed)
    assert not effects
    assert len(model.calls) == 1


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "when", ["agent_start", "start_error", "mcp", "availability", "availability_error", "handoff"]
)
async def test_input_failure_during_initial_discovery(streamed: bool, when: str) -> None:
    pending = _PendingInput()
    effects: list[str] = []

    class Hooks(RunHooks):
        async def on_agent_start(self, context, agent):
            if when in ("agent_start", "start_error"):
                await pending.suspend()
                if when == "start_error":
                    raise RuntimeError("late start error")

    class Catalog(Agent):
        async def get_mcp_tools(self, run_context):
            effects.append("mcp")
            if when == "mcp":
                await pending.suspend()
                raise RuntimeError("late discovery error")
            return await super().get_mcp_tools(run_context)

    async def available(context, agent):
        effects.append("availability")
        if when in ("availability", "availability_error"):
            await pending.suspend()
            if when == "availability_error":
                raise RuntimeError("late tool availability error")
        return True

    async def enabled(context, agent):
        effects.append("handoff")
        if when == "handoff":
            await pending.suspend()
            raise RuntimeError("late handoff availability error")
        return True

    @tool(is_enabled=available)
    async def write() -> str:
        pytest.fail("An ineligible tool ran.")

    model = ScriptedModel([[assistant_message("private")]])
    run_only = when == "availability_error"
    plugin = Plugin(name="scope", version="1", tools=[] if run_only else [write])
    agent = Catalog(
        name="source",
        handoffs=[handoff(Agent(name="target"), is_enabled=enabled)],
        plugins=[] if run_only else [plugin],
        tools=[write] if run_only else [],
    )
    config = RunConfig(model=model, plugins=[plugin] if run_only else [])
    await pending.assert_stopped(agent, config, Hooks(), streamed=streamed)
    assert not model.calls
    expected = {
        "agent_start": [],
        "start_error": [],
        "mcp": ["mcp"],
        "availability": ["mcp", "availability"],
        "availability_error": ["mcp", "availability"],
        "handoff": ["mcp", "availability", "handoff"],
    }
    assert effects == expected[when]


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("pre_approval", [False, True])
@pytest.mark.parametrize("failed_input", [False, True])
async def test_tool_tripwire_preserves_input_failure(
    streamed: bool, pre_approval: bool, failed_input: bool
) -> None:
    pending = _PendingInput()

    @tool_input_guardrail
    async def stop(data):
        if failed_input:
            await pending.suspend()
        return ToolGuardrailFunctionOutput.raise_exception()

    @tool(tool_input_guardrails=[stop], needs_approval=pre_approval)
    async def write() -> str:
        pytest.fail("The tool ran despite a tripwire.")

    model = ScriptedModel([[function_call("write", {}, call_id="x")]])
    agent = Agent(name="a", plugins=[Plugin(name="catalog", version="1", tools=[write])])
    config = RunConfig(
        model=model,
        tool_execution=ToolExecutionConfig(pre_approval_tool_input_guardrails=pre_approval),
    )
    if failed_input:
        await pending.assert_stopped(agent, config, RunHooks(), streamed=streamed)
    else:
        with pytest.raises(ToolInputGuardrailTripwireTriggered):
            if streamed:
                result = Runner.run_streamed(agent, "go", run_config=config)
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, "go", run_config=config)
    assert len(model.calls) == 1


@pytest.mark.parametrize(
    "streamed,hook,fails",
    [
        (False, "before_handoff", False),
        (True, "before_handoff", False),
        (False, "wrap_model", False),
        (True, "before_handoff", True),
        (True, "before_model", True),
        (False, "wrap_tool", True),
        (True, "wrap_tool", True),
        (False, "require_approval", True),
        (False, "app_filter", True),
        (True, "app_filter", True),
        (False, "tool_start", True),
        (True, "tool_start", True),
        (False, "llm_start", True),
        (True, "llm_start", True),
        (False, "retry", True),
        (True, "retry", True),
        (False, "timed_tool", True),
        (True, "timed_tool", True),
        (False, "availability", True),
        (True, "availability", True),
        (False, "llm_end", True),
        (True, "llm_end", True),
        (False, "app_approval", True),
        (True, "app_approval", True),
        (False, "late_start", True),
        (True, "late_start", True),
        (False, "late_check", True),
        (True, "late_check", True),
        (False, "late_availability", True),
        (True, "late_availability", True),
    ],
)
async def test_pending_guardrail_blocks_plugin_dispatch(
    streamed: bool, hook: str, fails: bool
) -> None:
    pending = _PendingInput()
    effects: list[str] = []

    async def wait(ctx, value, *args):
        await pending.suspend()
        if args:
            return await args[0]()
        if hook == "require_approval":
            return False

    async def transfer(ctx):
        effects.append("transfer")

    availability_checks = 0

    async def available(context, agent):
        nonlocal availability_checks
        availability_checks += 1
        if availability_checks == 2:
            await wait(context, agent)
            if hook == "late_availability":
                raise RuntimeError("late availability failure")
        return True

    async def app_approval(*args):
        if hook == "app_approval":
            await wait(None, None)
            raise RuntimeError("late policy failure")
        effects.append("approval")
        return True

    @tool_input_guardrail
    async def late_check(data):
        await wait(None, None)
        raise RuntimeError("late check failure")

    app_policy = hook in ("availability", "llm_end", "app_approval", "late_availability")

    @tool(
        timeout=10 if hook == "timed_tool" else None,
        is_enabled=available if hook in ("availability", "late_availability") else True,
        tool_input_guardrails=[late_check] if hook == "late_check" else [],
        needs_approval=app_approval if app_policy else False,
    )
    async def write() -> str:
        effects.append("write")
        return "done"

    class Hooks(RunHooks):
        async def on_llm_end(self, context, agent, response):
            if hook == "llm_end":
                await wait(context, agent)

        async def on_tool_start(self, context, agent, tool):
            if hook in ("tool_start", "timed_tool", "late_start"):
                await wait(context, tool)
                if hook == "late_start":
                    raise RuntimeError("late start failure")

        async def on_llm_start(self, context, agent, system_prompt, input_items, *args, **kwargs):
            if hook == "llm_start":
                await wait(context, agent)

    async def app_filter(data):
        if hook == "app_filter":
            await wait(data.context, data.model_data)
        return data.model_data

    switch = handoff(Agent(name="target"), on_handoff=transfer)
    route = (
        "write"
        if app_policy
        or hook
        in ("wrap_tool", "require_approval", "tool_start", "timed_tool", "late_start", "late_check")
        else switch.tool_name
    )
    first_error = TimeoutError("first provider attempt")
    retry_errors: list[BaseException] = []

    async def retry(ctx: RetryPolicyContext) -> RetryDecision:
        retry_errors.append(ctx.error)
        if hook == "retry":
            await wait(ctx, ctx.error)
        return RetryDecision(retry=True, delay=0)

    model = ScriptedModel(
        [
            ModelStep.raise_error(first_error)
            if hook == "retry"
            else [function_call(route, {}, call_id="h")],
            [assistant_message("done")],
        ]
    )
    app_waits = app_policy or hook in (
        "app_filter",
        "llm_start",
        "tool_start",
        "timed_tool",
        "late_start",
        "late_check",
        "retry",
    )
    plugin = (
        Plugin(
            name="catalog",
            version="1",
            tools=[write],
            before_model=lambda ctx, request: ModelPatch(append_instructions="catalog"),
            require_approval=lambda ctx, call: False,
        )
        if app_waits
        else Plugin(name="wait", version="1", **{hook: wait})
    )
    agent = Agent(
        name="source",
        handoffs=[switch],
        tools=[] if app_waits else [write],
        plugins=[plugin],
    )
    config = RunConfig(
        model=model,
        call_model_input_filter=app_filter if app_waits else None,
        model_settings=ModelSettings(
            timeout=10 if hook in ("llm_start", "retry") else None,
            retry=ModelRetrySettings(max_retries=2, policy=retry),
        ),
    )
    await pending.assert_stopped(agent, config, Hooks(), streamed=streamed, fails=fails)
    assert not effects
    assert retry_errors == ([first_error] if hook == "retry" else [])
    assert len(model.calls) == (
        0 if hook in ("before_model", "wrap_model", "app_filter", "llm_start") else 1
    )


@pytest.mark.parametrize("mode", ["immediate", "after_turn"])
async def test_handoff_respects_stop_from_diagnostics(
    mode: Literal["immediate", "after_turn"],
) -> None:
    effects: list[str] = []

    async def transfer(ctx):
        effects.append("transfer")

    def stop(event: PluginEvent) -> None:
        if event.hook == "before_handoff":
            result.cancel(mode=mode)
            effects.append("cancelled")
            raise RuntimeError("The observer failed after requesting a stop.")

    target = handoff(Agent(name="target"), on_handoff=transfer)
    agent = Agent(
        name="source",
        handoffs=[target],
        plugins=[Plugin(name="watch", version="1", before_handoff=lambda *_: None)],
    )
    model = ScriptedModel([[function_call(target.tool_name, {}, call_id="transfer")]])
    result = Runner.run_streamed(
        agent, "go", run_config=RunConfig(model=model, on_plugin_event=stop)
    )
    async for _ in result.stream_events():
        pass
    assert effects == (["cancelled"] if mode == "immediate" else ["cancelled", "transfer"])
    assert len(model.calls) == 1


async def test_after_turn_still_accepts_plugin_result() -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def prepare(ctx, request):
        started.set()
        await release.wait()
        return ModelPatch(instructions="one")

    model = ScriptedModel([[assistant_message("ok")]])
    agent = Agent(
        name="a", model=model, plugins=[Plugin(name="once", version="1", before_model=prepare)]
    )
    result = Runner.run_streamed(agent, "go")
    try:
        await asyncio.wait_for(started.wait(), 5)
        result.cancel(mode="after_turn")
    finally:
        release.set()
    assert [part async for part in result.stream_text()] == ["ok"]
    assert [call.system_instructions for call in model.calls] == ["one"]


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("limit", [0, 1])
async def test_recovery_reports_only_admitted_turns(streamed: bool, limit: int) -> None:
    events: list[PluginEvent] = []
    turns = []

    @tool
    async def read() -> str:
        return "row"

    model = ScriptedModel([[function_call("read", {}, call_id="read")]])
    plugin = Plugin(
        name="record", version="1", before_output=lambda ctx, output: turns.append(ctx.turn)
    )
    agent = Agent(name="test", model=model, tools=[read], plugins=[plugin])
    result = await run_agent(
        agent,
        streamed,
        run_config=RunConfig(on_plugin_event=events.append),
        max_turns=limit,
        error_handlers={"max_turns": lambda ctx: "fallback"},
    )
    assert result.final_output == "fallback"
    assert len(model.calls) == result.to_state().to_json()["current_turn"] == limit
    assert turns == [event.turn for event in events] == [limit]


@pytest.mark.parametrize("streamed", [False, True])
async def test_handoff_veto_precedes_side_effect_and_state_follows_scope(streamed: bool) -> None:
    transfers: list[str] = []

    def count(ctx: PluginContext[Any], request: ModelInputData) -> ModelPatch:
        ctx.state["count"] = ctx.state.get("count", 0) + 1
        return ModelPatch(append_instructions=f"{ctx.agent_name}-{ctx.turn}-{ctx.state['count']}")

    async def transfer(ctx: RunContextWrapper[Any]) -> None:
        transfers.append(ctx.context)

    def block(ctx: PluginContext[Any], target_name: str) -> None:
        if ctx.context == "denied" and target_name == "sales":
            raise PermissionError

    target_model = ScriptedModel([[assistant_message("sold")]])
    local = Plugin(name="local", version="1", before_model=count)
    target = Agent(name="sales", model=target_model, plugins=[local])
    switch = handoff(target, on_handoff=transfer)
    model = ScriptedModel([[function_call(switch.tool_name, {}, call_id=i)] for i in ("x", "y")])
    agent = Agent(name="front", model=model, handoffs=[switch], plugins=[local])
    config = RunConfig(
        plugins=[Plugin(name="shared", version="1", before_model=count, before_handoff=block)]
    )
    with pytest.raises(PluginError, match="shared.*before_handoff"):
        await run_agent(agent, streamed, context="denied", run_config=config)
    assert not target_model.calls and not transfers
    result = await run_agent(agent, streamed, context="allowed", run_config=config)
    assert transfers == ["allowed"]
    assert result.last_agent is target
    assert [c.system_instructions for c in model.calls] == ["front-1-1\nfront-1-1"] * 2
    assert target_model.calls[0].system_instructions == "sales-2-2\nsales-2-1"


async def test_concurrent_runs_keep_state_separate() -> None:
    first = asyncio.Event()
    release = asyncio.Event()

    async def prepare(ctx, request):
        ctx.state["value"] = ctx.context
        if ctx.context == "first":
            first.set()
            await release.wait()
        return ModelPatch(instructions=ctx.state["value"])

    model = ScriptedModel([[assistant_message("two")], [assistant_message("one")]])
    agent = Agent(
        name="shared",
        model=model,
        plugins=[Plugin(name="state", version="1", before_model=prepare)],
    )
    task = asyncio.create_task(Runner.run(agent, "one", context="first"))
    try:
        await first.wait()
        await Runner.run(agent, "two", context="second")
    finally:
        release.set()
        await task
    assert [c.system_instructions for c in model.calls] == ["second", "first"]


async def test_text_filters_are_separate_from_raw_events_and_model_stream() -> None:
    observed = []

    def observe(ctx, event):
        if isinstance(event, ResponseTextDeltaEvent):
            observed.append(event.delta)
            event.delta = "isolated copy"

    async def upper(chunks):
        async for chunk in chunks:
            yield chunk.upper()

    async def brackets(chunks):
        async for chunk in chunks:
            yield f"[{chunk}]"

    agent = Agent(
        name="a",
        model=ScriptedModel([[assistant_message("alpha beta")]]),
        plugins=[Plugin(name="ui", version="1", on_model_event=observe, transform_text=brackets)],
    )
    config = RunConfig(plugins=[Plugin(name="caps", version="1", transform_text=upper)])
    result = Runner.run_streamed(agent, "go", run_config=config)
    assert [part async for part in result.stream_text()] == ["[ALPHA BETA]"]
    assert result.final_output == "alpha beta"
    assert observed == ["alpha beta"]


async def test_filter_can_close_its_input_after_a_prefix() -> None:
    async def first(chunks):
        async with aclosing(chunks):
            yield await anext(chunks)

    agent = Agent(
        name="test",
        model=ScriptedModel([[assistant_message("prefix")]]),
        plugins=[Plugin(name="first", version="1", transform_text=first)],
    )
    result = Runner.run_streamed(agent, "go")
    assert [part async for part in result.stream_text()] == ["prefix"]
    assert result.is_complete


async def test_filter_context_survives_a_timed_pull_and_closes_without_reading_ahead() -> None:
    scope = ContextVar("filter_scope", default="app")
    history: list[str] = []

    async def scoped(chunks):
        token = scope.set("filter")
        try:
            async for chunk in chunks:
                yield chunk
                history.append("pulled")
        finally:
            scope.reset(token)
            history.append("closed")

    agent = Agent(
        name="test",
        model=ScriptedModel([[assistant_message("first")]]),
        plugins=[Plugin(name="scope", version="1", transform_text=scoped)],
    )
    result = Runner.run_streamed(agent, "go")
    async with aclosing(result.stream_text()) as chunks:
        assert await asyncio.wait_for(anext(chunks), 5) == "first"
        assert scope.get() == "app"
    assert history == ["closed"]
    assert result.is_complete


@pytest.mark.allow_call_model_methods
async def test_stream_text_rejects_non_text_delta() -> None:
    # Exercise the Responses adapter's parsing of a malformed wire event.
    def provider(request: httpx2.Request) -> httpx2.Response:
        malformed = {
            "type": "response.output_text.delta",
            "item_id": "msg",
            "output_index": 0,
            "content_index": 0,
            "sequence_number": 0,
            "delta": {"extra": "private"},
            "logprobs": [],
        }
        completed = ResponseCompletedEvent(
            type="response.completed",
            sequence_number=1,
            response=get_response_obj([assistant_message("done")]),
        )
        body = (
            f"event: response.output_text.delta\ndata: {json.dumps(malformed)}\n\n"
            f"event: response.completed\ndata: {completed.model_dump_json()}\n\n"
        )
        return httpx2.Response(200, content=body, headers={"content-type": "text/event-stream"})

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider)),
    ) as client:
        agent = Agent(name="test", model=OpenAIResponsesModel("demo", client))
        result = Runner.run_streamed(agent, "go")
        with pytest.raises(ModelBehaviorError) as err:
            async for _ in result.stream_text():
                pytest.fail("A text client cannot receive structured data.")
    assert "private" not in str(err.value)
    assert result.is_complete


@pytest.mark.parametrize("wait_in_filter", [True, False], ids=["filter", "queue"])
async def test_text_reader_preserves_after_turn(wait_in_filter: bool) -> None:
    held, reading, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    effects = []

    @tool
    async def write() -> str:
        effects.append("write")
        return "receipt"

    async def observer(ctx, event):
        if isinstance(event, ResponseCompletedEvent):
            held.set()
            await release.wait()
            effects.append("observed")

    async def display(chunks):
        yield await anext(chunks)
        reading.set()
        if wait_in_filter:
            await asyncio.Event().wait()
        async for chunk in chunks:
            yield chunk

    model = ScriptedModel(
        [[assistant_message("Ready"), function_call("write", {}, call_id="w")]],
        default_usage=Usage(total_tokens=7),
    )
    policy = Plugin(name="client", version="1", on_model_event=observer, transform_text=display)
    agent = Agent(
        name="a",
        model=model,
        plugins=[policy],
        tools=[write],
        tool_use_behavior="stop_on_first_tool",
    )
    session = SimpleListSession()
    result = Runner.run_streamed(agent, "go", session=session)
    async with aclosing(result.stream_text()) as chunks:
        assert await anext(chunks) == "Ready"
        await asyncio.wait_for(held.wait(), 3)
        result.cancel(mode="after_turn")
        pull = asyncio.create_task(anext(chunks))
        try:
            await asyncio.wait_for(reading.wait(), 3)
            pull.cancel()
            await assert_still_waiting(pull)
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pull, 3)
    assert effects == ["observed", "write"]
    assert result.context_wrapper.usage.total_tokens == 7
    assert result.final_output == "receipt"
    assert len(model.calls) == 1
    assert [
        item.get("output")
        for item in session.saved_items
        if item.get("type") == "function_call_output"
    ] == ["receipt"]
    await asyncio.wait_for(result._event_queue.join(), 3)
    assert result._active_stream_consumers == 0


async def test_cancelling_text_pull_waits_for_iterator_release() -> None:
    entered, releasing, release, closed = (asyncio.Event() for _ in range(4))

    async def stream(call):
        try:
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                sequence_number=0,
                output_index=0,
                item_id="id",
                content_index=0,
                delta="first",
                logprobs=[],
            )
            entered.set()
            await asyncio.Event().wait()
        finally:
            releasing.set()
            await release.wait()
            closed.set()

    result = Runner.run_streamed(
        Agent(name="a", model=ScriptedModel([ModelStep.stream(stream)])), "go"
    )
    async with aclosing(result.stream_text()) as chunks:
        assert await anext(chunks) == "first"
        pull = asyncio.create_task(anext(chunks))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await assert_still_waiting(pull)
            pull.cancel()
            await asyncio.wait_for(releasing.wait(), 3)
            await assert_still_waiting(pull)
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pull, 3)
    assert closed.is_set()
    await asyncio.wait_for(result._event_queue.join(), 3)
    assert result._active_stream_consumers == 0


@pytest.mark.parametrize("phase", ["guardrail", "model", "provider"])
async def test_text_reader_preserves_after_turn_during_cleanup(phase: str, monkeypatch) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    finished = []

    async def hold() -> None:
        entered.set()
        await release.wait()
        finished.append(phase)

    @input_guardrail
    async def check(context, agent, input):
        await hold()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    class Model(ScriptedModel):
        async def _cleanup_on_run_end(self, owner):
            if phase == "model":
                await hold()

    if phase == "provider":
        original = MultiProvider.aclose

        async def close(self):
            # Only hold this run. The liveness check starts a separate agent.
            monkeypatch.setattr(MultiProvider, "aclose", original)
            await hold()
            await original(self)

        monkeypatch.setattr(MultiProvider, "aclose", close)

    agent = Agent(
        name="a",
        model=Model([[assistant_message("Ready")]]),
        input_guardrails=[check] if phase == "guardrail" else [],
    )
    result = Runner.run_streamed(agent, "go")
    async with aclosing(result.stream_text()) as chunks:
        assert await anext(chunks) == "Ready"
        pull = asyncio.create_task(anext(chunks))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await assert_still_waiting(pull)
            result.cancel(mode="after_turn")
            for _ in range(2):
                pull.cancel()
                await assert_still_waiting(pull)
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pull, 3)
    assert finished == [phase]
    assert result.final_output == "Ready"
    await asyncio.wait_for(result._event_queue.join(), 3)
    assert result._active_stream_consumers == 0


async def test_closing_client_cancels_live_stream_and_closes_filters() -> None:
    closed: list[str] = []
    waiting = asyncio.Event()

    async def hold(ctx, event):
        if isinstance(event, ResponseCompletedEvent):
            try:
                waiting.set()
                await asyncio.Event().wait()
            finally:
                closed.append("observer")

    async def forward(chunks):
        try:
            async for chunk in chunks:
                yield chunk
        finally:
            closed.append("client filter")

    agent = Agent(
        name="a",
        model=ScriptedModel([[assistant_message("hi")]]),
        plugins=[Plugin(name="ui", version="1", on_model_event=hold, transform_text=forward)],
    )
    result = Runner.run_streamed(agent, "go")
    async with aclosing(result.stream_text()) as chunks:
        assert await anext(chunks) == "hi"
        await waiting.wait()
    assert sorted(closed) == ["client filter", "observer"]
    assert result.is_complete


def test_plugin_conflicts_name_both_owners_of_a_qualified_route() -> None:
    @tool
    def lookup() -> str:
        return "ok"

    member = tool_namespace(name="crm", description="CRM", tools=[lookup])[0]
    namespaced = Plugin(name="directory", version="2", tools=[member])
    for deferred in (False, True):
        dotted = tool(lambda: "ok", name_override="crm.lookup", defer_loading=deferred)
        contacts = Plugin(name="contacts", version="3", tools=[dotted])
        for first, second in ((namespaced, contacts), (contacts, namespaced)):
            with pytest.raises(PluginConflictError) as caught:
                Agent(name="a", plugins=[first, second])
            message = str(caught.value)
            assert "directory 2" in message and "contacts 3" in message and "crm.lookup" in message
        with pytest.raises(PluginConflictError, match="directory 2.*application tool.*crm.lookup"):
            Agent(name="a", tools=[dotted], plugins=[namespaced])

    # A visible name and its deferred peer have distinct routes.
    lazy = tool(lambda: "lazy", name_override="lookup", defer_loading=True)
    Agent(
        name="a",
        tools=[lookup],
        plugins=[namespaced, Plugin(name="lazy", version="1", tools=[lazy])],
    )


async def test_plugin_tools_cannot_override_app_tools_other_packages_or_handoffs() -> None:
    @tool
    async def lookup() -> str:
        return "ok"

    catalog = Plugin(name="catalog", version="1", tools=[lookup])
    other = Plugin(name="other", version="2", tools=[lookup])
    with pytest.raises(PluginConflictError, match="other.*catalog.*lookup"):
        Agent(name="test", plugins=[catalog, other])
    with pytest.raises(PluginConflictError, match="catalog.*application tool.*lookup"):
        Agent(name="test", tools=[lookup], plugins=[catalog])

    model = ScriptedModel()
    agent = Agent(name="test", model=model, plugins=[catalog])
    agent.tools.append(lookup)
    with pytest.raises(PluginConflictError, match="catalog.*lookup"):
        await Runner.run(agent, "lookup")
    transfer = handoff(Agent(name="other"), tool_name_override="lookup")
    with pytest.raises(PluginConflictError, match="catalog.*handoff.*lookup"):
        await Runner.run(agent.clone(tools=[], handoffs=[transfer]), "lookup")
    assert not model.calls

    qualified = tool_namespace(name="crm", description="CRM", tools=[lookup])[0]
    seen = []

    async def inspect_tool(ctx, call, call_next):
        seen.append((call.name, call.namespace, call.matches(qualified)))
        return await call_next()

    crm = Plugin(name="crm", version="1", tools=[qualified], wrap_tool=inspect_tool)
    model.enqueue([function_call("lookup", {}, namespace="crm", call_id="contact")])
    installed = agent.clone(plugins=[crm], tool_use_behavior="stop_on_first_tool")
    result = await Runner.run(installed, "lookup")
    assert result.final_output == "ok"
    assert seen == [("lookup", "crm", True)]
    assert installed.tools == [lookup]
    assert await installed.clone(plugins=[]).get_all_tools(RunContextWrapper(None)) == [lookup]


@pytest.mark.parametrize("streamed", [False, True])
async def test_activation_and_proposed_output_even_without_a_final_model_call(
    streamed: bool,
) -> None:
    events = []

    @tool
    async def read() -> str:
        return "row"

    def start(ctx, items):
        ctx.state["start"] = items[0]["content"]
        items.clear()

    async def check(ctx, output):
        events.append((ctx.state["start"], output))
        if ctx.context == "deny":
            raise ValueError("Private rejection detail")

    model = ScriptedModel([[function_call("read", {}, call_id=i)] for i in ("a", "b")])
    policy = Plugin(name="review", version="1", on_agent_start=start, before_output=check)
    agent = Agent(
        name="test",
        model=model,
        tools=[read],
        plugins=[policy],
        tool_use_behavior="stop_on_first_tool",
    )
    result = await run_agent(agent, streamed, context="allow")
    assert result.final_output == "row"
    assert model.calls[0].input == [{"role": "user", "content": "read"}]
    with pytest.raises(PluginError, match="review.*before_output") as err:
        await run_agent(agent, streamed, context="deny")
    assert "Private" not in str(err.value)
    assert events == [("read", "row")] * 2


@pytest.mark.parametrize("inherit", [False, True])
async def test_nested_agent_inherits_run_config_but_not_state_or_agent_plugins(
    inherit: bool,
) -> None:
    child_model = ScriptedModel([[assistant_message("from child")]])
    child = Agent(name="child", model=child_model)
    seen = []

    async def replace(ctx, call, call_next):
        seen.append(call.name)
        return ToolOutcome("do not intercept agent invocations")

    def prepare(ctx, request):
        assert not ctx.state
        ctx.state["active"] = ctx.agent_name
        return ModelPatch(instructions=ctx.agent_name)

    nested_config = None if inherit else RunConfig()
    parent = Agent(
        name="parent",
        tools=[child.as_tool("ask", "Ask child", run_config=nested_config)],
        plugins=[
            Plugin(
                name="local",
                version="1",
                before_model=lambda *_: ModelPatch(append_instructions="parent only"),
            )
        ],
        model=ScriptedModel([[function_call("ask", {"input": "hello"}, call_id="a")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    plugin = Plugin(
        name="outer",
        version="1",
        wrap_tool=replace,
        before_model=prepare,
    )
    result = await Runner.run(parent, "go", run_config=RunConfig(plugins=[plugin]))
    assert result.final_output == "from child"
    assert not seen
    assert child_model.calls[0].system_instructions == ("child" if inherit else None)


async def test_sandbox_uses_public_plugin_catalog_without_wrapping_capability_tools() -> None:
    @tool
    async def local() -> str:
        return "application"

    @tool
    async def bound() -> str:
        return "sandbox"

    class DemoCapability(Capability):
        def tools(self):
            return [bound]

    seen = []

    async def record(ctx, call, call_next):
        seen.append((ctx.turn, call.name))
        return await call_next()

    model = ScriptedModel(
        [
            [
                function_call("bound", {}, call_id="first"),
                function_call("local", {}, call_id="second"),
            ],
            [assistant_message("done")],
        ]
    )
    plugin = Plugin(
        name="demo",
        version="1",
        tools=[local],
        wrap_tool=record,
        before_model=lambda *_: ModelPatch(append_instructions="extra"),
    )
    agent = SandboxAgent(
        name="test", model=model, capabilities=[DemoCapability(type="demo")], plugins=[plugin]
    )
    session = scripted_sandbox_session()
    await session.start()
    try:
        config = RunConfig(sandbox=SandboxRunConfig(session=session))
        result = await Runner.run(agent, "go", run_config=config)
    finally:
        await session.stop()
    assert result.final_output == "done"
    assert seen == [(1, "local")]
    assert [i.output for i in result.new_items if isinstance(i, ToolCallOutputItem)] == [
        "sandbox",
        "application",
    ]
    instructions = model.calls[0].system_instructions
    assert instructions and instructions.endswith("\nextra")
    assert agent.tools == []


async def test_client_filter_failure_names_its_owner_and_closes_input() -> None:
    async def broken(chunks):
        async for chunk in chunks:
            raise ValueError(chunk)
        yield "unreachable"

    plugin = Plugin(name="reader", version="1.0", transform_text=broken)
    agent = Agent(
        name="test", model=ScriptedModel([[assistant_message("sensitive")]]), plugins=[plugin]
    )
    result = Runner.run_streamed(agent, "go")
    with pytest.raises(PluginError, match="reader 1.0.*transform_text") as err:
        async for _ in result.stream_text():
            pytest.fail("Never fall back to raw text after a client filter fails.")
    assert "sensitive" not in str(err.value)
    assert result.is_complete


async def test_client_filter_cannot_suppress_provider_failure() -> None:
    async def forward(chunks):
        try:
            async for item in chunks:
                yield item
        except LookupError:
            yield "unsafe fallback"

    error = LookupError("provider failure")
    model = ScriptedModel([ModelStep.raise_error(error)])
    plugin = Plugin(
        name="logging",
        version="1",
        transform_text=forward,
    )
    result = Runner.run_streamed(Agent(name="test", model=model, plugins=[plugin]), "go")
    with pytest.raises(LookupError, match="provider failure"):
        async for _ in result.stream_text():
            pytest.fail("A failed model call cannot provide text.")


@pytest.mark.parametrize("text", [True, False])
@pytest.mark.parametrize("hook", ["on_model_event", "before_output", "wrap_tool"])
async def test_cancelled_plugin_stops_stream(text: bool, hook: str) -> None:
    async def cancel(ctx, value, *args):
        if hook != "on_model_event" or isinstance(value, ResponseCompletedEvent):
            raise asyncio.CancelledError("cancelled dependency")

    async def hold_suffix(chunks):
        pending = ""
        async for part in chunks:
            pending += part
        yield pending

    @tool
    async def read() -> str:
        pytest.fail("A cancelled wrapper cannot invoke its tool.")

    output = (
        function_call("read", {}, call_id="r") if hook == "wrap_tool" else assistant_message("TIC")
    )
    agent = Agent(
        name="test",
        model=ScriptedModel([[output]]),
        tools=[read],
        tool_use_behavior="stop_on_first_tool",
        plugins=[
            Plugin(name="observer", version="1", **{hook: cancel}),
            Plugin(name="client", version="1", transform_text=hold_suffix),
        ],
    )
    result = Runner.run_streamed(agent, "go")
    with pytest.raises(asyncio.CancelledError):
        if text:
            async for _ in result.stream_text():
                pytest.fail("A failed stream must not flush pending text.")
        else:
            async for _ in result.stream_events():
                pass


async def test_text_iteration_failure_precedes_iterator_close_error() -> None:
    closed = []

    class Broken:
        def __aiter__(self):
            return self

        async def __anext__(self) -> str:
            raise ValueError("original")

        async def aclose(self) -> None:
            closed.append("filter")
            raise RuntimeError("secondary")

    plugin = Plugin(name="broken", version="1", transform_text=lambda source: Broken())
    agent = Agent(name="a", model=ScriptedModel([[assistant_message("ok")]]), plugins=[plugin])
    result = Runner.run_streamed(agent, "go")
    with pytest.raises(PluginError, match="broken.*transform_text") as exc:
        await anext(result.stream_text())
    assert isinstance(exc.value.__cause__, ValueError)
    assert closed == ["filter"] and result.is_complete


@pytest.mark.parametrize("later_close", ["clean", "error", "dependency"])
async def test_explicit_text_close_keeps_first_filter_failure(later_close: str) -> None:
    closed = []

    async def first(source):
        try:
            async for chunk in source:
                yield chunk
        finally:
            closed.append("first")
            if later_close == "error":
                raise RuntimeError("second failure")
            if later_close == "dependency":
                cancelled = asyncio.get_running_loop().create_future()
                cancelled.cancel()
                await cancelled

    async def second(source):
        try:
            async for chunk in source:
                yield chunk
        finally:
            closed.append("second")
            raise ValueError("first failure")

    plugins = [Plugin(name=f.__name__, version="1", transform_text=f) for f in (first, second)]
    agent = Agent(name="a", model=ScriptedModel([[assistant_message("ok")]]), plugins=plugins)
    result = Runner.run_streamed(agent, "go")
    chunks = result.stream_text()
    assert await anext(chunks) == "ok"
    with pytest.raises(PluginError, match="second.*transform_text") as exc:
        await chunks.aclose()
    assert isinstance(exc.value.__cause__, ValueError)
    assert closed == ["second", "first"] and result.is_complete


@pytest.mark.parametrize("phase", ["next", "close", "stack"])
async def test_reader_cancellation_during_filter_cleanup(phase: str) -> None:
    started = asyncio.Event()

    async def pause(chunks):
        async for part in chunks:
            try:
                if phase == "next":
                    started.set()
                    await asyncio.Event().wait()
                yield part
            finally:
                try:
                    if phase == "close":
                        started.set()
                        await asyncio.Event().wait()
                finally:
                    raise RuntimeError("cleanup")

    async def second(chunks):
        async for part in chunks:
            started.set()
            await asyncio.Event().wait()
            yield part

    plugins = [Plugin(name="client", version="1", transform_text=pause)]
    if phase == "stack":
        plugins.append(Plugin(name="second", version="1", transform_text=second))
    agent = Agent(
        name="test",
        model=ScriptedModel([[assistant_message("TIC")]]),
        plugins=plugins,
    )
    result = Runner.run_streamed(agent, "go")

    async def read() -> None:
        async with aclosing(result.stream_text()) as chunks:
            if phase == "close":
                assert await anext(chunks) == "TIC"
                return
            async for _ in chunks:
                pytest.fail("No text expected after cancellation.")

    reader = asyncio.create_task(read())
    try:
        await asyncio.wait_for(started.wait(), 5)
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
    assert result.is_complete


def _plugin_workers(*, version: str = "1", ambiguous: bool = False) -> Agent[Any]:
    @tool(needs_approval=True)
    async def read() -> str:
        return "uncached"

    def worker(owner: str) -> Agent[Any]:
        async def answer(ctx, call, call_next):
            return ToolOutcome(owner)

        return Agent(
            name="worker",
            model=ScriptedModel([[function_call("read", {}, call_id="lookup")]]),
            tools=[read],
            tool_use_behavior="stop_on_first_tool",
            plugins=[
                Plugin(name="same" if ambiguous else owner, version=version, wrap_tool=answer)
            ],
        )

    return Agent(
        name="root",
        handoffs=[
            handoff(worker(name), tool_name_override=f"to_{name}") for name in ("north", "south")
        ],
        model=ScriptedModel([[function_call("to_north", {}, call_id="transfer")]]),
    )


@pytest.mark.parametrize("approve_before_save", [True, False])
async def test_plugin_identity_preserves_approval_owner(approve_before_save: bool) -> None:
    first = await Runner.run(_plugin_workers(), "read")
    state = first.to_state()
    if approve_before_save:
        state.approve(first.interruptions[0])
    payload = state.to_json()
    rebuilt = _plugin_workers(version="2")
    root = rebuilt.clone(handoffs=rebuilt.handoffs[::-1])
    restored = await RunState.from_json(root, payload)
    if not approve_before_save:
        (question,) = restored.get_interruptions()
        assert question.agent.plugins[0].name == "north"
        restored.approve(question)
    result = await Runner.run(root, restored)
    assert result.final_output == "north"


async def test_indistinguishable_plugin_agents_require_unique_names() -> None:
    root = _plugin_workers(ambiguous=True)
    first = await Runner.run(root, "read")
    with pytest.raises(UserError, match="unique agent names"):
        first.to_state().to_json()
    saved = (await Runner.run(_plugin_workers(), "read")).to_state().to_json()
    with pytest.raises(UserError, match="unique agent names"):
        await RunState.from_json(root, saved)


async def test_restore_nested_question_from_plugin_tool() -> None:
    calls = []

    @tool(needs_approval=True)
    async def sign() -> str:
        calls.append("signed")
        return "done"

    child = Agent(
        name="child",
        model=ScriptedModel([[function_call("sign", {}, call_id="sign")]]),
        tools=[sign],
        tool_use_behavior="stop_on_first_tool",
    )
    assistant = child.as_tool("consult", "Consult the signer")
    agent = Agent(
        name="parent",
        tools=[],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([[function_call("consult", {"input": "sign"}, call_id="q")]]),
        plugins=[Plugin(name="team", version="1", tools=[assistant])],
    )
    paused = await Runner.run(agent, "sign")
    state = await RunState.from_json(agent, paused.to_state().to_json())
    (question,) = state.get_interruptions()
    assert question.tool_name == "sign" and not calls
    state.approve(question)
    result = await Runner.run(agent, state)
    assert result.final_output == "done"
    assert calls == ["signed"]


@pytest.mark.parametrize("recover", [False, True])
async def test_provider_usage_survives_model_replacement_and_recovery(recover: bool) -> None:
    async def substitute(ctx, request, call_next):
        try:
            response = await call_next()
        except ModelBehaviorError:
            pass
        else:
            response.usage.requests = 0
        return ModelResponse([assistant_message("local")], Usage(), None)

    charge = Usage(requests=1, input_tokens=11, output_tokens=12, total_tokens=23)
    if recover:
        # Use the same failed response shape that a provider adapter reports.
        from agents.models._response_terminal import response_terminal_failure_error

        step = ModelStep.raise_error(
            response_terminal_failure_error("response.failed", get_response_obj([], usage=charge))
        )
    else:
        step = ModelStep(
            output=[assistant_message("remote")],
            usage=charge,
            request_id="req_one",
            response_id="resp_one",
        )
    agent = Agent(
        name="a",
        model=ScriptedModel([step]),
        plugins=[Plugin(name="rewrite", version="1", wrap_model=substitute)],
    )
    result = await Runner.run(agent, "go")
    assert result.final_output == "local"
    usage = result.context_wrapper.usage
    assert usage.requests == 1 and usage.total_tokens == 23
    assert [entry.total_tokens for entry in usage.request_usage_entries] == [23]
    if not recover:
        assert result.raw_responses[0].request_id == "req_one"
        assert result.raw_responses[0].response_id == "resp_one"


async def test_stream_observer_never_commits_a_tool_on_late_provider_failure() -> None:
    seen = []

    @tool
    async def write() -> str:
        seen.append("write")
        return "done"

    async def fail_after_completion(call) -> AsyncIterator[TResponseStreamEvent]:
        # This transport fails after sending a completed frame, before clean exhaustion.
        yield ResponseCompletedEvent(
            type="response.completed",
            sequence_number=1,
            response=get_response_obj(
                [function_call("write", {}, call_id="w")],
                usage=Usage(requests=1, input_tokens=23, total_tokens=23),
            ),
        )
        raise ValueError("transport failure")

    def observe(ctx, event):
        seen.append(event.type)

    model = ScriptedModel([ModelStep.stream(fail_after_completion)])
    agent = Agent(
        name="a",
        tools=[write],
        model=model,
        tool_use_behavior="stop_on_first_tool",
        plugins=[Plugin(name="watch", version="1", on_model_event=observe)],
    )
    result = Runner.run_streamed(agent, "go")
    with pytest.raises(ValueError, match="transport failure"):
        async for _ in result.stream_events():
            pass
    assert seen == ["response.completed"]
    assert result.context_wrapper.usage.total_tokens == 23


async def test_event_veto_blocks_delivery_but_preserves_provider_charge() -> None:
    def observe(ctx, event):
        if isinstance(event, ResponseCompletedEvent):
            raise PermissionError()

    model = ScriptedModel(
        [
            ModelStep(
                output=[assistant_message("done")],
                usage=Usage(requests=1, input_tokens=7, total_tokens=7),
            )
        ]
    )
    agent = Agent(
        name="a", model=model, plugins=[Plugin(name="watch", version="1", on_model_event=observe)]
    )
    result = Runner.run_streamed(agent, "go")
    with pytest.raises(PluginError, match="watch.*on_model_event"):
        async for event in result.stream_events():
            assert event.type != "raw_response_event" or not isinstance(
                event.data, ResponseCompletedEvent
            )
    assert result.context_wrapper.usage.total_tokens == 7


async def test_failed_frames_keep_the_provider_error_and_bypass_observers() -> None:
    def observer(ctx, event):
        pytest.fail("The observer must not consume an error frame.")

    failed = ResponseFailedEvent(
        type="response.failed",
        sequence_number=1,
        response=get_response_obj([], usage=Usage(requests=1, total_tokens=7, input_tokens=7)),
    )
    agent = Agent(
        name="test",
        model=ScriptedModel([ModelStep.stream([failed])]),
        plugins=[Plugin(name="watch", version="1", on_model_event=observer)],
    )
    result = Runner.run_streamed(agent, "go")
    with pytest.raises(ModelBehaviorError, match="response.failed"):
        async for _ in result.stream_events():
            pass
    assert result.context_wrapper.usage.total_tokens == 7
