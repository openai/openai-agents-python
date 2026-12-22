"""A vote belongs to the child that issued the current question."""

from __future__ import annotations

from contextlib import closing

import pytest

from agents import (
    Agent,
    Runner,
    RunResult,
    RunResultStreaming,
    RunState,
    SQLiteSession,
    ToolApprovalItem,
    TResponseInputItem,
    function_tool,
)
from agents.testing import ScriptedModel, function_call


class ReceiptBook(SQLiteSession):
    offline = False

    async def add_items(self, items: list[TResponseInputItem]) -> None:
        await super().add_items(items)
        if self.offline and any(
            item.get("type") == "function_call_output" and item.get("call_id") == "postage"
            for item in items
        ):
            raise OSError("Lost acknowledgement")


def open_shop(ledger: list[str], *, stream_bank: bool = False) -> tuple[Agent, Agent]:
    @function_tool(needs_approval=True)
    def buy(service: str) -> str:
        ledger.append(service)
        return f"Booked {service}."

    @function_tool(needs_approval=True)
    def refund(pounds: int) -> str:
        ledger.append(f"£{pounds} refund")
        return "Paid."

    bank = Agent(
        name="Bank",
        tools=[refund],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([[function_call("refund", {"pounds": 640}, call_id="payment")]]),
    )
    counter = bank.as_tool(
        "counter",
        "Contact the bank",
        needs_approval=True,
        on_stream=(lambda _: None) if stream_bank else None,
    )
    return Agent(
        name="Shop",
        tools=[counter, buy],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel(
            [
                [
                    function_call("counter", {"input": "Arrange the refund."}, call_id="visit"),
                    function_call("buy", {"service": "stamps"}, call_id="postage"),
                    function_call("buy", {"service": "courier"}, call_id="shipping"),
                ]
            ]
        ),
    ), bank


async def prepare(shop: Agent, book: ReceiptBook) -> RunState:
    order = (await Runner.run(shop, "Can I return this?", session=book)).to_state()
    counter, stamps, _ = order.get_interruptions()
    order.approve(counter)
    order.approve(stamps)
    return order


def outstanding(order: RunState) -> tuple[ToolApprovalItem, ToolApprovalItem]:
    questions = order.get_interruptions()
    assert len(questions) == 2
    by_tool = {q.tool_name: q for q in questions}
    return by_tool["refund"], by_tool["buy"]


async def lose_delivery(shop: Agent, order: RunState, book: ReceiptBook, streamed: bool) -> None:
    book.offline = True
    with pytest.raises(OSError, match="acknowledgement"):
        if streamed:
            result = Runner.run_streamed(shop, order, session=book)
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(shop, order, session=book)
    book.offline = False


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [False, True])
@pytest.mark.parametrize("reopen", [False, True])
@pytest.mark.parametrize("streamed", [False, True])
async def test_one_vote_reaches_the_bank_after_a_lost_ack(
    monkeypatch: pytest.MonkeyPatch, approve: bool, reopen: bool, streamed: bool
) -> None:
    ledger: list[str] = []
    shop, bank = open_shop(ledger, stream_bank=streamed)
    with closing(ReceiptBook("shift")) as book:
        order = await prepare(shop, book)

        def unexpected_snapshot(_: object) -> None:
            pytest.fail("Storing or inspecting the issuer copied the order.")

        with monkeypatch.context() as patch:
            for cls in (RunResult, RunResultStreaming):
                patch.setattr(cls, "to_state", unexpected_snapshot)
            await lose_delivery(shop, order, book, streamed)
            payment, courier = outstanding(order)
            assert payment.agent is bank and courier.agent is shop
            assert order.get_blocked_tool_approval_call_id(payment) is None
        assert ledger == ["stamps"]

        (order.approve if approve else order.reject)(payment)
        if reopen:
            order = await RunState.from_string(shop, order.to_string())

        state = (await Runner.run(shop, order, session=book)).to_state()
        (remaining,) = state.get_interruptions()
        assert remaining.agent is shop and remaining.tool_name == "buy"
        state.approve(remaining)
        assert not (await Runner.run(shop, state, session=book)).interruptions
    assert ledger == (["stamps", "£640 refund", "courier"] if approve else ["stamps", "courier"])


@pytest.mark.asyncio
async def test_delivered_result_can_supply_independent_checkpoints() -> None:
    ledger: list[str] = []
    shop, bank = open_shop(ledger)
    with closing(ReceiptBook("shift")) as book:
        result = await Runner.run(shop, await prepare(shop, book), session=book)

    paid = result.to_state()
    payment, courier = outstanding(paid)
    paid.approve(payment)
    paid.reject(courier)

    other = await Runner.run(shop, result.to_state())
    assert any(q.agent is bank for q in other.interruptions)
    declined = other.to_state()
    for question in declined.get_interruptions():
        declined.reject(question)
    assert not (await Runner.run(shop, declined)).interruptions
    assert ledger == ["stamps"]
    assert not (await Runner.run(shop, paid)).interruptions
    assert ledger == ["stamps", "£640 refund"]
