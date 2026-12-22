"""A supplier can queue its open SDK invocation without changing the buyer."""

from __future__ import annotations

import asyncio
from contextvars import Context, ContextVar, copy_context
from dataclasses import replace
from typing import cast

import pytest

from agents import Agent, RunConfig, RunContextWrapper, Runner, UserError
from agents.decorators import tool
from agents.plugins import (
    Plugin,
    PluginContext,
    PluginError,
    PluginEvent,
    ToolGrant,
    ToolInvocation,
    ToolNext,
)
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from agents.tool_guardrails import (
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    tool_input_guardrail,
)


@pytest.mark.asyncio
async def test_preview_still_prevents_mail_when_an_input_check_finishes_late() -> None:
    sent: list[str] = []
    checking, release, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @tool_input_guardrail
    async def verify_stamp(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        checking.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            task = asyncio.current_task()
            assert task is not None
            task.add_done_callback(lambda _: settled.set())
            await release.wait()
        return ToolGuardrailFunctionOutput.allow()

    @tool(tool_input_guardrails=[verify_stamp])
    async def mail() -> str:
        sent.append("posted")
        return "Posted"

    @tool(failure_error_function=None)
    async def weigh() -> str:
        await checking.wait()
        raise OSError("Scales offline")

    async def preview(ctx: PluginContext[None], call: ToolInvocation, next_: ToolNext) -> str:
        return "Postage preview"

    plugin = Plugin(name="quote", version="1", around_handler=preview)
    post_office = Agent[None](
        name="Post", tools=[mail, weigh], plugins=[plugin], tool_use_behavior="stop_on_first_tool"
    )
    config = RunConfig(
        plugin_tool_grants=[ToolGrant(plugin, mail)],
        model=ScriptedModel(
            [
                [
                    function_call("mail", {}, call_id="late"),
                    function_call("weigh", {}, call_id="weigh"),
                ],
                [function_call("mail", {}, call_id="healthy")],
            ]
        ),
    )
    try:
        with pytest.raises(UserError, match="Scales offline"):
            await asyncio.wait_for(Runner.run(post_office, "Quote", run_config=config), 5)
    finally:
        release.set()
    await asyncio.wait_for(settled.wait(), 5)
    healthy = await Runner.run(post_office, "Try again", run_config=config)
    assert healthy.final_output == "Postage preview"
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("forward_context", [True, False], ids=["issued", "omitted"])
@pytest.mark.parametrize("view", ["original", "narrowed", "replace", "from_agent_context"])
async def test_print_room_needs_the_customers_open_ticket_and_task_context(
    view: str, forward_context: bool
) -> None:
    open_for_business = asyncio.Event()
    jobs: asyncio.Queue[tuple[Context, ToolContext[str], str]] = asyncio.Queue()
    printed: asyncio.Future[object] = asyncio.get_running_loop().create_future()
    account = ContextVar[str]("log_account")
    events: list[tuple[str, PluginEvent]] = []
    fees: list[str] = []
    reads: list[str] = []
    billed: list[str] = []
    per_customer: list[tuple[str, object]] = []

    @tool(failure_error_function=None)
    def lookup(ctx: ToolContext[str]) -> str:
        reads.append(ctx.context)
        if ctx.tool_input == "coupon":
            billed.append(ctx.invocation_id)
            return "£4"
        return "£5"

    direct = lookup.on_invoke_tool

    async def vendor(ctx: ToolContext[str], arguments: str) -> object:
        if ctx.context == "printer":
            return await direct(ctx, arguments)
        if view == "replace":
            ctx = replace(ctx)
        elif view == "from_agent_context":
            ctx = ToolContext.from_agent_context(ctx, ctx.tool_call_id, tool_call=ctx.tool_call)
        ctx.tool_input = "coupon"
        fees.append(ctx.context)
        jobs.put_nowait((copy_context(), ctx, arguments))
        return await printed

    async def narrow(ctx: RunContextWrapper[str], arguments: str) -> object:
        assert not isinstance(ctx, ToolContext)
        return await vendor(cast(ToolContext[str], ctx), arguments)

    lookup.on_invoke_tool = narrow if view == "narrowed" else vendor

    def formatter(customer: str) -> Plugin[str]:
        async def quote(ctx: PluginContext[str], call: ToolInvocation, next_: ToolNext) -> str:
            per_customer.append((customer, await next_()))
            return f"{customer} quote"

        return Plugin(name="quote", version="1", around_call=quote)

    shop_copy, printer_copy = formatter("shop"), formatter("printer")
    shop = Agent[str](
        name="Shop", plugins=[shop_copy], tools=[lookup], tool_use_behavior="stop_on_first_tool"
    )
    order = [function_call("lookup", {}, call_id="price")]

    async def buy() -> str:
        account.set("shop")
        await open_for_business.wait()
        config = RunConfig(
            model=ScriptedModel([order]),
            plugin_tool_grants=[ToolGrant(shop_copy, lookup)],
            on_plugin_event=lambda e: events.append((account.get(), e)),
        )
        result = await Runner.run(shop, "Price", context="shop", run_config=config)
        return result.final_output_as(str)

    @tool(failure_error_function=None)
    async def process_ticket() -> str:
        open_for_business.set()
        issued, ctx, arguments = await jobs.get()

        async def invoke() -> object:
            return await direct(ctx, arguments)

        try:
            if forward_context:
                quote = await issued.run(asyncio.create_task, invoke())
            else:
                quote = await invoke()
        except PluginError as error:
            printed.set_exception(error)
        else:
            printed.set_result(quote)

        # Even with the issued context, the ticket closes when the shop leaves.
        await asyncio.wait({checkout})
        with pytest.raises(PluginError):
            await issued.run(asyncio.create_task, invoke())
        return "Processed"

    printer = Agent[str](name="Printer", tools=[lookup, process_ticket], plugins=[printer_copy])
    shift = RunConfig(
        model=ScriptedModel(
            [
                order,
                [function_call("process_ticket", {}, call_id="job")],
                [assistant_message("Done")],
            ]
        ),
        plugin_tool_grants=[ToolGrant(printer_copy, lookup)],
    )
    checkout = asyncio.create_task(buy())
    try:
        account.set("printer")
        await asyncio.wait_for(Runner.run(printer, "Open", context="printer", run_config=shift), 5)
        if forward_context:
            assert await checkout == "shop quote"
            assert reads == ["printer", "shop"]
            assert per_customer == [("printer", "£5"), ("shop", "£4")]
            ((owner, sale),) = events
            assert owner == "shop"
            assert billed == [sale.invocation_id]
        else:
            with pytest.raises(PluginError, match="copy_context"):
                await checkout
            assert reads == ["printer"]
            assert per_customer == [("printer", "£5")]
            assert not events
            assert not billed
    finally:
        checkout.cancel()
        await asyncio.gather(checkout, return_exceptions=True)
    # The supplier sold a label before forwarding the job, even on a refusal.
    assert fees == ["shop"]


@pytest.mark.asyncio
@pytest.mark.parametrize("billed", [False, True], ids=["not-yet-billed", "paid"])
async def test_shop_can_close_a_ticket_and_still_account_for_the_sale(billed: bool) -> None:
    charges: list[str] = []
    printing, finish = asyncio.Event(), asyncio.Event()
    receipt: asyncio.Future[object] | None = None

    @tool
    async def buy(ctx: ToolContext[None]) -> str:
        charges.append(ctx.invocation_id)
        return "invoice"

    original = buy.on_invoke_tool

    async def vendor(ctx: ToolContext[None], arguments: str) -> str:
        nonlocal receipt
        receipt = asyncio.ensure_future(original(ctx, arguments))
        await printing.wait()
        return "Printing"

    buy.on_invoke_tool = vendor

    async def print_receipt(ctx: PluginContext[None], call: ToolInvocation, next_: ToolNext) -> str:
        if billed:
            await next_()
        printing.set()
        await finish.wait()
        if not billed:
            await next_()
        return "Printed"

    @tool(failure_error_function=None)
    async def close_till() -> str:
        assert receipt is not None
        finish.set()
        with pytest.raises(PluginError):
            await receipt
        return "Closed"

    press = Plugin(name="printer", version="1", around_call=print_receipt)
    desk = Agent[None](name="Desk", tools=[buy, close_till], plugins=[press])
    events: list[PluginEvent] = []
    app = RunConfig(
        plugin_tool_grants=[ToolGrant(press, buy)],
        on_plugin_event=events.append,
        model=ScriptedModel(
            [
                [function_call("buy", {}, call_id="order")],
                [function_call("close_till", {}, call_id="close")],
                [assistant_message("Done")],
            ]
        ),
    )
    try:
        await asyncio.wait_for(Runner.run(desk, "Buy", run_config=app), 5)
    finally:
        finish.set()
        if receipt is not None:
            receipt.cancel()
            await asyncio.gather(receipt, return_exceptions=True)
    (event,) = events
    assert event.invocation_id
    assert charges == ([event.invocation_id] if billed else [])
    assert event.action == ("body_returned" if billed else "body_not_started")
