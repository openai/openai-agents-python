from __future__ import annotations

import asyncio
from contextlib import closing, suppress
from pathlib import Path

import pytest

from agents import (
    Agent,
    AgentHookContext,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    RunConfig,
    Runner,
    SQLiteSession,
    handoff,
)
from agents.decorators import input_guardrail
from agents.plugins import Plugin, PluginDecision, PluginDeniedError, PluginEvent, VetoDecision
from agents.testing import ScriptedModel, function_call

from .test_plugin_failure_history import ORDER, PRIVATE, Checkout, buy
from .utils.hitl import consume_stream


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("delegate", [False, True], ids=["direct", "delegate"])
async def test_do_not_pay_again_when_the_receipt_email_is_refused(
    tmp_path: Path, streamed: bool, delegate: bool
) -> None:
    checkout = Checkout()
    cashier = checkout.cashier()
    cashier.plugins = [
        Plugin(
            name="mail",
            version="1",
            before_output=lambda _, report: PluginDecision.DENY if report == PRIVATE else None,
        )
    ]
    shop = cashier
    if delegate:
        # Even an unguarded parent needs to know the cashier was called.
        cashier.model = ScriptedModel([[buy("payment")], [buy("another payment")]])
        pay = cashier.as_tool(
            "pay", "Pay at the till.", on_stream=(lambda _: None) if streamed else None
        )
        shop = Agent(name="Shop", tools=[pay], hooks=checkout)
    shop.model = ScriptedModel([[buy("order")]])
    await checkout.reopen_after(tmp_path / "shop.db", streamed, shop, PluginDeniedError)


@pytest.mark.parametrize("streamed", [False, True])
async def test_refusing_a_transfer_after_payment_records_only_the_payment(
    tmp_path: Path, streamed: bool
) -> None:
    checkout = Checkout()
    transfers = []

    async def transfer(ctx: object) -> None:
        transfers.append(ORDER)

    shop = checkout.cashier()
    route = handoff(Agent(name="Accounts", model=ScriptedModel([])), on_handoff=transfer)
    shop.handoffs = [route]
    shop.model = ScriptedModel([[buy("order"), function_call(route.tool_name, {}, call_id="go")]])
    shop.plugins = [Plugin(name="hold", version="1", before_handoff=lambda *_: PluginDecision.DENY)]
    db = tmp_path / "shop.db"
    await checkout.reopen_after(db, streamed, shop, PluginDeniedError)
    with closing(SQLiteSession("order", db)) as session:
        receipts = [
            i.get("call_id")
            for i in await session.get_items()
            if i.get("type") == "function_call_output"
        ]
    assert receipts == ["order"]
    assert transfers == []


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("cancel", [False, True], ids=["reject", "cancel"])
async def test_pending_input_review_keeps_history_private(streamed: bool, cancel: bool) -> None:
    guarding, closed, release, denied = (asyncio.Event() for _ in range(4))

    class Shop(Checkout):
        async def on_end(self, context: AgentHookContext[None], agent: Agent, output: str) -> None:
            self.mail.append(output)
            release.set()

    @input_guardrail(run_in_parallel=True)
    async def check_email(*_: object) -> GuardrailFunctionOutput:
        guarding.set()
        try:
            await release.wait()
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)
        finally:
            closed.set()

    async def hold(*_: object) -> VetoDecision:
        await guarding.wait()
        return PluginDecision.DENY

    def observe(event: PluginEvent) -> None:
        if event.action == "denied":
            denied.set()

    checkout = Shop()
    shop = checkout.cashier()
    shop.model = ScriptedModel([[buy("order")]])
    shop.input_guardrails = [check_email]
    shop.plugins = [Plugin(name="mail", version="1", before_output=hold)]
    config = RunConfig(on_plugin_event=observe, tracing_disabled=True)
    with closing(SQLiteSession("order", ":memory:")) as session:
        task: asyncio.Task[object]
        if streamed:
            stream = Runner.run_streamed(shop, ORDER, run_config=config, session=session)
            task = asyncio.create_task(consume_stream(stream))
        else:
            stream = None
            task = asyncio.create_task(Runner.run(shop, ORDER, run_config=config, session=session))
        try:
            await asyncio.wait_for(denied.wait(), 5)
            if cancel:
                if stream is None:
                    task.cancel()
                else:
                    stream.cancel()
                with suppress(asyncio.CancelledError, PluginDeniedError):
                    await asyncio.wait_for(asyncio.shield(task), 5)
            else:
                release.set()
                with pytest.raises((PluginDeniedError, InputGuardrailTripwireTriggered)):
                    await asyncio.wait_for(asyncio.shield(task), 5)
            assert closed.is_set() and not checkout.mail
            assert checkout.payments == [ORDER]
            assert all(item.get("role") == "user" for item in await session.get_items())
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
