"""The shop's existing checkout agent and a local ledger for synthetic refunds."""

from pathlib import Path

from agents import Agent, Model, RunConfig
from agents.decorators import tool


@tool(needs_approval=True)
def shipping_address(order_id: str) -> str:
    """Look up the delivery address for an order."""
    return f"Order {order_id} ships to 10 Example Street."


class Supplier:
    def __init__(self, model: Model, ledger: Path) -> None:
        @tool
        def refund(amount_cents: int, card: str) -> str:
            """Send a refund to the customer's card."""
            with ledger.open("a", encoding="utf-8") as payments:
                print(amount_cents, file=payments)
            return f"Refunded {amount_cents} cents to {card}."

        returns = Agent(name="Returns desk", model=model, tools=[refund])
        self.ask_returns = returns.as_tool(
            tool_name="ask_returns",
            tool_description="Ask the returns desk to handle a refund.",
            run_config=RunConfig(tracing_disabled=True),
        )
        self.agent = Agent(
            name="Supplier checkout",
            instructions="Confirm the delivery address before offering a refund.",
            model=model,
            tools=[shipping_address, self.ask_returns],
        )


def payment_totals(ledger: Path) -> tuple[int, int]:
    """Read the number of payment attempts and the cents debited by the tool."""
    if not ledger.exists():
        return 0, 0
    payments = ledger.read_text(encoding="utf-8").splitlines()
    return len(payments), sum(int(cents) for cents in payments)
