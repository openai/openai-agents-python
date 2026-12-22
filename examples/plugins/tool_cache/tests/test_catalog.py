"""Run against the installed SDK and cache distributions."""

from __future__ import annotations

import asyncio
import gc
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from weakref import ReferenceType, ref

import pytest
from agents_tool_cache import ReadScope, cache_reads
from pydantic import BaseModel, Field, model_validator

from agents import (
    Agent,
    FunctionTool,
    RunConfig,
    RunContextWrapper,
    Runner,
    SQLiteSession,
    Tool,
    UserError,
)
from agents.decorators import tool, tool_input_guardrail, tool_output_guardrail
from agents.plugins import (
    Plugin,
    PluginContext,
    PluginError,
    PluginEvent,
    ToolGrant,
    ToolInvocation,
    ToolNext,
)
from agents.result import RunResultStreaming
from agents.testing import ScriptedModel, function_call
from agents.tool_context import ToolContext
from agents.tool_guardrails import (
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    ToolOutputGuardrailData,
)

pytestmark = pytest.mark.asyncio


@dataclass
class Reader:
    tenant: str = "Harbor"
    revision: str = "first"
    pickup: str = "morning"


def scope(ctx: PluginContext[Reader], call: ToolInvocation) -> ReadScope:
    return ReadScope(ctx.context.tenant, ctx.context.revision)


def install(lookup: FunctionTool, *plugins: Plugin[Reader]) -> RunConfig:
    return RunConfig(
        tracing_disabled=True,
        plugins=plugins,
        plugin_tool_grants=[ToolGrant(plugin, lookup) for plugin in plugins],
    )


async def visit(agent: Agent[Reader], reader: Reader, config: RunConfig) -> RunResultStreaming:
    model = ScriptedModel([[function_call("lookup", {}, call_id="visit")]])
    result = Runner.run_streamed(
        agent, "Read", context=reader, run_config=replace(config, model=model)
    )
    async for _ in result.stream_events():
        pass
    return result


async def test_a_shop_can_keep_its_cache_when_replacing_a_supplier() -> None:
    cache = cache_reads(scope)
    reader = Reader()
    bills: list[str] = []

    async def check_shelf(title: str) -> ReferenceType[FunctionTool]:
        @tool
        def lookup() -> str:
            bills.append(title)
            return title

        seller = Agent[Reader](
            name="Returns shelf", tools=[lookup], tool_use_behavior="stop_on_first_tool"
        )
        for _ in range(2):
            receipt = await visit(seller, reader, install(lookup, cache))
            assert receipt.final_output == title
        return ref(lookup)

    for title in ("Hamlet", "King Lear"):
        supplier = await check_shelf(title)
        gc.collect()
        assert supplier() is None
    assert bills == ["Hamlet", "King Lear"]


@pytest.mark.parametrize("cache_first", [True, False], ids=["cache-first", "formatter-first"])
async def test_a_warm_entry_still_needs_supplier_approval_and_checks(cache_first: bool) -> None:
    steps: list[str] = []
    access = True
    require_approval = False

    @tool_input_guardrail
    def allowed(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        steps.append("authorize")
        if not access:
            return ToolGuardrailFunctionOutput.reject_content("Access revoked.")
        return ToolGuardrailFunctionOutput.allow()

    @tool_output_guardrail
    def inspect_order(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        steps.append("inspect")
        return ToolGuardrailFunctionOutput.allow()

    async def approval(ctx: RunContextWrapper[Reader], args: dict[str, object], id: str) -> bool:
        return require_approval

    @tool(
        needs_approval=approval,
        tool_input_guardrails=[allowed],
        tool_output_guardrails=[inspect_order],
    )
    def lookup() -> list[str]:
        steps.append("read")
        return ["mug"]

    async def label(ctx: PluginContext[Reader], call: ToolInvocation, next_: ToolNext) -> str:
        raw = await next_()
        assert isinstance(raw, list)
        raw.append(ctx.context.pickup)
        steps.append("format")
        return " ".join(raw)

    formatter = Plugin(name="pickup.label", version="1", around_call=label)
    pair = (cache_reads(scope), formatter)
    config = install(lookup, *(pair if cache_first else reversed(pair)))
    agent = Agent[Reader](name="Supplier", tools=[lookup], tool_use_behavior="stop_on_first_tool")
    reader = Reader()

    assert (await visit(agent, reader, config)).final_output == "mug morning"
    assert steps == ["authorize", "read", "format", "inspect"]
    steps.clear()
    reader.pickup = "evening"
    assert (await visit(agent, reader, config)).final_output == "mug evening"
    assert steps == ["authorize", "format", "inspect"]

    steps.clear()
    require_approval = True
    paused = await visit(agent, reader, config)
    state = paused.to_state()
    state.reject(paused.interruptions[0], rejection_message="Wait for stock take.")
    assert (
        await Runner.run(agent, state, run_config=config)
    ).final_output == "Wait for stock take."
    assert steps == []

    require_approval, access = False, False
    assert (await visit(agent, reader, config)).final_output == "Access revoked."
    assert steps == ["authorize"]


async def test_shop_withdraws_grant_after_finding_a_gap_in_its_audit(tmp_path: Path) -> None:
    signed_in: list[str] = []
    service_log = tmp_path / "catalog-access.txt"

    def check_stock(reader: Reader) -> str:
        with service_log.open("a") as file:
            print(reader.pickup, file=file)
        return "In stock"

    @tool
    def lookup(ctx: ToolContext[Reader]) -> str:
        return check_stock(ctx.context)

    invoke = lookup.on_invoke_tool

    async def authenticate(ctx: ToolContext[Reader], args: str) -> object:
        signed_in.append(ctx.context.pickup)
        return await invoke(ctx, args)

    lookup.on_invoke_tool = authenticate
    agent = Agent[Reader](name="Supplier", tools=[lookup], tool_use_behavior="stop_on_first_tool")
    trial = install(lookup, cache_reads(scope))
    for time in ("morning", "noon"):
        assert (await visit(agent, Reader(pickup=time), trial)).final_output == "In stock"
    assert signed_in == ["morning", "noon"]
    assert service_log.read_text().splitlines() == ["morning"]

    # The service requires a record of every view, so the shop leaves this tool uncached.
    approved = replace(trial, plugin_tool_grants=[])
    for time in ("afternoon", "evening"):
        assert (await visit(agent, Reader(pickup=time), approved)).final_output == "In stock"
    assert signed_in[2:] == service_log.read_text().splitlines()[1:] == ["afternoon", "evening"]
    assert lookup.on_invoke_tool is authenticate


async def test_correcting_the_backend_requires_invalidating_a_cached_bad_sku() -> None:
    sku = "bad"
    reads: list[str] = []
    validations: list[str] = []

    class Card(BaseModel):
        sku: str = Field(pattern=r"^SKU-\d+$")

        @model_validator(mode="after")
        def observe_validation(self) -> Card:
            validations.append(self.sku)
            return self

    @tool(output_type=Card, failure_error_function=None)
    def lookup() -> dict[str, str]:
        reads.append(sku)
        return {"sku": sku}

    reader = Reader()
    config = install(lookup, cache_reads(scope))
    agent = Agent[Reader](name="Supplier", tools=[lookup], tool_use_behavior="stop_on_first_tool")
    with pytest.raises(UserError, match="declared output type"):
        await visit(agent, reader, config)
    sku = "SKU-7"
    with pytest.raises(UserError, match="declared output type"):
        await visit(agent, reader, config)
    assert reads == ["bad"]

    reader.revision = "corrected"
    await visit(agent, reader, install(lookup))
    native_checks = validations.copy()
    assert native_checks
    for _ in ("miss", "hit"):
        validations.clear()
        result = await visit(agent, reader, config)
        (card,) = (i.output for i in result.new_items if i.type == "tool_call_output_item")
        assert isinstance(card, Card) and card.sku == "SKU-7"
        assert validations == native_checks
    assert reads == ["bad", "SKU-7", "SKU-7"]


async def test_overlapping_misses_can_both_charge_the_shop() -> None:
    both_billed = asyncio.Event()
    reads: list[str] = []

    @tool
    async def lookup(ctx: RunContextWrapper[Reader]) -> str:
        reads.append(ctx.context.tenant)
        if len(reads) == 2:
            both_billed.set()
        await both_billed.wait()
        return "In stock"

    agent = Agent[Reader](name="Supplier", tools=[lookup], tool_use_behavior="stop_on_first_tool")
    config = install(lookup, cache_reads(scope))
    first, second = await asyncio.wait_for(
        asyncio.gather(visit(agent, Reader(), config), visit(agent, Reader(), config)), 5
    )
    assert first.final_output == second.final_output == "In stock"
    assert (await visit(agent, Reader(), config)).final_output == "In stock"
    assert reads == ["Harbor", "Harbor"]


@pytest.mark.parametrize("new_scope", [("Hill", "first"), ("Harbor", "wholesale")])
async def test_switching_accounts_cannot_share_the_new_price(new_scope: tuple[str, str]) -> None:
    reading, release = asyncio.Event(), asyncio.Event()
    billed: list[tuple[str, str]] = []
    quoted: list[object] = []
    retail = ("Harbor", "first")

    @tool
    async def lookup(ctx: RunContextWrapper[Reader]) -> str:
        reading.set()
        await release.wait()
        account = ctx.context.tenant, ctx.context.revision
        billed.append(account)
        return {retail: "$12", new_scope: "$7"}[account]

    async def receipt(ctx: PluginContext[Reader], call: ToolInvocation, next_: ToolNext) -> object:
        price = await next_()
        quoted.append(price)
        return price

    config = install(
        lookup, cache_reads(scope), Plugin(name="receipt", version="1", around_call=receipt)
    )
    agent = Agent[Reader](name="Supplier", tools=[lookup], tool_use_behavior="stop_on_first_tool")
    buyer = Reader()
    order = asyncio.create_task(visit(agent, buyer, config))
    try:
        await asyncio.wait_for(reading.wait(), 5)
        buyer.tenant, buyer.revision = new_scope
        release.set()
        with pytest.raises(PluginError, match="openai.tool-cache") as held:
            await asyncio.wait_for(order, 5)
    finally:
        release.set()
        order.cancel()
        await asyncio.gather(order, return_exceptions=True)

    assert "$7" not in str(held.value) and quoted == []
    assert billed == [new_scope]
    for _ in ("miss", "hit"):
        assert (await visit(agent, buyer, config)).final_output == "$7"
        assert (await visit(agent, Reader(), config)).final_output == "$12"
    assert billed == [new_scope, new_scope, retail]
    assert quoted == ["$7", "$12", "$7", "$12"]


async def test_two_shops_share_a_printer_and_keep_their_own_prices() -> None:
    signed_in = ContextVar[str]("signed_in")
    prices = {"Harbor": "$6", "Hill": "$4"}
    bills: list[str] = []

    @tool_input_guardrail
    def authorize(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        assert signed_in.get() == data.context.context.tenant
        return ToolGuardrailFunctionOutput.allow()

    @tool(tool_input_guardrails=[authorize])
    async def lookup() -> str:
        bills.append(signed_in.get())
        return prices[signed_in.get()]

    async def print_price(ctx: PluginContext[Reader], call: ToolInvocation, next_: ToolNext) -> str:
        token = signed_in.set("Printer")
        try:
            return f"Price {await next_()}"
        finally:
            signed_in.reset(token)

    printer = Plugin(name="receipt", version="1", around_call=print_price)
    cache = cache_reads(scope)
    agent = Agent[Reader](name="Supplier", tools=[lookup], tool_use_behavior="stop_on_first_tool")
    for plugins in ((printer, cache), (cache, printer)):
        for tenant, price in prices.items():
            token = signed_in.set(tenant)
            try:
                result = await visit(agent, Reader(tenant), install(lookup, *plugins))
            finally:
                signed_in.reset(token)
            assert result.final_output == f"Price {price}"
    assert bills == ["Harbor", "Hill"]


async def test_a_nested_lookup_does_not_wait_for_its_own_caller() -> None:
    events: list[PluginEvent] = []
    billed: list[str] = []

    @tool
    async def lookup(ctx: ToolContext[Reader]) -> str:
        billed.append(ctx.tool_call_id)
        local = {"Harbor": "three on hand", "Hill": "sold out"}[ctx.context.tenant]
        if ctx.tool_call_id == "at-warehouse":
            return local
        result = await Runner.run(
            agent, "Ask the warehouse", context=ctx.context, run_config=config
        )
        assert result.final_output == local
        return local

    model = ScriptedModel(
        [[function_call("lookup", {}, call_id=visit)] for visit in ("at-shop", "at-warehouse")]
    )
    agent = Agent[Reader](
        name="Supplier", tools=[lookup], model=model, tool_use_behavior="stop_on_first_tool"
    )
    config = replace(install(lookup, cache_reads(scope)), on_plugin_event=events.append)
    result = await asyncio.wait_for(
        Runner.run(agent, "Check local stock", context=Reader(), run_config=config), 3
    )
    assert result.final_output == "three on hand"
    assert [e.action for e in events if e.hook == "around_handler"] == ["body_returned"] * 2
    assert (await visit(agent, Reader(), config)).final_output == "three on hand"
    assert billed == ["at-shop", "at-warehouse"]


async def test_a_delivery_failure_preserves_the_pickup_receipt_on_a_cache_hit() -> None:
    reads = 0

    @tool_output_guardrail
    def hide_bin(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.reject_content(data.output.removesuffix(" (bin 93)"))

    @tool(tool_output_guardrails=[hide_bin])
    def lookup() -> str:
        nonlocal reads
        reads += 1
        return "mug (bin 93)"

    cache = cache_reads(scope)

    async def order(pickup: str) -> list[object]:
        printing, quoting, quote_stopped = (asyncio.Event() for _ in range(3))
        failure = ValueError("No street address for delivery.")

        async def receipt(ctx: PluginContext[Reader], call: ToolInvocation, next_: ToolNext) -> str:
            item = await next_()
            printing.set()
            # Finish the receipt after the Runner has started cancelling siblings.
            await quote_stopped.wait()
            return f"{ctx.context.pickup} pickup of {item}"

        @tool
        async def quote() -> None:
            quoting.set()
            try:
                await asyncio.Event().wait()
            finally:
                quote_stopped.set()

        @tool(failure_error_function=None)
        async def deliver() -> None:
            await printing.wait()
            await quoting.wait()
            raise failure

        tools: list[Tool] = [lookup, quote, deliver]
        calls = [function_call(t.name, {}, call_id=t.name) for t in tools]
        agent = Agent[Reader](name="Shop", tools=tools, model=ScriptedModel([calls]))
        config = install(lookup, cache, Plugin(name="receipt", version="1", around_call=receipt))
        session = SQLiteSession(pickup)
        try:
            run = Runner.run(
                agent, "Order", context=Reader(pickup=pickup), session=session, run_config=config
            )
            with pytest.raises(UserError) as caught:
                await asyncio.wait_for(run, 5)
            assert caught.value.__cause__ is failure
            return [
                item.get("output")
                for item in await session.get_items()
                if item.get("type") == "function_call_output"
            ]
        finally:
            quote_stopped.set()
            session.close()

    assert await order("morning") == ["morning pickup of mug"]
    assert await order("evening") == ["evening pickup of mug"]
    assert reads == 1
