"""Ask a trusted local skill to calculate a shipping quote."""

import asyncio

from agents import Agent, Runner, ToolCallOutputItem
from agents.components import Skill
from examples.components import ASSETS
from examples.components.tool_audit import report_skill_read


async def main() -> None:
    # allow_scripts=True grants host access to the skill's Python and Node scripts. Review them first.
    # Omit allow_scripts for the default read-only behavior.
    # Loading the skill runs nothing. The model can request execution via run_skill_script.
    skill = Skill.from_directory(ASSETS / "skills/postage", allow_scripts=True)
    # A regular Agent supplies the execution tool without an extra component or sandbox client.
    agent = Agent(name="Shipping desk", skills=[skill])
    question = "What do we charge for standard shipping on a 2.4 kg parcel?"
    print(f"Customer asks - {question}")
    result = await Runner.run(agent, question)
    report_skill_read(result, skill)
    quotes = [
        item.output
        for item in result.new_items
        if isinstance(item, ToolCallOutputItem)
        and isinstance(item.output, str)
        and item.output.startswith("Shipping quote -")
    ]
    print(quotes[-1] if quotes else "No quote returned by the local script.")
    print(f"Model answer - {result.final_output}")


if __name__ == "__main__":
    asyncio.run(main())
