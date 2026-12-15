"""Exercise the public run, pause and resume boundaries without calling the live API."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Literal, cast

import httpx2
import pytest
from openai import AsyncOpenAI
from openai.types.shared import Reasoning

from agents import (
    Agent,
    AgentHookContext,
    AgentHooks,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    MaxTurnsExceeded,
    ModelBehaviorError,
    ModelProvider,
    ModelResponse,
    ModelSettings,
    OpenAIConversationsSession,
    OpenAIResponsesModel,
    OpenAIResponsesWSModel,
    RawResponsesStreamEvent,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    RunResult,
    RunResultStreaming,
    RunState,
    TResponseInputItem,
    UserError,
    function_tool,
    handoff,
    input_guardrail,
    tool_namespace,
)
from agents.models.interface import ModelTracing
from agents.sandbox import SandboxAgent
from agents.sandbox.memory.rollouts import terminal_metadata_for_result
from agents.testing import ModelStep, ScriptedModel, scripted_sandbox_session
from tests.model_test_helpers import get_response_obj
from tests.models.test_openai_responses import DummyWSConnection
from tests.test_responses import get_function_tool_call, get_handoff_tool_call, get_text_message
from tests.utils.simple_session import SimpleListSession

_EXPIRY = "reasoning_deadline_exceeded"
_NATIVE = {"experimental": {"persistent": {"deadline": "24h"}}}


def _update() -> TResponseInputItem:
    return cast(TResponseInputItem, {"type": "configuration_update", "reasoning": _NATIVE})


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
async def test_checkpoint_is_a_normal_result_and_resumes_once(stream: bool) -> None:
    model = ScriptedModel(
        [
            ModelStep(output=[get_text_message("Still checking")], checkpoint_reason="yield"),
            [get_text_message("Done")],
        ]
    )
    agent = Agent(name="Worker", model=model)
    paused = await _run(agent, "Check", stream)

    assert paused.checkpoint_reason == "yield"
    assert paused.final_output is None
    assert not paused.interruptions
    assert terminal_metadata_for_result(paused).terminal_state == "interrupted"
    saved = paused.to_state().to_string()
    state = await RunState.from_string(agent, saved)
    state.add_input("Continue")
    done = await _run(agent, state, not stream)
    assert done.final_output == "Done"
    assert done.checkpoint_reason is None
    assert len(model.calls) == 2


class _FailAfterAcceptance(RunHooks[Any]):
    async def on_llm_end(
        self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
    ) -> None:
        raise RuntimeError("after response")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("decision", ["continue", "pause", "renew"])
async def test_recover_accepted_provider_decision(stream: bool, decision: str) -> None:
    model = ScriptedModel(
        [
            ModelStep(response_id="resp_start", checkpoint_reason="pause"),
            ModelStep(
                response_id="resp_work",
                output=[get_text_message("Working")],
                end_turn=False if decision == "continue" else None,
                checkpoint_reason=None if decision == "continue" else _EXPIRY,
            ),
            ModelStep(response_id="resp_end", output=[get_text_message("Done")]),
        ]
    )
    agent = Agent(
        name="Worker",
        model=model,
        model_settings=ModelSettings(persistent_reasoning=decision == "renew"),
    )
    state = (await Runner.run(agent, "Start", auto_previous_response_id=True)).to_state()
    state.add_input("Continue")
    with pytest.raises(RuntimeError, match="after response"):
        await _run(agent, state, stream, hooks=_FailAfterAcceptance())
    saved = state.to_json()
    assert saved["$schemaVersion"] == "1.27"
    restored = await RunState.from_json(agent, saved)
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
    assert sum(item.get("type") == "configuration_update" for item in follow_up) == (
        1 if decision == "renew" else 0
    )
    assert sum(item.type == "message_output_item" for item in result.new_items) == 2
    replay = result.to_state().to_json()["generated_items"]
    assert sum(item["type"] == "message_output_item" for item in replay) == 2
    saved["$schemaVersion"] = "1.26"
    saved.pop("mcp_approval_agents")
    with pytest.raises(UserError, match="provider items require"):
        await RunState.from_json(agent, saved)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("committed", [False, True])
async def test_restore_accepted_run_tool_publishes_one_call_and_output(
    stream: bool, committed: bool
) -> None:
    class FailAfterTool(RunHooks[Any]):
        async def on_tool_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Any, result: object
        ) -> None:
            raise RuntimeError("after response")

    model = ScriptedModel(
        [
            ModelStep(response_id="resp_start", checkpoint_reason="pause"),
            ModelStep(
                response_id="resp_wait",
                output=[get_function_tool_call("sleep", '{"duration_ms":10000}', "wait")],
            ),
            [get_text_message("Done")],
        ]
    )
    agent = Agent(name="Worker", model=model)
    config = RunConfig(model_settings=ModelSettings(persistent_reasoning=True))
    state = (
        await Runner.run(agent, "Start", auto_previous_response_id=True, run_config=config)
    ).to_state()
    state.add_input("Continue")
    if committed:
        config.wake_event = asyncio.Event()
        config.wake_event.set()
    hooks = FailAfterTool() if committed else _FailAfterAcceptance()
    with pytest.raises(
        UserError if committed else RuntimeError, match="after response|hook failed"
    ):
        await _run(agent, state, stream, hooks=hooks, run_config=config)
    restored = await RunState.from_string(agent, state.to_string())
    wake = asyncio.Event()
    if not committed:
        # An unfinished wait must use the new event. A completed one must not wait again.
        wake.set()
    config.wake_event = wake
    done = await asyncio.wait_for(_run(agent, restored, not stream, run_config=config), 3)
    assert done.final_output == "Done" and len(model.calls) == 3
    assert model.calls[-1].previous_response_id == "resp_wait"
    (output,) = cast(list[dict[str, Any]], model.calls[-1].input)
    assert output["call_id"] == "wait" and "interrupted" in output["output"]
    for history in (done.to_input_list(), done.to_input_list(mode="normalized")):
        assert [item.get("type") for item in history if item.get("call_id") == "wait"] == [
            "function_call",
            "function_call_output",
        ]
    assert not agent.tools


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_tool", [False, True])
async def test_restore_cannot_drop_or_reassign_a_pending_run_tool(replace_tool: bool) -> None:
    model = ScriptedModel(
        [
            ModelStep(response_id="resp_start", checkpoint_reason="pause"),
            ModelStep(
                response_id="resp_wait",
                output=[get_function_tool_call("sleep", '{"duration_ms":1}', "wait")],
            ),
            [get_text_message("Unexpected")],
        ]
    )
    agent = Agent(name="Worker", model=model)
    config = RunConfig(model_settings=ModelSettings(persistent_reasoning=True))
    state = (
        await Runner.run(agent, "Start", auto_previous_response_id=True, run_config=config)
    ).to_state()
    state.add_input("Continue")
    with pytest.raises(RuntimeError, match="after response"):
        await Runner.run(agent, state, hooks=_FailAfterAcceptance(), run_config=config)
    executions: list[int] = []

    @function_tool
    def sleep(duration_ms: int) -> str:
        executions.append(duration_ms)
        return "Application tool"

    if replace_tool:
        agent.tools = [sleep]
    restored = await RunState.from_string(agent, state.to_string())
    with pytest.raises((UserError, ModelBehaviorError), match="run-local|not found"):
        await Runner.run(agent, restored)
    assert not executions and len(model.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("scenario", ["removed", "disabled", "provider"])
async def test_approval_cannot_switch_to_a_run_tool(stream: bool, scenario: str) -> None:
    resuming = False
    actions: list[int] = []

    @function_tool(
        needs_approval=True, is_enabled=lambda *_: not resuming or scenario != "disabled"
    )
    def sleep(duration_ms: int) -> str:
        actions.append(duration_ms)
        return "Application"

    class Adapter(ScriptedModel):
        def get_default_model_settings(self) -> ModelSettings:
            return ModelSettings(persistent_reasoning=resuming and scenario == "provider")

    model = Adapter(
        [
            [get_function_tool_call("sleep", '{"duration_ms":1}', "approved")],
            [get_text_message("Unexpected")],
        ]
    )

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> ScriptedModel:
            return model

    agent = Agent(name="Worker", model="provider/worker", tools=[sleep])
    config = RunConfig(model_provider=Provider())
    paused = await _run(agent, "Start", stream, run_config=config)
    state = await RunState.from_string(agent, paused.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    resuming = True
    if scenario == "removed":
        agent.tools = []
    if scenario != "provider":
        config.model_settings = ModelSettings(persistent_reasoning=True)
    with pytest.raises(UserError, match="reserves|run-local"):
        await _run(agent, state, stream, run_config=config)
    assert not actions and len(model.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["sleep", "clock", "clock.curr_time"])
async def test_persistent_tools_cannot_be_shadowed_by_an_enabled_handoff(name: str) -> None:
    model = ScriptedModel([[get_text_message("Done")], [get_text_message("Done")]])
    transfer = handoff(Agent(name="Next", model=model), tool_name_override=name)
    agent = Agent(name="Worker", model=model, handoffs=[transfer])
    config = RunConfig(model_settings=ModelSettings(persistent_reasoning=True))
    with pytest.raises(UserError, match="reserves"):
        await Runner.run(agent, "Start", run_config=config)
    assert not model.calls
    assert (await Runner.run(agent, "Ordinary")).final_output == "Done"
    transfer.is_enabled = False
    assert (await Runner.run(agent, "Disabled", run_config=config)).final_output == "Done"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_llm_end_opt_out_blocks_automatic_renewal(stream: bool) -> None:
    class Disable(AgentHooks[Any]):
        async def on_llm_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
        ) -> None:
            agent.model_settings = ModelSettings(persistent_reasoning=False)

    model = ScriptedModel([ModelStep(checkpoint_reason=_EXPIRY), [get_text_message("Done")]])
    agent = Agent(
        name="Worker",
        model=model,
        model_settings=ModelSettings(persistent_reasoning=True),
        hooks=Disable(),
    )
    paused = await _run(agent, "Start", stream)
    assert paused.final_output is None and paused.checkpoint_reason == _EXPIRY
    assert len(model.calls) == 1 and not paused.to_state().pending_input


@pytest.mark.asyncio
async def test_failed_stream_checkpoint_write_is_a_failure_not_a_pause() -> None:
    class RejectCheckpoint(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if any(item.get("role") == "assistant" for item in items):
                raise RuntimeError("save failed")
            await super().add_items(items)

    model = ScriptedModel(
        [ModelStep(output=[get_text_message("Working")], checkpoint_reason="pause")]
    )
    result = Runner.run_streamed(
        Agent(name="Worker", model=model), "Check", session=RejectCheckpoint()
    )
    with pytest.raises(RuntimeError, match="save failed"):
        async for _event in result.stream_events():
            pass
    terminal = terminal_metadata_for_result(result)
    assert terminal.terminal_state == "failed"
    assert terminal.exception_type == "RuntimeError"
    assert result.checkpoint_reason is None
    assert len(model.calls) == 1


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
        [ModelStep(output=[get_text_message("Working")], checkpoint_reason="pause")]
    )
    result = Runner.run_streamed(
        Agent(name="Worker", model=model), "Check", session=BlockCheckpoint()
    )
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
@pytest.mark.parametrize("pending", [False, True])
async def test_timing_input_requires_a_capable_reader(pending: bool) -> None:
    model = ScriptedModel([ModelStep(checkpoint_reason="pause"), [get_text_message("Done")]])
    agent = Agent(name="Worker", model=model)
    item = _expired()["output"][1]
    paused = await Runner.run(agent, "Check" if pending else [item])
    state = paused.to_state()
    if pending:
        state.add_input([_update()])
    saved = state.to_string()
    decoded = json.loads(saved)
    assert decoded["$schemaVersion"] == "1.27"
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
async def test_renewal_after_an_empty_expiry_requires_a_capable_reader(stream: bool) -> None:
    model = ScriptedModel([ModelStep(checkpoint_reason=_EXPIRY), [get_text_message("Done")]])
    agent = Agent(
        name="Worker", model=model, model_settings=ModelSettings(persistent_reasoning=True)
    )
    done = await _run(agent, "Check", stream)
    assert done.final_output == "Done"
    assert model.calls[-1].input[-1] == {"type": "configuration_update", "reasoning": _NATIVE}
    saved = done.to_state().to_string()
    await RunState.from_string(agent, saved)
    decoded = json.loads(saved)
    assert decoded["$schemaVersion"] == "1.27"
    decoded["$schemaVersion"] = "1.26"
    decoded.pop("mcp_approval_agents")
    with pytest.raises(UserError, match="provider items require"):
        await RunState.from_string(agent, json.dumps(decoded))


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
@pytest.mark.parametrize("on_agent", [False, True])
async def test_automatic_reasoning_uses_effective_settings(stream: bool, on_agent: bool) -> None:
    model = ScriptedModel([ModelStep(checkpoint_reason=_EXPIRY), [get_text_message("Done")]])
    settings = ModelSettings(persistent_reasoning=on_agent)
    agent = Agent(name="Worker", model=model, model_settings=settings)
    override = {"temperature": 0.2} if on_agent else {"persistent_reasoning": True}
    result = await _run(agent, "Check", stream, run_config={"model_settings": override})
    assert result.final_output == "Done" and result.last_agent is agent
    assert len(model.calls) == 2
    assert model.calls[-1].input[-1] == {"type": "configuration_update", "reasoning": _NATIVE}
    assert all([tool.name for tool in call.tools] == ["sleep"] for call in model.calls)
    assert agent.tools == [] and settings.persistent_reasoning is on_agent
    assert agent.model_settings is settings and settings.reasoning is None


class _PersistentDefaults(ScriptedModel):
    def get_default_model_settings(self) -> ModelSettings:
        return ModelSettings(persistent_reasoning=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("change", ["model", "provider", "next_adapter", "manual"])
async def test_checkpoint_checks_implicit_defaults_before_renewal(
    stream: bool, change: str
) -> None:
    class Disabled(ScriptedModel):
        def get_default_model_settings(self) -> ModelSettings:
            return ModelSettings(persistent_reasoning=False)

    class Manual(ScriptedModel):
        def get_default_model_settings(self) -> ModelSettings:
            return ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))

    manual = change == "manual"
    first = (Manual if manual else _PersistentDefaults)([ModelStep(checkpoint_reason=_EXPIRY)])
    second = (_PersistentDefaults if manual else Disabled)([[get_text_message("Unexpected")]])
    lookups: list[tuple[ModelProvider, str | None]] = []

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> ScriptedModel:
            lookups.append((self, model_name))
            return first if len(lookups) == 1 else second

    initial = Provider()
    config = RunConfig(model_provider=initial)

    class Switch(RunHooks[Any]):
        async def on_llm_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
        ) -> None:
            if change == "model":
                agent.model = "provider/other"
            if change == "provider":
                config.model_provider = Provider()

    agent = Agent(name="Worker", model="provider/worker")
    paused = await _run(agent, "Start", stream, run_config=config, hooks=Switch())
    assert paused.checkpoint_reason == _EXPIRY and not paused.to_state().pending_input
    assert not second.calls
    if manual:
        assert lookups == [(initial, "provider/worker")]
    else:
        assert lookups == [(initial, "provider/worker"), (config.model_provider, agent.model)]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", ["unrelated", "disabled", "manual"])
async def test_recovered_checkpoint_can_pause_without_another_model(
    stream: bool, case: str
) -> None:
    reason = "yield" if case == "unrelated" else _EXPIRY
    model = _PersistentDefaults(
        [
            ModelStep(checkpoint_reason="pause", response_id="resp_start"),
            ModelStep(checkpoint_reason=reason, response_id="resp_pause"),
        ]
    )

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> ScriptedModel:
            if len(model.calls) == 2:
                raise AssertionError("Recovery needs no further model")
            return model

    agent = Agent(name="Worker", model="provider/worker")
    config = RunConfig(model_provider=Provider())
    state = (
        await Runner.run(agent, "Start", run_config=config, auto_previous_response_id=True)
    ).to_state()
    state.add_input("Continue")
    with pytest.raises(RuntimeError, match="after response"):
        await _run(agent, state, stream, run_config=config, hooks=_FailAfterAcceptance())
    if case == "disabled":
        config.model_settings = ModelSettings(persistent_reasoning=False)
    if case == "manual":
        config.model_settings = ModelSettings(reasoning=Reasoning.model_validate(_NATIVE))
    restored = await RunState.from_string(agent, state.to_string())
    result = await _run(agent, restored, not stream, run_config=config)
    assert result.checkpoint_reason == reason and result.final_output is None
    assert not result.to_state().pending_input and len(model.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case", ["sleep", "checkpoint", "model", "provider", "disable", "direct", "opt_out"]
)
async def test_recovered_adapter_is_used_for_the_next_request(stream: bool, case: str) -> None:
    pauses = case in ("disable", "direct", "opt_out")
    accepted = (
        ModelStep(response_id="resp_work", checkpoint_reason=_EXPIRY)
        if case == "checkpoint" or pauses
        else ModelStep(
            response_id="resp_work",
            output=[get_function_tool_call("sleep", '{"duration_ms":1}', "wait")],
        )
    )
    first = ScriptedModel([ModelStep(response_id="resp_start", checkpoint_reason="pause")])
    work = _PersistentDefaults([accepted])
    prepared = _PersistentDefaults([[get_text_message("Prepared")]])
    replacement = _PersistentDefaults([[get_text_message("Replacement")]])
    adapters = iter((first, work, prepared))

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> ScriptedModel:
            if self is not original or model_name == "provider/new":
                assert case != "opt_out"
                return replacement
            return next(adapters)

    starts: list[str] = []

    class OnResume(RunHooks[Any]):
        async def on_agent_start(self, context: AgentHookContext[Any], agent: Agent[Any]) -> None:
            starts.append(agent.name)
            if case == "model":
                agent.model = "provider/new"
            if case == "provider":
                config.model_provider = Provider()
            if case == "disable":
                agent.model_settings = ModelSettings(persistent_reasoning=False)
            if case == "direct":
                agent.model = ScriptedModel([])
            if case == "opt_out":
                config.model_provider = Provider()
                config.model_settings = ModelSettings(persistent_reasoning=False)

    original = Provider()
    agent: Agent[Any] = (
        SandboxAgent(name="Worker", model="provider/worker", capabilities=[])
        if case == "model"
        else Agent(name="Worker", model="provider/worker")
    )
    config = RunConfig(
        model_provider=original,
        sandbox={"session": scripted_sandbox_session()} if case == "model" else None,
    )
    state = (
        await Runner.run(agent, "Start", run_config=config, auto_previous_response_id=True)
    ).to_state()
    state.add_input("Continue")
    with pytest.raises(RuntimeError, match="after response"):
        await _run(agent, state, stream, run_config=config, hooks=_FailAfterAcceptance())
    restored = await RunState.from_string(agent, state.to_string())
    result = await _run(agent, restored, not stream, run_config=config, hooks=OnResume())
    assert starts == ["Worker"]
    if pauses:
        assert result.checkpoint_reason == _EXPIRY and result.final_output is None
        assert not prepared.calls and not result.to_state().pending_input
        return
    changed = case in ("model", "provider")
    assert result.final_output == ("Replacement" if changed else "Prepared")
    assert [len(adapter.calls) for adapter in (first, work, prepared, replacement)] == [
        1,
        1,
        int(not changed),
        int(changed),
    ]
    (call,) = (replacement if changed else prepared).calls
    assert call.previous_response_id == "resp_work"
    (item,) = cast(list[dict[str, Any]], call.input)
    assert item["type"] == (
        "configuration_update" if case == "checkpoint" else "function_call_output"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("source", ["agent", "provider", "sandbox"])
async def test_bundled_tools_and_renewal_do_not_resolve_a_second_model(
    stream: bool, source: str
) -> None:
    adapter = ScriptedModel if source == "agent" else _PersistentDefaults
    models = [
        adapter([ModelStep(checkpoint_reason=_EXPIRY)]),
        adapter([[get_text_message("Done")]]),
    ]

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> ScriptedModel:
            # Each lookup selects the next adapter. Resolving early would skip the first response.
            return next(adapters)

    adapters = iter(models)
    agent: Agent[Any]
    if source == "agent":
        agent = Agent(
            name="Worker", model="offline", model_settings=ModelSettings(persistent_reasoning=True)
        )
    elif source == "sandbox":
        agent = SandboxAgent(name="Worker", model="provider/worker", capabilities=[])
    else:
        agent = Agent(name="Worker", model="provider/worker")
    config = RunConfig(
        model_provider=Provider(),
        sandbox={"session": scripted_sandbox_session()} if source == "sandbox" else None,
    )
    result = await _run(agent, "Check", stream, run_config=config)
    assert result.final_output == "Done"
    assert result.max_turns is None
    assert [len(model.calls) for model in models] == [1, 1]
    assert [tool.name for tool in models[0].calls[0].tools] == ["sleep"]
    assert models[1].calls[0].input[-1] == {"type": "configuration_update", "reasoning": _NATIVE}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_adapter_defaults_respect_explicit_and_restored_limits(stream: bool) -> None:
    model = _PersistentDefaults([ModelStep(checkpoint_reason="pause"), [get_text_message("Done")]])

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> ScriptedModel:
            return model

    agent = Agent(name="Worker")
    config = RunConfig(model_provider=Provider())
    paused = await _run(agent, "Check", stream, run_config=config, max_turns=10)
    assert paused.max_turns == 10
    assert [tool.name for tool in model.calls[0].tools] == ["sleep"]
    state = await RunState.from_string(agent, paused.to_state().to_string())
    state.add_input("Continue")
    done = await _run(
        agent,
        state,
        not stream,
        run_config=RunConfig(
            model_provider=Provider(), model_settings={"persistent_reasoning": False}
        ),
    )
    assert done.final_output == "Done" and done.max_turns == 10
    assert not model.calls[1].tools
    assert model.calls[1].model_settings.persistent_reasoning is False


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_blocking_guardrail_does_not_consume_a_named_adapter(stream: bool) -> None:
    @input_guardrail(run_in_parallel=False)
    def block(
        context: RunContextWrapper[Any], agent: Agent[Any], input: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info="blocked", tripwire_triggered=True)

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> ScriptedModel:
            raise AssertionError("A blocked input must not consume the next adapter.")

    agent = Agent(name="Worker", model="provider/worker", input_guardrails=[block])
    with pytest.raises(InputGuardrailTripwireTriggered):
        await _run(agent, "Check", stream, run_config=RunConfig(model_provider=Provider()))


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
async def test_start_hook_can_change_a_named_model_and_its_settings(
    stream: bool, replay: bool, explicit: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agents.models._persistent_reasoning.time", lambda: 1797206400 + 13 * 3600)
    lookups: list[str | None] = []
    starts: list[str] = []
    model = _PersistentDefaults([[get_text_message("Done")]])

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> ScriptedModel:
            lookups.append(model_name)
            return model

    class Hooks(AgentHooks[Any]):
        async def on_start(self, context: AgentHookContext[Any], agent: Agent[Any]) -> None:
            starts.append(agent.name)
            agent.model = "provider/selected"
            agent.model_settings = ModelSettings(temperature=0.27, persistent_reasoning=False)

    agent = Agent(name="Worker", model="provider/initial", hooks=Hooks())
    if explicit:
        agent.model_settings = ModelSettings(persistent_reasoning=True)
    task: str | list[TResponseInputItem] = (
        [{"role": "user", "content": "Check"}, _expired()["output"][0]] if replay else "Check"
    )
    result = await _run(agent, task, stream, run_config=RunConfig(model_provider=Provider()))
    assert result.max_turns == (None if explicit else 10) and result.final_output == "Done"
    assert starts == ["Worker"]
    assert lookups == ["provider/selected"]
    assert model.calls[0].model_settings.temperature == 0.27
    assert not model.calls[0].tools
    assert not any(item.get("type") == "configuration_update" for item in model.calls[0].input)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_replay_checks_pending_input_before_start_hook_and_provider(stream: bool) -> None:
    events: list[str] = []
    model = _PersistentDefaults([ModelStep(checkpoint_reason="pause"), [get_text_message("Done")]])

    class Provider(ModelProvider):
        def get_model(self, model_name: str | None) -> ScriptedModel:
            events.append("provider")
            return model

    class Hooks(AgentHooks[Any]):
        async def on_start(self, context: AgentHookContext[Any], agent: Agent[Any]) -> None:
            events.append("start")

    @input_guardrail
    def block(
        context: RunContextWrapper[Any], agent: Agent[Any], input: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        events.append("guard")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    agent = Agent(name="Worker", model="provider/worker", hooks=Hooks())
    config = RunConfig(model_provider=Provider())
    task: list[TResponseInputItem] = [{"role": "user", "content": "Check"}, _expired()["output"][0]]
    paused = await _run(agent, task, stream, run_config=config)
    state = await RunState.from_string(agent, paused.to_state().to_string())
    assert events == ["start", "provider"]
    events.clear()
    state.add_input("Blocked")
    pending = state.pending_input
    config.input_guardrails = [block]
    with pytest.raises(InputGuardrailTripwireTriggered):
        await _run(agent, state, not stream, run_config=config)
    assert events == ["guard"] and state.pending_input == pending
    state.clear_pending_input()
    state.add_input("Continue")
    config.input_guardrails = []
    result = await _run(agent, state, stream, run_config=config)
    assert result.final_output == "Done" and result.max_turns is None
    assert events == ["guard", "start", "provider"]


def test_reasoning_overrides_replace_the_inherited_mode_but_summary_keeps_it() -> None:
    settings = ModelSettings(persistent_reasoning=True)
    fixed = settings.resolve(ModelSettings(reasoning=Reasoning(effort="high")))
    manual = settings.resolve(ModelSettings(reasoning=Reasoning.model_validate(_NATIVE)))
    summary = settings.resolve(ModelSettings(reasoning=Reasoning(summary="detailed")))
    assert fixed.persistent_reasoning is False and fixed.reasoning == Reasoning(effort="high")
    assert manual.persistent_reasoning is False and manual.reasoning == Reasoning.model_validate(
        _NATIVE
    )
    assert summary.persistent_reasoning is True
    assert settings.persistent_reasoning is True and settings.reasoning is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_run_can_disable_an_agent_default(stream: bool) -> None:
    model = ScriptedModel([ModelStep(end_turn=False)] * 11 + [[get_text_message("Done")]])
    agent = Agent(name="Worker", model=model, model_settings={"persistent_reasoning": True})
    config = RunConfig(model_settings=ModelSettings(persistent_reasoning=False))
    with pytest.raises(MaxTurnsExceeded):
        await _run(agent, "Check", stream, run_config=config)
    assert len(model.calls) == 10
    assert all(not call.tools for call in model.calls)
    assert agent.model_settings.persistent_reasoning is True


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("automatic", [False, True])
async def test_handoff_uses_the_current_agents_setting(stream: bool, automatic: bool) -> None:
    model = ScriptedModel()
    target = Agent(
        name="Target", model=model, model_settings=ModelSettings(persistent_reasoning=automatic)
    )
    start = Agent(
        name="Start",
        model=model,
        handoffs=[target],
        model_settings=ModelSettings(persistent_reasoning=not automatic),
    )
    model.extend(
        [
            [get_handoff_tool_call(target)],
            ModelStep(checkpoint_reason=_EXPIRY),
            [get_text_message("Done")],
        ]
    )
    result = await _run(start, "Check", stream)
    assert result.last_agent is target
    assert [tool.name for tool in model.calls[0].tools] == ([] if automatic else ["sleep"])
    assert [tool.name for tool in model.calls[1].tools] == (["sleep"] if automatic else [])
    assert result.checkpoint_reason == (None if automatic else _EXPIRY)
    assert result.final_output == ("Done" if automatic else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_run_scope_keeps_automatic_turns_and_tools_across_approval(stream: bool) -> None:
    calls = []

    @function_tool(needs_approval=True)
    async def finish() -> str:
        calls.append("finish")
        return "ok"

    model = ScriptedModel(
        [
            [
                get_function_tool_call("sleep", '{"duration_ms":1}', "wait"),
                get_function_tool_call("finish", "{}", "finish"),
            ],
            *[ModelStep(output=[get_text_message("Working")], end_turn=False) for _ in range(10)],
            [get_text_message("Done")],
        ]
    )
    agent = Agent(name="Worker", model=model, tools=[finish])
    config = RunConfig(model_settings={"persistent_reasoning": True})
    paused = await _run(agent, "Check", stream, run_config=config)
    assert len(paused.interruptions) == 1 and calls == []
    state = await RunState.from_string(agent, paused.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    result = await _run(agent, state, stream, run_config=config)
    assert result.final_output == "Done" and calls == ["finish"]
    assert len(model.calls) == 12
    outputs = [
        i["call_id"] for i in model.calls[1].input if i.get("type") == "function_call_output"
    ]
    assert sorted(outputs) == ["finish", "wait"]
    assert agent.tools == [finish]


@pytest.mark.asyncio
async def test_concurrent_runs_use_independent_wake_events() -> None:
    class WakeEvent(asyncio.Event):
        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()

        async def wait(self) -> Literal[True]:
            self.entered.set()
            return await super().wait()

    agent = Agent(name="Worker", model_settings=ModelSettings(persistent_reasoning=True))
    wake = [WakeEvent(), WakeEvent()]
    tasks = []
    for index, event in enumerate(wake):
        model = ScriptedModel(
            [
                [get_function_tool_call("sleep", '{"duration_ms":43200000}', f"wait-{index}")],
                [get_text_message(str(index))],
            ]
        )
        config = RunConfig(model=model, wake_event=event)
        tasks.append(asyncio.create_task(Runner.run(agent, "Wait", run_config=config)))
    try:
        await asyncio.wait_for(asyncio.gather(*(event.entered.wait() for event in wake)), 3)
        wake[0].set()
        assert (await asyncio.wait_for(tasks[0], 2)).final_output == "0"
        assert not tasks[1].done()
        wake[1].set()
        assert (await asyncio.wait_for(tasks[1], 2)).final_output == "1"
        assert agent.tools == []
    finally:
        for event in wake:
            event.set()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_run_sync_and_agent_tool_resolve_the_default_limit_from_settings() -> None:
    child_model = ScriptedModel([ModelStep(end_turn=False)] * 11 + [[get_text_message("Done")]])
    child = Agent(
        name="Child", model=child_model, model_settings=ModelSettings(persistent_reasoning=True)
    )
    parent_model = ScriptedModel([[get_function_tool_call("child", '{"input":"Check"}')]])
    parent = Agent(
        name="Parent",
        model=parent_model,
        tools=[child.as_tool("child", "Check")],
        tool_use_behavior="stop_on_first_tool",
    )
    result = Runner.run_sync(parent, "Check")
    assert result.final_output == "Done" and len(child_model.calls) == 12
    assert all([tool.name for tool in call.tools] == ["sleep"] for call in child_model.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_long_runs_keep_explicit_limits_and_stop_on_a_completed_answer(stream: bool) -> None:
    def build() -> Agent[Any]:
        steps = [ModelStep(output=[get_text_message("Checking")], end_turn=False)] * 11
        model = ScriptedModel([*steps, [get_text_message("Done")]])
        return Agent(name="Worker", model=model)

    original = build()
    persistent = original.clone(model_settings=ModelSettings(persistent_reasoning=True))
    assert original.tools == [] and original.model_settings.persistent_reasoning is None
    assert (await _run(persistent, "Check", stream)).final_output == "Done"
    with pytest.raises(MaxTurnsExceeded):
        await _run(
            build().clone(model_settings={"persistent_reasoning": True}),
            "Check",
            stream,
            max_turns=10,
        )
    with pytest.raises(MaxTurnsExceeded):
        await _run(build(), "Check", stream)


def test_sync_runner_uses_the_agent_turn_default() -> None:
    agent = Agent(
        name="Worker",
        model=ScriptedModel(
            [ModelStep(end_turn=False)] * 11 + [ModelStep(output=[get_text_message("Done")])]
        ),
    )
    assert (
        Runner.run_sync(
            agent, "Check", run_config={"model_settings": {"persistent_reasoning": True}}
        ).final_output
        == "Done"
    )


@pytest.mark.asyncio
async def test_dynamic_instructions_receive_the_public_agent() -> None:
    seen: list[Agent[None]] = []

    async def prompt(context: RunContextWrapper[None], current: Agent[None]) -> str:
        seen.append(current)
        return f"{current.name} has {len(current.tools)} tools."

    source = Agent[None](name="Original", instructions=prompt)
    model = ScriptedModel([[get_text_message("Done")]])
    worker = source.clone(
        name="Current", model=model, model_settings=ModelSettings(persistent_reasoning=True)
    )
    source.instructions = "Replaced"
    result = await Runner.run(worker, "Check")
    assert result.last_agent is worker
    text = model.calls[0].system_instructions
    assert seen == [worker] and seen[0] is worker
    assert text == f"Current has {len(worker.tools)} tools."


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("inherited", [False, True])
async def test_renew_on_the_first_request_at_each_halfway_point(
    stream: bool, inherited: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1797206400  # 2026-12-14 00:00 UTC.
    monkeypatch.setattr("agents.models._persistent_reasoning.time", lambda: now)
    elapsed = iter([43_199, 1, 43_199, 1])

    @function_tool
    async def check() -> str:
        nonlocal now
        now += next(elapsed)
        return "pending"

    first = {
        "type": "reasoning_deadline",
        "id": "rd_0",
        "reason": "activated",
        "deadline": "2026-12-15T00:00:00Z",
    }
    renewed = {**first, "id": "rd_1", "reason": "updated", "deadline": "2026-12-15T12:00:00Z"}
    # Compaction can repeat the same cutoff with reason "activated".
    repeated = {**renewed, "id": "rd_2", "reason": "activated"}
    deadlines = {0: first, 2: renewed, 3: repeated}
    requests: list[dict[str, Any]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        index = len(requests)
        requests.append(json.loads(request.content))
        output = (
            get_function_tool_call("check", "{}", f"call_{index}")
            if index < 4
            else get_text_message("Done")
        )
        response = get_response_obj([output], f"resp_{index}").model_dump()
        response["status"] = "completed"
        if index in deadlines:
            response["output"].insert(0, deadlines[index])
        return _reply(request, response)

    async with AsyncOpenAI(
        api_key="offline", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    ) as client:

        class Adapter(OpenAIResponsesModel):
            def get_default_model_settings(self) -> ModelSettings:
                return ModelSettings(persistent_reasoning=True, store=False)

        class Provider(ModelProvider):
            def get_model(self, model_name: str | None) -> OpenAIResponsesModel:
                return Adapter("offline", client)

        agent = (
            Agent(name="Worker", model="provider/worker", tools=[check])
            if inherited
            else Agent(
                name="Worker",
                model=OpenAIResponsesModel("offline", client),
                tools=[check],
                model_settings=ModelSettings(persistent_reasoning=True, store=False),
            )
        )
        session = SimpleListSession()
        result = await _run(
            agent,
            "Monitor",
            stream,
            session=session,
            run_config=RunConfig(model_provider=Provider()),
        )
    assert result.final_output == "Done" and result.max_turns is None
    assert all(any(tool.get("name") == "sleep" for tool in body["tools"]) for body in requests)
    update = _update()
    assert [request["input"].count(update) for request in requests] == [0, 0, 1, 1, 2]
    assert (await session.get_items()).count(update) == 2


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("advanced", [False, True])
async def test_compaction_requires_a_later_cutoff_to_renew_again(
    stream: bool, stored: bool, advanced: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agents.models._persistent_reasoning.time", lambda: 1797206400)
    requests: list[dict[str, Any]] = []

    @function_tool
    async def work() -> str:
        return "pending"

    async def handler(request: httpx2.Request) -> httpx2.Response:
        index = len(requests)
        requests.append(json.loads(request.content))
        item = (
            get_function_tool_call("work", "{}", f"call_{index}")
            if index < 2
            else get_text_message("Done")
        )
        response = get_response_obj([item], f"resp_{index}").model_dump()
        response["status"] = "completed"
        if index < 2:
            cutoff = "2026-12-14T02:00:00Z" if index and advanced else "2026-12-14T01:00:00Z"
            response["output"].insert(
                0,
                {
                    "type": "reasoning_deadline",
                    "id": f"rd_{index}",
                    "deadline": cutoff,
                    "reason": "activated",
                },
            )
        if index == 1:
            response["output"].insert(
                0, {"type": "compaction", "id": "cmp", "encrypted_content": "opaque"}
            )
        return _reply(request, response)

    async with AsyncOpenAI(
        api_key="offline", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    ) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            tools=[work],
            model_settings=ModelSettings(persistent_reasoning=True, store=stored),
        )
        result = await _run(agent, "Start", stream, previous_response_id="seed" if stored else None)
    assert result.final_output == "Done" and len(requests) == 3
    assert requests[1]["input"][-1]["type"] == "configuration_update"
    assert requests[2]["input"][-1]["type"] == (
        "configuration_update" if advanced else "function_call_output"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["wake", "cancel"])
async def test_sleep_wakes_or_cancels_without_waiting_twelve_hours(
    cancel: bool,
) -> None:
    entered = asyncio.Event()

    class WakeEvent(asyncio.Event):
        async def wait(self) -> Literal[True]:
            entered.set()
            return await super().wait()

    event = WakeEvent()
    model = ScriptedModel(
        [
            [get_function_tool_call("sleep", '{"duration_ms":43200000}', "wait")],
            [get_text_message("Done")],
        ]
    )
    agent = Agent(name="Worker", model=model, model_settings={"persistent_reasoning": True})
    pending = asyncio.create_task(Runner.run(agent, "Wait", run_config=RunConfig(wake_event=event)))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if cancel:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert len(model.calls) == 1
        else:
            event.set()
            done = await asyncio.wait_for(pending, 2)
            assert done.final_output == "Done"
            assert "Sleep interrupted by new input." in str(model.calls[-1].input)
    finally:
        event.set()
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("name", ["sleep", "clock"])
async def test_device_namespace_dispatches_beside_the_bundled_wait(stream: bool, name: str) -> None:
    calls: list[str] = []

    @function_tool(name_override=name)
    def device() -> str:
        calls.append(name)
        return "Device ready"

    model = ScriptedModel(
        [
            [
                get_function_tool_call(name, "{}", "device", namespace="device"),
                get_function_tool_call("sleep", '{"duration_ms":1}', "local"),
            ],
            [get_text_message("Done")],
        ]
    )
    agent = Agent(
        name="Worker",
        model=model,
        model_settings=ModelSettings(persistent_reasoning=True),
        tools=[*tool_namespace(name="device", description="Device controls", tools=[device])],
    )
    result = await _run(agent, "Start", stream)
    assert result.final_output == "Done" and calls == [name]
    outputs = {
        item["call_id"]: item["output"]
        for item in cast(list[dict[str, Any]], model.calls[-1].input)
        if item.get("type") == "function_call_output"
    }
    assert outputs["device"] == "Device ready"
    assert "Sleep completed" in outputs["local"]
    with pytest.raises(UserError, match="reserves"):
        await _run(agent.clone(tools=[device]), "Conflict", stream)


@pytest.mark.asyncio
async def test_conflicts_do_not_mutate_the_original_agent() -> None:
    @function_tool
    def read() -> str:
        return "ok"

    tools = tool_namespace(name="clock", description="Other clock", tools=[read])
    agent = Agent(
        name="Worker",
        tools=[*tools],
        model=ScriptedModel(),
        model_settings={"persistent_reasoning": True},
    )
    with pytest.raises(UserError, match="clock"):
        await Runner.run(agent, "Check")
    assert agent.tools == tools
    with pytest.raises(UserError, match="truncation"):
        await Runner.run(
            agent.clone(
                tools=[], model_settings=ModelSettings(persistent_reasoning=True, truncation="auto")
            ),
            "Check",
        )


def _reply(request: httpx2.Request, payload: dict[str, Any]) -> httpx2.Response:
    if not json.loads(request.content).get("stream"):
        return httpx2.Response(200, json=payload)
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


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True], ids=["replay", "stored"])
async def test_raw_native_settings_pause_for_manual_renewal(stream: bool, stored: bool) -> None:
    # Use an HTTP transport to exercise the actual OpenAI parser and request serializer.
    requests: list[dict[str, Any]] = []
    actions: list[str] = []

    @function_tool
    async def lookup() -> str:
        actions.append("lookup")
        return "pending"

    first = get_response_obj([get_function_tool_call("lookup", "{}", "call_1")], "resp_first")
    replies = [
        dict(first.model_dump(), status="completed"),
        _expired(),
        dict(
            get_response_obj([get_text_message("Done")], "resp_done").model_dump(),
            status="completed",
        ),
    ]

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return _reply(request, replies[len(requests) - 1])

    async with AsyncOpenAI(
        api_key="test-key", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    ) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("test_model", client),
            model_settings=ModelSettings(store=stored, reasoning=Reasoning.model_validate(_NATIVE)),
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
        assert all(body["reasoning"] == _NATIVE for body in requests)
        assert all({"type": "clock"} in body["tools"] for body in requests)
        assert all("reasoning.encrypted_content" in body["include"] for body in requests)

        state = await RunState.from_string(agent, paused.to_state().to_string())
        state.add_input([_update()])
        done = await _run(agent, state, not stream)
        assert done.final_output == "Done" and done.checkpoint_reason is None
        assert done.context_wrapper.usage.requests == 3 and actions == ["lookup"]
        update = _update()
        if stored:
            assert requests[-1]["previous_response_id"] == "resp_pause"
            assert requests[-1]["input"] == [update]
        else:
            assert requests[-1]["input"][-7:] == replies[1]["output"] + [update]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", ["output_limit", "clock_pending", "client_action", "ordinary"])
async def test_unrelated_or_unsafe_incomplete_responses_still_raise(
    case: str, stream: bool
) -> None:
    payload = _expired()
    if case == "output_limit":
        payload["incomplete_details"] = {"reason": "max_output_tokens"}
        payload["_agents_control"] = {"checkpoint_reason": _EXPIRY}
    if case == "clock_pending":
        payload["output"].pop()
    if case == "client_action":
        payload["output"].append(get_function_tool_call("lookup", "{}").model_dump())

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return _reply(request, payload)

    async with AsyncOpenAI(
        api_key="test-key", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    ) as client:
        agent = Agent(name="Worker", model=OpenAIResponsesModel("test_model", client))
        with pytest.raises(ModelBehaviorError):
            await _run(
                agent
                if case == "ordinary"
                else agent.clone(model_settings={"persistent_reasoning": True}),
                "Check",
                stream,
            )


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("event", ["response.incomplete", "response.failed", "response.completed"])
async def test_websocket_checkpoint_requires_the_matching_terminal_event(
    event: str, stream: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = DummyWSConnection(
        [json.dumps({"type": event, "response": _expired(), "sequence_number": 0})]
    )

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
            if event == "response.incomplete":
                result = await _run(agent, "Check", stream)
                assert result.checkpoint_reason == _EXPIRY
            else:
                with pytest.raises(ModelBehaviorError):
                    await _run(agent, "Check", stream)
            assert len(ws.sent_messages) == 1
        finally:
            await model.close()


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("on_agent", [False, True])
async def test_native_clock_sleep_and_explicit_continuation(stream: bool, on_agent: bool) -> None:
    requests: list[dict[str, Any]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        first = len(requests) == 1
        payload = get_response_obj(
            [get_text_message("Keep going" if first else "Done")], f"resp_{len(requests)}"
        ).model_dump()
        payload["status"] = "completed"
        payload["end_turn"] = not first
        return _reply(request, payload)

    async with AsyncOpenAI(
        api_key="test-key", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    ) as client:
        settings = ModelSettings(
            persistent_reasoning=on_agent, reasoning=Reasoning(effort="high", summary="detailed")
        )
        agent = Agent(
            name="Worker", model=OpenAIResponsesModel("test_model", client), model_settings=settings
        )
        config = (
            None if on_agent else RunConfig(model_settings=ModelSettings(persistent_reasoning=True))
        )
        result = await _run(agent, "Check", stream, run_config=config)
    assert result.final_output == "Done" and len(requests) == 2
    assert settings.reasoning is not None and settings.reasoning.effort == "high"
    assert all("persistent_reasoning" not in body for body in requests)
    assert all(body["reasoning"] == {**_NATIVE, "summary": "detailed"} for body in requests)
    tools = requests[0]["tools"]
    assert {"type": "clock"} in tools
    assert [t["name"] for t in tools if t["type"] == "function"] == ["sleep"]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_direct_responses_request_uses_native_reasoning_without_runner_tools() -> None:
    requests: list[dict[str, Any]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        payload = get_response_obj([get_text_message("Done")], "resp_1").model_dump()
        payload["status"] = "completed"
        return _reply(request, payload)

    async with AsyncOpenAI(
        api_key="test-key", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    ) as client:
        await OpenAIResponsesModel("test_model", client).get_response(
            system_instructions=None,
            input="Check",
            model_settings=ModelSettings(persistent_reasoning=True),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
        )
    assert requests[0]["reasoning"] == _NATIVE
    assert requests[0]["tools"] == [{"type": "clock"}]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True], ids=["replay", "stored"])
async def test_safe_expiry_renews_in_the_same_run(stream: bool, stored: bool) -> None:
    requests: list[dict[str, Any]] = []
    expired = _expired()
    done = get_response_obj([get_text_message("Ready")], "resp_done").model_dump()
    done["status"] = "completed"

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return _reply(request, [expired, done][len(requests) - 1])

    async with AsyncOpenAI(
        api_key="offline", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    ) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(
                persistent_reasoning=True, store=stored, reasoning=Reasoning(effort="high")
            ),
            instructions="Check the job.",
        ).clone(name="Copy")
        result: RunResult | RunResultStreaming
        if stream:
            result = Runner.run_streamed(agent, "Start", auto_previous_response_id=stored)
            terminals = [
                event.data.type
                async for event in result.stream_events()
                if isinstance(event, RawResponsesStreamEvent)
            ]
            assert terminals == ["response.incomplete", "response.completed"]
        else:
            result = await Runner.run(agent, "Start", auto_previous_response_id=stored)
        assert result.final_output == "Ready"
        assert result.checkpoint_reason is None and not result.interruptions
        assert result.context_wrapper.usage.requests == len(requests) == 2
        assert all(body["reasoning"] == _NATIVE for body in requests)
        assert all(body["instructions"] == "Check the job." for body in requests)
        assert all({"type": "clock"} in body["tools"] for body in requests)
        update = _update()
        if stored:
            assert requests[1]["previous_response_id"] == "resp_pause"
            assert requests[1]["input"] == [update]
        else:
            assert requests[1]["input"] == requests[0]["input"] + expired["output"] + [update]
        assert result.to_input_list().count(update) == 1


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True], ids=["replay", "stored"])
@pytest.mark.parametrize("override", [None, "agent", "run", "pending"])
async def test_approval_renews_only_with_active_persistent_reasoning(
    stream: bool, stored: bool, override: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1797206400  # 2026-12-14 00:00 UTC.
    monkeypatch.setattr("agents.models._persistent_reasoning.time", lambda: now)
    requests: list[dict[str, Any]] = []
    actions: list[str] = []

    @function_tool(needs_approval=True)
    async def check() -> str:
        actions.append("check")
        return "pending"

    call = get_response_obj(
        [get_function_tool_call("check", "{}", "call_1")], "resp_1"
    ).model_dump()
    call["status"] = "completed"
    call["output"].insert(0, _expired()["output"][0])
    renewed = get_response_obj([get_text_message("More")], "resp_2").model_dump()
    renewed.update(status="completed", end_turn=False)
    renewed["output"].insert(
        0,
        {
            "type": "reasoning_deadline",
            "id": "rd_2",
            "deadline": "2026-12-16T01:00:00Z",
            "reason": "updated",
        },
    )
    done = get_response_obj([get_text_message("Ready")], "resp_3").model_dump()
    done["status"] = "completed"

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        replies = [call, done] if override else [call, renewed, done]
        return _reply(request, replies[len(requests) - 1])

    async with AsyncOpenAI(
        api_key="offline", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    ) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(persistent_reasoning=True, store=stored),
            tools=[check],
        )
        approval = await _run(agent, "Start", stream, auto_previous_response_id=stored)
        assert len(approval.interruptions) == len(requests) == 1 and not actions
        fixed = ModelSettings(store=stored, reasoning=Reasoning(effort="high"))
        if override == "agent":
            agent = agent.clone(model_settings=fixed)
        config = RunConfig(model_settings=fixed) if override == "run" else None
        state = await RunState.from_string(agent, approval.to_state().to_string())
        assert not state.pending_input
        now += (13 if override else 25) * 3600
        state.approve(state.get_interruptions()[0])
        fixed_update: TResponseInputItem = {
            "type": "configuration_update",
            "reasoning": {"effort": "high"},
        }
        if override == "pending":
            state.add_input([fixed_update])
        result = await _run(agent, state, not stream, run_config=config)
        assert result.final_output == "Ready"
        assert actions == ["check"]
        update = _update()
        after = requests[1]["input"]
        if override:
            assert len(requests) == 2 and update not in after
            if override == "pending":
                assert after[-1] == fixed_update and after[-2]["type"] == "function_call_output"
            else:
                assert requests[1]["reasoning"] == {"effort": "high"}
                # Loading a deadline from the old run must not reactivate the plugin.
                assert not any(
                    tool.get("name") == "sleep" or tool["type"] == "clock"
                    for tool in requests[1]["tools"]
                )
                if not stored:
                    assert any(item.get("type") == "reasoning_deadline" for item in after)
                assert after[-1]["type"] == "function_call_output"
            return
        assert len(requests) == 3
        assert after[-1] == update
        assert after[-2]["type"] == "function_call_output" and after[-2]["call_id"] == "call_1"
        if stored:
            assert requests[1]["previous_response_id"] == "resp_1" and len(after) == 2
            assert requests[2]["previous_response_id"] == "resp_2"
            assert requests[2]["input"] == []
        else:
            assert requests[2]["input"].count(update) == 1
            assert requests[2]["input"][: len(after)] == after


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("session_history", [False, True], ids=["input", "session"])
@pytest.mark.parametrize(
    "prior", ["commentary", "final_answer", "unphased", "pending", "effort", "compacted"]
)
async def test_renew_only_unfinished_replayed_work(
    stream: bool, session_history: bool, prior: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agents.models._persistent_reasoning.time", lambda: 1797206400 + 13 * 3600)
    requests: list[dict[str, Any]] = []
    update = _update()
    message = get_text_message("Progress").model_dump(exclude_none=True)
    if prior != "unphased":
        message["phase"] = "final_answer" if prior == "final_answer" else "commentary"
    history: list[TResponseInputItem] = [
        {"role": "user", "content": "Check"},
        _expired()["output"][0],
        cast(TResponseInputItem, message),
    ]
    if prior == "pending":
        history.append(update)
    elif prior == "effort":
        history.append({"type": "configuration_update", "reasoning": {"effort": "high"}})
    elif prior == "compacted":
        history.append({"type": "compaction", "id": "cmp", "encrypted_content": "opaque"})
    session = SimpleListSession(history=history) if session_history else None
    task: str | list[TResponseInputItem] = (
        "Continue" if session else [*history, {"role": "user", "content": "Continue"}]
    )

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        done = get_response_obj([get_text_message("Ready")], "resp_done").model_dump()
        done["status"] = "completed"
        return _reply(request, done)

    async with AsyncOpenAI(
        api_key="offline", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    ) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(persistent_reasoning=True),
        )
        result = await _run(agent, task, stream, session=session)
        assert result.final_output == "Ready" and len(requests) == 1
        items = requests[0]["input"]
        assert (items[-1] == update) == (prior == "commentary")
        assert items.count(update) == int(prior in ("commentary", "pending"))
        if session:
            assert (await session.get_items()).count(update) == items.count(update)


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", ["no_ack", "activated", "updated", "turn_start", "turn_limit"])
async def test_renewal_cannot_spin_on_an_expired_checkpoint(case: str, stream: bool) -> None:
    requests: list[dict[str, Any]] = []
    again = _expired()
    again["id"] = "resp_still_expired"
    again["output"] = (
        [] if case == "no_ack" else [{**again["output"][0], "id": "rd_same", "reason": case}]
    )

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        assert len(requests) <= 2, "Repeated a renewal without a later deadline"
        return _reply(request, [_expired(), again][len(requests) - 1])

    async with AsyncOpenAI(
        api_key="offline",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        agent = Agent(
            name="Worker",
            model=OpenAIResponsesModel("offline", client),
            model_settings=ModelSettings(persistent_reasoning=True),
        )
        result = await _run(agent, "Start", stream, max_turns=1 if case == "turn_limit" else 4)
        assert result.checkpoint_reason == _EXPIRY
        assert result.final_output is None and not result.interruptions
        assert len(requests) == (1 if case == "turn_limit" else 2)
        assert result.context_wrapper.usage.requests == len(requests)
        restored = await RunState.from_string(agent, result.to_state().to_string())
        assert not restored.pending_input
