"""A specialist's review can be the last result an invoicing desk receives."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from contextlib import closing
from typing import Literal

import pytest

from agents import (
    Agent,
    FunctionTool,
    RunHooks,
    Runner,
    RunState,
    SQLiteSession,
    TResponseInputItem,
    UserError,
)
from agents.decorators import tool
from agents.plugins import Plugin, PluginDecision, PluginError
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext


def _review() -> Plugin[None]:
    return Plugin(name="finance", version="1", check_tool=lambda *_: PluginDecision.REVIEW)


def _desk(name: str, service: FunctionTool, **details: str) -> Agent[None]:
    model = ScriptedModel(
        [[function_call(service.name, details, call_id=day)] for day in ("friday", "monday")]
    )
    return Agent(name=name, tools=[service], model=model, tool_use_behavior="stop_on_first_tool")


_Outage = Literal["none", "bank", "closed station", "entry", "printer"]


class _Supplier:
    account = "secret bank account"

    def __init__(self) -> None:
        self.outage: _Outage = "none"
        self.payments: list[str] = []
        self.station = asyncio.Lock()

        def pay_insured(*_: object) -> str:
            self.payments.append("insured refund")
            return "Insurance paid."

        @tool(failure_error_function=pay_insured)
        def wire(account: str) -> str:
            if self.outage == "bank":
                raise OSError
            self.payments.append("bank transfer")
            return "Bank paid."

        self.bank = _desk("Bank", wire, account=self.account)
        self.bank.plugins = [_review()]
        station = self.bank.as_tool("station", "Ask the bank")
        request = station.on_invoke_tool

        def recover(ctx: object, error: Exception) -> str:
            if isinstance(error, PermissionError):
                raise error
            self.payments.append("paper check")
            return "Check mailed."

        @tool(failure_error_function=None)
        def may_display() -> None:
            if self.outage == "closed station":
                raise PermissionError("Only a staffed station can show bank details.")

        @tool(failure_error_function=recover)
        async def counter(ctx: ToolContext[None], input: str) -> str:
            if self.outage == "entry":
                raise OSError("Station offline.")
            await self.station.acquire()
            try:
                receipt = await request(ctx, '{"input":"Refund"}')
                await may_display.on_invoke_tool(ctx, "{}")
                if self.outage == "printer":
                    raise OSError("Station could not print the receipt.")
                return str(receipt)
            finally:
                self.station.release()

        station.on_invoke_tool = counter.on_invoke_tool
        self.shop = _desk("Shop", station, input="Refund")


@pytest.mark.parametrize("outage", ["closed station", "printer"])
async def test_supplier_withholds_the_review(outage: _Outage) -> None:
    supplier = _Supplier()
    supplier.outage = outage
    stream = Runner.run_streamed(supplier.shop, "Refund.")
    with pytest.raises(PluginError, match="check_tool") as caught:
        async for event in stream.stream_events():
            assert supplier.account not in repr(event)
    assert supplier.account not in str(caught.value)
    assert not stream.interruptions
    assert supplier.payments == []

    with pytest.raises(PluginError, match="confirm which actions"):
        stream.to_state()
    supplier.outage = "none"
    next_customer = await asyncio.wait_for(Runner.run(supplier.shop, "My refund."), timeout=5)
    assert next_customer.interruptions[0].reviewers == ("finance",)
    assert supplier.payments == []


@pytest.mark.parametrize("outage", ["entry", "printer", "bank"])
@pytest.mark.parametrize("approve", [True, False])
async def test_outage_after_finance_decides(outage: _Outage, approve: bool) -> None:
    supplier = _Supplier()
    order = (await Runner.run(supplier.shop, "Refund.")).to_state()
    (question,) = order.get_interruptions()
    assert question.reviewers == ("finance",)
    (order.approve if approve else order.reject)(question)
    assert supplier.payments == []

    supplier.outage = outage
    supplier.bank.plugins = []
    recovered = await RunState.from_string(supplier.shop, order.to_string())
    if outage == "bank":
        # The app approved this bank tool, including its insurance policy.
        assert not (await Runner.run(supplier.shop, recovered)).interruptions
        assert supplier.payments == (["insured refund"] if approve else [])
    else:
        with pytest.raises(PluginError, match="Check the service ledger"):
            await Runner.run(supplier.shop, recovered)
        assert supplier.payments == (["bank transfer"] if approve and outage == "printer" else [])


@pytest.mark.parametrize("reopen", [False, True])
@pytest.mark.parametrize("outcome", ["approve", "decline", "desk closed"])
async def test_replace_a_form_the_buyer_already_received(reopen: bool, outcome: str) -> None:
    supplier = _Supplier()
    supplier.shop.plugins = [_review()]
    counter = supplier.shop.as_tool("counter", "Ask for a refund")
    ask = counter.on_invoke_tool
    at_printer, print_form = asyncio.Event(), asyncio.Event()
    visits: list[str] = []
    staffed = True

    async def issue(ctx: ToolContext[None], args: str) -> object:
        if not staffed:
            return "No service today."
        receipt = await ask(ctx, args)
        at_printer.set()
        await print_form.wait()
        visits.append("issued")
        return receipt

    counter.on_invoke_tool = issue
    retail = _desk("Retail", counter, input="Refund")
    print_form.set()
    visit = (await Runner.run(retail, "Refund.")).to_state()
    (entry,) = visit.get_interruptions()
    assert entry.tool_name == "station" and entry.reviewers == ("finance",)
    visit.approve(entry)
    order = (await Runner.run(retail, visit)).to_state()
    (wire,) = order.get_interruptions()
    assert wire.tool_name == "wire" and wire.reviewers == ("finance",)
    order.approve(wire)

    # Claims adds its review to the same payment. The buyer leaves before it prints.
    claims = Plugin[None](name="claims", version="1", check_tool=lambda *_: PluginDecision.REVIEW)
    supplier.bank.plugins = [_review(), claims]
    at_printer.clear()
    print_form.clear()
    printing = asyncio.create_task(Runner.run(retail, order))
    try:
        await asyncio.wait_for(at_printer.wait(), timeout=5)
    finally:
        printing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await printing
    assert supplier.payments == []

    if reopen:
        order = await RunState.from_string(retail, order.to_string())
    (old_form,) = order.get_interruptions()
    assert old_form.reviewers == ("finance",)
    with pytest.raises(UserError, match="current tool review"):
        order.approve(old_form)

    visits.clear()
    if outcome == "desk closed":
        staffed = False
        with pytest.raises(PluginError, match="Check the service ledger") as held:
            await Runner.run(retail, order)
        assert supplier.account not in str(held.value)
        assert visits == [] and supplier.payments == []
        return

    print_form.set()
    latest = (await Runner.run(retail, order)).to_state()
    if reopen:
        latest = await RunState.from_string(retail, latest.to_string())
    (replacement,) = latest.get_interruptions()
    assert replacement.reviewers == ("finance", "claims")
    assert visits == ["issued"] and supplier.payments == []

    (latest.approve if outcome == "approve" else latest.reject)(replacement)
    result = await Runner.run(retail, latest)
    assert not result.interruptions
    assert supplier.payments == (["bank transfer"] if outcome == "approve" else [])


@pytest.mark.parametrize("offline", [True, False])
async def test_another_question_during_the_same_station_visit(offline: bool) -> None:
    supplier = _Supplier()

    @tool(needs_approval=True)
    def copy_to_accountant() -> str:
        supplier.payments.append("postage")
        return "Sent"

    bank = supplier.bank
    bank.tools.append(copy_to_accountant)
    bank.model = ScriptedModel(
        [
            [function_call("wire", {"account": supplier.account}, call_id="wire")],
            [function_call("copy_to_accountant", {}, call_id="post")],
            [assistant_message("Both requests declined.")],
        ]
    )
    bank.tool_use_behavior = "run_llm_again"
    order = (await Runner.run(supplier.shop, "Refund.")).to_state()
    order.reject(order.get_interruptions()[0])
    bank.plugins = []

    visit = await Runner.run(supplier.shop, order)
    saved = visit.to_state().to_json()
    assert saved["$schemaVersion"] == "1.29"
    assert saved["plugin_checks"]["reviewed_delegations"] == ["friday"]
    order = await RunState.from_json(supplier.shop, saved)
    (copy,) = order.get_interruptions()
    assert copy.tool_name == "copy_to_accountant" and copy.reviewers == ()
    order.reject(copy)

    if offline:
        supplier.outage = "entry"
        with pytest.raises(PluginError, match="Check the service ledger"):
            await Runner.run(supplier.shop, order)
    else:
        done = await Runner.run(supplier.shop, order)
        assert done.final_output == "Both requests declined."
        assert "plugin_checks" not in done.to_state().to_json()
    assert supplier.payments == []


async def _at_address(
    supplier: _Supplier, history: SQLiteSession | None = None
) -> tuple[Agent[str], RunState[str]]:
    @tool(needs_approval=True)
    def address() -> str:
        return "Lake Street"

    finance = Plugin[str](
        name="finance",
        version="1",
        check_tool=lambda _, call: None if call.matches(address) else PluginDecision.REVIEW,
    )
    counter = Agent(
        name="Counter",
        tools=[address, *supplier.bank.tools],
        plugins=[finance],
        model=ScriptedModel(
            [
                [function_call("address", {}, call_id="street")],
                [function_call("wire", {"account": supplier.account}, call_id="refund")],
                [assistant_message("Closed.")],
            ]
        ),
    )
    state = (await Runner.run(counter, "Refund", session=history, context="order-5")).to_state()
    state.approve(state.get_interruptions()[0])
    return counter, state


async def test_save_overlaps_the_review() -> None:
    supplier = _Supplier()
    bank, order = await _at_address(supplier)
    copying, unlock = threading.Event(), threading.Event()

    def serialize(number: str) -> dict[str, str]:
        copying.set()
        assert unlock.wait(timeout=5)
        return {"order": number}

    archive = asyncio.create_task(asyncio.to_thread(order.to_string, context_serializer=serialize))
    try:
        assert await asyncio.to_thread(copying.wait, 5)
        latest = await Runner.run(bank, order)
    finally:
        unlock.set()
    with pytest.raises(PluginError, match="changed while saving"):
        await archive

    bank.plugins = []
    saved = latest.to_state().to_string(context_serializer=serialize)
    order = await RunState.from_string(bank, saved, context_deserializer=lambda row: row["order"])
    order.reject(order.get_interruptions()[0])
    assert (await Runner.run(bank, order)).final_output == "Closed."
    assert supplier.payments == []


async def test_cannot_file_an_earlier_approval_if_review_could_not_be_bound() -> None:
    supplier = _Supplier()
    bank = supplier.bank
    wire = bank.tools[0]
    assert isinstance(wire, FunctionTool)
    bank.plugins = []
    wire.needs_approval = True
    order = (await Runner.run(supplier.shop, "Refund.")).to_state()
    order.approve(order.get_interruptions()[0], always_approve=True)
    requested = False

    class RequiredFields(list[str]):
        def __iter__(self) -> Iterator[str]:
            if requested:
                raise OSError("Terms server offline")
            return super().__iter__()

    def add_review(*_: object) -> PluginDecision:
        nonlocal requested
        requested = True
        return PluginDecision.REVIEW

    wire.params_json_schema["required"] = RequiredFields(["account"])
    bank.plugins = [Plugin(name="finance", version="1", check_tool=add_review)]
    with pytest.raises(PluginError, match="schema"):
        await Runner.run(supplier.shop, order)

    bank.plugins = []
    requested = False
    with pytest.raises(PluginError, match="confirm which actions"):
        latest = await RunState.from_string(supplier.shop, order.to_string())
        await Runner.run(supplier.shop, latest)
    with pytest.raises(PluginError, match="confirm which actions"):
        await Runner.run(supplier.shop, order)
    assert supplier.payments == []


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("reopen", [False, True])
async def test_resume_keeps_bank_receipt_if_reporting_fails(streamed: bool, reopen: bool) -> None:
    reported: list[object] = []

    class DailyTotals(RunHooks[str]):
        async def on_tool_end(
            self, context: object, agent: object, tool: object, result: object
        ) -> None:
            reported.append(result)
            raise OSError("Accounts office is offline.")

    supplier = _Supplier()
    with closing(SQLiteSession("order-5")) as history:
        bank, order = await _at_address(supplier, history)
        order = (await Runner.run(bank, order, session=history)).to_state()
        (refund,) = order.get_interruptions()
        assert refund.reviewers == ("finance",)
        order.approve(refund)
        with pytest.raises(UserError, match="Accounts office is offline"):
            if streamed:
                teller = Runner.run_streamed(bank, order, hooks=DailyTotals(), session=history)
                async for _ in teller.stream_events():
                    pass
            else:
                await Runner.run(bank, order, hooks=DailyTotals(), session=history)
        assert reported == ["Bank paid."]

        if reopen:
            saved = order.to_string(context_serializer=lambda key: {"order": key})
            order = await RunState.from_string(
                bank, saved, context_deserializer=lambda row: row["order"]
            )
        assert (await Runner.run(bank, order, session=history)).final_output == "Closed."
        assert isinstance(bank.model, ScriptedModel)
        for items in (bank.model.calls[-1].input, await history.get_items()):
            assert [
                item.get("output")
                for item in items
                if item.get("type") == "function_call_output" and item.get("call_id") == "refund"
            ] == reported
    assert supplier.payments == ["bank transfer"]


async def test_recorded_proposal_survives_session_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    supplier = _Supplier()
    with closing(SQLiteSession("order-5")) as history:
        bank, order = await _at_address(supplier, history)
        append = history.add_items

        async def unacknowledged(items: list[TResponseInputItem]) -> None:
            await append(items)
            if any(item.get("call_id") == "refund" for item in items):
                raise OSError("Lost acknowledgement")

        with monkeypatch.context() as m:
            m.setattr(history, "add_items", unacknowledged)
            cashdesk = Runner.run_streamed(bank, order, session=history)
            with pytest.raises(OSError, match="Lost acknowledgement"):
                async for _ in cashdesk.stream_events():
                    pass

        (refund,) = order.get_interruptions()
        assert refund.tool_name == "wire" and refund.reviewers == ("finance",)
        order.approve(refund)
        assert supplier.payments == []
        assert (await Runner.run(bank, order, session=history)).final_output == "Closed."
        assert supplier.payments == ["bank transfer"]


@pytest.mark.parametrize("cancel", [True, False])
async def test_filing_during_the_review(cancel: bool) -> None:
    supplier = _Supplier()
    entered, finish = asyncio.Event(), asyncio.Event()

    async def reconcile(ctx: object, call: object) -> None:
        entered.set()
        await finish.wait()

    bank = supplier.bank
    bank.plugins = [_review(), Plugin(name="ledger", version="1", check_tool=reconcile)]
    stream = Runner.run_streamed(bank, "Refund.")
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        with pytest.raises(PluginError, match="wait and save its result"):
            await asyncio.to_thread(stream.to_state)
    finally:
        if cancel:
            stream.cancel()
        else:
            finish.set()
        async for _ in stream.stream_events():
            pass

    bank.plugins = []
    if cancel:
        with pytest.raises(PluginError, match="confirm which actions"):
            stream.to_state()
    else:
        latest = await RunState.from_string(bank, stream.to_state().to_string())
        (question,) = latest.get_interruptions()
        assert question.reviewers == ("finance",)
        latest.reject(question)
        assert not (await Runner.run(bank, latest)).interruptions
    assert supplier.payments == []
