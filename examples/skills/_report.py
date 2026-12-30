"""Use standard agent hooks and results to distinguish attempts from returned text."""

from typing import Any

from agents import AgentHooks, RunResult, Skill, ToolCallOutputItem


class AuditHooks(AgentHooks[Any]):
    async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
        print(f"  Started {tool.name}")

    async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: object) -> None:
        print(f"  Finished {tool.name}")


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


def report_refund(result: RunResult, *, recorded: bool) -> None:
    """Report the ledger outcome separately from any further approval requests."""
    if recorded:
        print("Simulated refund approved and recorded.")
    else:
        print("No simulated refund recorded.")
    if result.interruptions:
        print("Still waiting for approval.")
