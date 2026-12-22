"""Recover postage receipts and the bank's required checks from the same order."""

from __future__ import annotations

import asyncio
import threading
from contextlib import closing

import pytest

from agents import Runner, RunResult, RunResultStreaming, RunState, TResponseInputItem
from agents.plugins import Plugin, PluginDecision, PluginError, RequiredChecks
from agents.testing import ScriptedModel, assistant_message, function_call

from .test_nested_approval_recovery import (
    ReceiptBook,
    lose_delivery,
    open_shop,
    outstanding,
    prepare,
)


def _finance(*, ask: bool = True) -> RequiredChecks[None]:
    return RequiredChecks(
        Plugin(
            name="finance",
            version="2",
            check_tool=lambda *_: PluginDecision.REVIEW if ask else None,
        ),
        policy_id="bank.v1",
    )


async def _drain(stream: RunResultStreaming) -> None:
    async for _ in stream.stream_events():
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("reopen", [False, True])
async def test_bank_review_holds_an_approved_courier(
    monkeypatch: pytest.MonkeyPatch, streamed: bool, reopen: bool
) -> None:
    ledger: list[str] = []
    shop, bank = open_shop(ledger, stream_bank=streamed)
    finance = _finance()
    bank.plugins = [finance]
    with closing(ReceiptBook("shift")) as book:
        order = await prepare(shop, book)
        await lose_delivery(shop, order, book, streamed)
        payment, courier = outstanding(order)
        assert payment.reviewers == ("finance",) and payment.agent is bank
        if reopen:
            order = await RunState.from_string(shop, order.to_string())

        async def try_next_shift() -> None:
            bank.plugins = []
            with pytest.raises(PluginError, match=r"bank\.v1"):
                if streamed:
                    await _drain(Runner.run_streamed(shop, order, session=book))
                else:
                    await Runner.run(shop, order, session=book)
            assert ledger == ["stamps"]
            bank.plugins = [finance]

        # Nobody voted or serialized yet on the live path. Reading its authority
        # must be safe before the app has restored the missing check.
        def do_not_copy(_: object) -> None:
            pytest.fail("Took a snapshot during preflight")

        with monkeypatch.context() as patch:
            for cls in (RunResult, RunResultStreaming):
                patch.setattr(cls, "to_state", do_not_copy)
            await try_next_shift()

        order.approve(courier)
        order.reject(payment, rejection_message="Past return cutoff.")
        await try_next_shift()
        assert not (await Runner.run(shop, order, session=book)).interruptions
    assert ledger == ["stamps", "courier"]


@pytest.mark.asyncio
async def test_canceled_receipt_lookup_cannot_file_an_order_without_the_bank_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger: list[str] = []
    shop, bank = open_shop(ledger)
    # This amount needs only native approval today. Keep finance on the next shift.
    checked = [_finance(ask=False)]
    bank.plugins = checked
    with closing(ReceiptBook("stamps")) as book:
        order = await prepare(shop, book)
        await lose_delivery(shop, order, book, streamed=False)
        order = await RunState.from_string(shop, order.to_string())

        # The till has the stamps receipt. Stop while the clerk is asking for it.
        looked_up, deliver = asyncio.Event(), asyncio.Event()
        read = book.get_items

        async def find_receipt(limit: int | None = None) -> list[TResponseInputItem]:
            items = await read(limit)
            looked_up.set()
            await deliver.wait()
            return items

        with monkeypatch.context() as patch:
            patch.setattr(book, "get_items", find_receipt)
            stopped = Runner.run_streamed(shop, order, session=book)
            try:
                await asyncio.wait_for(looked_up.wait(), timeout=5)
                stopped.cancel()
            finally:
                deliver.set()
                await _drain(stopped)
        with pytest.raises(PluginError, match="latest verified checkpoint"):
            stopped.to_state()

        found = Runner.run_streamed(shop, order, session=book)
        await _drain(found)
        current = await RunState.from_string(shop, found.to_state().to_string())
        refund, courier = outstanding(current)
        current.reject(refund)
        current.approve(courier)
        bank.plugins = []
        with pytest.raises(PluginError, match=r"bank\.v1"):
            await Runner.run(shop, current, session=book)
        assert ledger == ["stamps"]
        bank.plugins = checked
        done = await Runner.run(shop, current, session=book)
        assert not done.interruptions
        assert ledger == ["stamps", "courier"]

        # Finding the receipt on the next shift can't change the stopped result.
        with pytest.raises(PluginError, match="latest verified checkpoint"):
            stopped.to_state()


@pytest.mark.asyncio
async def test_a_later_bank_review_does_not_invalidate_the_delivered_postage_receipt() -> None:
    ledger: list[str] = []
    shop, bank = open_shop(ledger)
    bank.plugins = [_finance()]
    shop.tools.append(bank.as_tool("returns", "Contact finance."))
    shop.tool_use_behavior = {"stop_at_tool_names": ["returns"]}
    parcel = [
        function_call("buy", {"service": item}, call_id=item) for item in ("stamps", "courier")
    ]
    model = ScriptedModel(
        [
            parcel,
            [function_call("returns", {"input": "Refund"}, call_id="bank")],
            [assistant_message("Postage paid.")],
        ]
    )
    shop.model = model

    order = (await Runner.run(shop, "Send my return.")).to_state()
    stamps, courier = order.get_interruptions()
    order.approve(stamps)
    posted = Runner.run_streamed(shop, order)
    await _drain(posted)
    assert ledger == ["stamps"]

    order.reject(courier)
    at_bank = await Runner.run(shop, order)
    assert [q.reviewers for q in at_bank.interruptions] == [("finance",)]

    # Another clerk reads Friday's result. Its order hadn't visited the bank.
    await _drain(posted)
    receipt = await RunState.from_string(shop, posted.to_state().to_string())
    (delivery,) = receipt.get_interruptions()
    receipt.reject(delivery)
    assert (await Runner.run(shop, receipt)).final_output == "Postage paid."
    items = model.calls[-1].input
    assert isinstance(items, list)
    assert [i.get("output") for i in items].count("Booked stamps.") == 1
    assert ledger == ["stamps"]


@pytest.mark.asyncio
async def test_copy_across_drain_leaves_the_paid_order_with_its_issuer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger: list[str] = []
    shop, bank = open_shop(ledger)
    bank.plugins = [_finance()]
    with closing(ReceiptBook("ink")) as book:
        order = await prepare(shop, book)
        result = Runner.run_streamed(shop, order, session=book)
        assert result.run_loop_task is not None
        await result.run_loop_task
        original = order.to_string()

        # Finish draining during the actual copy of the child, after snapshot preflight.
        copying, release = threading.Event(), threading.Event()
        copy_child = RunState._copy_for_result_checkpoint

        def hand_over(child: RunState) -> RunState:
            detached = copy_child(child)
            copying.set()
            assert release.wait(timeout=5)
            return detached

        with monkeypatch.context() as patch:
            patch.setattr(RunState, "_copy_for_result_checkpoint", hand_over)
            filing = asyncio.create_task(asyncio.to_thread(result.to_state))
            try:
                assert await asyncio.to_thread(copying.wait, 5)
                await _drain(result)
            finally:
                release.set()
            with pytest.raises(PluginError, match="save its current result"):
                await filing

        assert order.to_string() == original
        payment, _ = outstanding(result.to_state())
        assert payment.reviewers == ("finance",)
        assert ledger == ["stamps"]
