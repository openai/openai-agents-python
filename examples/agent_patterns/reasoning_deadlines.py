"""Choose how often to renew a reasoning deadline. Run offline without an API key:

    uv run python examples/agent_patterns/reasoning_deadlines.py

This example needs an OpenAI client that includes ResponseReasoningDeadline (tested with openai 3.67.0). For a real run, choose a Responses model that supports persistent reasoning.

The service sets the deadline. This application waits for expiry and requests at most one extension by default. Set max_renewals to zero to handle every pause yourself. The turn limit covers the whole run, including extensions.

Start each task once. If the result is still paused, keep its RunState on the server for review. Do not restart from the prompt or retry an uncertain request automatically.
"""

import asyncio

from openai.types.responses import ResponseReasoningDeadline

from agents import Agent, Model, ModelSettings, RunConfig, Runner, RunResult
from agents.testing import ModelStep, ScriptedModel, assistant_message


def make_agent(model: Model | str, *, compact: bool = False) -> Agent[None]:
    return Agent(
        name="Report reviewer",
        instructions="Compare the figures in the report. Check the arithmetic and cite the totals.",
        model=model,
        model_settings=ModelSettings(
            persistent_reasoning=True,
            context_management=[{"type": "compaction"}] if compact else None,
        ),
    )


def latest_deadline(result: RunResult) -> ResponseReasoningDeadline | None:
    # The service can acknowledge an update several turns before the next pause.
    for response in reversed(result.raw_responses):
        for item in reversed(response.output):
            if isinstance(item, ResponseReasoningDeadline):
                return item
    return None


async def run_with_renewals(
    agent: Agent[None], task: str, *, max_turns: int, max_renewals: int = 1
) -> RunResult:
    config = RunConfig(tracing_disabled=True)
    result = await Runner.run(agent, task, max_turns=max_turns, run_config=config)
    previous_deadline: str | None = None
    for renewals_sent in range(max_renewals):
        # The run keeps its original turn limit and response history across resumes.
        if not result.checkpoint_reason or len(result.raw_responses) >= max_turns:
            break
        state = result.to_state()
        if state.checkpoint_reason != "reasoning_deadline_exceeded":
            break

        # Never send another update unless the service confirmed a different deadline.
        latest = latest_deadline(result)
        if renewals_sent and (
            latest is None or latest.reason != "updated" or latest.deadline == previous_deadline
        ):
            break
        previous_deadline = latest.deadline if latest else None
        state.add_input(
            [
                {
                    "type": "configuration_update",
                    "reasoning": {"experimental": {"persistent": {"deadline": "24h"}}},
                }
            ]
        )
        result = await Runner.run(agent, state, run_config=config)
    return result


async def main() -> None:
    model = ScriptedModel(
        [
            ModelStep(checkpoint_reason="reasoning_deadline_exceeded"),
            [assistant_message("We shipped 120 of 150 planned units, a shortfall of 30.")],
        ]
    )
    result = await run_with_renewals(
        make_agent(model, compact=True),
        "Check this report: planned 150 units, shipped 120.",
        max_turns=12,
        max_renewals=1,
    )
    if result.checkpoint_reason or result.interruptions:
        print("The run paused for review.")
    else:
        print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
