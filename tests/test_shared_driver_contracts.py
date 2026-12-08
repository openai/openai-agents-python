from __future__ import annotations

import asyncio
from contextvars import ContextVar

import pytest

from agents import Agent, Runner, function_tool
from agents.testing import ScriptedModel
from tests.test_responses import get_function_tool_call, get_text_message


@pytest.mark.asyncio
async def test_nonstream_model_context_on_followup_remains_in_the_calling_task():
    value = ContextVar("caller_context", default="initial")
    caller = asyncio.current_task()
    observed = []

    class Model(ScriptedModel):
        async def get_response(self, *args, **kwargs):
            observed.append(asyncio.current_task())
            if len(observed) == 2:
                value.set("followup")
            return await super().get_response(*args, **kwargs)

    @function_tool
    def lookup() -> str:
        return "done"

    model = Model(
        [[get_function_tool_call("lookup", "{}", call_id="lookup-1")], [get_text_message("answer")]]
    )
    token = value.set("initial")
    try:
        result = await Runner.run(Agent(name="outer", model=model, tools=[lookup]), "start")
        assert result.final_output == "answer"
        assert observed[0] is not caller
        assert observed[1] is caller
        assert value.get() == "followup"
    finally:
        value.reset(token)


@pytest.mark.asyncio
async def test_streamed_run_nested_in_nonstream_tool_uses_stream_transport():
    inner_model = ScriptedModel([[get_text_message("inner answer")]])
    inner = Agent(name="inner", model=inner_model)

    @function_tool
    async def nested() -> str:
        result = Runner.run_streamed(inner, "nested input")
        async for _ in result.stream_events():
            pass
        assert isinstance(result.final_output, str)
        return result.final_output

    outer_model = ScriptedModel(
        [
            [get_function_tool_call("nested", "{}", call_id="nested-1")],
            [get_text_message("outer answer")],
        ]
    )
    result = await Runner.run(Agent(name="outer", model=outer_model, tools=[nested]), "start")
    assert result.final_output == "outer answer"
    assert [call.streamed for call in inner_model.calls] == [True]
    assert [call.streamed for call in outer_model.calls] == [False, False]


@pytest.mark.asyncio
async def test_nonstream_session_preparation_failure_does_not_create_a_trace(monkeypatch):
    from agents import RunConfig
    from agents.tracing.setup import get_trace_provider
    from tests.utils.simple_session import SimpleListSession

    class BrokenSession(SimpleListSession):
        async def get_items(self, *args, **kwargs):
            raise ValueError("session unavailable")

    provider = get_trace_provider()
    create_trace = provider.create_trace
    calls = []

    def record_trace(*args, **kwargs):
        calls.append(kwargs)
        return create_trace(*args, **kwargs)

    monkeypatch.setattr(provider, "create_trace", record_trace)
    agent = Agent(name="outer", model=ScriptedModel())
    with pytest.raises(ValueError, match="session unavailable"):
        await Runner.run(
            agent, "start", session=BrokenSession(), run_config=RunConfig(tracing_disabled=False)
        )
    assert calls == []


@pytest.mark.asyncio
async def test_batch_zero_turns_still_records_input_before_stopping():
    from agents import MaxTurnsExceeded
    from tests.utils.simple_session import SimpleListSession

    session = SimpleListSession()
    agent = Agent(name="outer", model=ScriptedModel())
    with pytest.raises(MaxTurnsExceeded) as error:
        await Runner.run(agent, "start", session=session, max_turns=0)
    assert await session.get_items() == [{"role": "user", "content": "start"}]
    assert error.value.run_data is not None
    assert error.value.run_data.input == [{"role": "user", "content": "start"}]


@pytest.mark.asyncio
async def test_failing_blocking_guardrail_observes_saved_batch_input():
    from agents import input_guardrail
    from tests.utils.simple_session import SimpleListSession

    session = SimpleListSession()

    @input_guardrail(run_in_parallel=False)
    async def check(ctx, agent, input):
        assert await session.get_items() == [{"role": "user", "content": "start"}]
        raise ValueError("check failed")

    agent = Agent(name="outer", input_guardrails=[check], model=ScriptedModel())
    with pytest.raises(ValueError, match="check failed"):
        await Runner.run(agent, "start", session=session)
    assert await session.get_items() == [{"role": "user", "content": "start"}]


@pytest.mark.asyncio
async def test_batch_parallel_guardrail_runs_after_agent_start():
    from agents import GuardrailFunctionOutput, RunHooks, input_guardrail

    events = []

    class Hooks(RunHooks):
        async def on_agent_start(self, context, agent):
            events.append("start")

    @input_guardrail(run_in_parallel=True)
    async def check(ctx, agent, input):
        events.append("check")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    agent = Agent(
        name="outer",
        model=ScriptedModel([[get_text_message("answer")]]),
        input_guardrails=[check],
    )
    await Runner.run(agent, "start", hooks=Hooks())
    assert events == ["start", "check"]


@pytest.mark.asyncio
async def test_batch_completion_does_not_reattach_its_trace_on_resume():
    from agents import RunConfig
    from agents.tracing import trace

    agent = Agent(name="outer", model=ScriptedModel([[get_text_message("answer")]]))
    with trace("caller"):
        result = await Runner.run(agent, "start", run_config=RunConfig(tracing_disabled=False))
    assert result.to_state().to_json().get("trace") is None


@pytest.mark.asyncio
async def test_batch_turn_limit_after_approval_saves_only_the_handler_message():
    from agents import GuardrailFunctionOutput, output_guardrail
    from tests.utils.simple_session import SimpleListSession

    @function_tool(needs_approval=True)
    def lookup() -> str:
        return "looked up"

    @output_guardrail
    async def check(ctx, agent, output):
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    session = SimpleListSession()
    agent = Agent(
        name="outer",
        tools=[lookup],
        model=ScriptedModel([[get_function_tool_call("lookup", "{}", call_id="lookup-1")]]),
        output_guardrails=[check],
    )
    pending = await Runner.run(agent, "start", session=session, max_turns=1)
    state = pending.to_state()
    state.approve(pending.interruptions[0])
    result = await Runner.run(
        agent, state, session=session, error_handlers={"max_turns": lambda _: "limited"}
    )
    assert result.final_output == "limited"
    items = await session.get_items()
    assert [(item.get("type"), item.get("call_id")) for item in items] == [
        (None, None),
        ("function_call", "lookup-1"),
        ("function_call_output", "lookup-1"),
        ("message", None),
    ]
    assert result.to_state().to_json()["current_turn_persisted_item_count"] == 1
    retained = state.to_json()
    assert retained["current_turn_persisted_item_count"] == 2
    assert len(retained["generated_items"]) == 3


@pytest.mark.asyncio
async def test_cancelled_turn_limit_guardrail_keeps_handler_output_out_of_the_session():
    from agents import output_guardrail
    from tests.utils.simple_session import SimpleListSession

    checked = []

    @output_guardrail
    async def cancel(ctx, agent, output):
        checked.append(output)
        raise asyncio.CancelledError

    session = SimpleListSession()
    agent = Agent(name="outer", model=ScriptedModel(), output_guardrails=[cancel])
    with pytest.raises(asyncio.CancelledError):
        await Runner.run(
            agent,
            "start",
            max_turns=0,
            session=session,
            error_handlers={"max_turns": lambda _: "limited"},
        )
    assert checked == ["limited"]
    assert await session.get_items() == [{"role": "user", "content": "start"}]


@pytest.mark.asyncio
async def test_completed_approval_does_not_serialize_the_interrupted_response_again():
    from tests.utils.simple_session import SimpleListSession

    @function_tool(needs_approval=True)
    def lookup() -> str:
        return "looked up"

    agent = Agent(
        name="outer",
        tools=[lookup],
        model=ScriptedModel([[get_function_tool_call("lookup", "{}", call_id="lookup-1")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    session = SimpleListSession()
    pending = await Runner.run(agent, "start", session=session)
    state = pending.to_state()
    state.approve(pending.interruptions[0])
    result = await Runner.run(agent, state, session=session)
    assert result.final_output == "looked up"
    checkpoint = result.to_state().to_json()
    assert checkpoint["last_processed_response"] is None
    assert checkpoint["current_turn_persisted_item_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("next_step", ["handoff", "partial_failure"])
async def test_cleared_input_rejection_does_not_block_a_later_batch_attempt(next_step):
    from agents import GuardrailFunctionOutput, InputGuardrail, RunHooks
    from agents.exceptions import InputGuardrailTripwireTriggered, UserError
    from tests.test_run_state_pending_input import _make_after_turn_state
    from tests.utils.simple_session import SimpleListSession

    session = SimpleListSession()
    model, agent, state, _ = await _make_after_turn_state(session=session)

    def reject(ctx, agent, input):
        return GuardrailFunctionOutput(output_info="denied", tripwire_triggered=True)

    agent.input_guardrails = [InputGuardrail(guardrail_function=reject)]
    state.add_input("discard this request")
    with pytest.raises(InputGuardrailTripwireTriggered):
        await Runner.run(agent, state, session=session)
    state.clear_pending_input()
    agent.input_guardrails = []

    if next_step == "handoff":
        agent.handoffs = [Agent(name="delegate", model=ScriptedModel([[get_text_message("done")]]))]
        model.enqueue([get_function_tool_call("transfer_to_delegate", "{}", call_id="transfer")])
        result = await Runner.run(agent, state, session=session)
        assert result.final_output == "done"
        assert [r.output.output_info for r in result.input_guardrail_results] == ["denied"]
        return

    completed = asyncio.Event()

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if tool.name == "commit":
                completed.set()

    @function_tool
    async def commit() -> str:
        return "completed"

    @function_tool(failure_error_function=None)
    async def fail() -> str:
        await completed.wait()
        raise ValueError("sibling failed")

    agent.tools = [commit, fail]
    model.enqueue(
        [
            get_function_tool_call("commit", "{}", call_id="first"),
            get_function_tool_call("fail", "{}", call_id="second"),
        ]
    )
    with pytest.raises(UserError, match="sibling failed"):
        await Runner.run(agent, state, session=session, hooks=Hooks())
    saved = [item for item in await session.get_items() if item.get("call_id") == "first"]
    assert [item["type"] for item in saved] == ["function_call", "function_call_output"]
    assert saved[-1]["output"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("falsey", ["agent", "state"])
async def test_resume_uses_the_saved_agent_even_when_objects_test_false(streamed, falsey):
    from agents import RunContextWrapper, RunState

    class FalseAgent(Agent):
        def __bool__(self) -> bool:
            return False

    class FalseState(RunState):
        def __bool__(self) -> bool:
            return False

    agent_type = FalseAgent if falsey == "agent" else Agent
    state_type = FalseState if falsey == "state" else RunState
    root = Agent(name="original", model=ScriptedModel())
    current = agent_type(name="current", model=ScriptedModel([[get_text_message("resumed")]]))
    state = state_type(
        context=RunContextWrapper(context={}), original_input="start", starting_agent=current
    )

    if streamed:
        result = Runner.run_streamed(root, state)
        agents = [
            event.new_agent
            async for event in result.stream_events()
            if event.type == "agent_updated_stream_event"
        ]
        assert agents == [current]
    else:
        result = await Runner.run(root, state)

    assert result.final_output == "resumed"
    assert result.last_agent is current


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_session_load_failure_leaves_the_callers_computer_open(streamed):
    from agents import (
        ComputerProvider,
        ComputerTool,
        RunContextWrapper,
        dispose_resolved_computers,
        resolve_computer,
    )
    from tests.test_computer_tool_lifecycle import FakeComputer
    from tests.utils.simple_session import SimpleListSession

    class BrokenSession(SimpleListSession):
        async def get_items(self, *args, **kwargs):
            await asyncio.sleep(0)
            raise RuntimeError("session load failed")

    disposed = []

    async def create(**kwargs):
        return FakeComputer()

    async def dispose(*, computer, **kwargs):
        disposed.append(computer)

    tool = ComputerTool(computer=ComputerProvider(create=create, dispose=dispose))
    context = RunContextWrapper(context={})
    original = await resolve_computer(tool=tool, run_context=context)
    agent = Agent(name="caller", model=ScriptedModel(), tools=[tool])
    try:
        with pytest.raises(RuntimeError, match="session load failed"):
            if streamed:
                result = Runner.run_streamed(
                    agent, "start", context=context, session=BrokenSession()
                )
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, "start", context=context, session=BrokenSession())
        assert disposed == []
        assert await resolve_computer(tool=tool, run_context=context) is original
    finally:
        await dispose_resolved_computers(run_context=context)
    assert disposed == [original]
