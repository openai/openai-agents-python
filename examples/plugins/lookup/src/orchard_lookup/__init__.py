"""An ordinary SDK tool. This package has no cache or plugin dependency."""

from typing import Protocol

from agents import RunContextWrapper
from agents.decorators import tool


class Catalog(Protocol):
    async def read(self, sku: str) -> str: ...


@tool(failure_error_function=None)
async def lookup(ctx: RunContextWrapper[Catalog], sku: str) -> str:
    """Find an item in the caller's catalog."""
    return await ctx.context.read(sku)
