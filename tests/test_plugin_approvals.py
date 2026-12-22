from __future__ import annotations

import asyncio
import gc
from collections.abc import Iterator
from contextvars import ContextVar, copy_context
from inspect import Parameter, signature
from typing import Any, get_type_hints
from weakref import ref

import pytest

from agents import Agent, FunctionTool, RunConfig, RunContextWrapper, Runner, RunState
from agents.decorators import tool
from agents.plugins import (
    Plugin,
    PluginConflictError,
    PluginContext,
    PluginDecision,
    PluginEntry,
    PluginError,
    PluginToolCall,
    RequiredChecks,
)
from agents.testing import ScriptedModel, function_call


def test_plugin_tool_call_annotations_resolve_for_runtime_validation() -> None:
    assert get_type_hints(PluginToolCall)["call_id"] is str
    assert get_type_hints(PluginToolCall.matches)["audited_tool"] is FunctionTool
    assert get_type_hints(RequiredChecks)["policy_id"] is str
    argument = signature(RequiredChecks).parameters["policy_id"]
    assert argument.kind == Parameter.KEYWORD_ONLY and argument.default == Parameter.empty


def finance_review(*exempt: FunctionTool, version: str) -> RequiredChecks[None]:
    def check(ctx: PluginContext[None], call: PluginToolCall) -> PluginDecision | None:
        if any(call.matches(audited) for audited in exempt):
            return None
        return PluginDecision.REVIEW

    return RequiredChecks(
        Plugin(name="finance.refunds", version=version, check_tool=check),
        policy_id="shop.refund.v1",
    )


class Entries(list[PluginEntry[None]]):
    reads = 0
    size_reads = 0

    def __len__(self) -> int:
        self.size_reads += 1
        return super().__len__()

    def __iter__(self) -> Iterator[PluginEntry[None]]:
        self.reads += 1
        return super().__iter__()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["run", "stream", "early_snapshots"])
async def test_snapshot_and_execution_share_one_installation(mode: str) -> None:
    effects: list[str] = []
    account = ContextVar("account", default="shop")

    from concurrent.futures import ThreadPoolExecutor
    from threading import get_ident

    till = get_ident()

    class Catalog(Entries):
        def __iter__(self) -> Iterator[PluginEntry[None]]:
            entries = super().__iter__()
            return entries if account.get() == "shop" and get_ident() == till else iter(())

    @tool
    def pay() -> str:
        effects.append("pay")
        return "Paid"

    model = ScriptedModel([[function_call("pay", {}, call_id="P")]])
    shop = Agent[None](name="Shop", tools=[pay], model=model)
    settings = RunConfig()
    local = Catalog([finance_review(version="1")])
    shared = Entries(
        [Plugin(name="receipt", version="1", before_model=lambda *_: effects.append("receipt"))]
    )
    shop.plugins, settings.plugins = local, shared
    if mode == "run":
        requests = (await Runner.run(shop, "Pay.", run_config=settings)).interruptions
    else:
        stream = Runner.run_streamed(shop, "Pay.", run_config=settings)
        assert not effects and local.reads == shared.reads == 0
        if mode == "early_snapshots":
            archive_worker = copy_context()
            archive_worker.run(account.set, "filing service")
            with ThreadPoolExecutor(max_workers=1) as pool:
                for _ in range(2):
                    with pytest.raises(PluginError, match="Finish reading the stream"):
                        pool.submit(archive_worker.run, stream.to_state).result(timeout=5)
            assert local.reads == shared.reads == 0
            assert not effects and not model.calls
        async for _ in stream.stream_events():
            pass
        requests = stream.interruptions
        first = stream.to_state().to_string()
        shop.plugins, settings.plugins = [], []
        assert stream.to_state().to_string() == first
        filed = await RunState.from_string(shop, first)
        with pytest.raises(PluginError, match="shop.refund"):
            await Runner.run(shop, filed)
    assert local.reads == shared.reads == 1
    assert requests[0].reviewers == ("finance.refunds",)
    assert effects == ["receipt"] and len(model.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [True, False], ids=["duplicate", "supplier-offline"])
async def test_failed_stream_stays_closed_when_shop_repairs_finance(conflict: bool) -> None:
    debits: list[int] = []

    @tool
    def refund() -> str:
        debits.append(40)
        return "Paid"

    class OfflineCatalog(Entries):
        def __iter__(self) -> Iterator[PluginEntry[None]]:
            yield from super().__iter__()
            raise OSError("Private account note")

    model = ScriptedModel([[function_call("refund", {}, call_id="R")]])
    shop = Agent[None](
        name="Shop", tools=[refund], model=model, tool_use_behavior="stop_on_first_tool"
    )
    finance = finance_review(version="1")
    catalog = Entries([finance, finance]) if conflict else OfflineCatalog([finance])
    shop.plugins = catalog
    stream = Runner.run_streamed(shop, "Refund me.")

    error = PluginConflictError if conflict else PluginError
    with pytest.raises(PluginError, match="Finish reading the stream"):
        stream.to_state()
    assert catalog.reads == 0
    with pytest.raises(error, match="Agent.plugins") as checkout:
        async for _ in stream.stream_events():
            pass
    assert "Private account note" not in str(checkout.value)
    assert catalog.reads == 1
    retained = ref(catalog), ref(finance.plugin)
    shop.plugins = []
    del catalog, finance
    with pytest.raises(PluginError, match="hasn't verified"):
        stream.to_state()
    gc.collect()
    assert all(item() is None for item in retained)
    assert not model.calls and debits == []

    shop.plugins = [finance_review(version="2")]
    next_order = (await Runner.run(shop, "Refund me.")).to_state()
    (request,) = next_order.get_interruptions()
    assert debits == []
    next_order.approve(request)
    assert (await Runner.run(shop, next_order)).final_output == "Paid"
    assert debits == [40]


@pytest.mark.asyncio
async def test_order_saved_before_runner_starts_keeps_finance() -> None:
    attempts: list[int] = []

    @tool
    def refund(amount: int) -> str:
        attempts.append(amount)
        return "Paid"

    shop = Agent[None](
        name="Shop",
        tools=[refund],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([[function_call("refund", {"amount": 5}, call_id="pay")]]),
    )
    finance = finance_review(version="1")
    entries = Entries([finance])
    prepared = shop.clone(plugins=entries)
    state = RunState(RunContextWrapper(context=None), "Return.", prepared)
    order = state.to_string()
    assert entries.size_reads == entries.reads == 1
    assert attempts == []

    state = await RunState.from_string(shop, order)
    with pytest.raises(PluginError, match=r"shop\.refund\.v1"):
        await Runner.run(shop, state)
    config = RunConfig(plugins=[finance_review(version="2")])
    held = await Runner.run(shop, state, run_config=config)
    (request,) = held.interruptions
    assert request.reviewers == ("finance.refunds",)
    assert attempts == []
    state = held.to_state()
    state.approve(request)
    await Runner.run(shop, state, run_config=config)
    assert attempts == [5]


@pytest.mark.asyncio
async def test_fresh_order_cannot_spend_another_orders_approval() -> None:
    attempts: list[str] = []

    @tool
    def pay() -> str:
        attempts.append("pay")
        return "paid"

    shop = Agent[Any](
        name="Shop",
        tools=[pay],
        model=ScriptedModel([[function_call("pay", {}, call_id="p")] for _ in range(2)]),
        plugins=[finance_review(version="1")],
        tool_use_behavior="stop_on_first_tool",
    )
    ledger = RunContextWrapper(context=None)
    first = await Runner.run(shop, "First order.", context=ledger)
    state = first.to_state()
    state.approve(first.interruptions[0])
    with pytest.raises(PluginError, match="fresh tool call ID"):
        await Runner.run(shop, "Second order.", context=ledger)
    assert not attempts
    await Runner.run(shop, state)
    assert attempts == ["pay"]


@pytest.mark.asyncio
async def test_open_call_is_reserved_while_a_check_is_awaiting() -> None:
    attempts: list[str] = []
    checking, finish = asyncio.Event(), asyncio.Event()

    async def review(ctx: PluginContext[None], call: PluginToolCall) -> PluginDecision:
        checking.set()
        await finish.wait()
        return PluginDecision.REVIEW

    @tool
    def pay() -> str:
        attempts.append("pay")
        return "paid"

    shop = Agent[Any](
        name="Shop",
        tools=[pay],
        model=ScriptedModel([[function_call("pay", {}, call_id="p")] for _ in range(2)]),
        tool_use_behavior="stop_on_first_tool",
    )
    config = RunConfig(plugins=[Plugin(name="finance", version="1", check_tool=review)])
    ledger = RunContextWrapper(context=None)
    first = asyncio.create_task(Runner.run(shop, "Check.", context=ledger, run_config=config))
    try:
        await asyncio.wait_for(checking.wait(), timeout=5)
        with pytest.raises(PluginError) as collision:
            await Runner.run(shop, "Unrelated order.", context=ledger)
        assert "Before retrying, check whether it took effect" in str(collision.value)
        assert "For a different action, use a fresh tool call ID" in str(collision.value)
    finally:
        finish.set()
        paused = await asyncio.wait_for(first, timeout=5)
    assert not attempts
    state = paused.to_state()
    state.approve(paused.interruptions[0])
    await Runner.run(shop, state, run_config=config)
    assert attempts == ["pay"]


@pytest.mark.asyncio
@pytest.mark.parametrize("install", ["run", "agent"])
async def test_resume_before_refund_proposal(install: str) -> None:
    attempts: list[str] = []

    def worker(model: ScriptedModel, version: str) -> tuple[Agent[None], RunConfig]:
        @tool(needs_approval=True)
        def address() -> str:
            attempts.append("address")
            return "Address verified."

        @tool
        def refund(amount: int) -> str:
            attempts.append(f"refund {amount}")
            return f"Refunded {amount}."

        specialist = Agent[None](
            name="specialist",
            model=ScriptedModel([[function_call("refund", {"amount": 15}, call_id="payment")]]),
            tools=[refund],
            tool_use_behavior="stop_on_first_tool",
        )
        delegate = specialist.as_tool("delegate", "Resolve the order", run_config=RunConfig())
        finance = [finance_review(address, delegate, version=version)]
        shop = Agent[None](
            name="shop",
            model=model,
            plugins=finance if install == "agent" else (),
            tools=[address, delegate],
            tool_use_behavior={"stop_at_tool_names": ["delegate"]},
        )
        return shop, RunConfig(tracing_disabled=True, plugins=finance if install == "run" else ())

    first, config = worker(
        ScriptedModel([[function_call("address", {}, call_id="verify")]]), "1.0.0"
    )
    result = await Runner.run(first, "My order arrived damaged.", run_config=config)
    assert [i.tool_name for i in result.interruptions] == ["address"]
    order = result.to_state().to_string()
    assert attempts == []

    next_model = ScriptedModel(
        [[function_call("delegate", {"input": "Resolve the order"}, call_id="transfer")]]
    )
    second, today = worker(next_model, "1.0.1")
    state = await RunState.from_string(second, order)
    state.approve(state.get_interruptions()[0])
    installed = second.plugins
    second.plugins = ()
    with pytest.raises(PluginError, match=r"shop\.refund\.v1"):
        await Runner.run(second, state, run_config=RunConfig(tracing_disabled=True))
    assert next_model.calls == ()
    assert attempts == []

    second.plugins = installed
    held = await Runner.run(second, state, run_config=today)
    assert [i.tool_name for i in held.interruptions] == ["refund"]
    assert attempts == ["address"]

    state = await RunState.from_string(second, held.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    paid = await Runner.run(second, state, run_config=today)
    assert paid.interruptions == []
    assert attempts == ["address", "refund 15"]
    assert paid.final_output == "Refunded 15."
