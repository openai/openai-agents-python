"""Observe the same procedure as a direct skill and as part of a plugin."""

import asyncio

from agents import Agent, Plugin, Runner, RunResult, Skill, ToolCallOutputItem, trace
from agents.components import ToolAudit, ToolEvent
from examples.components import ASSETS


def log_event(event: ToolEvent) -> None:
    action = "Started" if event.phase == "start" else "Finished"
    print(f"  {action} {event.tool_name} (call ...{event.call_id[-6:]})")


def report_skill_read(result: RunResult, skill: Skill) -> None:
    """Check for the complete document before any package or script metadata."""
    if any(
        isinstance(item, ToolCallOutputItem)
        and isinstance(item.output, str)
        and item.output.startswith(skill.markdown)
        for item in result.new_items
    ):
        print(f"  Skill LOADED - read_skill returned the full {skill.name} procedure.")
    else:
        print(f"  Skill NOT LOADED - no tool returned the {skill.name} procedure.")


async def main() -> None:
    policy = Skill.from_directory(ASSETS / "plugins/returns/skills/policy")
    # ToolAudit reports calls. We inspect the returned text separately because a read can fail.
    direct = Agent(
        name="Direct",
        skills=[policy],
        experimental={"components": [ToolAudit(emit=log_event)]},
    )
    # The clone keeps the observer. Only the source of the procedure changes.
    packaged = direct.clone(
        name="Packaged", skills=[], plugins=[Plugin("returns", skills=(policy,))]
    )

    question = "Can I return an unworn jacket delivered yesterday?"
    print(f'Customer asks "{question}"')
    print("Matching call IDs pair the start and end of each tool invocation.")
    with trace("Audit direct and plugin skills"):
        for agent, source in ((direct, "a direct skill"), (packaged, "the returns plugin")):
            print(f"\nPolicy available from {source}")
            result = await Runner.run(agent, question)
            report_skill_read(result, policy)
            print(f"  Model answer - {result.final_output}")


if __name__ == "__main__":
    asyncio.run(main())
