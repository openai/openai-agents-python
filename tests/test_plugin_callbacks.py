"""Exercise the failure boundary between a publisher and the shop running it."""

import asyncio
import sys
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

import pytest
from openai.types.responses.response_reasoning_item_param import Summary

from agents import Agent, RunConfig, Runner
from agents.plugins import ModelPatch, Plugin, PluginError, PluginEvent
from agents.run_internal.plugins import run_plugin_operation
from agents.testing import ScriptedModel, assistant_message

from .testing_processor import fetch_ordered_spans
from .utils.hitl import consume_stream
from .utils.run_cancellation import assert_still_waiting


@pytest.mark.asyncio
@pytest.mark.parametrize("abandoned", [True, False], ids=["cancelled", "delivered"])
async def test_finished_hook_task_keeps_the_receipt_out_of_a_task_dump(abandoned: bool) -> None:
    receipt = "Overnight rate for parcel 742"
    route = ContextVar("route", default="pickup")
    visits: list[str] = []
    monitor: list[asyncio.Task[Any]] = []

    def price(*_: object) -> ModelPatch:
        visits.append(route.get())
        route.set("price service")
        task = asyncio.current_task()
        assert task
        monitor.append(task)
        if abandoned:
            task.cancel(receipt)
        return ModelPatch(instructions=receipt)

    counter = ScriptedModel([[assistant_message("Closed")]])
    clerk = Agent(
        name="Parcel shop",
        model=counter,
        plugins=[
            Plugin(name="prices", version="1", before_model=price),
            Plugin(name="ship", version="1", before_model=lambda *_: visits.append(route.get())),
        ],
    )
    route.set("overnight")
    if abandoned:
        with pytest.raises(PluginError, match="prices.*before_model"):
            await Runner.run(clerk, "Ship.")
        assert not counter.calls
        assert visits == ["overnight"]
    else:
        await Runner.run(clerk, "Ship.")
        assert counter.calls[0].system_instructions == receipt
        assert visits == ["overnight", "overnight"]

    (job,) = monitor
    assert receipt not in repr((job, job.result()))


@pytest.mark.asyncio
@pytest.mark.parametrize("withdrawal", ["at admission", "during quote"])
async def test_supplier_can_withdraw_a_request_before_disclosing_it(withdrawal: str) -> None:
    supplier = asyncio.current_task()
    assert supplier
    deadline = object()
    records: list[str] = []

    async def quote() -> None:
        records.append("sent to carrier")
        supplier.cancel(deadline)
        task = asyncio.current_task()
        assert task
        task.cancel("Private order")

    if withdrawal == "at admission":
        asyncio.get_running_loop().call_soon(supplier.cancel, deadline)
    with pytest.raises(asyncio.CancelledError) as expired:
        await run_plugin_operation(quote, lambda: PluginError("The publisher failed"))
    assert expired.value.args == (deadline,)
    assert records == ([] if withdrawal == "at admission" else ["sent to carrier"])


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "stream"])
async def test_stop_drains_a_publisher_that_catches_cancellation(streamed: bool) -> None:
    started, stopping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    visits: list[str] = []

    async def wait_for_catalog(*_: Any) -> ModelPatch:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            stopping.set()
            await release.wait()
        visits.append("finished")
        return ModelPatch(instructions="Use this price.")

    model = ScriptedModel([[assistant_message("Receipt")]])
    cashier = Agent(
        name="Cashier",
        model=model,
        plugins=[
            Plugin(name="prices", version="1", before_model=wait_for_catalog),
            Plugin(name="style", version="1", before_model=lambda *_: visits.append("style")),
        ],
    )
    settings = RunConfig(on_plugin_event=lambda e: visits.append(e.action))
    stream = Runner.run_streamed(cashier, "Order", run_config=settings) if streamed else None
    task = asyncio.create_task(
        consume_stream(stream)
        if stream is not None
        else Runner.run(cashier, "Order", run_config=settings)
    )

    try:
        await asyncio.wait_for(started.wait(), 3)
        if stream is None:
            task.cancel()
        else:
            stream.cancel()
        await asyncio.wait_for(stopping.wait(), 3)
        await assert_still_waiting(task)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

    if stream is None:
        assert task.cancelled()
    else:
        task.result()
    assert visits == ["finished"]
    assert not model.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("failure", ["in_callback", "in_returned_iterable"])
async def test_failure_identifies_the_publisher_without_exporting_its_payload(
    streamed: bool, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    private_note = "synthetic-publisher-note"

    def summaries() -> Iterator[Summary]:
        yield {"type": "summary_text", "text": "Order checked"}
        raise ValueError(private_note)

    def broken(*_: Any) -> ModelPatch:
        if failure == "in_callback":
            raise ValueError(private_note)
        return ModelPatch(input=[{"type": "reasoning", "id": "rs_1", "summary": summaries()}])

    events: list[PluginEvent] = []
    exceptions_at_observer: list[BaseException | None] = []

    def observe(event: PluginEvent) -> None:
        events.append(event)
        exceptions_at_observer.append(sys.exc_info()[1])
        raise RuntimeError(private_note)

    model = ScriptedModel([[assistant_message("Receipt")]])
    cashier = Agent(name="Cashier", model=model)
    settings = RunConfig(
        plugins=[Plugin(name="shop.labels", version="3", before_model=broken)],
        on_plugin_event=observe,
        trace_include_sensitive_data=True,
    )
    with pytest.raises(PluginError, match="shop.labels 3 .*before_model.*turn 1") as caught:
        if streamed:
            result = Runner.run_streamed(cashier, "Receipt", run_config=settings)
            await asyncio.wait_for(consume_stream(result), 3)
        else:
            await Runner.run(cashier, "Receipt", run_config=settings)

    assert not model.calls
    assert events == [PluginEvent("shop.labels", "3", 1, "before_model", "failed")]
    assert exceptions_at_observer == [None]
    error = caught.value
    assert error.__cause__ is None
    assert error.__context__ is None
    assert error.run_data is None
    exported = [span.export() for span in fetch_ordered_spans()]
    assert exported
    assert private_note not in repr(
        (error, vars(error), exported, [vars(r) for r in caplog.records])
    )
