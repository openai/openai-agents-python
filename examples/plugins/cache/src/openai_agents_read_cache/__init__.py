"""A bounded, in-memory cache for one app event loop."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from importlib.metadata import version
from weakref import WeakValueDictionary

from agents import FunctionTool
from agents.plugins import Plugin, PluginContext, ToolCall, ToolResult


@dataclass(frozen=True)
class ReadScope:
    """App-issued identifiers for callers entitled to the same result."""

    tenant: str
    permission: str
    revision: str

    def __post_init__(self) -> None:
        if not self.tenant or not self.permission or not self.revision:
            raise ValueError("A read scope requires tenant, permission and revision")


def read_cache(
    select: Callable[[PluginContext, ToolCall], ReadScope | None],
    is_success: Callable[[str], bool],
    *,
    max_entries: int = 128,
) -> Plugin:
    """Reuse successful text reads for the same tool, scope and exact argument string.

    Return None from select to bypass caching. Enforce authorization in app guardrails.
    Change the scope revision when data or policy changes.
    """
    if max_entries < 1:
        raise ValueError("max_entries must be positive")

    key_type = tuple[ReadScope, str, int, str | None, str, str]
    entries: dict[key_type, tuple[FunctionTool, str]] = {}
    locks: WeakValueDictionary[key_type, asyncio.Lock] = WeakValueDictionary()

    async def wrap(
        ctx: PluginContext, call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]
    ) -> ToolResult:
        scope = select(ctx, call)
        if scope is None:
            return await call_next()

        key = (scope, ctx.agent_name, id(call.tool), call.namespace, call.name, call.arguments)
        # Only overlapping calls share a lock. Other keys proceed independently.
        async with locks.setdefault(key, asyncio.Lock()):
            if key in entries:
                # Retain the tool so Python cannot reuse its ID while the entry exists.
                return ToolResult(output=entries[key][1])

            result = await call_next()
            if not result.is_error and isinstance(result.output, str) and is_success(result.output):
                if len(entries) >= max_entries:
                    del entries[next(iter(entries))]
                entries[key] = (call.tool, result.output)
            return result

    return Plugin(
        name="openai.read-cache",
        version=version("openai-agents-read-cache"),
        api_version=1,
        wrap_tool=wrap,
    )
