"""Switch discovery modes without changing the sources or their names."""

import asyncio
from pathlib import Path

from agents import Agent, ModelSettings, RunConfig, Runner, ToolCallOutputItem
from agents.components import Plugin, Skill
from agents.experimental.components import SkillLoader
from examples.components import live_model


async def main() -> None:
    root = Path(__file__).parent
    returns = Plugin.from_directory(root / "returns")
    if returns.skipped:
        raise ValueError(returns.skipped)
    agent = Agent(
        name="Support",
        model=live_model(),
        model_settings=ModelSettings(store=False),
        plugins=[returns],
        skills=[Skill.from_directory(root / "shipping/skills/status", source="shipping")],
    )
    compact = agent.clone(experimental={"components": [SkillLoader(catalog="compact")]})
    for mode, variant in (("Full", agent), ("Compact", compact)):
        result = await Runner.run(
            variant,
            "My refund was issued last Friday. Where is it?",
            run_config=RunConfig(tracing_disabled=True),
        )
        print(mode)
        for item in result.new_items:
            if isinstance(item, ToolCallOutputItem):
                for skill in (*variant.skills, *returns.skills):
                    if item.output == skill.markdown:
                        print(f"Read {skill.source}:{skill.name}")
        print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
