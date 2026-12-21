"""Run against installed distributions, not imports from the SDK checkout."""

import asyncio
import unittest
from dataclasses import dataclass, replace

from harbor_redact import redact
from northstar_turn import turn_instruction
from openai_agents_read_cache import Scope, read_cache
from orchard_lookup import lookup

from agents import Agent, RunConfig, Runner, UserError
from agents.plugins import ModelPatch, Plugin
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


@dataclass
class Catalog:
    access: str | None = "reader"
    calls: int = 0
    value: str = "item:one"

    async def read(self, sku: str) -> str:
        self.calls += 1
        if self.value == "fail":
            raise RuntimeError("offline")
        return self.value


def config(tool=lookup):
    def authorize(call):
        access = call.context.access
        return Scope("tenant", access) if access else None

    cache = read_cache(
        [tool], authorize=authorize, is_success=lambda s: s.startswith("item:"), max_entries=1
    )
    return RunConfig(plugins=[cache], tracing_disabled=True)


def agent_for_read(tool=lookup):
    model = ScriptedModel(
        [
            [function_call("lookup", {"sku": "S1"}, call_id="first")],
            [assistant_message("done")],
        ]
    )
    return Agent(name="Shop", tools=[tool], model=model)


class Packages(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_misses_share_one_backend_read(self):
        release = asyncio.Event()
        checks = []

        class PausedCatalog(Catalog):
            async def read(self, sku):
                await release.wait()
                return await super().read(sku)

        def authorize(call):
            checks.append(call)
            if len(checks) == 2:
                release.set()
            return Scope("tenant", "reader")

        catalog = PausedCatalog()
        cache = read_cache(
            [lookup], authorize=authorize, is_success=lambda s: s.startswith("item:")
        )
        run_config = RunConfig(plugins=[cache], tracing_disabled=True)
        pair = asyncio.gather(
            *(
                Runner.run(agent_for_read(), "test", context=catalog, run_config=run_config)
                for _ in range(2)
            )
        )
        results = await asyncio.wait_for(pair, timeout=5)
        self.assertEqual(catalog.calls, 1)
        for result in results:
            self.assertIn("item:one", str(result.to_input_list()))

    async def test_owner_scope_changes_during_backend_read(self):
        class Owner(Catalog):
            def __init__(self):
                super().__init__()
                self.started = asyncio.Event()
                self.release = asyncio.Event()

            async def read(self, sku):
                self.started.set()
                await self.release.wait()
                return f"item:{self.access}"

        for changed_access in ("admin", None):
            with self.subTest(access=changed_access):
                run_config = config()
                owner = Owner()
                pending = asyncio.create_task(
                    Runner.run(agent_for_read(), "test", context=owner, run_config=run_config)
                )
                try:
                    await asyncio.wait_for(owner.started.wait(), timeout=5)
                    owner.access = changed_access
                    owner.release.set()
                    with self.assertRaisesRegex(UserError, "Read access changed"):
                        await pending
                finally:
                    if not pending.done():
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)

                # A different reader with the original grants must get a fresh lookup.
                reader = Catalog(value="item:reader")
                result = await Runner.run(
                    agent_for_read(), "test", context=reader, run_config=run_config
                )
                self.assertIn("item:reader", str(result.to_input_list()))
                self.assertEqual(reader.calls, 1)

    async def test_waiting_read_loses_authorization(self):
        started = asyncio.Event()
        release = asyncio.Event()
        second = Catalog()

        class Owner(Catalog):
            async def read(self, sku):
                started.set()
                await release.wait()
                second.access = None
                return await super().read(sku)

        def authorize(call):
            if call.context is second:
                release.set()
            return Scope("tenant", call.context.access) if call.context.access else None

        cache = read_cache(
            [lookup], authorize=authorize, is_success=lambda s: s.startswith("item:")
        )
        run_config = RunConfig(plugins=[cache], tracing_disabled=True)
        owner = asyncio.create_task(
            Runner.run(agent_for_read(), "test", context=Owner(), run_config=run_config)
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            with self.assertRaisesRegex(UserError, "Read access changed"):
                await Runner.run(agent_for_read(), "test", context=second, run_config=run_config)
        finally:
            release.set()
            await owner
        self.assertEqual(second.calls, 0)

    async def test_same_name_different_tool_cannot_share_cache(self):
        other = replace(lookup)
        cache = read_cache(
            [lookup, other],
            authorize=lambda call: Scope("tenant", "user"),
            is_success=lambda s: s.startswith("item:"),
        )
        run_config = RunConfig(plugins=[cache], tracing_disabled=True)
        second = Catalog(value="item:two")
        await Runner.run(agent_for_read(), "test", context=Catalog(), run_config=run_config)
        result = await Runner.run(
            agent_for_read(other), "test", context=second, run_config=run_config
        )
        self.assertIn("item:two", str(result.to_input_list()))
        self.assertEqual(second.calls, 1)

    async def test_revoke_then_change_scope_and_evict(self):
        catalog = Catalog()
        run_config = config()

        async def run():
            result = await Runner.run(
                agent_for_read(), "test", context=catalog, run_config=run_config
            )
            return next(
                item["output"]
                for item in result.to_input_list()
                if item.get("type") == "function_call_output"
            )

        self.assertEqual(await run(), "item:one")
        catalog.access = None
        with self.assertRaisesRegex(UserError, "Read access denied"):
            await run()
        self.assertEqual(catalog.calls, 1)
        catalog.access, catalog.value = "other", "item:two"
        self.assertEqual(await run(), "item:two")
        catalog.access, catalog.value = "reader", "item:three"
        self.assertEqual(await run(), "item:three")
        self.assertEqual(catalog.calls, 3)

    async def test_failures_do_not_fill_the_cache(self):
        run_config = config()
        catalog = Catalog(value="fail")
        with self.assertRaisesRegex(UserError, "offline"):
            await Runner.run(agent_for_read(), "test", context=catalog, run_config=run_config)
        for value in ["not found", "item:ok", "item:ok"]:
            catalog.value = value
            await Runner.run(agent_for_read(), "test", context=catalog, run_config=run_config)
        self.assertEqual(catalog.calls, 3)

    async def test_warm_cache_cannot_supply_rejected_call(self):
        protected = replace(lookup, needs_approval=True)
        run_config = config(protected)
        catalog = Catalog()
        for approve in (True, False):
            agent = agent_for_read(protected)
            paused = await Runner.run(agent, "test", context=catalog, run_config=run_config)
            self.assertEqual(len(paused.interruptions), 1)
            state = paused.to_state()
            if approve:
                state.approve(paused.interruptions[0])
            else:
                state.reject(paused.interruptions[0])
            result = await Runner.run(agent, state, run_config=run_config)
            self.assertEqual("item:one" in str(result.to_input_list()), approve)
        self.assertEqual(catalog.calls, 1)

    async def test_diagnose_conflict_then_remove_competitor(self):
        style = turn_instruction("A")
        other = Plugin(
            name="competing", version="1", before_model=lambda _: ModelPatch(instructions="B")
        )
        model = ScriptedModel([[assistant_message("ok")]])
        agent = Agent(name="Conflict", model=model)
        with self.assertRaisesRegex(UserError, "instructions.*northstar-turn.*competing") as error:
            await Runner.run(
                agent, "go", run_config=RunConfig(plugins=[style, other], tracing_disabled=True)
            )
        print(error.exception)
        self.assertFalse(model.calls)
        await Runner.run(agent, "go", run_config=RunConfig(plugins=[style], tracing_disabled=True))
        self.assertEqual(model.calls[0].system_instructions, "A")

    async def test_approval_pause_discards_a_possible_secret_prefix(self):
        model = ScriptedModel(
            [
                [
                    assistant_message("Code: viol"),
                    function_call("lookup", {"sku": "S1"}, call_id="read"),
                ],
                [assistant_message("et-42.")],
            ]
        )
        agent = Agent(name="Shop", model=model, tools=[replace(lookup, needs_approval=True)])
        run_config = RunConfig(plugins=[redact("violet-42")], tracing_disabled=True)
        catalog = Catalog()
        paused = Runner.run_streamed(agent, "test", context=catalog, run_config=run_config)
        before = "".join([text async for text in paused.stream_text()])
        self.assertEqual(len(paused.interruptions), 1)
        self.assertEqual(before, "Code: ")

        state = paused.to_state()
        state.approve(paused.interruptions[0])
        resumed = Runner.run_streamed(agent, state, run_config=run_config)
        after = "".join([text async for text in resumed.stream_text()])
        self.assertEqual(catalog.calls, 1)
        self.assertEqual(after, "et-42.")
        self.assertNotIn("violet-42", before + after)

    def test_redact_every_split_without_losing_an_unfinished_prefix(self):
        text = "αabaabaabaabab"
        plugin = redact("aba")
        for split in range(len(text) + 1):
            transform = plugin.create_text_filter()
            chunks = [
                transform(text[:split], False),
                transform(text[split:], False),
                transform("", True),
            ]
            self.assertEqual("".join(chunks), text.replace("aba", "█"))
        first, second = plugin.create_text_filter(), plugin.create_text_filter()
        self.assertEqual(first("αab", False), "α")
        self.assertEqual(second("a", True), "a")
        self.assertEqual(first("a", True), "█")


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    unittest.main()
