"""Choose how often to renew a reasoning deadline. Run offline without an API key:

    uv run python examples/agent_patterns/reasoning_deadlines.py

This example needs an OpenAI client that includes ResponseReasoningDeadline (tested with openai 3.67.0). For a real run, choose a Responses model that supports persistent reasoning.

The service sets the deadline. This application waits for expiry and requests at most one extension by default. Set max_renewals to zero to handle every pause yourself. The turn limit covers the whole run, including extensions.

Start each task once. Before sending a renewal, save the checkpoint and record the attempt with its renewal count and previous deadline. If the request times out, use that record to check the outcome before trying again.

The Responses API returns HTTP 400 if you send a tool result alone after the deadline. To continue that turn, put the result followed by a configuration_update in the same input array. This example starts from a checkpoint returned by the runner.
"""

import asyncio
from typing import Any

from openai.types.responses import ResponseReasoningDeadline
from openai.types.shared import Reasoning

from agents import (
    Agent,
    Model,
    ModelSettings,
    OpenAIResponsesModel,
    RunConfig,
    Runner,
    RunResult,
    RunResultStreaming,
    RunState,
)
from agents.testing import ModelStep, ScriptedModel, assistant_message


def make_agent(model: Model | str, *, compact: bool = False) -> Agent[None]:
    return Agent(
        name="Report reviewer",
        instructions="Compare the figures in the report. Check the arithmetic and cite the totals.",
        model=model,
        model_settings=ModelSettings(
            reasoning=Reasoning.model_validate(
                {"experimental": {"persistent": {"deadline": "24h"}}}
            ),
            context_management=[{"type": "compaction"}] if compact else None,
        ),
    )


def latest_deadline(result: RunResult | RunResultStreaming) -> ResponseReasoningDeadline | None:
    """Return the current deadline's update if compaction later reactivates it."""
    latest = None
    for response in reversed(result.raw_responses):
        for item in reversed(response.output):
            if not isinstance(item, ResponseReasoningDeadline):
                continue
            if latest is None:
                latest = item
            elif item.deadline != latest.deadline:
                return latest
            if item.reason == "updated":
                return item
    return latest


def stage_renewal(
    result: RunResult | RunResultStreaming, *, renewals_sent: int, previous_deadline: str | None
) -> tuple[RunState[Any], str | None] | None:
    """Stage one renewal on an expired run, or return None to leave the result unchanged.

    After a tool approval, pass the result of resuming the run. For a stream, drain stream_events() first. Keep the returned deadline for the next decision.

    On resume, input guardrails see the staged configuration_update alone, not a user message. A guardrail that requires a user message will stop the renewal before the next model call.
    """
    if result.checkpoint_reason != "reasoning_deadline_exceeded":
        return None

    # Never send another update unless the service confirmed a different deadline.
    latest = latest_deadline(result)
    if renewals_sent and (
        latest is None or latest.reason != "updated" or latest.deadline == previous_deadline
    ):
        return None

    state = result.to_state()
    if not state.has_remaining_turns:
        return None
    state.add_input([OpenAIResponsesModel.persistent_reasoning_update()])
    return state, latest.deadline if latest else None


async def main(agent: Agent[None], *, max_turns: int = 12, max_renewals: int = 1) -> RunResult:
    """Renew expired deadlines without resetting the turn limit.

    If the deadline expires on the last turn, this function returns a paused result. You can save result.to_state() for review. If the model instead requests another turn (end_turn=False), the runner raises MaxTurnsExceeded without returning a checkpoint.
    """
    config = RunConfig(tracing_disabled=True)
    result = await Runner.run(
        agent,
        "Check this report: planned 150 units, shipped 120.",
        max_turns=max_turns,
        run_config=config,
    )
    previous_deadline: str | None = None
    for renewals_sent in range(max_renewals):
        renewal = stage_renewal(
            result, renewals_sent=renewals_sent, previous_deadline=previous_deadline
        )
        if renewal is None:
            break
        state, previous_deadline = renewal
        result = await Runner.run(agent, state, run_config=config)
    return result


if __name__ == "__main__":
    model = ScriptedModel(
        [
            ModelStep(checkpoint_reason="reasoning_deadline_exceeded"),
            [assistant_message("We shipped 120 of 150 planned units, a shortfall of 30.")],
        ]
    )
    result = asyncio.run(main(make_agent(model, compact=True)))
    if result.checkpoint_reason or result.interruptions:
        print("The run paused for review.")
    else:
        print(result.final_output)
