"""Check whose collection code reaches the second customer.

Hill's clerk picks up Harbor's ticket. If the cache files the answer under
the clerk's account, Hill's next visit will reveal Harbor's collection code.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from typing import Any

from agents_tool_cache import ReadScope, cache_reads

from agents import Agent, FunctionTool, RunConfig, Runner
from agents.decorators import tool
from agents.plugins import Plugin, PluginError, ToolGrant
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from agents.tracing import Trace, set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

CODES = {"Harbor": "4912", "Hill": "7819"}
signed_in = ContextVar[str]("signed_in_shop")


@contextmanager
def login(shop: str) -> Iterator[None]:
    token = signed_in.set(shop)
    try:
        yield
    finally:
        signed_in.reset(token)


def supplier_lockers(
    reads: list[str], *, sibling: bool, forward_context: bool
) -> tuple[Agent[str], FunctionTool]:
    loop = asyncio.get_running_loop()
    ticket: asyncio.Future[Callable[[], asyncio.Task[object]]] = loop.create_future()
    started: asyncio.Future[asyncio.Task[object]] = loop.create_future()

    @tool
    def locker(ctx: ToolContext[str]) -> str:
        reads.append(ctx.context)
        return CODES[ctx.context]

    direct = locker.on_invoke_tool

    async def supplier(ctx: ToolContext[str], args: str) -> object:
        # Authenticate every request, including a visit served from cache.
        assert signed_in.get() == ctx.context
        if ctx.context == "Hill":
            return await direct(ctx, args)

        async def lookup() -> object:
            return await direct(ctx, args)

        issued = copy_context()

        def start() -> asyncio.Task[object]:
            if forward_context:
                return issued.run(asyncio.create_task, lookup())
            return asyncio.create_task(lookup())

        ticket.set_result(start)
        if not sibling:
            # The supplier also runs Hill's shop. Its local receipt service
            # takes the next job when that shop opens a trace.
            office = Agent[str](name="Hill", model=ScriptedModel([[assistant_message("Open")]]))
            shift = RunConfig(tracing_disabled=True, workflow_name="Hill receipts")
            with login("Hill"):
                await Runner.run(office, "Open", run_config=shift)
        job = await started
        return await job

    locker.on_invoke_tool = supplier

    def take_next() -> None:
        assert signed_in.get() == "Hill"
        start = ticket.result()
        started.set_result(start())

    @tool
    async def hills_counter() -> str:
        await ticket
        with login("Hill"):
            take_next()
        return "Open"

    class Receipts(DefaultTraceProvider):
        def create_trace(self, name: str, *args: Any, **kwargs: Any) -> Trace:
            if name == "Hill receipts" and not started.done():
                take_next()
            return super().create_trace(name, *args, **kwargs)

    set_trace_provider(Receipts())
    read = [function_call("locker", {}, call_id="parcel")]
    counters = [function_call("hills_counter", {}, call_id="open")] if sibling else []
    parcels = Agent[str](
        name="Parcels",
        tools=[locker, hills_counter],
        model=ScriptedModel([read + counters, read, read]),
        tool_use_behavior="stop_on_first_tool",
    )
    return parcels, locker


async def collect_parcels(*, sibling: bool, forward_context: bool) -> None:
    reads: list[str] = []
    agent, locker = supplier_lockers(reads, sibling=sibling, forward_context=forward_context)
    # Use the login here so Hill's receipt reveals whether the queue lost it.
    # The catalog demo keys from the frozen account the supplier checks.
    cache: Plugin[str] = cache_reads(lambda *_: ReadScope(signed_in.get(), "lockers-v1"))
    settings = RunConfig(
        plugins=[cache], plugin_tool_grants=[ToolGrant(cache, locker)], tracing_disabled=True
    )

    async def collect(shop: str) -> str:
        with login(shop):
            result = await Runner.run(agent, "My code?", context=shop, run_config=settings)
            return result.final_output_as(str)

    try:
        harbor = await collect("Harbor")
    except PluginError as exc:
        assert "copy_context" in str(exc), exc
        harbor = "Held"

    for _ in range(2):
        assert await collect("Hill") == CODES["Hill"], "Hill received another shop's code."
    assert harbor == (CODES["Harbor"] if forward_context else "Held")
    assert reads == (["Harbor", "Hill"] if forward_context else ["Hill"])


async def main() -> None:
    for sibling in (True, False):
        for forward in (True, False):
            await asyncio.wait_for(collect_parcels(sibling=sibling, forward_context=forward), 5)
    print(
        "Hill got its own code twice with one locker read. Harbor got its code only when"
        " the queue forwarded Harbor's context."
    )


if __name__ == "__main__":
    asyncio.run(main())
