"""Reuse authorized reads of the same function tool."""

from __future__ import annotations

import math
from collections import OrderedDict
from collections.abc import Callable, Hashable
from copy import deepcopy
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import TypeVar

from agents.plugins import (
    Plugin,
    PluginContext,
    PluginError,
    ToolInvocation,
    ToolNext,
)

__all__ = ["ReadScope", "cache_reads"]
__version__ = "0.2.0"

T = TypeVar("T")


@dataclass(frozen=True, repr=False)
class ReadScope:
    """Identify the callers who may share one cached value."""

    tenant: str
    permission: str

    def __post_init__(self) -> None:
        if not self.tenant.strip() or not self.permission.strip():
            raise ValueError("A read scope requires a tenant and a permission.")


_Key = tuple[Hashable, ReadScope, str]


@dataclass(frozen=True, repr=False)
class _Entry:
    expires: float
    value: object


def cache_reads(
    scope: Callable[[PluginContext[T], ToolInvocation], ReadScope | None],
    *,
    ttl_seconds: float = 60,
    max_entries: int = 128,
) -> Plugin[T]:
    """Cache a deep copy of each raw return value for callers with the same scope.

    Key each visit from the same authenticated account the supplier used.
    Avoid a ContextVar that a formatter can set to its own login. Include
    the user if the price is personal, and any revision the service reads.
    Returning None runs the body without consulting or updating the cache.
    Leave the tool uncached if its body must authorize or audit every visit,
    or if it returns a raw value you may not retain after validation fails.

    A miss reads the backend even if someone else is reading the same key.
    The cache checks the scope again before returning a cacheable result.
    If it differs, the answer is withheld. The backend may have billed the read.
    """
    if not math.isfinite(ttl_seconds) or ttl_seconds <= 0 or max_entries < 1:
        raise ValueError("Set a finite positive ttl_seconds and at least one cache entry.")

    entries: OrderedDict[_Key, _Entry] = OrderedDict()
    lock = Lock()

    async def lookup(ctx: PluginContext[T], call: ToolInvocation, next_: ToolNext) -> object:
        reader = scope(ctx, call)
        if reader is None:
            return await next_()
        key = (call.tool_key, reader, call.arguments)
        with lock:
            entry = entries.get(key)
            if entry is not None and monotonic() < entry.expires:
                entries.move_to_end(key)
            else:
                entry = None
        if entry is not None:
            value = deepcopy(entry.value)
        else:
            value = await next_()
            snapshot = deepcopy(value)
        if scope(ctx, call) != reader:
            raise PluginError("The read scope changed during the lookup.")
        if entry is None:
            with lock:
                entries[key] = _Entry(monotonic() + ttl_seconds, snapshot)
                entries.move_to_end(key)
                if len(entries) > max_entries:
                    entries.popitem(last=False)
        return value

    return Plugin(name="openai.tool-cache", version=__version__, around_handler=lookup)
