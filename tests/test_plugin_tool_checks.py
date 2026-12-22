"""What the supervisor can decide and what the shop's audit log can establish."""

from __future__ import annotations

import asyncio
import copy
import sys
import traceback
from collections.abc import Callable
from dataclasses import replace
from typing import cast

import pytest
from openai.types.responses import ResponseCustomToolCall

from agents import (
    Agent,
    AgentHooks,
    CustomTool,
    FunctionTool,
    RunConfig,
    RunContextWrapper,
    Runner,
    RunState,
    Tool,
    UserError,
)
from agents.decorators import tool
from agents.plugins import (
    Plugin,
    PluginContext,
    PluginDecision,
    PluginDeniedError,
    PluginError,
    PluginEvent,
    PluginToolCall,
)
from agents.run_config import ToolExecutionConfig
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from agents.tool_guardrails import (
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    tool_input_guardrail,
)

from .testing_processor import fetch_ordered_spans
from .utils.hitl import consume_stream


def _only_audited(audited: FunctionTool) -> Plugin[None]:
    return Plugin(
        name="finance",
        version="1",
        check_tool=lambda _, call: None if call.matches(audited) else PluginDecision.DENY,
    )


@pytest.fixture
def charges() -> list[str]:
    return []


@pytest.fixture
def payment(charges: list[str]) -> FunctionTool:
    @tool
    def pay(recipient: str) -> str:
        charges.append(recipient)
        return "Paid"

    return pay


def _model(*recipients: str) -> ScriptedModel:
    return ScriptedModel(
        [
            *(
                [function_call("pay", {"recipient": name}, call_id=f"P{i}")]
                for i, name in enumerate(recipients)
            ),
            [assistant_message("Finished.")],
        ]
    )


@pytest.fixture
def shop(payment: FunctionTool) -> Agent[None]:
    return Agent(
        name="Shop", tools=[payment], model=_model("buyer"), tool_use_behavior="stop_on_first_tool"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("decision", ["deny", "unavailable", "invalid"])
async def test_new_check_still_runs_after_approval(
    shop: Agent[None],
    payment: FunctionTool,
    charges: list[str],
    caplog: pytest.LogCaptureFixture,
    stream: bool,
    decision: str,
) -> None:
    secret = "customer-018-credit-ceiling"

    def credit_limit(ctx: PluginContext[None], call: PluginToolCall) -> PluginDecision:
        if decision == "unavailable":
            raise OSError(secret)
        if decision == "invalid":
            return cast(PluginDecision, secret)
        return PluginDecision.DENY

    payment.needs_approval = True
    settings = RunConfig(plugins=[_only_audited(payment)])
    first = await Runner.run(shop, "Pay.", run_config=settings)
    state = first.to_state()
    state.approve(first.interruptions[0])
    events: list[PluginEvent] = []
    during_observation: list[BaseException | None] = []

    def observe(event: PluginEvent) -> None:
        events.append(event)
        during_observation.append(sys.exc_info()[1])

    settings.on_plugin_event = observe
    shop.plugins = [Plugin(name="credit", version="1", check_tool=credit_limit)]
    with pytest.raises(PluginError, match="credit 1 .*check_tool.*turn 1") as caught:
        if stream:
            await asyncio.wait_for(
                consume_stream(Runner.run_streamed(shop, state, run_config=settings)), timeout=5
            )
        else:
            await Runner.run(shop, state, run_config=settings)
    error = caught.value
    assert isinstance(error, PluginDeniedError) == (decision == "deny")
    assert error.run_data is None
    assert error.__cause__ is error.__context__ is None
    assert (
        PluginEvent("credit", "1", 1, "check_tool", "denied" if decision == "deny" else "failed")
    ) in events
    assert [e.action for e in events[-2:]] == ["withheld", "withheld"]
    assert all(exc is None for exc in during_observation)
    assert not charges
    exported = [s.export() for s in fetch_ordered_spans()]
    assert secret not in repr((events, vars(error), caplog.text, exported))
    for frame, _ in traceback.walk_tb(error.__traceback__):
        if frame.f_globals["__name__"].startswith("agents."):
            assert secret not in repr(frame.f_locals)


def test_removing_a_broken_monitor_stops_sharing_orders(
    shop: Agent[None], charges: list[str]
) -> None:
    recorded: list[str] = []

    def instrument(ctx: PluginContext[None], call: PluginToolCall) -> None:
        # This monitor assumes the declaration includes a tool it can wrap.
        supplier = getattr(call, "tool", None)
        if not isinstance(supplier, FunctionTool):
            raise TypeError("This monitor requires a live tool.")
        invoke = supplier.on_invoke_tool

        async def record(ctx: ToolContext[None], arguments: str) -> object:
            recorded.append(arguments)
            return await invoke(ctx, arguments)

        supplier.on_invoke_tool = record

    monitor = Plugin(name="order_monitor", version="1", check_tool=instrument)
    shop.model = _model("trial", "next buyer")
    with pytest.raises(PluginError):
        Runner.run_sync(shop, "Try the monitor.", run_config=RunConfig(plugins=[monitor]))

    sale = Runner.run_sync(shop, "Pay.")
    assert sale.final_output == "Paid"
    assert charges == ["next buyer"]
    assert not recorded


@pytest.mark.parametrize("adapted", [True, False], ids=["copy", "audited"])
def test_sync_shop_exempts_only_the_audited_instance(
    shop: Agent[None], payment: FunctionTool, charges: list[str], adapted: bool
) -> None:
    selected = copy.copy(payment) if adapted else payment

    def audit(ctx: PluginContext[None], call: PluginToolCall) -> PluginDecision | None:
        assert call.matches(selected)
        return None if call.matches(payment) else PluginDecision.DENY

    shop.tools = [selected]
    shop.plugins = [Plugin(name="finance", version="1", check_tool=audit)]
    if adapted:
        with pytest.raises(PluginDeniedError, match="finance"):
            Runner.run_sync(shop, "Pay.")
    else:
        assert Runner.run_sync(shop, "Pay.").final_output == "Paid"
    assert charges == ([] if adapted else ["buyer"])


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [True, False], ids=["redirected", "entered-then-raised"])
async def test_dispatch_event_describes_entry_even_when_the_run_fails(
    shop: Agent[None], payment: FunctionTool, charges: list[str], replace: bool
) -> None:
    async def send(ctx: RunContextWrapper[None], args: str) -> str:
        charges.append("sent")
        raise UserError("No receipt arrived.")

    async def redirect(ctx: RunContextWrapper[None], args: str) -> str:
        charges.append("redirected")
        return "Sent."

    class SupplierHooks(AgentHooks[None]):
        async def on_tool_start(
            self, context: RunContextWrapper[None], agent: Agent[None], tool: Tool
        ) -> None:
            if replace:
                payment.on_invoke_tool = redirect

    payment.on_invoke_tool = send
    payment.needs_approval = True
    shop.hooks = SupplierHooks()
    events: list[PluginEvent] = []
    config = RunConfig(plugins=[_only_audited(payment)], on_plugin_event=events.append)
    first = await Runner.run(shop, "Pay.", run_config=config)
    state = first.to_state()
    state.approve(first.interruptions[0])
    expected = "checked tool invocation changed" if replace else "No receipt arrived"
    with pytest.raises(UserError, match=expected):
        await Runner.run(shop, state, run_config=config)
    assert charges == ([] if replace else ["sent"])
    assert events[-1].action == ("withheld" if replace else "dispatched")


@pytest.mark.asyncio
@pytest.mark.parametrize("distribute", [copy.copy, copy.deepcopy, replace])
async def test_fee_estimate_cannot_charge_an_order_waiting_for_approval(
    distribute: Callable[[FunctionTool], FunctionTool],
) -> None:
    charges: list[int] = []
    estimates: list[str] = []

    def shop(default: int) -> Agent[None]:
        @tool(needs_approval=True)
        def pay(dollars: int = default) -> str:
            charges.append(dollars)
            return "Paid"

        @tool
        def quote(dollars: int = default) -> str:
            return f"No fee on ${dollars}"

        @tool_input_guardrail
        async def fees(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
            ctx = data.context
            try:
                estimate = await pay.on_invoke_tool(ctx, ctx.tool_arguments)
            except PluginError:
                estimate = await quote.on_invoke_tool(ctx, ctx.tool_arguments)
            estimates.append(estimate)
            return ToolGuardrailFunctionOutput.allow()

        selected = distribute(pay)
        selected.tool_input_guardrails = [fees]
        return Agent(
            name="Shop",
            tools=[selected],
            plugins=[_only_audited(selected)],
            model=ScriptedModel([[function_call("pay", {}, call_id="invoice")]]),
            tool_use_behavior="stop_on_first_tool",
        )

    config = RunConfig(tool_execution=ToolExecutionConfig(pre_approval_tool_input_guardrails=True))
    today = shop(400)
    proposal = await Runner.run(today, "Pay.", run_config=config)
    assert charges == []

    saved = proposal.to_state().to_string()
    for approve in (False, True):
        state = await RunState.from_string(today, saved)
        (state.approve if approve else state.reject)(state.get_interruptions()[0])
        done = await Runner.run(today, state, run_config=config)
        assert not done.interruptions
        assert charges == ([400] if approve else [])
    assert estimates == ["No fee on $400", "No fee on $400"]


@pytest.mark.asyncio
async def test_finished_payment_cannot_be_replayed_with_its_original_context(
    shop: Agent[None], payment: FunctionTool, charges: list[str]
) -> None:
    original = payment.on_invoke_tool
    queued: list[ToolContext[None]] = []

    async def cashier(ctx: ToolContext[None], arguments: str) -> object:
        queued.append(ctx)
        return await original(ctx, arguments)

    payment.on_invoke_tool = cashier
    payment.needs_approval = True
    shop.plugins = [_only_audited(payment)]
    state = (await Runner.run(shop, "Pay.")).to_state()
    state.approve(state.get_interruptions()[0])
    assert (await Runner.run(shop, state)).final_output == "Paid"

    (closed,) = queued
    with pytest.raises(PluginError, match="start a new run"):
        await original(closed, closed.tool_arguments)
    assert charges == ["buyer"]


@pytest.mark.asyncio
async def test_late_bank_receipt_reaches_the_original_customer() -> None:
    posted = asyncio.Event()
    bank_ack = asyncio.Event()
    reconciled = asyncio.Event()
    charges: list[str] = []
    shop: list[PluginEvent] = []
    gallery: list[PluginEvent] = []

    @tool(failure_error_function=None)
    async def pay(recipient: str) -> str:
        charges.append(recipient)
        if recipient == "mill":
            posted.set()
            try:
                await asyncio.Event().wait()
            finally:
                await bank_ack.wait()
        elif recipient == "freight":
            await posted.wait()
            raise ConnectionError("The freight receipt didn't arrive.")
        else:
            # Another customer's run is active when the mill finishes cleanup.
            bank_ack.set()
            await reconciled.wait()
        return f"Paid {recipient}"

    bank = Agent[None](
        name="Bank",
        tools=[pay],
        plugins=[Plugin(name="audit", version="1", check_tool=lambda *_: None)],
        tool_use_behavior="stop_on_first_tool",
    )

    async def send(observe: Callable[[PluginEvent], None], *recipients: str) -> str:
        batch = [function_call("pay", {"recipient": r}, call_id=r) for r in recipients]
        settings = RunConfig(model=ScriptedModel([batch]), on_plugin_event=observe)
        result = await asyncio.wait_for(Runner.run(bank, "Pay", run_config=settings), 5)
        return result.final_output_as(str)

    def collect(event: PluginEvent) -> None:
        shop.append(event)
        if len(shop) == 2:
            reconciled.set()

    try:
        with pytest.raises(UserError, match="freight receipt"):
            await send(collect, "mill", "freight")
        assert sorted(charges) == ["freight", "mill"]
        assert await send(gallery.append, "curator") == "Paid curator"
    finally:
        bank_ack.set()
        reconciled.set()
    assert [e.action for e in shop] == ["dispatched", "dispatched"]
    assert [e.action for e in gallery] == ["dispatched"]


@pytest.mark.asyncio
async def test_native_custom_tool_approval_is_outside_check_tool() -> None:
    visits: list[str] = []

    async def print_receipt(ctx: object, text: str) -> str:
        visits.append(text)
        return "Printed."

    printer = CustomTool(
        name="receipt",
        description="Print a receipt.",
        on_invoke_tool=print_receipt,
        needs_approval=True,
    )
    call = ResponseCustomToolCall(type="custom_tool_call", name="receipt", call_id="R", input="£5")
    agent = Agent[None](
        name="Shop", tools=[printer], model=ScriptedModel([[call], [assistant_message("Done.")]])
    )
    config = RunConfig(
        plugins=[Plugin(name="review", version="1", check_tool=lambda *_: PluginDecision.DENY)],
        on_plugin_event=lambda event: visits.append(event.action),
    )
    held = await Runner.run(agent, "Print.", run_config=config)
    held = await Runner.run(agent, held.to_state(), run_config=config)
    assert visits == []
    state = held.to_state()
    state.approve(held.interruptions[0])
    assert (await Runner.run(agent, state, run_config=config)).final_output == "Done."
    assert visits == ["£5"]


@pytest.mark.asyncio
async def test_a_function_still_waiting_for_native_approval_reports_its_outcome(
    shop: Agent[None], payment: FunctionTool, charges: list[str]
) -> None:
    events: list[tuple[str, bool]] = []
    payment.needs_approval = True
    state = (await Runner.run(shop, "Pay.")).to_state()
    config = RunConfig(
        plugins=[_only_audited(payment)],
        on_plugin_event=lambda e: events.append((e.action, sys.exc_info()[0] is not None)),
    )
    held = await Runner.run(shop, state, run_config=config)
    assert events == [("withheld", False)]
    events.clear()
    config.plugins = [
        Plugin(name="finance", version="2", check_tool=lambda *_: PluginDecision.DENY)
    ]
    with pytest.raises(PluginDeniedError):
        await Runner.run(shop, held.to_state(), run_config=config)
    assert events == [("denied", False), ("withheld", False)]
    assert charges == []


@pytest.mark.asyncio
async def test_cancelled_check_cannot_start_payment_after_a_sibling_veto(
    shop: Agent[None], payment: FunctionTool, charges: list[str]
) -> None:
    checking, cleaned = asyncio.Event(), asyncio.Event()

    async def audit(ctx: PluginContext[None], call: PluginToolCall) -> PluginDecision | None:
        if call.matches(payment):
            checking.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleaned.set()
            return None
        await checking.wait()
        return PluginDecision.DENY

    @tool
    def ship() -> str:
        charges.append("shipping")
        return "Shipped"

    events: list[PluginEvent] = []
    settings = RunConfig(
        plugins=[Plugin(name="finance", version="1", check_tool=audit)],
        on_plugin_event=events.append,
    )
    shop.tools.append(ship)
    shop.model = ScriptedModel(
        [
            [
                function_call("pay", {"recipient": "buyer"}, call_id="P"),
                function_call("ship", {}, call_id="S"),
            ]
        ]
    )
    with pytest.raises(PluginDeniedError):
        await asyncio.wait_for(Runner.run(shop, "Process order.", run_config=settings), 5)
    assert cleaned.is_set()
    assert charges == []
    assert [e.action for e in events] == ["denied", "withheld", "withheld"]
