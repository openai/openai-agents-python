"""Check a model's conference itinerary against the plugin's own program."""

import asyncio
import json

from pydantic import BaseModel

from agents import Agent, Runner, ToolCallOutputItem
from agents.components import Plugin
from agents.experimental.components import Skills
from examples.components import ASSETS


class Itinerary(BaseModel):
    design_id: str
    testing_id: str


def check_plan(plan: Itinerary, program: dict[str, dict[str, str]]) -> str:
    design = program.get(plan.design_id)
    testing = program.get(plan.testing_id)
    if not design or design["topic"] != "design" or not testing or testing["topic"] != "testing":
        return "Needs review - the session IDs do not match the requested topics."

    # Times in this one-day program use zero-padded HH:MM in the same time zone.
    first, second = sorted([design, testing], key=lambda talk: talk["start"])
    if first["end"] > second["start"]:
        return "Needs review - the sessions overlap."
    return "\n".join(f"{talk['start']}-{talk['end']}  {talk['title']}" for talk in (first, second))


async def main() -> None:
    conference = Plugin.from_directory(ASSETS / "plugins/conference")
    if conference.skipped:
        raise ValueError(conference.skipped)
    sessions = next(skill for skill in conference.skills if skill.name == "sessions")
    planner = Agent(
        name="Conference planner",
        plugins=[conference],
        # Include the procedure up front. The program itself stays available on demand.
        experimental={"components": [Skills(selected_skills=["conference:sessions"])]},
        output_type=Itinerary,
    )
    question = "I want to attend a design talk and a testing talk in full. Which pair works?"
    print(f"Attendee - {question}")
    print("App-selected skill - conference:sessions")
    result = await Runner.run(planner, question)

    # Check the proposal against the same snapshot, even if the model skipped the file.
    text = sessions.resource_bytes("references/program.json").decode()
    returned = any(
        isinstance(item, ToolCallOutputItem)
        and isinstance(item.output, str)
        and json.dumps(text, ensure_ascii=False) in item.output
        for item in result.new_items
    )
    print("Program returned by the reader -", "yes" if returned else "no")
    plan = result.final_output_as(Itinerary)
    print(f"Proposed sessions - {plan.design_id} and {plan.testing_id}")
    print(check_plan(plan, json.loads(text)))


if __name__ == "__main__":
    asyncio.run(main())
