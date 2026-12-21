"""Cache explicitly selected read tools within an application-defined access scope."""

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from agents.plugins import Plugin, ToolCall, ToolResult


@dataclass(frozen=True)
class CacheScope:
    """Identify the caller and the policy under which this read was authorized."""

    tenant: str
    principal: str
    policy_version: str


_Key = tuple[CacheScope, str, str | None, str, str]


def read_cache(
    *,
    tools: Collection[tuple[str | None, str]],
    authorize: Callable[[ToolCall], Awaitable[CacheScope | None]],
    is_success: Callable[[Any], bool],
    max_entries: int = 128,
) -> Plugin:
    """Cache successful reads for one event loop. Return None from authorize to deny."""
    selected = frozenset(tools)
    if not selected or any(
        not name or "*" in name or "*" in (namespace or "") for namespace, name in selected
    ):
        raise ValueError("Specify explicit (namespace, name) pairs without wildcards.")
    if max_entries < 1:
        raise ValueError("max_entries must be positive.")

    entries: OrderedDict[_Key, Any] = OrderedDict()
    pending: dict[_Key, asyncio.Event] = {}

    async def wrap_tool(
        call: ToolCall, call_next: Callable[[], Awaitable[ToolResult]]
    ) -> ToolResult:
        if (call.namespace, call.name) not in selected:
            return await call_next()

        while True:
            scope = await authorize(call)
            if not isinstance(scope, CacheScope) or not all(
                (scope.tenant, scope.principal, scope.policy_version)
            ):
                return ToolResult(value="Access denied.", is_error=True)

            key = (scope, call.agent_name, call.namespace, call.name, call.arguments)
            if key in entries:
                entries.move_to_end(key)
                return ToolResult(value=deepcopy(entries[key]))
            if key not in pending:
                break
            # Permission or scope may change while another caller reads the backend.
            await pending[key].wait()

        pending[key] = asyncio.Event()
        try:
            result = await call_next()
            if not result.is_error and is_success(result.value):
                entries[key] = deepcopy(result.value)
                if len(entries) > max_entries:
                    entries.popitem(last=False)
            return result
        finally:
            pending.pop(key).set()

    return Plugin(name="read-cache", version="0.1.0", api_version=1, wrap_tool=wrap_tool)
