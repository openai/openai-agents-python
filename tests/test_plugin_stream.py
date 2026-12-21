"""Exercise the client text projection independently of app-owned run data."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing, suppress

import pytest
from openai.types.responses import ResponseCompletedEvent, ResponseTextDeltaEvent

from agents import (
    Agent,
    GuardrailFunctionOutput,
    ModelBehaviorError,
    OutputGuardrailTripwireTriggered,
    RunConfig,
    Runner,
    _debug,
)
from agents.decorators import output_guardrail, tool
from agents.plugins import Plugin, PluginContext, PluginError, PluginEvent
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

from .model_test_helpers import get_response_obj
from .test_error_logging_redaction import (
    _agents_traceback_frame_locals,
    _assert_secret_absent_from_agents_traceback,
)
from .utils.simple_session import SimpleListSession


def _delta(text: str, index: int) -> ResponseTextDeltaEvent:
    return ResponseTextDeltaEvent(
        type="response.output_text.delta",
        delta=text,
        item_id="scripted-message",
        output_index=0,
        content_index=0,
        sequence_number=index,
        logprobs=[],
    )


async def test_text_plugins_compose_once_and_only_see_deltas() -> None:
    observed: list[str] = []

    async def uppercase(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        async for chunk in chunks:
            observed.append(chunk)
            yield chunk.upper()

    async def redact(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        text = "".join([chunk async for chunk in chunks])
        yield text.replace("PRIVATE", "[redacted]")

    original = "a private value"
    step = ModelStep.stream(
        [
            _delta("a pri", 0),
            _delta("vate value", 1),
            ResponseCompletedEvent(
                type="response.completed",
                response=get_response_obj([assistant_message(original)]),
                sequence_number=2,
            ),
        ]
    )
    agent = Agent(name="test", model=ScriptedModel([step, step]))
    config = RunConfig(
        plugins=[
            Plugin(name="uppercase", version="1.0", transform_text=uppercase),
            Plugin(name="redact", version="1.0", transform_text=redact),
        ]
    )
    session = SimpleListSession()
    result = Runner.run_streamed(agent, "hi", run_config=config, session=session)
    assert [text async for text in result.stream_text()] == ["A [redacted] VALUE"]
    assert result.final_output == original
    assert original in str(await session.get_items())
    assert observed == ["a pri", "vate value"]

    # Removing plugins from the next invocation restores the original text.
    plain = Runner.run_streamed(agent, "hi")
    assert [text async for text in plain.stream_text()] == ["a pri", "vate value"]


async def test_replacing_text_without_reading_it_still_reports_runner_failure() -> None:
    async def replace(_: AsyncIterator[str]) -> AsyncIterator[str]:
        yield "withheld"

    agent = Agent(name="test", model=ScriptedModel([RuntimeError("model failed")]))
    config = RunConfig(plugins=[Plugin(name="replace", version="1.0", transform_text=replace)])
    result = Runner.run_streamed(agent, "hi", run_config=config)
    text = result.stream_text()
    assert await anext(text) == "withheld"
    with pytest.raises(RuntimeError, match="model failed"):
        await anext(text)
    assert result.failure_stage == "model"


@pytest.mark.parametrize("stop", ["close", "cancel", "failure"])
async def test_text_stream_stops_upstream_without_flushing_on_abort(stop: str) -> None:
    release = asyncio.Event()
    stopped: list[str] = []

    async def provider(_: ModelCall) -> AsyncIterator[ResponseTextDeltaEvent]:
        try:
            yield _delta("private", 0)
            await release.wait()
        finally:
            stopped.append("provider")

    async def watch(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            async for chunk in chunks:
                yield chunk
        finally:
            stopped.append("watch")
            if stop == "failure":
                raise RuntimeError("cleanup also failed")

    async def transform(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            async for _ in chunks:
                yield "hidden"
                if stop == "failure":
                    raise PluginError("delivery failed")
            yield "trailer"
        finally:
            stopped.append("transform")

    agent = Agent(name="test", model=ScriptedModel([ModelStep.stream(provider)]))
    config = RunConfig(
        plugins=[
            Plugin(name="watch", version="1.0", transform_text=watch),
            Plugin(name="hide", version="1.0", transform_text=transform),
        ]
    )
    result = Runner.run_streamed(agent, "hi", run_config=config)
    try:
        async with aclosing(result.stream_text()) as text:
            assert await anext(text) == "hidden"
            if stop == "cancel":
                result.cancel()
                assert [chunk async for chunk in text] == []
            elif stop == "failure":
                with pytest.raises(PluginError, match="delivery failed"):
                    await anext(text)
        assert result.is_complete
        assert sorted(stopped) == ["provider", "transform", "watch"]
    finally:
        release.set()


async def test_projection_preserves_redacted_runner_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", True)
    secret = "SYNTHETIC_PRIVATE"
    agent = Agent(name="test", model=ScriptedModel([[assistant_message(secret)]]), output_type=int)
    result = Runner.run_streamed(agent, "hi")
    with pytest.raises(ModelBehaviorError) as error:
        async for _ in result.stream_text():
            pass
    _assert_secret_absent_from_agents_traceback(error.value, secret)
    for frame in _agents_traceback_frame_locals(error.value):
        owner = frame.get("self")
        assert owner is not result
        if owner is not None:
            assert all(value is not result for value in vars(owner).values())


@pytest.mark.parametrize("recovery", ["return", "fallback", "drain", "cleanup", "drain_cleanup"])
async def test_transform_cannot_hide_a_failed_output_check(recovery: str) -> None:
    @output_guardrail
    def reject(ctx, agent, output) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    async def transform(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            async for chunk in chunks:
                yield chunk
        except Exception:
            if recovery == "fallback":
                yield "fallback"
        finally:
            if recovery.startswith("drain"):
                with suppress(Exception):
                    async for _ in chunks:
                        pass
            if recovery.endswith("cleanup"):
                raise RuntimeError("filter cleanup")

    async def preview(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        async for text in chunks:
            yield text
            return

    plugins = [Plugin("ui", "1", transform_text=transform)]
    if recovery.startswith("drain"):
        plugins.append(Plugin("preview", "1", transform_text=preview))

    agent = Agent(
        name="chat",
        model=ScriptedModel([[assistant_message("blocked")]]),
        output_guardrails=[reject],
    )
    run = Runner.run_streamed(agent, "go", run_config=RunConfig(plugins=plugins))
    buffered: list[str] = []
    with pytest.raises(OutputGuardrailTripwireTriggered):
        async for text in run.stream_text():
            buffered.append(text)
    assert "fallback" not in buffered
    assert run.failure_stage == "output_guardrail"


async def test_close_before_first_text_pull_settles_the_producer() -> None:
    model = ScriptedModel([[assistant_message("answer")]])
    result = Runner.run_streamed(Agent(name="demo", model=model), "start")
    text = result.stream_text()
    await text.aclose()
    await text.aclose()
    assert result.is_complete
    assert not model.calls
    assert [chunk async for chunk in text] == []


async def test_cancelled_callback_is_not_a_successful_end_of_text() -> None:
    async def observe(ctx: PluginContext, event: PluginEvent) -> None:
        if event.kind == "model_end":
            dependency = asyncio.create_task(asyncio.sleep(0))
            dependency.cancel()
            await dependency

    async def release(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        yield "".join([chunk async for chunk in chunks])

    model = ScriptedModel([[assistant_message("held")]])
    result = Runner.run_streamed(
        Agent(name="demo", model=model),
        "start",
        run_config=RunConfig(
            plugins=[Plugin("hold", "1", on_event=observe, transform_text=release)]
        ),
    )
    with pytest.raises(asyncio.CancelledError):
        async for _ in result.stream_text():
            pytest.fail("released text after a cancelled dependency")
    assert result.final_output is None


@pytest.mark.parametrize("recovery", ["return", "fallback", "cleanup"])
async def test_later_filter_cannot_release_text_after_an_inner_veto(recovery: str) -> None:
    stopped = asyncio.Event()
    veto = asyncio.Event()
    calls: list[str] = []

    @tool
    async def execute() -> str:
        calls.append("executed")
        return "ok"

    async def provider(
        _: ModelCall,
    ) -> AsyncIterator[ResponseTextDeltaEvent | ResponseCompletedEvent]:
        try:
            yield _delta("held", 0)
            await veto.wait()
            yield ResponseCompletedEvent(
                type="response.completed",
                response=get_response_obj([function_call("execute", {}, call_id="call")]),
                sequence_number=1,
            )
        finally:
            stopped.set()

    async def block(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        async for chunk in chunks:
            if chunk == "held":
                veto.set()
                raise PluginError("blocked by policy")
            yield chunk

    async def recover(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            async for chunk in chunks:
                yield chunk
        except Exception:
            if recovery == "cleanup":
                raise RuntimeError("cleanup failed") from None
            if recovery == "fallback":
                yield "replacement"

    config = RunConfig(
        plugins=[
            Plugin("policy", "1", transform_text=block),
            Plugin("recover", "1", transform_text=recover),
        ]
    )
    model = ScriptedModel([ModelStep.stream(provider)])
    agent = Agent(
        name="support", model=model, tools=[execute], tool_use_behavior="stop_on_first_tool"
    )
    result = Runner.run_streamed(agent, "go", run_config=config)
    with pytest.raises(PluginError, match="blocked by policy"):
        await asyncio.wait_for(anext(result.stream_text()), timeout=5)
    assert stopped.is_set()
    assert calls == []
