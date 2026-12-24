"""Use a returns plugin alone, then combine it with a shipping skill."""

import asyncio

from agents import Agent, Plugin, Runner, Skill, ToolCallOutputItem, trace
from examples.plugins import ASSETS
from examples.skills import ASSETS as SKILLS


async def ask(agent: Agent, question: str) -> None:
    print(f"Customer asks - {question}")
    result = await Runner.run(agent, question)

    # A catalog entry alone does not mean the model read the procedure.
    procedures = list(agent.skills)
    for plugin in agent.plugins:
        procedures.extend(plugin.skills)
    outputs = [
        item.output
        for item in result.new_items
        if isinstance(item, ToolCallOutputItem) and isinstance(item.output, str)
    ]
    for skill in procedures:
        loaded = any(text.startswith(skill.markdown) for text in outputs)
        print(f"  {skill.source}:{skill.name} - {'read' if loaded else 'not read'}")
    print(f"  Model answer - {result.final_output}")


async def main() -> None:
    # The plugin manifest and its skills/ directory travel together.
    returns = Plugin.from_directory(ASSETS / "returns")
    if returns.skipped:
        raise ValueError(returns.skipped)
    # A missing file has no skipped entry. Check what this workflow actually needs.
    if not {"policy", "status"}.issubset(skill.name for skill in returns.skills):
        raise ValueError("The returns plugin must provide policy and status.")
    desk = Agent(name="Returns", plugins=[returns])

    with trace("Compare a plugin with and without a direct skill"):
        print(
            "1. Plugin only. Available names -", ", ".join(skill.name for skill in returns.skills)
        )
        await ask(
            desk, "Under our store policy, can I return an unworn coat delivered 12 days ago?"
        )

        # Both sources define status. The SDK qualifies those two names and keeps policy short.
        shipping = Skill.from_directory(SKILLS / "status", source="shipping")
        combined = Agent(name="Support", plugins=[returns], skills=[shipping])
        print(
            "\n2. Plugin and direct skill. Available names - policy, returns:status, shipping:status"
        )
        await ask(
            combined,
            "How long does our store allow for a refund already issued to my card? "
            "Separately, what do you need from me to track a replacement shipment?",
        )


if __name__ == "__main__":
    asyncio.run(main())
