from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import httpx2
import pytest
from openai import AsyncOpenAI, BadRequestError
from openai.types.responses import ResponseFunctionToolCall, ResponseReasoningItem
from openai.types.responses.response_computer_tool_call import (
    ActionScreenshot,
    ResponseComputerToolCall,
)

from agents import (
    Agent,
    ComputerTool,
    HandoffInputData,
    InputItem,
    RunConfig,
    Runner,
    ToolsToFinalOutputResult,
    function_tool,
    handoff,
    tool_namespace,
)
from agents.exceptions import InputGuardrailTripwireTriggered, ModelBehaviorError, UserError
from agents.guardrail import GuardrailFunctionOutput, InputGuardrail
from agents.items import ModelResponse, TResponseInputItem
from agents.lifecycle import AgentHooks, RunHooks
from agents.models.openai_responses import OpenAIResponsesModel
from agents.result import RunResultBase
from agents.run import CallModelData, ModelInputData
from agents.run_context import RunContextWrapper
from agents.run_internal.oai_conversation import OpenAIServerConversationTracker
from agents.run_internal.run_steps import NextStepInterruption, NextStepRunAgain
from agents.run_state import CURRENT_SCHEMA_VERSION, RunState
from agents.testing import ModelCall, ModelStep, ScriptedModel
from agents.tool import Tool
from agents.usage import Usage

from .model_test_helpers import get_exact_output_stream_step, get_response_obj
from .test_computer_tool_lifecycle import FakeComputer
from .test_responses import get_function_tool_call, get_handoff_tool_call, get_text_message
from .utils.simple_session import SimpleListSession


def _item_type(item: TResponseInputItem) -> str | None:
    if not isinstance(item, dict):
        return getattr(item, "type", None)
    return cast(str | None, item.get("type") or item.get("role"))


def _message_text(item: TResponseInputItem) -> str | None:
    if not isinstance(item, dict) or item.get("role") != "user":
        return None
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") in {"input_text", "output_text"}
        )
    return None


async def _make_after_turn_state(
    *,
    session: SimpleListSession | None = None,
    auto_previous_response_id: bool = False,
) -> tuple[ScriptedModel, Agent[Any], RunState[Any], list[str]]:
    calls: list[str] = []

    @function_tool(name_override="record_destination")
    def record_destination(destination: str) -> str:
        calls.append(destination)
        return f"recorded:{destination}"

    model = ScriptedModel()
    model.enqueue(
        [
            get_function_tool_call(
                "record_destination",
                json.dumps({"destination": "Paris"}),
                call_id="call-destination",
            )
        ]
    )
    agent = Agent(name="assistant", model=model, tools=[record_destination])
    streamed = Runner.run_streamed(
        agent,
        "Initial request",
        session=session,
        auto_previous_response_id=auto_previous_response_id,
    )
    async for event in streamed.stream_events():
        if event.type == "run_item_stream_event" and event.name == "tool_output":
            streamed.cancel(mode="after_turn")

    state = streamed.to_state()
    assert isinstance(state._current_step, NextStepRunAgain)
    assert calls == ["Paris"]
    return model, agent, state, calls


@pytest.mark.asyncio
async def test_pending_input_preserves_order_and_serialization_round_trips() -> None:
    agent = Agent(name="assistant")
    state: RunState[Any] = RunState(
        context=RunContextWrapper(context={}),
        original_input="Initial request",
        starting_agent=agent,
    )
    state._current_step = NextStepRunAgain()
    starting_turn = state._current_turn

    state.add_input("First late message")
    state.add_input([{"role": "user", "content": "Second late message"}])
    assert state._current_turn == starting_turn

    assert [_message_text(item) for item in state.pending_input] == [
        "First late message",
        "Second late message",
    ]
    detached_view = state.pending_input
    cast(dict[str, Any], detached_view[0])["content"] = "mutated"
    assert _message_text(state.pending_input[0]) == "First late message"

    serialized = state.to_json()
    assert serialized["$schemaVersion"] == CURRENT_SCHEMA_VERSION
    restored = await RunState.from_json(agent, serialized)
    restored_from_string = await RunState.from_string(agent, state.to_string())

    for candidate in (restored, restored_from_string):
        assert isinstance(candidate._current_step, NextStepRunAgain)
        assert [_message_text(item) for item in candidate.pending_input] == [
            "First late message",
            "Second late message",
        ]

    legacy = state.to_json()
    legacy["$schemaVersion"] = "1.14"
    legacy.pop("pending_input")
    legacy["current_step"] = None
    restored_legacy = await RunState.from_json(agent, legacy)
    assert restored_legacy.pending_input == []


@pytest.mark.asyncio
async def test_after_turn_resume_admits_input_after_tool_output_exactly_once() -> None:
    session = SimpleListSession()
    model, agent, state, calls = await _make_after_turn_state(session=session)
    state.add_input("Change the destination to Tokyo")
    model.enqueue([get_text_message("Updated")])

    result = await Runner.run(agent, state, session=session)

    assert result.final_output == "Updated"
    assert calls == ["Paris"]
    model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_item_type(item) for item in model_input] == [
        "user",
        "function_call",
        "function_call_output",
        "user",
    ]
    assert [_message_text(item) for item in model_input].count(
        "Change the destination to Tokyo"
    ) == 1
    assert state.pending_input == []

    session_items = await session.get_items()
    assert [_message_text(item) for item in session_items].count(
        "Change the destination to Tokyo"
    ) == 1
    replay_items = result.to_input_list()
    assert [_message_text(item) for item in replay_items].count(
        "Change the destination to Tokyo"
    ) == 1
    for terminal_state in (state, result.to_state()):
        with pytest.raises(UserError, match="terminal RunState"):
            terminal_state.add_input("Too late")


@pytest.mark.asyncio
async def test_streamed_resume_matches_pending_input_ordering() -> None:
    model, agent, state, calls = await _make_after_turn_state()
    state.add_input("Change the destination to Tokyo")
    model.enqueue([get_text_message("Updated")])

    result = Runner.run_streamed(agent, state)
    async for _ in result.stream_events():
        pass

    assert result.final_output == "Updated"
    assert calls == ["Paris"]
    model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_item_type(item) for item in model_input] == [
        "user",
        "function_call",
        "function_call_output",
        "user",
    ]
    assert [_message_text(item) for item in model_input].count(
        "Change the destination to Tokyo"
    ) == 1
    assert state.pending_input == []
    for terminal_state in (state, result.to_state()):
        with pytest.raises(UserError, match="terminal RunState"):
            terminal_state.add_input("Too late")


@pytest.mark.asyncio
async def test_server_managed_resume_sends_pending_input_as_unsent_delta_once() -> None:
    model, agent, state, calls = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Change the destination to Tokyo")
    model.enqueue([get_text_message("Updated")])

    result = await Runner.run(agent, state)

    assert result.final_output == "Updated"
    assert calls == ["Paris"]
    assert model.calls[-1].previous_response_id == "resp-789"
    model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_item_type(item) for item in model_input] == ["function_call_output", "user"]
    assert [_message_text(item) for item in model_input].count(
        "Change the destination to Tokyo"
    ) == 1
    assert state.pending_input == []


def test_server_tracker_distinguishes_identical_input_occurrences_after_restore() -> None:
    agent = Agent(name="assistant")
    admitted_first = InputItem(
        agent=agent,
        raw_item={"role": "user", "content": "Repeat"},
    )
    admitted_second = InputItem(
        agent=agent,
        raw_item={"role": "user", "content": "Repeat"},
    )
    tracker = OpenAIServerConversationTracker(previous_response_id="resp-latest")
    tracker.hydrate_from_state(
        original_input="Initial request",
        generated_items=[admitted_first],
        model_responses=[ModelResponse(output=[], usage=Usage(), response_id="resp-latest")],
    )

    assert tracker.prepare_input("Initial request", [admitted_first, admitted_second]) == [
        admitted_second.raw_item
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed_second_resume", [False, True])
async def test_server_managed_resume_sends_identical_late_input_in_later_occurrence(
    streamed_second_resume: bool,
) -> None:
    model, agent, state, calls = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Repeat")
    model.enqueue(
        [
            get_function_tool_call(
                "record_destination",
                json.dumps({"destination": "Rome"}),
                call_id="call-second-destination",
            )
        ]
    )

    first_resume = Runner.run_streamed(agent, state)
    async for event in first_resume.stream_events():
        if event.type == "run_item_stream_event" and event.name == "tool_output":
            first_resume.cancel(mode="after_turn")

    state = await RunState.from_json(agent, first_resume.to_state().to_json())
    admitted_before = next(item for item in state._generated_items if isinstance(item, InputItem))
    state.add_input("Repeat")
    model.enqueue([get_text_message("Done")])

    if streamed_second_resume:
        streamed_result = Runner.run_streamed(agent, state)
        async for _event in streamed_result.stream_events():
            pass
        final_output = streamed_result.final_output
    else:
        run_result = await Runner.run(agent, state)
        final_output = run_result.final_output

    assert final_output == "Done"
    assert calls == ["Paris", "Rome"]
    model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_message_text(item) for item in model_input].count("Repeat") == 1
    admitted_after = [item for item in state._generated_items if isinstance(item, InputItem)]
    assert [item.input_id for item in admitted_after].count(admitted_before.input_id) == 1
    assert len({item.input_id for item in admitted_after}) == 2


@pytest.mark.asyncio
async def test_unresolved_approval_keeps_pending_input_until_tool_finishes() -> None:
    calls: list[str] = []

    @function_tool(needs_approval=True)
    def protected_tool(value: str) -> str:
        calls.append(value)
        return f"approved:{value}"

    model = ScriptedModel()
    model.enqueue(
        [get_function_tool_call("protected_tool", '{"value":"one"}', call_id="call-protected")]
    )
    agent = Agent(name="assistant", model=model, tools=[protected_tool])
    interrupted = await Runner.run(agent, "Initial request")
    state = interrupted.to_state()
    state.add_input("Late input")

    still_interrupted = await Runner.run(agent, state)
    assert still_interrupted.interruptions
    assert calls == []
    assert _message_text(state.pending_input[0]) == "Late input"

    state.approve(state.get_interruptions()[0])
    model.enqueue([get_text_message("Done")])
    resumed = await Runner.run(agent, state)

    assert resumed.final_output == "Done"
    assert calls == ["one"]
    model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_item_type(item) for item in model_input][-2:] == ["function_call_output", "user"]
    assert _message_text(model_input[-1]) == "Late input"


@pytest.mark.asyncio
async def test_streamed_after_turn_cancel_keeps_pending_input_for_next_resume() -> None:
    calls: list[str] = []

    @function_tool(needs_approval=True)
    def protected_tool(value: str) -> str:
        calls.append(value)
        return f"approved:{value}"

    model = ScriptedModel()
    model.enqueue(
        [get_function_tool_call("protected_tool", '{"value":"one"}', call_id="call-protected")]
    )
    agent = Agent(name="assistant", model=model, tools=[protected_tool])
    interrupted = await Runner.run(agent, "Initial request")
    state = interrupted.to_state()
    state.add_input("Late input")
    state.approve(state.get_interruptions()[0])

    resumed = Runner.run_streamed(agent, state)
    async for event in resumed.stream_events():
        if event.type == "run_item_stream_event" and event.name == "tool_output":
            resumed.cancel(mode="after_turn")

    assert calls == ["one"]
    assert _message_text(state.pending_input[0]) == "Late input"

    model.enqueue([get_text_message("Done")])
    result = await Runner.run(agent, state)
    assert result.final_output == "Done"
    model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_message_text(item) for item in model_input].count("Late input") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "tool_use_behavior",
    [
        "stop_on_first_tool",
        {"stop_at_tool_names": ["protected_tool"]},
        lambda _context, _results: None,
    ],
)
async def test_interruption_without_guaranteed_next_model_rejects_input(
    streamed: bool,
    tool_use_behavior: Any,
) -> None:
    @function_tool(needs_approval=True)
    def protected_tool(value: str) -> str:
        return value

    model = ScriptedModel(
        steps=[
            [
                get_function_tool_call(
                    "protected_tool",
                    '{"value":"one"}',
                    call_id="call-protected-terminal",
                )
            ]
        ]
    )
    agent = Agent(
        name="assistant",
        model=model,
        tools=[protected_tool],
        tool_use_behavior=cast(Any, tool_use_behavior),
    )
    if streamed:
        interrupted_stream = Runner.run_streamed(agent, "Initial request")
        async for _event in interrupted_stream.stream_events():
            pass
        state = interrupted_stream.to_state()
    else:
        interrupted = await Runner.run(agent, "Initial request")
        state = interrupted.to_state()

    before = state.to_json()
    with pytest.raises(UserError, match="tool result may end the run"):
        state.add_input("Late input")
    assert state.to_json() == before


def _source_with_approval_and_handoff(
    delegate: Agent[Any], calls: list[str], *, extra_handoff: bool = False, fail_tool: bool = False
) -> Agent[Any]:
    @function_tool(needs_approval=True, failure_error_function=None)
    def guarded() -> str:
        calls.append("guarded")
        if fail_tool:
            raise RuntimeError("Tool failed")
        return "Tool result"

    delegates = [delegate]
    if extra_handoff:
        delegates.append(Agent(name="other", model=ScriptedModel()))
    return Agent(
        name="source",
        model=ScriptedModel(
            [
                [
                    get_function_tool_call("guarded", "{}", "guarded-call"),
                    *(get_handoff_tool_call(agent) for agent in delegates),
                ]
            ]
        ),
        tools=[guarded],
        handoffs=list(delegates),
        tool_use_behavior="stop_on_first_tool",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_pending_handoff_takes_precedence_over_stop_on_first_tool(streamed: bool) -> None:
    calls: list[str] = []
    delegate_model = ScriptedModel([[get_text_message("Delegate done")]])
    delegate = Agent(name="delegate", model=delegate_model)
    source = _source_with_approval_and_handoff(delegate, calls)
    paused = await Runner.run(source, "Initial request")
    state = paused.to_state()
    state.add_input("Use the updated quote")
    state = await RunState.from_string(source, state.to_string())
    assert calls == []
    state.approve(state.get_interruptions()[0])

    if streamed:
        resumed = Runner.run_streamed(source, state)
        async for _event in resumed.stream_events():
            pass
    else:
        resumed = await Runner.run(source, state)

    assert calls == ["guarded"]
    assert resumed.final_output == "Delegate done"
    assert state.pending_input == []
    assert len(delegate_model.calls) == 1
    model_input = cast(list[TResponseInputItem], delegate_model.calls[0].input)
    assert [_message_text(item) for item in model_input].count("Use the updated quote") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["tool", "handoff"])
async def test_failed_dispatch_before_handoff_rejects_late_input(failure: str) -> None:
    calls: list[str] = []

    def fail_handoff(ctx: RunContextWrapper[Any]) -> None:
        calls.append("handoff")
        raise RuntimeError("Handoff failed")

    delegate = Agent(name="delegate", model=ScriptedModel())
    source = _source_with_approval_and_handoff(delegate, calls, fail_tool=failure == "tool")
    source.handoffs = [handoff(delegate, on_handoff=fail_handoff)]
    state = (await Runner.run(source, "Initial request")).to_state()
    state.add_input("Before approval")
    state.approve(state.get_interruptions()[0])
    error = UserError if failure == "tool" else RuntimeError
    with pytest.raises(error, match=f"{failure.title()} failed"):
        await Runner.run(source, state)

    assert calls == (["guarded"] if failure == "tool" else ["guarded", "handoff"])
    before = state.to_json()
    with pytest.raises(UserError, match="tool result may end the run"):
        state.add_input("Too late")
    assert state.to_json() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
async def test_pending_handoff_checks_the_child_agent_continuation(outcome: str) -> None:
    calls: list[str] = []

    def transfer(ctx: RunContextWrapper[Any]) -> None:
        calls.append("transfer")
        if outcome == "failed":
            raise RuntimeError("Child handoff failed")

    started = asyncio.Event()

    async def wait_for_cancellation(call: ModelCall) -> ModelStep:
        started.set()
        await asyncio.Event().wait()
        return ModelStep()

    worker_model = ScriptedModel(
        [
            *([ModelStep.respond(wait_for_cancellation)] if outcome == "cancelled" else []),
            [get_text_message("Child done")],
        ]
    )
    worker = Agent(name="worker", model=worker_model)
    child = _source_with_approval_and_handoff(worker, calls)
    child.handoffs = [handoff(worker, on_handoff=transfer)]
    delegate_model = ScriptedModel([[get_text_message("Delegate done")]])
    delegate = Agent(name="delegate", model=delegate_model)
    source = Agent(
        name="parent",
        model=ScriptedModel(
            [
                [
                    get_function_tool_call("child", '{"input":"go"}', "outer"),
                    get_handoff_tool_call(delegate),
                ]
            ]
        ),
        tools=[child.as_tool("child", "Run the child")],
        handoffs=[delegate],
        tool_use_behavior="stop_on_first_tool",
    )
    state = (await Runner.run(source, "Initial request")).to_state()
    state.add_input("Before approval")
    state.approve(state.get_interruptions()[0])
    if outcome == "cancelled":
        task = asyncio.create_task(Runner.run(source, state))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        state.add_input("After cancellation")
    result = await Runner.run(source, state)

    assert calls == ["guarded", "transfer"]
    if outcome == "failed":
        assert result.interruptions
        state = await RunState.from_string(source, result.to_state().to_string())
        before = state.to_json()
        with pytest.raises(UserError, match="tool result may end the run"):
            state.add_input("Too late")
        assert state.to_json() == before
    else:
        assert result.final_output == "Delegate done"
        assert state.pending_input == []
        assert len(delegate_model.calls) == 1
        model_input = cast(list[TResponseInputItem], delegate_model.calls[0].input)
        messages = [_message_text(item) for item in model_input]
        assert messages.count("Before approval") == 1
        assert messages.count("After cancellation") == (1 if outcome == "cancelled" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("guarded_destination", "extra_handoff"), [(True, False), (False, False), (False, True)]
)
async def test_failed_handoff_filter_does_not_leave_a_pending_transfer(
    guarded_destination: bool,
    extra_handoff: bool,
) -> None:
    def fail_filter(data: HandoffInputData) -> HandoffInputData:
        raise RuntimeError("Filter failed")

    delegate = Agent(
        name="delegate",
        model=ScriptedModel(),
        tool_use_behavior="stop_on_first_tool",
        input_guardrails=[
            InputGuardrail(
                lambda *_: GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)
            )
        ],
    )
    calls: list[str] = []
    source = _source_with_approval_and_handoff(delegate, calls, extra_handoff=extra_handoff)
    config = RunConfig(
        handoff_input_filter=fail_filter, run_handoff_input_guardrails=guarded_destination
    )
    state = (await Runner.run(source, "Initial request", run_config=config)).to_state()
    state.approve(state.get_interruptions()[0])
    with pytest.raises(RuntimeError, match="Filter failed"):
        await Runner.run(source, state, run_config=config)

    assert calls == ["guarded"]
    before = state.to_json()
    with pytest.raises(UserError, match="tool result may end the run"):
        state.add_input("Too late")
    assert state.to_json() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "behavior,streamed",
    [
        ("stop_on_first_tool", False),
        ({"stop_at_tool_names": ["protected_tool"]}, True),
        (
            lambda _context, _results: ToolsToFinalOutputResult(
                is_final_output=True, final_output="Stopped"
            ),
            False,
        ),
    ],
)
async def test_pending_handoff_takes_precedence_over_interrupted_stop_tool(
    behavior: Any, streamed: bool
) -> None:
    @function_tool(needs_approval=True)
    def protected_tool() -> str:
        return "Approved"

    delegate_model = ScriptedModel([[get_text_message("Delegate done")]])
    delegate = Agent(name="delegate", model=delegate_model)
    model = ScriptedModel(
        [
            [
                get_function_tool_call("protected_tool", "{}", "protected-call"),
                get_handoff_tool_call(delegate),
            ]
        ]
    )
    agent = Agent(
        name="assistant",
        model=model,
        tools=[protected_tool],
        handoffs=[delegate],
        tool_use_behavior=behavior,
    )
    state = (await Runner.run(agent, "Initial request")).to_state()
    state.add_input("Late input")
    if streamed:
        state = await RunState.from_string(agent, state.to_string())
    state.approve(state.get_interruptions()[0])

    resumed: RunResultBase
    if streamed:
        resumed = Runner.run_streamed(agent, state)
        async for _event in resumed.stream_events():
            pass
    else:
        resumed = await Runner.run(agent, state)

    assert resumed.final_output == "Delegate done"
    assert resumed.last_agent is delegate
    assert len(model.calls) == len(delegate_model.calls) == 1
    model_input = cast(list[TResponseInputItem], delegate_model.calls[0].input)
    assert [_message_text(item) for item in model_input].count("Late input") == 1
    assert state.pending_input == []


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_disabled_handoff_preserves_staged_input_before_stop_tool_runs(legacy: bool) -> None:
    enabled = True
    calls: list[str] = []

    @function_tool(needs_approval=True)
    def finish() -> str:
        calls.append("finish")
        return "Finished"

    delegate_model = ScriptedModel([[get_text_message("Updated")]])
    delegate = Agent(name="delegate", model=delegate_model)
    agent = Agent(
        name="assistant",
        model=ScriptedModel(
            [
                [
                    get_function_tool_call("finish", "{}", "finish-call"),
                    get_handoff_tool_call(delegate),
                ]
            ]
        ),
        tools=[finish],
        handoffs=[handoff(delegate, is_enabled=lambda _ctx, _agent: enabled)],
        tool_use_behavior="stop_on_first_tool",
    )
    config = RunConfig(tool_not_found_behavior="return_error_to_model")
    state = (await Runner.run(agent, "Initial request", run_config=config)).to_state()
    if legacy:
        # Schema 1.14 saved queued handoffs without invocation bindings.
        snapshot = state.to_json()
        snapshot["$schemaVersion"] = "1.14"
        snapshot["context"].pop("tool_invocations")
        snapshot.pop("pending_input")
        state = await RunState.from_json(agent, snapshot)
    state.add_input("Late input")
    state.approve(state.get_interruptions()[0])
    enabled = False
    with pytest.raises(UserError if legacy else ModelBehaviorError):
        await Runner.run(agent, state, run_config=config)

    assert calls == []
    assert [_message_text(item) for item in state.pending_input] == ["Late input"]
    enabled = True
    resumed = await Runner.run(agent, state, run_config=config)
    assert resumed.final_output == "Updated"
    assert calls == ["finish"]
    model_input = cast(list[TResponseInputItem], delegate_model.calls[0].input)
    assert [_message_text(item) for item in model_input].count("Late input") == 1
    assert state.pending_input == []


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("serialized", [False, True])
@pytest.mark.parametrize(
    "stop_name,has_handoff",
    [("finish", False), ("workflow.finish", False), ("unrelated", False), ("finish", True)],
)
async def test_completed_stop_sibling_controls_pending_input(
    streamed: bool, serialized: bool, stop_name: str, has_handoff: bool
) -> None:
    calls: list[str] = []

    @function_tool
    def finish() -> str:
        calls.append("finish")
        return "Finished"

    @function_tool(needs_approval=True)
    def protected_tool() -> str:
        calls.append("protected")
        return "Approved"

    model = ScriptedModel()
    delegate = Agent(name="delegate", model=model)
    model.extend(
        [
            [
                get_function_tool_call("finish", "{}", "finish-call", namespace="workflow"),
                get_function_tool_call("protected_tool", "{}", "protected-call"),
                *([get_handoff_tool_call(delegate)] if has_handoff else []),
            ],
            [get_text_message("Continued")],
        ]
    )
    agent = Agent(
        name="assistant",
        model=model,
        tools=[
            *tool_namespace(name="workflow", description="Workflow tools", tools=[finish]),
            protected_tool,
        ],
        tool_use_behavior={"stop_at_tool_names": [stop_name]},
        handoffs=[delegate] if has_handoff else [],
    )

    async def run(input: str | RunState[Any]) -> Any:
        if streamed:
            result = Runner.run_streamed(agent, input)
            async for _event in result.stream_events():
                pass
            return result
        return await Runner.run(agent, input)

    interrupted = await run("Initial request")
    state = interrupted.to_state()
    if serialized:
        state = await RunState.from_string(agent, state.to_string())
    assert calls == ["finish"]
    before = state.to_json()
    continues = stop_name == "unrelated" or has_handoff
    if continues:
        state.add_input("Late input")
    else:
        with pytest.raises(UserError, match="tool result may end the run"):
            state.add_input("Late input")
        assert state.to_json() == before

    state.approve(state.get_interruptions()[0])
    resumed = await run(state)
    assert calls == ["finish", "protected"]
    assert state.pending_input == []
    if continues:
        assert resumed.final_output == "Continued"
        assert resumed.last_agent is (delegate if has_handoff else agent)
        assert len(model.calls) == 2
        model_input = cast(list[TResponseInputItem], model.calls[-1].input)
        assert [_message_text(item) for item in model_input].count("Late input") == 1
    else:
        assert resumed.final_output == "Finished"
        assert len(model.calls) == 1


@pytest.mark.asyncio
async def test_pending_input_guardrail_trip_keeps_input_recoverable() -> None:
    model, agent, state, _calls = await _make_after_turn_state()
    guarded_inputs: list[list[TResponseInputItem]] = []

    def trip_pending_input(
        _context: RunContextWrapper[Any],
        _agent: Agent[Any],
        input: str | list[TResponseInputItem],
    ) -> GuardrailFunctionOutput:
        guarded_inputs.append(cast(list[TResponseInputItem], input))
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    agent.input_guardrails = [InputGuardrail(guardrail_function=trip_pending_input)]
    state.add_input("Unsafe late input")
    model.enqueue([get_text_message("Must not run")])
    queued_outputs = model.remaining_steps

    with pytest.raises(InputGuardrailTripwireTriggered):
        await Runner.run(agent, state)

    assert model.remaining_steps == queued_outputs
    assert [[_message_text(item) for item in batch] for batch in guarded_inputs] == [
        ["Unsafe late input"]
    ]
    assert _message_text(state.pending_input[0]) == "Unsafe late input"
    state.clear_pending_input()
    assert state.pending_input == []


@pytest.mark.asyncio
async def test_pending_input_runs_agent_and_run_config_guardrails_on_only_pending() -> None:
    model, agent, state, _calls = await _make_after_turn_state()
    guarded_inputs: list[tuple[str, list[TResponseInputItem]]] = []

    def inspect_agent_input(
        _context: RunContextWrapper[Any],
        _agent: Agent[Any],
        input: str | list[TResponseInputItem],
    ) -> GuardrailFunctionOutput:
        guarded_inputs.append(("agent", cast(list[TResponseInputItem], input)))
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def inspect_config_input(
        _context: RunContextWrapper[Any],
        _agent: Agent[Any],
        input: str | list[TResponseInputItem],
    ) -> GuardrailFunctionOutput:
        guarded_inputs.append(("config", cast(list[TResponseInputItem], input)))
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    agent.input_guardrails = [InputGuardrail(guardrail_function=inspect_agent_input)]
    run_config = RunConfig(
        input_guardrails=[InputGuardrail(guardrail_function=inspect_config_input)]
    )
    state.add_input("Guard only this")
    model.enqueue([get_text_message("Done")])

    result = await Runner.run(agent, state, run_config=run_config)

    assert result.final_output == "Done"
    assert {source for source, _batch in guarded_inputs} == {"agent", "config"}
    assert [[_message_text(item) for item in batch] for _source, batch in guarded_inputs] == [
        ["Guard only this"],
        ["Guard only this"],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed_retry", [False, True])
async def test_guardrail_retry_persists_successful_turn_with_session(
    streamed_retry: bool,
) -> None:
    session = SimpleListSession()
    model, agent, state, _calls = await _make_after_turn_state(session=session)
    should_trip = True

    def inspect_pending_input(
        _context: RunContextWrapper[Any],
        _agent: Agent[Any],
        _input: str | list[TResponseInputItem],
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=should_trip)

    agent.input_guardrails = [InputGuardrail(guardrail_function=inspect_pending_input)]
    state.add_input("Late input")

    if streamed_retry:
        tripped = Runner.run_streamed(agent, state, session=session)
        with pytest.raises(InputGuardrailTripwireTriggered):
            async for _event in tripped.stream_events():
                pass
    else:
        with pytest.raises(InputGuardrailTripwireTriggered):
            await Runner.run(agent, state, session=session)

    should_trip = False
    model.enqueue([get_text_message("Recovered")])
    if streamed_retry:
        streamed_result = Runner.run_streamed(agent, state, session=session)
        async for _event in streamed_result.stream_events():
            pass
        final_output = streamed_result.final_output
    else:
        run_result = await Runner.run(agent, state, session=session)
        final_output = run_result.final_output

    assert final_output == "Recovered"
    session_items = await session.get_items()
    assert [_message_text(item) for item in session_items].count("Late input") == 1
    assert _item_type(session_items[-1]) == "message"
    assert cast(dict[str, Any], session_items[-1]).get("role") == "assistant"
    assert [result.output.tripwire_triggered for result in state._input_guardrail_results] == [
        True,
        False,
    ]


@pytest.mark.asyncio
async def test_failed_model_request_does_not_duplicate_admitted_input_on_resume() -> None:
    model, agent, state, _calls = await _make_after_turn_state()
    state.add_input("Late input")
    model.enqueue(RuntimeError("model failed"))

    with pytest.raises(RuntimeError, match="model failed"):
        await Runner.run(agent, state)

    assert state.pending_input == []
    admitted_items = [item for item in state._generated_items if isinstance(item, InputItem)]
    assert [_message_text(item.raw_item) for item in admitted_items] == ["Late input"]
    admitted_input_id = admitted_items[0].input_id

    state = await RunState.from_json(agent, state.to_json())
    assert (
        next(item.input_id for item in state._generated_items if isinstance(item, InputItem))
        == admitted_input_id
    )
    model.enqueue([get_text_message("Recovered")])
    result = await Runner.run(agent, state)
    assert result.final_output == "Recovered"
    model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_message_text(item) for item in model_input].count("Late input") == 1


@pytest.mark.asyncio
async def test_failed_model_request_with_session_persists_admitted_input_once() -> None:
    session = SimpleListSession()
    model, agent, state, _calls = await _make_after_turn_state(session=session)
    state.add_input("Late input")
    model.enqueue(RuntimeError("model failed"))

    with pytest.raises(RuntimeError, match="model failed"):
        await Runner.run(agent, state, session=session)

    assert state.pending_input == []
    assert [_message_text(item) for item in await session.get_items()].count("Late input") == 1

    state = await RunState.from_json(agent, state.to_json())
    model.enqueue([get_text_message("Recovered")])
    result = await Runner.run(agent, state, session=session)
    assert result.final_output == "Recovered"
    model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_message_text(item) for item in model_input].count("Late input") == 1
    assert [_message_text(item) for item in await session.get_items()].count("Late input") == 1


@pytest.mark.asyncio
async def test_failed_server_managed_request_keeps_pending_input_for_retry() -> None:
    model, agent, state, _calls = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Late input")
    model.enqueue(RuntimeError("model failed"))

    with pytest.raises(RuntimeError, match="model failed"):
        await Runner.run(agent, state)

    assert _message_text(state.pending_input[0]) == "Late input"
    state = await RunState.from_json(agent, state.to_json())
    model.enqueue([get_text_message("Recovered")])
    result = await Runner.run(agent, state)
    assert result.final_output == "Recovered"
    model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_message_text(item) for item in model_input].count("Late input") == 1
    assert state.pending_input == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "stream", "snapshot", "unfinished"])
async def test_server_deferred_input_survives_tool_failure(mode: str) -> None:
    model, agent, state, calls = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Use my work address")

    @function_tool(failure_error_function=None)
    def book() -> str:
        calls.append("book")
        state.add_input("Email the ticket")
        if mode == "unfinished":
            raise RuntimeError("booking failed")
        return "ticket"

    class FailEnd(RunHooks[Any]):
        async def on_tool_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Tool, result: Any
        ) -> None:
            raise RuntimeError("end hook failed")

    def defer(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(
            input=data.model_data.input[:-1], instructions=data.model_data.instructions
        )

    agent.tools.append(book)
    model.extend(
        [
            ModelStep(
                output=[
                    get_text_message("Booking").model_copy(update={"id": "msg-book"}),
                    # Only the call ID is required for matching the restored function call.
                    ResponseFunctionToolCall(
                        type="function_call",
                        name="book",
                        arguments="{}",
                        call_id="book",
                        status=None,
                    ),
                ],
                response_id="resp-book",
            ),
            [get_text_message("Done")],
        ]
    )
    config = RunConfig(call_model_input_filter=defer)
    streamed = mode in ("stream", "snapshot")
    failed = None
    with pytest.raises(
        UserError, match="booking failed" if mode == "unfinished" else "end hook failed"
    ):
        if streamed:
            failed = Runner.run_streamed(agent, state, hooks=FailEnd(), run_config=config)
            async for _ in failed.stream_events():
                pass
        else:
            await Runner.run(agent, state, hooks=FailEnd(), run_config=config)

    pending = [
        {"role": "user", "content": "Use my work address"},
        {"role": "user", "content": "Email the ticket"},
    ]
    assert calls == ["Paris", "book"]
    assert state.pending_input == pending
    with pytest.raises(UserError, match="accepted model response"):
        state.add_input("Too late")
    if mode == "snapshot":
        assert failed is not None
        state = failed.to_state()
    restored = await RunState.from_json(agent, state.to_json())
    assert restored.pending_input == pending
    with pytest.raises(UserError, match="accepted model response"):
        restored.add_input("Too late")
    if mode == "unfinished":
        with pytest.raises(ModelBehaviorError, match="output was not committed"):
            await Runner.run(agent, restored)
        assert calls == ["Paris", "book"]
        assert len(model.calls) == 2
        return

    result: RunResultBase
    if streamed:
        result = Runner.run_streamed(agent, restored)
        async for _ in result.stream_events():
            pass
    else:
        result = await Runner.run(agent, restored)

    assert result.final_output == "Done"
    assert calls == ["Paris", "book"]
    assert len(model.calls) == 3
    assert model.calls[-1].previous_response_id == "resp-book"
    assert model.calls[-1].input == [
        {"type": "function_call_output", "call_id": "book", "output": "ticket"},
        *pending,
    ]
    assert not restored.pending_input
    replay = result.to_state().to_json()
    for history in (
        result.to_input_list(),
        result.to_input_list(mode="normalized"),
        [item["raw_item"] for item in replay["generated_items"]],
        [item["raw_item"] for item in replay["session_items"]],
    ):
        assert [item["type"] for item in history if item.get("call_id") == "book"] == [
            "function_call",
            "function_call_output",
        ]
        assert sum(item.get("id") == "msg-book" for item in history) == 1


@pytest.mark.asyncio
async def test_server_filter_omission_remains_pending_for_later_nonstream_turn() -> None:
    model, agent, state, calls = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Late input")
    model.extend(
        [
            [
                get_function_tool_call(
                    "record_destination",
                    json.dumps({"destination": "Rome"}),
                    call_id="call-filtered-destination",
                )
            ],
            [get_text_message("Done")],
        ]
    )
    filter_calls = 0

    def omit_first_request(data: CallModelData[Any]) -> ModelInputData:
        nonlocal filter_calls
        filter_calls += 1
        return ModelInputData(
            input=[] if filter_calls == 1 else data.model_data.input,
            instructions=data.model_data.instructions,
        )

    result = await Runner.run(
        agent,
        state,
        run_config=RunConfig(call_model_input_filter=omit_first_request),
    )

    assert result.final_output == "Done"
    assert calls == ["Paris", "Rome"]
    model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_message_text(item) for item in model_input].count("Late input") == 1
    assert state.pending_input == []


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("end_turn", [None, True])
async def test_server_tool_can_stage_input_when_filter_defers_all_pending_input(
    streamed: bool,
    end_turn: bool | None,
) -> None:
    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Use my work address")

    @function_tool(failure_error_function=None)
    def book() -> str:
        state.add_input("Email the ticket")
        return "ticket"

    def defer(data: CallModelData[Any]) -> ModelInputData:
        items = data.model_data.input
        if len(model.calls) == 1:
            items = [item for item in items if _message_text(item) != "Use my work address"]
        return ModelInputData(input=items, instructions=data.model_data.instructions)

    agent.tools.append(book)
    book_step = ModelStep(output=[get_function_tool_call("book", "{}", "book")], end_turn=end_turn)
    model.extend([book_step, [get_text_message("Done")]])
    config = RunConfig(call_model_input_filter=defer)
    if streamed:
        stream = Runner.run_streamed(agent, state, run_config=config)
        async for _ in stream.stream_events():
            pass
        assert stream.final_output == "Done"
    else:
        assert (await Runner.run(agent, state, run_config=config)).final_output == "Done"
    assert model.calls[-1].input == [
        {"type": "function_call_output", "call_id": "book", "output": "ticket"},
        {"role": "user", "content": "Use my work address"},
        {"role": "user", "content": "Email the ticket"},
    ]
    assert not state.pending_input


@pytest.mark.asyncio
async def test_server_filter_omission_survives_streamed_state_round_trip() -> None:
    model, agent, state, calls = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Late input")
    model.enqueue(
        [
            get_function_tool_call(
                "record_destination",
                json.dumps({"destination": "Rome"}),
                call_id="call-filtered-destination",
            )
        ]
    )

    def omit_pending(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(input=[], instructions=data.model_data.instructions)

    filtered = Runner.run_streamed(
        agent,
        state,
        run_config=RunConfig(call_model_input_filter=omit_pending),
    )
    async for event in filtered.stream_events():
        if event.type == "run_item_stream_event" and event.name == "tool_output":
            filtered.cancel(mode="after_turn")

    state = await RunState.from_json(agent, filtered.to_state().to_json())
    assert [_message_text(item) for item in state.pending_input] == ["Late input"]
    assert not any(isinstance(item, InputItem) for item in state._generated_items)

    model.enqueue([get_text_message("Done")])
    result = await Runner.run(agent, state)
    assert result.final_output == "Done"
    assert calls == ["Paris", "Rome"]
    model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_message_text(item) for item in model_input].count("Late input") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_server_filter_reconstructed_pending_rewrite_is_rejected(streamed: bool) -> None:
    model, agent, state, _calls = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Late input")
    model.enqueue([get_text_message("Done")])

    def reconstruct_pending(data: CallModelData[Any]) -> ModelInputData:
        rewritten = [
            {"role": "user", "content": "Filtered late input"}
            if _message_text(item) == "Late input"
            else item
            for item in data.model_data.input
        ]
        return ModelInputData(
            input=cast(list[TResponseInputItem], rewritten),
            instructions=data.model_data.instructions,
        )

    queued_outputs = model.remaining_steps
    run_config = RunConfig(call_model_input_filter=reconstruct_pending)
    if streamed:
        failed = Runner.run_streamed(agent, state, run_config=run_config)
        with pytest.raises(UserError, match="cannot safely associate"):
            async for _event in failed.stream_events():
                pass
    else:
        with pytest.raises(UserError, match="cannot safely associate"):
            await Runner.run(agent, state, run_config=run_config)

    assert model.remaining_steps == queued_outputs
    assert [_message_text(item) for item in state.pending_input] == ["Late input"]


@pytest.mark.asyncio
async def test_server_filter_in_place_pending_rewrite_preserves_occurrence() -> None:
    model, agent, state, _calls = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Late input")
    model.enqueue([get_text_message("Done")])

    def rewrite_pending_in_place(data: CallModelData[Any]) -> ModelInputData:
        for item in data.model_data.input:
            if isinstance(item, dict) and _message_text(item) == "Late input":
                cast(dict[str, Any], item)["content"] = "Filtered late input"
        return data.model_data

    result = await Runner.run(
        agent,
        state,
        run_config=RunConfig(call_model_input_filter=rewrite_pending_in_place),
    )

    assert result.final_output == "Done"
    model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_message_text(item) for item in model_input].count("Filtered late input") == 1
    assert state.pending_input == []


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed_failure", [False, True])
async def test_server_response_acceptance_commits_before_hook_failure(
    streamed_failure: bool,
) -> None:
    class CountAgentResponseHook(AgentHooks[Any]):
        def __init__(self) -> None:
            self.call_count = 0

        async def on_llm_end(
            self,
            _context: RunContextWrapper[Any],
            _agent: Agent[Any],
            _response: ModelResponse,
        ) -> None:
            self.call_count += 1

    class FailAfterResponse(RunHooks[Any]):
        async def on_llm_end(
            self,
            _context: RunContextWrapper[Any],
            _agent: Agent[Any],
            _response: ModelResponse,
        ) -> None:
            raise RuntimeError("after response")

    model, agent, state, _calls = await _make_after_turn_state(auto_previous_response_id=True)
    agent_hooks = CountAgentResponseHook()
    agent.hooks = agent_hooks
    state.add_input("Late input")
    model.enqueue([get_text_message("Accepted")])

    if streamed_failure:
        failed = Runner.run_streamed(agent, state, hooks=FailAfterResponse())
        with pytest.raises(RuntimeError, match="after response"):
            async for _event in failed.stream_events():
                pass
    else:
        with pytest.raises(RuntimeError, match="after response"):
            await Runner.run(agent, state, hooks=FailAfterResponse())

    accepted_model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_message_text(item) for item in accepted_model_input].count("Late input") == 1
    assert state.pending_input == []
    assert isinstance(state._current_step, NextStepInterruption)
    assert state._current_step.response_accepted
    assert state._current_step.llm_end_hooks_started
    assert agent_hooks.call_count == 1
    state = await RunState.from_json(agent, state.to_json())
    queued_outputs = model.remaining_steps

    recovered = await Runner.run(agent, state)
    assert recovered.final_output == "Accepted"
    assert agent_hooks.call_count == 1
    assert model.remaining_steps == queued_outputs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "streamed_failure, snapshot", [(False, False), (True, False), (True, True)]
)
async def test_server_acceptance_commits_before_invocation_validation_failure(
    streamed_failure: bool,
    snapshot: bool,
) -> None:
    model, agent, state, calls = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Late input")
    model.enqueue(
        [
            get_function_tool_call(
                "record_destination",
                json.dumps({"destination": "Rome"}),
                call_id="call-destination",
            )
        ]
    )

    if streamed_failure:
        failed = Runner.run_streamed(agent, state)
        with pytest.raises(ModelBehaviorError, match="completed tool call ID"):
            async for _event in failed.stream_events():
                pass
        if snapshot:
            state = failed.to_state()
    else:
        with pytest.raises(ModelBehaviorError, match="completed tool call ID"):
            await Runner.run(agent, state)

    accepted_model_input = cast(list[TResponseInputItem], model.calls[-1].input)
    assert [_message_text(item) for item in accepted_model_input].count("Late input") == 1
    assert state.pending_input == []
    assert isinstance(state._current_step, NextStepInterruption)
    assert state._current_step.response_accepted
    assert state._last_processed_response is None
    assert calls == ["Paris"]

    state = await RunState.from_json(agent, state.to_json())
    queued_outputs = model.remaining_steps
    with pytest.raises(UserError, match="accepted model response could not be processed"):
        await Runner.run(agent, state)
    assert model.remaining_steps == queued_outputs
    assert calls == ["Paris"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed_failure", [False, True])
async def test_server_accepted_computer_start_hook_failure_is_not_replayed(
    streamed_failure: bool,
) -> None:
    screenshots: list[str] = []

    class RecordingComputer(FakeComputer):
        def screenshot(self) -> str:
            screenshots.append("screenshot")
            return "img"

    class FailComputerStart(RunHooks[Any]):
        def __init__(self) -> None:
            self.call_count = 0

        async def on_tool_start(
            self,
            _context: RunContextWrapper[Any],
            _agent: Agent[Any],
            tool: Tool,
        ) -> None:
            if isinstance(tool, ComputerTool):
                self.call_count += 1
                raise RuntimeError("computer hook failed")

    model, agent, state, _calls = await _make_after_turn_state(auto_previous_response_id=True)
    agent.tools = [ComputerTool(computer=RecordingComputer())]
    state.add_input("Late input")
    output = [
        ResponseComputerToolCall(
            id="computer-item",
            type="computer_call",
            action=ActionScreenshot(type="screenshot"),
            call_id="computer-call",
            pending_safety_checks=[],
            status="completed",
        )
    ]
    model.enqueue(get_exact_output_stream_step(output) if streamed_failure else output)
    hooks = FailComputerStart()

    if streamed_failure:
        failed = Runner.run_streamed(agent, state, hooks=hooks)
        with pytest.raises(RuntimeError, match="computer hook failed"):
            async for _event in failed.stream_events():
                pass
    else:
        with pytest.raises(RuntimeError, match="computer hook failed"):
            await Runner.run(agent, state, hooks=hooks)

    assert hooks.call_count == 1
    assert screenshots == []
    assert isinstance(state._current_step, NextStepInterruption)
    assert state._current_step.response_accepted

    state = await RunState.from_json(agent, state.to_json())
    with pytest.raises(ModelBehaviorError, match="output was not committed"):
        await Runner.run(agent, state)
    assert hooks.call_count == 1
    assert screenshots == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "streamed_failure, snapshot", [(False, False), (True, False), (True, True)]
)
@pytest.mark.parametrize("failure_phase", ["start", "end"])
@pytest.mark.parametrize("serialize", [False, True])
async def test_server_accepted_tool_side_effect_failure_is_safe(
    streamed_failure: bool,
    snapshot: bool,
    failure_phase: str,
    serialize: bool,
) -> None:
    class FailToolHook(RunHooks[Any]):
        async def on_tool_start(
            self,
            _context: RunContextWrapper[Any],
            _agent: Agent[Any],
            _tool: Tool,
        ) -> None:
            if failure_phase == "start":
                raise RuntimeError("tool hook failed")

        async def on_tool_end(
            self,
            _context: RunContextWrapper[Any],
            _agent: Agent[Any],
            _tool: Tool,
            _result: object,
        ) -> None:
            if failure_phase == "end":
                raise RuntimeError("tool hook failed")

    model, agent, state, calls = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Late input")
    model.extend(
        [
            [
                get_function_tool_call(
                    "record_destination",
                    json.dumps({"destination": "Rome"}),
                    call_id="call-retry-destination",
                )
            ],
            [get_text_message("Recovered")],
        ]
    )

    if streamed_failure:
        failed = Runner.run_streamed(agent, state, hooks=FailToolHook())
        with pytest.raises(UserError, match="tool hook failed"):
            async for _event in failed.stream_events():
                pass
        if snapshot:
            state = failed.to_state()
    else:
        with pytest.raises(UserError, match="tool hook failed"):
            await Runner.run(agent, state, hooks=FailToolHook())

    assert state.pending_input == []
    assert isinstance(state._current_step, NextStepInterruption)
    assert state._current_step.response_accepted
    assert state._current_step.llm_end_hooks_started
    assert calls == (["Paris"] if failure_phase == "start" else ["Paris", "Rome"])

    if serialize:
        state = await RunState.from_json(agent, state.to_json())
    if failure_phase == "start":
        with pytest.raises(ModelBehaviorError, match="output was not committed"):
            await Runner.run(agent, state)
        assert calls == ["Paris"]
        return

    recovered = await Runner.run(agent, state)
    assert recovered.final_output == "Recovered"
    assert calls == ["Paris", "Rome"]
    assert model.calls[-1].input == [
        {
            "type": "function_call_output",
            "call_id": "call-retry-destination",
            "output": "recorded:Rome",
        }
    ]
    replay = recovered.to_state().to_json()
    for history in (
        recovered.to_input_list(),
        recovered.to_input_list(mode="normalized"),
        [item["raw_item"] for item in replay["generated_items"]],
        [item["raw_item"] for item in replay["session_items"]],
    ):
        pair = [item for item in history if item.get("call_id") == "call-retry-destination"]
        assert [item["type"] for item in pair] == ["function_call", "function_call_output"]
        assert pair[1].get("output") == "recorded:Rome"


@pytest.mark.asyncio
async def test_terminal_state_rejects_pending_input_without_mutation() -> None:
    model = ScriptedModel(steps=[[get_text_message("Done")]])
    agent = Agent(name="assistant", model=model)
    result = await Runner.run(agent, "Initial request")
    state = result.to_state()
    before = state.to_json()

    with pytest.raises(UserError, match="terminal RunState"):
        state.add_input("Too late")

    assert state.to_json() == before


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("submissions", [1, 2], ids=["single-input", "deliberate-identical-inputs"])
async def test_streamed_approval_retry_preserves_pending_input_history(submissions: int) -> None:
    calls: list[str] = []

    @function_tool(needs_approval=True)
    def protected_tool(value: str) -> str:
        calls.append(value)
        return f"approved:{value}"

    tool_call = get_function_tool_call(
        "protected_tool", '{"value":"one"}', call_id="call-protected"
    )
    reasoning = ResponseReasoningItem(
        id="rs-recovered",
        type="reasoning",
        summary=[],
        encrypted_content="synthetic-opaque-content",
    )
    answer = get_text_message("Recovered")
    requests: list[dict[str, Any]] = []

    # Keep the real provider request, retry, and SSE parsing boundaries that ScriptedModel omits.
    def respond(request: httpx2.Request) -> httpx2.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 2:
            # A non-retryable request error escapes the default retries before any acceptance event.
            return httpx2.Response(
                400,
                json={
                    "error": {
                        "message": "Request rejected before acceptance",
                        "type": "invalid_request_error",
                    }
                },
            )
        if len(requests) == 1:
            response = get_response_obj([tool_call], response_id="resp-approval")
        elif len(requests) == 3:
            response = get_response_obj([reasoning, answer], response_id="resp-recovered")
        else:
            assert len(requests) == 4
            response = get_response_obj([get_text_message("Continued")], response_id="resp-next")
        if not payload.get("stream"):
            return httpx2.Response(200, json=response.model_dump(exclude_unset=True))
        event = {
            "type": "response.completed",
            "response": response.model_dump(exclude_unset=True),
            "sequence_number": 0,
        }
        return httpx2.Response(
            200,
            content=f"event: response.completed\ndata: {json.dumps(event)}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.example/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond), trust_env=False),
    ) as client:
        agent = Agent(
            name="assistant",
            model=OpenAIResponsesModel("synthetic-model", client),
            tools=[protected_tool],
        )
        interrupted = Runner.run_streamed(
            agent, "Initial request", auto_previous_response_id=True, max_turns=2
        )
        async for _ in interrupted.stream_events():
            pass
        assert len(interrupted.interruptions) == 1
        assert calls == []
        state = interrupted.to_state()
        state.approve(interrupted.interruptions[0])
        for _ in range(submissions):
            state.add_input("Late input")

        failed = Runner.run_streamed(agent, state)
        with pytest.raises(BadRequestError, match="Request rejected before acceptance"):
            async for _ in failed.stream_events():
                pass
        assert len(requests) == 2
        assert calls == ["one"]
        assert [_message_text(item) for item in state.pending_input] == ["Late input"] * submissions

        state = await RunState.from_string(agent, state.to_string())
        recovered = Runner.run_streamed(agent, state)
        async for _ in recovered.stream_events():
            pass
        assert recovered.final_output == "Recovered"
        assert calls == ["one"]
        assert state.pending_input == []
        assert len(requests) == 3

        expected_delta = [
            {"type": "function_call_output", "call_id": "call-protected", "output": "approved:one"},
            *[{"role": "user", "content": "Late input"} for _ in range(submissions)],
        ]
        assert requests[1]["previous_response_id"] == "resp-approval"
        assert requests[2]["previous_response_id"] == "resp-approval"
        assert requests[1]["input"] == expected_delta
        assert requests[2]["input"] == expected_delta
        assert [_message_text(item) for item in requests[2]["input"]].count(
            "Late input"
        ) == submissions

        expected_history = [
            {"role": "user", "content": "Initial request"},
            tool_call.model_dump(exclude_unset=True),
            *expected_delta,
            reasoning.model_dump(exclude_unset=True),
            answer.model_dump(exclude_unset=True),
        ]
        assert recovered.to_input_list() == expected_history
        assert recovered.to_input_list(mode="normalized") == expected_history
        assert [_message_text(item) for item in recovered.to_input_list(mode="normalized")].count(
            "Late input"
        ) == submissions

        continued = await Runner.run(
            agent, "Continue", previous_response_id=recovered.last_response_id
        )
        assert continued.final_output == "Continued"
        assert requests[3]["previous_response_id"] == "resp-recovered"
        assert requests[3]["input"] == [{"role": "user", "content": "Continue"}]
