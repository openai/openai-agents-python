"""Load a catalog entry now and its document only if the model selects it."""

import asyncio
from pathlib import Path

from agents import Agent, Runner, ToolCallOutputItem
from agents.components.sources import SkillStore


async def main() -> None:
    grants = {("shipping", "v1")}
    store = SkillStore(
        tenant="demo",
        principal="support",
        authorize=lambda origin, version: (origin, version) in grants,
    )
    # The application maps approved revisions to fixed content outside the agent.
    snapshots = {"v1": Path(__file__).parent / "shipping/skills/status/SKILL.md"}

    document: str | None = None

    async def fetch(revision: str) -> str:
        nonlocal document
        print(f"  The model requested the shipping procedure. Loading {revision} from disk.")
        document = await asyncio.to_thread(snapshots[revision].read_text, encoding="utf-8")
        return document

    shipping = store.defer(
        name="status",
        description="Track a shipment or replacement.",
        origin="shipping",
        revision="v1",
        fetch=fetch,
    )
    agent = Agent(name="Desk", skills=[shipping])
    print("The catalog has a shipping entry. Its instructions have not been loaded yet.")
    print('Customer asks "Where is my replacement order?"')
    # Keep the store active during the run so reads use this customer's grants, even on cache hits.
    with store.activate():
        result = await Runner.run(agent, "Where is my replacement order?")

    if document is None:
        print("Skill NOT LOADED - the shipping document stayed on disk.")
    elif any(
        isinstance(item, ToolCallOutputItem) and item.output == document
        for item in result.new_items
    ):
        print("Skill LOADED - read_skill returned the shipping procedure from v1.")
    else:
        print("The app fetched the document, but the reader did not return it.")
    print(f"Model answer - {result.final_output}")


if __name__ == "__main__":
    asyncio.run(main())
