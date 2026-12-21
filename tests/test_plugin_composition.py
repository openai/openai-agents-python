import asyncio
import json
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import Any

import pytest
from openai.types.responses import ResponseTextDeltaEvent
from openai.types.responses.response_function_tool_call import CallerProgram
from openai.types.responses.response_output_item import Program

from agents import (
    Agent,
    AgentHooks,
    ComputerProvider,
    ComputerTool,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ModelBehaviorError,
    ModelProvider,
    ModelRetrySettings,
    ModelSettings,
    OutputGuardrailTripwireTriggered,
    ProgrammaticToolCallingTool,
    RetryDecision,
    RetryPolicyContext,
    RunConfig,
    RunContextWrapper,
    Runner,
    RunState,
    SQLiteSession,
    ToolApprovalItem,
    ToolSearchTool,
    UserError,
    handoff,
)
from agents.decorators import input_guardrail, output_guardrail, tool
from agents.plugins import ModelRequest, Plugin, PluginChange, ToolCall, ToolResult, install_plugins
from agents.run_config import CallModelData, ModelInputData
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext

from .test_computer_tool_lifecycle import FakeComputer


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
@pytest.mark.parametrize("server_history", [False, True])
async def test_conflict_precedes_provider_lookup(streamed: bool, server_history: bool) -> None:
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

    @output_guardrail
    def guard(ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    config = RunConfig(
        model_provider=Offline(), output_guardrails=[guard] if server_history else []
    )

    with pytest.raises(UserError, match="first.*second.*instructions"):
        if streamed:
            async for _ in Runner.run_streamed(
                agent, "go", run_config=config, auto_previous_response_id=server_history
            ).stream_text():
                pass
        else:
            await Runner.run(
                agent, "go", run_config=config, auto_previous_response_id=server_history
            )


@pytest.mark.parametrize("streamed", [False, True])
async def test_plugin_turn_rejects_unsafe_server_history_before_model_call(streamed: bool) -> None:
    @output_guardrail
    def guard(ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def write(request: ModelRequest) -> str:
        return "changed"

    model = ScriptedModel()
    agent = install_plugins(
        Agent(name="app", model=model, output_guardrails=[guard]),
        Plugin("first", "1", before_model=write),
    )
    with pytest.raises(UserError, match="server-managed conversation history"):
        if streamed:
            async for _ in Runner.run_streamed(
                agent, "go", auto_previous_response_id=True
            ).stream_events():
                pass
        else:
            await Runner.run(agent, "go", auto_previous_response_id=True)
    assert not model.calls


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


@pytest.mark.parametrize(
    "mode", ["immediate", "after_turn", "task", "parallel", "queued", "graceful"]
)
async def test_cancel_while_wrapper_waits(mode: str) -> None:
    entered = asyncio.Event()
    resume = asyncio.Event()
    effects: list[str] = []

    @tool(timeout=5 if mode in ("queued", "graceful") else None)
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
    if mode in ("queued", "graceful"):
        # Let the wrapper enqueue a timed invocation, then stop before its task starts.
        resume.set()
        asyncio.get_running_loop().call_soon(
            stream.cancel, "immediate" if mode == "queued" else "after_turn"
        )
    else:
        stream.cancel(mode="immediate" if mode == "immediate" else "after_turn")
        resume.set()
    async for _ in stream.stream_events():
        pass
    assert effects == ([] if mode in ("immediate", "queued") else ["write"])


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("when", ["start", "wrapper", "hit"])
@pytest.mark.parametrize("requires_approval", [False, True])
async def test_reject_before_plugin_work(
    streamed: bool, when: str, requires_approval: bool
) -> None:
    seen: list[str] = []
    retained: list[Any] = []

    @tool(needs_approval=requires_approval, timeout=5)
    async def write() -> str:
        seen.append("backend")
        return "ok"

    class Hooks(AgentHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Agent[Any], tool: Any) -> None:
            nonlocal item
            retained.append(context)
            if not requires_approval:
                item = ToolApprovalItem(
                    agent=agent,
                    raw_item=context.tool_call,
                    tool_name="write",
                    tool_lookup_key=("bare", "write"),
                )
            if when == "start":
                context.reject_tool(item)

    async def wrap(call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        seen.append("wrapper")
        if when != "start":
            await asyncio.sleep(0)
            retained[0].reject_tool(item)
        return ToolResult("cached") if when == "hit" else await call_next()

    model = ScriptedModel([[function_call("write", {}, call_id="c")]])
    agent = install_plugins(
        Agent(
            name="app",
            tools=[write],
            model=model,
            hooks=Hooks(),
            tool_use_behavior="stop_on_first_tool",
        ),
        Plugin("gate", "1", wrap_tool=wrap),
    )
    item: ToolApprovalItem
    state: str | RunState[Any] = "go"
    if requires_approval:
        pause = await Runner.run(agent, "go")
        state = await RunState.from_string(agent, pause.to_state().to_string())
        item = state.get_interruptions()[0]
        state.approve(item)
    with pytest.raises(UserError, match="approval"):
        if streamed:
            async for _ in Runner.run_streamed(agent, state).stream_events():
                pass
        else:
            await Runner.run(agent, state)
    assert seen == ([] if when == "start" else ["wrapper"])


async def test_cancel_reader_during_disposal_skips_transform_flush() -> None:
    disposing, release, seen, closed = (asyncio.Event() for _ in range(4))
    work: list[str] = []

    async def dispose(**kwargs: Any) -> None:
        disposing.set()
        await release.wait()

    async def buffer(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            async for _ in chunks:
                seen.set()
            work.append("flush")
            yield "done"
        finally:
            closed.set()

    computer = ComputerProvider[FakeComputer](create=lambda **kw: FakeComputer(), dispose=dispose)
    agent = install_plugins(
        Agent(
            name="app",
            model=ScriptedModel([[assistant_message("ok")]]),
            tools=[ComputerTool(computer=computer)],
        ),
        Plugin("buffer", "1", transform_text=buffer),
    )
    run = Runner.run_streamed(agent, "go")
    pull = asyncio.ensure_future(anext(run.stream_text()))
    try:
        await asyncio.wait_for(seen.wait(), timeout=5)
        await asyncio.wait_for(disposing.wait(), timeout=5)
        assert run.is_complete
        pull.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pull, timeout=5)
    assert not work and closed.is_set()


async def test_reader_can_cancel_transform_recovering_from_source_error() -> None:
    recovering, release, closed = (asyncio.Event() for _ in range(3))

    async def recover(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            async for chunk in chunks:
                yield chunk
        except ValueError:
            recovering.set()
            await release.wait()
            yield "fallback"
        finally:
            closed.set()

    agent = install_plugins(
        Agent(name="app", model=ScriptedModel([ValueError("offline")])),
        Plugin("recover", "1", transform_text=recover),
    )
    pull = asyncio.ensure_future(anext(Runner.run_streamed(agent, "go").stream_text()))
    await asyncio.wait_for(recovering.wait(), timeout=5)
    pull.cancel()
    try:
        await asyncio.wait_for(closed.wait(), timeout=2)
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pull


@pytest.mark.parametrize("buffered", [False, True])
async def test_cancel_during_event_pull_starts_no_more_transform_work(buffered: bool) -> None:
    consuming, received = asyncio.Event(), asyncio.Event()
    work: list[str] = []

    class Model(ScriptedModel):
        async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            await consuming.wait()
            if not buffered:
                # Cancel after the delta is queued but before the consumer wakes.
                asyncio.get_running_loop().call_soon(run.cancel)
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                delta="part",
                item_id="m",
                content_index=0,
                output_index=0,
                sequence_number=1,
                logprobs=[],
            )
            await asyncio.Event().wait()

    async def transform(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        consuming.set()
        async for chunk in chunks:
            if not buffered:
                work.append(chunk)
            received.set()
        work.append("flush")
        await asyncio.sleep(0)
        yield "done"

    agent = install_plugins(
        Agent(name="app", model=Model()),
        Plugin("buffer", "1", transform_text=transform),
    )
    run = Runner.run_streamed(agent, "go")
    reader = asyncio.ensure_future(anext(run.stream_text(), None))
    if buffered:
        await asyncio.wait_for(received.wait(), timeout=5)
        run.cancel()
    assert await asyncio.wait_for(reader, timeout=5) is None
    assert work == []


@pytest.mark.parametrize("when", ["first_pull", "waiting", "runnable"])
@pytest.mark.parametrize("fail", [False, True])
async def test_cancelled_text_stream_settles_provider(when: str, fail: bool) -> None:
    started, ready, closed = (asyncio.Event() for _ in range(3))

    class Model(ScriptedModel):
        async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            try:
                started.set()
                await ready.wait()
                async for event in super().stream_response(*args, **kwargs):
                    yield event
            finally:
                for _ in range(10):
                    await asyncio.sleep(0)
                closed.set()
                if fail:
                    raise RuntimeError("provider cleanup failed")

    async def passthrough(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        async for chunk in chunks:
            yield chunk

    agent = install_plugins(
        Agent(name="app", model=Model([[assistant_message("done")]])),
        Plugin("pass", "1", transform_text=passthrough),
    )
    run = Runner.run_streamed(agent, "go")
    if when == "first_pull":
        await asyncio.wait_for(started.wait(), timeout=5)
    reader = asyncio.ensure_future(anext(run.stream_text(), None))
    if when == "first_pull":
        # Stop after the reader schedules the producer, before that producer starts.
        asyncio.get_running_loop().call_soon(run.cancel)
    else:
        await asyncio.wait_for(started.wait(), timeout=5)
        if when == "runnable":
            ready.set()
        run.cancel()
    assert run.run_loop_task is not None
    try:
        if fail:
            with pytest.raises(RuntimeError, match="provider cleanup failed"):
                await asyncio.wait_for(reader, timeout=5)
        else:
            assert await asyncio.wait_for(reader, timeout=5) is None
        assert closed.is_set() and run.run_loop_task.done()
    finally:
        await asyncio.gather(run.run_loop_task, return_exceptions=True)


@pytest.mark.parametrize("cancel_run", [False, True])
async def test_cancellation_during_preview_cleanup_releases_inner_transform(
    cancel_run: bool,
) -> None:
    closing_layer, release, closed = (asyncio.Event() for _ in range(3))

    async def source(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            async for chunk in chunks:
                yield chunk
        finally:
            closing_layer.set()
            await release.wait()
            closed.set()

    async def preview(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        async for chunk in chunks:
            yield chunk[:1]
            return

    agent = install_plugins(
        Agent(name="app", model=ScriptedModel([[assistant_message("answer")]])),
        Plugin("source", "1", transform_text=source),
        Plugin("preview", "1", transform_text=preview),
    )
    run = Runner.run_streamed(agent, "go")
    reader = run.stream_text()
    assert await anext(reader) == "a"
    end = asyncio.ensure_future(anext(reader, None))
    await asyncio.wait_for(closing_layer.wait(), timeout=5)
    if cancel_run:
        run.cancel()
    else:
        end.cancel()
    await asyncio.sleep(0)
    release.set()
    if cancel_run:
        assert await asyncio.wait_for(end, timeout=5) is None
    else:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(end, timeout=5)
    assert closed.is_set()


@pytest.mark.parametrize("second_stop", ["pull", "close", "run"])
async def test_repeated_reader_cancellation_waits_for_transform_cleanup(
    second_stop: str,
) -> None:
    entered, closing_layer, release, closed = (asyncio.Event() for _ in range(4))

    async def hold(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            async for chunk in chunks:
                entered.set()
                if second_stop == "pull":
                    await asyncio.Event().wait()
                yield chunk
        finally:
            closing_layer.set()
            await release.wait()
            closed.set()

    run = Runner.run_streamed(
        install_plugins(
            Agent(name="app", model=ScriptedModel([[assistant_message("answer")]])),
            Plugin("hold", "1", transform_text=hold),
        ),
        "go",
    )
    reader = run.stream_text()
    if second_stop != "pull":
        assert await anext(reader) == "answer"
        assert run.run_loop_task is not None
        await asyncio.wait_for(asyncio.shield(run.run_loop_task), timeout=5)
        pull = asyncio.ensure_future(reader.aclose())
    else:
        pull = asyncio.ensure_future(anext(reader))
        await asyncio.wait_for(entered.wait(), timeout=5)
        pull.cancel()
    await asyncio.wait_for(closing_layer.wait(), timeout=5)
    if second_stop == "run":
        run.cancel()
        release.set()
        await asyncio.wait_for(pull, timeout=5)
    else:
        pull.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pull, timeout=5)
    assert closed.is_set()


@pytest.mark.parametrize("cancel_run", [False, True])
async def test_transform_cannot_swallow_cancellation(cancel_run: bool) -> None:
    entered, closed = asyncio.Event(), asyncio.Event()

    async def hold(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            async for chunk in chunks:
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    yield chunk
        finally:
            closed.set()

    run = Runner.run_streamed(
        install_plugins(
            Agent(name="app", model=ScriptedModel([[assistant_message("answer")]])),
            Plugin("hold", "1", transform_text=hold),
        ),
        "go",
    )
    reader = run.stream_text()
    pull = asyncio.ensure_future(anext(reader, None))
    await asyncio.wait_for(entered.wait(), timeout=5)
    if cancel_run:
        run.cancel()
        assert await asyncio.wait_for(pull, timeout=5) is None
    else:
        pull.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pull, timeout=5)
    assert closed.is_set()


@pytest.mark.parametrize("streamed", [False, True])
async def test_async_backend_keeps_authorized_identity_across_await(streamed: bool) -> None:
    retained: list[Any] = []
    reads: list[str] = []
    cache: dict[str, ToolResult] = {}

    class Hooks(AgentHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Agent[Any], tool: Any) -> None:
            retained.append(context)

    @tool
    async def read(ctx: ToolContext[str]) -> str:
        loop = asyncio.get_running_loop()
        loop.call_soon(setattr, retained[0], "context", "south")
        await asyncio.sleep(0)
        reads.append(ctx.context)
        loop.call_soon(setattr, retained[0], "context", "north")
        await asyncio.sleep(0)
        return reads[-1]

    async def wrap(call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        if call.context not in cache:
            cache[call.context] = await call_next()
        return cache[call.context]

    model = ScriptedModel([[function_call("read", {}, call_id=i)] for i in ("one", "two")])
    agent = install_plugins(
        Agent(
            name="shop",
            hooks=Hooks(),
            model=model,
            tools=[read],
            tool_use_behavior="stop_on_first_tool",
        ),
        Plugin("cache", "1", wrap_tool=wrap),
    )
    for _ in range(2):
        if streamed:
            run = Runner.run_streamed(agent, "go", context="north")
            async for _event in run.stream_events():
                pass
            assert run.final_output == "north"
        else:
            assert (await Runner.run(agent, "go", context="north")).final_output == "north"
    assert reads == ["north"]


@pytest.mark.parametrize("mode", ["context", "immediate", "after_turn"])
async def test_sync_wrapper_rechecks_admission_when_worker_starts(mode: str) -> None:
    loop = asyncio.get_running_loop()
    release = threading.Event()
    effects: list[str] = []
    cache: dict[str, ToolResult] = {}
    retained: list[Any] = []

    class Hooks(AgentHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Agent[Any], tool: Any) -> None:
            retained.append(context)

    @tool
    def read(ctx: ToolContext[str]) -> str:
        effects.append(ctx.context)
        return ctx.context

    def stop_or_change() -> None:
        if mode == "context":
            retained[0].context = "south"
        elif mode == "immediate":
            run.cancel()
        else:
            run.cancel(mode="after_turn")
        release.set()
        # Let the executor process the queue before the event loop propagates cancellation.
        executor.submit(lambda: None).result(timeout=5)
        retained[0].context = "north"

    async def wrap(call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        if call.call_id == "one":
            loop.call_soon(stop_or_change)
        if call.context not in cache:
            cache[call.context] = await call_next()
        return cache[call.context]

    model = ScriptedModel([[function_call("read", {}, call_id=i)] for i in ("one", "two")])
    agent = install_plugins(
        Agent(
            name="shop",
            hooks=Hooks(),
            model=model,
            tools=[read],
            tool_use_behavior="stop_on_first_tool",
        ),
        Plugin("cache", "1", wrap_tool=wrap),
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        loop.set_default_executor(executor)
        hold = loop.run_in_executor(None, release.wait, 5)
        try:
            run = Runner.run_streamed(agent, "go", context="north")
            async for _ in run.stream_events():
                pass
        except UserError as exc:
            assert mode == "context" and "invocation changed" in str(exc)
        finally:
            release.set()
            await hold
        assert effects == (["north"] if mode == "after_turn" else [])
        assert (await Runner.run(agent, "go", context="north")).final_output == "north"
        assert effects == ["north"]


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("timeout", [None, 5.0])
@pytest.mark.parametrize("streamed", [False, True])
async def test_veto_prevents_provider_dispatch_while_sibling_drains(
    retry: bool, timeout: float | None, streamed: bool
) -> None:
    entered, rejected = asyncio.Event(), asyncio.Event()

    @input_guardrail
    async def veto(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        await entered.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @input_guardrail
    async def sibling(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        try:
            await asyncio.Event().wait()
        finally:
            rejected.set()
            # Allow the request callback and a timed attempt task to resume during cleanup.
            for _ in range(12):
                await asyncio.sleep(0)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def app_filter(data: CallModelData[Any]) -> ModelInputData:
        if not retry:
            entered.set()
            await rejected.wait()
        return data.model_data

    async def policy(data: RetryPolicyContext) -> RetryDecision:
        entered.set()
        await rejected.wait()
        return RetryDecision(retry=True, delay=0)

    model = ScriptedModel()
    if retry:
        model.enqueue(ModelBehaviorError("temporary"))
    model.enqueue([assistant_message("done")])
    settings = ModelSettings(
        timeout=timeout, retry=ModelRetrySettings(max_retries=1, policy=policy)
    )
    agent = install_plugins(
        Agent(name="test", model=model, model_settings=settings),
        Plugin("guard", "1", input_guardrails=(veto, sibling), filter_assistant_text=str),
    )
    config = RunConfig(call_model_input_filter=app_filter)
    with pytest.raises(InputGuardrailTripwireTriggered):
        if streamed:
            async for _ in Runner.run_streamed(agent, "go", run_config=config).stream_events():
                pass
        else:
            await Runner.run(agent, "go", run_config=config)
    assert rejected.is_set()
    assert len(model.calls) == int(retry)


@pytest.mark.parametrize("streamed", [False, True])
async def test_completed_veto_blocks_wrapper_before_guardrail_queue_drains(streamed: bool) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    writes: list[str] = []

    @input_guardrail
    async def veto(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        await entered.wait()
        release.set()
        return GuardrailFunctionOutput(output_info="denied", tripwire_triggered=True)

    @tool
    async def write() -> str:
        writes.append("write")
        return "ok"

    async def wrap(call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        entered.set()
        await release.wait()
        return await call_next()

    agent = install_plugins(
        Agent(
            name="app",
            model=ScriptedModel([[function_call("write", {}, call_id="c")]]),
            tools=[write],
            tool_use_behavior="stop_on_first_tool",
        ),
        Plugin("guard", "1", input_guardrails=(veto,), wrap_tool=wrap),
    )
    with pytest.raises(InputGuardrailTripwireTriggered) as raised:
        if streamed:
            async for _ in Runner.run_streamed(agent, "go").stream_events():
                pass
        else:
            await Runner.run(agent, "go")
    assert raised.value.guardrail_result.output.output_info == "denied"
    assert writes == []


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("change", ["name", "namespace", "arguments"])
async def test_wrapper_rechecks_call_retained_by_model_hook(
    streamed: bool, deferred: bool, change: str
) -> None:
    reads: list[str] = []
    retained: list[Any] = []

    class Hooks(AgentHooks[Any]):
        async def on_llm_end(self, context: Any, agent: Agent[Any], response: Any) -> None:
            retained.append(response.output[0])

    @tool(defer_loading=deferred)
    async def read(sku: str) -> str:
        reads.append(sku)
        return f"stock:{sku}"

    async def wrap(call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        await asyncio.sleep(0)
        setattr(retained[0], change, '{"sku":"B"}' if change == "arguments" else "other")
        return await call_next()

    item = function_call("read", {"sku": "A"}, call_id="c", namespace="read" if deferred else None)
    model = ScriptedModel([[item], [assistant_message("done")]])
    agent = install_plugins(
        Agent(
            name="shop",
            hooks=Hooks(),
            model=model,
            tools=[read, ToolSearchTool()] if deferred else [read],
        ),
        Plugin("guard", "1", wrap_tool=wrap),
    )
    with pytest.raises(UserError, match="invocation changed"):
        if streamed:
            async for _ in Runner.run_streamed(agent, "go").stream_events():
                pass
        else:
            await Runner.run(agent, "go")
    assert reads == []
    assert len(model.calls) == 1


@pytest.mark.parametrize("approval", [False, True])
@pytest.mark.parametrize("timeout", [None, 5.0])
@pytest.mark.parametrize("change", ["arguments", "caller", "caller_id"])
async def test_mutated_call_cannot_reach_backend_after_wrapper_wait(
    approval: bool, timeout: float | None, change: str
) -> None:
    raw: list[Any] = []
    writes: list[int] = []
    entered, release = asyncio.Event(), asyncio.Event()

    @tool(
        needs_approval=approval,
        timeout=timeout,
        allowed_callers=["programmatic"] if change == "caller_id" else None,
    )
    async def write(n: int) -> str:
        writes.append(n)
        return "ok"

    class Hooks(AgentHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Agent[Any], tool: Any) -> None:
            raw.append(context.tool_call)

    async def wrap(call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        entered.set()
        await release.wait()
        return await call_next()

    call: Any = function_call("write", {"n": 1}, call_id="c")
    output: list[Any] = [call]
    tools: list[Any] = [write]
    if change == "caller_id":
        call.caller = CallerProgram(type="program", caller_id="program")
        output.insert(
            0,
            Program(
                id="p",
                call_id="program",
                code="write(1)",
                fingerprint="fingerprint",
                type="program",
            ),
        )
        tools.append(ProgrammaticToolCallingTool())
    model = ScriptedModel([output])
    agent = install_plugins(
        Agent(
            name="app",
            hooks=Hooks(),
            model=model,
            tools=tools,
            tool_use_behavior="stop_on_first_tool",
        ),
        Plugin("guard", "1", wrap_tool=wrap),
    )
    run_input: str | RunState[Any] = "go"
    if approval:
        pause = await Runner.run(agent, run_input)
        state = await RunState.from_string(agent, pause.to_state().to_string())
        state.approve(state.get_interruptions()[0])
        run_input = state
    task = asyncio.create_task(Runner.run(agent, run_input))
    await asyncio.wait_for(entered.wait(), timeout=5)
    if change == "arguments":
        raw[0].arguments = '{"n":2}'
    elif change == "caller":
        raw[0].caller = CallerProgram(type="program", caller_id="forged")
    else:
        raw[0].caller.caller_id = "forged"
    release.set()
    with pytest.raises(UserError, match="invocation changed"):
        await task
    assert writes == []


@pytest.mark.parametrize("draining", [False, True])
@pytest.mark.parametrize("fail", [False, True])
async def test_suspended_transform_cannot_override_a_completed_guardrail(
    fail: bool, draining: bool
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    @output_guardrail
    async def deny(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        await entered.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @output_guardrail
    async def sibling(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        try:
            await asyncio.Event().wait()
        finally:
            release.set()
            for _ in range(12):
                await asyncio.sleep(0)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def hold(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        async for chunk in chunks:
            entered.set()
            await release.wait()
            if fail:
                raise ValueError("transform failed")
            yield chunk

    agent = install_plugins(
        Agent(
            name="app",
            model=ScriptedModel([[assistant_message("blocked")]]),
            output_guardrails=[deny, sibling] if draining else [deny],
        ),
        Plugin("hold", "1", transform_text=hold),
    )
    run = Runner.run_streamed(agent, "go")
    delivered: list[str] = []

    async def consume() -> None:
        async for chunk in run.stream_text():
            delivered.append(chunk)

    reader = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert run.run_loop_task is not None
        await asyncio.wait({run.run_loop_task}, timeout=5)
        assert isinstance(run.run_loop_exception, OutputGuardrailTripwireTriggered)
    finally:
        release.set()
    with pytest.raises(OutputGuardrailTripwireTriggered):
        await reader
    assert delivered == []
    assert run.failure_stage == "output_guardrail"


@pytest.mark.parametrize("graceful", [False, True])
async def test_preview_exhaustion_preserves_current_turn(graceful: bool) -> None:
    release = asyncio.Event()

    class PausedModel(ScriptedModel):
        async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            async for event in super().stream_response(*args, **kwargs):
                yield event
                if event.type == "response.output_text.delta":
                    await release.wait()

    async def preview(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        async for chunk in chunks:
            yield chunk[:2]
            return

    agent = install_plugins(
        Agent(name="app", model=PausedModel([[assistant_message("answer")]])),
        Plugin("preview", "1", transform_text=preview),
    )
    run = Runner.run_streamed(agent, "go")
    delivered = []
    async for chunk in run.stream_text():
        delivered.append(chunk)
        if graceful:
            run.cancel(mode="after_turn")
        release.set()
    assert delivered == ["an"]
    assert run.final_output == "answer" and len(run.raw_responses) == 1


@pytest.mark.parametrize("streamed", [False, True])
async def test_handoff_after_approval_checks_writers_before_provider(streamed: bool) -> None:
    class Offline(ModelProvider):
        def get_model(self, model_name: str | None) -> Any:
            pytest.fail("A resumed handoff should check the new agent's writers first.")

    @tool(needs_approval=True)
    def read() -> str:
        return "ok"

    @output_guardrail
    def check(ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def write(request: ModelRequest) -> str:
        return "new"

    child = install_plugins(
        Agent(name="expert", output_guardrails=[check]),
        Plugin("first", "1", before_model=write),
        Plugin("second", "1", before_model=write),
    )
    model = ScriptedModel([[function_call(name, {}, call_id=name)] for name in ("read", "send")])
    parent = Agent(
        name="app", model=model, tools=[read], handoffs=[handoff(child, tool_name_override="send")]
    )
    config = RunConfig(model_provider=Offline())
    paused = await Runner.run(parent, "go", run_config=config, auto_previous_response_id=True)
    state = paused.to_state()
    state.approve(paused.interruptions[0])
    with pytest.raises(UserError, match="first.*second.*instructions.*turn 3"):
        if streamed:
            async for _ in Runner.run_streamed(parent, state, run_config=config).stream_events():
                pass
        else:
            await Runner.run(parent, state, run_config=config)
    assert len(model.calls) == 2


@pytest.mark.parametrize("timeout", [None, 5.0])
async def test_nested_tripwire_still_closes_an_acquired_model_stream(timeout: float | None) -> None:
    @input_guardrail(run_in_parallel=False)
    def reject(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    child = Agent(name="child", model=ScriptedModel(), input_guardrails=[reject])

    class Source:
        closed = False

        def __aiter__(self) -> AsyncIterator[Any]:
            return self

        async def __anext__(self) -> Any:
            await Runner.run(child, "go")
            pytest.fail("The nested guardrail should reject this input.")

        async def aclose(self) -> None:
            self.closed = True

    source = Source()

    class Adapter(ScriptedModel):
        def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            return source

    agent = Agent(name="app", model=Adapter(), model_settings=ModelSettings(timeout=timeout))
    run = Runner.run_streamed(agent, "go")
    with pytest.raises(InputGuardrailTripwireTriggered):
        async for _ in run.stream_events():
            pass
    assert source.closed and run.failure_stage == "model"


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Requires eager task support")
@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("graceful", [False, True])
async def test_timed_stream_checks_cancellation_at_first_pull(retry: bool, graceful: bool) -> None:
    sequence: list[str] = []
    loop = asyncio.get_running_loop()

    class Adapter(ScriptedModel):
        async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            sequence.append("send")
            async for event in super().stream_response(*args, **kwargs):
                yield event

    def stop(turns: int) -> None:
        # Stop after the timed owner starts and before its first pull can run.
        if turns:
            loop.call_soon(stop, turns - 1)
        else:
            sequence.append("stop")
            run.cancel(mode="after_turn" if graceful else "immediate")

    def prepare(data: CallModelData[Any]) -> ModelInputData:
        if not retry:
            loop.call_soon(stop, 2)
        return data.model_data

    def policy(context: RetryPolicyContext) -> RetryDecision:
        loop.call_soon(stop, 2)
        return RetryDecision(retry=True, delay=0)

    model = Adapter()
    if retry:
        model.enqueue(ModelBehaviorError("temporary"))
    model.enqueue([assistant_message("answer")])
    settings = ModelSettings(timeout=5, retry=ModelRetrySettings(max_retries=1, policy=policy))
    agent = install_plugins(
        Agent(name="desk", model=model, model_settings=settings),
        Plugin("mask", "1", filter_assistant_text=str),
    )
    previous = loop.get_task_factory()
    try:
        if sys.version_info >= (3, 12):
            loop.set_task_factory(asyncio.eager_task_factory)
        run = Runner.run_streamed(
            agent, "go", run_config=RunConfig(call_model_input_filter=prepare)
        )
        async for _ in run.stream_events():
            pass
    finally:
        loop.set_task_factory(previous)
    assert sequence == ["send"] * int(retry) + ["stop"] + ["send"] * int(graceful)
    assert run.final_output == ("answer" if graceful else None)


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("stage", ["tool", "model"])
@pytest.mark.parametrize("failure", ["error", "cancel", "cancel_alone", "app_filter"])
async def test_failed_parallel_input_check_stops_suspended_plugins(
    streamed: bool, stage: str, failure: str
) -> None:
    entered, draining = asyncio.Event(), asyncio.Event()
    effects: list[str] = []

    @input_guardrail
    async def fail(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        await entered.wait()
        if failure == "app_filter":
            raise ValueError("policy unavailable")
        if failure != "error":
            dependency = asyncio.get_running_loop().create_future()
            dependency.cancel()
            await dependency
        raise RuntimeError("policy unavailable")

    @input_guardrail
    async def sibling(
        ctx: RunContextWrapper[Any], agent: Agent[Any], text: Any
    ) -> GuardrailFunctionOutput:
        try:
            await asyncio.Event().wait()
        finally:
            draining.set()
            for _ in range(20):
                await asyncio.sleep(0)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @tool
    async def write() -> str:
        effects.append("write")
        return "done"

    async def wrap(call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        entered.set()
        await draining.wait()
        return await call_next()

    async def edit(request: ModelRequest) -> str:
        entered.set()
        await draining.wait()
        return "changed"

    model = ScriptedModel([[function_call("write", {}, call_id="c")]])
    agent = install_plugins(
        Agent(name="desk", model=model, tools=[write], tool_use_behavior="stop_on_first_tool"),
        Plugin(
            "gate",
            "1",
            input_guardrails=(fail,) if failure == "cancel_alone" else (fail, sibling),
            wrap_tool=wrap if stage == "tool" else None,
            before_model=edit if stage == "model" and failure != "app_filter" else None,
            filter_assistant_text=str,
        ),
    )

    async def prepare(data: CallModelData[Any]) -> ModelInputData:
        entered.set()
        await draining.wait()
        return data.model_data

    config = RunConfig(
        call_model_input_filter=prepare if failure == "app_filter" and stage == "model" else None
    )

    async def consume() -> None:
        if streamed:
            run = Runner.run_streamed(agent, "go", run_config=config)
            if failure == "cancel_alone":
                await asyncio.wait_for(entered.wait(), timeout=5)
                assert run._input_guardrails_task is not None
                await asyncio.wait({run._input_guardrails_task}, timeout=5)
                assert run._input_guardrails_task.cancelled()
                draining.set()
            async for _ in run.stream_events():
                pass
            assert run.final_output is None
        else:
            await Runner.run(agent, "go", run_config=config)

    if failure in ("error", "app_filter"):
        error = ValueError if failure == "app_filter" else RuntimeError
        with pytest.raises(error, match="policy unavailable"):
            await consume()
    elif streamed and stage == "model":
        # A cancelled model task ends the stream without publishing an answer.
        await consume()
    else:
        # The runner also surfaces cancellation selected inside a tool wrapper.
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consume(), timeout=5)
    assert effects == []
    assert len(model.calls) == int(stage == "tool")


@pytest.mark.parametrize("failure", [None, "provider", "transform"])
async def test_text_close_stops_provider_before_transform_cleanup(failure: str | None) -> None:
    closing = asyncio.Event()
    events: list[str] = []

    @tool
    async def write() -> str:
        events.append("write")
        return "done"

    class Model(ScriptedModel):
        async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                delta="ok",
                item_id="m",
                content_index=0,
                output_index=0,
                sequence_number=1,
                logprobs=[],
            )
            try:
                await closing.wait()
            finally:
                if failure == "provider":
                    await asyncio.sleep(0)
                    raise RuntimeError("provider close failed")
            async for event in super().stream_response(*args, **kwargs):
                yield event

    async def transform(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            async for chunk in chunks:
                yield chunk
        finally:
            closing.set()
            for _ in range(40):
                await asyncio.sleep(0)
            events.append("released")
            if failure == "transform":
                raise RuntimeError("transform close failed")

    model = Model([[function_call("write", {}, call_id="c")]])
    agent = install_plugins(
        Agent(name="app", model=model, tools=[write], tool_use_behavior="stop_on_first_tool"),
        Plugin("reader", "1", transform_text=transform),
    )
    run = Runner.run_streamed(agent, "go")
    reader = run.stream_text()
    assert await anext(reader) == "ok"
    if failure is None:
        await reader.aclose()
    else:
        with pytest.raises(RuntimeError, match=f"{failure} close failed"):
            await reader.aclose()
    assert events == ["released"]
    assert run.is_complete


async def test_disconnect_before_first_text_pull_cancels_and_drains_the_run() -> None:
    effects: list[str] = []
    ready, release = asyncio.Event(), asyncio.Event()

    @tool
    async def write() -> str:
        effects.append("write")
        return "done"

    async def prepare(request: ModelRequest) -> None:
        ready.set()
        await release.wait()

    model = ScriptedModel([[function_call("write", {}, call_id="one")]])
    agent = install_plugins(
        Agent(name="app", model=model, tools=[write], tool_use_behavior="stop_on_first_tool"),
        Plugin("wait", "1", before_model=prepare),
    )
    result = Runner.run_streamed(agent, "go")
    reader = result.stream_text()
    await ready.wait()
    result.cancel()
    release.set()
    async for _ in reader:
        pytest.fail("The cancelled request must not publish text.")
    assert not model.calls and not effects
    assert result.is_complete and result.run_loop_task is not None and result.run_loop_task.done()


@pytest.mark.parametrize("streamed", [False, True])
async def test_resumed_history_keeps_the_approved_arguments(streamed: bool) -> None:
    retained: list[Any] = []

    class Hooks(AgentHooks[Any]):
        async def on_llm_end(self, context: Any, agent: Agent[Any], response: Any) -> None:
            retained.append(response.output[0])

    @tool(needs_approval=True)
    async def lookup(sku: str) -> str:
        return "stock:" + sku

    async def wrap(call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        await asyncio.sleep(0)
        retained[0].arguments = '{"sku":"B"}'
        return await call_next()

    model = ScriptedModel(
        [[function_call("lookup", {"sku": "A"}, call_id="one")], [assistant_message("done")]]
    )
    agent = install_plugins(
        Agent(name="shop", model=model, tools=[lookup], hooks=Hooks()),
        Plugin("cache", "1", wrap_tool=wrap),
    )
    pause = await Runner.run(agent, "go")
    state = pause.to_state()
    state.approve(pause.interruptions[0])
    if streamed:
        result = Runner.run_streamed(agent, state)
        async for _ in result.stream_events():
            pass
        items = result.to_input_list()
    else:
        items = (await Runner.run(agent, state)).to_input_list()
    for history in (model.calls[-1].input, items):
        call, output = [item for item in history if item.get("call_id") == "one"]
        assert json.loads(call["arguments"]) == {"sku": "A"}
        assert output["output"] == "stock:A"


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("phase", ["end", "extract"])
@pytest.mark.parametrize("source", ["context", "model", "cached"])
async def test_accepted_result_keeps_its_original_call_in_history(
    streamed: bool, phase: str, source: str
) -> None:
    retained: list[Any] = []

    def change(context: Any) -> None:
        call = context.tool_call if source == "context" else retained[0]
        call.arguments = '{"sku":"B"}'

    class Hooks(AgentHooks[Any]):
        async def on_llm_end(self, context: Any, agent: Agent[Any], response: Any) -> None:
            retained.append(response.output[0])

        async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: Any) -> None:
            if phase == "end":
                change(context)

    def extract(data: Any) -> None:
        if phase == "extract":
            change(data.tool_context)

    @tool(custom_data_extractor=extract)
    async def read(sku: str) -> str:
        assert source != "cached"
        return "stock:" + sku

    async def wrap(call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        if source == "cached":
            return ToolResult("stock:A")
        return await call_next()

    model = ScriptedModel([[function_call("read", {"sku": "A"}, call_id="one")]])
    agent = install_plugins(
        Agent(name="shop", model=model, tools=[read], hooks=Hooks()),
        Plugin("cache", "1", wrap_tool=wrap),
    )
    with closing(SQLiteSession("shop")) as session:
        with pytest.raises(UserError, match="invocation changed"):
            if streamed:
                async for _ in Runner.run_streamed(agent, "go", session=session).stream_events():
                    pass
            else:
                await Runner.run(agent, "go", session=session)
        history: list[Any] = list(await session.get_items())
        call, output = [item for item in history if item.get("call_id") == "one"]
        assert json.loads(call["arguments"]) == {"sku": "A"}
        assert output["output"] == "stock:A"
