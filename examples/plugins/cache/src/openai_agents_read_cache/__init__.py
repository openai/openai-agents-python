"""A bounded read cache for trusted function tools on one event loop."""

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from importlib.metadata import version
from time import monotonic
from typing import Any
from weakref import WeakValueDictionary

from agents import FunctionTool
from agents.plugins import Plugin, ToolCall


@dataclass(frozen=True)
class Scope:
    """Application-authenticated tenant and effective access (principal, grants, revision)."""

    tenant: str
    access: str


def read_cache(
    reads: Sequence[FunctionTool],
    *,
    authorize: Callable[[ToolCall], Scope | None],
    is_success: Callable[[str], bool],
    max_entries: int = 128,
    ttl_seconds: float = 30.0,
) -> Plugin:
    """Cache only successful string results of a pure read. Return None from authorize to deny."""
    if max_entries < 1 or ttl_seconds <= 0:
        raise ValueError("Cache size and lifetime must be positive")
    # Keep the tool alive while its identity is a key. FunctionTool itself is unhashable.
    entries: OrderedDict[tuple[int, Scope, str], tuple[float, str, FunctionTool]] = OrderedDict()
    # Concurrent misses share a lock only while someone holds or waits for it.
    locks: WeakValueDictionary[tuple[int, Scope, str], asyncio.Lock] = WeakValueDictionary()

    async def wrap(call: ToolCall, call_next: Callable[[], Awaitable[Any]]) -> Any:
        if not any(call.tool is tool for tool in reads):
            return await call_next()
        scope = authorize(call)
        if scope is None or not scope.tenant or not scope.access:
            raise PermissionError("Read access denied")
        key = (id(call.tool), scope, call.arguments)
        waiting = key in locks
        async with locks.setdefault(key, asyncio.Lock()):
            if waiting and authorize(call) != scope:
                raise PermissionError("Read access changed")
            hit = entries.get(key)
            if hit is not None and monotonic() < hit[0]:
                entries.move_to_end(key)
                return hit[1]
            value = await call_next()
            if authorize(call) != scope:
                raise PermissionError("Read access changed")
            if isinstance(value, str) and is_success(value):
                entries[key] = (monotonic() + ttl_seconds, value, call.tool)
                entries.move_to_end(key)
                if len(entries) > max_entries:
                    entries.popitem(last=False)
            return value

    return Plugin(
        name="openai-agents-read-cache",
        version=version("openai-agents-read-cache"),
        api_version=1,
        wrap_tool=wrap,
    )
