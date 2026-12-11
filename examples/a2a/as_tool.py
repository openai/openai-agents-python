"""Let a shop assistant ask a remote agent whether an order can be filled."""

import asyncio
from typing import Literal

from agents import Agent, RunConfig, Runner
from agents.decorators import tool
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.client import check_stock
from examples.a2a.connection import connect_over_http, warehouse


async def main() -> None:
    async with warehouse(use_http=connect_over_http()) as client:

        @tool(failure_error_function=None)
        async def can_fill_order(product: Literal["blue mugs", "green mugs"], quantity: int) -> str:
            """Check whether the warehouse has enough stock for an order."""
            if quantity < 1:
                raise ValueError("Quantity must be positive")
            available = await check_stock(client, product)
            # Only the decision leaves this tool.
            return "In stock" if available >= quantity else "Insufficient stock"

        for quantity in (2, 3):
            args = {"product": "green mugs", "quantity": quantity}
            model = ScriptedModel([[function_call("can_fill_order", args, call_id="order")]])
            agent = Agent(
                name="Shop assistant",
                model=model,
                tools=[can_fill_order],
                tool_use_behavior="stop_on_first_tool",
            )
            result = await Runner.run(
                agent,
                f"Can I order {quantity} green mugs?",
                run_config=RunConfig(tracing_disabled=True),
            )
            print(quantity, "green mugs -", result.final_output)


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
