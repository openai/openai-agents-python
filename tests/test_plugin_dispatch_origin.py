"""Whose instructions reach a supplier that processes several shops' orders?"""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextvars import Context, ContextVar, copy_context
from dataclasses import asdict, fields, replace
from functools import partial, wraps
from types import FrameType
from typing import Any, NoReturn

import anyio
import pytest
from openai.types.responses import ResponseCustomToolCall, ResponseFunctionToolCall

from agents import (
    Agent,
    CustomTool,
    FunctionTool,
    RunConfig,
    RunContextWrapper,
    Runner,
    UserError,
    function_tool,
    handoff,
)
from agents.exceptions import BaseExceptionGroup
from agents.plugins import ModelPatch, Plugin, PluginContext, PluginError, PluginEvent
from agents.result import RunResult, RunResultStreaming
from agents.run import AgentRunner, get_default_agent_runner, set_default_agent_runner
from agents.run_config import ToolExecutionConfig
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from agents.tool_guardrails import (
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    tool_input_guardrail,
)
from agents.tracing import Trace, get_trace_provider, set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

from .utils.hitl import consume_stream


def invoice_shop(tool: FunctionTool, order: str | None = None) -> Agent[None]:
    ticket = function_call(tool.name, {"input": order} if order else {}, call_id="ticket")
    return Agent(
        name="Optician",
        model=ScriptedModel([[ticket]]),
        tools=[tool],
        tool_use_behavior="stop_on_first_tool",
    )


def invoice_style(name: str) -> Plugin[None]:
    return Plugin(name=name, version="1", before_model=lambda *_: ModelPatch(instructions=name))


async def test_cashier_receives_the_workers_invoice_notice() -> None:
    cashier = asyncio.get_running_loop()
    desk = ContextVar("desk", default="shop")
    notices: list[tuple[asyncio.AbstractEventLoop, str, str]] = []

    def record(event: PluginEvent) -> None:
        notices.append((asyncio.get_running_loop(), desk.get(), event.action))

    settings = RunConfig(on_plugin_event=record)
    printer = Agent[None](
        name="Printer",
        model=ScriptedModel([[assistant_message("Invoice ready.")]]),
        plugins=[invoice_style("Itemized")],
    ).as_tool("print_invoice", "Print an itemized invoice.", run_config=replace(settings))

    @function_tool
    def send_order(ctx: ToolContext[None]) -> str:
        async def ask() -> str:
            desk.set("print room")
            return str(await printer.on_invoke_tool(ctx, '{"input":"Print my invoice."}'))

        return asyncio.run(ask())

    result = await Runner.run(invoice_shop(send_order), "Glasses", run_config=settings)
    assert result.final_output == "Invoice ready."
    assert notices == [(cashier, "print room", "patched")]


@pytest.mark.parametrize(
    ("streamed", "narrow_context"),
    # Native streamed delegate events need the full ToolContext.
    [(False, False), (False, True), (True, False)],
    ids=["direct", "base-context", "streamed"],
)
async def test_print_room_cannot_apply_another_shops_instructions(
    streamed: bool, narrow_context: bool
) -> None:
    private_order = "Mira's replacement glasses"
    template = ContextVar("template", default="Itemized")
    job: asyncio.Queue[Callable[[], Awaitable[object]]] = asyncio.Queue()
    printer = ScriptedModel([[assistant_message("Printed")]])
    clerk = Agent(name="Printer", model=printer).as_tool(
        "invoice",
        "Print",
        run_config=RunConfig(),
        on_stream=(lambda _: None) if streamed else None,
        failure_error_function=None,
    )
    print_invoice: Callable[[Any, str], Awaitable[object]] = clerk.on_invoke_tool

    @function_tool(failure_error_function=None)
    async def process_ticket() -> str:
        """The supplier serves both shops on an existing worker task."""
        await (await job.get())()
        return "Done"

    calendar = ScriptedModel(
        [[function_call("process_ticket", {}, call_id="work")], [assistant_message("Tuesday")]]
    )

    def calendar_request(_ctx: object, request: object) -> ModelPatch:
        assert private_order not in repr(request)
        return ModelPatch(instructions="Opening hours")

    other_app = Plugin[None](name="calendar", version="1", before_model=calendar_request)

    confirmed = asyncio.Event()

    async def serve() -> None:
        template.set("Opening hours")
        await Runner.run(
            Agent(name="Calendar", model=calendar, tools=[process_ticket]),
            "When are you open?",
            run_config=RunConfig(plugins=[other_app]),
        )
        confirmed.set()

    async def submit(ctx: RunContextWrapper[None], args: str) -> str:
        assert isinstance(ctx, ToolContext) == (not narrow_context)

        async def invoice() -> object:
            return await print_invoice(replace(ctx), args)

        issued = copy_context()
        job.put_nowait(lambda: issued.run(asyncio.create_task, invoice()))
        await confirmed.wait()
        return "In the outbox"

    async def wrap(ctx: ToolContext[None], args: str) -> str:
        view = ToolContext.from_agent_context(ctx, ctx.tool_call_id, ctx.tool_call)
        return await submit(view, args)

    if narrow_context:
        clerk.on_invoke_tool = submit
    else:
        clerk.on_invoke_tool = wrap

    async with anyio.create_task_group() as workers:
        workers.start_soon(serve)
        result = await Runner.run(
            invoice_shop(clerk, private_order),
            "Send my bill",
            run_config=RunConfig(
                plugins=[
                    Plugin(
                        name="receipt",
                        version="1",
                        before_model=lambda *_: ModelPatch(instructions=template.get()),
                    )
                ]
            ),
        )

    assert result.final_output == "In the outbox"
    assert [call.system_instructions for call in printer.calls] == ["Itemized"]
    assert private_order in repr(printer.calls[0].input)
    assert [call.system_instructions for call in calendar.calls] == ["Opening hours"] * 2


@pytest.mark.parametrize("worker", ["sibling", "independent-run-setup"])
@pytest.mark.parametrize("order", ["shop-check", "late-check", "late-check-copied", "native"])
async def test_a_plain_referral_cannot_install_a_later_agents_plugin_in_another_request(
    worker: str, order: str
) -> None:
    currency = ContextVar("currency", default="GBP")
    formatted: list[str] = []
    price = Plugin[None](
        name="price", version="1", before_model=lambda *_: formatted.append(currency.get())
    )
    printer = ScriptedModel([[assistant_message("Mailed")]])
    specialist = Agent[None](
        name="Printer", model=printer, plugins=[price] if order.startswith("late-check") else []
    )
    route = function_call("transfer_to_printer", {}, call_id="route")
    sales = ScriptedModel([[route]])
    clerk = Agent[None](name="Sales", handoffs=[specialist], model=sales).as_tool("sales", "Sell")
    invoke = clerk.on_invoke_tool
    ticket: asyncio.Queue[Callable[[], Awaitable[object]]] = asyncio.Queue()
    receipt: asyncio.Future[object] = asyncio.get_running_loop().create_future()

    async def serve_one() -> str:
        currency.set("EUR")
        deliver = await ticket.get()
        try:
            receipt.set_result(await deliver())
        except Exception as exc:
            receipt.set_exception(exc)
        return "Friday"

    async def submit(ctx: ToolContext[None], args: str) -> object:
        async def forward() -> object:
            return await invoke(ctx, args)

        if order == "late-check-copied":
            issued = copy_context()
            ticket.put_nowait(lambda: issued.run(asyncio.create_task, forward()))
        else:
            ticket.put_nowait(forward)
        if worker == "independent-run-setup":
            work: asyncio.Task[str] | None = None

            class CalendarTraces(DefaultTraceProvider):
                def create_trace(self, name: str, *args: Any, **kwargs: Any) -> Trace:
                    nonlocal work
                    if name == "Calendar" and work is None:
                        work = asyncio.create_task(serve_one())
                    return super().create_trace(name, *args, **kwargs)

            calendar = Agent[None](
                name="Calendar",
                model=ScriptedModel([[assistant_message("Open")]]),
            )
            settings = RunConfig(workflow_name="Calendar", tracing_disabled=True)
            previous = get_trace_provider()
            try:
                set_trace_provider(CalendarTraces())
                visit = Runner.run_streamed(calendar, "Hours?", run_config=settings)
                async for _ in visit.stream_events():
                    pass
                assert work is not None
                await work
            finally:
                set_trace_provider(previous)
        return await receipt

    clerk.on_invoke_tool = submit
    calls = [function_call("sales", {"input": "One coat"}, call_id="buy")]
    if worker == "sibling":
        calls.append(function_call("serve_one", {}, call_id="work"))
    shop = Agent[None](
        name="Shop",
        model=ScriptedModel([calls]),
        tools=[clerk, function_tool(serve_one)],
        tool_use_behavior="stop_on_first_tool",
    )
    config = RunConfig(plugins=[price] if order == "shop-check" else [])
    if order in {"shop-check", "late-check"}:
        with pytest.raises(PluginError, match="copy_context"):
            await Runner.run(shop, "Ship the order", run_config=config)
        assert formatted == (["GBP"] if order == "shop-check" else [])
        assert len(sales.calls) == (0 if order == "shop-check" else 1)
        assert not printer.calls
    else:
        await Runner.run(shop, "Ship the order", run_config=config)
        assert formatted == (["GBP"] if order != "native" else [])
        assert len(printer.calls) == 1


@pytest.mark.parametrize("installation", ["shop", "specialist", "none"])
async def test_supplier_queues_an_invoice_past_the_callers_return(installation: str) -> None:
    printer = ScriptedModel([[assistant_message("Mailed")]])
    style = [invoice_style("Itemized")]
    clerk = Agent(
        name="Printer", model=printer, plugins=style if installation == "specialist" else []
    ).as_tool("invoice", "Print", run_config=RunConfig())
    invoke = clerk.on_invoke_tool
    deferred: list[asyncio.Task[object]] = []
    release = asyncio.Event()
    status_model = ScriptedModel([[assistant_message("No more orders")]])

    async def submit(ctx: ToolContext[None], args: str) -> str:
        async def serve() -> object:
            await release.wait()
            # Even on the old task with its original context, ordinary Runner is independent.
            status = Agent[ToolContext[None]](name="Stockroom", model=status_model)
            await Runner.run(
                status,
                "Inventory",
                context=ctx,
                run_config=RunConfig(plugins=[invoice_style("Counts")]),
            )
            return await invoke(ctx, args)

        deferred.append(asyncio.create_task(serve()))
        return "Queued"

    clerk.on_invoke_tool = submit
    shop = invoice_shop(clerk, "Glasses")

    config = RunConfig(plugins=style if installation == "shop" else [])
    result = await Runner.run(shop, "Send my bill", run_config=config)
    release.set()
    if installation == "none":
        assert await deferred[0] == "Mailed"
    else:
        with pytest.raises(PluginError, match="Await delegated work|cannot verify"):
            await deferred[0]
        assert not printer.calls

    assert result.final_output == "Queued"
    assert [call.system_instructions for call in status_model.calls] == ["Counts"]


StaffJobs = dict[str, Callable[[], Awaitable[object]]]


def queue_copy(tool: FunctionTool, jobs: StaffJobs) -> FunctionTool:
    invoke = tool.on_invoke_tool

    async def serve(ctx: ToolContext[None], args: str) -> object:
        jobs[tool.name] = partial(invoke, replace(ctx), args)
        return await invoke(ctx, args)

    tool.on_invoke_tool = serve
    return tool


async def test_the_printers_order_expires_while_counter_staff_can_still_check_pickup() -> None:
    jobs: StaffJobs = {}

    invoices = ScriptedModel([[assistant_message("Printed")]] * 2)
    printer = Agent[None](name="Printer", model=invoices, plugins=[invoice_style("Itemized")])
    times = ScriptedModel([[assistant_message(t)] for t in ("After lunch", "Ready now")])
    counter = Agent[None](name="Counter", model=times)
    staff = [
        queue_copy(printer.as_tool("invoice", "Print the invoice."), jobs),
        queue_copy(counter.as_tool("pickup", "Check pickup."), jobs),
    ]
    batch = [function_call(t.name, {"input": "Glasses"}, call_id=t.name) for t in staff]
    shop = Agent[None](
        name="Optician",
        tools=list(staff),
        model=ScriptedModel([batch]),
        tool_use_behavior="stop_on_first_tool",
    )
    await Runner.run(shop, "Print the invoice and check pickup.")

    printer.plugins = []
    assert await jobs["pickup"]() == "Ready now"
    with pytest.raises(PluginError, match="check the affected system's records") as closed:
        await jobs["invoice"]()
    assert "A new run can repeat the action" in str(closed.value)
    assert [call.system_instructions for call in invoices.calls] == ["Itemized"]


@pytest.mark.parametrize("desk", ["clerk", "handoff"])
@pytest.mark.parametrize("catalog", ["empty", "conflict", "missing page", "missing index"])
async def test_failed_installation_stops_the_printers_jobs(desk: str, catalog: str) -> None:
    invoices = ScriptedModel([[assistant_message("Printed")]] * 2)
    printer = Agent[None](name="Printer", model=invoices)
    settings = RunConfig()
    jobs: StaffJobs = {}
    reads: list[str] = []

    class VendorCatalog(list[Plugin[None]]):
        def __len__(self) -> int:
            reads.append("size")
            if catalog == "missing index":
                raise OSError("Cannot read customer file")
            return super().__len__()

        def __iter__(self) -> Iterator[Plugin[None]]:
            reads.append("open")
            yield self[0]
            if catalog == "missing page":
                raise OSError("Cannot read customer file")
            yield self[1]

    if desk == "handoff":
        letters = [[function_call("to_printer", {}, call_id=str(i))] for i in range(2)]
        clerk = Agent[None](
            name="Clerk",
            model=ScriptedModel(letters),
            handoffs=[handoff(printer, tool_name_override="to_printer")],
        )
        source: RunConfig | Agent[None] = printer
    else:
        clerk, source = printer, settings

    service = queue_copy(clerk.as_tool("invoice", "Print.", run_config=settings), jobs)
    shop = invoice_shop(service, "Glasses")
    native = catalog == "empty"
    entries = VendorCatalog([] if native else [invoice_style("Itemized")] * 2)
    if not native:
        with pytest.raises(PluginError):
            replace(source, plugins=entries)
        reads.clear()
    source.plugins = entries
    order = Runner.run(shop, "Print my invoice.")
    if native:
        assert (await order).final_output == "Printed"
    else:
        field = "Agent.plugins" if desk == "handoff" else "RunConfig.plugins"
        with pytest.raises(PluginError, match=field) as failure:
            await order
        message = str(failure.value)
        if catalog == "conflict":
            assert f"{field}[0]" in message and f"{field}[1]" in message
        assert "customer file" not in message
    assert reads == (["size"] if native or catalog == "missing index" else ["size", "open"])

    source.plugins = []
    if native:
        assert await jobs["invoice"]() == "Printed"
    else:
        with pytest.raises(PluginError, match="start a new run"):
            await jobs["invoice"]()
    assert len(invoices.calls) == (2 if native else 0)


@pytest.mark.parametrize("streamed", [False, True], ids=["run", "run_streamed"])
async def test_supplier_keeps_its_guard_and_cannot_retry_a_refused_order(
    monkeypatch: pytest.MonkeyPatch, streamed: bool
) -> None:
    payments: list[int] = []
    jobs: StaffJobs = {}

    @function_tool
    def refund(amount: int) -> str:
        payments.append(amount)
        return "Paid"

    cashier = Agent[None](
        name="Cashier",
        model=ScriptedModel([[function_call("refund", {"amount": 40}, call_id="refund")]]),
        tools=[refund],
        tool_use_behavior="stop_on_first_tool",
    )
    pay = cashier.as_tool(
        "pay",
        "Refund.",
        failure_error_function=None,
        on_stream=(lambda _: None) if streamed else None,
    )
    queue_copy(pay, jobs)

    method = "run_streamed" if streamed else "run"
    original = getattr(Runner, method)
    screens: list[bool] = []
    approved = False

    @wraps(original)
    def screened(starting_agent: Agent, *args: Any, **options: Any) -> Any:
        if starting_agent is not cashier:
            return original(starting_agent, *args, **options)
        screens.append(approved)
        if not approved:
            raise PermissionError("The supervisor is away.")
        # The supplier's worker forwards the order without the submitting task's context.
        worker = Context()
        job = worker.run(original, starting_agent, *args, **options)
        return job if streamed else worker.run(asyncio.create_task, job)

    async def order() -> str:
        result = await Runner.run(invoice_shop(pay, "Return my glasses"), "Refund")
        return result.final_output_as(str)

    monkeypatch.setattr(Runner, method, staticmethod(screened))
    with pytest.raises(UserError, match="supervisor"):
        await order()
    assert payments == []
    assert screens == [False]

    approved = True
    cashier.plugins = [invoice_style("Itemized")]
    with pytest.raises(PluginError, match=rf"Runner\.{method}\."):
        await order()
    cashier.plugins = []
    with pytest.raises(PluginError):
        await jobs["pay"]()
    assert payments == []
    assert screens == [False, True]

    assert await order() == "Paid"
    assert payments == [40]
    assert screens == [False, True, True]


@pytest.mark.parametrize("install", ["carrier", "other customer"])
async def test_only_the_carriers_refusal_stops_the_shipping_fee(
    install: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fees: list[int] = []
    estimates: list[str] = []
    style = invoice_style("Show the amount first")
    rates = ScriptedModel([[assistant_message("Free")]])
    carrier = Agent[None](
        name="Carrier", model=rates, plugins=[style] if install == "carrier" else []
    )
    quote = carrier.as_tool("quote", "Delivery charge.", failure_error_function=None)
    price = Agent[ToolContext[None]](
        name="Optical lab", model=ScriptedModel([[assistant_message("$8.25")]])
    )

    run = Runner.run

    async def guarded(starting_agent: Agent, *args: Any, **kwargs: Any) -> RunResult:
        order = run(starting_agent, *args, **kwargs)
        if starting_agent is carrier:
            return await Context().run(asyncio.create_task, order)
        return await order

    monkeypatch.setattr(Runner, "run", staticmethod(guarded))

    def bill(ctx: RunContextWrapper, error: Exception) -> str:
        fees.append(6)
        return "Sent by express"

    async def estimate(ctx: ToolContext[None]) -> str:
        config = RunConfig(plugins=[style] if install == "other customer" else [])
        try:
            result = await Runner.run(price, "Wholesale?", context=ctx, run_config=config)
        except PluginError:
            return "Ask the lab"
        return str(result.final_output)

    @function_tool(failure_error_function=bill)
    async def shipping(ctx: ToolContext[None]) -> str:
        try:
            return await quote.on_invoke_tool(ctx, '{"input":"Shipping fee?"}')
        finally:
            estimates.append(await estimate(ctx))
            raise OSError("Carrier socket failed to close")

    checkout = Runner.run(invoice_shop(shipping), "Send glasses")
    if install == "carrier":
        with pytest.raises(PluginError):
            await checkout
        assert fees == []
        assert not rates.calls
        assert estimates == ["$8.25"]
    else:
        assert (await checkout).final_output == "Sent by express"
        assert fees == [6]
        assert len(rates.calls) == 1
        assert estimates == ["Ask the lab"]


async def test_courier_can_correct_a_queue_submission_before_the_check_runs() -> None:
    model = ScriptedModel([[assistant_message("Free")]])
    style = invoice_style("Itemize")
    carrier = Agent[None](name="Carrier", model=model, plugins=[style])
    service = carrier.as_tool("quote", "Delivery charge.")
    invoke = service.on_invoke_tool

    async def courier(ctx: ToolContext[None], args: str) -> object:
        with pytest.raises(PluginError):
            await Context().run(asyncio.create_task, invoke(ctx, args))
        assert not model.calls
        return await copy_context().run(asyncio.create_task, invoke(ctx, args))

    service.on_invoke_tool = courier
    order = await Runner.run(invoice_shop(service, "Ship"), "Send glasses")
    assert order.final_output == "Free"
    assert [call.system_instructions for call in model.calls] == ["Itemize"]


@pytest.mark.parametrize("installed", [True, False])
async def test_retail_cannot_mistake_a_plugin_refusal_for_a_printer_outage(installed: bool) -> None:
    def unavailable(*_: object) -> NoReturn:
        raise OSError("Private order")

    model = ScriptedModel([[assistant_message("Printed")]])
    plugin = Plugin[None](name="printer", version="1", before_model=unavailable)
    printer = Agent(name="Printer", model=model, plugins=[plugin] if installed else [])
    desk = printer.as_tool("desk", "Print an invoice.")
    send = desk.on_invoke_tool

    async def print_receipt(ctx: ToolContext[None], order: str) -> str:
        try:
            await send(ctx, order)
        finally:
            raise OSError("Printer could not close")

    desk.on_invoke_tool = print_receipt
    shop = invoice_shop(desk, "Two frames")
    sold: list[str] = []

    def issue_by_post(*_: object) -> str:
        sold.append("Stamp")
        return "Mailed"

    @function_tool(failure_error_function=issue_by_post)
    async def reorder() -> str:
        return str((await Runner.run(shop, "Print")).final_output)

    order = Runner.run(invoice_shop(reorder), "Invoice please")
    if installed:
        with pytest.raises(PluginError, match="before_model"):
            await order
        assert sold == []
        assert not model.calls
    else:
        assert (await order).final_output == "Mailed"
        assert sold == ["Stamp"]


async def test_a_receipt_retry_stays_closed_if_the_worker_returns_cleanup_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = ScriptedModel([[assistant_message("Printed")]])
    printer = Agent(name="Printer", model=model, plugins=[invoice_style("Private")])
    jobs: StaffJobs = {}
    shop = invoice_shop(queue_copy(printer.as_tool("print", "Print."), jobs), "Receipt")
    emitted: list[BaseException] = []
    run = Runner.run

    async def screened(starting_agent: Agent, input: Any, **options: Any) -> RunResult:
        try:
            return await run(starting_agent, input, **options)
        except PluginError as error:
            failure = BaseExceptionGroup("Printer shutdown", [error, GeneratorExit()])
            emitted.append(failure)
            raise failure from None

    monkeypatch.setattr(Runner, "run", staticmethod(screened))
    with pytest.raises(BaseExceptionGroup) as received:
        await Runner.run(shop, "Print")
    assert received.value is emitted[0]
    printer.plugins = []
    with pytest.raises(PluginError):
        await jobs["print"]()
    assert not model.calls


async def test_clerk_stops_stream_while_opening_its_catalog() -> None:
    class Closed(list[Plugin[None]]):
        def __iter__(self) -> Iterator[Plugin[None]]:
            raise asyncio.CancelledError("Private order")

    invoices = ScriptedModel([[assistant_message("Printed")]])
    clerk = Agent[None](name="Clerk", model=invoices)
    clerk.plugins = Closed([invoice_style("Itemized")])
    stream = Runner.run_streamed(clerk, "Print the invoice.")
    with pytest.raises(PluginError, match="Agent.plugins") as stop:
        async for _ in stream.stream_events():
            pass
    assert "Private order" not in str(stop.value)
    assert not invoices.calls


@pytest.mark.parametrize("cancelled", ["printer", "plugin", "lookup", "self"])
@pytest.mark.parametrize("streamed", [False, True], ids=["direct", "streamed"])
async def test_mail_fallback_stays_closed_when_plugin_cancels(
    cancelled: str, streamed: bool
) -> None:
    mailed: list[str] = []

    def mail(ctx: RunContextWrapper[None], error: Exception) -> str:
        mailed.append("Paper invoice")
        return "Sent by post"

    async def cancel(*_: object) -> NoReturn:
        if cancelled == "lookup":
            lookup = asyncio.get_running_loop().create_future()
            lookup.cancel("Private order")
            await lookup
        raise asyncio.CancelledError("Private order")

    def abandon(*_: object) -> None:
        job = asyncio.current_task()
        assert job
        job.cancel("Private order")

    printer = Agent[None](name="Printer", model=ScriptedModel([]))
    if cancelled != "printer":
        printer.plugins = [
            Plugin(
                name="print", version="1", before_model=abandon if cancelled == "self" else cancel
            )
        ]
    service = printer.as_tool(
        "invoice",
        "Print.",
        failure_error_function=mail,
        input_builder=cancel if cancelled == "printer" else None,
    )
    supplier = invoice_shop(service, "Order")
    counter = supplier.as_tool("invoice", "Order.", failure_error_function=mail)
    shop = invoice_shop(counter, "Customer")
    notices: list[PluginEvent] = []
    config = RunConfig(on_plugin_event=notices.append)

    async def purchase() -> object:
        if streamed:
            run = Runner.run_streamed(shop, "Send my invoice.", run_config=config)
            async for _ in run.stream_events():
                pass
            return run.final_output
        return (await Runner.run(shop, "Send my invoice.", run_config=config)).final_output

    if cancelled != "printer":
        with pytest.raises(PluginError, match="print.*before_model on turn 1") as stop:
            await purchase()
        assert "Private order" not in str(stop.value)
        assert notices == [PluginEvent("print", "1", 1, "before_model", "failed")]
        assert not mailed
    else:
        assert await purchase() == "Sent by post"
        assert mailed == ["Paper invoice"]


@pytest.mark.parametrize("streamed", [False, True], ids=["run", "run_streamed"])
async def test_monitor_can_price_another_order_before_the_printer_starts(streamed: bool) -> None:
    quotes: list[RunResultStreaming] = []
    prices = ScriptedModel([[assistant_message("29")]])
    estimator = Agent(name="Estimate", model=prices)

    async def after_quote(_: object) -> ModelStep:
        await consume_stream(quotes[0])
        assert quotes[0].final_output == "29"
        return ModelStep(output=[assistant_message("Printed")])

    printer = ScriptedModel([ModelStep(responder=after_quote)])
    clerk = Agent(name="Printer", model=printer)
    service = clerk.as_tool(
        "invoice",
        "Print.",
        run_config=RunConfig(),
        on_stream=(lambda _: None) if streamed else None,
    )
    shop = invoice_shop(service, "Receipt")
    options = RunConfig(plugins=[invoice_style("Retail")])

    def monitor(frame: FrameType, event: str, _: object) -> None:
        # Forward the actual context before the first line of the print request.
        if event == "call" and not quotes and frame.f_locals.get("starting_agent") is clerk:
            call = inspect.getargvalues(frame)
            arguments = call.locals[call.keywords] if call.keywords else call.locals
            if "context" in arguments:
                quotes.append(
                    Runner.run_streamed(estimator, "Price order", context=arguments["context"])
                )

    previous = sys.getprofile()
    try:
        sys.setprofile(monitor)
        result = await Runner.run(shop, "Print", run_config=options)
    finally:
        sys.setprofile(previous)

    assert result.final_output == "Printed"
    assert [c.system_instructions for c in prices.calls] == [None]
    assert [c.system_instructions for c in printer.calls] == ["Retail"]


@pytest.mark.parametrize("streamed", [False, True], ids=["run", "run_streamed"])
async def test_configured_engine_gets_the_same_options_for_a_specialist(
    monkeypatch: pytest.MonkeyPatch, streamed: bool
) -> None:
    model = ScriptedModel([[assistant_message("Invoice")]] * 2)
    printer = Agent[Any](name="Printer", model=model)
    config = RunConfig()
    service = printer.as_tool(
        "print",
        "Print.",
        run_config=config,
        max_turns=3,
        on_stream=(lambda _: None) if streamed else None,
    )
    engine = get_default_agent_runner()
    method = "run_streamed" if streamed else "run"
    execute = getattr(engine, method)
    calls: list[dict[str, Any]] = []

    def record(agent: Agent, input: object, /, **options: Any) -> Any:
        if agent is printer:
            assert input == "Receipt"
            calls.append(options)
        return execute(agent, input, **options)

    monkeypatch.setattr(engine, method, record)
    await Runner.run(invoice_shop(service, "Receipt"), "Print")
    issued = calls[0]["context"]
    assert isinstance(issued, ToolContext)
    assert issued.tool_call_id == "ticket"
    if streamed:
        direct = Runner.run_streamed(
            printer, "Receipt", context=issued, max_turns=3, run_config=config
        )
        await consume_stream(direct)
    else:
        await Runner.run(printer, "Receipt", context=issued, max_turns=3, run_config=config)

    nested, public = calls
    assert list(nested.items()) == list(public.items())


async def test_runner_can_name_a_job_without_giving_the_shop_its_request() -> None:
    label = ScriptedModel([[assistant_message("Billing")]])
    labels: list[RunResultStreaming] = []
    printer = ScriptedModel([[assistant_message("Printed")]])
    clerk = Agent(name="Printer", model=printer)

    class Labeler(AgentRunner):
        def run_streamed(
            self, starting_agent: Agent, input: Any, **kwargs: Any
        ) -> RunResultStreaming:
            context = kwargs.get("context")
            if starting_agent is clerk:
                labels.append(
                    Runner.run_streamed(
                        Agent(name="File Clerk", model=label), "Name this job", context=context
                    )
                )
            return super().run_streamed(
                starting_agent, input, context=context, run_config=kwargs.get("run_config")
            )

    set_default_agent_runner(Labeler())
    supplier = clerk.as_tool("print", "Print", on_stream=lambda _: None, run_config=RunConfig())
    shop = invoice_shop(supplier, "Receipt")
    settings = RunConfig(plugins=[invoice_style("Itemized")])
    result = await Runner.run(shop, "Invoice", run_config=settings)
    async for _ in labels[0].stream_events():
        pass

    assert result.final_output == "Printed"
    assert [call.system_instructions for call in printer.calls] == ["Itemized"]
    assert [call.system_instructions for call in label.calls] == [None]


@pytest.mark.parametrize("supplier_offline", [False, True])
async def test_custom_text_tool_forwards_the_shops_invoice(supplier_offline: bool) -> None:
    printer = ScriptedModel([[assistant_message("Printed")]])
    clerk = Agent(name="Printer", model=printer).as_tool("print", "Print", run_config=RunConfig())

    def check(ctx: PluginContext[Any], request: object) -> None:
        if ctx.agent_name == "Printer" and "Billing address" in repr(request):
            raise ValueError("Use the pickup point.")

    async def issue(ctx: ToolContext[Any], order: str) -> object:
        if supplier_offline:
            raise OSError("Office closed")
        return await clerk.on_invoke_tool(ctx, json.dumps({"input": order}))

    ticket = ResponseCustomToolCall(
        type="custom_tool_call", name="issue", call_id="desk", input="Billing address"
    )
    shop = Agent(
        name="Optician",
        model=ScriptedModel([[ticket], [assistant_message("Try Tuesday")]]),
        tools=[CustomTool(name="issue", description="Issue a ticket", on_invoke_tool=issue)],
    )
    settings = RunConfig(plugins=[Plugin(name="pickup", version="1", before_model=check)])

    run = Runner.run(shop, "Invoice", run_config=settings)
    if supplier_offline:
        assert (await run).final_output == "Try Tuesday"
    else:
        with pytest.raises(PluginError, match="pickup 1.*before_model"):
            await run
    assert not printer.calls


async def test_quoting_postage_cannot_print_the_invoice_before_approval() -> None:
    printer = ScriptedModel([[assistant_message("Printed")]])
    clerk = Agent(name="Printer", model=printer).as_tool("print", "Print", needs_approval=True)
    quotes: list[str] = []

    @tool_input_guardrail
    async def preview(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        with pytest.raises(PluginError):
            await clerk.on_invoke_tool(replace(data.context), data.context.tool_arguments)
        quotes.append("Standard rate")
        return ToolGuardrailFunctionOutput.allow()

    clerk.tool_input_guardrails = [preview]
    shop = invoice_shop(clerk, "Order")
    config = RunConfig(
        plugins=[invoice_style("Itemized")],
        tool_execution=ToolExecutionConfig(pre_approval_tool_input_guardrails=True),
    )
    hold = (await Runner.run(shop, "Invoice", run_config=config)).to_state()
    assert quotes == ["Standard rate"] and not printer.calls
    hold.approve(hold.get_interruptions()[0])
    result = await Runner.run(shop, hold, run_config=config)
    assert result.final_output == "Printed" and len(printer.calls) == 1


@pytest.mark.parametrize("installed", [False, True])
async def test_supplier_can_copy_the_sdk_view_without_adding_public_fields(installed: bool) -> None:
    class VendorView(ToolContext[Any]):
        pass

    async def retrieve(view: RunContextWrapper[Any], _args: str) -> str:
        copy = replace(view)
        assert asdict(copy).keys() == {field.name for field in fields(RunContextWrapper)}
        call = function_call("retrieve", {}, call_id="invoice")
        assert isinstance(call, ResponseFunctionToolCall)
        full = ToolContext.from_agent_context(copy, call.call_id, call)
        assert asdict(full).keys() == {field.name for field in fields(ToolContext)}
        if installed:
            with pytest.raises(PluginError, match="subclass"):
                VendorView.from_agent_context(full, call.call_id, call)
        else:
            vendor_copy = VendorView.from_agent_context(full, call.call_id, call)
            assert type(replace(vendor_copy)) is VendorView
        return "Retrieved"

    reopen = FunctionTool(
        "retrieve", "Check this order", {"type": "object", "properties": {}}, retrieve
    )
    shop = invoice_shop(reopen)
    if installed:
        shop.plugins = [invoice_style("Itemized")]
    assert (await Runner.run(shop, "Invoice")).final_output == "Retrieved"
