"""Revise a story outline until the judge approves it or the round limit is reached."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal

from agents import Agent, Runner, TResponseInputItem, trace
from examples.auto_mode import input_with_fallback, is_auto_mode

story_outline_generator = Agent(
    name="story_outline_generator",
    instructions=(
        "You generate a very short story outline based on the user's input. "
        "If there is any feedback provided, use it to improve the outline."
    ),
)


@dataclass
class EvaluationFeedback:
    feedback: str
    score: Literal["pass", "needs_improvement", "fail"]


evaluator = Agent[None](
    name="evaluator",
    instructions=(
        "You evaluate a story outline and decide if it's good enough. "
        "If it's not good enough, you provide feedback on what needs to be improved."
    ),
    output_type=EvaluationFeedback,
)


async def main() -> None:
    msg = input_with_fallback(
        "What kind of story would you like to hear? ",
        "A detective story in space.",
    )
    input_items: list[TResponseInputItem] = [{"content": msg, "role": "user"}]

    max_rounds = 3 if is_auto_mode() else 5
    with trace("LLM as a judge"):
        for round_number in range(1, max_rounds + 1):
            story_outline_result = await Runner.run(story_outline_generator, input_items)
            input_items = story_outline_result.to_input_list()
            outline = story_outline_result.final_output
            print("Story outline generated")

            evaluator_result = await Runner.run(evaluator, input_items)
            result: EvaluationFeedback = evaluator_result.final_output
            print(f"Evaluator score: {result.score}")

            if result.score == "pass":
                print(f"Final story outline: {outline}")
                return

            if round_number == max_rounds:
                print(f"No outline passed after {max_rounds} rounds.")
                print(f"Last draft (not approved): {outline}")
                return

            print("Re-running with feedback")
            input_items.append({"content": f"Feedback: {result.feedback}", "role": "user"})


if __name__ == "__main__":
    asyncio.run(main())
