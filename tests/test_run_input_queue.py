"""Live input uses the same guardrails and history as other follow-up user messages."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import Mock

import pytest
from openai import AsyncOpenAI

from agents import (
    Agent,
    CodeInterpreterTool,
    FileSearchTool,
    GuardrailFunctionOutput,
    HostedMCPTool,
    ImageGenerationTool,
    InputGuardrailTripwireTriggered,
    MaxTurnsExceeded,
    ModelResponse,
    ModelRetrySettings,
    ModelSettings,
    OutputGuardrailTripwireTriggered,
    ProgrammaticToolCallingTool,
    RetryDecision,
    RetryPolicyContext,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    RunInputQueue,
    Runner,
    RunResult,
    RunResultStreaming,
    RunState,
    ShellTool,
    Tool,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    ToolOutputGuardrailData,
    ToolSearchTool,
    TResponseInputItem,
    Usage,
    UserError,
    WebSearchTool,
    function_tool,
    input_guardrail,
    output_guardrail,
    tool_input_guardrail,
    tool_output_guardrail,
)
from agents.models.openai_responses import OpenAIResponsesWSModel
from agents.sandbox import SandboxAgent, SandboxRunConfig
from agents.testing import ModelCall, ModelStep, ScriptedModel, scripted_sandbox_session
from tests.model_test_helpers import get_response_obj
from tests.models.test_openai_responses import DummyWSConnection
from tests.test_responses import get_function_tool_call, get_handoff_tool_call, get_text_message
from tests.utils.simple_session import SimpleListSession


def test_queue_public_api_is_opt_in() -> None:
    from agents import __all__ as public_names
    from agents.run import RunInputQueue as RunQueue

    assert "RunInputQueue" in public_names and RunQueue is RunInputQueue
    assert RunConfig().input_queue is None
    updates = RunInputQueue()
    with pytest.raises(TypeError, match="input_queue"):
        RunConfig(input_queue=object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="string"):
        updates.steer(1)  # type: ignore[arg-type]
    assert not updates.pending_input


def test_only_the_configured_run_can_receive_live_input() -> None:
    updates = RunInputQueue()

    def steer(call: ModelCall) -> ModelStep:
        updates.steer("For another run")
        return ModelStep(output=[get_text_message("Original answer")])

    model = ScriptedModel([ModelStep.respond(steer)])
    agent = Agent(name="Worker", model=model)
    result = Runner.run_sync(agent, "Check")
    assert result.final_output == "Original answer" and len(model.calls) == 1
    assert updates.pending_input == ["For another run"]


async def _run(
    agent: Agent[Any],
    updates: RunInputQueue,
    stream: bool,
    task: str | RunState[Any] = "Check",
    *,
    sandbox: SandboxRunConfig | None = None,
    **options: Any,
) -> RunResult | RunResultStreaming:
    config = RunConfig(input_queue=updates, sandbox=sandbox)
    if not stream:
        return await Runner.run(agent, task, run_config=config, **options)
    result = Runner.run_streamed(agent, task, run_config=config, **options)
    async for _ in result.stream_events():
        pass
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("late_tool", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_steering_drops_unread_output_and_retains_completed_work(
    stream: bool, late_tool: bool, stored: bool
) -> None:
    updates = RunInputQueue()
    started = asyncio.Event()
    closed = asyncio.Event()
    release = asyncio.Event()
    actions: list[str] = []
    checked: list[Any] = []
    answers: list[str] = []
    session = None if stored else SimpleListSession()

    @function_tool
    async def record(label: str) -> str:
        actions.append(label)
        return label

    @input_guardrail(run_in_parallel=False)
    async def check(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        checked.append(data)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @output_guardrail
    async def check_answer(
        context: RunContextWrapper[Any], agent: Agent[Any], output: str
    ) -> GuardrailFunctionOutput:
        answers.append(output)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def old_plan(call: ModelCall) -> ModelStep:
        started.set()
        try:
            await release.wait()
        finally:
            closed.set()
        item = (
            get_function_tool_call("record", '{"label":"old"}', "old")
            if late_tool
            else get_text_message("Old answer")
        )
        return ModelStep(output=[item])

    model = ScriptedModel(
        [
            ModelStep(
                output=[get_function_tool_call("record", '{"label":"done"}', "done")],
                response_id="resp_work",
            ),
            ModelStep.respond(old_plan),
            [get_text_message("Updated")],
        ]
    )
    agent = Agent(
        name="Worker",
        model=model,
        tools=[record],
        input_guardrails=[check],
        output_guardrails=[] if stored else [check_answer],
        model_settings=ModelSettings(timeout=5 if late_tool else None),
    )
    task = asyncio.create_task(
        _run(agent, updates, stream, session=session, max_turns=3, auto_previous_response_id=stored)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        updates.add_input("More detail")
        updates.steer("Change direction")
        updates.steer("Hold the old action")
        result = await asyncio.wait_for(task, timeout=2)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert closed.is_set()
    messages = [
        {"role": "user", "content": text}
        for text in ("More detail", "Change direction", "Hold the old action")
    ]
    assert result.final_output == "Updated" and answers == ([] if stored else ["Updated"])
    assert len(checked) == 2 and checked[1] == messages and not updates.pending_input
    assert actions == ["done"] and len(model.calls) == 3
    assert result.context_wrapper.usage.requests == 3
    assert len(result.raw_responses) == 2
    assert model.calls[-1].input[-3:] == messages
    assert model.calls[-1].input[-4]["call_id"] == "done"
    assert [call.previous_response_id for call in model.calls[1:]] == [
        "resp_work" if stored else None
    ] * 2
    if stored:
        assert len(model.calls[-1].input) == 4
    saved = result.to_input_list() if session is None else await session.get_items()
    assert [item.get("call_id") for item in saved if item.get("call_id")] == ["done", "done"]
    assert saved[-4:-1] == messages
    assert "Old answer" not in str(saved)
    await RunState.from_string(agent, result.to_state().to_string())


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_steer_wins_before_an_unread_action_and_keeps_known_usage(stream: bool) -> None:
    updates = RunInputQueue()
    actions: list[str] = []

    @function_tool
    async def record() -> str:
        actions.append("stale")
        return "Recorded"

    def change_plan(call: ModelCall) -> ModelStep:
        # No intervening await. The model and new input are ready together.
        updates.steer("Skip the action")
        return ModelStep(
            output=[get_function_tool_call("record", "{}", "old")],
            usage=Usage(requests=1, input_tokens=3, output_tokens=4, total_tokens=7),
        )

    model = ScriptedModel([ModelStep.respond(change_plan), [get_text_message("Updated")]])
    agent = Agent(name="Worker", model=model, tools=[record])
    result = await _run(agent, updates, stream)
    assert actions == [] and result.final_output == "Updated"
    assert len(result.raw_responses) == 1 and result.context_wrapper.usage.requests == 2
    # The streaming provider has only emitted its creation event at interruption.
    assert result.context_wrapper.usage.total_tokens == (0 if stream else 7)
    assert model.calls[-1].input == [
        {"role": "user", "content": "Check"},
        {"role": "user", "content": "Skip the action"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_steer_supersedes_a_scheduled_retry(stream: bool) -> None:
    updates = RunInputQueue()

    def retry(context: RetryPolicyContext) -> RetryDecision:
        asyncio.get_running_loop().call_soon(updates.steer, "Check another source")
        return RetryDecision(retry=True, delay=30)

    model = ScriptedModel(
        [ModelStep.raise_error(RuntimeError("try later")), [get_text_message("Updated")]]
    )
    agent = Agent(
        name="Worker",
        model=model,
        model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=retry)),
    )
    result = await asyncio.wait_for(_run(agent, updates, stream), timeout=2)
    assert result.final_output == "Updated" and len(model.calls) == 2
    assert model.calls[-1].input[-1] == {"role": "user", "content": "Check another source"}
    assert result.context_wrapper.usage.requests == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "unstored",
        "override",
        "hosted_search",
        "conversation",
        WebSearchTool(),
        FileSearchTool(vector_store_ids=["vs_test"]),
        ImageGenerationTool({"type": "image_generation"}),
        ToolSearchTool(),
        ShellTool(environment={"type": "container_reference", "container_id": "test"}),
        ProgrammaticToolCallingTool(),
        CodeInterpreterTool(
            tool_config={"type": "code_interpreter", "container": {"type": "auto"}}
        ),
        HostedMCPTool(
            tool_config={
                "type": "mcp",
                "server_label": "remote",
                "server_url": "https://example.invalid",
            }
        ),
    ],
    ids=lambda case: case if isinstance(case, str) else case.name,
)
async def test_steer_queues_input_when_restarting_could_repeat_remote_work(
    stream: bool, case: str | Tool
) -> None:
    updates = RunInputQueue()

    def in_progress(call: ModelCall) -> ModelStep:
        updates.steer("Review the result")
        return ModelStep(output=[get_text_message("First")], response_id="resp_first")

    model = ScriptedModel([ModelStep.respond(in_progress), [get_text_message("Reviewed")]])
    settings = ModelSettings(store=case != "unstored")
    if case == "override":
        settings.extra_args = {"extra_body": {"prompt": {"id": "saved"}}}
    elif case == "hosted_search":
        settings.extra_args = {"web_search_options": {}}
    agent = Agent(
        name="Worker",
        model=model,
        tools=[] if isinstance(case, str) else [case],
        model_settings=settings,
    )
    result = await _run(
        agent,
        updates,
        stream,
        auto_previous_response_id=case == "unstored",
        conversation_id="conv" if case == "conversation" else None,
    )
    assert result.final_output == "Reviewed" and len(result.raw_responses) == 2
    assert "First" in str(result.to_input_list())
    assert model.calls[-1].input[-1] == {"role": "user", "content": "Review the result"}
    assert not updates.pending_input


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("sandbox", [False, True])
async def test_steering_before_dispatch_uses_the_first_turn(stream: bool, sandbox: bool) -> None:
    updates = RunInputQueue()
    checked: list[str | list[TResponseInputItem]] = []
    starts: list[list[TResponseInputItem]] = []

    class Hooks(RunHooks[Any]):
        async def on_llm_start(
            self,
            context: RunContextWrapper[Any],
            agent: Agent[Any],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            starts.append(list(input_items))

    @input_guardrail(run_in_parallel=False)
    async def check(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        checked.append(data)
        if len(checked) == 1:
            updates.steer("Change direction")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = ScriptedModel([[get_text_message("Revised")]])
    agent = (
        SandboxAgent(name="Worker", model=model, input_guardrails=[check], capabilities=[])
        if sandbox
        else Agent(name="Worker", model=model, input_guardrails=[check])
    )
    runtime = SandboxRunConfig(session=scripted_sandbox_session()) if sandbox else None
    result = await _run(agent, updates, stream, max_turns=1, hooks=Hooks(), sandbox=runtime)
    update: TResponseInputItem = {"role": "user", "content": "Change direction"}
    assert len(checked) == 2 and checked[1] == [update]
    assert len(model.calls) == result.context_wrapper.usage.requests == 1
    assert model.calls[0].input == [{"role": "user", "content": "Check"}, update]
    assert starts == [model.calls[0].input]
    assert result.final_output == "Revised" and not updates.pending_input


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_steer_cannot_bypass_an_explicit_limit(stream: bool) -> None:
    updates = RunInputQueue()

    def change_plan(call: ModelCall) -> ModelStep:
        updates.steer("Skip the action")
        return ModelStep(output=[get_text_message("Old answer")])

    model = ScriptedModel([ModelStep.respond(change_plan)])
    agent = Agent(name="Worker", model=model)
    with pytest.raises(MaxTurnsExceeded):
        await _run(agent, updates, stream, max_turns=1)
    assert len(model.calls) == 1 and updates.pending_input == ["Skip the action"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_steer_after_response_acceptance_preserves_approval(stream: bool) -> None:
    updates = RunInputQueue()
    executed: list[str] = []

    @function_tool(needs_approval=True)
    async def check() -> str:
        executed.append("checked")
        return "ok"

    class Redirect(RunHooks[Any]):
        async def on_llm_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
        ) -> None:
            updates.steer("Change direction")

    model = ScriptedModel(
        [[get_function_tool_call("check", "{}", "check_id")], [get_text_message("Updated")]]
    )
    agent = Agent(name="Worker", model=model, tools=[check])
    paused = await _run(agent, updates, stream, hooks=Redirect())
    assert len(paused.interruptions) == 1 and updates.pending_input == ["Change direction"]
    state = await RunState.from_string(agent, paused.to_state().to_string())
    state.reject(state.get_interruptions()[0])
    done = await _run(agent, updates, not stream, state)
    assert done.final_output == "Updated" and not executed and not updates.pending_input
    assert model.calls[-1].input[-2]["call_id"] == "check_id"
    assert model.calls[-1].input[-1] == {"role": "user", "content": "Change direction"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_steering_does_not_cancel_a_running_tool(stream: bool) -> None:
    updates = RunInputQueue()
    started = asyncio.Event()
    finish = asyncio.Event()
    actions: list[str] = []

    @function_tool
    async def check_status() -> str:
        started.set()
        await finish.wait()
        actions.append("done")
        return "ok"

    model = ScriptedModel(
        [[get_function_tool_call("check_status", "{}", "active")], [get_text_message("Done")]]
    )
    agent = Agent(name="Worker", model=model, tools=[check_status])
    task = asyncio.create_task(_run(agent, updates, stream))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        updates.steer("Report now")
        finish.set()
        result = await asyncio.wait_for(task, timeout=2)
    finally:
        finish.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert result.final_output == "Done" and actions == ["done"]
    assert model.calls[-1].input[-2]["call_id"] == "active"
    assert model.calls[-1].input[-1] == {"role": "user", "content": "Report now"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_updates_while_answering_preserve_order_and_guardrails(
    stream: bool, stored: bool
) -> None:
    updates = RunInputQueue()
    session = None if stored else SimpleListSession()
    checked: list[Any] = []
    answers: list[str] = []

    @input_guardrail(run_in_parallel=False)
    async def check_input(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        checked.append(data)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @output_guardrail
    async def check_answer(
        context: RunContextWrapper[Any], agent: Agent[Any], output: str
    ) -> GuardrailFunctionOutput:
        answers.append(output)
        if output == "First":
            updates.add_input("Second update")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def first(call: ModelCall) -> ModelStep:
        updates.add_input("First update")
        if stored:
            # Server-owned history cannot roll back a rejected output.
            updates.add_input("Second update")
        return ModelStep(output=[get_text_message("First")], response_id="resp_1")

    model = ScriptedModel([ModelStep.respond(first), [get_text_message("Revised")]])
    agent = Agent(
        name="Worker",
        model=model,
        input_guardrails=[check_input],
        output_guardrails=[] if stored else [check_answer],
    )
    result = await _run(agent, updates, stream, session=session, auto_previous_response_id=stored)
    assert result.final_output == "Revised"
    assert answers == ([] if stored else ["First", "Revised"])
    messages = [
        {"content": "First update", "role": "user"},
        {"content": "Second update", "role": "user"},
    ]
    assert len(checked) == 2 and checked[1] == messages
    assert len(result.output_guardrail_results) == len(answers)
    assert len(model.calls) == 2 and not updates.pending_input
    if stored:
        assert model.calls[1].previous_response_id == "resp_1"
        assert model.calls[1].input == messages
    else:
        assert session is not None
        history = await session.get_items()
        assert [item.get("role") for item in history] == [
            "user",
            "assistant",
            "user",
            "user",
            "assistant",
        ]
        assert history[2:4] == model.calls[1].input[-2:] == messages


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("owner", ["local", "session", "server"])
async def test_failed_request_preserves_unaccepted_input_in_one_place(
    stream: bool, owner: str
) -> None:
    updates = RunInputQueue()
    server = owner == "server"
    session = SimpleListSession() if owner == "session" else None
    message: TResponseInputItem = {"role": "user", "content": "Follow up"}

    def answer(call: ModelCall) -> ModelStep:
        updates.add_input("Follow up")
        return ModelStep(output=[get_text_message("First")], response_id="resp_first")

    def fail(call: ModelCall) -> ModelStep:
        updates.add_input("Later")
        raise ConnectionError("disconnected")

    model = ScriptedModel([ModelStep.respond(answer), ModelStep.respond(fail)])
    agent = Agent(name="Worker", model=model)
    if stream:
        result = Runner.run_streamed(
            agent,
            "Check",
            run_config=RunConfig(input_queue=updates),
            auto_previous_response_id=server,
            session=session,
        )
        with pytest.raises(ConnectionError):
            async for _ in result.stream_events():
                pass
        state = await RunState.from_string(agent, result.to_state().to_string())
        assert state.pending_input == ([message] if server else [])
        if not server:
            assert result.to_input_list().count(message) == 1
        assert updates.pending_input == ["Later"]
    else:
        with pytest.raises(ConnectionError):
            await _run(agent, updates, False, auto_previous_response_id=server, session=session)
        assert updates.pending_input == (["Later"] if session else ["Follow up", "Later"])
    if session:
        assert (await session.get_items()).count(message) == 1
    assert len(model.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("server", [False, True])
@pytest.mark.parametrize("stream", [False, True])
async def test_hook_failure_after_acceptance_does_not_requeue_input(
    server: bool, stream: bool
) -> None:
    updates = RunInputQueue()

    class Hooks(RunHooks[Any]):
        async def on_llm_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
        ) -> None:
            if response.response_id == "resp_first":
                updates.add_input("Follow up")
            else:
                updates.add_input("Later")
                raise RuntimeError("after acceptance")

    model = ScriptedModel(
        [
            ModelStep(output=[get_text_message("First")], response_id="resp_first"),
            ModelStep(output=[get_text_message("Second")], response_id="resp_second"),
        ]
    )
    agent = Agent(name="Worker", model=model)
    if stream:
        result = Runner.run_streamed(
            agent,
            "Check",
            run_config=RunConfig(input_queue=updates),
            hooks=Hooks(),
            auto_previous_response_id=server,
        )
        with pytest.raises(RuntimeError, match="after acceptance"):
            async for _ in result.stream_events():
                pass
        if server:
            assert result.last_response_id == "resp_second"
            assert [r.response_id for r in result.raw_responses] == ["resp_first", "resp_second"]
    else:
        with pytest.raises(RuntimeError, match="after acceptance"):
            await _run(agent, updates, False, hooks=Hooks(), auto_previous_response_id=server)
    assert updates.pending_input == ["Later"]


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("server", [False, True])
async def test_failed_stream_checkpoint_keeps_completed_tool(saved: bool, server: bool) -> None:
    updates = RunInputQueue()
    actions: list[str] = []

    @tool_input_guardrail
    def check_input(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.allow(output_info="checked")

    @tool_output_guardrail
    def check_output(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.reject_content("Replaced")

    @function_tool(tool_input_guardrails=[check_input], tool_output_guardrails=[check_output])
    async def record() -> str:
        actions.append("record")
        return "Original"

    class Hooks(RunHooks[Any]):
        async def on_tool_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Tool, result: object
        ) -> None:
            if len(actions) == 2:
                raise RuntimeError("Tool-end hook failed")

    def first(call: ModelCall) -> ModelStep:
        updates.add_input("Follow up")
        return ModelStep(
            output=[get_function_tool_call("record", "{}", "call_first")], response_id="resp_first"
        )

    model = ScriptedModel(
        [
            ModelStep.respond(first),
            ModelStep(
                output=[get_function_tool_call("record", "{}", "call_once")],
                response_id="resp_tool",
            ),
            [get_text_message("Recovered")],
        ]
    )
    agent = Agent(name="Worker", model=model, tools=[record])
    result = Runner.run_streamed(
        agent,
        "Start",
        hooks=Hooks(),
        run_config=RunConfig(input_queue=updates),
        auto_previous_response_id=server,
    )
    published: list[str] = []
    with pytest.raises(UserError, match="Tool-end hook failed"):
        async for event in result.stream_events():
            if event.type == "run_item_stream_event":
                published.append(event.name)
    assert published.count("tool_output") == (1 if server else 2)
    state = result.to_state()
    if saved:
        state = await RunState.from_string(agent, state.to_string())
    finished = await Runner.run(agent, state)
    assert actions == ["record", "record"] and finished.final_output == "Recovered"
    assert (
        len(finished.tool_input_guardrail_results)
        == len(finished.tool_output_guardrail_results)
        == 2
    )
    assert len(model.calls) == 3
    outputs = [item for item in model.calls[-1].input if item.get("type") == "function_call_output"]
    assert [item for item in outputs if item["call_id"] == "call_once"] == [
        {"type": "function_call_output", "call_id": "call_once", "output": "Replaced"}
    ]
    assert [i.get("type") for i in finished.to_input_list() if i.get("call_id") == "call_once"] == [
        "function_call",
        "function_call_output",
    ]
    if server:
        assert model.calls[-1].previous_response_id == "resp_tool"
        assert model.calls[-1].input == outputs
        assert [item.type for item in result.new_items].count("tool_call_output_item") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_replaced_rejected_input_allows_new_followups(stream: bool) -> None:
    updates = RunInputQueue()

    @input_guardrail
    async def guard(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered="Blocked" in str(data))

    def first(call: ModelCall) -> ModelStep:
        updates.add_input("Follow up")
        return ModelStep(output=[get_text_message("First")])

    @function_tool(needs_approval=True)
    async def check() -> str:
        return "Checked"

    model = ScriptedModel(
        [
            [get_function_tool_call("check", "{}", "check_id")],
            ModelStep.respond(first),
            [get_text_message("Done")],
        ]
    )
    agent = Agent(name="Worker", model=model, tools=[check], input_guardrails=[guard])
    state = (await _run(agent, updates, False)).to_state()
    state.approve(state.get_interruptions()[0])
    state.add_input("Blocked")
    with pytest.raises(InputGuardrailTripwireTriggered):
        await _run(agent, updates, False, state)
    state.clear_pending_input()
    state.add_input("Replacement")
    finished = await _run(agent, updates, stream, state)
    assert finished.final_output == "Done" and not updates.pending_input
    assert model.calls[-1].input[-1] == {"role": "user", "content": "Follow up"}
    assert "Blocked" not in str(model.calls[-1].input)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("blocked", ["input", "output"])
async def test_live_updates_cannot_bypass_guardrails(stream: bool, blocked: str) -> None:
    updates = RunInputQueue()
    session = SimpleListSession()

    @input_guardrail(run_in_parallel=False)
    async def check_input(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered="update" in str(data))

    @output_guardrail
    async def check_output(
        context: RunContextWrapper[Any], agent: Agent[Any], output: str
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=blocked == "output")

    def answer(call: ModelCall) -> ModelStep:
        updates.add_input("update")
        return ModelStep(output=[get_text_message("First")])

    model = ScriptedModel([ModelStep.respond(answer)])
    agent = Agent(
        name="Worker", model=model, input_guardrails=[check_input], output_guardrails=[check_output]
    )
    error = (
        InputGuardrailTripwireTriggered if blocked == "input" else OutputGuardrailTripwireTriggered
    )
    with pytest.raises(error):
        await _run(agent, updates, stream, session=session)
    assert len(model.calls) == 1 and updates.pending_input == ["update"]
    history = await session.get_items()
    assert "update" not in str(history)
    assert ("First" in str(history)) == (blocked == "input")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_checkpoint_leaves_live_input_queued_until_explicit_resume(
    stream: bool, stored: bool
) -> None:
    updates = RunInputQueue()
    session = None if stored else SimpleListSession()

    @output_guardrail
    def check(
        context: RunContextWrapper[Any], agent: Agent[Any], output: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def pause(call: ModelCall) -> ModelStep:
        updates.add_input("Check the new total.")
        return ModelStep(
            response_id="resp_pause",
            output=[get_text_message("Working")],
            checkpoint_reason="reasoning_deadline_exceeded",
        )

    model = ScriptedModel([ModelStep.respond(pause), [get_text_message("Done")]])
    agent = Agent(
        name="Worker",
        model=model,
        output_guardrails=[] if stored else [check],
        tool_use_behavior="stop_on_first_tool",
    )
    result = await _run(agent, updates, stream, auto_previous_response_id=stored, session=session)
    assert result.checkpoint_reason == "reasoning_deadline_exceeded"
    assert result.final_output is None and len(model.calls) == 1
    assert updates.pending_input == ["Check the new total."]
    if session is not None:
        assert [item.get("role") for item in await session.get_items()] == ["user"]

    state = await RunState.from_string(agent, result.to_state().to_string())
    assert state.pending_input == []
    state.add_input("Resume")
    done = await _run(agent, updates, not stream, state, session=session)
    assert done.final_output == "Done" and len(model.calls) == 2
    assert done.checkpoint_reason is None and updates.pending_input == []
    if session is not None:
        assert [item.get("role") for item in await session.get_items()] == [
            "user",
            "assistant",
            "user",
            "user",
            "assistant",
        ]
    follow_up = model.calls[-1]
    assert isinstance(follow_up.input, list)
    assert [item.get("content") for item in follow_up.input if item.get("role") == "user"] == (
        ["Resume", "Check the new total."]
        if stored
        else ["Check", "Resume", "Check the new total."]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_unverified_streamed_followup_is_not_replayed_from_the_result(cancel: bool) -> None:
    updates = RunInputQueue()

    @output_guardrail
    async def check(
        context: RunContextWrapper[Any], agent: Agent[Any], output: str
    ) -> GuardrailFunctionOutput:
        if output == "Rejected":
            checking = result.to_state().to_string()
            assert "Follow up" in checking and "Rejected" not in checking
            if cancel:
                result.cancel()
                await asyncio.sleep(0)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=output == "Rejected")

    def first(call: ModelCall) -> ModelStep:
        updates.add_input("Follow up")
        return ModelStep(output=[get_text_message("First")])

    model = ScriptedModel(
        [ModelStep.respond(first), [get_text_message("Rejected")], [get_text_message("Done")]]
    )
    agent = Agent(name="Worker", model=model, output_guardrails=[check])
    result = Runner.run_streamed(agent, "Start", run_config=RunConfig(input_queue=updates))
    if cancel:
        async for _ in result.stream_events():
            pass
    else:
        with pytest.raises(OutputGuardrailTripwireTriggered):
            async for _ in result.stream_events():
                pass
    saved = result.to_state().to_string()
    assert "Rejected" not in saved
    restored = await RunState.from_string(agent, saved)
    restored.add_input("Retry")
    assert (await Runner.run(agent, restored)).final_output == "Done"
    history = str(model.calls[-1].input)
    assert "Rejected" not in history
    assert all(history.count(text) == 1 for text in ("First", "Follow up", "Retry"))


@pytest.mark.asyncio
async def test_cancel_after_answer_commit_keeps_the_resumed_state_terminal() -> None:
    stored = asyncio.Event()

    class Session(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            await super().add_items(items)
            if "Accepted" in str(items):
                stored.set()

    session = Session()
    model = ScriptedModel([ModelStep(checkpoint_reason="pause"), [get_text_message("Accepted")]])
    agent = Agent(name="Worker", model=model)
    state = (await Runner.run(agent, "Start", session=session)).to_state()
    state.add_input("Continue")
    result = Runner.run_streamed(
        agent, state, session=session, run_config=RunConfig(input_queue=RunInputQueue())
    )
    async for event in result.stream_events():
        if event.type == "run_item_stream_event" and event.name == "message_output_created":
            await asyncio.wait_for(stored.wait(), 2)
            result.cancel()
    assert stored.is_set()
    for snapshot in (state, result.to_state()):
        saved = snapshot.to_string()
        assert "Accepted" in saved
        restored = await RunState.from_string(agent, saved)
        with pytest.raises(UserError, match="terminal"):
            restored.add_input("Next")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("live", [False, True])
async def test_resumed_state_keeps_the_accepted_answer(stream: bool, live: bool) -> None:
    model = ScriptedModel(
        [
            ModelStep(output=[get_text_message("Working")], checkpoint_reason="pause"),
            [get_text_message("Accepted")],
        ]
    )
    agent = Agent(name="Worker", model=model)
    state = (await Runner.run(agent, "Check")).to_state()
    state.add_input("Continue")
    config = RunConfig(input_queue=RunInputQueue() if live else None)
    if stream:
        result = Runner.run_streamed(agent, state, run_config=config)
        async for _ in result.stream_events():
            pass
    else:
        await Runner.run(agent, state, run_config=config)
    saved = state.to_json()
    assert saved["current_turn"] == 2
    assert len(saved["model_responses"]) == 2
    assert "Accepted" in str(saved["last_model_response"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("admit", [False, True])
async def test_queue_does_not_save_a_rejected_answer_across_resume(
    stream: bool, admit: bool
) -> None:
    updates = RunInputQueue()
    actions: list[str] = []

    @function_tool(needs_approval=True)
    async def record() -> str:
        actions.append("record")
        return "ok"

    @output_guardrail
    async def check(
        context: RunContextWrapper[Any], agent: Agent[Any], output: str
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=output == "Rejected")

    model = ScriptedModel(
        [
            [get_function_tool_call("record", "{}", "call_1")],
            [get_text_message("Rejected")],
            [get_text_message("Done")],
        ]
    )
    agent = Agent(name="Worker", model=model, tools=[record], output_guardrails=[check])
    state = (await Runner.run(agent, "Check")).to_state()
    state.approve(state.get_interruptions()[0])
    if admit:
        updates.add_input("Approved")
    with pytest.raises(OutputGuardrailTripwireTriggered):
        await _run(agent, updates, stream, state)
    saved = state.to_string()
    assert "Rejected" not in saved
    restored = await RunState.from_string(agent, saved)
    done = await _run(agent, updates, not stream, restored)
    assert done.final_output == "Done" and actions == ["record"]
    assert "Rejected" not in str(model.calls[-1].input)
    assert str(model.calls[-1].input).count("Approved") == int(admit)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_approval_keeps_live_input_with_the_caller_until_resume(stream: bool) -> None:
    updates = RunInputQueue()
    executed: list[str] = []

    @function_tool(needs_approval=True)
    async def check() -> str:
        executed.append("checked")
        return "ok"

    @output_guardrail
    async def observe(
        context: RunContextWrapper[Any], agent: Agent[Any], output: str
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=output, tripwire_triggered=False)

    def answer(call: ModelCall) -> ModelStep:
        updates.add_input("Run the check")
        return ModelStep(output=[get_text_message("First")])

    def request_approval(call: ModelCall) -> ModelStep:
        updates.add_input("Show details")
        return ModelStep(output=[get_function_tool_call("check", "{}", "check_id")])

    model = ScriptedModel(
        [ModelStep.respond(answer), ModelStep.respond(request_approval), [get_text_message("Done")]]
    )
    agent = Agent(name="Worker", model=model, tools=[check], output_guardrails=[observe])
    paused = await _run(agent, updates, stream)
    assert len(paused.interruptions) == 1 and executed == []
    assert len(paused.output_guardrail_results) == 1
    assert updates.pending_input == ["Show details"]
    saved = paused.to_state().to_string()
    assert "Show details" not in saved
    state = await RunState.from_string(agent, saved)
    state.approve(state.get_interruptions()[0])
    state.add_input("Approved")
    done = await _run(agent, updates, not stream, state)
    assert done.final_output == "Done" and executed == ["checked"]
    assert len(done.output_guardrail_results) == 2
    assert not updates.pending_input
    assert model.calls[-1].input[-3]["type"] == "function_call_output"
    assert model.calls[-1].input[-2:] == [
        {"role": "user", "content": "Approved"},
        {"role": "user", "content": "Show details"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_steer_after_approval_preserves_tool_output_across_rejected_input(
    stream: bool, stored: bool
) -> None:
    updates = RunInputQueue()
    executed: list[str] = []
    allow = False

    @function_tool(needs_approval=True)
    async def check() -> str:
        executed.append("checked")
        return "ok"

    @input_guardrail(run_in_parallel=False)
    async def guard(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(
            output_info=None, tripwire_triggered=not allow and "Change direction" in str(data)
        )

    def redirect(call: ModelCall) -> ModelStep:
        updates.steer("Change direction")
        return ModelStep(output=[get_text_message("Superseded")])

    model = ScriptedModel(
        [
            ModelStep(
                response_id="resp_check", output=[get_function_tool_call("check", "{}", "check_id")]
            ),
            ModelStep.respond(redirect),
            [get_text_message("Updated")],
        ]
    )
    agent = Agent(
        name="Worker",
        model=model,
        tools=[check],
        input_guardrails=[guard],
    )
    paused = await _run(agent, updates, not stream, auto_previous_response_id=stored)
    state = await RunState.from_string(agent, paused.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    state.add_input("Approved")
    with pytest.raises(InputGuardrailTripwireTriggered):
        await _run(agent, updates, stream, state)
    assert updates.pending_input == ["Change direction"]
    assert len(model.calls) == 2 and executed == ["checked"]

    allow = True
    recovered = await RunState.from_string(agent, state.to_string())
    result = await _run(agent, updates, not stream, recovered)
    assert result.final_output == "Updated" and not updates.pending_input
    assert len(model.calls) == 3 and executed == ["checked"]
    assert model.calls[-1].previous_response_id == ("resp_check" if stored else None)
    assert model.calls[-1].input[-3]["type"] == "function_call_output"
    assert model.calls[-1].input[-2:] == [
        {"role": "user", "content": "Approved"},
        {"role": "user", "content": "Change direction"},
    ]
    history = result.to_input_list()
    assert [item.get("content") for item in history if item.get("role") == "user"] == [
        "Check",
        "Approved",
        "Change direction",
    ]
    assert "Superseded" not in str(history)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stop", ["limit", "tool"])
async def test_live_input_respects_terminal_policies(stream: bool, stop: str) -> None:
    updates = RunInputQueue()

    @function_tool
    async def finish() -> str:
        return "Stopped"

    def answer(call: ModelCall) -> ModelStep:
        updates.add_input("Later")
        item = (
            get_function_tool_call("finish", "{}", "finish")
            if stop == "tool"
            else get_text_message("Stopped")
        )
        return ModelStep(output=[item])

    model = ScriptedModel([ModelStep.respond(answer)])
    agent = Agent(
        name="Worker", model=model, tools=[finish], tool_use_behavior="stop_on_first_tool"
    )
    done = await _run(agent, updates, stream, max_turns=1 if stop == "limit" else 5)
    assert done.final_output == "Stopped" and len(model.calls) == 1
    assert updates.pending_input == ["Later"]


@pytest.mark.asyncio
async def test_update_follows_handoff_but_stays_out_of_nested_tools() -> None:
    updates = RunInputQueue()

    def answer(call: ModelCall) -> ModelStep:
        updates.add_input("For the owner")
        return ModelStep(output=[get_text_message("Tool result")])

    child_model = ScriptedModel([ModelStep.respond(answer)])
    child = Agent(name="Child", model=child_model)
    target_model = ScriptedModel([[get_text_message("Done")]])
    target = Agent(name="Target", model=target_model)

    def handoff(call: ModelCall) -> ModelStep:
        updates.add_input("For the recipient")
        return ModelStep(output=[get_handoff_tool_call(target)])

    model = ScriptedModel(
        [
            [get_function_tool_call("child", '{"input":"Question"}', "child")],
            ModelStep.respond(handoff),
        ]
    )
    owner = Agent(
        name="Owner",
        model=model,
        tools=[child.as_tool("child", "Ask the child")],
        handoffs=[target],
    )
    result = await _run(owner, updates, False)
    assert result.last_agent is target and not updates.pending_input
    assert len(child_model.calls) == 1
    assert model.calls[1].input[-1] == {"content": "For the owner", "role": "user"}
    assert target_model.calls[0].input[-1] == {"content": "For the recipient", "role": "user"}


@pytest.mark.asyncio
async def test_queue_has_one_active_consumer_and_releases_on_cancellation() -> None:
    updates = RunInputQueue()
    started = asyncio.Event()

    async def hold(call: ModelCall) -> ModelStep:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unexpected release")

    model = ScriptedModel(
        [ModelStep.respond(hold), [get_text_message("First")], [get_text_message("Done")]]
    )
    agent = Agent(name="Worker", model=model)
    pending = asyncio.create_task(_run(agent, updates, False))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        updates.add_input("Keep this")
        with pytest.raises(UserError, match="active run"):
            await asyncio.wait_for(_run(agent, updates, True), timeout=2)
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    assert updates.pending_input == ["Keep this"]
    result = await _run(agent, updates, True)
    assert result.final_output == "Done"
    assert model.calls[-1].input[-1] == {"content": "Keep this", "role": "user"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_changing_config_cannot_consume_another_runs_messages(stream: bool) -> None:
    original = RunInputQueue()
    other = RunInputQueue()
    config = RunConfig(input_queue=original)
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold(call: ModelCall) -> ModelStep:
        started.set()
        await release.wait()
        return ModelStep(output=[get_text_message("Before update")])

    def change(call: ModelCall) -> ModelStep:
        original.add_input("For the first run")
        other.add_input("For the other run")
        config.input_queue = other
        return ModelStep(output=[get_text_message("Before update")])

    sibling = ScriptedModel([ModelStep.respond(hold), [get_text_message("Other done")]])
    pending = asyncio.create_task(_run(Agent(name="Other", model=sibling), other, not stream))
    model = ScriptedModel([ModelStep.respond(change), [get_text_message("Done")]])
    agent = Agent(name="Worker", model=model)
    result: RunResult | RunResultStreaming
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if stream:
            result = Runner.run_streamed(agent, "Check", run_config=config)
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(agent, "Check", run_config=config)
    finally:
        release.set()
        finished = await asyncio.wait_for(pending, timeout=2)
    assert result.final_output == "Done" and finished.final_output == "Other done"
    assert model.calls[-1].input[-1] == {"role": "user", "content": "For the first run"}
    assert sibling.calls[-1].input[-1] == {"role": "user", "content": "For the other run"}
    assert not original.pending_input and not other.pending_input


@pytest.mark.asyncio
async def test_streams_capture_distinct_queues_before_the_tasks_start() -> None:
    config = RunConfig()
    streams: list[RunResultStreaming] = []
    models: list[ScriptedModel] = []
    for name in ("First", "Second"):
        config.input_queue = RunInputQueue()
        config.input_queue.add_input(f"For {name}")
        model = ScriptedModel([[get_text_message("Before update")], [get_text_message("Done")]])
        models.append(model)
        streams.append(
            Runner.run_streamed(Agent(name=name, model=model), "Start", run_config=config)
        )

    async def drain(result: RunResultStreaming) -> None:
        async for _ in result.stream_events():
            pass

    outcomes = await asyncio.gather(*(drain(result) for result in streams), return_exceptions=True)
    assert outcomes == [None, None]
    assert [result.final_output for result in streams] == ["Done", "Done"]
    assert [model.calls[-1].input[-1].get("content") for model in models] == [
        "For First",
        "For Second",
    ]


@pytest.mark.asyncio
async def test_input_sent_by_a_stream_consumer_reaches_the_next_request() -> None:
    updates = RunInputQueue()
    model = ScriptedModel([[get_text_message("First")], [get_text_message("Second")]])
    agent = Agent(name="Worker", model=model)
    result = Runner.run_streamed(agent, "Start", run_config={"input_queue": updates})
    async for event in result.stream_events():
        if event.type == "run_item_stream_event" and event.name == "message_output_created":
            if len(model.calls) == 1:
                updates.add_input("Follow up")
    assert result.final_output == "Second"
    assert model.calls[1].input[-1] == {"role": "user", "content": "Follow up"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_steer_during_input_checks_prevents_sending_a_stale_plan(stream: bool) -> None:
    updates = RunInputQueue()
    checked: list[str | list[TResponseInputItem]] = []

    @input_guardrail(run_in_parallel=False)
    async def check(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        checked.append(data)
        if len(checked) == 2:
            updates.steer("New plan")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def first(call: ModelCall) -> ModelStep:
        updates.add_input("Old plan")
        return ModelStep(output=[get_text_message("First")])

    model = ScriptedModel([ModelStep.respond(first), [get_text_message("Done")]])
    agent = Agent(name="Worker", model=model, input_guardrails=[check])
    result = await _run(agent, updates, stream, max_turns=2)
    assert result.final_output == "Done" and result.context_wrapper.usage.requests == 2
    assert len(model.calls) == 2 and len(checked) == 3
    messages = [{"role": "user", "content": text} for text in ("Old plan", "New plan")]
    assert model.calls[-1].input[-2:] == messages
    assert checked[1:] == [[messages[0]], [messages[1]]]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_arrival_during_guardrails_waits_for_its_own_check(stream: bool) -> None:
    updates = RunInputQueue()
    checked: list[str | list[TResponseInputItem]] = []

    @input_guardrail(run_in_parallel=False)
    async def check(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        checked.append(data)
        if len(checked) == 2:
            updates.add_input("Newer")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def first(call: ModelCall) -> ModelStep:
        updates.add_input("Older")
        return ModelStep(output=[get_text_message("First")])

    model = ScriptedModel(
        [ModelStep.respond(first), [get_text_message("Second")], [get_text_message("Final")]]
    )
    agent = Agent(name="Worker", model=model, input_guardrails=[check])
    result = await _run(agent, updates, stream)
    assert result.final_output == "Final" and not updates.pending_input
    assert len(model.calls) == len(checked) == 3
    for index, message in enumerate(("Older", "Newer"), start=1):
        assert (
            checked[index]
            == model.calls[index].input[-1:]
            == [{"role": "user", "content": message}]
        )


@pytest.mark.asyncio
async def test_cancel_after_streamed_answer_leaves_update_in_queue() -> None:
    updates = RunInputQueue()
    model = ScriptedModel([[get_text_message("First")]])
    result = Runner.run_streamed(
        Agent(name="Worker", model=model), "Start", run_config=RunConfig(input_queue=updates)
    )
    async for event in result.stream_events():
        if event.type == "run_item_stream_event" and event.name == "message_output_created":
            updates.add_input("Follow up")
            result.cancel(mode="after_turn")
    assert result.final_output == "First" and len(model.calls) == 1
    assert updates.pending_input == ["Follow up"]


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["guardrail", "session_write"])
async def test_cancel_during_live_input_preserves_one_message_for_resume(during: str) -> None:
    updates = RunInputQueue()
    blocked = asyncio.Event()
    resume = asyncio.Event()
    message: TResponseInputItem = {"role": "user", "content": "Later"}

    class Session(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if during == "session_write" and items == [message]:
                blocked.set()
                await resume.wait()
            await super().add_items(items)

    session = Session()

    @input_guardrail(run_in_parallel=False)
    async def check(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        if during == "guardrail" and data == [message]:
            blocked.set()
            await resume.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def first(call: ModelCall) -> ModelStep:
        updates.add_input("Later")
        return ModelStep(output=[get_text_message("First")])

    model = ScriptedModel([ModelStep.respond(first), [get_text_message("Second")]])
    agent = Agent(name="Worker", model=model, input_guardrails=[check])
    result = Runner.run_streamed(
        agent, "Start", run_config=RunConfig(input_queue=updates), session=session
    )

    async def drain() -> None:
        async for _ in result.stream_events():
            pass

    consumer = asyncio.create_task(drain())
    try:
        await asyncio.wait_for(blocked.wait(), timeout=2)
        result.cancel(mode="after_turn")
    finally:
        resume.set()
        await asyncio.wait_for(consumer, timeout=2)

    assert len(model.calls) == result.current_turn == 1
    # After a successful local write, the history owns the update. Before
    # guardrail admission it must remain only in the application queue.
    assert updates.pending_input == (["Later"] if during == "guardrail" else [])
    assert (await session.get_items()).count(message) == int(during == "session_write")
    state = await RunState.from_string(agent, result.to_state().to_string())
    finished = await _run(agent, updates, False, state, session=session)
    assert finished.final_output == "Second" and not updates.pending_input
    assert model.calls[-1].input[-1] == message and model.calls[-1].input.count(message) == 1
    assert (await session.get_items()).count(message) == 1
    assert len(model.calls) == 2


@pytest.mark.asyncio
async def test_starting_guardrail_rejection_prevents_streamed_followup() -> None:
    updates = RunInputQueue()
    answering = asyncio.Event()

    @input_guardrail
    async def check(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        await asyncio.wait_for(answering.wait(), timeout=2)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    def first(call: ModelCall) -> ModelStep:
        updates.add_input("Later")
        answering.set()
        return ModelStep(output=[get_text_message("First")])

    model = ScriptedModel([ModelStep.respond(first)])
    agent = Agent(name="Worker", model=model, input_guardrails=[check])
    with pytest.raises(InputGuardrailTripwireTriggered):
        await asyncio.wait_for(_run(agent, updates, True), timeout=3)
    assert len(model.calls) == 1 and updates.pending_input == ["Later"]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_steer_abandons_open_websocket_and_resends_only_pending_input(
    stream: bool, stored: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    updates = RunInputQueue()
    interrupted = asyncio.Event()
    actions: list[str] = []

    @function_tool
    async def record() -> str:
        actions.append("old")
        return "recorded"

    # ScriptedModel cannot exercise transport cleanup after a partial tool call.
    item = get_function_tool_call("record", "{}", "old").model_dump()

    class OpenResponse(DummyWSConnection):
        transport = Mock()

        async def recv(self) -> str:
            if self._frames:
                return await super().recv()
            updates.steer("Change direction")
            try:
                await asyncio.Future[None]()
            finally:
                interrupted.set()
            raise AssertionError("The old connection should be abandoned")

    first = OpenResponse(
        [
            json.dumps(
                {
                    "type": "response.output_item.done",
                    "item": item,
                    "output_index": 0,
                    "sequence_number": 0,
                }
            )
        ]
    )
    done = get_response_obj([get_text_message("Updated")], "resp_done").model_dump()
    done["status"] = "completed"
    second = DummyWSConnection(
        [json.dumps({"type": "response.completed", "response": done, "sequence_number": 0})]
    )
    connections = iter((first, second))

    async def connect(*args: Any, **kwargs: Any) -> DummyWSConnection:
        return next(connections)

    async with AsyncOpenAI(api_key="offline") as client:
        model = OpenAIResponsesWSModel("offline", client)
        monkeypatch.setattr(model, "_open_websocket_connection", connect)
        agent = Agent(
            name="Worker",
            model=model,
            tools=[record],
            model_settings=ModelSettings(store=stored),
        )
        original = [{"role": "user", "content": "Check"}]
        try:
            result = await asyncio.wait_for(
                _run(agent, updates, stream, auto_previous_response_id=stored),
                timeout=2,
            )
            assert interrupted.is_set() and result.final_output == "Updated" and not actions
            first.transport.abort.assert_called_once()
            assert len(result.raw_responses) == 1 and result.context_wrapper.usage.requests == 2
            assert first.sent_messages[0]["input"] == original
            expected = [*original, {"role": "user", "content": "Change direction"}]
            assert second.sent_messages[0]["input"] == expected
            assert result.to_input_list()[:-1] == expected
            assert not updates.pending_input
        finally:
            await model.close()


@pytest.mark.asyncio
async def test_steered_first_request_keeps_initial_input_across_guardrail_retry() -> None:
    updates = RunInputQueue()
    allow = False

    @input_guardrail(run_in_parallel=False)
    async def guard(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(
            output_info=None, tripwire_triggered=not allow and "Revised" in str(data)
        )

    def redirect(call: ModelCall) -> ModelStep:
        updates.steer("Revised")
        return ModelStep(output=[get_text_message("Superseded")])

    model = ScriptedModel([ModelStep.respond(redirect), [get_text_message("Done")]])
    agent = Agent(name="Worker", model=model, input_guardrails=[guard])
    result = Runner.run_streamed(
        agent,
        "Check",
        run_config=RunConfig(input_queue=updates),
        previous_response_id="resp_parent",
    )
    with pytest.raises(InputGuardrailTripwireTriggered):
        async for _ in result.stream_events():
            pass
    assert updates.pending_input == ["Revised"] and not result.raw_responses
    state = await RunState.from_string(agent, result.to_state().to_string())
    allow = True
    finished = await _run(agent, updates, False, state)
    assert finished.final_output == "Done" and not updates.pending_input
    assert model.calls[-1].previous_response_id == "resp_parent"
    assert model.calls[-1].input == [
        {"role": "user", "content": "Check"},
        {"role": "user", "content": "Revised"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("handled", [False, True], ids=["raise", "fallback"])
async def test_steering_at_turn_limit_keeps_unaccepted_input_pending(
    stream: bool, handled: bool
) -> None:
    updates = RunInputQueue()
    checked: list[str | list[TResponseInputItem]] = []

    @input_guardrail(run_in_parallel=False)
    async def check(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        checked.append(data)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def first(call: ModelCall) -> ModelStep:
        updates.add_input("A")
        return ModelStep(output=[get_text_message("First")], response_id="resp_first")

    def second(call: ModelCall) -> ModelStep:
        updates.steer("B")
        return ModelStep(output=[get_text_message("Discarded")], response_id="resp_second")

    model = ScriptedModel([ModelStep.respond(first), ModelStep.respond(second)])
    agent = Agent(name="Worker", model=model, input_guardrails=[check])
    options: dict[str, Any] = {"max_turns": 2, "auto_previous_response_id": True}
    result: RunResult | RunResultStreaming | None
    if handled:
        result = await _run(
            agent, updates, stream, error_handlers={"max_turns": lambda _: "Stopped"}, **options
        )
        assert result.final_output == "Stopped"
        accepted = result.raw_responses
    else:
        failed = (
            Runner.run_streamed(
                agent, "Check", run_config=RunConfig(input_queue=updates), **options
            )
            if stream
            else None
        )
        with pytest.raises(MaxTurnsExceeded) as exc:
            if failed is None:
                await _run(agent, updates, False, **options)
            else:
                async for _ in failed.stream_events():
                    pass
        assert exc.value.run_data is not None
        assert not any(item.type == "input_item" for item in exc.value.run_data.new_items)
        accepted = exc.value.run_data.raw_responses
        result = failed

    message: TResponseInputItem = {"role": "user", "content": "A"}
    assert len(model.calls) == 2 and model.calls[1].previous_response_id == "resp_first"
    assert model.calls[1].input == [message]
    assert [response.response_id for response in accepted] == ["resp_first"]
    if result is not None:
        state = await RunState.from_string(agent, result.to_state().to_string())
        assert state.pending_input == [message]
        assert updates.pending_input == ["B"]
        history = result.to_input_list()
        assert [item.get("content") for item in history if item.get("role") == "user"] == ["Check"]
    else:
        # A failed non-streaming run has no result through which to recover A.
        assert updates.pending_input == ["A", "B"]
    assert len(checked) == 2 and checked[1] == [message]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply", ["response", "creation_event", "completion_event", "ready_completion"]
)
async def test_steer_discards_a_reply_but_keeps_reported_usage(reply: str) -> None:
    from openai.types.responses import ResponseCompletedEvent

    updates = RunInputQueue()
    actions: list[str] = []

    @function_tool
    async def record() -> str:
        actions.append("stale")
        return "Recorded"

    async def finish(call: ModelCall) -> ModelStep:
        updates.steer("Skip the action")
        if reply != "ready_completion":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass
        output = [get_function_tool_call("record", "{}", "old")]
        usage = Usage(requests=1, input_tokens=2, output_tokens=3, total_tokens=5)
        if reply in {"completion_event", "ready_completion"}:
            event = ResponseCompletedEvent(
                type="response.completed",
                response=get_response_obj(output, usage=usage),
                sequence_number=0,
            )
            return ModelStep.stream([event])
        return ModelStep(output=output, usage=usage)

    model = ScriptedModel(
        [
            ModelStep.respond(finish),
            ModelStep(
                output=[get_text_message("Updated")],
                usage=Usage(requests=1, input_tokens=3, output_tokens=4, total_tokens=7),
            ),
            [get_text_message("Next run")],
        ]
    )
    agent = Agent(name="Worker", model=model, tools=[record])
    result = await asyncio.wait_for(_run(agent, updates, reply != "response"), timeout=2)
    assert result.final_output == "Updated" and not actions
    assert len(result.raw_responses) == 1 and not updates.pending_input
    assert model.calls[-1].input[-1] == {"role": "user", "content": "Skip the action"}
    usage = result.context_wrapper.usage
    # The creation event carries no usage. Do not read further to obtain it.
    expected = [7] if reply == "creation_event" else [5, 7]
    assert usage.requests == 2 and usage.total_tokens == sum(expected)
    assert [entry.total_tokens for entry in usage.request_usage_entries] == expected
    assert (await _run(agent, updates, False)).final_output == "Next run"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("blocked", [False, True], ids=["terminal-error", "cleanup-timeout"])
async def test_steer_drains_provider_until_the_attempt_deadline(
    stream: bool, blocked: bool
) -> None:
    from agents.models._response_terminal import response_terminal_failure_error

    updates = RunInputQueue()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    events: list[str] = []

    async def wait_for_cancel(call: ModelCall) -> ModelStep:
        updates.steer("Change direction")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            try:
                await release.wait()
                # The adapter can report usage through an error rather than an event.
                usage = Usage(requests=1, input_tokens=2, output_tokens=3, total_tokens=5)
                raise response_terminal_failure_error(
                    "response.incomplete", get_response_obj([], usage=usage)
                )
            finally:
                events.append("closed")
        raise AssertionError("The original request should have been cancelled")

    def replacement(call: ModelCall) -> ModelStep:
        events.append("replacement")
        return ModelStep(
            output=[get_text_message("Updated")],
            usage=Usage(requests=1, input_tokens=3, output_tokens=4, total_tokens=7),
        )

    model = ScriptedModel([ModelStep.respond(wait_for_cancel), ModelStep.respond(replacement)])
    agent = Agent(name="Worker", model=model, model_settings=ModelSettings(timeout=0.1))
    task = asyncio.create_task(_run(agent, updates, stream))
    try:
        await asyncio.wait_for(cleaning.wait(), timeout=2)
        if not blocked:
            release.set()
        done, _ = await asyncio.wait({task}, timeout=0.5)
        assert task in done, "Steering waited past the attempt deadline."
        result = await task
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)

    assert events == ["closed", "replacement"]
    assert result.final_output == "Updated" and len(result.raw_responses) == 1
    assert model.calls[-1].input[-1] == {"role": "user", "content": "Change direction"}
    assert not updates.pending_input
    usage = result.context_wrapper.usage
    expected = [7] if blocked else [5, 7]
    assert usage.requests == 2 and usage.total_tokens == sum(expected)
    assert [entry.total_tokens for entry in usage.request_usage_entries] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_cancel_during_sqlite_append_does_not_replay_live_input(stream: bool) -> None:
    from agents import SQLiteSession

    message: TResponseInputItem = {"role": "user", "content": "Later"}
    running: RunResultStreaming | asyncio.Task[RunResult]

    class Session(SQLiteSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if items == [message]:
                # Cancel at SQLite's first await. Its worker still commits the append.
                asyncio.get_running_loop().call_soon(running.cancel)
            await super().add_items(items)

    updates = RunInputQueue()
    updates.add_input("Later")
    config = RunConfig(input_queue=updates)
    model = ScriptedModel([[get_text_message("First")], [get_text_message("Second")]])
    agent = Agent(name="Worker", model=model)
    session = Session("cancel-followup")
    try:
        retry: str | RunState[Any] = "Resume"
        if stream:
            running = Runner.run_streamed(agent, "Start", session=session, run_config=config)
            async for _ in running.stream_events():
                pass
            retry = await RunState.from_string(agent, running.to_state().to_string())
            assert not retry.pending_input
            assert running.to_input_list().count(message) == 1
        else:
            running = asyncio.create_task(
                Runner.run(agent, "Start", session=session, run_config=config)
            )
            with pytest.raises(asyncio.CancelledError):
                await running

        assert len(model.calls) == 1
        assert (await session.get_items()).count(message) == 1
        assert not updates.pending_input
        finished = await _run(agent, updates, False, retry, session=session)
        assert finished.final_output == "Second" and len(model.calls) == 2
        assert model.calls[-1].input.count(message) == 1
        assert (await session.get_items()).count(message) == 1
    finally:
        session.close()
