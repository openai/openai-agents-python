"""Expose an application's inventory service as an ordinary function tool."""

from collections.abc import Awaitable, Callable
from typing import TypeVar

from agents import RunContextWrapper
from agents.decorators import tool
from agents.plugins import Plugin

TContext = TypeVar("TContext")


def warehouse_lookup(
    read_stock: Callable[[TContext, str], Awaitable[dict[str, int] | str]],
) -> Plugin:
    """Use the host's authenticated inventory reader."""

    @tool(failure_error_function=None)
    async def lookup_stock(ctx: RunContextWrapper[TContext], sku: str) -> dict[str, int] | str:
        """Look up the number of units available for a product code."""
        return await read_stock(ctx.context, sku)

    return Plugin(name="warehouse-lookup", version="0.1.0", api_version=1, tools=(lookup_stock,))
