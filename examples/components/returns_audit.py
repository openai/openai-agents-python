"""Compare local refund approvals with and without a tool observer."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from agents import Agent, RunConfig, Runner
from agents.components import Skill
from agents.decorators import tool
from agents.experimental.components import ToolAudit, ToolEvent
from examples.components.tool_audit import log_event, report_skill_read


@dataclass(frozen=True, kw_only=True)
class Refund:
    amount: int
    currency: str
    destination: str
    operation: str


def record_refund(
    current: Refund, *, approved: Refund | None, allowed: bool, ledger: list[Refund]
) -> str:
    """Check and append on one event loop without yielding. Use a transaction in production."""
    if not allowed or approved != current:
        return "The order needs a new approval."
    if any(entry.operation == current.operation for entry in ledger):
        return "Refund already recorded."
    ledger.append(current)
    return "Recorded"


async def simulate(*, observe: bool, approve: bool) -> None:
    audit = "on" if observe else "off"
    decision = "approve" if approve else "reject"
    print(f"\nAudit {audit} - the simulated reviewer will {decision} a refund request.")
    current = Refund(amount=40, currency="USD", destination="original-card", operation="jacket-1")
    approved: Refund | None = None
    ledger: list[Refund] = []
    events: list[ToolEvent] = []

    @tool(needs_approval=True)
    async def issue_refund() -> str:
        """Record the current jacket's $40 refund in a local demonstration ledger."""
        # Resolve the current grant and order again here in an application with mutable records.
        return record_refund(current, approved=approved, allowed=True, ledger=ledger)

    policy = Skill.from_directory(Path(__file__).parent / "returns/skills/policy")
    agent = Agent(
        name="Returns",
        instructions=(
            "Read the returns policy. If the customer requested an eligible refund, "
            "call issue_refund to request approval. Respect the decision and do not retry."
        ),
        tools=[issue_refund],
        skills=[policy],
        experimental={"components": [ToolAudit(emit=events.append)] if observe else []},
    )
    config = RunConfig(tracing_disabled=True)
    result = await Runner.run(
        agent, "Refund my unworn $40 jacket delivered yesterday.", run_config=config
    )
    if result.interruptions:
        state = result.to_state()
        for request in state.get_interruptions():
            if approve and request.tool_name == "issue_refund":
                print("  Reviewer approved the $40 refund to the original card.")
                approved = current
                state.approve(request)
            else:
                print("  Reviewer rejected this request.")
                state.reject(request)
        result = await Runner.run(agent, state, run_config=config)
    else:
        print("  The model did not request an approval.")
    for event in events:
        log_event(event)
    report_skill_read(result, policy)
    print(f"  Simulated refunds recorded for this run - {len(ledger)}")
    print(
        "  Still waiting for approval."
        if result.interruptions
        else f"  Model answer - {result.final_output}"
    )


async def main() -> None:
    print("Compare the same $40 refund with and without a tool observer. No money moves.")
    for decision in (False, True):
        await simulate(observe=False, approve=decision)
        await simulate(observe=True, approve=decision)


if __name__ == "__main__":
    asyncio.run(main())
