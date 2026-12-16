"""Pause between turns without keeping a worker running. Try it without an API key:

    uv run python examples/agent_patterns/scheduled_wait.py

For a real run, replace ScriptedModel with a model that supports function tools. Keep wait_for as this agent's only tool.

Your application owns the clock and scheduler. Store each ScheduledWait on the server with its owner. Call resume_wait at wake_at (Unix seconds) or when the user sends a message, whichever comes first.

Never accept saved state from a client. Check the owner and claim the record in one atomic operation before resuming. This keeps a timer and a message from both resuming the same run.
"""

import asyncio
import time
from typing import Annotated, Any

from pydantic import BaseModel, Field

from agents import Agent, Model, RunConfig, Runner, RunResult, RunState, ToolApprovalItem
from agents.decorators import tool
from agents.testing import ScriptedModel, assistant_message, function_call

# This application accepts waits of up to one day.
Seconds = Annotated[int, Field(strict=True, ge=1, le=86_400)]


class WaitRequest(BaseModel, extra="forbid"):
    seconds: Seconds


@tool(needs_approval=True)
async def wait_for(seconds: Seconds) -> str:
    """Wait for the requested number of seconds or until the user sends a message."""
    # The application approves this call only when the timer expires.
    return f"The scheduled wait of {seconds} seconds has elapsed."


def make_agent(model: Model | str) -> Agent[None]:
    return Agent(
        name="Reminder",
        instructions="Call wait_for once, then give the reminder unless the user changes the plan.",
        model=model,
        tools=[wait_for],
    )


class ScheduledWait(BaseModel, frozen=True):
    wake_at: float
    call_id: str
    state: str = Field(repr=False)


def _pending_wait(state: RunState[Any]) -> ToolApprovalItem:
    calls = state.get_interruptions()
    # Only this local function may use the timer, not another tool with the same display name.
    if (
        len(calls) != 1
        or calls[0].tool_lookup_key != ("bare", wait_for.name)
        or len(calls[0].agent.tools) != 1
        or calls[0].agent.tools[0] is not wait_for
    ):
        raise ValueError("Expected a single pending wait_for call.")
    return calls[0]


def schedule_wait(result: RunResult, *, now: float) -> ScheduledWait:
    state = result.to_state()
    call = _pending_wait(state)
    if not call.call_id:
        raise ValueError("The wait must have a call ID.")
    # Validate model input before scheduling, not when the approved tool finally runs.
    request = WaitRequest.model_validate_json(call.arguments or "")
    return ScheduledWait(
        wake_at=now + request.seconds, call_id=call.call_id, state=state.to_string()
    )


async def resume_wait(
    agent: Agent[None], pending: ScheduledWait, *, now: float, message: str | None = None
) -> ScheduledWait | RunResult:
    """Use the current wall clock on every delivery. A premature timer keeps its deadline."""
    due = now >= pending.wake_at
    if not due and message is None:
        return pending

    state = await RunState.from_string(agent, pending.state)
    call = _pending_wait(state)
    if call.call_id != pending.call_id:
        raise ValueError("The deadline belongs to a different wait.")

    if message is not None:
        state.add_input(message)
    if due:
        state.approve(call)
    else:
        state.reject(call, rejection_message="A new user message interrupted the wait.")
    return await Runner.run(agent, state, run_config=RunConfig(tracing_disabled=True))


async def main() -> None:
    first = ScriptedModel([[function_call("wait_for", {"seconds": 21_600}, call_id="reminder")]])
    result = await Runner.run(
        make_agent(first),
        "Remind me to check the report in six hours.",
        max_turns=2,
        run_config=RunConfig(tracing_disabled=True),
    )
    if not result.interruptions:
        print(result.final_output)
        return
    started = time.time()
    saved = schedule_wait(result, now=started).model_dump_json()

    # The first worker can exit. Simulate another worker loading the record two hours later.
    pending = ScheduledWait.model_validate_json(saved)
    now = started + 2 * 60 * 60
    print(f"{(pending.wake_at - now) / 3600:g} hours left.")
    second = ScriptedModel([[assistant_message("Got it. I'll skip the reminder.")]])
    response = await resume_wait(
        make_agent(second), pending, now=now, message="I checked the report already."
    )
    if isinstance(response, RunResult):
        print(response.final_output)


if __name__ == "__main__":
    asyncio.run(main())
