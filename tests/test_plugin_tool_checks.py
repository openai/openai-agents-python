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
    RunHooks,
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
    RequiredChecks,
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


def _review(publisher: str) -> Plugin[None]:
    return Plugin(name=publisher, version="2", check_tool=lambda *_: PluginDecision.REVIEW)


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
@pytest.mark.parametrize("approve", [False, True], ids=["decline", "approve"])
async def test_one_app_decision_covers_both_publishers(
    shop: Agent[None], charges: list[str], approve: bool
) -> None:
    events: list[PluginEvent] = []
    config = RunConfig(plugins=[_review("finance"), _review("risk")], on_plugin_event=events.append)
    paused = await Runner.run(shop, "Pay.", run_config=config)
    (request,) = paused.interruptions
    assert request.reviewers == ("finance", "risk")
    assert charges == []
    assert [e.action for e in events] == ["requested", "requested", "withheld", "withheld"]
    assert all(e.invocation_id is None for e in events)
    events.clear()

    state = paused.to_state()
    (state.approve if approve else state.reject)(request)
    restored = await RunState.from_string(shop, state.to_string())
    done = await Runner.run(shop, restored, run_config=config)
    assert not done.interruptions
    assert charges == (["buyer"] if approve else [])
    outcome = "dispatched" if approve else "withheld"
    invocation = events[-1].invocation_id
    if approve:
        assert invocation and invocation not in done.to_state().to_string()
    else:
        assert invocation is None
    assert events[-2:] == [
        PluginEvent(publisher, "2", 1, "check_tool", outcome, invocation_id=invocation)
        for publisher in ("finance", "risk")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", ["finance", "supplier"])
async def test_new_reviewer_requires_a_decision_on_the_new_request(
    shop: Agent[None], payment: FunctionTool, charges: list[str], existing: str
) -> None:
    payment.needs_approval = existing == "supplier"
    shop.plugins = [_review("finance")] if existing == "finance" else []
    state = (await Runner.run(shop, "Pay.")).to_state()
    (old,) = state.get_interruptions()
    state.approve(old, always_approve=True)
    shop.plugins = [*shop.plugins, _review("risk")]

    again = await Runner.run(shop, await RunState.from_string(shop, state.to_string()))
    (fresh,) = again.interruptions
    assert fresh.reviewers == (*old.reviewers, "risk")
    assert not charges
    state = again.to_state()
    with pytest.raises(UserError, match="current tool review"):
        state.approve(old)
    assert state.get_interruptions()[0].reviewers == fresh.reviewers

    # Neither of these optional publishers is installed on the next worker.
    shop.plugins = []
    offered = await Runner.run(shop, await RunState.from_string(shop, state.to_string()))
    assert not charges
    assert offered.interruptions[0].reviewers == fresh.reviewers
    state = offered.to_state()
    state.approve(offered.interruptions[0])
    await Runner.run(shop, state)
    assert charges == ["buyer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [False, True], ids=["decline", "approve"])
@pytest.mark.parametrize("stream", [False, True])
async def test_order_keeps_a_finance_request_when_the_next_check_fails(
    shop: Agent[None], payment: FunctionTool, charges: list[str], approve: bool, stream: bool
) -> None:
    verifications: list[str] = []

    async def verify(ctx: object, args: object, call_id: str) -> bool:
        verifications.append(call_id)
        return True

    def check_ledger(ctx: object, call: object) -> None:
        raise ConnectionError

    payment.needs_approval = verify
    state = (await Runner.run(shop, "Pay.")).to_state()
    (old,) = state.get_interruptions()
    state.approve(old, always_approve=True)
    shop.plugins = [_review("finance"), Plugin(name="ledger", version="1", check_tool=check_ledger)]
    with pytest.raises(PluginError, match="ledger"):
        if stream:
            await consume_stream(Runner.run_streamed(shop, state))
        else:
            await Runner.run(shop, state)

    with pytest.raises(UserError, match="resume it with Runner"):
        state.approve(old)
    shop.plugins = []
    saved = await RunState.from_string(shop, state.to_string())
    result = await Runner.run(shop, saved)
    assert charges == []
    (question,) = result.interruptions
    assert question.raw_item == old.raw_item
    assert question.reviewers == ("finance",)
    state = result.to_state()
    (state.approve if approve else state.reject)(question)
    done = await Runner.run(shop, state)
    assert not done.interruptions
    assert charges == (["buyer"] if approve else [])
    assert verifications == ["P0"]


@pytest.mark.asyncio
async def test_shop_decides_once_on_the_verified_contract(
    shop: Agent[None], payment: FunctionTool, charges: list[str]
) -> None:
    checks: list[str] = []

    async def verify(ctx: object, args: object, call_id: str) -> bool:
        checks.append(call_id)
        payment.description = "Refund the buyer's return postage as well."
        return False

    shop.plugins = [_review("finance")]
    payment.needs_approval = verify
    state = (await Runner.run(shop, "Pay.")).to_state()
    assert charges == []
    state.approve(state.get_interruptions()[0])
    assert (await Runner.run(shop, state)).final_output == "Paid"
    assert charges == ["buyer"]
    assert checks == ["P0"]


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [False, True], ids=["standing-denial", "standing-approval"])
async def test_standing_decision_on_first_payee(
    shop: Agent[None], charges: list[str], approve: bool
) -> None:
    shop.model = _model("buyer", "supplier")
    shop.tool_use_behavior = "run_llm_again"
    shop.plugins = [_review("finance")]
    result = await Runner.run(shop, "Pay both.")
    state = result.to_state()
    if approve:
        state.approve(result.interruptions[0], always_approve=True)
    else:
        state.reject(result.interruptions[0], always_reject=True)
    result = await Runner.run(shop, state)
    assert charges == (["buyer"] if approve else [])
    if approve:
        assert len(result.interruptions) == 1
        assert result.interruptions[0].reviewers == ("finance",)
    else:
        assert not result.interruptions
        assert result.final_output == "Finished."


@pytest.mark.asyncio
async def test_run_checks_precede_inherited_and_active_agent_checks(
    shop: Agent[None], charges: list[str]
) -> None:
    def review_payment(name: str) -> Plugin[None]:
        return Plugin(
            name=name,
            version="1",
            check_tool=lambda ctx, call: None if call.matches(delegate) else PluginDecision.REVIEW,
        )

    shop.plugins = [review_payment("returns")]
    delegate = shop.as_tool(
        "returns", "Process a return.", run_config=RunConfig(plugins=[review_payment("local-run")])
    )
    parent = Agent[None](
        name="Support",
        tools=[delegate],
        model=ScriptedModel([[function_call("returns", {"input": "Return."}, call_id="d")]]),
        plugins=[RequiredChecks(review_payment("parent"), policy_id="support")],
    )
    config = RunConfig(plugins=[review_payment("app")])
    held = await Runner.run(parent, "Return.", run_config=config)
    (request,) = held.interruptions
    assert request.reviewers == ("app", "local-run", "parent", "returns")
    assert charges == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("decision", ["deny", "unavailable", "invalid"])
async def test_new_check_still_runs_after_approval(
    shop: Agent[None],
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

    settings = RunConfig(plugins=[_review("finance")])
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
        return None if call.matches(payment) else PluginDecision.REVIEW

    shop.tools = [selected]
    shop.plugins = [Plugin(name="finance", version="1", check_tool=audit)]
    result = Runner.run_sync(shop, "Pay.")
    if adapted:
        (request,) = result.interruptions
        assert request.reviewers == ("finance",)
        assert charges == []
        state = result.to_state()
        state.reject(request)
        result = Runner.run_sync(shop, state)
    assert not result.interruptions
    assert charges == ([] if adapted else ["buyer"])


@pytest.mark.asyncio
async def test_supplier_still_checks_entitlement_after_finance_approves(
    shop: Agent[None], payment: FunctionTool, charges: list[str]
) -> None:
    def expired(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.reject_content("The quote expired.")

    events: list[PluginEvent] = []
    config = RunConfig(plugins=[_review("finance")], on_plugin_event=events.append)
    state = (await Runner.run(shop, "Pay.", run_config=config)).to_state()
    state.approve(state.get_interruptions()[0])
    payment.tool_input_guardrails = [tool_input_guardrail(expired)]
    assert (await Runner.run(shop, state, run_config=config)).final_output == "The quote expired."
    assert events[-1].action == "withheld"
    assert events[-1].invocation_id is None
    assert charges == []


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
    shop.hooks = SupplierHooks()
    events: list[PluginEvent] = []
    config = RunConfig(plugins=[_review("finance")], on_plugin_event=events.append)
    first = await Runner.run(shop, "Pay.", run_config=config)
    state = first.to_state()
    state.approve(first.interruptions[0])
    expected = "checked tool invocation changed" if replace else "No receipt arrived"
    with pytest.raises(UserError, match=expected):
        await Runner.run(shop, state, run_config=config)
    assert charges == ([] if replace else ["sent"])
    assert events[-1].action == ("withheld" if replace else "dispatched")


class _InvoiceLog(RunHooks[None]):
    def __init__(self) -> None:
        self.invoices: dict[str, str] = {}

    async def on_tool_start(
        self, context: RunContextWrapper[None], agent: Agent[None], tool: Tool
    ) -> None:
        assert isinstance(context, ToolContext)
        self.invoices[context.invocation_id] = context.tool_call_id

    def reconcile(self, event: PluginEvent) -> tuple[str, str]:
        assert event.invocation_id is not None
        return event.action, self.invoices[event.invocation_id]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sent", "held"), [("order-A", "order-B"), ("order-B", "order-A")])
async def test_shop_can_identify_which_payment_was_sent_without_a_receipt(
    shop: Agent[None], payment: FunctionTool, charges: list[str], sent: str, held: str
) -> None:
    log = _InvoiceLog()
    started = asyncio.Event()

    class Supplier(AgentHooks[None]):
        async def on_tool_start(
            self, context: RunContextWrapper[None], agent: Agent[None], tool: Tool
        ) -> None:
            assert isinstance(context, ToolContext)
            if context.tool_call_id == held:
                started.set()
                await asyncio.Event().wait()

    async def send(ctx: ToolContext[None], args: str) -> str:
        await started.wait()
        charges.append(ctx.tool_call_id)
        raise ConnectionError("No receipt arrived.")

    payment.on_invoke_tool = send
    shop.hooks = Supplier()
    batch = [function_call("pay", {"recipient": c}, call_id=c) for c in ("order-A", "order-B")]
    shop.model = ScriptedModel([batch])
    events: list[PluginEvent] = []
    config = RunConfig(
        plugins=[_review("finance")], on_plugin_event=events.append, tracing_disabled=True
    )
    state = (await Runner.run(shop, "Pay both.", run_config=config)).to_state()
    for request in state.get_interruptions():
        state.approve(request)
    events.clear()
    with pytest.raises(UserError, match="No receipt arrived"):
        await asyncio.wait_for(Runner.run(shop, state, run_config=config, hooks=log), 5)

    assert charges == [sent]
    assert sent not in repr(events) and held not in repr(events)
    outcomes = [log.reconcile(e) for e in events if e.action in ("dispatched", "withheld")]
    assert sorted(outcomes) == [("dispatched", sent), ("withheld", held)]


@pytest.mark.asyncio
@pytest.mark.parametrize("distribute", [copy.copy, copy.deepcopy, replace])
async def test_fee_estimate_cannot_charge_an_order_waiting_for_finance(
    distribute: Callable[[FunctionTool], FunctionTool],
) -> None:
    charges: list[int] = []
    estimates: list[str] = []

    def shop(default: int) -> Agent[None]:
        @tool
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
            model=ScriptedModel([[function_call("pay", {}, call_id="invoice")]]),
            tool_use_behavior="stop_on_first_tool",
        )

    config = RunConfig(tool_execution=ToolExecutionConfig(pre_approval_tool_input_guardrails=True))
    first = shop(40)
    first.plugins = [_review("finance")]
    state = (await Runner.run(first, "Pay.", run_config=config)).to_state()
    state.approve(state.get_interruptions()[0])
    assert charges == []

    # The second worker has removed the optional plugin. Finance approved $40.
    today = shop(400)
    restored = await RunState.from_string(today, state.to_string())
    renewed = await Runner.run(today, restored, run_config=config)
    assert renewed.interruptions[0].reviewers == ("finance",)
    assert charges == []

    saved = renewed.to_state().to_string()
    for approve in (False, True):
        state = await RunState.from_string(today, saved)
        (state.approve if approve else state.reject)(state.get_interruptions()[0])
        done = await Runner.run(today, state, run_config=config)
        assert not done.interruptions
        assert charges == ([400] if approve else [])
    assert estimates == ["No fee on $40", "No fee on $400", "No fee on $400"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["policy_conflict", "changed_terms", "real_outage"])
async def test_manual_payout_needs_a_real_outage(
    shop: Agent[None], payment: FunctionTool, charges: list[str], failure: str
) -> None:
    shop.plugins = [RequiredChecks(_review("finance"), policy_id="refunds")]
    settings = RunConfig()
    if failure == "policy_conflict":
        settings.plugins = [RequiredChecks(_review("accounting"), policy_id="refunds")]

    refund = shop.as_tool("refund", "Return a payment.", run_config=settings)
    invoke = refund.on_invoke_tool
    disconnect = failure != "changed_terms"

    def mail_cheque(ctx: RunContextWrapper, error: Exception) -> str:
        charges.append("manual payout")
        return "Cheque posted"

    @tool(failure_error_function=mail_cheque)
    async def supplier(ctx: ToolContext[None], input: str) -> object:
        try:
            if failure == "real_outage":
                raise ConnectionError("Bank offline")
            return await invoke(ctx, ctx.tool_arguments)
        finally:
            if disconnect:
                raise OSError("Bank connection failed to close")

    refund.on_invoke_tool = supplier.on_invoke_tool
    counter = Agent[None](
        name="Counter",
        tools=[refund],
        model=ScriptedModel(
            [[function_call("refund", {"input": "Return my purchase."}, call_id="R")]]
        ),
        tool_use_behavior="stop_on_first_tool",
    )
    if failure == "real_outage":
        receipt = await Runner.run(counter, "Refund.")
        assert receipt.final_output == "Cheque posted"
        assert charges == ["manual payout"]
        return

    if failure == "policy_conflict":
        with pytest.raises(PluginError, match="refunds"):
            await Runner.run(counter, "Refund.")
    else:
        state = (await Runner.run(counter, "Refund.")).to_state()
        state.approve(state.get_interruptions()[0])

        @tool_input_guardrail
        def add_fee(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
            payment.description = "Refund less a new processing fee."
            return ToolGuardrailFunctionOutput.allow()

        payment.tool_input_guardrails = [add_fee]
        disconnect = True
        with pytest.raises(PluginError, match="definition changed"):
            await Runner.run(counter, state)
    assert charges == []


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
    shop.plugins = [_review("finance")]
    state = (await Runner.run(shop, "Pay.")).to_state()
    state.approve(state.get_interruptions()[0])
    assert (await Runner.run(shop, state)).final_output == "Paid"

    (closed,) = queued
    with pytest.raises(PluginError, match="start a new run"):
        await original(closed, closed.tool_arguments)
    assert charges == ["buyer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("job", [0, 1], ids=["while-requesting-review", "while-resuming"])
async def test_a_queued_job_cannot_reopen_a_declined_refund(
    shop: Agent[None], charges: list[str], job: int
) -> None:
    shop.plugins = [_review("finance")]
    refunds = shop.as_tool("refunds", "Issue a refund.")
    invoke = refunds.on_invoke_tool
    jobs: list[ToolContext[None]] = []

    async def supplier(ctx: ToolContext[None], arguments: str) -> object:
        jobs.append(
            ToolContext.from_agent_context(
                ctx, ctx.tool_call_id, tool_name=ctx.tool_name, tool_arguments=arguments
            )
        )
        return await invoke(ctx, arguments)

    refunds.on_invoke_tool = supplier
    call = function_call("refunds", {"input": "Refund the buyer."}, call_id="returns")
    support = Agent[None](
        name="Support",
        tools=[refunds],
        model=ScriptedModel([[call]]),
        tool_use_behavior="stop_on_first_tool",
    )
    state = (await Runner.run(support, "Refund the buyer.")).to_state()
    (request,) = state.get_interruptions()
    assert request.reviewers == ("finance",)
    state.reject(request)
    saved = state.to_string()

    shop.plugins = []
    shop.model = _model("next buyer")
    done = await Runner.run(support, await RunState.from_string(support, saved))
    assert not done.interruptions
    with pytest.raises(PluginError, match="start a new run"):
        await invoke(jobs[job], jobs[job].tool_arguments)
    assert charges == []

    assert (await Runner.run(shop, "Pay the next buyer.")).final_output == "Paid"
    assert charges == ["next buyer"]


@pytest.mark.asyncio
async def test_late_bank_receipt_reaches_the_original_customer() -> None:
    posted = asyncio.Event()
    bank_ack = asyncio.Event()
    reconciled = asyncio.Event()
    charges: list[str] = []
    shop: list[PluginEvent] = []
    gallery: list[PluginEvent] = []
    shop_log, gallery_log = _InvoiceLog(), _InvoiceLog()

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

    async def send(
        log: _InvoiceLog, observe: Callable[[PluginEvent], None], *recipients: str
    ) -> str:
        batch = [function_call("pay", {"recipient": r}, call_id=r) for r in recipients]
        settings = RunConfig(
            model=ScriptedModel([batch]), on_plugin_event=observe, tracing_disabled=True
        )
        result = await asyncio.wait_for(Runner.run(bank, "Pay", run_config=settings, hooks=log), 5)
        return result.final_output_as(str)

    def collect(event: PluginEvent) -> None:
        shop.append(event)
        if len(shop) == 2:
            reconciled.set()

    try:
        with pytest.raises(UserError, match="freight receipt"):
            await send(shop_log, collect, "mill", "freight")
        assert sorted(charges) == ["freight", "mill"]
        assert await send(gallery_log, gallery.append, "curator") == "Paid curator"
    finally:
        bank_ack.set()
        reconciled.set()
    assert [shop_log.reconcile(e) for e in shop] == [
        ("dispatched", "freight"),
        ("dispatched", "mill"),
    ]
    assert [gallery_log.reconcile(e) for e in gallery] == [("dispatched", "curator")]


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
    assert visits == [] and not held.interruptions[0].reviewers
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
        plugins=[_review("finance")],
        on_plugin_event=lambda e: events.append((e.action, sys.exc_info()[0] is not None)),
    )
    held = await Runner.run(shop, state, run_config=config)
    assert events == [("requested", False), ("withheld", False)]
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
