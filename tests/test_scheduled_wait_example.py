import pytest
from pydantic import ValidationError

from agents import RunConfig, Runner, RunResult
from agents.decorators import tool
from agents.testing import ScriptedModel, assistant_message, function_call
from examples.agent_patterns.scheduled_wait import (
    ScheduledWait,
    make_agent,
    resume_wait,
    schedule_wait,
)

START = 1_700_000_000


async def start_wait(arguments: str = '{"seconds":21600}') -> ScheduledWait:
    model = ScriptedModel([[function_call("wait_for", arguments, call_id="reminder")]])
    result = await Runner.run(
        make_agent(model),
        "Remind me in six hours.",
        max_turns=2,
        run_config=RunConfig(tracing_disabled=True),
    )
    return schedule_wait(result, now=START)


async def test_another_worker_keeps_the_original_deadline() -> None:
    saved = (await start_wait()).model_dump_json()
    pending = ScheduledWait.model_validate_json(saved)
    model = ScriptedModel([[assistant_message("Time to check the report.")]])
    agent = make_agent(model)

    two_hours_later = START + 7200
    remaining = await resume_wait(agent, pending, now=two_hours_later)
    assert isinstance(remaining, ScheduledWait)
    assert remaining.wake_at - two_hours_later == 14_400
    assert not model.calls

    result = await resume_wait(agent, remaining, now=START + 21_600)
    assert isinstance(result, RunResult)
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
    result = await resume_wait(make_agent(model), pending, now=now, message="I checked already.")

    assert isinstance(result, RunResult)
    assert result.final_output == "No reminder needed."
    assert model.calls[0].input[-2:] == [
        {
            "type": "function_call_output",
            "call_id": "reminder",
            "output": output,
        },
        {"role": "user", "content": "I checked already."},
    ]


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
        await resume_wait(make_agent(model), stale, now=START)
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
        schedule_wait(result, now=START)
    with pytest.raises(ValueError, match="single pending wait_for"):
        await resume_wait(agent, pending, now=START + 21_600)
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
        schedule_wait(result, now=START)
    pending = ScheduledWait(wake_at=START, call_id="send", state=result.to_state().to_string())
    with pytest.raises(ValueError, match="single pending wait_for"):
        await resume_wait(agent, pending, now=START)
    assert not sent
