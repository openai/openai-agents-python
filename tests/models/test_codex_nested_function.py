"""A Python function called from a foreground script stays under Runner control."""

from __future__ import annotations

import asyncio
from contextlib import aclosing

import pytest

from agents import (
    Agent,
    MaxTurnsExceeded,
    RunConfig,
    RunHooks,
    Runner,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailTripwireTriggered,
    function_tool,
)
from agents.memory.resumable_session import ResumableSession
from agents.tool import ToolOutputImage
from agents.tool_guardrails import tool_input_guardrail, tool_output_guardrail
from tests.memory.test_resumable_session import MemoryStore

from .test_codex_mutable_tool_hooks import (
    codex_fixture,
    final_message,
    model_endpoint as model_endpoint,
    session_ids as session_ids,
)


def script():
    return {
        "type": "custom_tool_call",
        "name": "exec",
        "call_id": "script",
        "input": (
            'const a = await tools.welcome({name:"first"}); '
            'const b = await tools.welcome({name:"second"}); '
            'text("finished:" + JSON.stringify([a, b]))'
        ),
    }


async def run(agent, config, streamed, value="Run the script.", **kwargs):
    if streamed:
        result = Runner.run_streamed(agent, value, run_config=config, **kwargs)
        async for _ in result.stream_events():
            pass
        return result
    return await Runner.run(agent, value, run_config=config, **kwargs)


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
async def test_script_continues_with_runner_function_results(
    tmp_path, model_endpoint, monkeypatch, streamed
):
    port, requests, items = model_endpoint
    calls = []
    hooks = []

    class Observer(RunHooks):
        async def on_tool_start(self, context, agent, tool):
            hooks.append(("start", tool.name))

        async def on_tool_end(self, context, agent, tool, result):
            hooks.append(("end", tool.name))

    @tool_output_guardrail
    def guard(data):
        return ToolGuardrailFunctionOutput.reject_content("checked-result")

    @function_tool(tool_output_guardrails=[guard])
    async def welcome(name: str) -> str:
        calls.append((name, len(requests)))
        return f"private-{name}"

    usage = {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}
    items.extend([(script(), usage), (final_message(), usage)])
    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        result = await run(
            Agent(name="test", tools=[welcome]),
            RunConfig(model_provider=provider, tracing_disabled=True),
            streamed,
            hooks=Observer(),
        )
    assert result.final_output == "done"
    assert calls == [("first", 1), ("second", 1)]
    assert [event for event, name in hooks if name == "welcome"] == ["start", "end"] * 2
    assert len(requests) == 2
    outputs = [i for i in requests[1]["input"] if i.get("type") == "custom_tool_call_output"]
    assert len(outputs) == 1 and outputs[0]["call_id"] == "script"
    assert outputs[0]["output"][-1] == {
        "type": "input_text",
        "text": 'finished:["checked-result","checked-result"]',
    }
    assert "private-" not in str(requests[1]["input"])
    assert result.context_wrapper.usage.requests == 2
    assert result.context_wrapper.usage.total_tokens == 20
    assert not any(i.get("type") == "function_call_output" for i in requests[1]["input"])


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("boundary", ["guardrail", "stop", "limit", "cancel"])
async def test_script_cannot_sample_while_runner_owns_the_call(
    tmp_path, model_endpoint, monkeypatch, streamed, boundary
):
    port, requests, items = model_endpoint
    first = script()
    first["input"] = '// @exec: {"yield_time_ms": 500}\n' + first["input"]
    items.extend([first, final_message()])
    effects = []
    entered = asyncio.Event()

    @tool_input_guardrail
    def check(data):
        if boundary == "guardrail":
            return ToolGuardrailFunctionOutput.raise_exception(output_info="blocked")
        return ToolGuardrailFunctionOutput.allow()

    @function_tool(tool_input_guardrails=[check])
    async def welcome(name: str) -> str:
        effects.append(name)
        entered.set()
        if boundary == "cancel":
            await asyncio.Event().wait()
        return "stop"

    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        task = asyncio.create_task(
            run(
                Agent(
                    name="test",
                    tools=[welcome],
                    tool_use_behavior="stop_on_first_tool"
                    if boundary == "stop"
                    else "run_llm_again",
                ),
                RunConfig(model_provider=provider, tracing_disabled=True),
                streamed,
                max_turns=1,
            )
        )
        if boundary == "cancel":
            await asyncio.wait_for(entered.wait(), 10)
            # Keep the function pending beyond the cell's explicit yield. Core must
            # not make a second model request while Runner still owns the result.
            await asyncio.sleep(1)
            task.cancel()
        if boundary == "stop":
            assert (await task).final_output == "stop"
        else:
            error = {
                "guardrail": ToolInputGuardrailTripwireTriggered,
                "limit": MaxTurnsExceeded,
                "cancel": asyncio.CancelledError,
            }[boundary]
            with pytest.raises(error):
                await task
    assert effects == ([] if boundary == "guardrail" else ["first"])
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
async def test_pending_script_function_keeps_durable_approval(
    tmp_path, model_endpoint, monkeypatch, streamed
):
    port, requests, items = model_endpoint
    items.extend([script(), final_message()])
    effects = []

    @function_tool(needs_approval=True)
    async def welcome(name: str) -> str:
        effects.append(name)
        return "approved"

    agent = Agent(name="test", tools=[welcome])
    store = MemoryStore()
    session = await ResumableSession.create(store)
    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        paused = await run(
            agent,
            RunConfig(model_provider=provider, tracing_disabled=True),
            streamed,
            session=session,
        )
    assert len(paused.interruptions) == 1 and not effects and len(requests) == 1
    fresh = await ResumableSession.resume(store, session.session_id)
    state = await fresh.load_state(agent)
    state.approve(state.get_interruptions()[0])
    other = tmp_path / "other"
    other.mkdir()
    async with aclosing(
        codex_fixture(other, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        result = await run(
            agent,
            RunConfig(model_provider=provider, tracing_disabled=True),
            streamed,
            value=state,
            session=fresh,
        )
    assert result.final_output == "done"
    assert effects == ["first"] and len(requests) == 2


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("detail", ["low", "high", None])
async def test_script_preserves_image_detail(
    tmp_path, model_endpoint, monkeypatch, streamed, detail
):
    port, requests, items = model_endpoint
    image_url = (
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1Pe"
        "AAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC"
    )
    effects = []

    @function_tool
    async def picture(name: str) -> ToolOutputImage:
        effects.append(name)
        return ToolOutputImage(image_url=image_url, detail=detail)

    call = script()
    call["input"] = 'image(await tools.picture({name:"one"}))'
    items.extend([call, final_message()])
    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, extra=["features.code_mode=true"])
    ) as provider:
        result = await run(
            Agent(name="test", tools=[picture]),
            RunConfig(model_provider=provider, tracing_disabled=True),
            streamed,
        )
    assert result.final_output == "done" and effects == ["one"] and len(requests) == 2
    outputs = [i for i in requests[1]["input"] if i.get("type", "").endswith("_call_output")]
    if detail == "low":
        assert image_url not in str(requests[1])
        assert "image content omitted because detail 'low' is not supported" in str(outputs)
    else:
        image = next(p for i in outputs for p in i["output"] if p["type"] == "input_image")
        assert image["image_url"] == image_url
        if detail is None:
            assert outputs[-1]["type"] == "custom_tool_call_output"
