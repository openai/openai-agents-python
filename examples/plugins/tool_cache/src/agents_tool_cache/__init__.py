"""An opt-in cache for read-only function tools."""

from __future__ import annotations

import asyncio
import math
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import TypeVar

from agents import FunctionTool, Plugin, PluginContext, PluginToolCall, ToolOutcome

__all__ = ["ReadScope", "cache_reads"]

T = TypeVar("T")
_Key = tuple[int, str, str, str]


@dataclass(frozen=True, repr=False)
class ReadScope:
    """Identify a trusted tool and the callers who may share its result."""

    tool: FunctionTool
    tenant: str
    permission: str

    def __post_init__(self) -> None:
        if not self.tenant.strip() or not self.permission.strip():
            raise ValueError("A read scope requires a tenant and permission.")

    def _key(self, call: PluginToolCall) -> _Key:
        return (id(self.tool), self.tenant, self.permission, call.arguments)


@dataclass(frozen=True, repr=False)
class _Entry:
    # Retain the tool while its object ID is part of the key.
    tool: FunctionTool
    expires: float
    output: str


def cache_reads(
    scope: Callable[[PluginContext[T], PluginToolCall], ReadScope | None],
    *,
    ttl_seconds: float = 60,
    max_entries: int = 128,
) -> Plugin[T]:
    """Cache successful text reads across runs that share this plugin instance.

    Return a ReadScope from live application policy for each eligible call. Return
    None to run the tool normally. The cache checks the policy after waiting for
    another reader and before saving a result.
    """
    if not math.isfinite(ttl_seconds) or ttl_seconds <= 0 or max_entries < 1:
        raise ValueError("Set a finite positive ttl_seconds and at least one cache entry.")

    entries: OrderedDict[_Key, _Entry] = OrderedDict()
    pending: dict[_Key, Future[None]] = {}
    lock = Lock()

    async def wrap_tool(
        ctx: PluginContext[T],
        call: PluginToolCall,
        call_next: Callable[[], Awaitable[ToolOutcome]],
    ) -> ToolOutcome:
        while True:
            grant = scope(ctx, call)
            if grant is None or not call.matches(grant.tool):
                return await call_next()

            key = grant._key(call)
            with lock:
                entry = entries.get(key)
                if entry is not None and monotonic() < entry.expires:
                    entries.move_to_end(key)
                    return ToolOutcome(output=entry.output)
                active = pending.get(key)
                if active is None:
                    pending[key] = Future()
                    break

            # Share only the completion signal. Each waiter checks its own current scope.
            await asyncio.shield(asyncio.wrap_future(active))

        try:
            result = await call_next()
            if not result.is_error and type(result.output) is str:
                # A scope can change while the backend read is in progress.
                current = scope(ctx, call)
                if current is None or current._key(call) != key:
                    return result
                with lock:
                    entries[key] = _Entry(grant.tool, monotonic() + ttl_seconds, result.output)
                    entries.move_to_end(key)
                    if len(entries) > max_entries:
                        entries.popitem(last=False)
            return result
        finally:
            with lock:
                done = pending.pop(key)
            done.set_result(None)

    return Plugin(
        name="openai.tool-cache", version="0.1.0.post1", api_version=1, wrap_tool=wrap_tool
    )
