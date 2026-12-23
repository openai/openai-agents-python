"""Compare discovery modes for a plugin and a direct skill with the same name."""

import asyncio
import json

from agents import Agent, Plugin, Runner, Skill, ToolCallOutputItem, trace
from agents.components import Skills, ToolAudit
from examples.components import ASSETS
from examples.components.tool_audit import log_event


async def main() -> None:
    # The plugin includes its policy table by default. Keep execution off even if the agent enables it.
    returns = Plugin.from_directory(ASSETS / "plugins/returns", allow_scripts=False)
    if returns.skipped:
        raise ValueError(returns.skipped)
    # Both sources publish "status". The model can choose between returns:status and shipping:status.
    shipping = Skill.from_directory(ASSETS / "skills/status", source="shipping")
    audit = ToolAudit(emit=log_event)
    full = Agent(
        name="Support",
        plugins=[returns],
        skills=[shipping],
        experimental={"components": [audit]},
    )
    # Compact shows names first. The model can still read a skill directly or list descriptions.
    # Replacing the settings replaces the component list, so include the observer again.
    compact = full.clone(experimental={"components": [Skills(catalog="compact"), audit]})
    question = "My refund for order R7 was issued to my card. How long should it take?"
    print(f'Customer asks "{question}"')
    print("Two skills share the name status. One tracks shipments and the other tracks refunds.")
    status = next(skill for skill in returns.skills if skill.name == "status")
    timing = status.resource_bytes("references/timing.md").decode()
    with trace("Compare full and compact skill catalogs"):
        for agent, heading in (
            (full, "Full catalog - names and descriptions are visible immediately"),
            (compact, "Compact catalog - the model can request descriptions with list_skills"),
        ):
            print(f"\n{heading}")
            result = await Runner.run(agent, question)
            documents = [
                item.output
                for item in result.new_items
                if isinstance(item, ToolCallOutputItem) and isinstance(item.output, str)
            ]
            sources = [
                f"{skill.source}:{skill.name}"
                for skill in (shipping, *returns.skills)
                if any(text.startswith(skill.markdown) for text in documents)
            ]
            if sources:
                print("  Skill LOADED -", ", ".join(sources))
            else:
                print("  Skill NOT LOADED - no procedure was returned.")
            # The approved table fits in a single JSON tool result. A listing alone is insufficient.
            if any(json.dumps(timing, ensure_ascii=False) in text for text in documents):
                print("  Reference LOADED - the reader returned the store's refund times.")
            else:
                print("  Reference MISSING - do not quote this estimate to the customer.")
            print(f"  Model answer - {result.final_output}")

    # The app can always display the approved wording directly from the trusted package.
    print("\nCustomer guidance from the store's reference")
    print(timing.strip())


if __name__ == "__main__":
    asyncio.run(main())
