"""Run a synthetic inventory lookup with two independently installed plugins."""

import asyncio
from dataclasses import dataclass
from typing import cast

from agents_read_cache import CacheScope, read_cache
from warehouse_lookup import warehouse_lookup

from agents import Agent, RunConfig, Runner, ToolCallOutputItem
from agents.plugins import ToolCall, install_plugins
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


@dataclass(frozen=True)
class User:
    tenant: str
    principal: str


NORTH = User("north", "lee")
SOUTH = User("south", "lee")


class Inventory:
    def __init__(self) -> None:
        self.permissions = {NORTH: "v1", SOUTH: "v1"}
        self.stock = {("north", "mug"): 7, ("south", "mug"): 19}
        self.checks = 0
        self.backend_reads = 0

    async def authorize(self, call: ToolCall) -> CacheScope | None:
        self.checks += 1
        user = call.context
        policy = self.permissions.get(user)
        if policy is None:
            return None
        return CacheScope(user.tenant, user.principal, policy)

    async def read_stock(self, user: User, sku: str) -> dict[str, int] | str:
        # Enforce the same policy even when the application removes the cache.
        if user not in self.permissions:
            raise PermissionError("Access denied.")
        self.backend_reads += 1
        count = self.stock.get((user.tenant, sku))
        if count is None:
            return "Product unavailable."
        return {"available": count}


def is_stock(value: object) -> bool:
    return (
        isinstance(value, dict)
        and value.keys() == {"available"}
        and type(value["available"]) is int
        and value["available"] >= 0
    )


def build_agents(inventory: Inventory) -> tuple[Agent[User], Agent[User]]:
    original = Agent[User](name="Inventory", tool_use_behavior="stop_on_first_tool")
    cache = read_cache(
        tools={(None, "lookup_stock")},
        authorize=inventory.authorize,
        is_success=is_stock,
    )
    with_cache = install_plugins(original, cache)
    lookup = warehouse_lookup(inventory.read_stock)
    cached = install_plugins(with_cache, lookup)
    uncached = install_plugins(original, lookup)
    return cached, uncached


async def read(
    agent: Agent[User], user: User, call_id: str, sku: str = "mug"
) -> dict[str, int] | str:
    model = ScriptedModel([[function_call("lookup_stock", {"sku": sku}, call_id=call_id)]])
    result = await Runner.run(
        agent,
        "Check stock.",
        context=user,
        run_config=RunConfig(model=model, tracing_disabled=True),
    )
    (output,) = [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)]
    return cast(dict[str, int] | str, output)


async def main() -> None:
    inventory = Inventory()
    cached, uncached = build_agents(inventory)
    print("First read", await read(cached, NORTH, "first"))
    print("Repeat", await read(cached, NORTH, "repeat"))
    print(f"{inventory.checks} authorization checks, {inventory.backend_reads} backend read")
    print("Other tenant", await read(cached, SOUTH, "other"))
    del inventory.permissions[NORTH]
    print("After revocation", await read(cached, NORTH, "revoked"))
    print(f"{inventory.checks} authorization checks, {inventory.backend_reads} backend reads")
    inventory.stock["south", "mug"] = 21
    print("Cache removed", await read(uncached, SOUTH, "fresh"))


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
