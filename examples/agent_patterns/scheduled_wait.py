"""Pause between turns without keeping a worker running. Try it without an API key:

    uv run python examples/agent_patterns/scheduled_wait.py

For a real run, replace ScriptedModel with a model that supports function tools. Keep wait_for as this agent's only tool.

Your application owns the clock and scheduler. Store each ScheduledWait on the server and set a timer for wake_at (Unix seconds). Never accept saved state from a client.

When a timer fires or a user sends a message, check the owner and claim the wait in one transaction. An early timer leaves the record in place and sets a new timer for the original deadline.

Only the worker that claims the wait should call prepare_resume. Run the returned state with the original guardrails, hooks and session. In production, keep the wait recoverable until you save the resumed result. If a guardrail rejects an early message, release the claim and re-arm the original timer.
"""

import asyncio
import time
from typing import Annotated, Any

from pydantic import BaseModel, Field

from agents import Agent, Model, RunConfig, Runner, RunState, ToolApprovalItem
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


def schedule_wait(state: RunState[Any], *, now: float) -> ScheduledWait:
    """Pass result.to_state() after the run pauses or the stream finishes.

    The agent needs another model turn to deliver the reminder or handle an early message.
    """
    call = _pending_wait(state)
    if not call.call_id:
        raise ValueError("The wait must have a call ID.")
    if not state.has_remaining_turns:
        raise ValueError("Cannot schedule a wait without another model turn.")
    # Validate model input before scheduling, not when the approved tool finally runs.
    request = WaitRequest.model_validate_json(call.arguments or "")
    return ScheduledWait(
        wake_at=now + request.seconds, call_id=call.call_id, state=state.to_string()
    )


def claim_wait(
    records: dict[tuple[str, str], str],
    timers: dict[tuple[str, str], float],
    key: tuple[str, str],
    *,
    now: float,
    message: str | None = None,
) -> ScheduledWait | None:
    """Claim a wait by authenticated owner and unique wait ID only when due or interrupted.

    This in-memory demo removes the record when it claims the wait. Across workers, use an atomic claim in shared, durable storage and keep the record until you save the resumed result.
    """
    saved = records.get(key)
    if saved is None:
        return None
    pending = ScheduledWait.model_validate_json(saved)
    if now < pending.wake_at and message is None:
        timers[key] = pending.wake_at
        return None

    del records[key]
    timers.pop(key, None)
    return pending


async def prepare_resume(
    agent: Agent[None], pending: ScheduledWait, *, now: float, message: str | None = None
) -> RunState[Any]:
    """Resolve the claimed wait using the same time and message as the claim."""
    state = await RunState.from_string(agent, pending.state)
    call = _pending_wait(state)
    if call.call_id != pending.call_id:
        raise ValueError("The deadline belongs to a different wait.")

    if message is not None:
        state.add_input(message)
    if now >= pending.wake_at:
        state.approve(call)
    elif message is not None:
        state.reject(call, rejection_message="A new user message interrupted the wait.")
    else:
        raise ValueError("An early timer cannot resume a wait.")
    return state


async def main() -> None:
    config = RunConfig(tracing_disabled=True)
    first = ScriptedModel([[function_call("wait_for", {"seconds": 21_600}, call_id="reminder")]])
    result = await Runner.run(
        make_agent(first),
        "Remind me to check the report in six hours.",
        max_turns=2,
        run_config=config,
    )
    if not result.interruptions:
        print(result.final_output)
        return
    started = time.time()
    pending = schedule_wait(result.to_state(), now=started)
    # The application supplies the authenticated owner and a unique ID for this wait.
    key = ("user-1", "wait-1")
    records = {key: pending.model_dump_json()}
    timers = {key: pending.wake_at}

    # The first worker can exit. Another worker receives a message two hours later.
    now = started + 2 * 60 * 60
    print(f"{(timers[key] - now) / 3600:g} hours left.")
    message = "I checked the report already."
    claimed = claim_wait(records, timers, key, now=now, message=message)
    if claimed is None:
        return
    second = ScriptedModel([[assistant_message("Got it. I'll skip the reminder.")]])
    agent = make_agent(second)
    state = await prepare_resume(agent, claimed, now=now, message=message)
    response = await Runner.run(agent, state, run_config=config)
    print(response.final_output)


if __name__ == "__main__":
    asyncio.run(main())
