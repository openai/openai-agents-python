"""Run explicitly against the installed wheels with Python's standard test runner."""

import asyncio
import unittest
from dataclasses import replace

from agents_read_cache import CacheScope, read_cache
from app import NORTH, SOUTH, Inventory, User, build_agents, is_stock, read
from warehouse_lookup import warehouse_lookup

from agents import Agent, RunConfig, Runner, UserError
from agents.decorators import tool
from agents.plugins import ToolCall, ToolResult, install_plugins
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


def setUpModule() -> None:
    set_trace_provider(DefaultTraceProvider())


class RunnerChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.store = Inventory()
        self.cached, self.uncached = build_agents(self.store)

    async def test_recheck_hits_isolate_tenants_and_deny_warm_reads(self) -> None:
        first = await read(self.cached, NORTH, "first")
        self.assertEqual(first, {"available": 7})
        assert isinstance(first, dict)
        first["available"] = 0
        hit = await read(self.cached, NORTH, "repeat")
        self.assertEqual(hit, {"available": 7})
        assert isinstance(hit, dict)
        hit["available"] = 99
        self.assertEqual(await read(self.cached, NORTH, "again"), {"available": 7})
        self.assertEqual((self.store.checks, self.store.backend_reads), (3, 1))

        self.assertEqual(await read(self.cached, SOUTH, "other"), {"available": 19})
        del self.store.permissions[NORTH]
        self.assertEqual(await read(self.cached, NORTH, "denied"), "Access denied.")
        self.assertEqual(await read(self.cached, NORTH, "cold", "cup"), "Access denied.")
        self.assertEqual((self.store.checks, self.store.backend_reads), (6, 2))

    async def test_app_keeps_authority_after_cache_removal(self) -> None:
        self.assertEqual(await read(self.cached, NORTH, "warm"), {"available": 7})
        self.store.stock["north", "mug"] = 2
        self.assertEqual(await read(self.uncached, NORTH, "fresh"), {"available": 2})
        self.store.stock["north", "mug"] = 1
        self.assertEqual(await read(self.uncached, NORTH, "later"), {"available": 1})
        del self.store.permissions[NORTH]
        with self.assertRaisesRegex(UserError, "Access denied"):
            await read(self.uncached, NORTH, "revoked")
        self.assertEqual((self.store.checks, self.store.backend_reads), (1, 3))

    async def test_principal_policy_and_arguments_partition_reads(self) -> None:
        other = User("north", "sam")
        self.store.permissions[other] = "v1"
        self.assertEqual(await read(self.cached, NORTH, "lee"), {"available": 7})
        self.store.stock["north", "mug"] = 4
        self.assertEqual(await read(self.cached, other, "sam"), {"available": 4})
        self.store.permissions[other] = "v2"
        self.store.stock["north", "mug"] = 3
        self.assertEqual(await read(self.cached, other, "updated"), {"available": 3})
        self.assertEqual(await read(self.cached, other, "missing", "cup"), "Product unavailable.")
        self.store.stock["north", "cup"] = 0
        self.assertEqual(await read(self.cached, other, "retry", "cup"), {"available": 0})
        self.assertEqual(await read(self.cached, other, "hit", "cup"), {"available": 0})
        self.assertEqual((self.store.checks, self.store.backend_reads), (6, 5))

    async def test_warm_cache_cannot_grant_tool_approval(self) -> None:
        @tool(needs_approval=True)
        async def count() -> dict[str, int] | str:
            """Read the stock count."""
            return await self.store.read_stock(NORTH, "mug")

        cache = read_cache(
            tools={(None, "count")}, authorize=self.store.authorize, is_success=is_stock
        )
        model = ScriptedModel([[function_call("count", {}, call_id=i)] for i in ("one", "two")])
        original = Agent[User](
            name="Inventory", tools=[count], model=model, tool_use_behavior="stop_on_first_tool"
        )
        agent = install_plugins(original, cache)
        config = RunConfig(tracing_disabled=True)
        first = await Runner.run(agent, "Read.", context=NORTH, run_config=config)
        state = first.to_state()
        state.approve(first.interruptions[0])
        await Runner.run(agent, state, run_config=config)
        self.assertEqual((self.store.checks, self.store.backend_reads), (1, 1))

        second = await Runner.run(agent, "Repeat.", context=NORTH, run_config=config)
        self.assertEqual(len(second.interruptions), 1)
        self.assertEqual((self.store.checks, self.store.backend_reads), (1, 1))
        state = second.to_state()
        state.approve(second.interruptions[0])
        await Runner.run(agent, state, run_config=config)
        self.assertEqual((self.store.checks, self.store.backend_reads), (2, 1))

    def test_tool_schema_exposes_only_sku(self) -> None:
        (lookup,) = warehouse_lookup(self.store.read_stock).tools
        self.assertEqual(set(lookup.params_json_schema["properties"]), {"sku"})


class CacheChecks(unittest.IsolatedAsyncioTestCase):
    # Exercise the public wrapper directly to control suspension and explicit error results.
    def setUp(self) -> None:
        self.store = Inventory()
        self.call = ToolCall(
            name="lookup_stock",
            arguments='{"sku":"mug"}',
            context=NORTH,
            agent_name="Inventory",
            call_id="first",
        )

    def test_reject_wildcards_and_unbounded_configuration(self) -> None:
        with self.assertRaises(ValueError):
            read_cache(tools={(None, "*")}, authorize=self.store.authorize, is_success=is_stock)
        with self.assertRaises(ValueError):
            read_cache(
                tools={(None, "lookup_stock")},
                authorize=self.store.authorize,
                is_success=is_stock,
                max_entries=0,
            )

    async def test_exact_selection_identity_and_eviction(self) -> None:
        tools = {(None, "lookup_stock"), ("west", "lookup_stock"), (None, "count")}
        wrap = read_cache(
            tools=tools, authorize=self.store.authorize, is_success=is_stock, max_entries=2
        ).wrap_tool
        assert wrap is not None
        calls = 0

        async def backend() -> ToolResult:
            nonlocal calls
            calls += 1
            return ToolResult(value={"available": calls})

        west = replace(self.call, namespace="west")
        other = replace(self.call, namespace="other")
        for call, expected in (
            (self.call, 1),
            (west, 2),
            (self.call, 1),
            (replace(self.call, name="count"), 3),
            (west, 4),
            (replace(west, agent_name="Other"), 5),
            (other, 6),
            (other, 7),
        ):
            self.assertEqual((await wrap(call, backend)).value, {"available": expected})
        self.assertEqual(self.store.checks, 6)

    async def test_errors_and_exceptions_do_not_poison_retries(self) -> None:
        wrap = read_cache(
            tools={(None, "lookup_stock")}, authorize=self.store.authorize, is_success=is_stock
        ).wrap_tool
        assert wrap is not None
        attempts = 0

        async def backend() -> ToolResult:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("Unavailable")
            return ToolResult(value={"available": attempts}, is_error=attempts == 2)

        with self.assertRaisesRegex(RuntimeError, "Unavailable"):
            await wrap(self.call, backend)
        self.assertTrue((await wrap(self.call, backend)).is_error)
        self.assertEqual((await wrap(self.call, backend)).value, {"available": 3})
        self.assertEqual((await wrap(self.call, backend)).value, {"available": 3})

    async def test_same_key_waiters_recheck_access_before_using_the_result(self) -> None:
        await self.check_waiter(revoke=False)
        await self.check_waiter(revoke=True)

    async def check_waiter(self, *, revoke: bool) -> None:
        started = asyncio.Event()
        waiting = asyncio.Event()

        async def authorize(call: ToolCall) -> CacheScope | None:
            if call.call_id == "waiting":
                await started.wait()
                waiting.set()
            return await self.store.authorize(call)

        async def backend() -> ToolResult:
            started.set()
            await waiting.wait()
            if revoke:
                del self.store.permissions[NORTH]
            return ToolResult(value={"available": 7})

        async def unexpected() -> ToolResult:
            self.fail("The second caller must not reach the backend.")

        wrap = read_cache(
            tools={(None, "lookup_stock")}, authorize=authorize, is_success=is_stock
        ).wrap_tool
        assert wrap is not None
        first, second = await asyncio.gather(
            wrap(self.call, backend),
            wrap(replace(self.call, call_id="waiting"), unexpected),
        )
        self.assertEqual(first.value, {"available": 7})
        self.assertEqual(second.is_error, revoke)
        self.assertEqual(second.value, "Access denied." if revoke else {"available": 7})


if __name__ == "__main__":
    unittest.main()
