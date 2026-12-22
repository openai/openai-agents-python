"""Run the released-control cases with openai-agents 0.29.0 to compare receipts."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import NoReturn

import pytest
from pydantic import BaseModel

from agents import (
    Agent,
    AgentHookContext,
    AgentHooks,
    FunctionTool,
    GuardrailFunctionOutput,
    OutputGuardrailTripwireTriggered,
    RunConfig,
    RunContextWrapper,
    Runner,
    SQLiteSession,
    ToolGuardrailFunctionOutput,
    handoff,
    tool_input_guardrail,
)
from agents.decorators import input_guardrail, output_guardrail, tool
from agents.items import TResponseOutputItem
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

ORDER = "PO-14"
PRIVATE = "Synthetic private bank reference"
RECONCILE = "I'll check the existing attempt."


class Order(BaseModel):
    input: str


def buy(call_id: str) -> TResponseOutputItem:
    return function_call("pay", {"input": ORDER}, call_id=call_id)


def retry(call: ModelCall) -> ModelStep:
    for item in call.input:
        if item.get("type") == "function_call_output" and item["call_id"] == "order":
            return ModelStep(output=[assistant_message(RECONCILE)])
    return ModelStep(output=[buy("retry")])


class Checkout(AgentHooks[None]):
    def __init__(self) -> None:
        self.payments: list[str] = []
        self.mail: list[str] = []

    async def on_end(self, context: AgentHookContext[None], agent: Agent, output: str) -> None:
        self.mail.append(output)

    def cashier(self) -> Agent[None]:
        @tool(custom_data_extractor=lambda _: {"bank": PRIVATE})
        def pay(input: str) -> str:
            self.payments.append(input)
            return PRIVATE

        @output_guardrail
        def privacy(
            ctx: RunContextWrapper[None], agent: Agent, output: str
        ) -> GuardrailFunctionOutput:
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=output == PRIVATE)

        return Agent(
            name="Cashier",
            tools=[pay],
            hooks=self,
            tool_use_behavior="stop_on_first_tool",
            output_guardrails=[privacy],
        )

    def sibling(self, rates: Agent[None]) -> Agent[None]:
        @tool
        async def quote() -> str:
            result = await Runner.run(
                rates, "Today's rate?", run_config=RunConfig(tracing_disabled=True)
            )
            return result.final_output_as(str)

        shop = self.cashier()
        shop.tools.append(quote)
        shop.model = ScriptedModel([[buy("order"), function_call("quote", {}, call_id="quote")]])
        return shop

    def transfer(self, rates: Agent[None]) -> Agent[None]:
        async def book(ctx: RunContextWrapper[None], order: Order) -> None:
            self.payments.append(order.input)
            await Runner.run(
                rates, "Check return rate.", run_config=RunConfig(tracing_disabled=True)
            )

        returns = handoff(
            Agent(name="Prepaid returns", model=ScriptedModel([])),
            tool_name_override="pay",
            input_type=Order,
            on_handoff=book,
            failure_error_function=lambda *_: "Check whether the return slot was booked.",
        )

        @tool
        def lookup() -> str:
            return PRIVATE

        followup = function_call("lookup", {}, call_id="status")
        return self.cashier().clone(
            tools=[lookup],
            handoffs=[returns],
            model=ScriptedModel([[buy("order")], [followup]]),
        )

    async def reopen_after(
        self, db: Path, streamed: bool, shop: Agent[None], failure: type[Exception]
    ) -> None:
        config = RunConfig(
            tool_execution={"max_function_tool_concurrency": 1}, tracing_disabled=True
        )
        result = None
        with closing(SQLiteSession("order", db)) as session:
            with pytest.raises(failure):
                if streamed:
                    result = Runner.run_streamed(shop, ORDER, session=session, run_config=config)
                    async for event in result.stream_events():
                        # Released guardrails allow the live tool event. The supplemental
                        # receipt after an early plugin failure has no such permission.
                        if failure is not OutputGuardrailTripwireTriggered:
                            assert PRIVATE not in repr(event)
                else:
                    await Runner.run(shop, ORDER, session=session, run_config=config)
        if result is not None:
            assert PRIVATE not in result.to_state().to_string()

        assert self.payments == [ORDER]
        if failure is not OutputGuardrailTripwireTriggered:
            assert self.mail == []

        model = ScriptedModel([ModelStep(responder=retry)])
        with closing(SQLiteSession("order", db)) as next_worker:
            assert PRIVATE not in repr(await next_worker.get_items())
            try:
                reply = await Runner.run(
                    shop.clone(model=model),
                    "Pay if it hasn't gone through.",
                    session=next_worker,
                    run_config=config,
                )
            finally:
                assert self.payments == [ORDER], "The second worker charged us again."
        assert PRIVATE not in repr(model.calls[0].input)
        assert reply.final_output == self.mail[-1] == RECONCILE


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("plugin", [False, True], ids=["released-control", "plugin"])
@pytest.mark.parametrize("counter", [Checkout.sibling, Checkout.transfer])
async def test_paid_order_survives_a_failed_rate_lookup(
    tmp_path: Path,
    streamed: bool,
    plugin: bool,
    counter: Callable[[Checkout, Agent[None]], Agent[None]],
) -> None:
    checkout = Checkout()
    lookup_failed, finish_review = asyncio.Event(), asyncio.Event()

    @input_guardrail(run_in_parallel=True)
    async def review(*_: object) -> GuardrailFunctionOutput:
        await finish_review.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    rates = Agent[None](name="Rates", model=ScriptedModel([]))
    paid_before_lookup = []

    def unavailable(ctx: object, request: object) -> NoReturn:
        paid_before_lookup.append(list(checkout.payments))
        lookup_failed.set()
        raise LookupError("Rates desk closed")

    failure: type[Exception] = OutputGuardrailTripwireTriggered
    if plugin:
        from agents.plugins import Plugin, PluginError

        rates.plugins = [Plugin(name="rates", version="1", before_model=unavailable)]
        failure = PluginError
    else:
        rates.instructions = unavailable

    shop = counter(checkout, rates)
    shop.input_guardrails = [review]
    order = asyncio.create_task(
        checkout.reopen_after(tmp_path / "shop.db", streamed, shop, failure)
    )
    try:
        await asyncio.wait_for(lookup_failed.wait(), 5)
        # Leave input review pending while Runner handles the failed lookup.
        await asyncio.wait({order}, timeout=0.1)
    finally:
        finish_review.set()
        await order
    assert paid_before_lookup == [[ORDER]]


@pytest.mark.parametrize("streamed", [False, True])
async def test_no_receipt_for_a_payment_stopped_at_the_guardrail(
    tmp_path: Path, streamed: bool
) -> None:
    from agents.plugins import Plugin, PluginError

    def maintenance(*_: object) -> NoReturn:
        raise ConnectionError("Card issuer unavailable")

    config = RunConfig(tracing_disabled=True)
    bank = Agent[None](
        name="Card issuer",
        model=ScriptedModel([[assistant_message("OK")]]),
        plugins=[Plugin(name="bank", version="1", before_model=maintenance)],
    )

    @tool_input_guardrail
    async def verify(_: object) -> ToolGuardrailFunctionOutput:
        await Runner.run(bank, ORDER, run_config=config)
        return ToolGuardrailFunctionOutput.allow()

    checkout = Checkout()
    shop = checkout.cashier()
    shop.model = ScriptedModel([[buy("order")], ModelStep(responder=retry)])
    (payment,) = shop.tools
    assert isinstance(payment, FunctionTool)
    payment.tool_input_guardrails = [verify]
    db = tmp_path / "shop.db"

    with closing(SQLiteSession("order", db)) as session, pytest.raises(PluginError):
        if streamed:
            stream = Runner.run_streamed(shop, ORDER, session=session, run_config=config)
            async for _ in stream.stream_events():
                pass
        else:
            await Runner.run(shop, ORDER, session=session, run_config=config)
    assert checkout.payments == checkout.mail == []

    bank.plugins = []
    with closing(SQLiteSession("order", db)) as reopened:
        assert all(i.get("role") == "user" for i in await reopened.get_items())
        # Now the bank is back. The privacy guard withholds the paid reference.
        with pytest.raises(OutputGuardrailTripwireTriggered):
            await Runner.run(shop, ORDER, session=reopened, run_config=config)
    assert checkout.payments == [ORDER]
