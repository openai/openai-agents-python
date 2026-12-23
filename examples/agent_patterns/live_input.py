"""Queue a follow-up during a streamed run and publish only the last answer.

Run `uv run python examples/agent_patterns/live_input.py` from the repository root.
The scripted model works without an API key.
"""

import asyncio

from agents import Agent, AgentHookContext, RunConfig, RunHooks, RunInputQueue, Runner
from agents.testing import ScriptedModel, assistant_message


class AnswerCounter(RunHooks[None]):
    def __init__(self) -> None:
        self.count = 0

    async def on_agent_end(
        self, context: AgentHookContext[None], agent: Agent[None], output: object
    ) -> None:
        # Output guardrails can still reject this answer.
        self.count += 1


async def main() -> None:
    updates = RunInputQueue()
    hooks = AnswerCounter()
    model = ScriptedModel(
        [
            [assistant_message("Book club starts at 6 PM.", item_id="first")],
            [assistant_message("Book club starts at 6 PM in Room 2.", item_id="second")],
        ]
    )
    result = Runner.run_streamed(
        Agent(name="Editor", model=model),
        "Announce that book club starts at 6 PM.",
        hooks=hooks,
        run_config=RunConfig(input_queue=updates, tracing_disabled=True),
    )

    # Simulate a user adding a detail as the first answer arrives.
    follow_up_sent = False
    async for event in result.stream_events():
        if (
            not follow_up_sent
            and event.type == "run_item_stream_event"
            and event.name == "message_output_created"
        ):
            updates.add_input("Include the location: Room 2.")
            follow_up_sent = True

    # The end hook runs twice. Publish the answer only after the stream finishes.
    print(f"Answers: {hooks.count}")
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
