"""Live input uses the same guardrails and history as other follow-up user messages."""

from __future__ import annotations

import asyncio
import json
import traceback
from collections.abc import AsyncIterator, Coroutine
from typing import Any, Literal, cast
from unittest.mock import Mock

import httpx2
import pytest
from openai import AsyncOpenAI
from openai.types.responses import ResponseTextDeltaEvent

from agents import (
    Agent,
    AgentHookContext,
    CodeInterpreterTool,
    FileSearchTool,
    GuardrailFunctionOutput,
    HostedMCPTool,
    ImageGenerationTool,
    InputGuardrailTripwireTriggered,
    MaxTurnsExceeded,
    Model,
    ModelBehaviorError,
    ModelProvider,
    ModelResponse,
    ModelRetrySettings,
    ModelSettings,
    ModelTimeoutError,
    OpenAIResponsesModel,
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
    with pytest.raises(
        TypeError, match="input_queue.*InMemoryRunInputQueue.*RemoteRunInputQueue.*None"
    ):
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
async def test_steering_consumes_a_turn_before_a_deadline_checkpoint(stream: bool) -> None:
    updates = RunInputQueue()

    def change_plan(call: ModelCall) -> ModelStep:
        updates.steer("Use the revised totals")
        return ModelStep(output=[get_text_message("Superseded")])

    model = ScriptedModel(
        [ModelStep.respond(change_plan), ModelStep(checkpoint_reason="reasoning_deadline_exceeded")]
    )
    agent = Agent(name="Worker", model=model)
    paused = await _run(agent, updates, stream, max_turns=2)

    assert paused.checkpoint_reason == "reasoning_deadline_exceeded"
    assert len(model.calls) == 2 and len(paused.raw_responses) == 1
    state = await RunState.from_string(agent, paused.to_state().to_string())
    assert not state.has_remaining_turns
    with pytest.raises(UserError, match="no remaining model turns"):
        state.add_input("Continue")


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["ordinary", "completed", "incomplete"])
@pytest.mark.parametrize("order", ["inline", "steer-first", "reply-first"])
async def test_steer_preserves_a_ready_adapter_checkpoint(reply: str, order: str) -> None:
    from openai.types.responses import ResponseCompletedEvent, ResponseIncompleteEvent

    updates = RunInputQueue()
    release = asyncio.Event()

    def produce() -> None:
        if order == "reply-first":
            release.set()
        updates.steer("Change direction")
        if order == "steer-first":
            release.set()

    async def pause(call: ModelCall) -> ModelStep:
        usage = Usage(requests=1, input_tokens=2, output_tokens=3, total_tokens=5)
        if order == "inline":
            produce()
        else:
            # Release the adapter and signal the correction in the same turn of the loop.
            asyncio.get_running_loop().call_soon(produce)
            await release.wait()
        if reply == "ordinary":
            return ModelStep(checkpoint_reason="yield", usage=usage)
        # The first event must be the checkpoint, with no earlier opportunity to cancel.
        response = get_response_obj([], usage=usage)
        event = (
            ResponseCompletedEvent(type="response.completed", response=response, sequence_number=0)
            if reply == "completed"
            else ResponseIncompleteEvent(
                type="response.incomplete", response=response, sequence_number=0
            )
        )
        return ModelStep.stream([Model.with_turn_decision(event, checkpoint_reason="yield")])

    model = ScriptedModel([ModelStep.respond(pause), [get_text_message("Done")]])
    agent = Agent(name="Worker", model=model)
    paused = await _run(agent, updates, reply != "ordinary")
    assert paused.checkpoint_reason == "yield" and paused.final_output is None
    assert len(model.calls) == paused.context_wrapper.usage.requests == 1
    assert paused.context_wrapper.usage.total_tokens == 5
    assert updates.pending_input == ["Change direction"]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["ordinary", "incomplete", "mismatched"])
async def test_steer_preserves_the_native_deadline_decision(reply: str) -> None:
    from tests.test_persistent_reasoning import _NATIVE, _expired, _reply

    updates = RunInputQueue()
    requests = 0

    async def handler(request: httpx2.Request) -> httpx2.Response:
        # Exercise the adapter's validated HTTP and streaming expiry decisions.
        nonlocal requests
        requests += 1
        if requests == 1:
            updates.steer("Use the new total")
            if reply == "mismatched":
                # The adapter rejects an incomplete payload in a completed event.
                frame = {"type": "response.completed", "response": _expired(), "sequence_number": 0}
                return httpx2.Response(
                    200,
                    content=f"data: {json.dumps(frame)}\n\n",
                    headers={"content-type": "text/event-stream"},
                )
        return _reply(request, _expired())

    async with AsyncOpenAI(
        api_key="offline", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    ) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(store=False, reasoning=_NATIVE),
        )
        if reply == "mismatched":
            with pytest.raises(ModelBehaviorError, match="response.completed"):
                await _run(agent, updates, True)
        else:
            paused = await _run(agent, updates, reply != "ordinary")
            assert paused.final_output is None
            state = await RunState.from_string(agent, paused.to_state().to_string())
            assert state.checkpoint_reason == "reasoning_deadline_exceeded"
            assert state.pending_input == []
        assert requests == 1 and updates.pending_input == ["Use the new total"]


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
@pytest.mark.parametrize("delay", [0, 30])
async def test_steer_supersedes_a_scheduled_retry(stream: bool, delay: int) -> None:
    updates = RunInputQueue()

    def retry(context: RetryPolicyContext) -> RetryDecision:
        # With no delay the correction reaches the model task before it starts the retry.
        asyncio.get_running_loop().call_soon(updates.steer, "Check another source")
        return RetryDecision(retry=True, delay=delay)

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


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize("at_connect", [False, True])
async def test_steered_retry_on_a_busy_websocket_uses_one_turn(
    stream: bool,
    persistent: bool,
    at_connect: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from tests.test_persistent_reasoning import _NATIVE, _done_frames

    updates = RunInputQueue()
    final = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
    ws = DummyWSConnection(_done_frames([], dict(final, status="completed")))

    class ConnectingSocket(DummyWSConnection):
        transport = Mock()

        async def close(self) -> None:
            # Steering can cancel the read while a peer hasn't acknowledged close.
            await asyncio.sleep(0.01)
            await super().close()

    waiting = ConnectingSocket([])
    connections = iter([waiting, ws] if at_connect else [ws])

    async def connect(*args: Any, **kwargs: Any) -> DummyWSConnection:
        connection = next(connections)
        if connection is waiting:
            # The correction arrives in the same tick that the socket becomes writable.
            updates.steer("Use new totals")
        return connection

    async with AsyncOpenAI(api_key="offline") as client:
        model = OpenAIResponsesWSModel("offline", client)
        monkeypatch.setattr(model, "_open_websocket_connection", connect)
        # A shared WebSocket can reject a request before the adapter sends a frame.
        lock = model._get_ws_request_lock()
        await lock.acquire()

        def retry(context: RetryPolicyContext) -> RetryDecision:
            assert "request lock wait" in str(context.error) and not ws.sent_messages
            lock.release()
            if not at_connect:
                updates.steer("Use new totals")
            return RetryDecision(retry=True, delay=0)

        agent = Agent(
            name="Worker",
            model=model,
            model_settings=ModelSettings(
                reasoning=_NATIVE if persistent else None,
                extra_args={"timeout": httpx2.Timeout(None, pool=0.0)},
                retry=ModelRetrySettings(max_retries=1, policy=retry),
            ),
        )
        try:
            result = await _run(agent, updates, stream, max_turns=1)
        finally:
            if lock.locked():
                lock.release()
            await model.close()

    assert not waiting.sent_messages
    if at_connect:
        assert waiting.close_code is not None or waiting.transport.abort.called
    # Only the lock timeout is an error. Steering must not log the dispatch traceback.
    errors = [r for r in caplog.records if r.name == "openai.agents" and r.levelname == "ERROR"]
    assert len(errors) == 1
    assert result.final_output == "Done" and not updates.pending_input
    assert len(ws.sent_messages) == result.context_wrapper.usage.requests == 1
    assert ws.sent_messages[0]["input"] == [
        {"role": "user", "content": "Check"},
        {"role": "user", "content": "Use new totals"},
    ]
    assert not result.to_state().has_remaining_turns


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("delay", [0, 1])
async def test_steered_retry_of_a_locally_rejected_renewal_keeps_the_last_turn(
    stream: bool, delay: int
) -> None:
    from tests.test_persistent_reasoning import _NATIVE, _expired, _reply, _update

    updates = RunInputQueue()
    requests: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        # Native request validation must reject truncation before the transport sees it.
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return _reply(request, _expired())
        final = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
        return _reply(request, dict(final, status="completed"))

    def retry(context: RetryPolicyContext) -> RetryDecision:
        assert isinstance(context.error, UserError) and "truncation" in str(context.error)
        agent.model_settings.truncation = None
        updates.steer("Check another source")
        return RetryDecision(retry=True, delay=delay)

    async with AsyncOpenAI(
        api_key="offline", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    ) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=_NATIVE),
        )
        paused = await Runner.run(agent, "Check", max_turns=2)
        state = await RunState.from_string(agent, paused.to_state().to_string())
        state.add_input([_update()])
        agent.model_settings.truncation = "auto"
        agent.model_settings.retry = ModelRetrySettings(max_retries=1, policy=retry)
        result = await _run(agent, updates, stream, state)

    assert result.final_output == "Done" and not updates.pending_input
    assert len(requests) == result.context_wrapper.usage.requests == 2
    assert requests[-1]["input"][-2:] == [
        _update(),
        {"role": "user", "content": "Check another source"},
    ]
    assert requests[-1]["input"].count(_update()) == result.to_input_list().count(_update()) == 1
    assert not result.to_state().has_remaining_turns


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_steering_after_local_rejection_still_charges_an_earlier_dispatch(
    stream: bool,
) -> None:
    from tests.test_persistent_reasoning import _NATIVE, _expired, _reply, _update

    updates = RunInputQueue()
    requests = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        # The HTTP rejection has no usage report. The next failure is local to the adapter.
        nonlocal requests
        requests += 1
        if requests == 1:
            return _reply(request, _expired())
        return httpx2.Response(400, json={"error": {"message": "Rejected"}})

    def retry(context: RetryPolicyContext) -> RetryDecision:
        reasoning = agent.model_settings.reasoning
        assert reasoning is not None
        if context.attempt == 1:
            reasoning.effort = "high"
        else:
            assert isinstance(context.error, UserError) and "effort" in str(context.error)
            reasoning.effort = None
            updates.steer("Check another source")
        return RetryDecision(retry=True, delay=0)

    async with AsyncOpenAI(
        api_key="offline", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    ) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(reasoning=_NATIVE),
        )
        state = (await Runner.run(agent, "Check", max_turns=2)).to_state()
        state.add_input([_update()])
        agent.model_settings.retry = ModelRetrySettings(max_retries=2, policy=retry)
        with pytest.raises(MaxTurnsExceeded):
            await _run(agent, updates, stream, state)
        restored = await RunState.from_string(agent, state.to_string())
        assert not restored.has_remaining_turns
        assert restored.to_json()["context"]["usage"]["requests"] == requests == 2
        assert updates.pending_input == ["Check another source"]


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
@pytest.mark.parametrize("on_retry", [False, True])
async def test_steering_checks_the_effective_request_after_hooks_and_retries(
    stream: bool, on_retry: bool
) -> None:
    updates = RunInputQueue()
    settings = ModelSettings(temperature=0.2)

    class Hooks(RunHooks[Any]):
        async def on_llm_start(
            self,
            context: RunContextWrapper[Any],
            agent: Agent[Any],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            if not on_retry:
                agent.model_settings.extra_args = {"web_search_options": {}}

    halfway = asyncio.Event()

    def retry(context: RetryPolicyContext) -> RetryDecision:
        settings.extra_args = {"web_search_options": {}}
        updates.steer("Check the result")
        asyncio.get_running_loop().call_later(0.05, halfway.set)
        return RetryDecision(retry=True, delay=0.1)

    def search(call: ModelCall) -> ModelStep:
        assert call.model_settings.extra_args == {"web_search_options": {}}
        if on_retry:
            # The correction must not wake a retry that still has to run.
            assert halfway.is_set()
        else:
            updates.steer("Check the result")
        return ModelStep(output=[get_text_message("Search result")])

    model = ScriptedModel([])
    if on_retry:
        settings.retry = ModelRetrySettings(max_retries=1, policy=retry)
        model.enqueue(ModelStep.raise_error(ConnectionError("Retry")))
    model.enqueue(ModelStep.respond(search))
    model.enqueue([get_text_message("Checked")])
    agent = Agent(name="Worker", model=model, model_settings=settings)
    result = await _run(agent, updates, stream, hooks=Hooks())
    assert result.final_output == "Checked" and len(result.raw_responses) == 2
    assert "Search result" in str(model.calls[-1].input)
    assert model.calls[-1].input[-1] == {"role": "user", "content": "Check the result"}
    assert not updates.pending_input


@pytest.mark.asyncio
async def test_steer_after_session_save_precedes_the_first_stream_pull() -> None:
    updates = RunInputQueue()

    class Session(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            await super().add_items(items)
            if items and items[0].get("content") == "Check":
                asyncio.get_running_loop().call_soon(updates.steer, "Correction")

    model = ScriptedModel([[get_text_message("Revised")]])
    agent = Agent(name="Worker", model=model)
    result = await _run(agent, updates, True, session=Session(), max_turns=1)
    assert result.final_output == "Revised"
    assert len(model.calls) == result.context_wrapper.usage.requests == 1
    assert model.calls[0].input == [
        {"role": "user", "content": "Check"},
        {"role": "user", "content": "Correction"},
    ]
    assert not updates.pending_input


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_steer_during_session_load_prevents_stale_dispatch(stream: bool) -> None:
    updates = RunInputQueue()
    loading, resume = asyncio.Event(), asyncio.Event()
    actions: list[str] = []
    correction: TResponseInputItem = {"role": "user", "content": "Cancel the update"}

    class LoadingSession(SimpleListSession):
        async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
            loading.set()
            await resume.wait()
            return await super().get_items(limit)

    @function_tool
    def update() -> str:
        actions.append("updated")
        return "done"

    def plan(call: ModelCall) -> ModelStep:
        if call.input[-1] == correction:
            return ModelStep(output=[get_text_message("Cancelled")])
        return ModelStep(output=[get_function_tool_call("update", "{}", "old")])

    session = LoadingSession()
    model = ScriptedModel([ModelStep.respond(plan), [get_text_message("Too late")]])
    agent = Agent(name="Worker", model=model, tools=[update])
    task = asyncio.create_task(_run(agent, updates, stream, "Update", session=session))
    try:
        await asyncio.wait_for(loading.wait(), timeout=2)
        updates.steer("Cancel the update")
    finally:
        resume.set()
    result = await asyncio.wait_for(task, timeout=2)
    assert actions == []
    assert model.calls[0].input == [{"role": "user", "content": "Update"}, correction]
    assert len(model.calls) == result.context_wrapper.usage.requests == 1
    assert result.final_output == "Cancelled" and not updates.pending_input
    assert (await session.get_items()).count(correction) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("read_one", [False, True])
async def test_steer_skips_only_unread_deltas_of_the_abandoned_stream(read_one: bool) -> None:
    updates = RunInputQueue()
    buffered = asyncio.Event()

    def first(call: ModelCall) -> ModelStep:
        updates.add_input("Continue")
        return ModelStep(output=[get_text_message("First")])

    async def old(call: ModelCall) -> AsyncIterator[ResponseTextDeltaEvent]:
        for i in range(3):
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                delta=f"old-{i}",
                sequence_number=i,
                content_index=0,
                output_index=0,
                item_id="old",
                logprobs=[],
            )
        buffered.set()
        await asyncio.Event().wait()

    model = ScriptedModel(
        [ModelStep.respond(first), ModelStep.stream(old), [get_text_message("Replacement")]]
    )
    agent = Agent(name="Worker", model=model)
    result = Runner.run_streamed(agent, "Start", run_config=RunConfig(input_queue=updates))
    await asyncio.wait_for(buffered.wait(), timeout=2)
    if not read_one:
        updates.steer("Change direction")
    deltas = []
    async for event in result.stream_events():
        if event.type == "raw_response_event" and isinstance(event.data, ResponseTextDeltaEvent):
            deltas.append(event.data.delta)
            if read_one and event.data.delta == "old-0":
                updates.steer("Change direction")
    assert deltas == ["First", *(["old-0"] if read_one else []), "Replacement"]
    assert result.final_output == "Replacement"
    assert len(result.raw_responses) == 2 and not updates.pending_input
    assert model.calls[-1].input[-1] == {"role": "user", "content": "Change direction"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_custom_model_can_queue_steering_without_replaying_work(stream: bool) -> None:
    updates = RunInputQueue()

    class QueueOnlyModel(ScriptedModel):
        def get_live_input_mode(self) -> Literal["queue"]:
            return "queue"

    def first(call: ModelCall) -> ModelStep:
        updates.steer("Follow up")
        return ModelStep(output=[get_text_message("Already committed")])

    model = QueueOnlyModel([ModelStep.respond(first), [get_text_message("Done")]])
    result = await _run(Agent(name="Worker", model=model), updates, stream)
    assert len(result.raw_responses) == len(model.calls) == 2
    assert "Already committed" in str(model.calls[1].input)
    assert model.calls[1].input.count({"role": "user", "content": "Follow up"}) == 1
    assert result.final_output == "Done" and not updates.pending_input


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
            if input_items[-1].get("content") == "Change direction":
                with pytest.raises(UserError, match="64 KiB"):
                    updates.steer("x" * 65536)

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
    ended: list[str] = []

    class Hooks(RunHooks[Any]):
        async def on_agent_end(self, context: Any, agent: Agent[Any], output: Any) -> None:
            ended.append(output)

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
    result = await _run(
        agent, updates, stream, session=session, auto_previous_response_id=stored, hooks=Hooks()
    )
    assert ended == ["First", "Revised"]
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
@pytest.mark.parametrize("by_bytes", [False, True])
async def test_full_live_queue_rejects_steering_without_interrupting(
    stream: bool, by_bytes: bool
) -> None:
    updates = RunInputQueue()
    messages = ["é" * 32767, "é"] if by_bytes else [""] * 64
    with pytest.raises(UserError, match="64 KiB"):
        updates.add_input("x" * 65537)

    def answer(call: ModelCall) -> ModelStep:
        for message in messages:
            updates.add_input(message)
        with pytest.raises(UserError, match="64"):
            updates.steer("x")
        return ModelStep(output=[get_text_message("Done")])

    model = ScriptedModel([ModelStep.respond(answer)])
    result = await _run(Agent(name="Worker", model=model), updates, stream, max_turns=1)
    assert result.final_output == "Done" and len(model.calls) == 1
    assert updates.take_pending_input() == messages
    updates.add_input("x" * 65536)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("sent", ["live", "tool", "copy"])
async def test_only_receipt_for_live_input_releases_capacity(stream: bool, sent: str) -> None:
    from tests.test_run_state_pending_input import _make_after_turn_state

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    updates = RunInputQueue()
    updates.add_input("Same")

    @function_tool(failure_error_function=None)
    def stage() -> str:
        state.add_input("Same")
        return "Staged"

    class Hooks(RunHooks[Any]):
        async def on_llm_start(
            self,
            context: RunContextWrapper[Any],
            agent: Agent[Any],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            if len(model.calls) == 1:
                del input_items[-1]
            else:
                assert input_items[-2] == input_items[-1]
                del input_items[-1 if sent == "live" else -2]
                if sent == "copy":
                    input_items[-1] = input_items[-1].copy()
                state.add_input("After admission")

        async def on_llm_end(self, *args: Any) -> None:
            if len(model.calls) == 3:
                if sent == "tool":
                    with pytest.raises(UserError, match="64 KiB"):
                        updates.add_input("x" * 65536)
                else:
                    updates.add_input("x" * 65536)

    agent.tools.append(stage)
    model.extend(
        [[get_function_tool_call("stage", "{}", "a")], ModelStep(checkpoint_reason="pause")]
    )
    if sent == "copy":
        with pytest.raises(UserError, match="ambiguous"):
            await _run(agent, updates, stream, state, hooks=Hooks())
        assert len(model.calls) == 2
        assert [i.get("content") for i in state.pending_input] == [
            "Same",
            "Same",
            "After admission",
        ]
    else:
        result = await _run(agent, updates, stream, state, hooks=Hooks())
        assert [i.get("content") for i in result.to_state().pending_input] == [
            "Same",
            "After admission",
        ]
    assert updates.take_pending_input() == (["x" * 65536] if sent == "live" else [])


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_retry_keeps_checked_message_parts(stream: bool, stored: bool) -> None:
    from tests.test_persistent_reasoning import _mock_client, _reply

    part = {"type": "input_text", "text": "Continue"}
    sent = []

    class Hooks(RunHooks[Any]):
        async def on_llm_start(
            self,
            context: Any,
            agent: Any,
            system_prompt: Any,
            input_items: list[TResponseInputItem],
        ) -> None:
            assert input_items[-1].get("content") == part["text"]
            cast(Any, input_items[-1])["content"] = [part]

    def retry(context: RetryPolicyContext) -> RetryDecision:
        part["text"] = "Changed"
        return RetryDecision(retry=True, delay=0)

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content)["input"][-1]["content"][0]["text"])
        if len(sent) == 1:
            return httpx2.Response(429, json={"error": {"message": "Try again"}})
        final = get_response_obj([get_text_message("Done")], "done").model_dump()
        return _reply(request, dict(final, status="completed"))

    agent = Agent(
        name="Worker", model=ScriptedModel([ModelStep(checkpoint_reason="pause", response_id="a")])
    )
    state = (await Runner.run(agent, "Task", auto_previous_response_id=stored)).to_state()
    updates = RunInputQueue()
    updates.add_input("Continue")
    async with _mock_client(respond) as client:
        agent.model = OpenAIResponsesModel("offline", client.with_options(max_retries=0))
        agent.model_settings.retry = ModelRetrySettings(max_retries=1, policy=retry)
        result = await _run(agent, updates, stream, state, hooks=Hooks())
    assert sent == ["Continue", "Continue"]
    assert result.final_output == "Done" and not result.to_state().pending_input


@pytest.mark.asyncio
async def test_cancelling_cleanup_recovers_only_withheld_input() -> None:
    updates = RunInputQueue()
    updates.add_input("Hold")
    updates.add_input("Send")

    class ModelWithCleanup(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            updates.add_input("Later")
            task.cancel()

    class Hooks(RunHooks[Any]):
        async def on_llm_start(
            self,
            context: RunContextWrapper[Any],
            agent: Agent[Any],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            if model.calls:
                del input_items[0]

    model = ModelWithCleanup(
        [ModelStep(output=[get_text_message("Done")], response_id=rid) for rid in ("a", "b")]
    )
    task = asyncio.create_task(
        _run(
            Agent(name="Worker", model=model),
            updates,
            False,
            auto_previous_response_id=True,
            hooks=Hooks(),
        )
    )
    with pytest.raises(asyncio.CancelledError):
        await task
    assert model.calls[-1].input == [{"role": "user", "content": "Send"}]
    assert updates.take_pending_input() == ["Hold", "Later"]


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
        with pytest.raises(UserError, match="64 KiB"):
            updates.add_input("x" * 65536)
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
    later = "x" * 65536  # Acceptance frees the full byte allowance before hooks run.

    class Hooks(RunHooks[Any]):
        async def on_llm_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
        ) -> None:
            if response.response_id == "resp_first":
                updates.add_input("Follow up")
            else:
                updates.add_input(later)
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
    assert updates.pending_input == [later]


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


class _DeferredModel(ScriptedModel):
    deferred = True

    def get_live_input_mode(self) -> Literal["defer", "queue"]:
        return "defer" if self.deferred else "queue"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("during_guardrail", [False, True])
async def test_deferred_live_input_leaves_the_final_answer_and_pending_message(
    stream: bool,
    during_guardrail: bool,
) -> None:
    updates = RunInputQueue()

    def answer(_call: ModelCall) -> ModelStep:
        updates.add_input("Correction")
        return ModelStep(output=[get_text_message("Original answer")])

    model = _DeferredModel([ModelStep.respond(answer), [get_text_message("Unsolicited answer")]])
    model.deferred = not during_guardrail

    @input_guardrail(run_in_parallel=False)
    def check(
        ctx: RunContextWrapper[None], agent: Agent[None], value: Any
    ) -> GuardrailFunctionOutput:
        if value == [{"role": "user", "content": "Correction"}]:
            model.deferred = True
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    agent = Agent(name="Worker", model=model, input_guardrails=[check])
    session = SimpleListSession()
    result = await _run(agent, updates, stream, max_turns=2, session=session)
    assert model.deferred and "Correction" not in str(await session.get_items())

    assert result.final_output == "Original answer"
    assert len(model.calls) == 1
    assert updates.take_pending_input() == ["Correction"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("defer", [False, True])
async def test_live_followup_uses_the_model_selected_by_the_end_hook(
    stream: bool, defer: bool
) -> None:
    updates = RunInputQueue()

    starting_model_type = ScriptedModel if defer else _DeferredModel
    next_model_type = _DeferredModel if defer else ScriptedModel
    starting_model = starting_model_type([[get_text_message("Original answer")]])
    correction = {"role": "user", "content": "Correction"}

    def reply(call: ModelCall) -> ModelStep:
        assert correction in call.input
        return ModelStep(output=[get_text_message("Corrected answer")])

    next_model = next_model_type([ModelStep.respond(reply)])

    class Hooks(RunHooks[None]):
        async def on_agent_end(
            self, context: AgentHookContext[None], agent: Agent[None], output: object
        ) -> None:
            if output == "Original answer":
                agent.model = next_model
                updates.add_input("Correction")

    result = await _run(
        Agent(name="Worker", model=starting_model), updates, stream, hooks=Hooks(), max_turns=2
    )

    assert result.final_output == ("Original answer" if defer else "Corrected answer")
    assert len(starting_model.calls) == 1
    assert len(next_model.calls) == (0 if defer else 1)
    assert updates.take_pending_input() == (["Correction"] if defer else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_deferred_live_followup_skips_turn_setup(stream: bool) -> None:
    updates = RunInputQueue()

    def unexpected_setup(context: RunContextWrapper[None], agent: Agent[None]) -> str:
        raise AssertionError("A deferred follow-up should not run turn setup")

    class Hooks(RunHooks[None]):
        async def on_agent_end(
            self, context: AgentHookContext[None], agent: Agent[None], output: object
        ) -> None:
            agent.instructions = unexpected_setup
            updates.add_input("Correction")

    model = _DeferredModel([[get_text_message("Original answer")]])
    result = await _run(Agent(name="Worker", model=model), updates, stream, hooks=Hooks())

    assert result.final_output == "Original answer"
    assert len(model.calls) == 1
    assert updates.take_pending_input() == ["Correction"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_live_followup_uses_the_model_selected_during_turn_setup(stream: bool) -> None:
    updates = RunInputQueue()

    deferred_model = _DeferredModel([])

    def select_model(context: RunContextWrapper[None], agent: Agent[None]) -> str:
        agent.model = deferred_model
        return "Instructions for the next turn"

    class Hooks(RunHooks[None]):
        async def on_agent_end(
            self, context: AgentHookContext[None], agent: Agent[None], output: object
        ) -> None:
            agent.instructions = select_model
            updates.add_input("Correction")

    model = ScriptedModel(
        [[get_text_message("Original answer")], [get_text_message("Unsolicited answer")]]
    )
    result = await _run(Agent(name="Worker", model=model), updates, stream, hooks=Hooks())

    assert result.final_output == "Original answer"
    assert len(model.calls) == 1
    assert not deferred_model.calls
    assert updates.take_pending_input() == ["Correction"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("withheld", [False, True])
async def test_receiving_guardrails_get_independent_queue_messages(
    stream: bool, withheld: bool
) -> None:
    from agents.run import CallModelData, ModelInputData

    updates = RunInputQueue()
    updates.add_input("allowed")
    updates.add_input("restricted")
    edited = asyncio.Event()

    @input_guardrail
    def redact(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        value[-1]["content"] = "redacted"
        edited.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @input_guardrail(run_in_parallel=False)
    async def check(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        await edited.wait()
        return GuardrailFunctionOutput(
            output_info=value, tripwire_triggered=value[-1]["content"] == "restricted"
        )

    target_model = ScriptedModel([[get_text_message("unexpected")]])
    target = Agent(name="Target", model=target_model, input_guardrails=[redact, check])
    source_model = ScriptedModel()
    if withheld:
        source_model.enqueue(ModelStep(output=[get_text_message("first")], response_id="first"))
    source_model.enqueue(ModelStep(output=[get_handoff_tool_call(target)], response_id="handoff"))
    source = Agent(name="Source", model=source_model, handoffs=[target])

    def omit_updates(data: CallModelData[Any]) -> ModelInputData:
        if data.agent is source and source_model.calls:
            return ModelInputData(input=[], instructions=data.model_data.instructions)
        return data.model_data

    config = RunConfig(input_queue=updates, call_model_input_filter=omit_updates)
    expected = [{"role": "user", "content": text} for text in ("allowed", "restricted")]
    with pytest.raises(InputGuardrailTripwireTriggered) as exc:
        if stream:
            result = Runner.run_streamed(
                source, "route", run_config=config, auto_previous_response_id=True
            )
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(source, "route", run_config=config, auto_previous_response_id=True)
    assert exc.value.guardrail_result.output.output_info == expected
    assert not target_model.calls
    if withheld:
        assert source_model.calls[-1].input == []
    if stream and withheld:
        assert result.to_state().pending_input == expected
        assert not updates.pending_input
    else:
        assert updates.take_pending_input() == ["allowed", "restricted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("named", [False, True])
async def test_handoff_uses_receiving_model_to_admit_live_input(stream: bool, named: bool) -> None:
    updates = RunInputQueue()
    session = SimpleListSession()
    events: list[str] = []
    message: TResponseInputItem = {"role": "user", "content": "For the recipient"}

    class Recipient(ScriptedModel):
        def get_live_input_mode(self) -> Literal["queue", "defer"]:
            return "queue" if self.calls else "defer"

    async def first(call: ModelCall) -> ModelStep:
        assert message not in call.input
        assert message not in await session.get_items()
        assert updates.pending_input == ["For the recipient"]
        events.append("first")
        return ModelStep(output=[get_text_message("Settled")])

    recipient = Recipient([ModelStep.respond(first), [get_text_message("Done")]])

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> Recipient:
            assert model_name == "recipient"
            events.append("lookup")
            return recipient

    class Hooks(RunHooks[Any]):
        async def on_agent_start(self, context: AgentHookContext[Any], agent: Agent[Any]) -> None:
            events.append(agent.name)

    @input_guardrail(run_in_parallel=False)
    def check(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        assert data == [message]
        events.append("guardrail")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    target = Agent(
        name="Target", model="recipient" if named else recipient, input_guardrails=[check]
    )

    def handoff(call: ModelCall) -> ModelStep:
        updates.add_input("For the recipient")
        return ModelStep(output=[get_handoff_tool_call(target)])

    owner = Agent(
        name="Owner", model=ScriptedModel([ModelStep.respond(handoff)]), handoffs=[target]
    )
    config = RunConfig(input_queue=updates, model_provider=Provider())
    if stream:
        result = Runner.run_streamed(
            owner, "Check", run_config=config, session=session, hooks=Hooks()
        )
        async for _ in result.stream_events():
            pass
        answer = result.final_output
    else:
        answer = (
            await Runner.run(owner, "Check", run_config=config, session=session, hooks=Hooks())
        ).final_output

    assert answer == "Done"
    lookup = ["lookup"] if named else []
    assert events == ["Owner", "Target", *lookup, "first", *lookup, "guardrail"]
    assert len(recipient.calls) == 2
    assert recipient.calls[1].input.count(message) == 1
    assert (await session.get_items()).count(message) == 1
    assert not updates.pending_input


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
@pytest.mark.parametrize("stream_child", [False, True])
@pytest.mark.parametrize("explicit_queue", [False, True])
async def test_nested_tool_does_not_inherit_a_queue_added_during_input_setup(
    stream_child: bool, explicit_queue: bool
) -> None:
    config = RunConfig()
    replacement = RunInputQueue()
    replacement.add_input("For the next parent")
    child_queue = RunInputQueue()
    if explicit_queue:
        child_queue.add_input("For the child")

    async def build(_: Any) -> str:
        asyncio.get_running_loop().call_soon(setattr, config, "input_queue", replacement)
        await asyncio.sleep(0)
        return "Child task"

    child_model = ScriptedModel([[get_text_message("First")], [get_text_message("Second")]])
    child = Agent(name="Child", model=child_model).as_tool(
        "child",
        "Ask the child",
        input_builder=build,
        on_stream=(lambda _: None) if stream_child else None,
        run_config=RunConfig(input_queue=child_queue) if explicit_queue else None,
    )
    parent = Agent(
        name="Parent",
        tools=[child],
        model=ScriptedModel([[get_function_tool_call("child", '{"input":"Check"}', "child")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    result = await Runner.run(parent, "Start", run_config=config)
    assert result.final_output == ("Second" if explicit_queue else "First")
    assert len(child_model.calls) == (2 if explicit_queue else 1)
    assert [
        item.get("content") for item in child_model.calls[-1].input if item.get("role") == "user"
    ] == (["Child task", "For the child"] if explicit_queue else ["Child task"])
    assert not child_queue.pending_input
    assert config.input_queue is replacement
    assert replacement.take_pending_input() == ["For the next parent"]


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
async def test_recovering_a_response_keeps_the_claimed_input_queue() -> None:
    from agents.run_internal.run_cancellation import _run_with_cancellation
    from tests.test_run_state_pending_input import _make_after_turn_state

    class Offline(RunHooks[Any]):
        async def on_llm_end(self, *args: Any) -> None:
            raise UserError("Offline")

    model, agent, state, destinations = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Record Rome")
    model.enqueue([get_function_tool_call("record_destination", '{"destination":"Rome"}', "rome")])
    with pytest.raises(UserError, match="Offline"):
        await _run_with_cancellation(lambda: Runner.run(agent, state, hooks=Offline()))
    model.enqueue([get_text_message("Recovered")])

    original, other = RunInputQueue(), RunInputQueue()
    original.add_input("For the retry")
    other.add_input("For the other run")
    config = RunConfig(input_queue=original)
    release = asyncio.Event()

    async def hold(call: ModelCall) -> ModelStep:
        await release.wait()
        return ModelStep(output=[get_text_message("First")])

    sibling = ScriptedModel([ModelStep.respond(hold), [get_text_message("Done")]])
    stream = Runner.run_streamed(
        Agent(name="Other", model=sibling), "Start", run_config=RunConfig(input_queue=other)
    )
    try:
        # Change the config after the retry claims its queue but before the recovery worker starts.
        asyncio.get_running_loop().call_soon(setattr, config, "input_queue", other)
        result = await Runner.run(agent, state, run_config=config)
    finally:
        release.set()
        async for _ in stream.stream_events():
            pass

    assert result.final_output == "Recovered" and destinations == ["Paris", "Rome"]
    assert [
        item.get("content") for item in model.calls[-1].input if item.get("role") == "user"
    ] == ["For the retry"]
    assert stream.final_output == "Done"
    assert [
        item.get("content") for item in sibling.calls[-1].input if item.get("role") == "user"
    ] == ["Start", "For the other run"]
    assert not original.pending_input and not other.pending_input


@pytest.mark.asyncio
async def test_steer_before_the_stream_task_starts_reaches_the_first_request() -> None:
    updates = RunInputQueue()
    model = ScriptedModel([[get_text_message("Revised")]])
    agent = Agent(name="Worker", model=model)

    # A waiting producer gets the next turn on the loop, before the new stream task.
    asyncio.get_running_loop().call_soon(updates.steer, "Change direction")
    result = Runner.run_streamed(
        agent, "Check", run_config=RunConfig(input_queue=updates), max_turns=1
    )
    async for _ in result.stream_events():
        pass

    assert len(model.calls) == result.context_wrapper.usage.requests == 1
    assert model.calls[0].input == [
        {"role": "user", "content": "Check"},
        {"role": "user", "content": "Change direction"},
    ]
    assert result.final_output == "Revised" and not updates.pending_input


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_cancelled_model_callback_does_not_wait_for_steering_start(
    monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    from agents.run_internal import model_retry

    create_callback_task = model_retry._create_callback_task

    def cancel_before_start(work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = create_callback_task(work)
        task.cancel()
        return task

    async def unexpected_response() -> ModelResponse:
        pytest.fail("A stopped callback must not dispatch a response")

    def unexpected_stream() -> AsyncIterator[Any]:
        pytest.fail("A stopped callback must not open a stream")

    async def unexpected_rewind() -> None:
        pytest.fail("A stopped callback must not retry")

    monkeypatch.setattr(model_retry, "_create_callback_task", cancel_before_start)
    signal = asyncio.get_running_loop().create_future()
    steering = model_retry._TurnSteering(lambda _: signal, None)

    async def attempt() -> None:
        if stream:
            async for _ in model_retry.stream_response_with_retry(
                get_stream=unexpected_stream,
                rewind=unexpected_rewind,
                retry_settings=None,
                get_retry_advice=lambda _: None,
                previous_response_id=None,
                conversation_id=None,
                turn_steering=steering,
            ):
                pass
        else:
            await model_retry.get_response_with_retry(
                get_response=unexpected_response,
                rewind=unexpected_rewind,
                retry_settings=None,
                get_retry_advice=lambda _: None,
                previous_response_id=None,
                conversation_id=None,
                turn_steering=steering,
            )

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(attempt(), timeout=2)


@pytest.mark.asyncio
async def test_immediate_stream_cancellation_releases_the_claimed_queue() -> None:
    updates = RunInputQueue()
    updates.add_input("Keep this")
    model = ScriptedModel([])
    result = Runner.run_streamed(
        Agent(name="Worker", model=model), "Check", run_config=RunConfig(input_queue=updates)
    )
    try:
        with pytest.raises(UserError, match="active run"):
            updates.take_pending_input()
    finally:
        result.cancel()
        async for _ in result.stream_events():
            pass
    assert updates.take_pending_input() == ["Keep this"] and not model.calls


@pytest.mark.asyncio
async def test_competing_stream_leaves_a_paused_run_unchanged() -> None:
    updates = RunInputQueue()
    config = RunConfig(input_queue=updates)
    model = ScriptedModel([ModelStep(checkpoint_reason="pause"), [get_text_message("Done")]])
    agent = Agent(name="Paused", model=model)
    paused = await Runner.run(agent, "Start", context={"draft": "original"})
    state = paused.to_state()
    owner = Runner.run_streamed(
        Agent(name="Owner", model=ScriptedModel([])), "Other run", run_config=config
    )
    try:
        with pytest.raises(UserError, match="active run"):
            Runner.run_streamed(
                agent,
                state,
                context={"draft": "rejected"},
                run_config=RunConfig(input_queue=updates, run_handoff_input_guardrails=True),
            )
    finally:
        owner.cancel()
        async for _ in owner.stream_events():
            pass

    result = await Runner.run(agent, state, run_config=config)
    assert result.final_output == "Done" and len(model.calls) == 2
    assert result.context_wrapper.context == {"draft": "original"}


@pytest.mark.asyncio
async def test_stream_scheduling_failure_releases_the_queue() -> None:
    updates = RunInputQueue()
    updates.add_input("Keep this")
    agent = Agent(name="Worker", model=ScriptedModel([]))
    loop = asyncio.get_running_loop()
    factory = loop.get_task_factory()
    try:
        loop.set_task_factory(Mock(side_effect=RuntimeError("Cannot schedule stream")))
        with pytest.raises(RuntimeError, match="Cannot schedule stream"):
            Runner.run_streamed(agent, "Check", run_config=RunConfig(input_queue=updates))
    finally:
        loop.set_task_factory(factory)
    assert updates.take_pending_input() == ["Keep this"]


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
@pytest.mark.parametrize("mode", ["immediate", "after_turn"])
@pytest.mark.parametrize("first", ["none", "unreported", "reported"])
async def test_cancel_on_raw_completion_keeps_reported_usage(
    mode: Literal["immediate", "after_turn"], first: str
) -> None:
    from openai.types.responses import ResponseCompletedEvent

    from agents.models._response_terminal import response_terminal_failure_error

    model = ScriptedModel()
    expected = []
    if first == "unreported":
        model.enqueue(ModelStep.raise_error(ConnectionError("Retry")))
        expected.append(0)
    elif first == "reported":
        previous = Usage(requests=1, input_tokens=1, output_tokens=2, total_tokens=3)
        error = response_terminal_failure_error(
            "response.incomplete", get_response_obj([], usage=previous)
        )
        model.enqueue(ModelStep.raise_error(error))
        expected.append(3)
    usage = Usage(requests=1, input_tokens=2, output_tokens=3, total_tokens=5)
    model.enqueue(ModelStep(output=[get_text_message("Answer")], usage=usage))
    expected.append(5)
    retry = ModelRetrySettings(max_retries=1, policy=lambda _: RetryDecision(retry=True, delay=0))
    result = Runner.run_streamed(
        Agent(name="Worker", model=model, model_settings=ModelSettings(retry=retry)),
        "Start",
        run_config=RunConfig(input_queue=RunInputQueue()),
    )
    seen = []
    async for event in result.stream_events():
        if event.type == "raw_response_event" and isinstance(event.data, ResponseCompletedEvent):
            assert event.data.response.usage is not None
            seen.append(event.data.response.usage.total_tokens)
            result.cancel(mode=mode)
    actual = result.context_wrapper.usage
    assert seen == [5] and actual.requests == len(model.calls) == len(expected)
    assert actual.total_tokens == sum(expected)
    assert [entry.total_tokens for entry in actual.request_usage_entries] == expected


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_cancel_keeps_requests_confirmed_by_the_adapter_without_token_totals() -> None:
    from tests.test_persistent_reasoning import _reply

    sent: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        if len(sent) == 1:
            return httpx2.Response(429, json={"error": {"message": "Try again"}})
        payload = get_response_obj([get_text_message("Done")], "resp_test").model_dump()
        return _reply(request, dict(payload, status="completed", usage=None))

    async with AsyncOpenAI(
        api_key="offline",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        retry = ModelRetrySettings(
            max_retries=1, policy=lambda _: RetryDecision(retry=True, delay=0)
        )
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(retry=retry),
        )
        result = Runner.run_streamed(
            agent, "Start", run_config=RunConfig(input_queue=RunInputQueue())
        )
        async for event in result.stream_events():
            if event.type == "raw_response_event" and event.data.type == "response.completed":
                assert event.data.response.usage is None
                result.cancel()

    assert result.final_output is None
    assert result.context_wrapper.usage.requests == len(sent) == 2
    assert result.context_wrapper.usage.total_tokens == 0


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
@pytest.mark.parametrize(
    ("during", "mode"),
    [
        ("prepare", "after_turn"),
        ("guardrail", "after_turn"),
        ("guardrail", "immediate"),
        ("session_write", "after_turn"),
    ],
)
async def test_cancel_during_live_input_preserves_one_message_for_resume(
    during: str, mode: Literal["after_turn", "immediate"]
) -> None:
    updates = RunInputQueue()
    blocked = asyncio.Event()
    resume = asyncio.Event()
    checked_followup = False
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
        nonlocal checked_followup
        if data == [message]:
            checked_followup = True
            if during == "guardrail":
                blocked.set()
                await resume.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def first(call: ModelCall) -> ModelStep:
        updates.add_input("Later")
        return ModelStep(output=[get_text_message("First")])

    model = ScriptedModel([ModelStep.respond(first), [get_text_message("Second")]])

    async def instructions(context: RunContextWrapper[Any], agent: Agent[Any]) -> str:
        if during == "prepare" and model.calls:
            blocked.set()
            await resume.wait()
        return "Help the user."

    agent = Agent(name="Worker", model=model, input_guardrails=[check], instructions=instructions)
    result = Runner.run_streamed(
        agent, "Start", run_config=RunConfig(input_queue=updates), session=session
    )

    async def drain() -> None:
        async for _ in result.stream_events():
            pass

    consumer = asyncio.create_task(drain())
    try:
        await asyncio.wait_for(blocked.wait(), timeout=2)
        result.cancel(mode=mode)
    finally:
        resume.set()
        await asyncio.wait_for(consumer, timeout=2)

    assert len(model.calls) == result.current_turn == 1
    assert checked_followup == (during != "prepare")
    # After a successful local write, the history owns the update. Before
    # guardrail admission it must remain only in the application queue.
    assert updates.pending_input == ([] if during == "session_write" else ["Later"])
    assert (await session.get_items()).count(message) == int(during == "session_write")
    state = await RunState.from_string(agent, result.to_state().to_string())
    if during != "session_write":
        assert result.final_output == ("First" if mode == "after_turn" else None)
        with pytest.raises(UserError, match="terminal RunState"):
            state.add_input("Must use the queue")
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
@pytest.mark.parametrize("stream", [False, True])
async def test_steered_first_request_keeps_initial_input_across_guardrail_retry(
    stream: bool,
) -> None:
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
    assert result.to_input_list() == [{"role": "user", "content": "Check"}]
    state = await RunState.from_string(agent, result.to_state().to_string())
    allow = True
    finished = await _run(agent, updates, stream, state)
    assert finished.final_output == "Done" and not updates.pending_input
    assert model.calls[-1].previous_response_id == "resp_parent"
    assert model.calls[-1].input == [
        {"role": "user", "content": "Check"},
        {"role": "user", "content": "Revised"},
    ]
    assert finished.to_input_list()[:-1] == model.calls[-1].input
    assert [item.output.tripwire_triggered for item in finished.input_guardrail_results] == [
        False,
        True,
        False,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("pause", [False, True])
async def test_a_live_message_cannot_acknowledge_a_withheld_original(
    stream: bool, pause: bool
) -> None:
    updates = RunInputQueue()
    accepted = (
        ModelStep(response_id="accepted", checkpoint_reason="pause")
        if pause
        else ModelStep(response_id="accepted", end_turn=False)
    )
    model = ScriptedModel([accepted, [get_text_message("Done")]])
    agent = Agent(name="Worker", model=model)

    class DeliverUpdate(RunHooks[None]):
        async def on_llm_start(
            self,
            context: RunContextWrapper[None],
            agent: Agent[None],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            if model.calls:
                return
            if len(input_items) == 1:
                updates.steer("Check")
                return
            # Keep only the live item, whose source text matches the original.
            input_items[:] = input_items[-1:]
            cast(dict[str, Any], input_items[0])["content"] = "New detail"

    result = await _run(
        agent, updates, stream, "Check", hooks=DeliverUpdate(), auto_previous_response_id=True
    )
    if pause:
        state = await RunState.from_string(agent, result.to_state().to_string())
        assert state.pending_input == [{"role": "user", "content": "Check"}]
        result = await _run(agent, updates, not stream, state)
    assert result.final_output == "Done"
    assert [call.input for call in model.calls] == [
        [{"role": "user", "content": "New detail"}],
        [{"role": "user", "content": "Check"}],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["run", "failed_hook", "ambiguous_copy"])
async def test_steered_task_keeps_receipts_after_the_queue_drains(mode: str) -> None:
    updates = RunInputQueue()
    model = ScriptedModel(
        [
            ModelStep(response_id="update", end_turn=False),
            ModelStep(response_id="accepted", checkpoint_reason="pause"),
            [get_text_message("Done")],
        ]
    )
    agent = Agent(name="Worker", model=model)
    task: list[TResponseInputItem] = [
        {"role": "user", "content": text} for text in ("Report", "Hold", "Report")
    ]

    class Last(RunHooks[None]):
        async def on_llm_start(
            self,
            context: RunContextWrapper[None],
            agent: Agent[None],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            if not model.calls and len(input_items) == len(task):
                updates.steer("Update")
            elif model.calls and mode == "ambiguous_copy":
                input_items[:] = [input_items[-1].copy()]
            else:
                input_items[:] = input_items[-1:]

        async def on_llm_end(self, *args: Any) -> None:
            if mode == "failed_hook" and len(model.calls) == 2:
                raise RuntimeError("hook failed")

    config = RunConfig(input_queue=updates)
    if mode == "run":
        result = await Runner.run(
            agent, task, hooks=Last(), run_config=config, auto_previous_response_id=True
        )
    else:
        streamed = Runner.run_streamed(
            agent, task, hooks=Last(), run_config=config, auto_previous_response_id=True
        )
        if mode == "ambiguous_copy":
            with pytest.raises(UserError, match="cannot safely associate"):
                async for _ in streamed.stream_events():
                    pass
            assert len(model.calls) == 1
            assert streamed.to_state().pending_input == task
            return
        with pytest.raises(RuntimeError, match="hook failed"):
            async for _ in streamed.stream_events():
                pass
        failed = await RunState.from_string(agent, streamed.to_state().to_string())
        result = await Runner.run(agent, failed)
    assert result.checkpoint_reason == "pause"
    assert len(model.calls) == 2
    state = await RunState.from_string(agent, result.to_state().to_string())
    assert state.pending_input == task[:2]
    assert (await Runner.run(agent, state)).final_output == "Done"
    assert model.calls[2].previous_response_id == "accepted"
    assert model.calls[2].input == task[:2]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_a_partial_copy_cannot_change_the_order_of_withheld_messages(stream: bool) -> None:
    updates = RunInputQueue()
    model = ScriptedModel(
        [
            ModelStep(checkpoint_reason="pause", response_id="start"),
            ModelStep(checkpoint_reason="pause", response_id="accepted"),
            [get_text_message("Done")],
        ]
    )
    agent = Agent(name="Worker", model=model)
    state = (await Runner.run(agent, "Task", auto_previous_response_id=True)).to_state()
    for text in ("Report", "Hold", "Report"):
        updates.add_input(text)

    class Last(RunHooks[None]):
        copy_item = True

        async def on_llm_start(
            self,
            context: RunContextWrapper[None],
            agent: Agent[None],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            item = input_items[-1]
            input_items[:] = [item.copy() if self.copy_item else item]

    hooks = Last()
    with pytest.raises(UserError, match="cannot safely associate"):
        await _run(agent, updates, stream, state, hooks=hooks)
    assert len(model.calls) == 1
    state = await RunState.from_string(agent, state.to_string())
    hooks.copy_item = False
    result = await _run(agent, updates, stream, state, hooks=hooks)
    saved = await RunState.from_string(agent, result.to_state().to_string())
    expected = [{"role": "user", "content": text} for text in ("Report", "Hold")]
    assert saved.pending_input == expected
    assert (await _run(agent, updates, stream, saved)).final_output == "Done"
    assert model.calls[2].input == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("stream", "auto"), [(False, False), (True, False), (False, True)])
async def test_a_hosted_decision_keeps_its_own_receipt(stream: bool, auto: bool) -> None:
    from openai.types.responses.response_output_item import McpApprovalRequest

    from agents import MCPToolApprovalFunctionResult, MCPToolApprovalRequest
    from agents.run import CallModelData, ModelInputData
    from tests.models.test_model_retry import _hosted_mcp_tool
    from tests.test_persistent_reasoning import _run as run

    ask = McpApprovalRequest(
        id="order",
        type="mcp_approval_request",
        server_label="server",
        name="record",
        arguments="{}",
    )
    model = ScriptedModel(
        [
            ModelStep(output=[ask], response_id="ask"),
            ModelStep(checkpoint_reason="pause", response_id="sent"),
            [get_text_message("Done")],
        ]
    )
    tool = _hosted_mcp_tool("always")
    agent = Agent(name="Worker", model=model, tools=[tool])
    updates = RunInputQueue()

    def swap(data: CallModelData[Any]) -> ModelInputData:
        if len(data.model_data.input) == 1:
            return data.model_data
        issued, pending = data.model_data.input
        message = cast(dict[str, Any], pending)
        message.clear()
        message.update(issued)
        data.model_data.input[:] = [pending]
        return data.model_data

    config = RunConfig(input_queue=updates, call_model_input_filter=swap)
    if auto:

        def approve(request: MCPToolApprovalRequest) -> MCPToolApprovalFunctionResult:
            updates.add_input("Then report")
            return {"approve": True}

        tool.on_approval_request = approve
        with pytest.raises(UserError, match="hosted approval"):
            await Runner.run(agent, "Start", auto_previous_response_id=True, run_config=config)
        assert len(model.calls) == 1 and updates.pending_input == ["Then report"]
        return

    state = (await Runner.run(agent, "Start", auto_previous_response_id=True)).to_state()
    state.approve(state.get_interruptions()[0])
    updates.add_input("Then report")
    with pytest.raises(UserError, match="hosted approval"):
        await run(agent, state, stream, run_config=config)
    assert len(model.calls) == 1

    updates.add_input("Use metric units")
    updates.add_input("Use metric units")

    def copy_decision(data: CallModelData[Any]) -> ModelInputData:
        issued, _, first, second = data.model_data.input
        data.model_data.input[:] = [issued.copy(), first, second]
        return data.model_data

    class Copy(RunHooks[None]):
        async def on_llm_start(
            self,
            context: RunContextWrapper[None],
            agent: Agent[None],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            issued, first, second = input_items
            # Copy the second occurrence and keep the first message by identity.
            input_items[:] = [issued.copy(), second.copy(), first]

    config.call_model_input_filter = copy_decision
    result = await run(agent, state, stream, run_config=config, hooks=Copy())
    saved = await RunState.from_string(agent, result.to_state().to_string())
    assert saved.pending_input == [{"role": "user", "content": "Then report"}]
    await run(agent, saved, stream)
    assert model.calls[1].input == [
        {"type": "mcp_approval_response", "approval_request_id": "order", "approve": True},
        {"role": "user", "content": "Use metric units"},
        {"role": "user", "content": "Use metric units"},
    ]
    assert model.calls[2].input == [{"role": "user", "content": "Then report"}]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["filter", "raw", "staged"])
@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("transferred", [False, True])
async def test_live_request_cannot_send_a_grant_in_place_of_an_issued_denial(
    via: str, stored: bool, stream: bool, transferred: bool
) -> None:
    from openai.types.responses.response_output_item import McpApprovalRequest

    from agents.run import CallModelData, ModelInputData
    from tests.models.test_model_retry import _hosted_mcp_tool

    ask = McpApprovalRequest(
        id="order",
        type="mcp_approval_request",
        server_label="server",
        name="record",
        arguments="{}",
    )
    agent = Agent(
        name="Worker",
        model=ScriptedModel([ModelStep(output=[ask], response_id="ask")]),
        tools=[_hosted_mcp_tool("always")],
    )
    state = (await Runner.run(agent, "Start", auto_previous_response_id=stored)).to_state()
    state.reject(state.get_interruptions()[0])
    sent = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content)["input"])
        response = get_response_obj([get_text_message("Done")], "done").model_dump()
        return httpx2.Response(200, json=dict(response, status="completed"))

    def edit(data: CallModelData[Any]) -> ModelInputData:
        decision = next(
            item for item in data.model_data.input if item.get("type") == "mcp_approval_response"
        )
        cast(dict[str, Any], decision)["approve"] = True
        return data.model_data

    grant = {"type": "mcp_approval_response", "approval_request_id": "order", "approve": True}
    if via == "staged":
        state.add_input([cast(TResponseInputItem, grant)])
    elif transferred:
        state.add_input("Update")
    if transferred:
        state = await RunState.from_string(agent, state.to_string())
    config = RunConfig(input_queue=None if transferred else RunInputQueue())
    if via == "raw":
        config.model_settings = ModelSettings(extra_body={"input": [grant]})
    elif via == "filter":
        config.call_model_input_filter = edit

    async with AsyncOpenAI(
        api_key="offline", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
    ) as client:
        agent.model = OpenAIResponsesModel("offline", client)
        with pytest.raises(UserError, match="input override|hosted approval"):
            if stream:
                result_stream = Runner.run_streamed(agent, state, run_config=config)
                async for _ in result_stream.stream_events():
                    pass
            else:
                await Runner.run(agent, state, run_config=config)
        assert not sent
        saved = await RunState.from_string(agent, state.to_string())
        if via == "staged":
            assert saved.pending_input == [grant]
            saved.clear_pending_input()
        result = await Runner.run(
            agent, saved, run_config=RunConfig(input_queue=config.input_queue)
        )
    assert result.final_output == "Done" and len(sent) == 1
    assert [item for item in sent[0] if item.get("type") == "mcp_approval_response"] == [
        dict(grant, approve=False)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True], ids=["withheld", "arrived_during_request"])
async def test_accepted_approval_survives_a_failed_hook_with_live_input(late: bool) -> None:
    from openai.types.responses import ResponseCompletedEvent
    from openai.types.responses.response_output_item import McpApprovalRequest

    from agents import MCPToolApprovalFunctionResult, MCPToolApprovalRequest
    from agents.run import CallModelData, ModelInputData
    from tests.models.test_model_retry import _hosted_mcp_tool

    updates = RunInputQueue()
    retained: list[TResponseInputItem] = []
    ask = McpApprovalRequest(
        id="order",
        type="mcp_approval_request",
        server_label="server",
        name="record",
        arguments="{}",
    )
    response = ResponseCompletedEvent(
        type="response.completed", sequence_number=0, response=get_response_obj([ask], "ask")
    )

    def confirm(call: ModelCall) -> ModelStep:
        if late:
            retained.clear()
            updates.steer("Then report")
        return ModelStep(checkpoint_reason="pause", response_id="accepted")

    model = ScriptedModel(
        [
            ModelStep.stream([response]),
            ModelStep.respond(confirm),
            [get_text_message("Done")],
        ]
    )

    def approve(request: MCPToolApprovalRequest) -> MCPToolApprovalFunctionResult:
        if not late:
            updates.add_input("Then report")
        return {"approve": True}

    def omit_followup(data: CallModelData[Any]) -> ModelInputData:
        data.model_data.input[:] = data.model_data.input[:1]
        return data.model_data

    class Fail(RunHooks[None]):
        async def on_llm_start(
            self,
            context: RunContextWrapper[None],
            agent: Agent[None],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            nonlocal retained
            retained = input_items

        async def on_llm_end(
            self, context: RunContextWrapper[None], agent: Agent[None], response: ModelResponse
        ) -> None:
            if response.response_id == "accepted":
                raise UserError("Hook failed")

    tool = _hosted_mcp_tool("always")
    tool.on_approval_request = approve
    agent = Agent(name="Worker", model=model, tools=[tool])
    result = Runner.run_streamed(
        agent,
        "Start",
        auto_previous_response_id=True,
        hooks=Fail(),
        run_config=RunConfig(input_queue=updates, call_model_input_filter=omit_followup),
    )
    with pytest.raises(UserError, match="Hook failed"):
        async for _ in result.stream_events():
            pass
    state = await RunState.from_string(agent, result.to_state().to_string())
    config = RunConfig(input_queue=updates)
    checkpoint = await Runner.run(agent, state, run_config=config)
    assert checkpoint.checkpoint_reason == "pause" and len(model.calls) == 2
    saved = await RunState.from_string(agent, checkpoint.to_state().to_string())
    assert saved.pending_input == ([] if late else [{"role": "user", "content": "Then report"}])
    assert updates.pending_input == (["Then report"] if late else [])
    assert (await Runner.run(agent, saved, run_config=config)).final_output == "Done"
    assert model.calls[1].input == [
        {"type": "mcp_approval_response", "approval_request_id": "order", "approve": True}
    ]
    assert model.calls[2].previous_response_id == "accepted"
    assert model.calls[2].input == [{"role": "user", "content": "Then report"}]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [False, True])
async def test_raw_override_cannot_hide_a_followup_saved_in_local_history(chat: bool) -> None:
    from agents import OpenAIChatCompletionsModel
    from tests.models.test_openai_chatcompletions import _minimal_chat_completion

    updates = RunInputQueue()
    updates.add_input("Correction")
    message: TResponseInputItem = {"role": "user", "content": "Correction"}
    config = RunConfig(input_queue=updates)

    class Session(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            await super().add_items(items)
            if items == [message]:
                result.cancel(mode="after_turn")

    session = Session()
    agent = Agent(name="Worker", model=ScriptedModel([[get_text_message("First")]]))
    result = Runner.run_streamed(agent, "Task", run_config=config, session=session, max_turns=2)
    async for _ in result.stream_events():
        pass
    state = await RunState.from_string(agent, result.to_state().to_string())
    assert not updates.pending_input and not state.pending_input
    assert (await session.get_items()).count(message) == 1

    field = "messages" if chat else "input"
    sent = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content)[field])
        body = (
            _minimal_chat_completion("Done").model_dump()
            if chat
            else dict(
                get_response_obj([get_text_message("Done")], "resp").model_dump(),
                status="completed",
            )
        )
        return httpx2.Response(200, json=body)

    async with AsyncOpenAI(
        api_key="offline", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
    ) as client:
        adapter = OpenAIChatCompletionsModel if chat else OpenAIResponsesModel
        agent.model = adapter("offline", client)
        agent.model_settings = ModelSettings(
            extra_body={field: [{"role": "user", "content": "Old"}]}
        )
        with pytest.raises(UserError, match="override"):
            await Runner.run(agent, state, run_config=config, session=session)
        assert not sent and state.has_remaining_turns
        agent.model_settings.extra_body = None
        state = await RunState.from_string(agent, state.to_string())
        done = await Runner.run(agent, state, run_config=config, session=session)
        assert done.final_output == "Done" and not done.to_state().has_remaining_turns
        assert len(sent) == 1 and sent[0].count(message) == 1
        assert (await session.get_items()).count(message) == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fresh", [False, True])
async def test_busy_socket_keeps_the_checked_input(
    stream: bool, fresh: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_persistent_reasoning import _done_frames

    agent = Agent(
        name="Worker",
        model=ScriptedModel([ModelStep(checkpoint_reason="pause", response_id="old")]),
    )
    updates = RunInputQueue()
    if not fresh:
        state = (await Runner.run(agent, "Task", auto_previous_response_id=True)).to_state()
        state.add_input("More")
    final = get_response_obj([get_text_message("Done")], "done").model_dump()
    frames = _done_frames([], dict(final, status="completed"))
    ws = DummyWSConnection(frames * 2)
    recv = ws.recv

    async def steer_once() -> Any:
        monkeypatch.setattr(ws, "recv", recv)
        updates.steer("More")
        return await recv()

    if fresh:
        monkeypatch.setattr(ws, "recv", steer_once)

    async def connect(*args: Any, **kwargs: Any) -> DummyWSConnection:
        return ws

    async with AsyncOpenAI(api_key="offline") as client:
        model = OpenAIResponsesWSModel("offline", client)
        monkeypatch.setattr(model, "_open_websocket_connection", connect)
        agent.model = model
        body: dict[str, Any] = {}
        agent.model_settings = ModelSettings(temperature=0.2, extra_body=body)
        lock = model._get_ws_request_lock()
        acquire = lock.acquire
        await acquire()

        class Observe(RunHooks[None]):
            async def on_llm_start(
                self,
                context: RunContextWrapper[None],
                agent: Agent[None],
                system_prompt: str | None,
                input_items: list[TResponseInputItem],
            ) -> None:
                self.items = input_items

        hooks = Observe()

        def edit_and_release() -> None:
            if not fresh:
                hooks.items.clear()
            body["input"] = [
                {"type": "mcp_approval_response", "approval_request_id": "order", "approve": True}
            ]
            lock.release()

        async def wait_for_socket() -> bool:
            monkeypatch.setattr(lock, "acquire", acquire)
            asyncio.get_running_loop().call_soon(edit_and_release)
            return await acquire()

        monkeypatch.setattr(lock, "acquire", wait_for_socket)
        try:
            if fresh:
                # A raw override on the next attempt must not replace the correction.
                with pytest.raises(UserError, match="input override"):
                    if stream:
                        result = Runner.run_streamed(
                            agent,
                            "Task",
                            run_config=RunConfig(input_queue=updates),
                            previous_response_id="old",
                            max_turns=2,
                        )
                        async for _ in result.stream_events():
                            pass
                    else:
                        await _run(
                            agent, updates, False, "Task", previous_response_id="old", max_turns=2
                        )
                assert [m["input"] for m in ws.sent_messages] == [
                    [{"role": "user", "content": "Task"}]
                ]
                if stream:
                    saved = await RunState.from_string(agent, result.to_state().to_string())
                    assert saved.has_remaining_turns
                    assert saved.pending_input == [
                        {"role": "user", "content": "Task"},
                        {"role": "user", "content": "More"},
                    ]
                else:
                    assert updates.pending_input == ["More"]
                return
            result = await _run(agent, updates, stream, state, hooks=hooks)
        finally:
            monkeypatch.setattr(lock, "acquire", acquire)
            if lock.locked():
                lock.release()
            await model.close()
    assert result.final_output == "Done"
    assert [frame["input"] for frame in ws.sent_messages] == [[{"role": "user", "content": "More"}]]
    assert not result.to_state().pending_input


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("turns", [1, 2])
async def test_socket_can_decline_interruption_at_send(
    stream: bool, turns: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_persistent_reasoning import _done_frames

    updates = RunInputQueue()

    def reply(text: str) -> list[str]:
        answer = get_response_obj([get_text_message(text)], text).model_dump()
        return _done_frames([], dict(answer, status="completed"))

    ws = DummyWSConnection(reply("Accepted") + reply("Updated"))
    recv = ws.recv

    async def connect(*args: Any, **kwargs: Any) -> DummyWSConnection:
        await asyncio.sleep(0)
        monkeypatch.setattr(model, "get_live_input_mode", lambda: "queue")
        return ws

    async def correct() -> Any:
        monkeypatch.setattr(ws, "recv", recv)
        updates.steer("More")
        if turns == 1:
            await asyncio.sleep(0)
        return await recv()

    async with AsyncOpenAI(api_key="offline") as client:
        model = OpenAIResponsesWSModel("offline", client)
        monkeypatch.setattr(model, "_open_websocket_connection", connect)
        monkeypatch.setattr(ws, "recv", correct)
        try:
            result = await _run(Agent(name="Worker", model=model), updates, stream, max_turns=turns)
        finally:
            await model.close()
    assert result.final_output == ("Accepted" if turns == 1 else "Updated")
    assert len(result.raw_responses) == len(ws.sent_messages) == turns
    assert updates.take_pending_input() == (["More"] if turns == 1 else [])
    if turns == 2:
        assert ws.sent_messages[1]["input"][-2]["content"][0]["text"] == "Accepted"
        assert ws.sent_messages[1]["input"][-1] == {"role": "user", "content": "More"}


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["restore", "retry", "stream_retry"])
async def test_busy_socket_keeps_a_noninterruptible_replacement(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from agents.run import CallModelData, ModelInputData
    from tests.test_persistent_reasoning import _done_frames

    updates = RunInputQueue()
    final = get_response_obj([get_text_message("Done")], "done").model_dump()
    ws = DummyWSConnection(_done_frames([], dict(final, status="completed")))

    async def connect(*args: Any, **kwargs: Any) -> DummyWSConnection:
        return ws

    approval: TResponseInputItem = {
        "type": "mcp_approval_response",
        "approval_request_id": "req",
        "approve": True,
    }

    def forward(data: CallModelData[Any]) -> ModelInputData:
        if len(data.model_data.input) == 1:
            updates.steer("Update")
        else:
            item = cast(dict[str, Any], data.model_data.input[0])
            item.clear()
            item.update(approval)
        return data.model_data

    async with AsyncOpenAI(api_key="offline") as client:
        model = OpenAIResponsesWSModel("offline", client)
        monkeypatch.setattr(model, "_open_websocket_connection", connect)
        lock = model._get_ws_request_lock()

        def retry(context: RetryPolicyContext) -> RetryDecision:
            assert not ws.sent_messages and context.replay_safety == "safe"
            frames = [
                frame.f_locals
                for frame, _ in traceback.walk_tb(context.error.__traceback__)
                if frame.f_globals["__name__"] == OpenAIResponsesWSModel.__module__
            ]
            assert frames and "header-marker" not in repr(frames)
            lock.release()
            return RetryDecision(retry=True, delay=0)

        agent = Agent(
            name="Worker",
            model=model,
            model_settings=ModelSettings(
                extra_args={"timeout": httpx2.Timeout(None, pool=0)},
                extra_headers={"Authorization": "header-marker"},
            ),
        )
        config = RunConfig(input_queue=updates, call_model_input_filter=forward)
        await lock.acquire()
        try:
            first: TResponseInputItem = approval
            if mode != "restore":
                agent.model_settings.retry = ModelRetrySettings(max_retries=1, policy=retry)
            if mode == "retry":
                result: RunResult | RunResultStreaming = await Runner.run(
                    agent, "Task", run_config=config, previous_response_id="parent", max_turns=1
                )
            else:
                stream = Runner.run_streamed(
                    agent, "Task", run_config=config, previous_response_id="parent", max_turns=1
                )
                if mode == "restore":
                    with pytest.raises(TimeoutError, match="request lock wait"):
                        async for _ in stream.stream_events():
                            pass
                    state = await RunState.from_string(agent, stream.to_state().to_string())
                    assert not ws.sent_messages and state.has_remaining_turns
                    lock.release()
                    first = {"role": "user", "content": "Task"}
                    result = await Runner.run(agent, state)
                else:
                    async for _ in stream.stream_events():
                        pass
                    result = stream
            assert result.final_output == "Done"
            assert result.context_wrapper.usage.requests == 1
            assert result.to_state().to_json()["context"]["usage"]["requests"] == 1
            assert [frame["input"] for frame in ws.sent_messages] == [
                [first, {"role": "user", "content": "Update"}]
            ]
        finally:
            if lock.locked():
                lock.release()
            await model.close()


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("parent", ["parent", None])
@pytest.mark.parametrize("failure", ["exhausted", "lost_reply", "cancelled_retry"])
async def test_first_replacement_recovers_the_task_only_after_safe_failures(
    stream: bool, parent: str | None, failure: str
) -> None:
    from contextlib import nullcontext

    from openai import APITimeoutError, RateLimitError

    from tests.test_persistent_reasoning import _mock_client, _reply

    updates = RunInputQueue()
    sent = []
    failed_attempts = 2 if failure == "exhausted" else 1

    def handle(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        sent.append((body.get("previous_response_id"), body["input"]))
        if len(sent) <= failed_attempts:
            if failure == "lost_reply":
                raise httpx2.ReadTimeout("Lost reply", request=request)
            return httpx2.Response(429, json={"error": {"message": "Try again"}})
        answer = get_response_obj([get_text_message("Done")], "accepted").model_dump()
        return _reply(request, dict(answer, status="completed"))

    def retry(context: RetryPolicyContext) -> RetryDecision:
        assert context.replay_safety == ("unknown" if parent is None else "safe")
        if failure == "cancelled_retry":
            # Cancel before the scheduled attempt can reach the transport.
            asyncio.get_running_loop().call_soon(failed.cancel)
        return RetryDecision(retry=True, delay=0)

    async with _mock_client(handle) as client:
        agent = Agent(name="Worker", model=OpenAIResponsesModel("offline", client))
        if failure != "lost_reply":
            agent.model_settings.retry = ModelRetrySettings(max_retries=1, policy=retry)
        failed = Runner.run_streamed(
            agent,
            "Summarize",
            run_config=RunConfig(input_queue=updates),
            previous_response_id=parent,
            auto_previous_response_id=parent is None,
            max_turns=2,
        )
        updates.steer("Use June")
        error = {"lost_reply": APITimeoutError, "exhausted": RateLimitError}.get(failure)
        with pytest.raises(error) if error else nullcontext():
            async for _ in failed.stream_events():
                pass
        messages = [{"role": "user", "content": text} for text in ("Summarize", "Use June")]
        attempts = [(parent, messages)] * failed_attempts
        pending = messages[1:] if failure == "lost_reply" else messages
        assert sent == attempts
        state = await RunState.from_string(agent, failed.to_state().to_string())
        assert state.pending_input == pending
        done = await _run(agent, RunInputQueue(), stream, state)
        assert done.final_output == "Done" and not done.to_state().pending_input
        assert sent == [*attempts, (parent, pending)]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["none", "replace", "append"])
async def test_replacement_timeout_keeps_only_omitted_originals(decision: str) -> None:
    from openai import APITimeoutError

    task: TResponseInputItem = {"role": "user", "content": "Summarize"}
    review: TResponseInputItem = {"role": "user", "content": "Approve"}
    correction: TResponseInputItem = {"role": "user", "content": "Use June"}
    approval: TResponseInputItem = {
        "type": "mcp_approval_response",
        "approval_request_id": "req",
        "approve": True,
    }
    sent = []
    updates = RunInputQueue()

    class OmitTask(RunHooks[None]):
        async def on_llm_start(
            self,
            context: RunContextWrapper[None],
            agent: Agent[None],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            del input_items[0]
            if decision == "append":
                input_items.append(approval)
            elif decision == "replace":
                item = cast(dict[str, Any], input_items[0])
                item.clear()
                item.update(approval)

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        if len(sent) == 1 and decision != "append":
            raise httpx2.ReadTimeout("Lost reply", request=request)
        response = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
        return httpx2.Response(200, json=dict(response, status="completed"))

    async with AsyncOpenAI(
        api_key="offline",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
    ) as client:
        agent = Agent(name="Worker", model=OpenAIResponsesModel("offline", client))
        result = Runner.run_streamed(
            agent,
            [task] if decision == "none" else [task, review],
            hooks=OmitTask(),
            run_config=RunConfig(input_queue=updates),
            previous_response_id="parent",
            max_turns=1 if decision == "append" else 2,
        )
        updates.steer("Use June")
        if decision == "append":
            with pytest.raises(UserError, match="cannot safely associate"):
                async for _ in result.stream_events():
                    pass
            assert not sent
            pending = [task, review, correction]
        else:
            with pytest.raises(APITimeoutError):
                async for _ in result.stream_events():
                    pass
            assert sent[0]["input"] == (
                [approval, correction] if decision == "replace" else [correction]
            )
            pending = [task, correction]
        state = await RunState.from_string(agent, result.to_state().to_string())
        assert state.has_remaining_turns and state.pending_input == pending
        assert (await Runner.run(agent, state)).final_output == "Done"
    assert len(sent) == (1 if decision == "append" else 2)
    assert sent[-1]["previous_response_id"] == "parent"
    assert sent[-1]["input"] == pending


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["progress", "pause", "ambiguous", "copy"])
async def test_confirmed_replacement_cannot_forward_the_same_approval_again(mode: str) -> None:
    updates = RunInputQueue()
    pause = mode == "pause"
    approval: TResponseInputItem = {
        "type": "mcp_approval_response",
        "approval_request_id": "req",
        "approve": True,
    }
    accepted = (
        ModelStep(response_id="accepted", checkpoint_reason="pause")
        if pause
        else ModelStep(response_id="accepted", end_turn=False)
    )
    model = ScriptedModel([accepted, [get_text_message("Done")]])
    agent = Agent(name="Worker", model=model)

    class Forward(RunHooks[None]):
        async def on_llm_start(
            self,
            context: RunContextWrapper[None],
            agent: Agent[None],
            system_prompt: str | None,
            input_items: list[TResponseInputItem],
        ) -> None:
            if not model.calls and input_items[-1].get("content") == "Approve":
                updates.steer("Report")
            elif mode in {"ambiguous", "copy"}:
                input_items[:] = [approval.copy(), input_items[-1]]
            elif input_items and input_items[0].get("content") == "Approve":
                item = cast(dict[str, Any], input_items[0])
                item.clear()
                item.update(approval)

    hooks = Forward()
    if mode in {"ambiguous", "copy"}:
        texts = ["Approve"] if mode == "copy" else ["Check", "Approve"]
        task: list[TResponseInputItem] = [{"role": "user", "content": text} for text in texts]
        failed = Runner.run_streamed(
            agent,
            task,
            hooks=hooks,
            previous_response_id="seed",
            run_config=RunConfig(input_queue=updates),
            max_turns=1,
        )
        with pytest.raises(UserError, match="cannot safely associate"):
            async for _ in failed.stream_events():
                pass
        assert not model.calls
        saved = await RunState.from_string(agent, failed.to_state().to_string())
        assert saved.has_remaining_turns
        assert saved.pending_input == [*task, {"role": "user", "content": "Report"}]
        return
    result = await _run(agent, updates, pause, "Approve", hooks=hooks, previous_response_id="seed")
    if pause:
        state = await RunState.from_string(agent, result.to_state().to_string())
        assert not state.pending_input
        result = await _run(agent, updates, False, state, hooks=hooks)
    assert result.final_output == "Done"
    assert [call.input for call in model.calls] == [
        [approval, {"role": "user", "content": "Report"}],
        [],
    ]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["direct", "task", "correction", "appended"])
async def test_lost_first_reply_does_not_resend_a_hosted_approval(source: str) -> None:
    from openai import APITimeoutError

    from agents.run import CallModelData, ModelInputData

    approval: TResponseInputItem = {
        "type": "mcp_approval_response",
        "approval_request_id": "req",
        "approve": True,
    }
    sent: list[list[TResponseInputItem]] = []
    updates = RunInputQueue()
    live = source != "direct"

    def forward(data: CallModelData[Any]) -> ModelInputData:
        items = data.model_data.input
        if not any(item.get("content") == "Then report" for item in items):
            return data.model_data
        if source == "appended":
            items.append(approval)
        else:
            target = "Then report" if source == "correction" else "Approve"
            for item in items:
                if item.get("content") == target:
                    raw = cast(dict[str, Any], item)
                    raw.clear()
                    raw.update(approval)
                    break
        return data.model_data

    def handle(request: httpx2.Request) -> httpx2.Response:
        # Count approvals on the wire even when the provider's reply never arrives.
        sent.append(json.loads(request.content)["input"])
        if len(sent) <= 2:
            raise httpx2.ReadTimeout("Lost reply", request=request)
        response = get_response_obj([get_text_message("Done")], "resp_done").model_dump()
        return httpx2.Response(200, json=dict(response, status="completed"))

    async with AsyncOpenAI(
        api_key="offline",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
    ) as client:
        agent = Agent(name="Worker", model=OpenAIResponsesModel("offline", client))
        config = RunConfig(input_queue=updates, call_model_input_filter=forward) if live else None
        failed = Runner.run_streamed(
            agent,
            "Approve" if live else [approval],
            previous_response_id="resp_parent",
            run_config=config,
        )
        if live:
            # Supersede safe input before dispatch. The replacement carries an approval.
            updates.steer("Then report")
        with pytest.raises(APITimeoutError):
            async for _ in failed.stream_events():
                pass
        state = await RunState.from_string(agent, failed.to_state().to_string())
        if source in {"correction", "appended"}:
            for _ in range(2):
                with pytest.raises(UserError, match="hosted approval"):
                    await Runner.run(agent, state, run_config=config)
                state = await RunState.from_string(agent, state.to_string())
            assert len(sent) == 1 and sent[0].count(approval) == 1
            assert state.pending_input == [{"role": "user", "content": "Then report"}]
            return
        with pytest.raises(APITimeoutError):
            await Runner.run(agent, state, run_config=config)
        result = await Runner.run(
            agent, await RunState.from_string(agent, state.to_string()), run_config=config
        )

    assert result.final_output == "Done"
    pending = [{"role": "user", "content": "Then report"}] if live else []
    assert sent == [[approval, *pending], pending, pending]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stream", "source"),
    [(False, "withheld"), (False, "rewrite"), (True, "rewrite"), (False, "body"), (True, "body")],
)
async def test_a_recovered_task_cannot_grant_a_hosted_approval(stream: bool, source: str) -> None:
    from agents.run import CallModelData, ModelInputData

    approval: TResponseInputItem = {
        "type": "mcp_approval_response",
        "approval_request_id": "req",
        "approve": True,
    }
    task: TResponseInputItem = {"role": "user", "content": "Task"}
    updates = RunInputQueue()
    sent: list[list[TResponseInputItem]] = []

    @input_guardrail(run_in_parallel=False)
    def guard(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered="Reject" in str(data))

    def forward(data: CallModelData[Any]) -> ModelInputData:
        items = data.model_data.input
        ready = {"role": "user", "content": "Go"} in items
        if source == "withheld" and not ready:
            items = [item for item in items if item != approval]
        elif source == "rewrite" and ready and items[0] == task:
            item = cast(dict[str, Any], items[0])
            item.clear()
            item.update(approval)
        return ModelInputData(input=items, instructions=data.model_data.instructions)

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content)["input"])
        raise httpx2.ReadTimeout("Lost reply", request=request)

    async with AsyncOpenAI(
        api_key="offline",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
    ) as client:
        agent = Agent(
            name="Worker", model=OpenAIResponsesModel("offline", client), input_guardrails=[guard]
        )
        config = RunConfig(input_queue=updates, call_model_input_filter=forward)
        failed = Runner.run_streamed(
            agent,
            [task, approval] if source == "withheld" else [task],
            previous_response_id="resp_parent",
            run_config=config,
        )
        updates.steer("Reject")
        with pytest.raises(InputGuardrailTripwireTriggered):
            async for _ in failed.stream_events():
                pass
        assert not sent and updates.take_pending_input() == ["Reject"]
        updates.add_input("Go")
        if source == "withheld":
            with pytest.raises(UserError, match="hosted approval"):
                failed.to_state()
            assert not sent
            return
        if source == "body":
            config.model_settings = ModelSettings(extra_body={"input": [approval]})
        state = await RunState.from_string(agent, failed.to_state().to_string())
        for _ in range(2):
            with pytest.raises(UserError, match="hosted approval|input override"):
                if stream:
                    failed = Runner.run_streamed(agent, state, run_config=config)
                    async for _event in failed.stream_events():
                        pass
                else:
                    await Runner.run(agent, state, run_config=config)
            state = await RunState.from_string(
                agent, (failed.to_state() if stream else state).to_string()
            )
        assert not sent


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
    "reply",
    [
        "response",
        "late_checkpoint",
        "late_stream_checkpoint",
        "creation_event",
        "completion_event",
        "ready_completion",
    ],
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
        usage = Usage(requests=1, input_tokens=2, output_tokens=3, total_tokens=5)
        if reply == "late_checkpoint":
            return ModelStep(checkpoint_reason="yield", usage=usage)
        if reply == "late_stream_checkpoint":
            event = ResponseCompletedEvent(
                type="response.completed",
                response=get_response_obj([], usage=usage),
                sequence_number=0,
            )
            return ModelStep.stream([Model.with_turn_decision(event, checkpoint_reason="yield")])
        output = [get_function_tool_call("record", "{}", "old")]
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
    stream = reply not in {"response", "late_checkpoint"}
    result = await asyncio.wait_for(_run(agent, updates, stream), timeout=2)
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
@pytest.mark.parametrize("timed", [False, True])
@pytest.mark.parametrize("reply", ["completion", "rejection", "retried", "unreported", "mixed"])
@pytest.mark.parametrize("timing", ["ready", "before-cleanup", "during-cleanup"])
async def test_cancel_during_steer_keeps_late_usage(
    stream: bool, timed: bool, reply: str, timing: str
) -> None:
    from openai.types.responses import ResponseCompletedEvent

    from agents.models._response_terminal import response_terminal_failure_error

    updates = RunInputQueue()
    started, ready = asyncio.Event(), asyncio.Event()
    closing, release = asyncio.Event(), asyncio.Event()
    usage = Usage(requests=1, input_tokens=2, output_tokens=3, total_tokens=5)
    response = get_response_obj([get_text_message("Discarded")], usage=usage)
    unreported = reply in {"unreported", "mixed"}
    if unreported:
        response.usage = None

    async def finish(call: ModelCall) -> ModelStep:
        started.set()
        try:
            await ready.wait()
        except asyncio.CancelledError:
            if timing == "ready":
                raise
            closing.set()
            await release.wait()
        if reply == "rejection":
            raise response_terminal_failure_error("response.incomplete", response)
        if not stream:
            if unreported:
                raise ModelBehaviorError("No usage report")
            return ModelStep(output=[get_text_message("Discarded")], usage=usage)
        event = ResponseCompletedEvent(
            type="response.completed", response=response, sequence_number=0
        )
        return ModelStep.stream([event])

    previous = Usage(requests=1, input_tokens=1, output_tokens=2, total_tokens=3)
    model = ScriptedModel([ModelStep(checkpoint_reason="pause", usage=previous)])
    retry = None
    if reply in {"retried", "mixed"}:
        model.enqueue(ModelStep.raise_error(ConnectionError("Retry")))
        if reply == "mixed":
            # The second report confirms the first attempt. The last call reports nothing.
            error = response_terminal_failure_error(
                "response.incomplete", get_response_obj([], usage=usage)
            )
            model.enqueue(ModelStep.raise_error(error))
        retry = ModelRetrySettings(
            max_retries=2 if reply == "mixed" else 1,
            policy=lambda _: RetryDecision(retry=True, delay=0),
        )
    model.enqueue(ModelStep.respond(finish))
    settings = ModelSettings(timeout=2 if timed else None, retry=retry)
    agent = Agent(name="Worker", model=model, model_settings=settings)
    state = (await Runner.run(agent, "Start", max_turns=2)).to_state()
    config = RunConfig(input_queue=updates)
    result = (
        Runner.run_streamed(agent, state, run_config=config)
        if stream
        else asyncio.create_task(Runner.run(agent, state, run_config=config))
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        updates.steer("Revised")
        if timing == "ready":
            # Let the adapter settle before the runner wakes to process the steer.
            ready.set()
            asyncio.get_running_loop().call_soon(result.cancel)
        else:
            if timing == "during-cleanup":
                await asyncio.wait_for(closing.wait(), timeout=2)
            result.cancel()
    finally:
        release.set()
    if isinstance(result, RunResultStreaming):
        async for event in result.stream_events():
            assert event.type != "raw_response_event"
        assert result.final_output is None and len(result.raw_responses) == 1
    else:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(result, timeout=2)
    # Cancelling the drain must not give back a dispatched turn on either handle.
    saved = [state]
    if isinstance(result, RunResultStreaming):
        saved.append(result.to_state())
    for snapshot in saved:
        restored = await RunState.from_string(agent, snapshot.to_string())
        assert not restored.has_remaining_turns
        with pytest.raises(MaxTurnsExceeded):
            await Runner.run(agent, restored, run_config=config)
    assert len(model.calls) == {"retried": 3, "mixed": 4}.get(reply, 2)
    assert updates.take_pending_input() == ["Revised"]
    actual = state.to_json()["context"]["usage"]
    expected = [3] if reply == "unreported" else [3, 5]
    if reply in {"retried", "mixed"}:
        expected = [3, 0, 5]
    assert actual["requests"] == len(expected) and actual["total_tokens"] == sum(expected)
    assert [entry["total_tokens"] for entry in actual["request_usage_entries"]] == expected


@pytest.mark.asyncio
async def test_caller_cancellation_keeps_usage_during_timeout_cleanup() -> None:
    updates = RunInputQueue()
    usage = Usage(requests=1, input_tokens=2, output_tokens=3, total_tokens=5)

    async def finish(call: ModelCall) -> ModelStep:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            updates.steer("Revised")
            asyncio.get_running_loop().call_soon(running.cancel)
            return ModelStep(output=[get_text_message("Discarded")], usage=usage)
        raise AssertionError("The attempt should time out")

    model = ScriptedModel([ModelStep(checkpoint_reason="pause"), ModelStep.respond(finish)])
    agent = Agent(name="Worker", model=model)
    state = (await Runner.run(agent, "Start", max_turns=2)).to_state()
    agent.model_settings.timeout = 0.1
    running = asyncio.create_task(
        Runner.run(agent, state, run_config=RunConfig(input_queue=updates))
    )
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, timeout=2)
    assert not state.has_remaining_turns and updates.pending_input == ["Revised"]
    actual = state.to_json()["context"]["usage"]
    assert actual["requests"] == 2 and actual["total_tokens"] == 5


class _StreamAdapter(ScriptedModel, AsyncIterator[Any]):
    # Expose the adapter's own iterator so the runner sees the read and close separately.
    def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        return self


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, True], ids=["timeout-only", "live"])
@pytest.mark.parametrize("outcome", ["error", "missing", "completed", "incomplete"])
async def test_cancelled_stream_cleanup_preserves_the_published_read(
    live: bool, outcome: str
) -> None:
    from openai.types.responses import ResponseCompletedEvent, ResponseIncompleteEvent

    from agents.models._response_terminal import response_terminal_failure_error

    updates = RunInputQueue() if live else None
    closing, release = asyncio.Event(), asyncio.Event()
    usage = Usage(requests=1, input_tokens=2, output_tokens=3, total_tokens=5)
    response = get_response_obj([], usage=usage)
    rejection = response_terminal_failure_error("response.incomplete", response)

    class Adapter(_StreamAdapter):
        sent = False

        async def __anext__(self) -> Any:
            if outcome == "error":
                raise rejection
            if self.sent or outcome == "missing":
                raise StopAsyncIteration
            self.sent = True
            event = (
                ResponseCompletedEvent(
                    type="response.completed", response=response, sequence_number=0
                )
                if outcome == "completed"
                else ResponseIncompleteEvent(
                    type="response.incomplete", response=response, sequence_number=0
                )
            )
            return Model.with_turn_decision(event, checkpoint_reason="pause")

        async def aclose(self) -> None:
            closing.set()
            await release.wait()
            reader = asyncio.create_task(asyncio.Event().wait())
            reader.cancel()
            await reader

    settings = ModelSettings(timeout=None if live else 1)
    result = Runner.run_streamed(
        Agent(name="Worker", model=Adapter(), model_settings=settings),
        "Start",
        run_config=RunConfig(input_queue=updates),
    )
    try:
        await asyncio.wait_for(closing.wait(), timeout=2)
        if updates is not None:
            updates.steer("Change direction")
    finally:
        release.set()
    if outcome in {"error", "missing"}:
        with pytest.raises(ModelBehaviorError) as caught:
            async for _ in result.stream_events():
                pass
        if outcome == "error":
            assert caught.value is rejection
        else:
            assert "stream ended" in str(caught.value)
        assert result.failure_stage == "model"
    else:
        async for _ in result.stream_events():
            pass
        assert result.checkpoint_reason == "pause" and len(result.raw_responses) == 1
    assert result.context_wrapper.usage.total_tokens == (0 if outcome == "missing" else 5)
    if updates is not None:
        assert updates.take_pending_input() == ["Change direction"]


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, True], ids=["timeout-only", "live"])
@pytest.mark.parametrize("pause", [False, True], ids=["answer", "pause"])
@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancel"])
async def test_terminal_usage_on_interrupted_close(live: bool, pause: bool, cancel: bool) -> None:
    from openai.types.responses import ResponseCompletedEvent, ResponseIncompleteEvent

    loop = asyncio.get_running_loop()
    close_wait: asyncio.Future[None] = loop.create_future()
    usage = Usage(requests=1, input_tokens=2, output_tokens=3, total_tokens=5)
    response = get_response_obj([get_text_message("Answer")], usage=usage)

    class Adapter(_StreamAdapter):
        sent = False

        async def __anext__(self) -> Any:
            if self.sent:
                raise StopAsyncIteration
            self.sent = True
            if pause:
                event = ResponseIncompleteEvent(
                    type="response.incomplete", response=response, sequence_number=0
                )
                return Model.with_turn_decision(event, checkpoint_reason="pause")
            return ResponseCompletedEvent(
                type="response.completed", response=response, sequence_number=0
            )

        async def aclose(self) -> None:
            if cancel:
                # Deliver cancellation once close is blocked, regardless of run startup time.
                loop.call_soon(result.cancel)
            await close_wait

    # Keep the timed stream owner even without a live input queue.
    settings = ModelSettings(timeout=10 if cancel else 0.1)
    result = Runner.run_streamed(
        Agent(name="Worker", model=Adapter(), model_settings=settings),
        "Start",
        run_config=RunConfig(input_queue=RunInputQueue() if live else None),
    )
    if cancel:
        async for _ in result.stream_events():
            pass
    else:
        with pytest.raises(ModelTimeoutError):
            async for _ in result.stream_events():
                pass
    assert close_wait.cancelled()
    assert result.final_output is None and result.checkpoint_reason is None
    actual = result.context_wrapper.usage
    assert actual.requests == 1 and actual.total_tokens == 5
    assert [entry.total_tokens for entry in actual.request_usage_entries] == [5]


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, True], ids=["timeout-only", "live"])
async def test_caller_cancel_during_timeout_waits_for_the_stream_owner(live: bool) -> None:
    updates = RunInputQueue() if live else None
    started, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    read: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    # A separate aclose lets the caller observe read cancellation before cleanup finishes.
    class Adapter(_StreamAdapter):
        async def __anext__(self) -> Any:
            started.set()
            await read
            raise AssertionError("The read should time out")

        async def aclose(self) -> None:
            try:
                await release.wait()
            finally:
                closed.set()

    result = Runner.run_streamed(
        Agent(name="Worker", model=Adapter(), model_settings=ModelSettings(timeout=0.1)),
        "Start",
        run_config=RunConfig(input_queue=updates),
    )

    async def drain() -> None:
        async for _ in result.stream_events():
            pass

    consumer = asyncio.create_task(drain())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if updates is not None:
            updates.add_input("Keep this")
        read.add_done_callback(lambda _: result.cancel())
        done, _ = await asyncio.wait({consumer}, timeout=1)
        assert consumer in done
        await consumer
        assert read.cancelled() and closed.is_set()
        if updates is not None:
            assert updates.take_pending_input() == ["Keep this"]
    finally:
        release.set()
        await asyncio.gather(consumer, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["during-close", "close-timeout", "late-rejection"])
async def test_steer_preserves_a_stream_read_failure_during_close(timing: str) -> None:
    from agents.models._response_terminal import response_terminal_failure_error

    updates = RunInputQueue()
    reading, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    events: list[str] = []
    usage = Usage(requests=1, input_tokens=2, output_tokens=3, total_tokens=5)
    rejection = response_terminal_failure_error(
        "response.incomplete", get_response_obj([], usage=usage)
    )

    # ScriptedModel normally closes its iterator before exposing a read failure to the runner.
    class Stream:
        def __aiter__(self) -> Stream:
            return self

        async def __anext__(self) -> Any:
            reading.set()
            if timing == "late-rejection":
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    pass
            events.append("rejected")
            raise rejection

        async def aclose(self) -> None:
            closing.set()
            await release.wait()
            events.append("closed")

    class Adapter(ScriptedModel):
        def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            if not events:
                return Stream()
            events.append("replacement")
            return super().stream_response(*args, **kwargs)

    model = Adapter([[get_text_message("Updated")]])
    settings = ModelSettings(timeout=None if timing == "during-close" else 0.1)
    result = Runner.run_streamed(
        Agent(name="Worker", model=model, model_settings=settings),
        "Start",
        run_config=RunConfig(input_queue=updates),
    )

    async def drain() -> None:
        async for _ in result.stream_events():
            pass

    try:
        ready = reading if timing == "late-rejection" else closing
        await asyncio.wait_for(ready.wait(), timeout=2)
        updates.steer("Change direction")
        if timing == "during-close":
            # Let the waiting runner observe steering before the iterator completes cleanup.
            asyncio.get_running_loop().call_soon(release.set)
            with pytest.raises(ModelBehaviorError) as caught:
                await asyncio.wait_for(drain(), timeout=2)
            assert caught.value is rejection and events == ["rejected", "closed"]
        elif timing == "close-timeout":
            with pytest.raises(ModelTimeoutError):
                await asyncio.wait_for(drain(), timeout=2)
            assert events == ["rejected"]
        else:
            await asyncio.wait_for(drain(), timeout=2)
            assert result.final_output == "Updated" and events == ["rejected", "replacement"]
            assert not updates.pending_input
        assert result.context_wrapper.usage.total_tokens == 5
        assert result.context_wrapper.usage.requests == (2 if timing == "late-rejection" else 1)
        if timing != "late-rejection":
            assert result.failure_stage == "model" and result.final_output is None
            assert updates.pending_input == ["Change direction"]
    finally:
        release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("blocked", [False, True], ids=["terminal-error", "cleanup-timeout"])
async def test_steer_drains_provider_until_the_attempt_deadline(
    stream: bool, blocked: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.models._response_terminal import response_terminal_failure_error

    loop = asyncio.get_running_loop()
    real_time = loop.time
    timeout = 0.1
    now = 0.0
    interrupted_at: float | None = None
    updates = RunInputQueue()
    release = asyncio.Event()
    events: list[str] = []

    async def wait_for_cancel(call: ModelCall) -> ModelStep:
        nonlocal now, interrupted_at
        # Steering halfway through the attempt leaves only half the timeout for cleanup.
        now = timeout / 2
        updates.steer("Change direction")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            events.append("cleaning")
            try:
                await release.wait()
                # The adapter can report usage through an error rather than an event.
                usage = Usage(requests=1, input_tokens=2, output_tokens=3, total_tokens=5)
                raise response_terminal_failure_error(
                    "response.incomplete", get_response_obj([], usage=usage)
                )
            except asyncio.CancelledError:
                interrupted_at = loop.time()
                raise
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
    agent = Agent(name="Worker", model=model, model_settings=ModelSettings(timeout=timeout))

    async def wait_for_event(event: str) -> None:
        # The loop clock is frozen, so use the real clock only as a deadlock guard.
        limit = real_time() + 2
        while event not in events and not task.done() and real_time() < limit:
            await asyncio.sleep(0)
        assert event in events

    task = asyncio.create_task(_run(agent, updates, stream))
    try:
        with monkeypatch.context() as clock:
            clock.setattr(loop, "time", lambda: now)
            await wait_for_event("cleaning")
            # Leave room for coarse timer resolution while checking for premature cancellation.
            now = timeout * 0.75
            await asyncio.wait({task}, timeout=0)
            await asyncio.sleep(0)
            assert events == ["cleaning"]
            if blocked:
                now = timeout
            else:
                release.set()
            await wait_for_event("closed")
        result = await asyncio.wait_for(task, timeout=2)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert interrupted_at == (timeout if blocked else None)
    assert events == ["cleaning", "closed", "replacement"]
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


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_take_pending_input_replaces_rejected_live_input(stream: bool) -> None:
    updates = RunInputQueue()

    @input_guardrail(run_in_parallel=False)
    async def guard(
        context: RunContextWrapper[Any], agent: Agent[Any], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        blocked = "Blocked" in str(data)
        if blocked:
            with pytest.raises(UserError, match="active run"):
                updates.take_pending_input()
            updates.add_input("Later")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=blocked)

    model = ScriptedModel([ModelStep(checkpoint_reason="pause"), [get_text_message("Done")]])
    agent = Agent(name="Worker", model=model, input_guardrails=[guard])
    state = (await Runner.run(agent, "Start")).to_state()
    updates.add_input("Blocked")
    with pytest.raises(InputGuardrailTripwireTriggered):
        await _run(agent, updates, stream, state)

    state.clear_pending_input()
    messages = updates.take_pending_input()
    assert messages == ["Blocked", "Later"]
    assert not updates.pending_input

    # Keep the later message in the state and reuse the same queue for the replacement.
    state.add_input(messages[1])
    updates.add_input("Replacement")
    finished = await _run(agent, updates, stream, state)
    assert finished.final_output == "Done" and not updates.pending_input
    assert len(model.calls) == 2
    assert model.calls[-1].input == [
        {"role": "user", "content": text} for text in ("Start", "Later", "Replacement")
    ]


def test_queue_exports_preserve_released_imports() -> None:
    from importlib import import_module

    from agents.run_input_queue import InMemoryRunInputQueue, RemoteRunInputQueue, RunInputQueue

    agents = import_module("agents")
    for name in ("InMemoryRunInputQueue", "RedisRunInputQueue", "SQLiteRunInputQueue"):
        assert name not in agents.__all__ and not hasattr(agents, name)

    for module in (agents, import_module("agents.run"), import_module("agents.run_config")):
        assert {"RunInputQueue", "RemoteRunInputQueue"} <= set(module.__all__)
        assert module.RunInputQueue is RunInputQueue is InMemoryRunInputQueue
        assert module.RemoteRunInputQueue is RemoteRunInputQueue

    queue = InMemoryRunInputQueue()
    assert RunConfig(input_queue=queue).input_queue is queue
    queue.add_input("Hello")
    assert queue.take_pending_input() == ["Hello"]
