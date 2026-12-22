"""Use the define-goal skill from a reviewed revision of openai/skills."""

import asyncio

import httpx2

from agents import Agent, ModelSettings, RunConfig, Runner, ToolCallOutputItem
from agents.components import Skill
from agents.components.sources import GitSource
from examples.components import live_model

REVISION = "49f948faa9258a0c61caceaf225e179651397431"


async def main() -> None:
    model = live_model()
    # This public repository needs no GitHub credentials.
    # Avoid reusing connections that a proxy closes between Git tree requests.
    async with httpx2.AsyncClient(
        base_url="https://api.github.com/",
        limits=httpx2.Limits(max_keepalive_connections=0),
        timeout=30,
    ) as client:
        skill = await Skill.from_git(
            GitSource.github(client, "openai/skills"),
            ref=REVISION,
            subpath="skills/.curated/define-goal",
        )
    print("Imported skill:", skill.name, skill.revision)

    # Only the Markdown reader is available. The agent cannot create or update goals.
    agent = Agent(
        name="Goal editor",
        skills=[skill],
        model=model,
        model_settings=ModelSettings(store=False),
    )
    result = await Runner.run(
        agent,
        "Help me define a measurable goal for reducing checkout latency. "
        "Our p95 is 480 ms and we want it below 250 ms on the same benchmark. "
        "Only draft the goal in one sentence. Do not create a goal or change any files.",
        run_config=RunConfig(tracing_disabled=True),
        max_turns=3,
    )
    if not any(
        isinstance(item, ToolCallOutputItem) and item.output == skill.markdown
        for item in result.new_items
    ):
        raise RuntimeError("The agent did not read the imported skill.")
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
