"""Load a catalog entry now and its document only if the model selects it."""

import asyncio
from pathlib import Path

from agents import Agent, ModelSettings, RunConfig, Runner
from agents.components.sources import SkillStore
from examples.components import live_model


async def main() -> None:
    model = live_model()
    grants = {("shipping", "v1")}
    store = SkillStore(
        tenant="demo",
        principal="support",
        authorize=lambda origin, version: (origin, version) in grants,
    )
    # The application maps approved revisions to fixed content outside the agent.
    snapshots = {"v1": Path(__file__).parent / "shipping/skills/status/SKILL.md"}

    async def fetch(revision: str) -> str:
        print(f"Reading shipping procedure {revision}")
        return await asyncio.to_thread(snapshots[revision].read_text, encoding="utf-8")

    shipping = store.defer(
        name="status",
        description="Track a shipment or replacement.",
        origin="shipping",
        revision="v1",
        fetch=fetch,
    )
    agent = Agent(
        name="Desk", skills=[shipping], model=model, model_settings=ModelSettings(store=False)
    )
    with store.activate():
        result = await Runner.run(
            agent, "Where is my replacement order?", run_config=RunConfig(tracing_disabled=True)
        )
        print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
