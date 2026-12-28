"""Turn one incident report into separate customer and shift drafts."""

import asyncio

from agents import Agent, Runner, Skill, trace
from agents.skills import SkillConfig
from examples.skills import ASSETS

REPORT = (
    "Order confirmation emails are delayed by 18 minutes. Orders are still being accepted. "
    "The messaging team added two workers to drain the queue. Next update at 14:30 UTC."
)


def draft_agent(procedure: Skill) -> Agent:
    # The app chooses a single format before the run. No reader call is needed.
    return Agent(
        name="Incident editor",
        instructions="Prepare a draft from the supplied facts. Do not publish it.",
        skills=[procedure],
        skill_config=SkillConfig(selected_skills=[procedure.name]),
    )


async def main() -> None:
    procedures = Skill.from_directories(ASSETS / "incident")
    print(f"Incident report - {REPORT}")
    with trace("Draft incident updates"):
        # Start each audience with the same facts and a fresh history.
        for procedure in procedures:
            print(f"\nApp-selected skill - {procedure.name}")
            result = await Runner.run(draft_agent(procedure), REPORT)
            print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
