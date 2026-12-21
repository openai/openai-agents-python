from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Literal

import pytest
from openai.types.responses import ResponseTextDeltaEvent

from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ModelSettings,
    ModelTimeoutError,
    RunConfig,
    RunHooks,
    Runner,
)
from agents.decorators import input_guardrail, tool
from agents.items import TResponseStreamEvent
from agents.plugins import ModelCall, ModelPatch, Plugin, ToolCall, check_cancelled
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call


@pytest.mark.asyncio
async def test_client_filters_flush_in_order_and_do_not_change_results() -> None:
    def hold_last():
        pending = ""

        def transform(chunk: str, final: bool) -> str:
            nonlocal pending
            text = pending + chunk
            pending = text[-1:]
            return text if final else text[:-1]

        return transform

    plugins = [
        Plugin("hold", "1", create_text_filter=hold_last),
        Plugin("mask", "1", create_text_filter=lambda: lambda text, final: text.replace("X", "*")),
    ]
    agent = Agent(name="test", model=ScriptedModel([[assistant_message("abX")]] * 2))
    config = RunConfig(plugins=plugins)
    entered = asyncio.Event()
    finish = asyncio.Event()

    class Pause(RunHooks[Any]):
        async def on_llm_end(self, context, agent, response):
            entered.set()
            await finish.wait()

    for graceful in (False, True):
        result = Runner.run_streamed(
            agent, "hi", run_config=config, hooks=Pause() if graceful else None
        )
        reader = result.stream_text()
        assert await anext(reader) == "ab"
        if graceful:
            await asyncio.wait_for(entered.wait(), 3)
            result.cancel(mode="after_turn")
            finish.set()
        assert [chunk async for chunk in reader] == ["*"]
        assert result.final_output == "abX"


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_stopping_delivery_closes_the_provider_without_flushing(fail: bool) -> None:
    closed = asyncio.Event()
    flushed = False

    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        try:
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                item_id="msg_1",
                content_index=0,
                output_index=0,
                sequence_number=1,
                delta="private",
                logprobs=[],
            )
            await asyncio.Event().wait()
        finally:
            closed.set()

    def filter_text(chunk: str, final: bool) -> str:
        nonlocal flushed
        flushed = final
        if fail:
            raise ValueError("filter failed")
        return "*"

    agent = Agent(name="test", model=ScriptedModel([ModelStep.stream(stream)]))
    config = RunConfig(plugins=[Plugin("mask", "1", create_text_filter=lambda: filter_text)])
    result = Runner.run_streamed(agent, "hi", run_config=config)
    text = result.stream_text()
    try:
        if fail:
            with pytest.raises(ValueError, match="filter failed"):
                await anext(text)
        else:
            assert await anext(text) == "*"
            await text.aclose()
        assert closed.is_set()
        assert not flushed
    finally:
        result.cancel()
        await text.aclose()


@pytest.mark.asyncio
async def test_cancelled_provider_does_not_release_a_partial_match() -> None:
    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        yield ResponseTextDeltaEvent(
            type="response.output_text.delta",
            item_id="msg_1",
            content_index=0,
            output_index=0,
            sequence_number=1,
            delta="public: priv",
            logprobs=[],
        )
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    def hold_prefix(chunk: str, final: bool) -> str:
        return "priv" if final else chunk.removesuffix("priv")

    agent = Agent(name="test", model=ScriptedModel([ModelStep.stream(stream)]))
    config = RunConfig(plugins=[Plugin("mask", "1", create_text_filter=lambda: hold_prefix)])
    result = Runner.run_streamed(agent, "hi", run_config=config)
    assert [text async for text in result.stream_text()] == ["public: "]


@pytest.mark.asyncio
async def test_overlapping_streams_use_their_own_plugin_selection() -> None:
    observed: list[str] = []

    def observe(call: ModelCall) -> None:
        observed.append(call.agent_name)

    def start(name: str):
        agent = Agent(name=name, model=ScriptedModel([[assistant_message("raw")]]))
        return Runner.run_streamed(agent, "hi", run_config=config)

    config = RunConfig()
    first = start("first")
    config.plugins = [
        Plugin(
            "client",
            "1",
            before_model=observe,
            create_text_filter=lambda: lambda chunk, final: "" if final else "filtered",
        )
    ]
    second = start("second")
    assert [text async for text in first.stream_text()] == ["raw"]
    assert [text async for text in second.stream_text()] == ["filtered"]
    assert observed == ["second"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,timeout,parent",
    [
        pytest.param("immediate", None, None, id="immediate"),
        pytest.param("immediate", 10.0, None, id="immediate-timed-tool"),
        pytest.param("after_turn", None, None, id="finish-current-turn"),
        pytest.param("immediate", None, "stream", id="streamed-parent"),
        pytest.param("immediate", None, "ordinary", id="ordinary-parent"),
    ],
)
async def test_stop_while_tool_plugin_is_about_to_dispatch(
    mode: Literal["immediate", "after_turn"], timeout: float | None, parent: str | None
) -> None:
    ready = asyncio.Event()
    release = asyncio.Event()
    settled = asyncio.Event()
    writes: list[str] = []

    @tool(timeout=timeout)
    async def write() -> str:
        writes.append("saved")
        return "ok"

    async def prepare(call: ToolCall, call_next: Callable[[], Awaitable[Any]]) -> str:
        ready.set()
        try:
            await release.wait()
            return await call_next()
        finally:
            settled.set()

    model = ScriptedModel([[function_call("write", {}, call_id="save")]])
    agent = Agent(name="test", model=model, tools=[write], tool_use_behavior="stop_on_first_tool")
    config = RunConfig(plugins=[Plugin("prepare", "1", wrap_tool=prepare)])
    if parent:
        delegate = agent.as_tool(tool_name="delegate", tool_description="Save", run_config=config)
        parent_model = ScriptedModel(
            [
                [function_call("delegate", {"input": "save"}, call_id="outer")],
                [assistant_message("done")],
            ]
        )
        agent = Agent(name="parent", model=parent_model, tools=[delegate])
        config = RunConfig()

    # Do not yield between the stop request and making the continuation runnable.
    if parent == "ordinary":
        task = asyncio.create_task(Runner.run(agent, "save", run_config=config))
        try:
            await asyncio.wait_for(ready.wait(), 5)
        finally:
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
    else:
        result = Runner.run_streamed(agent, "save", run_config=config)
        try:
            await asyncio.wait_for(ready.wait(), 5)
        finally:
            result.cancel(mode=mode)
            release.set()
            async for _ in result.stream_events():
                pass
    await asyncio.wait_for(settled.wait(), 5)
    assert writes == (["saved"] if mode == "after_turn" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["veto", "stream-veto", "cancel", "stream"])
async def test_stopped_request_discards_a_plugin_fallback(stop: str) -> None:
    ready = asyncio.Event()
    events: list[str] = []

    @input_guardrail(run_in_parallel=True)
    async def veto(ctx, agent, data) -> GuardrailFunctionOutput:
        await ready.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    async def edit(call: ModelCall) -> ModelPatch:
        ready.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            events.append("interrupted")
        return ModelPatch(instructions="fallback")

    model = ScriptedModel([[assistant_message("unexpected")]])
    agent = Agent(name="test", model=model)
    config = RunConfig(
        plugins=[
            Plugin("writer", "1", before_model=edit),
            Plugin("next", "1", before_model=lambda _: events.append("next")),
        ],
        on_plugin_change=lambda _: events.append("change"),
        input_guardrails=[veto] if stop in {"veto", "stream-veto"} else [],
    )
    if stop == "stream":
        result = Runner.run_streamed(agent, "private", run_config=config)
        try:
            await asyncio.wait_for(ready.wait(), 5)
        finally:
            result.cancel()
            async for _ in result.stream_events():
                pass
    elif stop == "stream-veto":
        result = Runner.run_streamed(agent, "private", run_config=config)

        async def consume() -> None:
            async for _ in result.stream_text():
                pass

        with pytest.raises(InputGuardrailTripwireTriggered):
            await asyncio.wait_for(consume(), 5)
    elif stop == "cancel":
        task = asyncio.create_task(Runner.run(agent, "private", run_config=config))
        try:
            await asyncio.wait_for(ready.wait(), 5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    else:
        with pytest.raises(InputGuardrailTripwireTriggered):
            await asyncio.wait_for(Runner.run(agent, "private", run_config=config), 5)
    assert events == ["interrupted"]
    assert not model.calls


@pytest.mark.asyncio
async def test_stream_stop_prevents_later_model_start_hooks() -> None:
    ready = asyncio.Event()
    events: list[str] = []

    class First(RunHooks[Any]):
        async def on_llm_start(self, context, agent, system_prompt, input_items) -> None:
            ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                events.append("interrupted")

    class Second(RunHooks[Any]):
        async def on_llm_start(self, context, agent, system_prompt, input_items) -> None:
            events.append("second")

    model = ScriptedModel([[assistant_message("unexpected")]])
    config = RunConfig(
        plugins=[
            Plugin("first", "1", create_hooks=First),
            Plugin("second", "1", create_hooks=Second),
        ]
    )
    result = Runner.run_streamed(Agent(name="test", model=model), "private", run_config=config)
    try:
        await asyncio.wait_for(ready.wait(), 5)
    finally:
        result.cancel()
        async for _ in result.stream_events():
            pass
    assert events == ["interrupted"]
    assert not model.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage",
    [
        "start",
        "filter",
        "cleanup",
        "provider",
        "timed-provider",
        "removed",
        "late",
        "rejected",
        "child",
    ],
)
async def test_stream_veto_stops_pending_model_and_saves_only_user_input(stage: str) -> None:
    from agents import SQLiteSession

    ready = asyncio.Event()
    closed = asyncio.Event()
    client: list[str] = []
    release = asyncio.Event()

    @input_guardrail(run_in_parallel=True)
    async def veto(ctx, agent, data) -> GuardrailFunctionOutput:
        if stage != "start":
            await ready.wait()
        if stage == "late":
            await release.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    async def host_filter(data):
        if stage == "child":
            ready.set()
            while not result.input_guardrail_results:
                await asyncio.sleep(0)
        if stage in {"filter", "cleanup"}:
            ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if stage == "cleanup":
                    raise RuntimeError("filter cleanup failed") from None
                raise
        return data.model_data

    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        try:
            ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # The last delta races with the stop. The runner must close this stream.
                yield ResponseTextDeltaEvent(
                    type="response.output_text.delta",
                    item_id="msg_1",
                    content_index=0,
                    output_index=0,
                    sequence_number=1,
                    delta="late text",
                    logprobs=[],
                )
                await asyncio.sleep(0.1)
        finally:
            closed.set()

    session = SQLiteSession("test")
    model = ScriptedModel([ModelStep.stream(stream)])
    agent = Agent(name="test", model=model)
    plugin = Plugin("passive", "1")
    if stage == "child":
        child = Agent(name="child")
        agent.tools.append(child.as_tool("ask", "Ask.", run_config=RunConfig(plugins=[plugin])))
    config = RunConfig(
        plugins=[] if stage in {"removed", "late", "rejected", "child"} else [plugin],
        model_settings=ModelSettings(timeout=10 if stage == "timed-provider" else None),
        input_guardrails=[veto],
        call_model_input_filter=host_filter,
    )
    result = Runner.run_streamed(agent, "hello", run_config=config, session=session)

    async def read() -> None:
        if stage == "child":
            async for _ in result.stream_events():
                pass
            return
        if stage in {"late", "rejected"}:
            await ready.wait()
            if stage == "rejected":
                while not result.input_guardrail_results:
                    await asyncio.sleep(0)
            release.set()
        async for text in result.stream_text():
            client.append(text)

    try:
        with pytest.raises(InputGuardrailTripwireTriggered):
            await asyncio.wait_for(read(), 3)
        assert not client
        if stage == "child":
            assert not model.calls
        assert result.failure_stage == "input_guardrail"
        assert closed.is_set() == (
            stage in {"provider", "timed-provider", "removed", "late", "rejected"}
        )
        assert await session.get_items() == [{"role": "user", "content": "hello"}]
    finally:
        result.cancel()
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop",
    [
        "provider",
        "queued",
        "filter",
        "timed-provider",
        "deadline",
        "removed",
        "timed-removed",
        "child",
    ],
)
async def test_stream_stop_discards_text_on_both_sides_of_the_queue(stop: str) -> None:
    advance = asyncio.Event()
    closed = asyncio.Event()
    filtered: list[str] = []
    pulled_again = False

    def delta(text: str) -> ResponseTextDeltaEvent:
        return ResponseTextDeltaEvent(
            type="response.output_text.delta",
            item_id="msg_1",
            content_index=0,
            output_index=0,
            sequence_number=1,
            delta=text,
            logprobs=[],
        )

    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        nonlocal pulled_again
        try:
            yield delta("ok: priv")
            try:
                await advance.wait()
            except asyncio.CancelledError:
                yield delta("late")
                pulled_again = True
                return
            if stop == "queued":
                # Queue the stop ahead of the waiting reader's wakeup, not the delta.
                asyncio.get_running_loop().call_soon(result.cancel)
            yield delta("queued")
            await asyncio.Event().wait()
        finally:
            closed.set()

    def transform(chunk: str, final: bool) -> str:
        filtered.append(chunk)
        if len(filtered) == 1:
            return chunk.removesuffix("priv")
        if stop == "filter":
            result.cancel()
        return "priv" + chunk

    agent = Agent(name="test", model=ScriptedModel([ModelStep.stream(stream)]))
    close_reader = stop in {"removed", "timed-removed", "child"}
    if stop == "child":
        child = Agent(name="child", model=ScriptedModel())
        agent.tools = [
            child.as_tool(
                tool_name="child",
                tool_description="Child",
                run_config=RunConfig(plugins=[Plugin("child", "1")]),
            )
        ]
    config = RunConfig(
        plugins=[] if close_reader else [Plugin("hold", "1", create_text_filter=lambda: transform)],
        model_settings=ModelSettings(
            timeout={"timed-provider": 10, "timed-removed": 10, "deadline": 0.2}.get(stop)
        ),
    )
    result = Runner.run_streamed(agent, "hi", run_config=config)
    reader = result.stream_text()
    try:
        assert await anext(reader) == ("ok: priv" if close_reader else "ok: ")
        if close_reader:
            await asyncio.wait_for(reader.aclose(), 3)
        elif stop == "deadline":
            with pytest.raises(ModelTimeoutError):
                await asyncio.wait_for(anext(reader), 3)
        else:
            if stop in {"provider", "timed-provider"}:
                result.cancel()
                await asyncio.wait_for(closed.wait(), 3)
            else:
                advance.set()
            assert [text async for text in reader] == []
        if close_reader:
            assert not filtered
        else:
            assert filtered == (["ok: priv", "queued"] if stop == "filter" else ["ok: priv"])
        assert not pulled_again
        assert closed.is_set()
    finally:
        result.cancel()
        await reader.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["cancel", "failure", "provider"])
async def test_text_reader_stops_after_removing_plugins(stage: str) -> None:
    ready = asyncio.Event()
    pulled_again = False
    closed = asyncio.Event()

    @input_guardrail(run_in_parallel=True)
    async def fail(ctx, agent, data) -> GuardrailFunctionOutput:
        await ready.wait()
        raise RuntimeError("host input failure")

    async def host_filter(data):
        if stage != "provider":
            ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return data.model_data
        return data.model_data

    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        nonlocal pulled_again
        try:
            if stage == "provider":
                ready.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    pass
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                item_id="msg",
                output_index=0,
                content_index=0,
                sequence_number=1,
                delta="late",
                logprobs=[],
            )
            pulled_again = True
        finally:
            closed.set()

    model = ScriptedModel([ModelStep.stream(stream)])
    config = RunConfig(
        input_guardrails=[fail] if stage != "cancel" else [],
        call_model_input_filter=host_filter,
    )
    result = Runner.run_streamed(Agent(name="test", model=model), "go", run_config=config)

    async def read() -> list[str]:
        return [text async for text in result.stream_text()]

    task = asyncio.create_task(read())
    try:
        await asyncio.wait_for(ready.wait(), 3)
        if stage == "cancel":
            result.cancel()
            assert await asyncio.wait_for(task, 3) == []
        else:
            with pytest.raises(RuntimeError, match="host input failure"):
                await asyncio.wait_for(task, 3)
            assert result.failure_stage == "input_guardrail"
        assert len(model.calls) == (1 if stage == "provider" else 0)
        assert closed.is_set() == (stage == "provider")
        assert not pulled_again
    finally:
        result.cancel()


@pytest.mark.asyncio
async def test_client_disconnect_before_first_pull_cancels_producer() -> None:
    started = asyncio.Event()

    async def wait(call: ModelCall) -> None:
        started.set()
        await asyncio.Event().wait()

    model = ScriptedModel([[assistant_message("never")]])
    config = RunConfig(plugins=[Plugin("prepare", "1", before_model=wait)])
    result = Runner.run_streamed(Agent(name="test", model=model), "hi", run_config=config)
    reader = result.stream_text()
    try:
        await asyncio.wait_for(started.wait(), 3)
    finally:
        result.cancel()
        async for _ in result.stream_events():
            pass
        await reader.aclose()
    assert not model.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("installed", [False, True])
async def test_no_dequeued_text_after_failed_input_check(installed: bool) -> None:
    reject = asyncio.Event()
    filtered: list[str] = []

    @input_guardrail(run_in_parallel=True)
    async def failing_check(ctx, agent, data) -> GuardrailFunctionOutput:
        await reject.wait()
        raise RuntimeError("policy unavailable")

    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        for index, chunk in enumerate(("ready: pri", "nter")):
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                item_id="msg",
                output_index=0,
                content_index=0,
                sequence_number=index,
                delta=chunk,
                logprobs=[],
            )
        await asyncio.Event().wait()

    def transform(chunk: str, final: bool) -> str:
        filtered.append(chunk)
        return chunk[:-3] if len(filtered) == 1 else "pri" + chunk

    class DelayedReader(asyncio.Queue[Any]):
        async def get(self) -> Any:
            item = await super().get()
            if getattr(getattr(item, "data", None), "delta", None) == "nter":
                # Schedule the check between enqueue and the consumer's wakeup.
                reject.set()
                assert result._input_guardrails_task is not None
                await asyncio.gather(result._input_guardrails_task, return_exceptions=True)
            return item

    model = ScriptedModel([ModelStep.stream(stream)])
    config = RunConfig(
        plugins=[Plugin("hold", "1", create_text_filter=lambda: transform)] if installed else [],
        input_guardrails=[failing_check],
    )
    result = Runner.run_streamed(Agent(name="test", model=model), "go", run_config=config)
    result._event_queue = DelayedReader()
    seen = []
    with pytest.raises(RuntimeError, match="policy unavailable"):
        async for text in result.stream_text():
            seen.append(text)
    assert seen == (["ready: "] if installed else ["ready: pri"])
    assert filtered == (["ready: pri"] if installed else [])
    assert result.failure_stage == "input_guardrail"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ordinary", "stream", "pull", "no-plugin"])
async def test_input_check_failure_stops_dispatch_before_siblings_finish(mode: str) -> None:
    prepared = asyncio.Event()
    checking = asyncio.Event()
    draining = asyncio.Event()
    finish = asyncio.Event()
    dispatched = asyncio.Event()
    resumed = asyncio.Event()
    seen: list[str] = []

    @input_guardrail(run_in_parallel=True)
    async def fail(ctx, agent, data) -> GuardrailFunctionOutput:
        await prepared.wait()
        await checking.wait()
        raise RuntimeError("app failure")

    @input_guardrail(run_in_parallel=True)
    async def sibling(ctx, agent, data) -> GuardrailFunctionOutput:
        checking.set()
        try:
            await asyncio.Event().wait()
        finally:
            draining.set()
            await finish.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def prepare(call):
        prepared.set()
        try:
            await draining.wait()
        finally:
            resumed.set()

    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        prepared.set()
        try:
            await draining.wait()
        except asyncio.CancelledError:
            pass
        resumed.set()
        yield ResponseTextDeltaEvent(
            type="response.output_text.delta",
            item_id="msg",
            output_index=0,
            content_index=0,
            sequence_number=1,
            delta="late",
            logprobs=[],
        )
        dispatched.set()
        await asyncio.Event().wait()

    pulling = mode in {"pull", "no-plugin"}
    model = ScriptedModel([ModelStep.stream(stream)] if pulling else [[assistant_message("late")]])
    agent = Agent(name="test", model=model, input_guardrails=[fail])
    config = RunConfig(
        plugins=[]
        if mode == "no-plugin"
        else [
            Plugin(
                "guard", "1", input_guardrails=[sibling], before_model=None if pulling else prepare
            )
        ],
        input_guardrails=[sibling] if mode == "no-plugin" else [],
    )

    async def run():
        if mode == "ordinary":
            await Runner.run(agent, "go", run_config=config)
        else:
            result = Runner.run_streamed(agent, "go", run_config=config)
            try:
                async for chunk in result.stream_text():
                    seen.append(chunk)
            finally:
                assert result.failure_stage == "input_guardrail"

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(draining.wait(), 3)
        await asyncio.wait_for(resumed.wait(), 3)
        # The sibling is still cleaning up. A dispatch must not slip past the failure.
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        finish.set()
        with pytest.raises(RuntimeError, match="app failure"):
            await asyncio.wait_for(task, 3)
    assert not seen
    assert not dispatched.is_set()
    assert len(model.calls) == int(pulling)


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["trip", "error", "disconnect", "peer-last"])
async def test_text_close_joins_provider_and_any_draining_check(cause: str) -> None:
    decide = asyncio.Event()
    ready = asyncio.Event()
    draining = asyncio.Event()
    closing = asyncio.Event()
    source_done = asyncio.Event()
    release = asyncio.Event()
    closed: list[str] = []

    @input_guardrail(run_in_parallel=True)
    async def check(ctx, agent, data):
        await decide.wait()
        if cause in {"error", "peer-last"}:
            raise ValueError("app failure")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @input_guardrail(run_in_parallel=True)
    async def peer(ctx, agent, data):
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            draining.set()
            await release.wait()
            closed.append("peer")

    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        try:
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                item_id="msg",
                content_index=0,
                output_index=0,
                sequence_number=1,
                delta="hi",
                logprobs=[],
            )
            await asyncio.Event().wait()
        finally:
            closing.set()
            if cause != "peer-last":
                await release.wait()
            closed.append("provider")
            source_done.set()

    agent = Agent(name="test", model=ScriptedModel([ModelStep.stream(stream)]))
    result = Runner.run_streamed(agent, "go", run_config=RunConfig(input_guardrails=[check, peer]))
    reader = result.stream_text()
    assert await asyncio.wait_for(reader.__anext__(), 3) == "hi"
    await asyncio.wait_for(ready.wait(), 3)
    try:
        if cause != "disconnect":
            decide.set()
            await asyncio.wait_for(asyncio.gather(draining.wait(), closing.wait()), 3)
        if cause == "peer-last":
            await asyncio.wait_for(source_done.wait(), 3)
        waiter = asyncio.ensure_future(reader.aclose())
        if cause == "disconnect":
            await asyncio.wait_for(asyncio.gather(draining.wait(), closing.wait()), 3)
            waiter.cancel()
        if cause == "peer-last":
            done, _ = await asyncio.wait((waiter,), timeout=0.05)
            assert not done, "Close must join the sibling even after the provider released"
        await asyncio.sleep(0)
    finally:
        release.set()
    outcome = await asyncio.wait_for(asyncio.gather(waiter, return_exceptions=True), 3)
    assert isinstance(outcome[0], asyncio.CancelledError) == (cause == "disconnect")
    assert sorted(closed) == ["peer", "provider"]


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_kind", ["event", "veto", "eof", "error"])
async def test_late_timed_pull_closes_before_model_release(exit_kind: str) -> None:
    entered = asyncio.Event()
    resume = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    order: list[str] = []

    @input_guardrail(run_in_parallel=True)
    async def reject(ctx, agent, data):
        await entered.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @input_guardrail(run_in_parallel=True)
    async def peer(ctx, agent, data):
        try:
            await asyncio.Event().wait()
        finally:
            resume.set()

    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        try:
            entered.set()
            await resume.wait()
            if exit_kind == "veto":
                check_cancelled()  # A buffering model checks before returning its first event.
            if exit_kind == "eof":
                return
            if exit_kind == "error":
                raise RuntimeError("source stopped")
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                item_id="msg",
                content_index=0,
                output_index=0,
                sequence_number=1,
                delta="late",
                logprobs=[],
            )
        finally:
            closing.set()
            await release.wait()
            order.append("source")

    class Host(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            order.append("host")

    config = RunConfig(
        plugins=[Plugin("observer", "1")],
        input_guardrails=[reject, peer],
        model_settings=ModelSettings(timeout=10),
    )
    agent = Agent(name="test", model=Host([ModelStep.stream(stream)]))
    result = Runner.run_streamed(agent, "go", run_config=config)
    try:
        await asyncio.wait_for(closing.wait(), 3)
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(InputGuardrailTripwireTriggered):
        async for _ in result.stream_text():
            pytest.fail("A rejected pull must not deliver text")
    assert order == ["source", "host"]


@pytest.mark.asyncio
@pytest.mark.parametrize("app_first", [False, True])
async def test_app_stop_and_input_failure_share_a_provider_stop(app_first: bool) -> None:
    entered = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    failed = asyncio.Event()

    @input_guardrail(run_in_parallel=True)
    async def fail(ctx, agent, data):
        await (closing if app_first else entered).wait()
        failed.set()
        raise RuntimeError("check failed")

    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        try:
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("Expected interruption")
            yield
        finally:
            closing.set()
            await release.wait()
            closed.set()

    model = ScriptedModel([ModelStep.stream(stream), [assistant_message("recovered")]])
    agent = Agent(name="test", model=model)
    config = RunConfig(plugins=[Plugin("test", "1")], input_guardrails=[fail])
    result = Runner.run_streamed(agent, "go", run_config=config)
    try:
        await asyncio.wait_for((entered if app_first else closing).wait(), 3)
        result.cancel()
        await asyncio.wait_for(failed.wait(), 3)
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(RuntimeError, match="check failed"):
        async for _ in result.stream_events():
            pass
    assert closed.is_set()
    assert (await Runner.run(agent, "again")).final_output == "recovered"


@pytest.mark.asyncio
async def test_close_text_during_model_release_after_handoff() -> None:
    entered = asyncio.Event()
    finish = asyncio.Event()
    released = []

    class Source(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            entered.set()
            await finish.wait()
            released.append(self)

    first = Source([[function_call("transfer_to_b", {}, call_id="transfer")]])
    second = Source([[assistant_message("ok")]])
    agent = Agent(name="A", model=first, handoffs=[Agent(name="B", model=second)])
    result = Runner.run_streamed(agent, "hi")
    reader = result.stream_text()
    assert await asyncio.wait_for(reader.__anext__(), 3) == "ok"
    await asyncio.wait_for(entered.wait(), 3)
    asyncio.get_running_loop().call_soon(finish.set)
    await reader.aclose()
    assert released == [first, second]


@pytest.mark.asyncio
async def test_cancel_during_guardrail_drain_still_releases_model() -> None:
    observed = asyncio.Event()
    draining = asyncio.Event()
    finish = asyncio.Event()
    released: list[str] = []
    failure = RuntimeError("app check failed")

    class ModelWithRelease(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            released.append("model")

    class Observer(RunHooks[Any]):
        async def on_llm_end(self, *args: Any) -> None:
            observed.set()
            await asyncio.Event().wait()

    @input_guardrail(run_in_parallel=True)
    async def fail(ctx, agent, data):
        await observed.wait()
        raise failure

    @input_guardrail(run_in_parallel=True)
    async def sibling(ctx, agent, data):
        try:
            await asyncio.Event().wait()
        finally:
            draining.set()
            await finish.wait()
            released.append("sibling")

    model = ModelWithRelease(
        [[function_call("lookup", {}, call_id="read")], [assistant_message("recovered")]]
    )
    agent = Agent(name="test", model=model)
    config = RunConfig(
        plugins=[Plugin("observer", "1", create_hooks=Observer)], input_guardrails=[fail, sibling]
    )
    result = Runner.run_streamed(agent, "go", run_config=config)

    async def stop() -> None:
        await draining.wait()
        while not result.is_complete:
            await asyncio.sleep(0)
        result.cancel()
        await asyncio.sleep(0)

    try:
        await asyncio.wait_for(stop(), 3)
    finally:
        finish.set()
    with pytest.raises(RuntimeError) as caught:
        async for _ in result.stream_events():
            pass
    assert caught.value is failure
    assert released == ["sibling", "model"]
    assert (await Runner.run(agent, "again")).final_output == "recovered"


@pytest.mark.asyncio
@pytest.mark.parametrize("installed", [False, True])
async def test_raised_input_check_interrupts_provider_only_once(installed: bool) -> None:
    ready = asyncio.Event()
    closing = asyncio.Event()
    released = asyncio.Event()
    closed = asyncio.Event()

    @input_guardrail(run_in_parallel=True)
    async def fail(ctx, agent, data):
        await ready.wait()
        raise RuntimeError("app check failed")

    @input_guardrail(run_in_parallel=True)
    async def sibling(ctx, agent, data):
        try:
            await asyncio.Event().wait()
        finally:
            await closing.wait()

    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        try:
            ready.set()
            await asyncio.Event().wait()
            raise AssertionError("The check must stop the pull")
            yield
        finally:
            closing.set()
            await released.wait()
            closed.set()

    model = ScriptedModel([ModelStep.stream(stream)])
    config = RunConfig(
        plugins=[Plugin("observer", "1")] if installed else [], input_guardrails=[fail, sibling]
    )
    result = Runner.run_streamed(Agent(name="test", model=model), "go", run_config=config)

    async def read():
        async for _ in result.stream_text():
            pytest.fail("A failed check cannot deliver text")

    reader = asyncio.create_task(read())
    try:
        await asyncio.wait_for(closing.wait(), 3)
        assert result._input_guardrails_task is not None
        await asyncio.wait_for(
            asyncio.gather(result._input_guardrails_task, return_exceptions=True), 3
        )
        assert not reader.done()
    finally:
        released.set()
        with pytest.raises(RuntimeError, match="app check failed"):
            await asyncio.wait_for(reader, 3)
    assert closed.is_set()
    assert result.failure_stage == "input_guardrail"


@pytest.mark.asyncio
@pytest.mark.parametrize("close", [False, True])
async def test_timed_text_stop_revokes_queued_pull_without_plugins(close: bool) -> None:
    events = []

    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        try:
            events.append("first")
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                item_id="msg",
                output_index=0,
                content_index=0,
                sequence_number=0,
                delta="ok",
                logprobs=[],
            )
            events.append("second")
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            events.append("closed")

    agent = Agent(name="Test", model=ScriptedModel([ModelStep.stream(stream)]))
    config = RunConfig(model_settings=ModelSettings(timeout=2))
    result = Runner.run_streamed(agent, "go", run_config=config)
    reader = result.stream_text()
    assert await anext(reader) == "ok"
    events.append("stop")
    if close:
        await reader.aclose()
    else:
        result.cancel()
        assert [part async for part in reader] == []
    assert events == ["first", "stop", "closed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["trip", "raise", "cancel"])
async def test_text_stop_does_not_start_recovery_without_plugins(stop: str) -> None:
    from agents import ModelRetrySettings

    started = asyncio.Event()
    policies = []

    @input_guardrail(run_in_parallel=True)
    async def check(ctx, agent, data):
        await started.wait()
        if stop == "raise":
            raise RuntimeError("check failed")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    async def stream(_call) -> AsyncIterator[TResponseStreamEvent]:
        started.set()
        try:
            yield await asyncio.Future[TResponseStreamEvent]()
        except asyncio.CancelledError:
            raise RuntimeError("transport cleanup") from None

    async def retry(ctx):
        policies.append(ctx.error)
        return False

    config = RunConfig(
        input_guardrails=[] if stop == "cancel" else [check],
        model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=retry)),
    )
    model = ScriptedModel([ModelStep.stream(stream)])
    result = Runner.run_streamed(Agent(name="Test", model=model), "go", run_config=config)

    async def read():
        async for _ in result.stream_text():
            pytest.fail("Stopped streams must not deliver content")

    task = asyncio.create_task(read())
    await asyncio.wait_for(started.wait(), 3)
    if stop == "cancel":
        result.cancel()
    expected = {"raise": "check failed", "cancel": "transport cleanup"}
    if stop == "trip":
        with pytest.raises(InputGuardrailTripwireTriggered):
            await asyncio.wait_for(task, 3)
    else:
        with pytest.raises(RuntimeError, match=expected[stop]):
            await asyncio.wait_for(task, 3)
    assert not policies
    assert len(model.calls) == 1
