"""Observe a skill reader and application tools during a simulated refund."""

import asyncio
from dataclasses import dataclass, field
from typing import Any

from agents import (
    Agent,
    RunConfig,
    RunContextWrapper,
    Runner,
    ToolCallOutputItem,
    ToolSearchTool,
    TResponseInputItem,
)
from agents.components import Skill
from agents.decorators import tool
from agents.experimental.components import ToolAudit, ToolEvent
from agents.run_config import CallModelData, ModelInputData


@dataclass(frozen=True)
class Refund:
    order_id: str
    amount_usd: int
    destination: str


@dataclass
class ReturnCase:
    customer: str
    preferred_channel: str
    order: Refund
    approved: Refund | None = None
    ledger: list[Refund] = field(default_factory=list)


@tool(defer_loading=True)
def lookup_order(ctx: RunContextWrapper[ReturnCase], order_id: str) -> str:
    """Look up the customer's purchase and delivery date."""
    order = ctx.context.order
    if order_id != order.order_id:
        return "Order not found."
    return f"Jacket, USD {order.amount_usd}, delivered yesterday, paid by card."


@tool
def search_policies(keyword: str) -> str:
    """Find store policy excerpts by keyword, such as refund or exchange."""
    policies = [
        "Refunds require approval and go to the original payment method.",
        "Size exchanges are free while the replacement is in stock.",
    ]
    return "\n".join(text for text in policies if keyword.lower() in text.lower()) or "No match."


@tool(needs_approval=True)
async def issue_refund(ctx: RunContextWrapper[ReturnCase]) -> str:
    """Submit the current order for internal approval and record a simulated refund."""
    case = ctx.context
    if case.order != case.approved:
        return "This order needs a new approval."
    # Keep this check and append on one event loop. Use a transaction for a durable ledger.
    if case.order in case.ledger:
        return "Refund already recorded."
    case.ledger.append(case.order)
    return "Recorded"


HISTORY: list[TResponseInputItem] = [
    {"role": "user", "content": "I have a question about a jacket I bought from your store."},
    {"role": "assistant", "content": "What is the order ID, and have you worn the jacket?"},
    {"role": "user", "content": "My order ID is R7. The jacket is unworn."},
    {"role": "assistant", "content": "Thanks. How can I help with the jacket?"},
]


def compact_history(data: CallModelData[Any]) -> ModelInputData:
    request = data.model_data
    # Replace only the exchange covered by this summary. Keep later tool pairs intact.
    if request.input[: len(HISTORY)] == HISTORY:
        summary: TResponseInputItem = {"role": "user", "content": "Order R7 is an unworn jacket."}
        request.input = [summary, *request.input[len(HISTORY) :]]
    return request


def audit(event: ToolEvent) -> None:
    action = "Started" if event.phase == "start" else "Finished"
    print(f"  {action} {event.tool_name}")


async def process_return(agent: Agent[ReturnCase], case: ReturnCase) -> None:
    print(f"{case.customer} wants a refund for order {case.order.order_id}.")
    print("A summary replaces the earlier conversation. Watch the skill and order tools below.")
    config = RunConfig(call_model_input_filter=compact_history)
    result = await Runner.run(
        agent,
        [*HISTORY, {"role": "user", "content": "Please submit that order for a refund now."}],
        context=case,
        run_config=config,
    )
    if result.interruptions:
        state = result.to_state()
        # Simulate a reviewer who has authorized only this exact refund.
        authorized = Refund(order_id="R7", amount_usd=30, destination="original-card")
        for request in state.get_interruptions():
            if request.tool_name == "issue_refund" and case.order == authorized:
                case.approved = authorized
                print("  The reviewer approved a simulated $30 refund to the original card.")
                state.approve(request)
            else:
                print("  The reviewer rejected this request.")
                state.reject(request)
        result = await Runner.run(agent, state, run_config=config)
    else:
        print("  The model did not request approval.")
    for skill in agent.skills:
        if any(
            isinstance(item, ToolCallOutputItem) and item.output == skill.markdown
            for item in result.new_items
        ):
            print(f"Skill LOADED - read_skill returned the {skill.name} procedure.")
        else:
            print(f"Skill NOT LOADED - no tool returned the {skill.name} procedure.")
    print(
        "Still waiting for approval."
        if result.interruptions
        else f"Model answer - {result.final_output}"
    )
    print(f"Simulated refunds recorded - {len(case.ledger)}. No money or messages were sent.")


async def main() -> None:
    # The application loads the signed-in customer's preferences and current order.
    case = ReturnCase(
        customer="Sam",
        preferred_channel="text",
        order=Refund(order_id="R7", amount_usd=30, destination="original-card"),
    )
    # The skill explains the process. The application enforces approval in the refund tool.
    returns = Skill(
        "returns",
        description="Review a customer return and submit an eligible refund.",
        markdown=(
            "Use tool search to find the order lookup. Check the refund policy with keyword "
            "'refund'. An unworn jacket is eligible within 30 days of delivery. "
            "Explain eligibility and call issue_refund to request internal approval. "
            "Respect the reviewer's decision."
        ),
    )
    agent = Agent[ReturnCase](
        name="Returns",
        instructions=(
            f"Help {case.customer} using the returns skill. Mention their preferred contact "
            f"channel ({case.preferred_channel}). This is a simulation. No money or messages move."
        ),
        skills=[returns],
        tools=[ToolSearchTool(), lookup_order, search_policies, issue_refund],
        experimental={"components": [ToolAudit(emit=audit)]},
    )
    await process_return(agent, case)


if __name__ == "__main__":
    asyncio.run(main())
