"""Connect a record store to an agent."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TypeVar

from agents import Plugin, RunContextWrapper
from agents.decorators import tool

T = TypeVar("T")


def record_lookup(read: Callable[[T, str], Awaitable[str]]) -> Plugin[T]:
    """Ask for approval before looking up a record with the app's current identity."""

    @tool(needs_approval=True, failure_error_function=None)
    async def lookup(ctx: RunContextWrapper[T], key: str) -> str:
        """Read the record identified by key."""
        return await read(ctx.context, key)

    return Plugin(name="example.lookup", version="1.0.0.post1", api_version=1, tools=[lookup])
