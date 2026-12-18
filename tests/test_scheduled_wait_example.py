import pytest
from pydantic import ValidationError

from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    RunConfig,
    RunContextWrapper,
    Runner,
    TResponseInputItem,
)
from agents.decorators import input_guardrail, tool
from agents.testing import ScriptedModel, assistant_message, function_call
from examples.agent_patterns.scheduled_wait import (
    ScheduledWait,
    claim_wait,
    make_agent,
    prepare_resume,
    schedule_wait,
)

START = 1_700_000_000
KEY = ("user-1", "wait-1")


async def start_wait(
    arguments: str = '{"seconds":21600}', *, max_turns: int | None = 2
) -> ScheduledWait:
    model = ScriptedModel([[function_call("wait_for", arguments, call_id="reminder")]])
    result = await Runner.run(
        make_agent(model),
        "Remind me in six hours.",
        max_turns=max_turns,
        run_config=RunConfig(tracing_disabled=True),
    )
    return schedule_wait(result.to_state(), now=START)


async def test_cannot_schedule_a_wait_on_the_last_turn() -> None:
    with pytest.raises(ValueError, match="another model turn"):
        await start_wait(max_turns=1)


async def test_resuming_a_wait_does_not_reset_the_turn_limit() -> None:
    pending = await start_wait(max_turns=2)
    model = ScriptedModel([[function_call("wait_for", {"seconds": 60}, call_id="again")]])
    agent = make_agent(model)
    state = await prepare_resume(agent, pending, now=pending.wake_at)
    result = await Runner.run(agent, state, run_config=RunConfig(tracing_disabled=True))

    with pytest.raises(ValueError, match="another model turn"):
        schedule_wait(result.to_state(), now=pending.wake_at)


@pytest.mark.parametrize("max_turns", [2, None], ids=["one-turn-left", "unlimited"])
async def test_another_worker_keeps_the_original_deadline(max_turns: int | None) -> None:
    saved = (await start_wait(max_turns=max_turns)).model_dump_json()
    records = {KEY: saved}
    timers: dict[tuple[str, str], float] = {}
    model = ScriptedModel([[assistant_message("Time to check the report.")]])
    agent = make_agent(model)

    two_hours_later = START + 7200
    assert claim_wait(records, timers, KEY, now=two_hours_later) is None
    assert records[KEY] == saved
    assert timers[KEY] - two_hours_later == 14_400

    due = timers.pop(KEY)
    assert claim_wait(records, timers, ("other", "wait-1"), now=due) is None
    claimed = claim_wait(records, timers, KEY, now=due)
    assert claimed is not None
    assert claim_wait(records, timers, KEY, now=due) is None
    state = await prepare_resume(agent, claimed, now=due)
    assert not model.calls
    result = await Runner.run(agent, state, run_config=RunConfig(tracing_disabled=True))
    assert result.final_output == "Time to check the report."
    assert model.calls[0].input[-1] == {
        "type": "function_call_output",
        "call_id": "reminder",
        "output": "The scheduled wait of 21600 seconds has elapsed.",
    }


@pytest.mark.parametrize(
    ("now", "output"),
    [
        (START + 7200, "A new user message interrupted the wait."),
        (START + 21_600, "The scheduled wait of 21600 seconds has elapsed."),
    ],
    ids=["early-message", "message-at-deadline"],
)
async def test_message_follows_the_wait_outcome_on_the_next_turn(now: float, output: str) -> None:
    pending = await start_wait()
    model = ScriptedModel([[assistant_message("No reminder needed.")]])
    agent = make_agent(model)
    state = await prepare_resume(agent, pending, now=now, message="I checked already.")
    result = await Runner.run(agent, state, run_config=RunConfig(tracing_disabled=True))

    assert result.final_output == "No reminder needed."
    assert model.calls[0].input[-2:] == [
        {
            "type": "function_call_output",
            "call_id": "reminder",
            "output": output,
        },
        {"role": "user", "content": "I checked already."},
    ]


async def test_worker_applies_its_guardrail_to_an_early_message_after_a_stream() -> None:
    @input_guardrail(run_in_parallel=False)
    def check(
        context: RunContextWrapper[None], agent: Agent[None], data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        blocked = data == [{"role": "user", "content": "Blocked"}]
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=blocked)

    config = RunConfig(input_guardrails=[check], tracing_disabled=True)
    first = ScriptedModel([[function_call("wait_for", {"seconds": 60}, call_id="reminder")]])
    stream = Runner.run_streamed(make_agent(first), "Wait.", max_turns=2, run_config=config)
    async for _ in stream.stream_events():
        pass
    pending = schedule_wait(stream.to_state(), now=START)
    records = {KEY: pending.model_dump_json()}
    timers = {KEY: pending.wake_at}
    claimed = claim_wait(records, timers, KEY, now=START, message="Blocked")
    assert claimed is not None
    assert not timers
    assert claim_wait(records, timers, KEY, now=pending.wake_at) is None

    model = ScriptedModel()
    agent = make_agent(model)
    state = await prepare_resume(agent, claimed, now=START, message="Blocked")
    with pytest.raises(InputGuardrailTripwireTriggered):
        await Runner.run(agent, state, run_config=config)
    assert not model.calls


@pytest.mark.parametrize(
    "arguments",
    ['{"seconds":0}', '{"seconds":86401}', '{"seconds":true}', '{"seconds":1.5}', "not JSON"],
    ids=["nonpositive", "too-long", "boolean", "fractional", "invalid-json"],
)
async def test_invalid_duration_cannot_schedule_a_wait(arguments: str) -> None:
    with pytest.raises(ValidationError):
        await start_wait(arguments)


async def test_a_deadline_cannot_approve_a_different_wait() -> None:
    pending = await start_wait()
    stale = ScheduledWait(wake_at=START, call_id="previous", state=pending.state)
    model = ScriptedModel()
    with pytest.raises(ValueError, match="different wait"):
        await prepare_resume(make_agent(model), stale, now=START)
    assert not model.calls


async def test_same_named_tool_cannot_take_the_wait_approval() -> None:
    actions: list[int] = []

    @tool(needs_approval=True)
    async def wait_for(seconds: int) -> str:
        actions.append(seconds)
        return "Different action."

    pending = await start_wait()
    agent = make_agent(
        ScriptedModel([[function_call("wait_for", {"seconds": 60}, call_id="other")]])
    )
    agent.tools.append(wait_for)
    result = await Runner.run(agent, "Wait.", run_config=RunConfig(tracing_disabled=True))
    with pytest.raises(ValueError, match="single pending wait_for"):
        schedule_wait(result.to_state(), now=START)
    with pytest.raises(ValueError, match="single pending wait_for"):
        await prepare_resume(agent, pending, now=START + 21_600)
    assert not actions


@pytest.mark.parametrize("with_wait", [False, True], ids=["other-tool", "mixed-approvals"])
async def test_unrelated_approvals_are_not_timer_actions(with_wait: bool) -> None:
    sent: list[bool] = []

    @tool(needs_approval=True)
    async def send_report() -> str:
        sent.append(True)
        return "Sent."

    calls = [function_call("send_report", {}, call_id="send")]
    if with_wait:
        calls.insert(0, function_call("wait_for", {"seconds": 60}, call_id="wait"))
    agent = make_agent(ScriptedModel([calls]))
    agent.tools.append(send_report)
    result = await Runner.run(
        agent, "Send the report.", run_config=RunConfig(tracing_disabled=True)
    )

    with pytest.raises(ValueError, match="single pending wait_for"):
        schedule_wait(result.to_state(), now=START)
    pending = ScheduledWait(wake_at=START, call_id="send", state=result.to_state().to_string())
    with pytest.raises(ValueError, match="single pending wait_for"):
        await prepare_resume(agent, pending, now=START)
    assert not sent
