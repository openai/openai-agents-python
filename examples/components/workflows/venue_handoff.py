"""Let the welcome desk route an attendee to a team with its own plugin."""

import asyncio

from agents import Agent, HandoffOutputItem, Runner
from agents.components import Plugin
from examples.components import ASSETS
from examples.components.tool_audit import report_skill_read


def welcome_desk(conference: Plugin) -> Agent:
    venue = Agent(
        name="Venue",
        instructions=(
            "For any route question, call read_skill with the name directions before answering. "
            "Give only directions from the guide."
        ),
        plugins=[conference],
    )
    # The welcome desk can transfer the conversation. Only Venue has the guide.
    return Agent(
        name="Welcome",
        instructions="Transfer venue and accessibility questions to Venue.",
        handoffs=[venue],
    )


async def main() -> None:
    conference = Plugin.from_directory(ASSETS / "plugins/conference")
    if conference.skipped:
        raise ValueError(conference.skipped)
    question = "How can I get from Central Station to Cedar Hall without taking any stairs?"
    print(f"Attendee - {question}")
    result = await Runner.run(welcome_desk(conference), question)
    for item in result.new_items:
        if isinstance(item, HandoffOutputItem):
            print(f"Handoff - {item.source_agent.name} to {item.target_agent.name}")
    if result.last_agent.name == "Venue":
        directions = next(skill for skill in conference.skills if skill.name == "directions")
        report_skill_read(result, directions)
    else:
        print("No handoff - the welcome desk does not have the conference guide.")
    print(f"{result.last_agent.name} answered - {result.final_output}")


if __name__ == "__main__":
    asyncio.run(main())
