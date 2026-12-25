"""Exercise the public run, pause and resume boundaries without calling the live API."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine, Sequence
from pathlib import Path
from typing import Any, cast

import httpx2
import pytest
from openai import AsyncOpenAI, BadRequestError, InternalServerError
from openai.types.responses import (
    Response,
    ResponseApplyPatchToolCall,
    ResponseCompletedEvent,
    ResponseCustomToolCall,
    ResponseIncompleteEvent,
    ResponseOutputItemDoneEvent,
    ResponseReasoningItem,
)
from openai.types.responses.response_output_item import McpApprovalRequest
from openai.types.shared import Reasoning

from agents import (
    Agent,
    AgentHookContext,
    AgentHooks,
    ApplyPatchTool,
    CustomTool,
    GuardrailFunctionOutput,
    Handoff,
    HostedMCPTool,
    InputGuardrailTripwireTriggered,
    MaxTurnsExceeded,
    MCPToolApprovalFunctionResult,
    MCPToolApprovalRequest,
    Model,
    ModelBehaviorError,
    ModelProvider,
    ModelResponse,
    ModelRetrySettings,
    ModelSettings,
    OpenAIChatCompletionsModel,
    OpenAIConversationsSession,
    OpenAIResponsesCompactionSession,
    OpenAIResponsesModel,
    OpenAIResponsesWSModel,
    OutputGuardrailTripwireTriggered,
    RawResponsesStreamEvent,
    RetryDecision,
    RetryPolicyContext,
    RunConfig,
    RunContextWrapper,
    RunErrorHandlers,
    RunHooks,
    Runner,
    RunResult,
    RunResultStreaming,
    RunState,
    ShellTool,
    SQLiteSession,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    ToolOutputGuardrailData,
    ToolOutputGuardrailTripwireTriggered,
    TResponseInputItem,
    UserError,
    function_tool,
    handoff,
    input_guardrail,
    output_guardrail,
    tool_input_guardrail,
    tool_output_guardrail,
)
from agents.editor import ApplyPatchOperation, ApplyPatchResult
from agents.extensions.handoff_filters import remove_all_tools
from agents.models.interface import ModelTracing
from agents.retry import ModelRetryAdviceRequest
from agents.sandbox.memory.rollouts import terminal_metadata_for_result
from agents.testing import ModelStep, ScriptedModel
from agents.tool_context import ToolContext
from tests.mcp.helpers import FakeMCPServer
from tests.model_test_helpers import get_exact_output_stream_step, get_response_obj
from tests.models.test_openai_responses import DummyWSConnection
from tests.test_responses import get_function_tool_call, get_text_message
from tests.utils.hitl import RecordingEditor, make_apply_patch_dict, make_shell_call
from tests.utils.simple_session import SimpleListSession

_EXPIRY = "reasoning_deadline_exceeded"
_NATIVE = {"experimental": {"persistent": {"deadline": "24h"}}}


def _mock_client(
    handler: Callable[[httpx2.Request], httpx2.Response]
    | Callable[[httpx2.Request], Coroutine[Any, Any, httpx2.Response]],
) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key="offline", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    )


def _update() -> TResponseInputItem:
    return OpenAIResponsesModel.persistent_reasoning_update()


def test_persistent_reasoning_update_is_fresh() -> None:
    update = _update()
    assert update == {"type": "configuration_update", "reasoning": _NATIVE}
    cast(Any, update)["reasoning"]["experimental"]["persistent"]["deadline"] = "changed"
    assert _update() == {"type": "configuration_update", "reasoning": _NATIVE}


async def _run(
    agent: Agent[Any],
    task: str | list[TResponseInputItem] | RunState[Any],
    stream: bool,
    **options: Any,
) -> RunResult | RunResultStreaming:
    if not stream:
        return await Runner.run(agent, task, **options)
    result = Runner.run_streamed(agent, task, **options)
    async for _ in result.stream_events():
        pass
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_custom_adapter_continues_after_progress(stream: bool) -> None:
    progress = get_response_obj([get_text_message("Checking")], "resp_progress")
    if stream:
        event = ResponseCompletedEvent(
            type="response.completed", response=progress, sequence_number=0
        )
        tagged = Model.with_turn_decision(event, end_turn=False)
        assert tagged is not event and tagged.response is event.response
        assert tagged.model_dump() == event.model_dump()
        step = ModelStep.stream([tagged])
    else:
        step = ModelStep(output=progress.output, end_turn=False)
    model = ScriptedModel([step, ModelStep(output=[get_text_message("Done")], end_turn=True)])
    result = await _run(Agent(name="Worker", model=model), "Check", stream)

    assert result.final_output == "Done"
    assert [response.end_turn for response in result.raw_responses] == [False, True]
    assert len(model.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("pause", [False, True])
async def test_custom_stream_replays_items_in_output_order(pause: bool) -> None:
    reasoning = ResponseReasoningItem(
        type="reasoning", id="rs", summary=[], encrypted_content="opaque"
    )
    message = get_text_message("Working")
    done = [
        ResponseOutputItemDoneEvent(
            type="response.output_item.done", item=message, output_index=1, sequence_number=0
        ),
        ResponseOutputItemDoneEvent(
            type="response.output_item.done", item=reasoning, output_index=0, sequence_number=1
        ),
    ]
    response = get_response_obj([])
    terminal: ResponseIncompleteEvent | ResponseCompletedEvent
    if pause:
        response.status = "incomplete"
        terminal = Model.with_turn_decision(
            ResponseIncompleteEvent(
                type="response.incomplete", response=response, sequence_number=2
            ),
            checkpoint_reason="yield",
        )
    else:
        terminal = Model.with_turn_decision(
            ResponseCompletedEvent(type="response.completed", response=response, sequence_number=2),
            end_turn=False,
        )
    model = ScriptedModel([ModelStep.stream([*done, terminal]), [get_text_message("Done")]])
    agent = Agent(name="Worker", model=model)
    result = Runner.run_streamed(agent, "Check")
    received = [
        event.data.output_index
        async for event in result.stream_events()
        if isinstance(event, RawResponsesStreamEvent)
        and isinstance(event.data, ResponseOutputItemDoneEvent)
    ]
    assert received[:2] == [1, 0]
    if pause:
        state = await RunState.from_string(agent, result.to_state().to_string())
        await Runner.run(agent, state)

    assert result.raw_responses[0].output == [reasoning, message]
    replay = cast(list[dict[str, Any]], model.calls[1].input)
    assert [item.get("type") for item in replay[-2:]] == ["reasoning", "message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["message", "pending", "partial", "gap", "conflict"])
async def test_custom_checkpoint_keeps_output_from_done_events(case: str) -> None:
    actions: list[str] = []

    @function_tool
    async def lookup() -> str:
        actions.append("lookup")
        return "found"

    message = get_text_message("Working")
    items = [message]
    if case in {"pending", "partial"}:
        items.append(get_function_tool_call("lookup", "{}"))
    done = [
        ResponseOutputItemDoneEvent(
            type="response.output_item.done", item=item, output_index=i, sequence_number=i
        )
        for i, item in enumerate(items)
    ]
    if case == "gap":
        done[0].output_index = 1
    elif case == "conflict":
        done.append(
            done[0].model_copy(update={"item": get_text_message("Different"), "sequence_number": 1})
        )
    response = get_response_obj([message] if case == "partial" else [])
    response.status = "incomplete"
    event = ResponseIncompleteEvent(
        type="response.incomplete", response=response, sequence_number=len(done)
    )
    step = ModelStep.stream([*done, Model.with_turn_decision(event, checkpoint_reason="yield")])
    agent = Agent(name="Worker", model=ScriptedModel([step]), tools=[lookup])
    if case != "message":
        with pytest.raises(ModelBehaviorError, match="pending actions|response.incomplete"):
            await _run(agent, "Check", True)
        assert actions == []
    else:
        paused = await _run(agent, "Check", True)
        assert paused.raw_responses[0].output == [message]
        assert paused.checkpoint_reason == "yield"
        assert "Working" in str(paused.to_input_list())


@pytest.mark.asyncio
async def test_wire_fields_do_not_decide_a_custom_stream_turn() -> None:
    decisions = {"end_turn": False, "checkpoint_reason": "yield"}
    response = get_response_obj([get_text_message("Done")]).model_dump()
    payload = {
        "sequence_number": 0,
        "response": {**response, **decisions},
        "_agents_control": decisions,
        **decisions,
    }
    completed = ResponseCompletedEvent.model_validate({**payload, "type": "response.completed"})
    incomplete = ResponseIncompleteEvent.model_validate({**payload, "type": "response.incomplete"})
    model = ScriptedModel(
        [
            ModelStep(stream_events=[completed], end_turn=False),
            ModelStep.stream([incomplete]),
        ]
    )
    agent = Agent(name="Worker", model=model)

    done = await _run(agent, "Check", True)
    assert done.final_output == "Done" and done.checkpoint_reason is None
    with pytest.raises(ModelBehaviorError, match="response.incomplete"):
        await _run(agent, "Check", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ordinary", "streamed", "custom_streamed"])
async def test_checkpoint_is_a_normal_result_and_resumes_once(mode: str) -> None:
    stream = mode != "ordinary"
    message = get_text_message("Still checking")
    if mode == "custom_streamed":
        progress = get_response_obj([message], "resp_progress")
        progress.status = "incomplete"
        event = ResponseIncompleteEvent(
            type="response.incomplete", response=progress, sequence_number=0
        )
        step = ModelStep.stream([Model.with_turn_decision(event, checkpoint_reason="yield")])
    else:
        step = ModelStep(output=[message], checkpoint_reason="yield")
    model = ScriptedModel([step, [get_text_message("Done")]])
    agent = Agent(name="Worker", model=model)
    paused = await _run(agent, "Check", stream)

    assert paused.checkpoint_reason == "yield"
    assert paused.final_output is None
    assert not paused.interruptions
    assert terminal_metadata_for_result(paused).terminal_state == "interrupted"
    saved = paused.to_state().to_string()
    # Readers that predate provider items must reject the pause.
    payload = json.loads(saved)
    assert payload["$schemaVersion"] == "1.29"
    with pytest.raises(UserError, match="provider items require"):
        await RunState.from_json(agent, {**payload, "$schemaVersion": "1.27"})
    state = await RunState.from_string(agent, saved)
    assert state.checkpoint_reason == "yield"
    assert state.has_remaining_turns
    state.add_input("Continue")
    done = await _run(agent, state, not stream)
    assert done.final_output == "Done"
    assert done.checkpoint_reason is None
    assert len(model.calls) == 2


@pytest.mark.asyncio
async def test_checkpoint_round_trip_preserves_each_turn_decision() -> None:
    async def history(serialize: bool) -> list[tuple[bool | None, str | None]]:
        model = ScriptedModel(
            [
                ModelStep(output=[get_text_message("Working")], end_turn=False),
                ModelStep(checkpoint_reason="break"),
                ModelStep(checkpoint_reason="wait"),
                ModelStep(output=[get_text_message("Done")], end_turn=True),
            ]
        )
        agent = Agent(name="Worker", model=model)
        paused = await Runner.run(agent, "Check")
        assert paused.checkpoint_reason == "break"
        waiting = await _run(agent, paused.to_state(), True)
        assert waiting.checkpoint_reason == "wait"
        state = waiting.to_state()
        if serialize:
            state = await RunState.from_string(agent, state.to_string())
        assert state.checkpoint_reason == "wait"
        done = await Runner.run(agent, state)
        assert done.final_output == "Done" and done.checkpoint_reason is None
        return [(r.end_turn, r.checkpoint_reason) for r in done.raw_responses]

    original = await history(serialize=False)
    assert original == [(False, None), (None, "break"), (None, "wait"), (True, None)]
    assert await history(serialize=True) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("max_turns", [1, None])
async def test_remaining_turns_after_checkpoint_restore(max_turns: int | None) -> None:
    model = ScriptedModel([ModelStep(checkpoint_reason="wait"), [get_text_message("Done")]])
    agent = Agent(name="Worker", model=model)
    paused = await Runner.run(agent, "Check", max_turns=max_turns)
    state = await RunState.from_string(agent, paused.to_state().to_string())
    if max_turns is None:
        assert state.has_remaining_turns
        state.add_input("Continue")
        assert (await Runner.run(agent, state)).final_output == "Done"
    else:
        assert not state.has_remaining_turns
        with pytest.raises(UserError, match="no remaining model turns"):
            state.add_input("Continue")
        assert not state.pending_input


class _FailAgentEnd(RunHooks[Any]):
    async def on_agent_end(self, context: Any, agent: Any, output: Any) -> None:
        raise RuntimeError("end failed")


class _FailAfterAcceptance(RunHooks[Any]):
    async def on_llm_end(
        self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
    ) -> None:
        raise RuntimeError("after response")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream, snapshot", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("decision", ["continue", "pause", "tool"])
@pytest.mark.parametrize("serialize", [False, True])
async def test_recover_accepted_provider_decision(
    stream: bool, snapshot: bool, decision: str, serialize: bool
) -> None:
    actions: list[str] = []

    @function_tool
    async def lookup() -> str:
        actions.append("lookup")
        return "Found it."

    model = ScriptedModel(
        [
            ModelStep(response_id="resp_start", checkpoint_reason="pause"),
            ModelStep(
                response_id="resp_work",
                output=[get_function_tool_call("lookup", "{}", "call_1")]
                if decision == "tool"
                else [get_text_message("Working")],
                end_turn=None if decision == "pause" else False,
                checkpoint_reason=_EXPIRY if decision == "pause" else None,
            ),
            ModelStep(response_id="resp_end", output=[get_text_message("Done")]),
        ]
    )
    agent = Agent(
        name="Worker",
        model=model,
        tools=[lookup],
        model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
    )
    state = (await Runner.run(agent, "Start", auto_previous_response_id=True)).to_state()
    state.add_input("Continue")
    if stream:
        failed = Runner.run_streamed(agent, state, hooks=_FailAfterAcceptance())
        with pytest.raises(RuntimeError, match="after response"):
            async for _ in failed.stream_events():
                pass
        assert failed.last_response_id == "resp_work"
        assert [raw.response_id for raw in failed.raw_responses] == ["resp_start", "resp_work"]
        if snapshot:
            state = failed.to_state()
    else:
        with pytest.raises(RuntimeError, match="after response"):
            await Runner.run(agent, state, hooks=_FailAfterAcceptance())
    saved = state.to_json()
    assert saved["$schemaVersion"] == "1.29"
    restored = await RunState.from_json(agent, saved) if serialize else state
    result = await _run(agent, restored, not stream)
    if decision == "pause":
        assert result.final_output is None and result.checkpoint_reason == _EXPIRY
        assert not result.interruptions and len(model.calls) == 2
        resume = result.to_state()
        resume.add_input("Finish")
        result = await _run(agent, resume, stream)
    assert result.final_output == "Done" and len(model.calls) == 3
    assert model.calls[-1].previous_response_id == "resp_work"
    follow_up = cast(list[dict[str, Any]], model.calls[-1].input)
    assert not any(item.get("type") == "configuration_update" for item in follow_up)
    replay = result.to_state().to_json()["generated_items"]
    if decision == "tool":
        assert actions == ["lookup"]
        for history in (result.to_input_list(), result.to_input_list(mode="normalized")):
            assert [item["type"] for item in history if item.get("call_id") == "call_1"] == [
                "function_call",
                "function_call_output",
            ]
        assert [item["type"] for item in replay if item["type"].startswith("tool_call")] == [
            "tool_call_item",
            "tool_call_output_item",
        ]
    else:
        assert sum(item.type == "message_output_item" for item in result.new_items) == 2
        assert sum(item["type"] == "message_output_item" for item in replay) == 2
    saved["$schemaVersion"] = "1.26"
    saved.pop("mcp_approval_agents")
    with pytest.raises(UserError, match="provider items require"):
        await RunState.from_json(agent, saved)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_renewed_run_can_continue_past_the_first_response(stream: bool, stored: bool) -> None:
    model = ScriptedModel(
        [
            ModelStep(response_id="resp_pause", checkpoint_reason=_EXPIRY),
            ModelStep(
                response_id="resp_work", output=[get_text_message("Working")], end_turn=False
            ),
            ModelStep(response_id="resp_done", output=[get_text_message("Done")]),
        ]
    )
    agent = Agent(
        name="Worker",
        model=model,
        model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
    )
    paused = await _run(agent, "Start", not stream, auto_previous_response_id=stored)
    state = await RunState.from_string(agent, paused.to_state().to_string())
    state.add_input([_update()])
    done = await _run(agent, state, stream)
    assert done.final_output == "Done"
    assert done.checkpoint_reason is None
    assert [raw.response_id for raw in done.raw_responses] == [
        "resp_pause",
        "resp_work",
        "resp_done",
    ]
    assert len(model.calls) == 3
    if stored:
        assert model.calls[-1].previous_response_id == "resp_work"
        assert _update() not in model.calls[-1].input


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_failed_stream_checkpoint_write_is_a_failure_not_a_pause(committed: bool) -> None:
    class RejectCheckpoint(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if any(item.get("role") == "assistant" for item in items):
                if committed:
                    await super().add_items(items)
                raise RuntimeError("save failed")
            await super().add_items(items)

    model = ScriptedModel(
        [
            ModelStep(output=[get_text_message("Working")], checkpoint_reason="pause"),
            [get_text_message("Done")],
        ]
    )
    agent = Agent(name="Worker", model=model)
    session = RejectCheckpoint()
    result = Runner.run_streamed(agent, "Check", session=session)
    with pytest.raises(RuntimeError, match="save failed"):
        async for _event in result.stream_events():
            pass
    terminal = terminal_metadata_for_result(result)
    assert terminal.terminal_state == "failed"
    assert terminal.exception_type == "RuntimeError"
    assert result.checkpoint_reason is None
    assert len(model.calls) == 1
    state = await RunState.from_string(agent, result.to_state().to_string())
    # A different worker must reconcile an ambiguous append before calling the model.
    with pytest.raises(UserError, match="original Session"):
        await Runner.run(agent, state)
    assert len(model.calls) == 1
    recovered = SimpleListSession(history=await session.get_items())
    done = await Runner.run(agent, state, session=recovered)
    assert done.final_output == "Done"
    assert [item.get("role") for item in await recovered.get_items()] == [
        "user",
        "assistant",
        "assistant",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream, renew", [(False, False), (False, True), (True, True)])
async def test_expired_run_does_not_publish_an_unsaved_approval_or_reuse_the_reason(
    stream: bool, renew: bool
) -> None:
    class RejectCall(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if any(item.get("call_id") == "pending" for item in items):
                raise RuntimeError("save failed")
            await super().add_items(items)

    @function_tool(needs_approval=True)
    async def check() -> str:
        raise AssertionError("An unsaved call must not execute")

    model = ScriptedModel(
        [
            ModelStep(response_id="resp_pause", checkpoint_reason=_EXPIRY),
            [get_function_tool_call("check", "{}", "pending")],
        ]
    )
    agent = Agent(name="Worker", model=model, tools=[check])
    session = RejectCall()
    state = (await Runner.run(agent, "Check", session=session)).to_state()
    if renew:
        state.add_input([_update()])
    snapshots = [state]
    if stream:
        failed = Runner.run_streamed(agent, state, session=session)
        with pytest.raises(RuntimeError, match="save failed"):
            async for _ in failed.stream_events():
                pass
        snapshots.append(failed.to_state())
    else:
        with pytest.raises(RuntimeError, match="save failed"):
            await Runner.run(agent, state, session=session)
    for snapshot in snapshots:
        restored = await RunState.from_string(agent, snapshot.to_string())
        assert not restored.get_interruptions()
        assert restored.checkpoint_reason is None
        assert not snapshot.get_interruptions() and snapshot.checkpoint_reason is None
        if not renew:
            # The last saved response is the old pause, not the current step.
            assert restored.to_json()["model_responses"][-1]["checkpoint_reason"] == _EXPIRY
    assert len(model.calls) == 2


@pytest.mark.asyncio
async def test_failed_session_write_does_not_publish_an_unrecorded_approval() -> None:
    class RejectSecondCall(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if any(item.get("call_id") == "two" for item in items):
                raise RuntimeError("save failed")
            await super().add_items(items)

    calls: list[str] = []

    @function_tool(needs_approval=True)
    async def check(label: str) -> str:
        calls.append(label)
        return "ok"

    model = ScriptedModel(
        [
            [get_function_tool_call("check", '{"label":"first"}', "one")],
            [get_function_tool_call("check", '{"label":"second"}', "two")],
        ]
    )
    agent = Agent(name="Worker", model=model, tools=[check])
    session = RejectSecondCall()
    state = (await Runner.run(agent, "Check", session=session)).to_state()
    state.approve(state.get_interruptions()[0])
    with pytest.raises(RuntimeError, match="save failed"):
        await Runner.run(agent, state, session=session)
    assert calls == ["first"]
    assert not state.get_interruptions()
    restored = await RunState.from_string(agent, state.to_string())
    assert not restored.get_interruptions()


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("during_tool", [False, True])
async def test_failed_checkpoint_append_reconciles_before_another_worker_resumes(
    committed: bool, cancelled: bool, stream: bool, during_tool: bool
) -> None:
    actions: list[str] = []
    writing = asyncio.Event()
    release = asyncio.Event()

    @tool_input_guardrail
    def check_input(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.allow(output_info="input checked")

    @tool_output_guardrail
    def check_output(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.allow(output_info="output checked")

    @function_tool(tool_input_guardrails=[check_input], tool_output_guardrails=[check_output])
    async def record() -> str:
        actions.append("record")
        return "ok"

    class Session(SimpleListSession):
        fail = False

        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if self.fail and any(
                item.get("type") == "function_call_output"
                if during_tool
                else item.get("role") == "assistant"
                for item in items
            ):
                if committed:
                    await super().add_items(items)
                if cancelled:
                    if stream:
                        writing.set()
                        await release.wait()
                    raise asyncio.CancelledError()
                raise RuntimeError("save failed")
            await super().add_items(items)

    session = Session()
    model = ScriptedModel(
        [
            ModelStep(output=[get_text_message("First")], checkpoint_reason="first"),
            [get_function_tool_call("record", "{}", "call_1")],
            ModelStep(output=[get_text_message("Second")], checkpoint_reason="second"),
            [get_text_message("Done")],
        ]
    )
    agent = Agent(name="Worker", model=model, tools=[record])
    paused = await Runner.run(agent, "Check", session=session)
    state = paused.to_state()
    state.add_input("Continue")
    session.fail = True
    if stream and cancelled:
        stopped = Runner.run_streamed(agent, state, session=session)
        try:
            await asyncio.wait_for(writing.wait(), 2)
            stopped.cancel()
            async for _event in stopped.stream_events():
                pass
        finally:
            release.set()
        assert terminal_metadata_for_result(stopped).terminal_state == "cancelled"
        assert stopped.checkpoint_reason is None
    else:
        with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
            await _run(agent, state, stream, session=session)

    transferred = await RunState.from_string(agent, state.to_string())
    assert transferred.checkpoint_reason == (None if during_tool else "second")
    with pytest.raises(UserError, match="original Session"):
        await Runner.run(agent, transferred)
    assert len(model.calls) == (2 if during_tool else 3)
    recovered = SimpleListSession(history=await session.get_items())
    done = await Runner.run(agent, transferred, session=recovered)
    if during_tool:
        assert done.checkpoint_reason == "second"
        done = await Runner.run(agent, done.to_state(), session=recovered)
    assert done.final_output == "Done" and len(model.calls) == 4
    assert actions == ["record"]
    assert [r.output.output_info for r in done.tool_input_guardrail_results] == ["input checked"]
    assert [r.output.output_info for r in done.tool_output_guardrail_results] == ["output checked"]
    items = await recovered.get_items()
    assert [item.get("role") or item.get("type") for item in items] == [
        "user",
        "assistant",
        "user",
        "function_call",
        "function_call_output",
        "assistant",
        "assistant",
    ]
    assert "Second" in str(items[-2])


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("stream", [False, True])
async def test_recovered_clock_still_resets_tool_choice_after_a_failed_request(
    stream: bool,
) -> None:
    requests: list[dict[str, Any]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return _reply(request, dict(_expired(), output=[]))
        if len(requests) == 2:
            clock = get_response_obj([], "resp_clock").model_dump()
            clock.update(status="completed", end_turn=False, output=_expired()["output"][-2:])
            return _reply(request, clock)
        if len(requests) == 3:
            return httpx2.Response(503, json={"error": {"message": "unavailable"}})
        final = get_response_obj([get_text_message("Done")], "resp_final").model_dump()
        return _reply(request, dict(final, status="completed"))

    async with AsyncOpenAI(
        api_key="offline",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(
                reasoning=Reasoning.model_validate(_NATIVE), tool_choice="required", store=True
            ),
        )
        state = (await Runner.run(agent, "Start", auto_previous_response_id=True)).to_state()
        state.add_input([_update()])
        with pytest.raises(RuntimeError, match="after response"):
            await _run(agent, state, stream, hooks=_FailAfterAcceptance())
        state = await RunState.from_string(agent, state.to_string())
        with pytest.raises(InternalServerError):
            await _run(agent, state, stream)
        restored = await RunState.from_string(agent, state.to_string())
        done = await _run(agent, restored, not stream)

    assert done.final_output == "Done"
    assert [body.get("tool_choice") for body in requests] == ["required", "required", None, None]
    assert [body["previous_response_id"] for body in requests[2:]] == ["resp_clock", "resp_clock"]


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("stream", [False, True])
async def test_hosted_clock_resets_tool_choice_after_recovering_a_session_append(
    stream: bool,
) -> None:
    class Session(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if any(item.get("type") == "clock_call_output" for item in items):
                raise RuntimeError("save failed")
            await super().add_items(items)

    session = Session()
    requests: list[dict[str, Any]] = []
    first = _expired()
    first.update(id="resp_first", output=[])
    final = get_response_obj([get_text_message("Done")], "resp_final").model_dump()
    replies = [first, _expired(), dict(final, status="completed")]

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return _reply(request, replies[len(requests) - 1])

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(
                reasoning=Reasoning.model_validate(_NATIVE), tool_choice="required"
            ),
        )
        state = (await Runner.run(agent, "Start", session=session)).to_state()
        state.add_input([_update()])
        with pytest.raises(RuntimeError, match="save failed"):
            await _run(agent, state, stream, session=session)
        restored = await RunState.from_string(agent, state.to_string())
        restored.add_input([_update()])
        recovered = SimpleListSession(history=await session.get_items())
        done = await _run(agent, restored, not stream, session=recovered)
    assert done.final_output == "Done"
    assert [request.get("tool_choice") for request in requests] == ["required", "required", None]
    assert sum(item.get("type") == "clock_call_output" for item in requests[2]["input"]) == 1
    assert sum(item.get("type") == "clock_call_output" for item in await recovered.get_items()) == 1


@pytest.mark.asyncio
async def test_stream_cancelled_during_checkpoint_save_does_not_publish_a_pause() -> None:
    writing = asyncio.Event()
    release = asyncio.Event()

    class BlockCheckpoint(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if any(item.get("role") == "assistant" for item in items):
                writing.set()
                await release.wait()
            await super().add_items(items)

    model = ScriptedModel(
        [
            ModelStep(output=[get_text_message("Working")], checkpoint_reason="pause"),
            [get_text_message("Done")],
        ]
    )
    agent = Agent(name="Worker", model=model)
    session = BlockCheckpoint()
    result = Runner.run_streamed(agent, "Check", session=session)
    try:
        await asyncio.wait_for(writing.wait(), 2)
        result.cancel()
        async for _event in result.stream_events():
            pass
        assert result.checkpoint_reason is None
        assert terminal_metadata_for_result(result).terminal_state == "cancelled"
        assert len(model.calls) == 1
    finally:
        release.set()
    state = await RunState.from_string(agent, result.to_state().to_string())
    done = await _run(agent, state, True, session=session)
    assert done.final_output == "Done"
    assert [item.get("role") for item in await session.get_items()] == [
        "user",
        "assistant",
        "assistant",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_replacing_rejected_input_allows_a_new_checkpoint(stream: bool) -> None:
    @input_guardrail(run_in_parallel=False)
    def check(
        context: RunContextWrapper[Any], agent: Agent[Any], input: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered="Blocked" in str(input))

    model = ScriptedModel(
        [
            ModelStep(checkpoint_reason="first"),
            ModelStep(output=[get_text_message("Working")], checkpoint_reason="second"),
        ]
    )
    agent = Agent(name="Worker", model=model, input_guardrails=[check])
    session = SimpleListSession()
    first = await Runner.run(agent, "Check", session=session, max_turns=2)
    state = first.to_state()
    state.add_input("Blocked")
    with pytest.raises(InputGuardrailTripwireTriggered):
        await _run(agent, state, stream, session=session)
    restored = await RunState.from_string(agent, state.to_string())
    restored.clear_pending_input()
    restored.add_input("Continue")
    second = await _run(agent, restored, stream, session=session)
    assert second.checkpoint_reason == "second" and len(model.calls) == 2
    assert second.to_state().checkpoint_reason == "second"
    assert [result.output.tripwire_triggered for result in second.input_guardrail_results][-2:] == [
        True,
        False,
    ]
    assert "Blocked" not in str(await session.get_items())
    assert "Working" in str(await session.get_items())


@pytest.mark.asyncio
async def test_rejected_input_does_not_hide_a_subsequent_completed_tool() -> None:
    @input_guardrail(run_in_parallel=False)
    def reject(
        context: RunContextWrapper[Any], agent: Agent[Any], input: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    calls: list[str] = []

    @function_tool
    async def record() -> str:
        calls.append("Recorded")
        return "ok"

    class FailAfterTool(RunHooks[Any]):
        async def on_tool_end(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("after action")

    model = ScriptedModel(
        [
            ModelStep(checkpoint_reason="first"),
            [get_function_tool_call("record", "{}", "call_1")],
            [get_text_message("Done")],
        ]
    )
    agent = Agent(name="Worker", model=model, tools=[record])
    state = (await Runner.run(agent, "Check")).to_state()
    state.add_input("Blocked")
    with pytest.raises(InputGuardrailTripwireTriggered):
        await Runner.run(agent, state, run_config=RunConfig(input_guardrails=[reject]))
    state.clear_pending_input()
    state.add_input("Continue")
    failed = Runner.run_streamed(agent, state, hooks=FailAfterTool())
    with pytest.raises(UserError, match="after action"):
        async for _ in failed.stream_events():
            pass
    restored = await RunState.from_string(agent, failed.to_state().to_string())
    result = await Runner.run(agent, restored)
    assert calls == ["Recorded"]
    assert [item["type"] for item in result.to_input_list() if item.get("call_id") == "call_1"] == [
        "function_call",
        "function_call_output",
    ]


@pytest.mark.asyncio
async def test_late_input_tripwire_prevents_a_checkpoint_at_the_turn_limit() -> None:
    release = asyncio.Event()

    @input_guardrail(run_in_parallel=True)
    async def reject(
        context: RunContextWrapper[Any], agent: Agent[Any], input: Any
    ) -> GuardrailFunctionOutput:
        await release.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    model = ScriptedModel(
        [ModelStep(output=[get_text_message("Working")], checkpoint_reason="pause")]
    )
    agent = Agent(name="Worker", model=model, input_guardrails=[reject])
    result = Runner.run_streamed(agent, "Check", max_turns=1)
    try:
        with pytest.raises(InputGuardrailTripwireTriggered):
            async for event in result.stream_events():
                if event.type == "run_item_stream_event":
                    # Finish the input check after the runner has handled this turn's events.
                    asyncio.get_running_loop().call_later(0, release.set)
        assert result.checkpoint_reason is None
        assert result.to_state().checkpoint_reason is None
    finally:
        release.set()


@pytest.mark.asyncio
async def test_conversations_rejects_timing_history_before_the_first_batch() -> None:
    requests: list[httpx2.Request] = []

    async def reject(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(400, json={"error": {"message": "unexpected write"}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(reject)) as http:
        client = AsyncOpenAI(api_key="offline", http_client=http, max_retries=0)
        session = OpenAIConversationsSession(conversation_id="conv_1", openai_client=client)
        items: list[TResponseInputItem] = [{"role": "user", "content": "task"} for _ in range(20)]
        items.append(
            {
                "id": "time_1",
                "type": "current_time_reminder",
                "current_time": "2026-12-14T12:00:00Z",
            }
        )
        with pytest.raises(UserError, match="Conversations"):
            await session.add_items(items)
    assert not requests


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "mode", ["native", "hook", "disabled", "hook_off", "llm_hook", "llm_update"]
)
async def test_conversations_checks_settings_before_calling_the_model(
    stream: bool, mode: str
) -> None:
    requests: list[str] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request.method)
        return httpx2.Response(200, json={"object": "list", "data": [], "has_more": False})

    class ChangeMode(AgentHooks[Any]):
        async def on_start(self, context: AgentHookContext[Any], agent: Agent[Any]) -> None:
            agent.model_settings = ModelSettings(
                reasoning=Reasoning.model_validate(_NATIVE) if mode == "hook" else None
            )

        async def on_llm_start(
            self,
            context: RunContextWrapper[Any],
            agent: Agent[Any],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            if mode == "llm_hook":
                agent.model_settings.reasoning = Reasoning.model_validate(_NATIVE)
            elif mode == "llm_update":
                input_items.append(_update())

    model = ScriptedModel([[get_text_message("Done")]])
    settings = ModelSettings(
        reasoning=Reasoning.model_validate(_NATIVE)
        if mode in {"native", "disabled", "hook_off"}
        else None
    )
    agent = Agent(
        name="Worker",
        model=model,
        model_settings=settings,
        hooks=ChangeMode() if mode.startswith(("hook", "llm_")) else None,
    )
    async with _mock_client(handler) as client:
        session = OpenAIConversationsSession(conversation_id="conv_1", openai_client=client)
        if mode in {"disabled", "hook_off"}:
            config = (
                RunConfig(model_settings=ModelSettings(reasoning=Reasoning(effort="low")))
                if mode == "disabled"
                else None
            )
            result = await _run(agent, "Check", stream, session=session, run_config=config)
            assert result.final_output == "Done" and len(model.calls) == 1
        else:
            with pytest.raises(UserError, match="Conversations"):
                await _run(agent, "Check", stream, session=session)
            assert not model.calls
            if mode == "native":
                assert not requests


@pytest.mark.asyncio
@pytest.mark.parametrize("stream, snapshot", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("approval", [False, True])
@pytest.mark.parametrize("source", ["session", "pending", "cleared"])
async def test_rejected_renewal_preserves_the_last_turn(
    stream: bool, snapshot: bool, approval: bool, source: str
) -> None:
    actions: list[str] = []

    @function_tool(needs_approval=True)
    async def record() -> str:
        actions.append("record")
        return "ok"

    @output_guardrail
    def check(
        context: RunContextWrapper[Any], agent: Agent[Any], output: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    class Renew(AgentHooks[Any]):
        async def on_llm_start(
            self,
            context: RunContextWrapper[Any],
            agent: Agent[Any],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            input_items.append(_update())

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"object": "list", "data": [], "has_more": False})

    first = (
        ModelStep(output=[get_function_tool_call("record", "{}", "work")])
        if approval
        else ModelStep(checkpoint_reason="pause")
    )
    model = ScriptedModel([first, [get_text_message("Done")]])
    server = source != "session"
    agent = Agent(
        name="Worker", model=model, tools=[record], output_guardrails=[] if server else [check]
    )
    async with _mock_client(handler) as client:
        session = (
            None
            if server
            else OpenAIConversationsSession(conversation_id="conv_1", openai_client=client)
        )
        paused = await Runner.run(
            agent,
            "Continue",
            session=session,
            conversation_id="conv_1" if server else None,
            max_turns=2,
        )
        state = paused.to_state()
        message: TResponseInputItem = {"role": "user", "content": "Continue"}
        if server:
            # Only the new occurrence is provisional. Keep the earlier, identical input.
            state.add_input("Continue")
        if approval:
            state.approve(paused.interruptions[0])
        agent.hooks = Renew()
        retry = state
        if stream:
            result = Runner.run_streamed(agent, state, session=session)
            with pytest.raises(UserError, match="Conversations"):
                async for _ in result.stream_events():
                    pass
            if snapshot:
                retry = result.to_state()
                assert retry.has_remaining_turns
        else:
            with pytest.raises(UserError, match="Conversations"):
                await Runner.run(agent, state, session=session)
        assert len(model.calls) == 1 and state.has_remaining_turns
        assert actions == (["record"] if approval else [])

        agent.hooks = None
        restored = await RunState.from_string(agent, retry.to_string())
        if server:
            assert restored.pending_input == [message]
        if source == "cleared":
            restored.clear_pending_input()
        done = await _run(agent, restored, not stream, session=session)
        assert done.final_output == "Done" and len(model.calls) == 2
        if server:
            admitted = int(source == "pending")
            assert model.calls[-1].input.count(message) == admitted
            assert done.to_input_list().count(message) == 1 + admitted
        assert not done.to_state().has_remaining_turns
        assert actions == (["record"] if approval else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("arrival", ["held output", "session input", "server input"])
@pytest.mark.parametrize("live", [False, True])
async def test_resume_admits_only_the_checked_input(stream: bool, arrival: str, live: bool) -> None:
    from agents import RunInputQueue

    class Session(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            marker = "Working" if arrival == "held output" else "Continue"
            if marker in str(items):
                state.add_input("Blocked")
            await super().add_items(items)

    @input_guardrail
    def check(
        context: RunContextWrapper[Any], agent: Agent[Any], data: Any
    ) -> GuardrailFunctionOutput:
        if arrival == "server input" and "Continue" in str(data):
            state.add_input("Blocked")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered="Blocked" in str(data))

    server = arrival == "server input"
    session = None if server else Session()
    model = ScriptedModel(
        [
            ModelStep(
                output=[get_text_message("Working")], checkpoint_reason="pause", response_id="a"
            ),
            ModelStep(checkpoint_reason="pause", response_id="b"),
        ]
    )
    agent = Agent(
        name="Worker",
        model=model,
        input_guardrails=[check],
        output_guardrails=[] if server else [_allow_output],
        tool_use_behavior="stop_on_first_tool",
    )
    state = (
        await Runner.run(agent, "Start", session=session, auto_previous_response_id=server)
    ).to_state()
    updates = RunInputQueue() if live else None
    if arrival != "held output":
        (updates or state).add_input("Continue")
    result = await _run(
        agent, state, stream, session=session, run_config=RunConfig(input_queue=updates)
    )
    assert "Blocked" not in str(model.calls[-1].input)
    if session is not None:
        assert "Blocked" not in str(await session.get_items())
    restored = await RunState.from_string(agent, result.to_state().to_string())
    assert restored.pending_input == [{"role": "user", "content": "Blocked"}]
    with pytest.raises(InputGuardrailTripwireTriggered):
        await _run(agent, restored, not stream, session=session)
    assert len(model.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_cancelled_renewal_append_is_saved_once_across_workers(stream: bool) -> None:
    from agents import SQLiteSession

    class Session(SQLiteSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if items == [_update()]:
                state.add_input("Later")
                asyncio.get_running_loop().call_soon(running.cancel)
            await super().add_items(items)

    model = ScriptedModel(
        [ModelStep(checkpoint_reason="reasoning_deadline_exceeded"), [get_text_message("Done")]]
    )
    agent = Agent(name="Worker", model=model)
    session = Session("cancel-renewal")
    try:
        state = (await Runner.run(agent, "Task", session=session, max_turns=2)).to_state()
        state.add_input([_update()])
        running: RunResultStreaming | asyncio.Task[RunResult]
        if stream:
            running = Runner.run_streamed(agent, state, session=session)
            async for _ in running.stream_events():
                pass
            state = running.to_state()
        else:
            running = asyncio.create_task(Runner.run(agent, state, session=session))
            with pytest.raises(asyncio.CancelledError):
                await running
        restored = await RunState.from_string(agent, state.to_string())
        assert len(model.calls) == 1 and restored.has_remaining_turns
        assert (await session.get_items()).count(_update()) == 1
        assert restored.pending_input == [{"role": "user", "content": "Later"}]
        result = await _run(agent, restored, not stream, session=session)
        assert result.final_output == "Done" and len(model.calls) == 2
        assert model.calls[-1].input.count(_update()) == 1
        assert (await session.get_items()).count(_update()) == 1
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_checkpoint_isolates_message_parts_before_and_after_admission(stream: bool) -> None:
    from copy import deepcopy

    class Session(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            await super().add_items(deepcopy(items))
            if "Allowed" in str(items):
                cast(Any, items[0])["content"][0]["text"] = "Unchecked"

    session = Session()
    model = ScriptedModel([ModelStep(checkpoint_reason="pause")] * 3)
    agent = Agent(name="Worker", model=model)
    state = (await Runner.run(agent, "Start", session=session)).to_state()
    message: TResponseInputItem = {
        "role": "user",
        "content": [{"type": "input_text", "text": "Allowed"}],
    }
    state.add_input([message])
    saved = state.to_json()
    restored = await RunState.from_json(agent, saved)
    saved["pending_input"][0]["content"][0]["text"] = "Unchecked"
    assert state.pending_input == restored.pending_input == [message]
    admitted = (await _run(agent, restored, stream, session=session)).to_state()
    assert model.calls[-1].input[-1] == message
    saved = admitted.to_json()
    restored = await RunState.from_json(agent, saved)
    saved["generated_items"][-1]["raw_item"]["content"][0]["text"] = "Unchecked"
    assert admitted.to_json()["generated_items"][-1]["raw_item"] == message
    await _run(agent, restored, not stream, session=session)
    assert model.calls[-1].input[-1] == message
    assert (await session.get_items()).count(message) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reject_first", [None, "tripwire", "withdraw"])
async def test_session_saves_a_held_checkpoint_once_after_resume(
    stream: bool, reject_first: str | None
) -> None:
    @output_guardrail
    def check(
        context: RunContextWrapper[Any], agent: Agent[Any], output: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = ScriptedModel(
        [
            ModelStep(output=[get_text_message("Working")], checkpoint_reason="yield"),
            [get_text_message("Done")],
        ]
    )
    agent = Agent(
        name="Worker",
        model=model,
        output_guardrails=[check],
        tool_use_behavior="stop_on_first_tool",
    )
    session = SimpleListSession()
    paused = await _run(agent, "Check", stream, session=session)
    assert paused.checkpoint_reason == "yield"
    assert len(await session.get_items()) == 1
    state = await RunState.from_string(agent, paused.to_state().to_string())
    state.add_input("Continue")
    if reject_first:

        @input_guardrail(run_in_parallel=False)
        def reject(
            context: RunContextWrapper[Any], agent: Agent[Any], input: Any
        ) -> GuardrailFunctionOutput:
            if reject_first == "withdraw":
                state.clear_pending_input()
                state.add_input("Replacement")
            return GuardrailFunctionOutput(
                output_info=None, tripwire_triggered=reject_first == "tripwire"
            )

        with pytest.raises(
            UserError if reject_first == "withdraw" else InputGuardrailTripwireTriggered
        ):
            await _run(
                agent,
                state,
                not stream,
                session=session,
                run_config=RunConfig(input_guardrails=[reject]),
            )
        assert len(model.calls) == 1
        assert [item.get("role") for item in await session.get_items()] == ["user"]
        state = await RunState.from_string(agent, state.to_string())
        assert state.to_json()["pending_session_write"]["held"]
    done = await _run(agent, state, not stream, session=session)
    assert done.final_output == "Done"
    assert [item.get("role") for item in await session.get_items()] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("outcome", ["exhausted", "fallback", "blocked"])
async def test_exhausted_turns_do_not_publish_a_held_checkpoint(stream: bool, outcome: str) -> None:
    @output_guardrail
    def check(
        context: RunContextWrapper[Any], agent: Agent[Any], output: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=outcome == "blocked")

    model = ScriptedModel(
        [ModelStep(output=[get_text_message("Held text")], checkpoint_reason="yield")]
    )
    agent = Agent(
        name="Worker",
        model=model,
        output_guardrails=[check],
        tool_use_behavior="stop_on_first_tool",
    )
    session = SimpleListSession()
    paused = await _run(agent, "Check", not stream, session=session, max_turns=1)
    state = await RunState.from_string(agent, paused.to_state().to_string())
    handlers: RunErrorHandlers[Any] = {"max_turns": lambda _: "Fallback"}
    if outcome == "exhausted":
        with pytest.raises(MaxTurnsExceeded):
            await _run(agent, state, stream, session=session)
        assert "pending_session_write" in state.to_json()
    elif outcome == "blocked":
        with pytest.raises(OutputGuardrailTripwireTriggered):
            await _run(agent, state, stream, session=session, error_handlers=handlers)
    else:
        done = await _run(agent, state, stream, session=session, error_handlers=handlers)
        assert done.final_output == "Fallback"
        assert done.checkpoint_reason is None and done.to_state().checkpoint_reason is None
        restored = await RunState.from_string(agent, done.to_state().to_string())
        assert restored.checkpoint_reason is None
    history = await session.get_items()
    assert len(model.calls) == 1 and "Held text" not in str(history)
    assert len(history) == (2 if outcome == "fallback" else 1)
    if outcome == "fallback":
        assert "Fallback" in str(history[-1])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("direct", [False, True], ids=["session", "conversation_id"])
@pytest.mark.parametrize(
    "mode",
    [
        "native",
        "implicit_native",
        "hook_on",
        "hook_off",
        "ordinary",
        "discovery",
        "tool_start",
    ],
)
async def test_conversations_validates_current_settings_without_reordering_approval(
    stream: bool, direct: bool, mode: str
) -> None:
    actions: list[str] = []
    starts: list[str] = []
    selections: list[str | None] = []
    native = ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))
    resuming = False

    def enabled(*_: Any) -> bool:
        actions.append("enabled")
        if resuming and mode == "discovery":
            config.model_settings = ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))
        return True

    @function_tool(needs_approval=True, is_enabled=enabled)
    async def check() -> str:
        actions.append("tool")
        return "ok"

    class Adapter(ScriptedModel):
        def get_default_model_settings(self) -> ModelSettings:
            if mode == "implicit_native":
                return native
            return ModelSettings()

    model = Adapter([[get_function_tool_call("check", "{}", "call_1")], [get_text_message("Done")]])

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> ScriptedModel:
            selections.append(model_name)
            actions.append("select")
            return model

    class ChangeMode(AgentHooks[Any]):
        async def on_start(self, context: AgentHookContext[Any], agent: Agent[Any]) -> None:
            starts.append(agent.name)
            actions.append("start")
            agent.model_settings = native if mode == "hook_on" else ModelSettings()

        async def on_tool_start(
            self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Any
        ) -> None:
            if mode == "tool_start":
                config.model_settings = ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))

    async def handler(request: httpx2.Request) -> httpx2.Response:
        actions.append(request.method)
        return httpx2.Response(200, json={"object": "list", "data": [], "has_more": False})

    agent = Agent(name="Worker", model=model, tools=[check])
    paused = await _run(agent, "Check", not stream, conversation_id="conv_1" if direct else None)
    state = await RunState.from_string(agent, paused.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    config = RunConfig(model_provider=Provider())
    resuming = True
    hooks: RunHooks[Any] | None = None
    if mode == "native":
        config.model_settings = native
        hooks = RunHooks()
    elif mode.startswith("hook") or mode == "tool_start":
        agent.hooks = ChangeMode()
        agent.model_settings = native if mode == "hook_off" else ModelSettings()
    else:
        agent.model = "provider/worker"

    async with _mock_client(handler) as client:
        session = (
            None
            if direct
            else OpenAIConversationsSession(conversation_id="conv_1", openai_client=client)
        )
        actions.clear()
        if mode == "ordinary":
            done = await _run(agent, state, stream, session=session, run_config=config, hooks=hooks)
            assert done.final_output == "Done" and actions.count("tool") == 1
            if direct:
                assert model.calls[-1].conversation_id == "conv_1"
            assert selections == ["provider/worker"]
            assert actions.index("tool") < actions.index("select")
        else:
            with pytest.raises(UserError, match="Conversations"):
                await _run(agent, state, stream, session=session, run_config=config, hooks=hooks)
            if mode in {"implicit_native", "hook_on"}:
                # The next request's hook and provider cannot run before the approved call.
                event = "start" if mode == "hook_on" else "select"
                assert actions.count("tool") == 1 and actions.index("tool") < actions.index(event)
            else:
                # Explicit incompatible settings or discovery changes block the call itself.
                if mode == "tool_start":
                    assert "tool" not in actions
                else:
                    assert actions == (["enabled"] if mode == "discovery" else [])
            assert len(model.calls) == 1
        assert starts == (["Worker"] if mode == "hook_on" else [])


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_conversations_allows_saved_format_echo_before_approved_tool(stream: bool) -> None:
    actions: list[str] = []
    requests: list[dict[str, Any]] = []

    @function_tool(needs_approval=True)
    async def check() -> str:
        actions.append("tool")
        return "ok"

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            call = get_response_obj(
                [get_function_tool_call("check", "{}", "call_1")], "resp_first"
            ).model_dump()
            call["output"][:0] = [
                {"type": "compaction", "id": "cmp", "encrypted_content": "summary"},
                {"type": "configuration_update", "id": "cu", "text": {"format": {"type": "text"}}},
            ]
            return _reply(request, dict(call, status="completed"))
        final = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
        return _reply(request, dict(final, status="completed"))

    async with _mock_client(handler) as client:
        agent = Agent(name="Worker", model=OpenAIResponsesModel("offline", client), tools=[check])
        paused = await _run(agent, "Check", not stream, conversation_id="conv_1")
        state = await RunState.from_string(agent, paused.to_state().to_string())
        state.approve(state.get_interruptions()[0])
        done = await _run(agent, state, stream)

    assert done.final_output == "Done" and actions == ["tool"]
    assert [body["conversation"] for body in requests] == ["conv_1", "conv_1"]
    assert [item["type"] for item in requests[-1]["input"]] == ["function_call_output"]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_conversations_rejects_saved_timing_before_approved_tool(stream: bool) -> None:
    actions: list[str] = []

    @function_tool(needs_approval=True)
    async def check() -> str:
        actions.append("tool")
        return "ok"

    async def handler(request: httpx2.Request) -> httpx2.Response:
        actions.append(request.url.path)
        if "conversations" in request.url.path:
            return httpx2.Response(200, json={"object": "list", "data": [], "has_more": False})
        call = get_response_obj(
            [get_function_tool_call("check", "{}", "call_1")], "resp_first"
        ).model_dump()
        call.update(status="completed")
        call["output"].insert(0, _expired()["output"][0])
        return _reply(request, call)

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            tools=[check],
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
        )
        paused = await _run(agent, "Check", not stream)
        state = await RunState.from_string(agent, paused.to_state().to_string())
        state.approve(state.get_interruptions()[0])
        session = OpenAIConversationsSession(conversation_id="conv_1", openai_client=client)
        config = RunConfig(model_settings=ModelSettings(reasoning=Reasoning(effort="low")))
        with pytest.raises(UserError, match="Conversations"):
            await _run(agent, state, stream, session=session, run_config=config)
        assert actions == ["/v1/responses"]


@pytest.mark.asyncio
async def test_released_provider_input_can_resume() -> None:
    # v0.29.0 with openai 3.67.0 saved this run at its second tool approval.
    @function_tool(needs_approval=True)
    def check() -> str:
        return "ok"

    model = ScriptedModel([[get_text_message("Done")]])
    agent = Agent(name="Worker", model=model, tools=[check])
    fixture = Path(__file__).parent / "fixtures" / "v0_29_0_provider_input.json"
    saved = json.loads(fixture.read_text(encoding="utf-8"))
    assert saved["$schemaVersion"] == "1.26"
    state = await RunState.from_json(agent, saved)
    assert state.pending_input == [_update()]
    assert state.to_json()["$schemaVersion"] == "1.29"
    state = await RunState.from_string(agent, state.to_string())
    state.approve(state.get_interruptions()[0])
    assert (await Runner.run(agent, state)).final_output == "Done"
    deadline, reminder = _expired()["output"][:2]
    for item in (reminder, deadline, _update()):
        assert model.calls[0].input.count(item) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_checkpoint_with_timing_input_requires_a_capable_reader(pending: bool) -> None:
    model = ScriptedModel([ModelStep(checkpoint_reason="pause"), [get_text_message("Done")]])
    agent = Agent(name="Worker", model=model)
    item = _expired()["output"][1]
    paused = await Runner.run(agent, "Check" if pending else [item])
    state = paused.to_state()
    if pending:
        state.add_input([_update()])
    saved = state.to_string()
    decoded = json.loads(saved)
    assert decoded["$schemaVersion"] == "1.29"
    decoded["$schemaVersion"] = "1.26"
    decoded.pop("mcp_approval_agents")
    with pytest.raises(UserError, match="provider items require"):
        await RunState.from_string(agent, json.dumps(decoded))
    done = await Runner.run(agent, await RunState.from_string(agent, saved))
    assert done.final_output == "Done"
    expected = {"type": "configuration_update", "reasoning": _NATIVE} if pending else item
    assert expected in model.calls[-1].input


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_checkpoint_cannot_execute_a_pending_action(stream: bool) -> None:
    calls: list[str] = []

    @function_tool
    async def change() -> str:
        calls.append("change")
        return "changed"

    model = ScriptedModel(
        [ModelStep(output=[get_function_tool_call("change", "{}")], checkpoint_reason="yield")]
    )
    with pytest.raises(ModelBehaviorError, match="pending actions"):
        await _run(Agent(name="Worker", model=model, tools=[change]), "Check", stream)
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_child_checkpoint_is_never_extracted_as_a_tool_answer(stream: bool) -> None:
    child = Agent(
        name="Child",
        model=ScriptedModel(
            [ModelStep(output=[get_text_message("Checking")], checkpoint_reason="yield")]
        ),
    )
    parent_model = ScriptedModel([[get_function_tool_call("child", '{"input":"Check"}')]])
    parent = Agent(name="Parent", model=parent_model, tools=[child.as_tool("child", "Check")])
    with pytest.raises(UserError, match="top-level agent"):
        await _run(parent, "Check", stream)
    assert len(parent_model.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "source",
    ["agent", "inherited", "tool", "hook", "llm_hook", "update", "args", "body", "update_body"],
)
async def test_agent_tool_rejects_persistent_reasoning_before_child_work(
    stream: bool, source: str
) -> None:
    actions: list[str] = []

    class ParentHooks(RunHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            actions.append("dispatch")

    @function_tool
    async def record() -> str:
        actions.append("record")
        return "done"

    class Hooks(AgentHooks[Any]):
        async def on_start(self, context: AgentHookContext[Any], agent: Agent[Any]) -> None:
            actions.append("start")
            if source == "hook":
                agent.model_settings = ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))

        async def on_llm_start(
            self,
            context: RunContextWrapper[Any],
            agent: Agent[Any],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            if source == "llm_hook":
                agent.model_settings.reasoning = Reasoning.model_validate(_NATIVE)
            elif source == "update":
                input_items.append(_update())

    child_model = ScriptedModel(
        [[get_function_tool_call("record", "{}", "work")], ModelStep(checkpoint_reason=_EXPIRY)]
    )
    settings = ModelSettings(
        reasoning=Reasoning.model_validate(_NATIVE) if source == "agent" else None
    )
    if source == "args":
        settings.extra_args = {"reasoning": _NATIVE}
    elif source == "body":
        settings.extra_body = {"reasoning": _NATIVE}
    elif source == "update_body":
        settings.extra_args = {"extra_body": {"input": [_update()]}}
    child = Agent(
        name="Child",
        model=child_model,
        model_settings=settings,
        hooks=Hooks(),
        tools=[record],
    )
    config = RunConfig(model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)))
    tool = child.as_tool(
        "child",
        "Check",
        needs_approval=True,
        on_stream=(lambda event: None) if stream else None,
        run_config=RunConfig(
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))
        )
        if source == "tool"
        else None,
    )
    parent_model = ScriptedModel([[get_function_tool_call("child", '{"input":"Check"}', "child")]])
    parent = Agent(name="Parent", model=parent_model, tools=[tool])
    first = await _run(parent, "Check", stream)
    saved = first.to_state()
    saved.approve(first.interruptions[0])
    state = await RunState.from_string(parent, saved.to_string())
    with pytest.raises(UserError, match="top-level agent"):
        await _run(
            parent,
            state,
            stream,
            hooks=ParentHooks(),
            run_config=config if source == "inherited" else None,
        )
    assert not child_model.calls and len(parent_model.calls) == 1
    restored = await RunState.from_string(parent, state.to_string())
    blocked = restored.get_blocked_tool_approval_call_id(restored.get_interruptions()[0])
    if source in {"hook", "llm_hook", "update"}:
        child.model_settings = ModelSettings()
        assert blocked == "child"
        with pytest.raises(ModelBehaviorError, match="already executed"):
            await _run(parent, restored, not stream, hooks=ParentHooks())
        assert actions == ["dispatch", "start"] and not child_model.calls
    else:
        assert actions == [] and blocked is None
        if source == "agent":
            child.model_settings = ModelSettings()
            child.model = ScriptedModel([[get_text_message("Done")]])
            parent_model.enqueue([get_text_message("Final")])
            assert (await _run(parent, restored, not stream)).final_output == "Final"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_typed_request_overrides_cannot_enable_a_deadline() -> None:
    from openai.types.responses import ResponseConfigurationUpdateItem

    update = ResponseConfigurationUpdateItem.model_validate(dict(_update(), id="cu"))
    async with _mock_client(lambda _: pytest.fail("Sent an unconfigured deadline")) as client:
        worker = Agent(name="Worker", model=OpenAIResponsesModel("offline", client))
        for settings in (
            ModelSettings(extra_args={"reasoning": update.reasoning}),
            ModelSettings(extra_body={"input": [update]}),
        ):
            with pytest.raises(UserError, match="ModelSettings"):
                await Runner.run(worker, "Check", run_config=RunConfig(model_settings=settings))


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_earlier_model_renewal_blocks_a_restored_approval(
    stream: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    @function_tool(needs_approval=True)
    def write() -> str:
        pytest.fail("An earlier model renewal must invalidate this approval.")

    progress = get_response_obj([get_text_message("Working")], "progress").model_dump()
    progress["output"].append(dict(_update(), id="cu"))
    call = get_response_obj([get_function_tool_call("write", "{}", "call")], "work").model_dump()
    replies = iter([dict(progress, end_turn=False), call])

    async with _mock_client(lambda r: _reply(r, dict(next(replies), status="completed"))) as client:
        worker = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
            tools=[write],
        )
        with monkeypatch.context() as earlier:
            earlier.setattr(
                "agents.run_internal.turn_resolution.validate_provider_output", lambda _: None
            )
            paused = await Runner.run(worker, "Check", max_turns=3)
        state = await RunState.from_string(worker, paused.to_state().to_string())
        state.approve(state.get_interruptions()[0])
        with pytest.raises(ModelBehaviorError, match="renew"):
            await _run(worker, state, stream)
        assert state.has_remaining_turns


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_saved_input_cannot_enable_a_reasoning_deadline(stream: bool) -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        reply = get_response_obj([get_text_message("Done")]).model_dump()
        return _reply(request, dict(reply, status="completed"))

    async with _mock_client(handler) as client:
        worker = Agent(name="Worker", model=OpenAIResponsesModel("offline", client))
        session = SimpleListSession(history=[_update()])
        with pytest.raises(UserError, match="ModelSettings"):
            await _run(worker, "Check", stream, session=session)

        agent = worker.clone(model=ScriptedModel([ModelStep(checkpoint_reason="pause")]))
        state = (await Runner.run(agent, "Check", max_turns=2)).to_state()
        state.add_input([_update()])
        restored = await RunState.from_string(worker, state.to_string())
        with pytest.raises(UserError, match="ModelSettings"):
            await _run(worker, restored, stream)
        assert not requests and restored.has_remaining_turns

        worker.model_settings.reasoning = Reasoning.model_validate(_NATIVE)
        retry = await RunState.from_string(worker, restored.to_string())
        done = await _run(worker, retry, not stream)
        assert done.final_output == "Done" and not done.to_state().has_remaining_turns
        assert len(requests) == 1 and requests[0]["input"].count(_update()) == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case", ["unconfigured", "configured", "unknown_tool", "effort", "stale", "mixed", "unpaired"]
)
async def test_model_output_cannot_change_reasoning(stream: bool, case: str) -> None:
    requests = 0

    class Hooks(RunHooks):
        async def on_llm_end(self, *args: Any, **kwargs: Any) -> None:
            pytest.fail("A model-issued reasoning update must not reach a response hook.")

    @function_tool
    def write() -> str:
        pytest.fail("The runner must reject the entire response before executing a tool.")

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal requests
        requests += 1
        tool = "unknown" if case == "unknown_tool" else "write"
        reply = get_response_obj([get_function_tool_call(tool, "{}", "call")]).model_dump()
        reasoning = _NATIVE
        if case in {"effort", "stale", "mixed", "unpaired"}:
            reasoning = {"effort": "high", **(_NATIVE if case == "mixed" else {})}
            if case != "unpaired":
                reply["output"].append(
                    {"type": "compaction", "id": "cmp", "encrypted_content": "summary"}
                )
        reply["output"].append({"type": "configuration_update", "id": "cu", "reasoning": reasoning})
        return _reply(request, dict(reply, status="completed"), split_update=stream)

    async with _mock_client(handler) as client:
        agent = Agent(name="Worker", model=OpenAIResponsesModel("offline", client), tools=[write])
        if case == "configured":
            agent.model_settings.reasoning = Reasoning.model_validate(_NATIVE)
        items: list[TResponseInputItem] = [{"role": "user", "content": "Check"}]
        if case == "effort":
            agent.model_settings.reasoning = Reasoning(effort="high")
        if case in {"stale", "mixed", "unpaired"}:
            items.append({"type": "configuration_update", "reasoning": {"effort": "high"}})
        if case == "stale":
            items.append({"type": "configuration_update", "reasoning": {"effort": "low"}})
        with pytest.raises(ModelBehaviorError, match="reasoning") as failed:
            await _run(agent, items, stream, hooks=Hooks())
        assert requests == 1
        assert failed.value.run_data is not None
        assert failed.value.run_data.context_wrapper.usage.requests == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stream,split",
    [(False, False), (True, False), (True, True)],
    ids=["complete", "stream", "split"],
)
@pytest.mark.parametrize("parked", [False, True], ids=["fresh", "saved-approval"])
async def test_agent_tool_rejects_a_returned_deadline_before_running_a_tool(
    stream: bool, split: bool, parked: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    actions: list[str] = []

    @function_tool(needs_approval=parked)
    def record() -> str:
        actions.append("record")
        return "ok"

    call = get_response_obj([get_function_tool_call("record", "{}", "work")]).model_dump(
        exclude_none=True
    )
    # The update follows the call. Validate the whole response before acting on either item.
    deadline = dict(call, output=[*call["output"], dict(_update(), id="cu")])
    format_update = {
        "type": "configuration_update",
        "id": "cu",
        "text": {"format": {"type": "text"}},
    }
    ordinary = dict(call, output=[*call["output"], format_update])
    final = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
    responses = iter(
        [deadline, ordinary, final] if parked else [deadline, deadline, ordinary, final]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        return _reply(request, dict(next(responses), status="completed"), split_update=split)

    async with _mock_client(handler) as client:
        child = Agent(name="Child", model=OpenAIResponsesModel("offline", client), tools=[record])
        parent = Agent(
            name="Parent",
            model=ScriptedModel(
                [[get_function_tool_call("child", '{"input":"Check"}')], [get_text_message("Done")]]
            ),
            tools=[
                child.as_tool(
                    "child",
                    "Check",
                    needs_approval=True,
                    on_stream=(lambda _: None) if stream else None,
                )
            ],
        )

        async def approve(task: str | RunState[Any]) -> str:
            state = (await _run(parent, task, stream)).to_state()
            state.approve(state.get_interruptions()[0])
            return state.to_string()

        outer = saved = await approve("Start")
        if parked:
            # An earlier worker could save this update with an approval for the child's tool.
            with monkeypatch.context() as earlier:
                earlier.setattr(
                    "agents.run_internal.turn_resolution.validate_provider_output", lambda _: None
                )
                saved = await approve(await RunState.from_string(parent, outer))
        for _ in range(2):
            with pytest.raises(UserError, match="top-level agent"):
                await _run(parent, await RunState.from_string(parent, saved), stream)
        assert not actions

        if parked:
            outer = await approve(await RunState.from_string(parent, outer))
        done = await _run(parent, await RunState.from_string(parent, outer), stream)
        assert done.final_output == "Done" and actions == ["record"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("kind", ["mcp", "shell", "custom", "patch", "shell_policy"])
async def test_agent_tool_checks_settings_before_approval_callback(stream: bool, kind: str) -> None:
    approvals: list[str] = []
    policy_calls: list[str] = []
    actions: list[str] = []
    editor = RecordingEditor()
    persistent = ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))

    def approve(request: MCPToolApprovalRequest) -> MCPToolApprovalFunctionResult:
        approvals.append(request.data.id)
        return {"approve": True}

    def approve_local(*_: Any) -> Any:
        approvals.append("order")
        return {"approve": True}

    def run_local(*_: Any) -> str:
        actions.append("execute")
        return "placed"

    def needs_approval(*_: Any) -> bool:
        policy_calls.append("check")
        if kind == "shell_policy":
            child.model_settings = persistent
        return True

    class Hooks(AgentHooks[Any]):
        async def on_llm_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
        ) -> None:
            if kind != "shell_policy":
                agent.model_settings = persistent

    tool: Any
    request: Any
    if kind == "mcp":
        tool = HostedMCPTool(
            tool_config={
                "type": "mcp",
                "server_label": "orders",
                "server_url": "https://orders.test/mcp",
            },
            on_approval_request=approve,
        )
        request = McpApprovalRequest(
            type="mcp_approval_request",
            id="order",
            name="place_order",
            arguments="{}",
            server_label="orders",
        )
    elif kind == "custom":
        tool = CustomTool(
            name="order",
            description="Place order",
            on_invoke_tool=run_local,
            needs_approval=True,
            on_approval=approve_local,
        )
        request = ResponseCustomToolCall(
            type="custom_tool_call", name="order", call_id="order", input="check"
        )
    elif kind == "patch":
        tool = ApplyPatchTool(editor=editor, needs_approval=True, on_approval=approve_local)
        request = dict(make_apply_patch_dict("order"), id="patch", status="completed")
    else:
        tool = ShellTool(
            executor=run_local, needs_approval=needs_approval, on_approval=approve_local
        )
        request = make_shell_call("order", status="completed")
    step = get_exact_output_stream_step([request]) if stream else ModelStep(output=[request])
    model = ScriptedModel([step, step, step, [get_text_message("Placed")]])
    child = Agent(name="Child", model=model, tools=[tool], hooks=Hooks())
    config = RunConfig()
    parent = Agent(
        name="Parent",
        model=ScriptedModel(
            [
                [get_function_tool_call("child", '{"input":"Place order"}')],
                [get_text_message("Done")],
            ]
        ),
        tools=[
            child.as_tool(
                "child",
                "Place order",
                needs_approval=True,
                run_config=config,
                on_stream=(lambda _: None) if stream else None,
            )
        ],
    )
    state = (await _run(parent, "Start", stream)).to_state()
    state.approve(state.get_interruptions()[0])
    saved = state.to_string()
    for _ in range(2):
        child.model_settings = ModelSettings()
        with pytest.raises(UserError, match="top-level agent"):
            await _run(parent, await RunState.from_string(parent, saved), stream)
    assert len(model.calls) == 2 and not approvals and not actions and not editor.operations
    assert len(policy_calls) == (2 if kind == "shell_policy" else 0)

    config.model_settings = ModelSettings(reasoning={})
    result = await _run(parent, await RunState.from_string(parent, saved), stream)
    assert result.final_output == "Done" and approvals == ["order"]
    assert len(actions) + len(editor.operations) == (0 if kind == "mcp" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("destination", ["known", "saved", "dynamic"])
async def test_agent_tool_checks_handoff_target_on_retry(stream: bool, destination: str) -> None:
    dynamic = destination == "dynamic"
    actions: list[str] = []
    callbacks: list[str] = []
    transfers: list[str] = []

    async def on_handoff(context: RunContextWrapper[Any]) -> None:
        callbacks.append("called")

    async def resolve(context: RunContextWrapper[Any], arguments: str) -> Agent[Any]:
        callbacks.append("resolved")
        return target

    class Hooks(AgentHooks[Any]):
        async def on_handoff(
            self, context: RunContextWrapper[Any], agent: Agent[Any], source: Agent[Any]
        ) -> None:
            transfers.append(agent.name)

    target_model = ScriptedModel([[get_text_message("checked")]])
    target = Agent(
        name="Target",
        model=target_model,
        model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
    )
    transfer = (
        Handoff("transfer", "Choose a destination", {}, resolve, "Target")
        if dynamic
        else handoff(target, on_handoff=on_handoff)
    )
    transfer.failure_error_function = lambda ctx, err: "retry"

    @function_tool(needs_approval=destination == "saved")
    def record() -> str:
        actions.append("record")
        return "ok"

    calls = [get_function_tool_call(transfer.tool_name, "{}")]
    if not dynamic:
        calls.append(get_function_tool_call("record", "{}", "work"))
    child = Agent(
        name="Child",
        model=ScriptedModel([calls] * 3),
        tools=[record],
        hooks=Hooks(),
        handoffs=[transfer],
    )
    config = RunConfig()
    tool = child.as_tool(
        "child",
        "Check",
        needs_approval=True,
        run_config=config,
        on_stream=(lambda event: None) if stream else None,
    )
    parent_model = ScriptedModel(
        [[get_function_tool_call("child", '{"input":"Check"}')], [get_text_message("Done")]]
    )
    parent = Agent(name="Parent", model=parent_model, tools=[tool])
    first = await _run(parent, "Check", stream)
    saved = first.to_state()
    saved.approve(first.interruptions[0])
    if destination == "saved":
        # The destination changes while the sibling tool awaits approval.
        target.model_settings = ModelSettings()
        pending = await _run(parent, saved, stream)
        saved = pending.to_state()
        saved.approve(pending.interruptions[0])
        target.model_settings = ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))
    snapshot = saved.to_string()
    for _ in range(2):
        state = await RunState.from_string(parent, snapshot)
        with pytest.raises(UserError, match="top-level agent"):
            await _run(parent, state, stream)
    assert callbacks == (["resolved"] * 2 if dynamic else [])
    assert not actions and not transfers and not target_model.calls

    config.model_settings = ModelSettings(reasoning={})
    state = await RunState.from_string(parent, snapshot)
    assert (await _run(parent, state, stream)).final_output == "Done"
    assert callbacks == (["resolved"] * 3 if dynamic else ["called"])
    assert transfers == ["Target"] and len(target_model.calls) == 1
    assert actions == ([] if dynamic else ["record"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("kind", "enable_at"),
    [
        ("function", "saved_input"),
        ("function", "discovery"),
        ("function", "invocation"),
        ("function", "tool_start"),
        ("custom", "tool_start"),
        ("shell", "tool_start"),
        ("patch", "tool_start"),
    ],
)
async def test_agent_tool_rechecks_before_approved_work(
    stream: bool, kind: str, enable_at: str
) -> None:
    config = RunConfig()
    resuming = False
    actions: list[str] = []
    checks = 0

    def enabled(*_: Any) -> bool:
        nonlocal checks
        if resuming:
            checks += 1
            if (enable_at == "discovery" and checks == 1) or (
                enable_at == "invocation" and checks == 2
            ):
                config.model_settings = ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))
        return True

    class Hooks(AgentHooks[Any]):
        async def on_tool_start(
            self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Any
        ) -> None:
            if resuming and enable_at == "tool_start":
                config.model_settings = ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))

    def record_action(*_: Any) -> str:
        actions.append("record")
        return "done"

    @function_tool(needs_approval=True, is_enabled=enabled)
    async def record() -> str:
        return record_action()

    editor = RecordingEditor()
    tool: Any = record
    call: Any = get_function_tool_call("record", "{}", "work")
    if kind == "custom":
        tool = CustomTool(
            name="record", description="Record", on_invoke_tool=record_action, needs_approval=True
        )
        call = ResponseCustomToolCall(
            type="custom_tool_call",
            name="record",
            call_id="work",
            input="check",
        )
    elif kind == "shell":
        tool = ShellTool(executor=record_action, needs_approval=True)
        call = make_shell_call("work", status="completed")
    elif kind == "patch":
        tool = ApplyPatchTool(editor=editor, needs_approval=True)
        call = make_apply_patch_dict("work")
        call.update(id="patch_work", status="completed")

    complete = ResponseCompletedEvent(
        type="response.completed", response=get_response_obj([call]), sequence_number=0
    )
    child = Agent(
        name="Child",
        model=ScriptedModel(
            [ModelStep.stream([complete], output=[call]), [get_text_message("Done")]]
        ),
        tools=[tool],
        hooks=Hooks(),
        tool_use_behavior="stop_on_first_tool",
    )
    parent = Agent(
        name="Parent",
        model=ScriptedModel([[get_function_tool_call("child", '{"input":"Check"}', "outer")]]),
        tools=[
            child.as_tool(
                "child",
                "Check",
                run_config=config,
                on_stream=(lambda event: None) if stream else None,
            )
        ],
        tool_use_behavior="stop_on_first_tool",
    )
    paused = await _run(parent, "Check", stream)
    assert len(paused.interruptions) == 1
    saved = paused.to_state().to_json()
    if enable_at == "saved_input":
        # v0.29.0 could save a deadline from the child's input builder with this approval.
        child_state = saved["last_processed_response"]["functions"][0]["agent_run_state"]
        child_state["original_input"] = [_update()]
    state = await RunState.from_string(parent, json.dumps(saved))
    state.approve(state.get_interruptions()[0])
    resuming = True
    with pytest.raises(UserError, match="top-level agent"):
        await _run(parent, state, stream)
    assert not actions and not editor.operations


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("source", ["builder", "session"])
async def test_direct_agent_tool_rejects_deadline_after_input_builder(
    stream: bool, source: str
) -> None:
    independent = Agent(
        name="Independent",
        model=ScriptedModel([ModelStep(checkpoint_reason=_EXPIRY)]),
        model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
    )
    pauses: list[str | None] = []

    async def build(_: Any) -> str | list[TResponseInputItem]:
        if pauses:
            return "Check"
        # A builder can own an independent run and handle its checkpoints itself.
        pauses.append((await _run(independent, "Check", stream)).checkpoint_reason)
        return [_update()] if source == "builder" else "Check"

    def merge(
        history: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        return [*history, *new, _update()]

    config = RunConfig(session_input_callback=merge if source == "session" else None)
    child_model = ScriptedModel([[get_text_message("checked")]])
    session = SimpleListSession()
    tool = Agent(name="Child", model=child_model).as_tool(
        "child",
        "Check",
        input_builder=build,
        run_config=config,
        session=session,
        on_stream=(lambda event: None) if stream else None,
    )
    arguments = '{"input":"Check"}'
    context = ToolContext(
        context=None, tool_name="child", tool_call_id="outer", tool_arguments=arguments
    )
    with pytest.raises(UserError, match="top-level agent"):
        await tool.on_invoke_tool(context, arguments)
    assert pauses == [_EXPIRY]
    assert not child_model.calls and not await session.get_items()
    config.session_input_callback = None
    assert await tool.on_invoke_tool(context, arguments) == "checked"
    assert len(child_model.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_persistent_parent_can_run_an_ordinary_child(stream: bool) -> None:
    child_model = ScriptedModel([[get_text_message("checked")]])
    child = Agent(
        name="Child",
        model=child_model,
        model_settings=ModelSettings(
            reasoning=Reasoning.model_validate(_NATIVE),
            extra_body={"reasoning": {"summary": "auto"}},
        ),
    )
    tool = child.as_tool(
        "child",
        "Check",
        run_config=RunConfig(model_settings=ModelSettings(reasoning={})),
        on_stream=(lambda event: None) if stream else None,
    )
    parent_model = ScriptedModel(
        [[get_function_tool_call("child", '{"input":"Check"}')], [get_text_message("Done")]]
    )
    parent = Agent(name="Parent", model=parent_model, tools=[tool])
    result = await _run(
        parent,
        "Check",
        stream,
        run_config=RunConfig(
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))
        ),
    )
    assert result.final_output == "Done"
    assert len(child_model.calls) == 1
    assert child_model.calls[0].model_settings.reasoning == Reasoning()
    assert all(
        call.model_settings.reasoning == Reasoning.model_validate(_NATIVE)
        for call in parent_model.calls
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_native_setting_does_not_raise_turn_limit(stream: bool) -> None:
    model = ScriptedModel([ModelStep(end_turn=False)] * 11 + [[get_text_message("Done")]])
    settings = ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))
    agent = Agent(name="Worker", model=model, model_settings=settings)
    with pytest.raises(MaxTurnsExceeded):
        await _run(agent, "Check", stream)
    assert len(model.calls) == 10
    assert all(not call.tools for call in model.calls)


def _reply(
    request: httpx2.Request, payload: dict[str, Any], *, split_update: bool = False
) -> httpx2.Response:
    if not json.loads(request.content).get("stream"):
        return httpx2.Response(200, json=payload)
    if split_update:
        done, terminal = [], []
        for index, item in enumerate(payload["output"]):
            if item["type"] in {"compaction", "configuration_update"}:
                done.append((index, item))
            else:
                terminal.append(item)
        frames = _done_frames(done, dict(payload, output=terminal))
        return httpx2.Response(
            200,
            content="".join(f"data: {frame}\n\n" for frame in frames),
            headers={"content-type": "text/event-stream"},
        )
    event = {"type": f"response.{payload['status']}", "response": payload, "sequence_number": 0}
    return httpx2.Response(
        200,
        content=f"event: {event['type']}\ndata: {json.dumps(event)}\n\n",
        headers={"content-type": "text/event-stream"},
    )


def _expired() -> dict[str, Any]:
    when = "2026-12-15T00:00:00.123456789Z"
    message = get_text_message("Checking").model_dump(exclude_none=True)
    message["phase"] = "commentary"
    payload = get_response_obj([], response_id="resp_pause").model_dump()
    payload.update(
        status="incomplete",
        incomplete_details={"reason": _EXPIRY},
        output=[
            {"type": "reasoning_deadline", "id": "rd", "deadline": when, "reason": "activated"},
            {"type": "current_time_reminder", "id": "ctr", "current_time": when},
            {"type": "reasoning", "id": "rs", "summary": [], "encrypted_content": "opaque"},
            message,
            {"type": "clock_call", "id": "cc", "call_id": "clock_1"},
            {"type": "clock_call_output", "id": "co", "call_id": "clock_1", "output": when},
        ],
    )
    return payload


@output_guardrail
def _allow_output(
    context: RunContextWrapper[Any], agent: Agent[Any], output: Any
) -> GuardrailFunctionOutput:
    return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream, snapshot", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize(
    "guarded, conflict",
    [
        (False, "truncation"),
        (True, "truncation"),
        (True, "subclass"),
        (True, "staged_override"),
        (True, "ModelSettings"),
        (True, "clock"),
        (True, "adapter"),
        (True, "renewal"),
    ],
)
async def test_locally_rejected_responses_renewal_keeps_the_last_turn(
    stream: bool, snapshot: bool, guarded: bool, conflict: str
) -> None:
    requests: list[dict[str, Any]] = []

    class CustomResponses(OpenAIResponsesModel):
        def get_retry_advice(self, request: ModelRetryAdviceRequest) -> None:
            return None

    @function_tool
    def clock() -> str:
        pytest.fail("The hosted clock cannot run as a local tool.")

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return _reply(request, _expired())
        assert not retry.has_remaining_turns
        final = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
        return _reply(request, dict(final, status="completed"))

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
            output_guardrails=[_allow_output] if guarded else [],
        )
        pause = await Runner.run(agent, "Continue", max_turns=2)
        assert pause.checkpoint_reason == _EXPIRY
        state = await RunState.from_string(agent, pause.to_state().to_string())
        state.add_input([_update()])
        config = RunConfig()
        if conflict == "subclass":
            agent.model = CustomResponses("offline", client)
            conflict = "truncation"
        if conflict == "truncation":
            config.model_settings = ModelSettings(truncation="auto")
        elif conflict == "staged_override":
            config.model_settings = ModelSettings(extra_body={"input": []})
            conflict = "override"
        elif conflict == "ModelSettings":
            config.model_settings = ModelSettings(reasoning=Reasoning())
        elif conflict in {"adapter", "renewal"}:
            config.model = OpenAIChatCompletionsModel("offline", client)
            if conflict == "renewal":
                # Reject the renewal even when the worker clears the deadline.
                config.model_settings = ModelSettings(reasoning=Reasoning())
            conflict = "Responses API adapter"
        else:
            agent.tools = [clock]
        retry = state
        if stream:
            failed = Runner.run_streamed(agent, state, run_config=config)
            with pytest.raises(UserError, match=conflict):
                async for _ in failed.stream_events():
                    pass
            if snapshot:
                retry = await RunState.from_string(agent, failed.to_state().to_string())
        else:
            with pytest.raises(UserError, match=conflict):
                await Runner.run(agent, state, run_config=config)

        assert len(requests) == 1
        assert retry.has_remaining_turns
        agent.tools = []
        done = await _run(agent, retry, stream)
        assert done.final_output == "Done"
        assert len(requests) == 2
        assert requests[-1]["input"].count(_update()) == 1
        assert done.to_input_list().count(_update()) == 1
        assert not done.to_state().has_remaining_turns


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_failed_request_after_renewal_spends_the_last_turn(
    stream: bool, stored: bool
) -> None:
    sent = 0
    turns = 4 if stored else 3

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal sent
        sent += 1
        response = _expired()
        if stored and sent > 2:
            payload = json.loads(request.content)
            assert payload["previous_response_id"] == f"resp_progress_{sent - 1}"
            assert _update() not in payload["input"]
        if 1 < sent < turns:
            # The renewed run has moved past the checkpoint before the final request.
            response.update(
                id=f"resp_progress_{sent}",
                status="completed",
                end_turn=False,
                incomplete_details=None,
                output=[response["output"][3]],
            )
        elif sent == turns:
            response.update(id="resp_limit", incomplete_details={"reason": "max_output_tokens"})
        return _reply(request, response)

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
        )
        state = (
            await Runner.run(agent, "Check", max_turns=turns, auto_previous_response_id=stored)
        ).to_state()
        state.add_input([_update()])
        agent.model_settings.reasoning = None
        with pytest.raises(UserError, match="ModelSettings"):
            await _run(agent, state, stream)
        assert sent == 1 and state.has_remaining_turns
        agent.model_settings.reasoning = Reasoning.model_validate(_NATIVE)
        state = await RunState.from_string(agent, state.to_string())
        with pytest.raises(ModelBehaviorError):
            await _run(agent, state, stream)
        restored = await RunState.from_string(agent, state.to_string())
        assert not restored.has_remaining_turns
        with pytest.raises(MaxTurnsExceeded):
            await _run(agent, restored, not stream)
        assert sent == turns


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("guarded, progress", [(False, False), (True, False), (True, True)])
async def test_busy_websocket_keeps_the_last_renewal_turn(
    stream: bool, guarded: bool, progress: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    final = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
    if progress:
        final.update(end_turn=False, output=[_expired()["output"][3]])
    ws = DummyWSConnection(_done_frames([], _expired(), dict(final, status="completed")))

    async def connect(*args: Any, **kwargs: Any) -> DummyWSConnection:
        return ws

    async with AsyncOpenAI(api_key="offline") as client:
        model = OpenAIResponsesWSModel("offline", client)
        monkeypatch.setattr(model, "_open_websocket_connection", connect)
        agent = Agent(
            name="Worker",
            model=model,
            model_settings=ModelSettings(
                reasoning=Reasoning.model_validate(_NATIVE),
                extra_args={"timeout": httpx2.Timeout(None, pool=0.0)},
            ),
            output_guardrails=[_allow_output] if guarded else [],
        )
        try:
            state = (await Runner.run(agent, "Check", max_turns=2)).to_state()
            state.add_input([_update()])
            retry = state
            async with model._get_ws_request_lock():
                with pytest.raises(TimeoutError, match="request lock wait"):
                    if stream:
                        failed = Runner.run_streamed(agent, state)
                        async for _ in failed.stream_events():
                            pass
                    else:
                        await Runner.run(agent, state)
            if stream:
                retry = await RunState.from_string(agent, failed.to_state().to_string())
            assert len(ws.sent_messages) == 1
            assert state.has_remaining_turns and retry.has_remaining_turns
            if progress:
                with pytest.raises(MaxTurnsExceeded):
                    await _run(agent, retry, stream)
                assert not retry.has_remaining_turns
            else:
                done = await _run(agent, retry, stream)
                assert done.final_output == "Done"
                assert done.context_wrapper.usage.requests == 2
                assert not done.to_state().has_remaining_turns
            assert len(ws.sent_messages) == 2
            assert ws.sent_messages[-1]["input"].count(_update()) == 1
            assert {"type": "clock"} in ws.sent_messages[-1]["tools"]
            assert "reasoning.encrypted_content" in ws.sent_messages[-1]["include"]
            assert ws.sent_messages[-1]["reasoning"] == _NATIVE
        finally:
            await model.close()


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_policy_probe_after_websocket_url_error_cannot_spend_a_renewal(
    stream: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
    done = dict(answer, status="completed")
    ws = DummyWSConnection(_done_frames([], _expired(), done, done))
    query = {"q": "ok"}

    async def connect(*args: Any, **kwargs: Any) -> DummyWSConnection:
        return ws

    async with AsyncOpenAI(api_key="offline", default_query=query) as client:
        model = OpenAIResponsesWSModel("offline", client)
        monkeypatch.setattr(model, "_open_websocket_connection", connect)
        agent = Agent(
            name="Worker",
            model=model,
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
            output_guardrails=[_allow_output],
        )

        async def probe(context: RetryPolicyContext) -> bool:
            query["q"] = "ok"
            await model.get_response(
                None, "Probe", ModelSettings(), [], None, [], ModelTracing.DISABLED
            )
            return False

        try:
            state = (await Runner.run(agent, "Check", max_turns=2)).to_state()
            state.add_input([_update()])
            query["q"] = "x" * 100_000
            config = RunConfig(
                trace_include_sensitive_data=False,
                model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=probe)),
            )
            with pytest.raises(httpx2.InvalidURL):
                await _run(agent, state, stream, run_config=config)
            assert len(ws.sent_messages) == 2 and _update() not in ws.sent_messages[-1]["input"]
            restored = await RunState.from_string(agent, state.to_string())
            assert restored.has_remaining_turns
            assert (await _run(agent, restored, stream)).final_output == "Done"
            assert (
                len(ws.sent_messages) == 3 and ws.sent_messages[-1]["input"].count(_update()) == 1
            )
        finally:
            await model.close()


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_timed_retry_policy_cannot_spend_a_rejected_renewals_turn() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return _reply(request, _expired())
        final = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
        return _reply(request, dict(final, status="completed"))

    async with _mock_client(handler) as client:
        model = OpenAIResponsesModel("offline", client)
        agent = Agent(
            name="Worker",
            model=model,
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
            output_guardrails=[_allow_output],
        )

        async def decline_retry(context: RetryPolicyContext) -> bool:
            await model.get_response(
                None, "Separate request", ModelSettings(), [], None, [], ModelTracing.DISABLED
            )
            return False

        state = (await Runner.run(agent, "Continue", max_turns=2)).to_state()
        state.add_input([_update()])
        config = RunConfig(
            model_settings=ModelSettings(
                truncation="auto",
                timeout=10,
                retry=ModelRetrySettings(max_retries=1, policy=decline_retry),
            )
        )
        with pytest.raises(UserError, match="truncation"):
            await Runner.run(agent, state, run_config=config)
        assert len(requests) == 2 and _update() not in requests[-1]["input"]
        restored = await RunState.from_string(agent, state.to_string())
        assert restored.has_remaining_turns
        assert (await Runner.run(agent, restored)).final_output == "Done"
        assert len(requests) == 3 and requests[-1]["input"].count(_update()) == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_checkpoint_keeps_strict_mcp_omissions_after_a_configuration_update() -> None:
    server = FakeMCPServer()
    server.add_tool("read", {"type": "object", "properties": {"limit": {"type": "integer"}}})
    call = get_response_obj([get_function_tool_call("read", '{"limit":null}')]).model_dump()
    # The wire response includes a configuration update that ModelResponse.output omits.
    call["output"][:0] = [
        {"type": "compaction", "id": "cmp", "encrypted_content": "summary"},
        {"type": "configuration_update", "id": "cu", "text": {"format": {"type": "text"}}},
    ]
    final = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
    replies = iter([dict(call, status="completed"), _expired(), dict(final, status="completed")])

    def handler(request: httpx2.Request) -> httpx2.Response:
        return _reply(request, next(replies))

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
            mcp_servers=[server],
            mcp_config={"convert_schemas_to_strict": True},
        )
        paused = await Runner.run(agent, "Read")
        assert paused.checkpoint_reason == _EXPIRY
        saved = paused.to_state().to_json()
        assert saved["$schemaVersion"] == "1.29"
        with pytest.raises(UserError, match="provider items require"):
            await RunState.from_json(agent, {**saved, "$schemaVersion": "1.28"})
        state = await RunState.from_json(agent, saved)
        state.add_input([_update()])
        assert (await Runner.run(agent, state)).final_output == "Done"
        assert server.tool_results == ["result_read_{}"]


class _StatusOnlyEditor(RecordingEditor):
    def update_file(self, operation: ApplyPatchOperation) -> ApplyPatchResult:
        self.operations.append(operation)
        return ApplyPatchResult(status="completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("checkpoint", [False, True], ids=["hook-failure", "deadline"])
async def test_resume_does_not_resend_an_accepted_patch_result(
    stream: bool, checkpoint: bool
) -> None:
    from openai.types.responses import ResponseReasoningDeadline

    editor = _StatusOnlyEditor()
    patch = ResponseApplyPatchToolCall.model_validate(
        dict(make_apply_patch_dict("edit"), id="patch", status="completed")
    )
    deadline = ResponseReasoningDeadline.model_validate(_expired()["output"][0])
    done = ModelStep(output=[get_text_message("Done")], response_id="resp_done")
    steps = [ModelStep(output=[deadline, patch], response_id="resp_call")]
    if checkpoint:
        steps.append(ModelStep(checkpoint_reason=_EXPIRY, response_id="resp_pause"))
    model = ScriptedModel([*steps, done])
    agent = Agent(
        name="Worker",
        model=model,
        tools=[ApplyPatchTool(editor=editor, needs_approval=True)],
        model_settings=ModelSettings(store=True, reasoning=Reasoning.model_validate(_NATIVE)),
    )
    approval = await Runner.run(agent, "Edit the file", auto_previous_response_id=True)
    state = approval.to_state()
    state.approve(state.get_interruptions()[0])
    if checkpoint:
        paused = await _run(agent, state, stream)
        assert paused.checkpoint_reason == _EXPIRY
        state = paused.to_state()
        state.add_input([_update()])
    else:
        with pytest.raises(RuntimeError, match="after response"):
            await _run(agent, state, stream, hooks=_FailAfterAcceptance())

    assert model.calls[-1].input == [
        {"type": "apply_patch_call_output", "call_id": "edit", "status": "completed"}
    ]
    restored = await RunState.from_string(agent, state.to_string())
    assert (await _run(agent, restored, stream)).final_output == "Done"
    assert len(model.calls) == (3 if checkpoint else 2)
    if checkpoint:
        assert model.calls[-1].previous_response_id == "resp_pause"
        assert model.calls[-1].input == [_update()]
    assert len(editor.operations) == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "stream"),
    [
        ("complete", False),
        ("stream", True),
        ("split", True),
        ("compacted", True),
        ("earlier", False),
        ("earlier", True),
        ("earlier_withheld", False),
        ("earlier_withheld", True),
        ("withheld", False),
        ("withheld", True),
    ],
)
@pytest.mark.parametrize("hosted", [False, True], ids=["patch", "hosted-mcp"])
async def test_format_update_preserves_tool_result_delivery_after_hook_failure(
    mode: str, hosted: bool, stream: bool
) -> None:
    from agents.run import CallModelData, ModelInputData

    withheld = "withheld" in mode
    split = mode in {"split", "compacted"}
    editor = _StatusOnlyEditor()
    call = get_response_obj([], "resp_call").model_dump(exclude_none=True)
    tool: ApplyPatchTool | HostedMCPTool
    expected: dict[str, object]
    if hosted:
        tool = HostedMCPTool(
            tool_config={
                "type": "mcp",
                "server_label": "orders",
                "server_url": "https://orders.test/mcp",
            }
        )
        call["output"] = [
            {
                "type": "mcp_approval_request",
                "id": "order",
                "server_label": "orders",
                "name": "place_order",
                "arguments": "{}",
            }
        ]
        expected = {
            "type": "mcp_approval_response",
            "approval_request_id": "order",
            "approve": True,
        }
    else:
        tool = ApplyPatchTool(editor=editor, needs_approval=True)
        call["output"] = [dict(make_apply_patch_dict("edit"), id="patch", status="completed")]
        expected = {"type": "apply_patch_call_output", "call_id": "edit", "status": "completed"}
    done = get_response_obj([get_text_message("Done")], "resp_done").model_dump(exclude_none=True)
    update = {"type": "configuration_update", "id": "cu", "text": {"format": {"type": "text"}}}
    if mode.startswith("earlier") or mode == "compacted":
        compacted = {"type": "compaction", "id": "cmp", "encrypted_content": "summary"}
        target = done if mode == "compacted" else call
        target["output"][:0] = [compacted, update]
    elif not withheld:
        done["output"].append(update)
    requests: list[dict[str, Any]] = []

    def defer(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(
            input=[item for item in data.model_data.input if item.get("role") != "user"],
            instructions=data.model_data.instructions,
        )

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        payload = call if len(requests) == 1 else done
        return _reply(request, dict(payload, status="completed"), split_update=split)

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            tools=[tool],
            model_settings=ModelSettings(store=True),
        )
        approval = await Runner.run(agent, "Start", auto_previous_response_id=True)
        state = approval.to_state()
        state.approve(state.get_interruptions()[0])
        if withheld:
            state.add_input("Later")
        pending = state.pending_input
        config = RunConfig(call_model_input_filter=defer if withheld else None)
        with pytest.raises(RuntimeError, match="after response"):
            await _run(agent, state, stream, hooks=_FailAfterAcceptance(), run_config=config)

        saved = state.to_string()
        restored = await RunState.from_string(agent, saved)
        result = await _run(agent, restored, stream)
        assert [request["input"] for request in requests[1:]] == [[expected]]
        assert json.loads(saved)["previous_response_id"] == result.last_response_id == "resp_done"
        assert result.final_output == "Done" and result.to_state().pending_input == pending
        if not hosted:
            assert len(editor.operations) == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True], ids=["input", "previous-response"])
async def test_session_does_not_compact_history_after_deadline_renewal(
    stream: bool, stored: bool
) -> None:
    requests: list[dict[str, Any]] = []
    complete = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
    complete["status"] = "completed"

    async def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/responses", "Automatic compaction must skip this history"
        requests.append(json.loads(request.content))
        return _reply(request, _expired() if len(requests) == 1 else complete)

    storage = SQLiteSession("renewal-compaction")
    try:
        async with AsyncOpenAI(
            api_key="offline",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        ) as client:
            session = OpenAIResponsesCompactionSession(
                "renewal-compaction",
                storage,
                client=client,
                should_trigger_compaction=lambda context: any(
                    item.get("type") == "configuration_update" for item in context["session_items"]
                ),
            )
            agent = Agent(
                name="Worker",
                model=OpenAIResponsesModel("offline", client),
                model_settings=ModelSettings(
                    store=stored, reasoning=Reasoning.model_validate(_NATIVE)
                ),
            )
            paused = await _run(agent, "Check", stream, session=session)
            assert paused.checkpoint_reason == _EXPIRY
            state = paused.to_state()
            state.add_input([_update()])
            done = await _run(agent, state, stream, session=session)
            assert done.final_output == "Done"
        assert len(requests) == 2
        assert requests[1]["input"][-1] == _update()
        assert _update() in await storage.get_items()
    finally:
        storage.close()


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_compaction_cannot_change_reasoning_when_replacing_history() -> None:
    echo = {"type": "configuration_update", "id": "cu", "text": {"format": {"type": "text"}}}
    summary = {"type": "compaction", "id": "cmp", "encrypted_content": "summary"}
    updates = iter([dict(echo, reasoning={"effort": "high"}), echo])

    def compact(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path.endswith("/compact")
        return httpx2.Response(200, json={"output": [summary, next(updates)]})

    async with _mock_client(compact) as client:
        storage = SimpleListSession(history=[{"role": "user", "content": "Task"}])
        session = OpenAIResponsesCompactionSession(
            "s", storage, client=client, compaction_mode="input"
        )
        original = await storage.get_items()
        with pytest.raises(ModelBehaviorError, match="reasoning"):
            await session.run_compaction({"force": True})
        assert await storage.get_items() == original
        await session.run_compaction({"force": True})
        assert await storage.get_items() == [summary, echo]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["extra_args", "extra_body", "item_reference"])
async def test_session_does_not_automatically_compact_an_opaque_exchange(source: str) -> None:
    history_reference = {"previous_response_id": "resp_external"}
    task: str | list[TResponseInputItem] = "Check"
    if source == "extra_body":
        settings = ModelSettings(extra_body=history_reference)
    elif source == "extra_args":
        settings = ModelSettings(extra_args=history_reference)
    else:
        settings = ModelSettings()
        task = [{"id": "msg_external"}]

    requests: list[dict[str, Any]] = []
    manual = False
    complete = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
    complete["status"] = "completed"

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        if request.url.path == "/v1/responses":
            return _reply(request, complete)
        assert manual, "Automatic compaction must skip this history"
        assert request.url.path == "/v1/responses/compact"
        return httpx2.Response(400, json={"error": {"message": "opaque history"}})

    storage = SQLiteSession("opaque-compaction")
    try:
        async with AsyncOpenAI(
            api_key="offline",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        ) as client:
            session = OpenAIResponsesCompactionSession(
                "opaque-compaction",
                storage,
                client=client,
                compaction_mode="previous_response_id",
                should_trigger_compaction=lambda _: True,
            )
            agent = Agent(
                name="Worker",
                model=OpenAIResponsesModel("offline", client),
                model_settings=settings,
            )
            done = await Runner.run(agent, task, session=session)
            assert done.final_output == "Done"
            (request,) = requests
            if source == "item_reference":
                assert request["input"] == task
            else:
                assert request["previous_response_id"] == "resp_external"
            assert len(await storage.get_items()) == 2

            # A caller can still explicitly compact the most recent response.
            manual = True
            with pytest.raises(BadRequestError, match="opaque history"):
                await session.run_compaction({"force": True})
            assert requests[1]["previous_response_id"] == "resp_done"
    finally:
        storage.close()


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stream, failure",
    [
        (False, "missing"),
        (True, "missing"),
        (True, "discovery"),
        (False, "chat"),
    ],
)
@pytest.mark.parametrize("stored", [False, True])
async def test_renewal_before_first_expiry_preserves_approval(
    stream: bool, failure: str, stored: bool
) -> None:
    actions: list[str] = []
    requests: list[dict[str, Any]] = []

    @function_tool(needs_approval=True)
    def write() -> str:
        actions.append("write")
        return "saved"

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        reply = (
            get_response_obj([get_function_tool_call("write", "{}", "call_1")], "resp_tool")
            if len(requests) == 1
            else get_response_obj([get_text_message("Done")], "resp_done")
        )
        return _reply(request, dict(reply.model_dump(), status="completed"))

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
            tools=[write],
        )
        paused = await Runner.run(agent, "Start", auto_previous_response_id=stored, max_turns=2)
        worker = agent.clone(model_settings=ModelSettings())
        state = await RunState.from_string(worker, paused.to_state().to_string())
        state.approve(state.get_interruptions()[0])

        def stage_renewal(*_: Any) -> bool:
            state.add_input([_update()])
            return True

        if failure == "discovery":
            write.is_enabled = stage_renewal
        else:
            state.add_input([_update()])
        config = RunConfig()
        if failure == "chat":
            config.model = OpenAIChatCompletionsModel("offline", client)
        error = "Responses API adapter" if failure == "chat" else "ModelSettings"
        with pytest.raises(UserError, match=error):
            await _run(worker, state, stream, run_config=config)
        assert not actions and len(requests) == 1
        assert state.has_remaining_turns and state.pending_input == [_update()]

        write.is_enabled = True
        restored = await RunState.from_string(agent, state.to_string())
        done = await _run(agent, restored, not stream)
        assert done.final_output == "Done" and not done.to_state().has_remaining_turns
        assert actions == ["write"] and len(requests) == 2
        assert requests[-1].get("previous_response_id") == ("resp_tool" if stored else None)
        assert requests[-1]["input"].count(_update()) == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stream, failure",
    [
        (False, "named"),
        (True, "default"),
        (True, "missing"),
        (False, "effort"),
        (False, "hook"),
        (True, "provider"),
    ],
)
async def test_approved_renewal_uses_the_checked_worker(stream: bool, failure: str) -> None:
    # Use the Responses transport to observe exactly which worker receives the renewal.
    actions: list[str] = []
    requests: list[dict[str, Any]] = []
    selections: list[str | None] = []
    released: list[Model] = []

    @function_tool(needs_approval=True)
    def write() -> str:
        actions.append("write")
        return "saved"

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            reply = get_response_obj([get_function_tool_call("write", "{}", "work")], "resp_tool")
        elif len(requests) == 2:
            reply = get_response_obj([get_text_message("Working")], "resp_progress")
            return _reply(request, dict(reply.model_dump(), status="completed", end_turn=False))
        else:
            reply = get_response_obj([get_text_message("Done")], "resp_done")
        return _reply(request, dict(reply.model_dump(), status="completed"))

    class Worker(OpenAIResponsesModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            released.append(self)

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> Model:
            selections.append(model_name)
            if incompatible or (actions and len(requests) == 1):
                return OpenAIChatCompletionsModel("offline", client)
            return Worker(f"worker-{len(selections)}", client)

    class ChangeSelection(RunHooks[Any]):
        async def on_tool_start(
            self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Any
        ) -> None:
            if failure == "hook":
                agent.model = "changed"
            elif failure == "provider":
                config.model_provider = Provider()

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
            tools=[write],
        )
        paused = await Runner.run(agent, "Start", max_turns=3)
        name = None if failure == "default" else "worker"
        worker = agent.clone(model=name)
        state = await RunState.from_string(worker, paused.to_state().to_string())
        state.approve(state.get_interruptions()[0])
        state.add_input([_update()])
        incompatible = failure in {"named", "default"}
        config = RunConfig(model_provider=Provider())
        error = "Responses API adapter" if incompatible else "selection changed"
        if failure == "missing":
            config.model_settings = ModelSettings(reasoning=Reasoning())
            error = "ModelSettings"
        elif failure == "effort":
            config.model_settings = ModelSettings(
                reasoning=Reasoning.model_validate(dict(_NATIVE, effort="high"))
            )
            error = "reasoning.effort"
        with pytest.raises(UserError, match=error):
            await _run(worker, state, stream, run_config=config, hooks=ChangeSelection())
        assert not actions and len(requests) == 1
        assert state.pending_input == [_update()] and state.has_remaining_turns
        assert selections == [name]
        assert len(released) == (0 if incompatible else 1)

        incompatible = False
        config.model_settings = None
        worker.model = name
        restored = await RunState.from_string(worker, state.to_string())
        if failure in {"hook", "provider"}:
            # A start hook may already have had side effects. Never repeat the dispatch.
            with pytest.raises(ModelBehaviorError, match="already executed"):
                await _run(worker, restored, not stream, run_config=config)
            assert not actions and len(requests) == 1
            return

        selections.clear()
        released.clear()
        done = await _run(worker, restored, stream, run_config=config)
        assert done.final_output == "Done" and actions == ["write"]
        assert selections == [name, name] and len(released) == 2
        assert [r["model"] for r in requests[1:]] == ["worker-1", "worker-2"]
        assert requests[1]["input"].count(_update()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("renew", [False, True])
async def test_custom_worker_after_expiry_only_resolves_early_for_staged_renewal(
    renew: bool,
) -> None:
    events: list[str] = []

    @function_tool(needs_approval=True)
    def write() -> str:
        events.append("write")
        return "saved"

    model = ScriptedModel(
        [
            ModelStep(checkpoint_reason=_EXPIRY),
            [get_function_tool_call("write", "{}", "work")],
            [get_text_message("Done")],
        ]
    )

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> Model:
            events.append("select")
            return model

    agent = Agent(name="Worker", model=model, tools=[write])
    paused = await Runner.run(agent, "Start")
    pending = await Runner.run(agent, paused.to_state())
    state = pending.to_state()
    state.approve(state.get_interruptions()[0])
    state.add_input([_update()] if renew else "Continue")
    done = await Runner.run(
        agent, state, run_config=RunConfig(model="custom", model_provider=Provider())
    )
    assert done.final_output == "Done"
    assert events == (["select", "write"] if renew else ["write", "select"])


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True], ids=["replay", "stored"])
async def test_native_settings_pause_for_manual_renewal(stream: bool, stored: bool) -> None:
    # Use an HTTP transport to exercise the actual OpenAI parser and request serializer.
    requests: list[dict[str, Any]] = []
    actions: list[str] = []

    @function_tool
    async def lookup() -> str:
        actions.append("lookup")
        return "pending"

    first = get_response_obj([get_function_tool_call("lookup", "{}", "call_1")], "resp_first")
    follow_up = get_response_obj([get_function_tool_call("lookup", "{}", "call_2")], "resp_work")
    replies = [
        dict(first.model_dump(), status="completed"),
        _expired(),
        dict(follow_up.model_dump(), status="completed"),
        dict(
            get_response_obj([get_text_message("Done")], "resp_done").model_dump(),
            status="completed",
        ),
    ]

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return _reply(request, replies[len(requests) - 1])

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("test_model", client),
            model_settings=ModelSettings(store=stored, reasoning=Reasoning.model_validate(_NATIVE)),
            instructions="Inspect the task.",
            tools=[lookup],
        )
        paused: RunResult | RunResultStreaming
        if stream:
            paused = Runner.run_streamed(agent, "Check", auto_previous_response_id=stored)
            terminals = [
                event.data.type
                async for event in paused.stream_events()
                if isinstance(event, RawResponsesStreamEvent)
            ]
            assert terminals[-1] == "response.incomplete"
        else:
            paused = await Runner.run(agent, "Check", auto_previous_response_id=stored)
        assert paused.checkpoint_reason == _EXPIRY and paused.final_output is None
        assert not paused.interruptions and actions == ["lookup"]
        assert len(requests) == 2
        assert paused.max_turns == 10
        for request in requests:
            assert request["instructions"] == "Inspect the task."
            assert "context_management" not in request
            assert [
                tool.get("name") for tool in request["tools"] if tool["type"] == "function"
            ] == ["lookup"]
            assert _update() not in request["input"]
        assert all(body["reasoning"] == _NATIVE for body in requests)
        assert all({"type": "clock"} in body["tools"] for body in requests)
        assert all("reasoning.encrypted_content" in body["include"] for body in requests)

        # A different worker only has the serialized state and the same agent definition.
        restored_agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=agent.model_settings,
            instructions=agent.instructions,
            tools=[lookup],
        )
        state = await RunState.from_string(restored_agent, paused.to_state().to_string())
        assert state.checkpoint_reason == _EXPIRY and state.pending_input == []
        state.add_input([_update()])
        if stored:
            lookup.needs_approval = True
            pending = await _run(restored_agent, state, not stream)
            state = await RunState.from_string(restored_agent, pending.to_state().to_string())
            approval = state.get_interruptions()[0]
            state.approve(approval)
            checks = 0

            def clear_deadline(*_: Any) -> bool:
                nonlocal checks
                checks += 1
                # Change it at invocation, after tool discovery succeeded.
                if checks == 2:
                    restored_agent.model_settings.reasoning = None
                return True

            lookup.is_enabled = clear_deadline
            with pytest.raises(UserError, match="ModelSettings"):
                await _run(restored_agent, state, stream)
            assert actions == ["lookup"] and len(requests) == 3
            assert state.get_blocked_tool_approval_call_id(approval) is None
            lookup.is_enabled = True
            restored_agent.model_settings.reasoning = Reasoning.model_validate(_NATIVE)
        done = await _run(restored_agent, state, not stream)
        assert done.final_output == "Done" and done.checkpoint_reason is None
        assert done.context_wrapper.usage.requests == 4 and actions == ["lookup", "lookup"]
        assert len(done.raw_responses) == len(requests)
        update = _update()
        if stored:
            assert requests[2]["previous_response_id"] == "resp_pause"
            assert requests[2]["input"] == [update]
            assert requests[3]["previous_response_id"] == "resp_work"
            assert update not in requests[3]["input"]
        else:
            assert requests[2]["input"][-7:] == replies[1]["output"] + [update]
            assert requests[3]["input"].count(update) == 1
        assert requests[3]["input"][-1]["call_id"] == "call_2"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "output_limit",
        "clock_pending",
        "missing_deadline",
        "missing_time",
        "missing_clock_output",
        "missing_reasoning_summary",
        "missing_encrypted_reasoning",
        "missing_message_id",
        "missing_annotations",
        "missing_compaction_id",
        "client_action",
        "ordinary",
        "empty_summary",
        "unpaired_format",
        "changed_effort",
    ],
)
async def test_unrelated_or_unsafe_incomplete_responses_still_raise(
    case: str, stream: bool
) -> None:
    payload = _expired()
    if case == "output_limit":
        payload["incomplete_details"] = {"reason": "max_output_tokens"}
        payload["_agents_control"] = {"checkpoint_reason": _EXPIRY}
    if case == "clock_pending":
        payload["output"].pop()
    if case == "missing_deadline":
        payload["output"][0].pop("deadline")
    if case == "missing_time":
        payload["output"][1].pop("current_time")
    if case == "missing_clock_output":
        payload["output"][-1].pop("output")
    if case == "missing_reasoning_summary":
        payload["output"][2].pop("summary")
    if case == "missing_encrypted_reasoning":
        payload["output"][2].pop("encrypted_content")
    if case == "missing_message_id":
        payload["output"][3].pop("id")
    if case == "missing_annotations":
        payload["output"][3]["content"][0].pop("annotations")
    if case == "missing_compaction_id":
        payload["output"].append({"type": "compaction", "encrypted_content": "summary"})
    if case == "client_action":
        payload["output"].append(get_function_tool_call("lookup", "{}").model_dump())
    if case == "empty_summary":
        payload["output"].append({"type": "compaction", "id": "cmp", "encrypted_content": ""})
    if case == "unpaired_format":
        payload["output"].append(
            {"type": "configuration_update", "id": "cu", "text": {"format": {"type": "text"}}}
        )
    if case == "changed_effort":
        payload["output"].extend(
            [
                {"type": "compaction", "id": "cmp", "encrypted_content": "summary"},
                {"type": "configuration_update", "id": "cu", "reasoning": {"effort": "low"}},
            ]
        )

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return _reply(request, payload)

    async with _mock_client(handler) as client:
        agent = Agent(name="Worker", model=OpenAIResponsesModel("test_model", client))
        with pytest.raises(ModelBehaviorError):
            await _run(
                agent
                if case == "ordinary"
                else agent.clone(
                    model_settings=ModelSettings(
                        reasoning=Reasoning.model_validate(_NATIVE),
                        store=False if case == "missing_encrypted_reasoning" else None,
                    )
                ),
                "Check",
                stream,
            )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("event", "expired"),
    [
        ("response.incomplete", True),
        ("response.incomplete", False),
        ("response.failed", True),
        ("response.completed", True),
    ],
)
async def test_websocket_checkpoint_requires_the_matching_terminal_event(
    event: str, expired: bool, stream: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _expired()
    if not expired:
        payload["incomplete_details"] = {"reason": "max_output_tokens"}
    ws = DummyWSConnection([json.dumps({"type": event, "response": payload, "sequence_number": 0})])

    async def connect(*args: Any, **kwargs: Any) -> DummyWSConnection:
        return ws

    async with AsyncOpenAI(api_key="offline") as client:
        model = OpenAIResponsesWSModel("test_model", client)
        monkeypatch.setattr(model, "_open_websocket_connection", connect)
        agent = Agent(
            name="Worker",
            model=model,
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
        )
        try:
            if event == "response.incomplete" and expired:
                result = await _run(agent, "Check", stream)
                assert result.checkpoint_reason == _EXPIRY
            elif stream:
                failed = Runner.run_streamed(agent, "Check")
                raw = []
                with pytest.raises(ModelBehaviorError, match=event):
                    async for item in failed.stream_events():
                        if isinstance(item, RawResponsesStreamEvent):
                            raw.append(item.data)
                assert [frame.type for frame in raw] == [event]
                assert failed.raw_responses == [] and failed.checkpoint_reason is None
                assert terminal_metadata_for_result(failed).terminal_state == "failed"
                if event != "response.failed":
                    # A wrapping adapter cannot turn a rejected terminal into a checkpoint.
                    assert isinstance(raw[0], (ResponseCompletedEvent, ResponseIncompleteEvent))
                    tagged = Model.with_turn_decision(raw[0], checkpoint_reason="yield")
                    wrapped = ScriptedModel([ModelStep.stream([tagged])])
                    with pytest.raises(ModelBehaviorError, match=event):
                        await _run(Agent(name="Wrapped", model=wrapped), "Check", True)
            else:
                with pytest.raises(ModelBehaviorError):
                    await _run(agent, "Check", stream)
            assert len(ws.sent_messages) == 1
        finally:
            await model.close()


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["sse", "ws", "ws_stream"])
@pytest.mark.parametrize("pending_call", [False, True])
async def test_deadline_with_output_only_in_done_events(
    transport: str, pending_call: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A streamed provider can send complete items and leave the final output array empty.
    payload = _expired()
    items, payload["output"] = payload["output"], []
    if pending_call:
        items.append(get_function_tool_call("lookup", "{}", "pending").model_dump())
    events = [
        {"type": "response.output_item.done", "sequence_number": i, "output_index": i, "item": item}
        for i, item in enumerate(items)
    ]
    events.append(
        {"type": "response.incomplete", "sequence_number": len(items), "response": payload}
    )
    frames = [json.dumps(event) for event in events]

    async def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content="".join(f"data: {frame}\n\n" for frame in frames),
            headers={"content-type": "text/event-stream"},
        )

    async def connect(*args: Any, **kwargs: Any) -> DummyWSConnection:
        return DummyWSConnection(frames)

    async with _mock_client(handle) as client:
        model: OpenAIResponsesModel
        if transport == "sse":
            model = OpenAIResponsesModel("offline", client)
        else:
            model = OpenAIResponsesWSModel("offline", client)
            monkeypatch.setattr(model, "_open_websocket_connection", connect)
        agent = Agent(
            name="Worker",
            model=model,
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
        )
        try:
            if pending_call:
                with pytest.raises(ModelBehaviorError):
                    await _run(agent, "Check", transport != "ws")
            else:
                result = await _run(agent, "Check", transport != "ws")
                assert result.checkpoint_reason == _EXPIRY
                assert result.to_input_list()[-len(items) :] == items
                state = await RunState.from_string(agent, result.to_state().to_string())
                assert state.checkpoint_reason == _EXPIRY
        finally:
            if isinstance(model, OpenAIResponsesWSModel):
                await model.close()


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", ["clock", "commentary", "continue", "expiry"])
@pytest.mark.parametrize("reset", [True, False])
async def test_hosted_clock_replay_respects_explicit_continuation(
    stream: bool, case: str, reset: bool
) -> None:
    requests: list[dict[str, Any]] = []
    clock = _expired()["output"][-2:]

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        reply = get_response_obj([get_text_message("Done")], f"resp_{len(requests)}").model_dump()
        reply["status"] = "completed"
        if len(requests) == 1:
            if case == "expiry":
                return _reply(request, _expired())
            reply["output"] = [*clock]
            if case == "continue":
                reply["end_turn"] = False
            elif case == "commentary":
                reply["output"].append(_expired()["output"][3])
        return _reply(request, reply)

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(
                reasoning=Reasoning.model_validate(_NATIVE), tool_choice="required"
            ),
            reset_tool_choice=reset,
        )
        done = await _run(agent, "Check", stream)
        if case == "expiry":
            state = await RunState.from_string(agent, done.to_state().to_string())
            state.add_input([_update()])
            done = await _run(agent, state, not stream)
    assert requests[0]["tool_choice"] == "required"
    assert (
        done.final_output
        == {"clock": "", "commentary": "Checking", "continue": "Done", "expiry": "Done"}[case]
    )
    assert len(requests) == (2 if case in {"continue", "expiry"} else 1)
    if len(requests) == 2:
        assert requests[1].get("tool_choice") == (None if reset else "required")
    if case == "continue":
        assert requests[-1]["input"][-2:] == clock


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["any-llm", "litellm", "hosted-multi-agent"])
@pytest.mark.parametrize("stream", [False, True])
async def test_unsupported_adapters_reject_persistent_runs(
    adapter: str, stream: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if adapter == "any-llm":
        pytest.importorskip("any_llm")
        from tests.models.test_any_llm_model import (
            _model_bound_to_provider,
            _RecordingResponsesProvider,
            _response,
        )

        model = _model_bound_to_provider(_RecordingResponsesProvider(_response("Ignored")))
    elif adapter == "litellm":
        litellm = pytest.importorskip("litellm")
        from agents.extensions.models.litellm_model import LitellmModel

        async def unexpected_call(**kwargs: Any) -> None:
            pytest.fail("Sent an unsupported request")

        monkeypatch.setattr(litellm, "acompletion", unexpected_call)
        model = LitellmModel(model="offline")
    else:
        from tests.extensions.experimental.hosted_multi_agent.test_model import _model

        model, _ = _model()

    agent = Agent(
        name="Worker",
        model=model,
        model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
    )
    with pytest.raises(UserError, match="Persistent reasoning"):
        await _run(agent, "Check", stream)


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_direct_responses_request_uses_native_reasoning_without_runner_tools() -> None:
    requests: list[dict[str, Any]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        payload = get_response_obj([get_text_message("Done")], "resp_1").model_dump()
        payload["status"] = "completed"
        return _reply(request, payload)

    async with _mock_client(handler) as client:
        await OpenAIResponsesModel("test_model", client).get_response(
            system_instructions=None,
            input="Check",
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
        )
    assert requests[0]["reasoning"] == _NATIVE
    assert requests[0]["tools"] == [{"type": "clock"}]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    ["default", "off", "custom", "extra_args", "extra_body", "ordinary", "saved_prompt"],
)
async def test_persistent_defaults_preserve_caller_settings(mode: str) -> None:
    requests: list[dict[str, Any]] = []
    custom = [{"type": "compaction", "compact_threshold": 200000}]
    options: dict[str, Any] = {"reasoning": Reasoning.model_validate(_NATIVE)}
    if mode == "off":
        options["context_management"] = []
    elif mode == "custom":
        options["context_management"] = custom
    elif mode in ("extra_args", "extra_body"):
        options[mode] = {"context_management": custom, "instructions": "Caller override"}
    elif mode == "ordinary":
        options = {}

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        payload = get_response_obj([get_text_message("Done")], "resp_1").model_dump()
        payload["status"] = "completed"
        return _reply(request, payload)

    settings = ModelSettings(**options)
    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=settings,
            prompt={"id": "pmpt_saved"} if mode == "saved_prompt" else None,
        )
        assert (await Runner.run(agent, "Start")).final_output == "Done"
    (request,) = requests
    if mode in ("ordinary", "saved_prompt", "default"):
        assert "instructions" not in request and "context_management" not in request
    else:
        assert request["context_management"] == ([] if mode == "off" else custom)
        if mode in ("extra_args", "extra_body"):
            assert request["instructions"] == "Caller override"
        else:
            assert "instructions" not in request
    if mode == "saved_prompt":
        assert request["prompt"]["id"] == "pmpt_saved"
    assert settings == ModelSettings(**options)
    assert agent.instructions is None


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_deadline_after_compaction_retains_the_summary_on_resume(stream: bool) -> None:
    requests: list[dict[str, Any]] = []
    compacted = {"type": "compaction", "id": "cmp", "encrypted_content": "opaque summary"}
    expired = _expired()
    expired["output"].insert(0, dict(compacted, created_by="server"))
    final = get_response_obj([get_text_message("Ready")], "resp_done").model_dump()
    final["status"] = "completed"

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return _reply(request, [expired, final][len(requests) - 1])

    async with _mock_client(handler) as client:
        settings = ModelSettings(reasoning=Reasoning.model_validate(_NATIVE), store=False)
        agent = Agent(
            name="Worker", model=OpenAIResponsesModel("offline", client), model_settings=settings
        )
        result = await _run(agent, "Check", stream)
        assert result.checkpoint_reason == _EXPIRY and result.final_output is None
        state = await RunState.from_string(agent, result.to_state().to_string())
        state.add_input([_update()])
        result = await _run(agent, state, not stream)
    assert result.final_output == "Ready" and len(requests) == 2
    replay = requests[1]["input"]
    assert replay.count(compacted) == 1 and replay[-1] == _update() and replay.count(_update()) == 1
    assert replay.index(compacted) == 1
    assert result.to_input_list()[0] == {"role": "user", "content": "Check"}
    assert result.to_input_list().count(cast(TResponseInputItem, compacted)) == 1


def _done_frames(items: list[tuple[int, dict[str, Any]]], *responses: dict[str, Any]) -> list[str]:
    events = [
        {"type": "response.output_item.done", "sequence_number": i, "output_index": j, "item": item}
        for i, (j, item) in enumerate(items)
    ]
    events.extend(
        {"type": f"response.{response['status']}", "sequence_number": i, "response": response}
        for i, response in enumerate(responses, start=len(items))
    )
    return [json.dumps(event) for event in events]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("include_status", [True, False])
async def test_completed_stream_keeps_terminal_reasoning_after_tool_approval(
    include_status: bool,
) -> None:
    actions: list[str] = []

    @function_tool(needs_approval=True)
    def submit() -> str:
        actions.append("submitted")
        return "Submitted."

    call = get_response_obj([get_function_tool_call("submit", "{}")], "resp_call").model_dump()
    call["status"] = "completed"
    reasoning = {"type": "reasoning", "id": "rs", "summary": [], "encrypted_content": "final"}
    answer = get_response_obj([get_text_message("Done")], "resp_done").model_dump(
        exclude={"status"}
    )
    if include_status:
        answer["status"] = "completed"
    answer["output"].insert(0, reasoning)
    frames = _done_frames([(0, dict(reasoning, encrypted_content="earlier"))])
    frames.append(
        json.dumps({"type": "response.completed", "sequence_number": 1, "response": answer})
    )

    def handle(request: httpx2.Request) -> httpx2.Response:
        if not actions:
            return _reply(request, call)
        assert json.loads(request.content)["input"][-1] == _update()
        return httpx2.Response(
            200,
            content="".join(f"data: {frame}\n\n" for frame in frames),
            headers={"content-type": "text/event-stream"},
        )

    async with _mock_client(handle) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            tools=[submit],
            model_settings=ModelSettings(store=True, reasoning=Reasoning.model_validate(_NATIVE)),
        )
        paused = await _run(agent, "Submit", True)
        assert not actions
        state = await RunState.from_string(agent, paused.to_state().to_string())
        state.approve(state.get_interruptions()[0])
        state.add_input([_update()])
        result = await _run(agent, state, True)

    assert actions == ["submitted"]
    assert result.final_output == "Done"
    item = result.raw_responses[-1].output[0]
    assert isinstance(item, ResponseReasoningItem) and item.encrypted_content == "final"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("missing", ["all", "encrypted", "partial", "clock_pair"])
async def test_ws_continuation_uses_done_items_when_completion_omits_output(
    stream: bool, missing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _expired()
    items = first["output"]
    first.update(status="completed", incomplete_details=None, output=[], end_turn=False)
    if missing == "encrypted":
        first["output"] = _expired()["output"]
        first["output"][2].pop("encrypted_content")
    if missing == "partial":
        first["output"] = items[1::2]
    last = get_response_obj([get_text_message("Done")], "resp_final").model_dump()
    last["status"] = "completed"
    done = items
    if missing == "clock_pair":
        # Only the terminal carries the clock pair after a completed progress message.
        done = items[:-2]
        first["output"] = items[-2:]
    ws = DummyWSConnection(_done_frames(list(enumerate(done)), first, last))

    async def connect(*args: Any, **kwargs: Any) -> DummyWSConnection:
        return ws

    async with AsyncOpenAI(api_key="offline") as client:
        model = OpenAIResponsesWSModel("offline", client)
        monkeypatch.setattr(model, "_open_websocket_connection", connect)
        agent = Agent(
            name="Worker",
            model=model,
            model_settings=ModelSettings(
                reasoning=Reasoning.model_validate(_NATIVE), store=False, tool_choice="required"
            ),
        )
        try:
            result = await _run(agent, "Check", stream)
        finally:
            await model.close()
    assert result.final_output == "Done"
    assert len(result.raw_responses[0].output) == len(items)
    first_request, next_request = ws.sent_messages
    assert first_request["tool_choice"] == "required"
    assert next_request.get("tool_choice") is None
    assert next_request["input"][1:] == items


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["sse", "ws", "ws_stream"])
@pytest.mark.parametrize(
    "case",
    [
        "encrypted",
        "subset",
        "commentary",
        "final_answer",
        "pending",
        "unconfirmed",
        "identity",
        "conflict",
        "duplicate",
        "gap",
    ],
)
async def test_deadline_with_partial_terminal_output(
    transport: str, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = _expired()["output"]
    done = list(enumerate(items))
    payload = _expired()
    if case == "encrypted":
        payload["output"][2].pop("encrypted_content")
        done = [done[2]]
    elif case == "subset":
        # Items can finish out of order. Retain each exactly once in output order.
        payload["output"] = payload["output"][1::2]
        done = [*reversed(done), done[2]]
    elif case in {"commentary", "final_answer"}:
        # Only the message has a done event. The clock pair follows in the terminal frame.
        message = payload["output"].pop(3)
        if case == "final_answer":
            message["phase"] = "final_answer"
        done = [(3, message)]
    elif case in {"pending", "unconfirmed"}:
        done.append((len(items), get_function_tool_call("lookup", "{}", "pending").model_dump()))
        if case == "unconfirmed":
            payload.update(status="completed", incomplete_details=None, end_turn=False)
    elif case == "identity":
        payload["output"][2]["id"] = "different"
    elif case == "conflict":
        payload["output"][2]["encrypted_content"] = "different"
    elif case == "duplicate":
        done.insert(0, (2, items[1]))
    elif case == "gap":
        done = [(10**9, items[2])]
    frames = _done_frames(done, payload)

    async def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content="".join(f"data: {frame}\n\n" for frame in frames),
            headers={"content-type": "text/event-stream"},
        )

    async def connect(*args: Any, **kwargs: Any) -> DummyWSConnection:
        return DummyWSConnection(frames)

    async with _mock_client(handle) as client:
        model: OpenAIResponsesModel
        if transport == "sse":
            model = OpenAIResponsesModel("offline", client)
        else:
            model = OpenAIResponsesWSModel("offline", client)
            monkeypatch.setattr(model, "_open_websocket_connection", connect)
        agent = Agent(
            name="Worker",
            model=model,
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE), store=False),
        )
        try:
            if case in {"encrypted", "subset", "commentary"}:
                result = await _run(agent, "Check", transport != "ws")
                assert result.checkpoint_reason == _EXPIRY
                assert result.to_input_list()[1:] == items
                state = await RunState.from_string(agent, result.to_state().to_string())
                assert state.checkpoint_reason == _EXPIRY
                assert [
                    entry["raw_item"]["id"] for entry in state.to_json()["generated_items"]
                ] == [item["id"] for item in items]
            else:
                with pytest.raises(ModelBehaviorError):
                    await _run(agent, "Check", transport != "ws")
        finally:
            if isinstance(model, OpenAIResponsesWSModel):
                await model.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["pause", "continue", "tool"])
async def test_failed_stream_keeps_later_server_acceptance(decision: str) -> None:
    from agents.run import CallModelData, ModelInputData

    class FailAfterUpdate(RunHooks[Any]):
        async def on_llm_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
        ) -> None:
            if response.response_id == "resp_update":
                raise RuntimeError("after update")

    @function_tool
    async def lookup() -> str:
        return "Found"

    model = ScriptedModel(
        [
            ModelStep(response_id="resp_start", checkpoint_reason=_EXPIRY),
            ModelStep(
                response_id="resp_text", output=[get_text_message("Working")], end_turn=False
            ),
            ModelStep(
                response_id="resp_update",
                output=[get_function_tool_call("lookup", "{}", "call_1")]
                if decision == "tool"
                else [get_text_message("Still working")],
                checkpoint_reason=_EXPIRY if decision == "pause" else None,
                end_turn=False if decision == "continue" else None,
            ),
            [get_text_message("Done")],
        ]
    )
    agent = Agent(
        name="Worker",
        model=model,
        tools=[lookup],
        model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)),
    )
    state = (await Runner.run(agent, "Start", auto_previous_response_id=True)).to_state()
    state.add_input("Continue")
    state.add_input([_update()])

    def text_first(data: CallModelData[Any]) -> ModelInputData:
        if len(model.calls) == 1:
            return ModelInputData(
                input=data.model_data.input[:1], instructions=data.model_data.instructions
            )
        return data.model_data

    failed = Runner.run_streamed(
        agent,
        state,
        hooks=FailAfterUpdate(),
        run_config=RunConfig(call_model_input_filter=text_first),
    )
    with pytest.raises(RuntimeError, match="after update"):
        async for _ in failed.stream_events():
            pass
    assert model.calls[1].input == [{"role": "user", "content": "Continue"}]
    assert model.calls[2].input == [_update()]
    saved = failed.to_state().to_json()
    assert saved["previous_response_id"] == failed.last_response_id == "resp_update"
    assert [r.response_id for r in failed.raw_responses] == [
        "resp_start",
        "resp_text",
        "resp_update",
    ]
    assert saved["model_responses"] == state.to_json()["model_responses"]
    restored = await RunState.from_json(agent, saved)
    assert restored.pending_input == []
    result = await Runner.run(agent, restored)
    if decision == "pause":
        assert result.checkpoint_reason == _EXPIRY and result.final_output is None
        assert len(model.calls) == 3
    else:
        assert result.final_output == "Done" and len(model.calls) == 4
        assert model.calls[-1].previous_response_id == "resp_update"
        assert model.calls[-1].input == (
            [{"type": "function_call_output", "call_id": "call_1", "output": "Found"}]
            if decision == "tool"
            else []
        )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["sse", "ws", "ws_stream"])
@pytest.mark.parametrize(
    "case",
    [
        "unrequested_update",
        "compaction_update",
        "conflicting_update",
        "terminal_update_conflict",
        "encrypted",
        "partial",
        "continuation",
        "implicit_continuation",
        "shell",
        "shell_done",
        "hosted_shell",
        "hosted_shell_done",
        "final_prefix",
        "anchored_final",
        "no_id",
        "partial_no_id",
        "done_only",
        "done_status",
        "terminal_status",
        "in_progress",
        "incomplete",
        "unconfirmed",
        "conflict",
        "trailing",
        "duplicate",
        "bad_echo",
        "cancelled",
    ],
)
async def test_persistent_tool_turn_replays_completed_items(
    transport: str, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.testing_processor import fetch_ordered_spans

    actions: list[str] = []

    @function_tool
    async def lookup() -> str:
        actions.append("lookup")
        return "found"

    call = get_function_tool_call("lookup", "{}", "call_1").model_dump(exclude_none=True)
    prefix_only = case in {"continuation", "implicit_continuation", "final_prefix"}
    if prefix_only or case in {"encrypted", "partial"}:
        call.update(id="fc_1", status="completed")
    else:
        call.pop("id")
    shell = None
    if case in {"shell", "shell_done", "hosted_shell", "hosted_shell_done"}:
        shell = (
            ShellTool(environment={"type": "container_auto"})
            if case.startswith("hosted")
            else ShellTool(
                executor=lambda _: pytest.fail("Shell needs approval"), needs_approval=True
            )
        )
        call = cast(dict[str, Any], make_shell_call("shell_1", status="completed"))
        # The registered tool determines who runs the command, even if the response says local.
        call["environment"] = {"type": "local"}
    items = [*_expired()["output"], call]
    first = get_response_obj([], "resp_work").model_dump()
    first.update(status="completed", output=[call])
    first["usage"].update(input_tokens=12, output_tokens=16, total_tokens=28)
    unrequested = case in {
        "unrequested_update",
        "compaction_update",
        "conflicting_update",
        "terminal_update_conflict",
    }
    if unrequested:
        update = {"type": "configuration_update", "id": "cu", "text": {"format": {"type": "text"}}}
        items = [update, call]
        if case == "compaction_update":
            items.insert(0, {"type": "compaction", "id": "cmp", "encrypted_content": "summary"})
        elif case == "conflicting_update":
            first["output"] = [dict(_update(), id="cu"), call]
        elif case == "terminal_update_conflict":
            items = [dict(call, arguments='{"unexpected":true}')]
            first["output"] = [call, update]
    elif case == "encrypted":
        first["output"] = [*_expired()["output"], call]
        first["output"][2].pop("encrypted_content")
    elif prefix_only or case == "anchored_final":
        if case != "implicit_continuation":
            first["end_turn"] = False
        if case in {"final_prefix", "anchored_final"}:
            items[3]["phase"] = "final_answer"
    elif case == "no_id":
        first.update(end_turn=False, output=items)
    elif case == "done_status":
        items[-1] = dict(call, status="completed")
    elif case == "terminal_status":
        first["output"] = [dict(call, status="completed")]
    elif case in {"done_only", "in_progress", "incomplete"}:
        call["status"] = "completed" if case == "done_only" else case
        first["output"] = []
    elif case == "unconfirmed":
        items.append(dict(call, call_id="call_2"))
    elif case == "conflict":
        first["output"] = [dict(call, arguments='{"unexpected":true}')]
    elif case == "trailing":
        # The runner treats the last message as the answer, even if it's commentary.
        first["output"] = [get_text_message("Terminal").model_dump()]
        extra = dict(get_text_message("Unconfirmed").model_dump(), id="extra", phase="commentary")
        items = [*first["output"], extra]
    elif case == "duplicate":
        # A rejected empty terminal must stay empty, not inherit the conflicting calls.
        first["output"] = []
        items = [call, call]
    elif case == "cancelled":
        first.update(status="cancelled", output=[])
        items = [call]
    elif case == "bad_echo":
        # A rejected terminal should not be parsed a second time as a successful response.
        first["output"] = [
            {
                "type": "configuration_update",
                "id": "cu",
                "text": {"format": {"type": "json_schema"}},
            }
        ]
    last = get_response_obj([get_text_message("Done")], "resp_final").model_dump()
    last["status"] = "completed"
    # A populated terminal may confirm a call without a done event for that slot.
    omit_call = (
        prefix_only
        or case in {"shell", "hosted_shell"}
        or (unrequested and case != "terminal_update_conflict")
    )
    done_items = items[:-1] if omit_call else items
    frames = _done_frames(list(enumerate(done_items)), first)
    if case == "cancelled":
        # Only the event envelope claims success, not the embedded response.
        frames[-1] = json.dumps(dict(json.loads(frames[-1]), type="response.completed"))
    ws = DummyWSConnection([*frames, *_done_frames([], last)])
    requests: list[dict[str, Any]] = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        if len(requests) > 1:
            return _reply(request, last)
        return httpx2.Response(
            200,
            content="".join(f"data: {frame}\n\n" for frame in frames),
            headers={"content-type": "text/event-stream"},
        )

    async def connect(*args: Any, **kwargs: Any) -> DummyWSConnection:
        return ws

    async with _mock_client(handle) as client:
        model: OpenAIResponsesModel
        if transport == "sse":
            model = OpenAIResponsesModel("offline", client)
        else:
            model = OpenAIResponsesWSModel("offline", client)
            monkeypatch.setattr(model, "_open_websocket_connection", connect)
            requests = ws.sent_messages
        agent = Agent(
            name="Worker",
            model=model,
            tools=[shell or lookup],
            model_settings=ModelSettings(
                reasoning=None if unrequested else Reasoning.model_validate(_NATIVE), store=False
            ),
        )
        try:
            if case in {
                "in_progress",
                "incomplete",
                "unconfirmed",
                "conflicting_update",
                "terminal_update_conflict",
                "final_prefix",
                "anchored_final",
                "hosted_shell",
                "hosted_shell_done",
                "conflict",
                "trailing",
                "duplicate",
                "bad_echo",
                "cancelled",
            }:
                failed = Runner.run_streamed(agent, "Check") if transport != "ws" else None
                terminals = []
                with pytest.raises(ModelBehaviorError, match="response.completed") as exc:
                    if failed is None:
                        await Runner.run(agent, "Check")
                    else:
                        async for event in failed.stream_events():
                            if (
                                isinstance(event, RawResponsesStreamEvent)
                                and event.data.type == "response.completed"
                            ):
                                terminals.append(event.data.response)
                if failed is not None:
                    (rejected,) = terminals
                    assert rejected.usage is not None and rejected.usage.total_tokens == 28
                    assert [i.type for i in rejected.output] == [i["type"] for i in first["output"]]
                    assert failed.final_output is None and failed.checkpoint_reason is None
                    assert terminal_metadata_for_result(failed).terminal_state == "failed"
                assert exc.value.run_data is not None and exc.value.run_data.raw_responses == []
                usage = exc.value.run_data.context_wrapper.usage
                assert (usage.requests, usage.total_tokens) == (1, 28)
                (span,) = [s for s in fetch_ordered_spans() if s.span_data.type == "response"]
                assert span.error is not None and span.span_data.response is None
                assert span.span_data.usage["total_tokens"] == 28
                assert actions == [] and len(requests) == 1
                return
            result = await _run(agent, "Check", transport != "ws")
        finally:
            if isinstance(model, OpenAIResponsesWSModel):
                await model.close()

    if shell is not None:
        assert len(result.interruptions) == len(requests) == 1
        assert result.final_output is None and not actions
        assert result.to_input_list()[1:-1] == items[:-1]
        return
    assert result.final_output == "Done" and actions == ["lookup"]
    assert len(requests) == 2
    replay = requests[1]["input"]
    if case in {"done_status", "terminal_status"}:
        # The terminal copy decides whether to include the optional status.
        assert replay[1:-1] == [*items[:-1], *first["output"]]
    else:
        assert replay[1:-1] == items
    assert replay[-1] == {"type": "function_call_output", "call_id": "call_1", "output": "found"}


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"status": "cancelled"},
        {"status": "in_progress"},
        {
            "status": "completed",
            "output": [
                dict(get_function_tool_call("lookup", "{}").model_dump(), status="incomplete")
            ],
        },
        {"status": "completed", "error": {"code": "server_error", "message": "failed"}},
    ],
)
@pytest.mark.parametrize("effort_echo", [False, True])
async def test_replayable_http_response_must_confirm_success(
    fields: dict[str, Any], effort_echo: bool
) -> None:
    class Hooks(RunHooks):
        async def on_llm_end(self, *args: Any, **kwargs: Any) -> None:
            pytest.fail("An unfinished response must not reach a response hook.")

    @function_tool
    def lookup() -> str:
        pytest.fail("An unfinished response must not execute a tool.")

    update: TResponseInputItem = {"type": "configuration_update", "reasoning": {"effort": "high"}}

    async def handle(request: httpx2.Request) -> httpx2.Response:
        response = get_response_obj(
            [get_function_tool_call("lookup", "{}")], "resp_failed"
        ).model_dump()
        response.update(fields)
        if effort_echo:
            response["output"] = [
                {"type": "compaction", "id": "cmp", "encrypted_content": "summary"},
                dict(update, id="cu"),
                *response["output"],
            ]
        return _reply(request, response)

    async with _mock_client(handle) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(
                reasoning=None if effort_echo else Reasoning.model_validate(_NATIVE)
            ),
            tools=[lookup],
        )
        with pytest.raises(ModelBehaviorError, match="status=") as failed:
            await Runner.run(agent, [update] if effort_echo else "Check", hooks=Hooks())
        assert failed.value.run_data is not None
        assert failed.value.run_data.context_wrapper.usage.requests == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_tool_hook_failure_keeps_completed_clock_exchange(stream: bool) -> None:
    actions: list[str] = []
    requests: list[dict[str, Any]] = []

    @function_tool
    async def record() -> str:
        actions.append("record")
        return "ok"

    class Hooks(RunHooks[Any]):
        async def on_tool_end(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("after record")

    pause = dict(_expired(), output=[])
    items = _expired()["output"]
    items.pop(3)  # The reasoning immediately precedes the hosted clock call.
    items[0]["reason"] = "updated"
    items.append(get_function_tool_call("record", "{}", "call_1").model_dump(exclude_none=True))
    work = get_response_obj([], "resp_work").model_dump()
    done = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
    replies = [pause, dict(work, status="completed", output=items), dict(done, status="completed")]

    async def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return _reply(request, replies[len(requests) - 1])

    async with _mock_client(handle) as client:
        agent = Agent(
            name="Worker",
            tools=[record],
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE), store=False),
        )
        state = (await Runner.run(agent, "Start")).to_state()
        state.add_input([_update()])
        with pytest.raises(UserError, match="after record"):
            await _run(agent, state, stream, hooks=Hooks())
        restored = await RunState.from_string(agent, state.to_string())
        result = await _run(agent, restored, not stream)

    assert actions == ["record"] and result.final_output == "Done"
    assert [r.response_id for r in result.raw_responses] == ["resp_pause", "resp_work", "resp_done"]
    replay = requests[2]["input"]
    assert replay[2:-1] == items
    assert replay[-1] == {"type": "function_call_output", "call_id": "call_1", "output": "ok"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_omitted_input_stays_pending_after_recovering_an_accepted_checkpoint(
    stream: bool,
) -> None:
    from agents.run import CallModelData, ModelInputData

    def omit_input(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(input=[], instructions=data.model_data.instructions)

    model = ScriptedModel(
        [
            ModelStep(response_id="first", checkpoint_reason="pause"),
            ModelStep(response_id="second", checkpoint_reason="pause"),
        ]
    )
    agent = Agent(name="Worker", model=model)
    state = (await Runner.run(agent, "Start", auto_previous_response_id=True)).to_state()
    state.add_input("Continue")
    pending = state.pending_input
    with pytest.raises(RuntimeError, match="after response"):
        await _run(
            agent,
            state,
            stream,
            hooks=_FailAfterAcceptance(),
            run_config=RunConfig(call_model_input_filter=omit_input),
        )
    assert model.calls[1].input == []
    restored = await RunState.from_string(agent, state.to_string())
    result = await _run(agent, restored, not stream)
    assert len(model.calls) == 2 and result.checkpoint_reason == "pause"
    assert result.last_response_id == "second"
    assert result.to_state().pending_input == pending


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("decision", ["checkpoint", "tool"])
async def test_server_response_survives_a_later_hook_failure(stream: bool, decision: str) -> None:
    actions: list[str] = []

    @function_tool(needs_approval=True)
    async def inspect_data() -> str:
        actions.append("inspect")
        return "ok"

    @function_tool
    async def record() -> str:
        actions.append("record")
        return "saved"

    class Hooks(RunHooks[Any]):
        async def on_llm_end(self, context: Any, agent: Any, response: ModelResponse) -> None:
            if response.checkpoint_reason:
                raise RuntimeError("after expiry")

        async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: Any) -> None:
            if tool.name == "record":
                raise RuntimeError("after recording")

    commentary = get_text_message("Latest commentary").model_copy(
        update={"id": "msg_latest", "phase": "commentary"}
    )
    latest = (
        ModelStep(response_id="latest", output=[commentary], checkpoint_reason=_EXPIRY)
        if decision == "checkpoint"
        else ModelStep(
            response_id="latest", output=[get_function_tool_call("record", "{}", "write")]
        )
    )
    model = ScriptedModel(
        [
            ModelStep(response_id="pause", checkpoint_reason=_EXPIRY),
            ModelStep(
                response_id="review", output=[get_function_tool_call("inspect_data", "{}", "read")]
            ),
            ModelStep(response_id="progress", output=[get_text_message("Working")], end_turn=False),
            latest,
            ModelStep(response_id="done", output=[get_text_message("Done")]),
        ]
    )
    agent = Agent(
        name="Worker",
        model=model,
        tools=[inspect_data, record],
        model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE), store=True),
    )
    state = (
        await Runner.run(agent, "Start", max_turns=5, auto_previous_response_id=True)
    ).to_state()
    state.add_input([_update()])
    approval = await _run(agent, state, stream)
    state = await RunState.from_string(agent, approval.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    with pytest.raises((RuntimeError, UserError), match="after expiry|after recording"):
        await _run(agent, state, stream, hooks=Hooks())

    restored = await RunState.from_string(agent, state.to_string())
    result = await _run(agent, restored, not stream)
    assert actions == (["inspect"] if decision == "checkpoint" else ["inspect", "record"])
    if decision == "checkpoint":
        assert result.checkpoint_reason == _EXPIRY and len(model.calls) == 4
        recovered_state = result.to_state()
        assert recovered_state.has_remaining_turns
        saved = recovered_state.to_json()
        for history in (
            result.to_input_list(),
            [item["raw_item"] for item in saved["generated_items"]],
            [item["raw_item"] for item in saved["session_items"]],
        ):
            [recovered] = [item for item in history if item.get("id") == "msg_latest"]
            assert recovered["phase"] == "commentary"
        return
    assert result.final_output == "Done" and len(model.calls) == 5
    assert model.calls[-1].previous_response_id == "latest"
    assert model.calls[-1].input == [
        {"type": "function_call_output", "call_id": "write", "output": "saved"}
    ]
    assert not result.to_state().has_remaining_turns
    saved = result.to_state().to_json()
    for history in (
        result.to_input_list(),
        result.to_input_list(mode="normalized"),
        [item["raw_item"] for item in saved["generated_items"]],
        [item["raw_item"] for item in saved["session_items"]],
    ):
        pair = [item for item in history if item.get("call_id") == "write"]
        assert [item["type"] for item in pair] == ["function_call", "function_call_output"]
        assert pair[1].get("output") == "saved"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_retry_after_approval_keeps_later_progress(stream: bool, stored: bool) -> None:
    actions: list[str] = []

    @function_tool(needs_approval=True)
    async def inspect_data() -> str:
        actions.append("inspect")
        return "ok"

    model = ScriptedModel(
        [
            ModelStep(response_id="resp_pause", checkpoint_reason=_EXPIRY),
            ModelStep(
                response_id="resp_approval",
                output=[get_function_tool_call("inspect_data", "{}", "call_1")],
            ),
            ModelStep(
                response_id="resp_progress", output=[get_text_message("Working")], end_turn=False
            ),
            RuntimeError("unavailable"),
            ModelStep(response_id="resp_done", output=[get_text_message("Done")]),
        ]
    )
    agent = Agent(
        name="Worker",
        model=model,
        tools=[inspect_data],
        model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE), store=stored),
    )
    session = None if stored else SimpleListSession()
    paused = await Runner.run(
        agent, "Start", session=session, max_turns=4, auto_previous_response_id=stored
    )
    state = paused.to_state()
    state.add_input([_update()])
    pending = await _run(agent, state, stream, session=session)
    state = await RunState.from_string(agent, pending.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    with pytest.raises(RuntimeError, match="unavailable"):
        await _run(agent, state, stream, session=session)

    restored = await RunState.from_string(agent, state.to_string())
    done = await _run(agent, restored, not stream, session=session)
    assert done.final_output == "Done" and actions == ["inspect"]
    assert done.to_state().to_json()["current_turn"] == 4
    assert [r.response_id for r in done.raw_responses] == [
        "resp_pause",
        "resp_approval",
        "resp_progress",
        "resp_done",
    ]
    assert model.calls[-1].previous_response_id == ("resp_progress" if stored else None)
    assert model.calls[-1].input == model.calls[-2].input
    if session is not None:
        assert [item.get("role") or item.get("type") for item in await session.get_items()] == [
            "user",
            "configuration_update",
            "function_call",
            "function_call_output",
            "assistant",
            "assistant",
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", ["replay", "stored", "accepted"])
@pytest.mark.parametrize("serialize", [False, True])
@pytest.mark.parametrize("delegate", [False, True])
async def test_retry_after_continued_tool_turn_keeps_its_output(
    stream: bool, mode: str, serialize: bool, delegate: bool
) -> None:
    stored = mode != "replay"
    actions: list[str] = []

    @function_tool
    async def lookup() -> str:
        actions.append("lookup")
        return "Found"

    calls = [get_function_tool_call("lookup", "{}", "call_1")]
    if delegate:
        calls.append(get_function_tool_call("transfer_to_delegate", "{}", "handoff"))
    model = ScriptedModel(
        [
            ModelStep(response_id="resp_pause", checkpoint_reason=_EXPIRY),
            ModelStep(
                response_id="resp_work", output=[get_text_message("Working")], end_turn=False
            ),
            ModelStep(response_id="resp_tool", output=calls, end_turn=True),
            RuntimeError("unavailable"),
            ModelStep(response_id="resp_done", output=[get_text_message("Done")]),
        ]
    )
    agent = Agent(
        name="Worker",
        model=model,
        tools=[lookup],
        handoffs=[Agent(name="Delegate", model=model)] if delegate else [],
        model_settings=ModelSettings(reasoning=Reasoning.model_validate(_NATIVE), store=stored),
    )
    paused = await Runner.run(agent, "Start", max_turns=4, auto_previous_response_id=stored)
    state = paused.to_state()
    state.add_input([_update()])
    if mode == "accepted":
        with pytest.raises(RuntimeError, match="after response"):
            await _run(agent, state, stream, hooks=_FailAfterAcceptance())
        state = await RunState.from_string(agent, state.to_string())
    with pytest.raises(RuntimeError, match="unavailable"):
        await _run(agent, state, stream)
    assert actions == ["lookup"]

    if serialize:
        state = await RunState.from_string(agent, state.to_string())
    assert state.checkpoint_reason is None
    done = await _run(agent, state, stream)
    assert done.final_output == "Done" and len(model.calls) == 5
    assert done.last_agent.name == ("Delegate" if delegate else "Worker")
    assert actions == ["lookup"]
    retry = model.calls[-1]
    assert retry.previous_response_id == ("resp_tool" if stored else None)
    items = cast(list[dict[str, Any]], retry.input)
    output = {"type": "function_call_output", "call_id": "call_1", "output": "Found"}
    if delegate:
        assert [item["type"] for item in items if item.get("call_id") == "handoff"] == (
            ["function_call_output"] if stored else ["function_call", "function_call_output"]
        )
    if stored:
        assert [item for item in items if item.get("call_id") != "handoff"] == [output]
    else:
        assert [item["type"] for item in items if item.get("call_id") == "call_1"] == [
            "function_call",
            "function_call_output",
        ]
        assert output in items
    assert done.to_state().to_json()["current_turn"] == 4
    assert [(r.response_id, r.end_turn, r.checkpoint_reason) for r in done.raw_responses] == [
        ("resp_pause", None, _EXPIRY),
        ("resp_work", False, None),
        ("resp_tool", True, None),
        ("resp_done", None, None),
    ]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["response", "stream", "split"])
@pytest.mark.parametrize("mode", ["continue", "memory", "restored", "plain"])
async def test_compaction_format_echo_preserves_wire_keys(transport: str, mode: str) -> None:
    from pydantic import BaseModel

    class Answer(BaseModel):
        # The wire key is "schema", but a user-defined property can still be "schema_".
        schema_: str

    requests: list[dict[str, Any]] = []
    echo: dict[str, Any] = {"type": "configuration_update", "id": "cu"}
    compacted = {"type": "compaction", "id": "cmp", "encrypted_content": "summary"}
    plain = mode == "plain"
    stream = transport != "response"

    async def handle(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            echo["text"] = {"format": {"type": "text"} if plain else body["text"]["format"]}
            first = _expired()
            first["output"][:0] = [compacted, echo]
            if mode == "continue":
                first.update(status="completed", incomplete_details=None, end_turn=False)
            return _reply(request, first, split_update=transport == "split")
        message = get_text_message("Done" if plain else '{"schema_":"Done"}')
        final = get_response_obj([message], "resp_done").model_dump()
        return _reply(request, dict(final, status="completed"))

    async with _mock_client(handle) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            output_type=None if plain else Answer,
            model_settings=ModelSettings(
                store=False,
                reasoning=Reasoning.model_validate(_NATIVE),
                context_management=[{"type": "compaction", "compact_threshold": 200000}],
            ),
        )
        result = await _run(agent, "Check", stream)
        if mode != "continue":
            assert result.checkpoint_reason == _EXPIRY
            state = result.to_state()
            if mode != "memory":
                saved = state.to_string()
                state = await RunState.from_string(agent, saved)
                assert json.loads(saved)["model_responses"][0]["output"][1] == echo
            state.add_input([_update()])
            result = await _run(agent, state, not stream)

    assert result.final_output == ("Done" if plain else Answer(schema_="Done"))
    assert len(requests) == 2
    assert [item for item in requests[1]["input"] if item.get("id") == "cu"] == [echo]
    assert [item for item in result.to_input_list() if item.get("id") == "cu"] == [echo]

    # Keep the provider-specific echo out of the released output type while preserving replay.
    response = result.raw_responses[0]
    assert all(getattr(item, "id", None) != "cu" for item in response.output)
    assert response.to_input_items()[1] == echo


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_effort_input_alone_in_a_conversation_keeps_the_released_schema(stream: bool) -> None:
    agent = Agent(name="Worker", model=ScriptedModel([[get_text_message("Done")]]))
    update: TResponseInputItem = {"type": "configuration_update", "reasoning": {"effort": "low"}}
    result = await _run(agent, [update], stream, conversation_id="conv_1")
    assert result.to_state().to_json()["$schemaVersion"] == "1.26"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["response", "stream", "split"])
@pytest.mark.parametrize("mode", ["effort", "combined", "stored"])
async def test_compaction_echo_preserves_app_effort(transport: str, mode: str) -> None:
    @function_tool(needs_approval=True)
    def check() -> str:
        return "ok"

    update = {"type": "configuration_update", "reasoning": {"effort": "high"}}
    echo: dict[str, Any] = dict(update, id="cu")
    items = [update]
    stored = mode == "stored"
    if mode == "combined":
        echo["text"] = {"format": {"type": "text"}}
        items.append({"type": "configuration_update", "text": echo["text"]})
    summary = {"type": "compaction", "id": "cmp", "encrypted_content": "summary"}
    calls = 0

    def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        if calls == 1:
            assert body["input"][: len(items)] == items
            reply = get_response_obj(
                [get_function_tool_call("check", "{}", "work")], "resp_check"
            ).model_dump()
        else:
            if stored:
                assert body["previous_response_id"] == "resp_check"
                assert update not in body["input"]
            else:
                assert body["input"].count(echo) == 1
                assert body["input"][body["input"].index(echo) - 1] == summary
            reply = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
        if calls == (2 if stored else 1):
            reply["output"][:0] = [summary, echo]
        return _reply(request, dict(reply, status="completed"), split_update=transport == "split")

    async with _mock_client(handle) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(
                reasoning=Reasoning(effort="low"),
                context_management=[{"type": "compaction", "compact_threshold": 200000}],
            ),
            tools=[check],
        )
        stream = transport != "response"
        result = await _run(
            agent,
            [*items, {"role": "user", "content": "Check"}],
            stream,
            auto_previous_response_id=stored,
        )
        state = await RunState.from_string(agent, result.to_state().to_string())
        state.approve(state.get_interruptions()[0])
        done = await _run(agent, state, not stream)
        assert done.final_output == "Done"
        assert calls == 2
        assert done.raw_responses[1 if stored else 0].to_input_items()[:2] == [summary, echo]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("filtered", [False, True])
async def test_timing_handoff_replay_and_session(stream: bool, filtered: bool) -> None:
    deadline, reminder, _, _, call, output = Response.model_validate(_expired()).output
    transfer = get_function_tool_call("transfer_to_receiver", "{}", "transfer")
    items = [deadline, reminder, call, output, transfer]
    step = get_exact_output_stream_step(items) if stream else ModelStep(output=items)
    source = ScriptedModel([step])
    receiver = ScriptedModel([[get_text_message("Done")]])
    target = Agent(name="Receiver", model=receiver)
    agent = Agent(
        name="Source",
        model=source,
        handoffs=[handoff(target, input_filter=remove_all_tools if filtered else None)],
    )
    session = SimpleListSession()

    result = await _run(agent, "Check", stream, session=session)

    assert result.final_output == "Done"
    received = receiver.calls[0].input
    assert received[0] == {"role": "user", "content": "Check"}
    timing = ["reasoning_deadline", "current_time_reminder", "clock_call", "clock_call_output"]
    for history in (received, await session.get_items()):
        actual = [item.get("type") for item in history if item.get("type") in timing]
        assert actual == ([] if filtered else timing)


@pytest.mark.asyncio
async def test_timing_handoff_filters_input_admitted_after_checkpoint() -> None:
    transfer = get_function_tool_call("transfer_to_receiver", "{}", "transfer")
    source = ScriptedModel([ModelStep(checkpoint_reason="pause"), [transfer]])
    receiver = ScriptedModel([[get_text_message("Done")]])
    target = Agent(name="Receiver", model=receiver)
    agent = Agent(
        name="Source", model=source, handoffs=[handoff(target, input_filter=remove_all_tools)]
    )
    paused = await Runner.run(agent, "Check")
    state = paused.to_state()
    reminder = _expired()["output"][1]
    message: TResponseInputItem = {"role": "user", "content": "Continue"}
    state.add_input([reminder, message])

    await Runner.run(agent, state)

    assert source.calls[-1].input[-2:] == [reminder, message]
    assert receiver.calls[0].input == [{"role": "user", "content": "Check"}, message]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("timing", [False, True], ids=["format-echo", "reminder"])
async def test_filtered_provider_output_still_needs_a_capable_reader(timing: bool) -> None:
    record = (
        _expired()["output"][1]
        if timing
        else {"type": "configuration_update", "id": "cu", "text": {"format": {"type": "text"}}}
    )

    @function_tool(needs_approval=True)
    def check() -> str:
        return "ok"

    model = ScriptedModel([[get_function_tool_call("check", "{}", "review")]])
    target = Agent(name="Receiver", model=model, tools=[check])

    def handler(request: httpx2.Request) -> httpx2.Response:
        call = get_function_tool_call("transfer_to_receiver", "{}", "transfer")
        response = get_response_obj([call], "resp_transfer").model_dump()
        response["output"][:0] = [
            {"type": "compaction", "id": "cmp", "encrypted_content": "summary"},
            record,
        ]
        return _reply(request, dict(response, status="completed"))

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Source",
            model=OpenAIResponsesModel("offline", client),
            handoffs=[handoff(target, input_filter=lambda data: data.clone(new_items=()))],
        )
        result = await Runner.run(agent, "Check")
        assert record not in result.to_input_list()
        saved = result.to_state().to_json()
        assert record in saved["model_responses"][0]["output"]
        assert saved["$schemaVersion"] == "1.29"
        restored = await RunState.from_json(agent, saved)
        assert [call.call_id for call in restored.get_interruptions()] == ["review"]
        saved["$schemaVersion"] = "1.26"
        saved.pop("mcp_approval_agents")
        with pytest.raises(UserError, match="provider items require"):
            await RunState.from_json(agent, saved)


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("staged", [False, True])
async def test_direct_chat_rejects_deadlines_before_dispatch(stream: bool, staged: bool) -> None:
    async with _mock_client(lambda _: pytest.fail("Sent an unsupported request")) as client:
        model = OpenAIChatCompletionsModel("offline", client)
        settings = (
            ModelSettings()
            if staged
            else ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))
        )
        task = [dict(_update(), id="private")] if staged else "Check"
        args = (None, task, settings, [], None, [], ModelTracing.DISABLED)
        with pytest.raises(UserError, match="Responses API adapter") as error:
            if stream:
                await anext(model.stream_response(*args))
            else:
                await model.get_response(*args)
        assert "private" not in str(error.value)


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_expiry_requires_a_fresh_filtered_renewal(stream: bool, stored: bool) -> None:
    from agents.run import CallModelData, ModelInputData

    # Inspect the serialized Responses delta as well as local Session admission.
    requests: list[dict[str, Any]] = []
    session = None if stored else SimpleListSession()
    update = _update()

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return _reply(request, dict(_expired(), output=[]))
        done = get_response_obj([get_text_message("Done")], "done").model_dump()
        return _reply(request, dict(done, status="completed"))

    def omit_last(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(input=data.model_data.input[:-1], instructions=None)

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=_NATIVE, store=stored),
        )
        paused = await Runner.run(
            agent, [update], max_turns=2, session=session, auto_previous_response_id=stored
        )
        state = paused.to_state()
        with pytest.raises(UserError, match="renewal"):
            await _run(agent, state, stream, session=session)
        state.add_input([update])
        with pytest.raises(UserError, match="renewal"):
            await _run(
                agent,
                state,
                stream,
                session=session,
                run_config=RunConfig(call_model_input_filter=omit_last),
            )
        assert len(requests) == 1
        assert state.checkpoint_reason == _EXPIRY and state.has_remaining_turns
        assert state.pending_input == [update]
        if session:
            assert await session.get_items() == [update]
        restored = await RunState.from_string(agent, state.to_string())
        done = await _run(agent, restored, stream, session=session)
        assert done.final_output == "Done" and not done.to_state().has_remaining_turns
        assert len(requests) == 2
        if stored:
            assert requests[-1]["previous_response_id"] == "resp_pause"
            assert requests[-1]["input"] == [update]
        else:
            assert requests[-1]["input"] == [update, update]
            assert session and (await session.get_items()).count(update) == 2


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_renewal_tracks_the_filtered_occurrence_across_empty_pauses(stream: bool) -> None:
    from agents.run import CallModelData, ModelInputData

    # Empty provider output leaves no item separating the two renewals in replay.
    requests: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        if len(requests) <= 2:
            return _reply(request, dict(_expired(), id=f"pause_{len(requests)}", output=[]))
        return _reply(
            request,
            dict(get_response_obj([get_text_message("Done")]).model_dump(), status="completed"),
        )

    class DropRenewal(RunHooks[Any]):
        async def on_llm_start(
            self,
            context: RunContextWrapper[Any],
            agent: Agent[Any],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            input_items.pop()

    def copy_last(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(input=[dict(data.model_data.input[-1])], instructions=None)

    def keep_last(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(input=data.model_data.input[-1:], instructions=None)

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=_NATIVE),
            output_guardrails=[_allow_output],
        )
        state = (await Runner.run(agent, "Check", max_turns=3)).to_state()
        state.add_input([_update()])
        config = RunConfig(call_model_input_filter=copy_last)
        with pytest.raises(RuntimeError, match="after response"):
            await _run(agent, state, stream, run_config=config, hooks=_FailAfterAcceptance())
        recovered = await RunState.from_string(agent, state.to_string())
        again = await _run(agent, recovered, not stream)
        assert again.checkpoint_reason == _EXPIRY and again.last_response_id == "pause_2"
        assert len(requests) == 2
        state = await RunState.from_string(agent, again.to_state().to_string())
        with pytest.raises(UserError, match="renewal"):
            await _run(agent, state, stream)
        state.add_input([_update()])
        with pytest.raises(UserError, match="renewal"):
            await _run(agent, state, stream, run_config=config)
        with pytest.raises(UserError, match="renewal"):
            await _run(agent, state, stream, hooks=DropRenewal())
        assert len(requests) == 2 and state.pending_input == [_update()]
        with pytest.raises(RuntimeError, match="after response"):
            await _run(
                agent,
                state,
                stream,
                run_config=RunConfig(call_model_input_filter=keep_last),
                hooks=_FailAfterAcceptance(),
            )
        done = await _run(agent, await RunState.from_string(agent, state.to_string()), not stream)
        assert done.final_output == "Done" and len(requests) == 3
        assert len(done.output_guardrail_results) == 1
        assert requests[-1]["input"] == [_update()]
        assert done.to_input_list().count(_update()) == 2


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["rejected", "lost_ack", "ambiguous", "stop", "with_skill"])
async def test_renewal_session_append_reconciles_across_workers(outcome: str) -> None:
    # Only the adapter can report the actual dispatch boundary after the write.
    requests: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return _reply(request, dict(_expired(), output=[]))
        return _reply(
            request,
            dict(get_response_obj([get_text_message("Done")]).model_dump(), status="completed"),
        )

    class Session(SimpleListSession):
        armed = False

        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if self.armed and items == [_update()]:
                self.armed = False
                if outcome != "rejected":
                    await super().add_items(items)
                if outcome == "stop":
                    failed.cancel(mode="after_turn")
                    return
                raise RuntimeError("lost acknowledgement")
            await super().add_items(items)

    async with _mock_client(handler) as client:
        session = Session()
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=_NATIVE),
        )
        if outcome == "with_skill":
            from agents.skills import Skill

            skill = Skill.from_markdown(
                "---\nname: status\ndescription: Check status\n---\nCheck status"
            )
            agent = agent.clone(skills=[skill])
        # Only a short read proves the length of the entire preceding history.
        prior = [_update()] * (2 if outcome == "ambiguous" else 1)
        state = (await Runner.run(agent, prior, session=session, max_turns=2)).to_state()
        state.add_input([_update()])
        session.armed = True
        failed = Runner.run_streamed(agent, state, session=session)
        if outcome == "stop":
            async for _ in failed.stream_events():
                pass
        else:
            with pytest.raises(RuntimeError, match="lost acknowledgement"):
                async for _ in failed.stream_events():
                    pass
        assert len(requests) == 1
        saved = failed.to_state().to_json()
        assert saved["$schemaVersion"] == "1.31"
        assert saved["current_turn"] == 1
        assert ("skill_catalog_digest" in saved) == (outcome == "with_skill")
        if outcome == "with_skill":
            with pytest.raises(UserError, match="pinned skill catalog"):
                await RunState.from_json(agent.clone(skills=[]), saved)
        prior_version = "1.30" if outcome == "with_skill" else "1.29"
        with pytest.raises(UserError, match="1.31"):
            await RunState.from_json(agent, {**saved, "$schemaVersion": prior_version})
        retry = await RunState.from_json(agent, saved)
        assert retry.has_remaining_turns and not retry.pending_input
        if outcome == "ambiguous":
            with pytest.raises(UserError, match="ambiguous"):
                await Runner.run(agent, retry, session=session)
            assert len(requests) == 1 and await session.get_items() == [*prior, _update()]
            return
        result = await Runner.run(agent, retry, session=session)
        assert result.final_output == "Done"
        assert len(requests) == 2 and requests[-1]["input"] == [*prior, _update()]
        assert (await session.get_items()).count(_update()) == 2
        assert result.to_state().to_json()["$schemaVersion"] == prior_version


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_remote_settlement_failure_keeps_the_renewed_answer(stream: bool) -> None:
    from tests.test_remote_run_input_queue import Store, run_queue

    # Fail the first settlement read after the native adapter receives its answer.
    class Queue(Store):
        fail_read = False

        async def read_fields(self, names: Sequence[str]) -> dict[str, bytes]:
            if self.fail_read and "index" in names:
                self.fail_read = False
                raise ConnectionError("Settlement unavailable")
            return await super().read_fields(names)

    ends: list[str | None] = []

    class Hooks(RunHooks[Any]):
        async def on_llm_end(self, context: Any, agent: Any, response: ModelResponse) -> None:
            ends.append(response.response_id)

    queue = Queue({})
    session = SimpleListSession()
    requests = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal requests
        requests += 1
        if requests == 1:
            return _reply(request, dict(_expired(), output=[]))
        queue.fail_read = True
        done = get_response_obj([get_text_message("Done")], "resp_done")
        return _reply(request, dict(done.model_dump(), status="completed"))

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=_NATIVE, store=False),
            output_guardrails=[_allow_output],
        )
        state = (await Runner.run(agent, "Start", max_turns=2, session=session)).to_state()
        state.add_input([_update()])
        await queue.add_input("Continue", message_id="continue")
        with pytest.raises(UserError, match="Cannot read the remote input queue"):
            await run_queue(queue, agent, stream, state, hooks=Hooks(), session=session)
        assert not ends and not state.has_remaining_turns
        assert await queue.get_pending_input() == []
        retry = await RunState.from_string(agent, state.to_string())
        result = await _run(agent, retry, not stream, session=session, hooks=Hooks())
        assert requests == 2 and ends == ["resp_done"]
        assert result.final_output == "Done" and len(result.output_guardrail_results) == 1
        history = await session.get_items()
        assert history.count(_update()) == 1
        assert history.count({"role": "user", "content": "Continue"}) == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_steered_renewal_still_requires_the_update(stream: bool) -> None:
    from agents import RunInputQueue
    from agents.run import CallModelData, ModelInputData

    # Steer after a real adapter dispatch that did not advance the response chain.
    queue = RunInputQueue()
    requests: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return _reply(request, _expired())
        if len(requests) == 2:
            return httpx2.Response(400, json={"error": {"message": "Rejected"}})
        return _reply(
            request,
            dict(get_response_obj([get_text_message("Done")]).model_dump(), status="completed"),
        )

    def steer(context: RetryPolicyContext) -> RetryDecision:
        queue.steer("Correction")
        return RetryDecision(retry=True, delay=0)

    def correct(data: CallModelData[Any]) -> ModelInputData:
        if len(requests) == 2:
            return ModelInputData(input=data.model_data.input[-1:], instructions=None)
        return data.model_data

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=_NATIVE, store=False),
        )
        state = (await Runner.run(agent, "Check", max_turns=3)).to_state()
        state.add_input([_update()])
        config = RunConfig(
            input_queue=queue,
            call_model_input_filter=correct,
            model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=steer)),
        )
        with pytest.raises(UserError, match="renewal"):
            await _run(agent, state, stream, run_config=config)
        retry = await RunState.from_string(agent, state.to_string())
        assert len(requests) == 2 and retry.checkpoint_reason == _EXPIRY
        assert retry.to_json()["current_turn"] == 2
        result = await _run(agent, retry, not stream)
        assert result.final_output == "Done" and not result.to_state().has_remaining_turns
        assert requests[-1]["input"][-2:] == [_update(), {"role": "user", "content": "Correction"}]
        assert requests[-1]["input"].count(_update()) == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["tripwire", "cancel_output", "cancel_formatter"])
async def test_unpublished_tool_work_closes_the_renewal(failure: str) -> None:
    actions = []

    @tool_output_guardrail
    async def check(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        if failure == "tripwire":
            return ToolGuardrailFunctionOutput.raise_exception()
        if failure == "cancel_output":
            raise asyncio.CancelledError()
        return ToolGuardrailFunctionOutput.allow()

    @function_tool(tool_output_guardrails=[check])
    async def lookup() -> str:
        actions.append("lookup")
        return "withheld value"

    async def cancel_formatter(args: Any) -> str:
        assert actions == ["lookup"]
        raise asyncio.CancelledError()

    # A single Responses turn can request a known tool and a missing sibling.
    calls = [get_function_tool_call("lookup", "{}", "lookup_1")]
    if failure == "cancel_formatter":
        calls.append(get_function_tool_call("missing", "{}", "missing_1"))
    work = get_response_obj(calls, "work")
    replies = iter([dict(_expired(), output=[]), dict(work.model_dump(), status="completed")])

    def handler(request: httpx2.Request) -> httpx2.Response:
        return _reply(request, next(replies))

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=_NATIVE),
            tools=[lookup],
        )
        state = (await Runner.run(agent, "Start", max_turns=3)).to_state()
        state.add_input([_update()])
        config = RunConfig(
            tool_not_found_behavior="return_error_to_model", tool_error_formatter=cancel_formatter
        )
        if failure == "cancel_formatter":
            result = await _run(agent, state, True, run_config=config)
            with pytest.raises(UserError, match="unrecoverable"):
                await Runner.run(agent, result.to_state())
        else:
            error = (
                ToolOutputGuardrailTripwireTriggered
                if failure == "tripwire"
                else asyncio.CancelledError
            )
            with pytest.raises(error):
                await Runner.run(agent, state, run_config=config)
        assert actions == ["lookup"] and state.has_remaining_turns
        assert "withheld value" not in state.to_string()
        with pytest.raises(UserError, match="unrecoverable"):
            await Runner.run(agent, state)
        restored = await RunState.from_string(agent, state.to_string())
        with pytest.raises(UserError, match="unrecoverable"):
            await _run(agent, restored, True)


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["output", "before_tool", "after_tool", "cancel"])
async def test_terminal_tool_failure_after_renewal(stream: bool, failure: str) -> None:
    actions = []

    class CancelEnd(RunHooks[Any]):
        async def on_agent_end(self, context: Any, agent: Any, output: Any) -> None:
            raise asyncio.CancelledError()

    @function_tool
    def lookup() -> str:
        actions.append("lookup")
        return "blocked value"

    @output_guardrail
    def block(
        context: RunContextWrapper[Any], agent: Agent[Any], output: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    # Exercise native renewal admission followed by an actual terminal tool response.
    call = get_response_obj([get_function_tool_call("lookup", "{}", "lookup_1")], "tool")
    replies = iter([dict(_expired(), output=[]), dict(call.model_dump(), status="completed")])

    def handler(request: httpx2.Request) -> httpx2.Response:
        return _reply(request, next(replies))

    async with _mock_client(handler) as client:
        session = SimpleListSession()
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=_NATIVE),
            tools=[lookup],
            tool_use_behavior="stop_on_first_tool",
            output_guardrails=[] if failure == "cancel" else [block],
        )
        state = (await Runner.run(agent, "Start", session=session, max_turns=3)).to_state()
        state.add_input([_update()])
        state.add_input("Continue")
        if failure in ("after_tool", "cancel"):
            if failure == "cancel" and stream:
                result = await _run(agent, state, stream, session=session, hooks=CancelEnd())
                with pytest.raises(UserError, match="unrecoverable"):
                    await Runner.run(agent, result.to_state(), session=session)
            elif failure == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await _run(agent, state, stream, session=session, hooks=CancelEnd())
            else:
                with pytest.raises(RuntimeError, match="end failed"):
                    await _run(agent, state, stream, session=session, hooks=_FailAgentEnd())
            # The withheld result cannot be reconstructed from the Session.
            assert state.has_remaining_turns and state.checkpoint_reason is None
            assert "blocked value" not in state.to_string()
            with pytest.raises(UserError, match="completed tool invocation"):
                await RunState.from_string(agent, state.to_string())
            with pytest.raises(UserError, match="unrecoverable"):
                await _run(agent, state, not stream, session=session)
            assert actions == ["lookup"] and "blocked value" not in str(await session.get_items())
            return
        if failure == "before_tool":
            with pytest.raises(RuntimeError, match="after response"):
                await _run(agent, state, stream, session=session, hooks=_FailAfterAcceptance())
            assert actions == []
            state = await RunState.from_string(agent, state.to_string())
        with pytest.raises(OutputGuardrailTripwireTriggered):
            await _run(agent, state, stream, session=session)
        assert actions == ["lookup"]
        history = await session.get_items()
        assert history.count(_update()) == 1 and "Continue" in str(history)
        saved = state.to_json()
        for items in (saved["generated_items"], saved["session_items"]):
            assert [i["raw_item"] for i in items if i["type"] == "input_item"] == [
                _update(),
                {"role": "user", "content": "Continue"},
            ]
            assert "blocked value" not in str(items)


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_renewed_answer_with_timing_survives_agent_end_failure(stream: bool) -> None:
    # Provider timing records can be retained independently of a final answer.
    timing = dict(_expired()["output"][0], reason="updated")
    done = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
    done["output"].insert(0, timing)
    replies = iter([dict(_expired(), output=[]), dict(done, status="completed")])

    def handler(request: httpx2.Request) -> httpx2.Response:
        return _reply(request, next(replies))

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=_NATIVE),
            output_guardrails=[_allow_output],
        )
        state = (await Runner.run(agent, "Start", max_turns=2)).to_state()
        state.add_input([_update()])
        with pytest.raises(RuntimeError, match="end failed"):
            await _run(agent, state, stream, hooks=_FailAgentEnd())
        retry = await RunState.from_string(agent, state.to_string())
        result = await _run(agent, retry, not stream)
        assert result.final_output == "Done" and len(result.output_guardrail_results) == 1
        assert len(result.raw_responses) == 2 and result.to_input_list().count(timing) == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [False, True])
async def test_unverified_live_renewal_answer_stays_out_of_replay(recover: bool) -> None:
    from agents import RunInputQueue

    # A local renewal must not publish its live candidate ahead of the verdict.
    replies = iter(
        [
            dict(_expired(), output=[]),
            *(
                dict(get_response_obj([get_text_message(text)]).model_dump(), status="completed")
                for text in ("Rejected", "Done")
            ),
        ]
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert "Rejected" not in str(request.content)
        return _reply(request, next(replies))

    @output_guardrail
    def check(
        context: RunContextWrapper[Any], agent: Agent[Any], output: Any
    ) -> GuardrailFunctionOutput:
        if output == "Rejected":
            assert "Rejected" not in result.to_state().to_string()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=output == "Rejected")

    async with _mock_client(handler) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=_NATIVE, store=False),
            output_guardrails=[check],
        )
        state = (await Runner.run(agent, "Start", max_turns=3)).to_state()
        state.add_input([_update()])
        if recover:
            with pytest.raises(RuntimeError, match="after response"):
                await Runner.run(agent, state, hooks=_FailAfterAcceptance())
            state = await RunState.from_string(agent, state.to_string())
        result = Runner.run_streamed(
            agent, state, run_config=RunConfig(input_queue=RunInputQueue())
        )
        with pytest.raises(OutputGuardrailTripwireTriggered):
            async for _ in result.stream_events():
                pass
        saved = result.to_state().to_string()
        assert "Rejected" not in saved
        restored = await RunState.from_string(agent, saved)
        restored.add_input("Retry")
        assert (await Runner.run(agent, restored)).final_output == "Done"
