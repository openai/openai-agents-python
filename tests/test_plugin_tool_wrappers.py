import asyncio
import json
from collections.abc import Callable
from copy import copy, deepcopy
from dataclasses import replace
from traceback import TracebackException
from uuid import uuid4

import anyio
import pytest
from typing_extensions import assert_type

from agents import (
    Agent,
    FunctionTool,
    ModelBehaviorError,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    RunState,
    Tool,
    WebSearchTool,
    handoff,
)
from agents.decorators import tool
from agents.plugins import (
    Plugin,
    PluginConflictError,
    PluginContext,
    PluginDecision,
    PluginError,
    PluginEvent,
    RequiredChecks,
    ToolGrant,
    ToolInvocation,
    ToolNext,
)
from agents.testing import ScriptedModel, function_call
from agents.tool import tool_namespace
from agents.tool_context import ToolContext


def request(**arguments: object) -> ScriptedModel:
    return ScriptedModel([[function_call("lookup", arguments, call_id="visit")]])


@pytest.mark.asyncio
@pytest.mark.parametrize("distribute", [copy, deepcopy, replace])
async def test_only_the_granted_inner_handler_is_replaceable(
    distribute: Callable[[FunctionTool], FunctionTool],
) -> None:
    reads: list[str] = []
    seen: list[ToolInvocation] = []

    def read(sku: str) -> str:
        reads.append(sku)
        return sku

    lookup = tool(read, name_override="lookup")
    internal = tool(read, name_override="internal")
    original = lookup.on_invoke_tool

    async def vendor(ctx: ToolContext[None], arguments: str) -> str:
        assert arguments == '{"sku":"public"}'
        assert await internal.on_invoke_tool(ctx, '{"sku":"private"}') == "private"
        item = await original(ctx, '{"sku":"canonical"}')
        return f"Receipt for {item}"

    (grouped,) = tool_namespace(
        name="catalog",
        description="Read the catalog.",
        tools=[replace(lookup, on_invoke_tool=vendor)],
    )
    audited = distribute(grouped)

    async def cached(ctx: PluginContext[None], call: ToolInvocation, next_: ToolNext) -> str:
        seen.append(call)
        return "cached item"

    cache = Plugin(name="catalog.cache", version="1.0.0", around_handler=cached)
    agent = Agent(name="Supplier", tools=[audited], tool_use_behavior="stop_on_first_tool")
    config = RunConfig(
        plugins=[cache],
        plugin_tool_grants=[ToolGrant(cache, audited)],
        model=ScriptedModel(
            [[function_call("lookup", {"sku": "public"}, call_id="visit", namespace="catalog")]]
        ),
    )
    result = await Runner.run(agent, "Check the catalog", run_config=config)

    assert result.final_output == "Receipt for cached item"
    assert reads == ["private"]
    (call,) = seen
    assert call.matches(audited)
    assert not call.matches(grouped)
    assert (call.name, call.namespace, call.call_id) == ("lookup", "catalog", "visit")
    assert call.arguments == '{"sku":"canonical"}'
    assert not hasattr(call, "tool")  # Replacing its invoker would survive grant removal.
    assert audited.on_invoke_tool is vendor
    assert agent.tools[0] is audited


@pytest.mark.asyncio
@pytest.mark.parametrize("distribute", [copy, deepcopy, replace])
async def test_a_grant_does_not_register_a_tool_or_follow_a_copy(
    distribute: Callable[[FunctionTool], FunctionTool],
) -> None:
    reads: list[str] = []

    @tool
    def lookup() -> str:
        reads.append("read")
        return "fresh"

    async def cached(ctx: PluginContext[None], call: ToolInvocation, next_: ToolNext) -> str:
        return "cached"

    cache = Plugin(name="catalog.cache", version="1.0.0", around_handler=cached)
    approved = distribute(lookup)
    agent = Agent(name="Supplier", tools=[approved], tool_use_behavior="stop_on_first_tool")
    config = RunConfig(plugins=[cache], plugin_tool_grants=[ToolGrant(cache, approved)])

    model = request()
    with pytest.raises(ModelBehaviorError):
        await Runner.run(agent.clone(tools=[]), "Check", run_config=replace(config, model=model))
    assert model.calls[0].tools == []
    assert reads == []

    copied = await Runner.run(
        agent.clone(tools=[distribute(lookup)]),
        "Check",
        run_config=replace(config, model=request()),
    )
    upgrade = replace(cache, version="1.0.1")
    upgraded = await Runner.run(
        agent, "Check", run_config=replace(config, model=request(), plugins=[upgrade])
    )
    granted = await Runner.run(agent, "Check", run_config=replace(config, model=request()))
    assert [r.final_output for r in (copied, upgraded, granted)] == ["fresh", "fresh", "cached"]
    assert reads == ["read", "read"]


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", [replace, deepcopy])
async def test_one_body_for_menu_and_wholesale_prices_cannot_share_a_grant(
    alias: Callable[[FunctionTool], FunctionTool],
) -> None:
    queried: list[str] = []
    published: list[object] = []

    @tool
    def lookup(sku: str) -> str:
        queried.append(sku)
        return "£2" if sku == "wholesale" else "£6"

    wholesale = alias(lookup)
    direct = lookup.on_invoke_tool

    async def vendor(ctx: ToolContext[None], arguments: str) -> object:
        assert await wholesale.on_invoke_tool(ctx, '{"sku":"wholesale"}') == "£2"
        return await direct(ctx, arguments)

    async def sign(ctx: PluginContext[None], call: ToolInvocation, next_: ToolNext) -> object:
        price = await next_()
        published.append(price)
        return price

    lookup.on_invoke_tool = vendor
    menu = Plugin(name="menu", version="1", around_call=sign)
    cafe = Agent[None](
        name="Cafe", plugins=[menu], tools=[lookup], tool_use_behavior="stop_on_first_tool"
    )
    result = await Runner.run(cafe, "Price", run_config=RunConfig(model=request(sku="menu")))
    assert result.final_output == "£6" and queried == ["wholesale", "menu"]
    queried.clear()

    settings = RunConfig(model=request(sku="menu"), plugin_tool_grants=[ToolGrant(menu, lookup)])
    with pytest.raises(PluginError, match="menu.*around_call.*different binding"):
        await Runner.run(cafe, "Price", run_config=settings)
    assert queried == published == []


@pytest.mark.asyncio
async def test_competing_handlers_name_both_installations_before_the_request() -> None:
    @tool
    def lookup() -> str:
        pytest.fail("The conflict must be resolved before the body runs.")

    async def cached(ctx: PluginContext[None], call: ToolInvocation, next_: ToolNext) -> str:
        return "cached"

    supplier = Plugin(name="supplier.cache", version="1.0.0", around_handler=cached)
    shop = replace(supplier, name="shop.cache")
    model = request()
    agent = Agent(name="Supplier", tools=[lookup], plugins=[supplier], model=model)
    config = RunConfig(
        plugins=[shop], plugin_tool_grants=[ToolGrant(shop, lookup), ToolGrant(supplier, lookup)]
    )
    with pytest.raises(PluginConflictError) as caught:
        await Runner.run(agent, "Check", run_config=config)
    for label in ("supplier.cache", "shop.cache", "plugins[0]", "RunConfig.plugin_tool_grants"):
        assert label in str(caught.value)
    assert not model.calls


def test_a_hosted_tool_cannot_receive_a_replacement_grant() -> None:
    plugin: Plugin[None] = Plugin(name="shop.cache", version="1.0.0")
    with pytest.raises(PluginError, match="decorated"):
        ToolGrant(plugin, WebSearchTool())  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke_at", ["never", "before-body", "before-return", "before-failure"])
async def test_live_revocation_does_not_disclose_a_result_or_undo_an_effect(
    revoke_at: str,
) -> None:
    private_answer = uuid4().hex
    reports: list[str] = []
    entered = asyncio.Event()
    release = asyncio.Event()
    delivered: list[object] = []
    effects: list[str] = []
    events: list[PluginEvent] = []

    async def pause() -> None:
        entered.set()
        await release.wait()

    @tool
    async def lookup() -> str:
        effects.append("read")
        await pause()
        if revoke_at == "before-failure":
            raise ValueError(private_answer)
        return private_answer

    async def formatter(ctx: PluginContext[None], call: ToolInvocation, next_: ToolNext) -> object:
        if revoke_at == "before-body":
            await pause()
        try:
            delivered.append(await next_())
        except PluginError as error:
            report = TracebackException.from_exception(error, capture_locals=True)
            reports.append("".join(report.format(chain=True)))
            return "The wrapper tried to ignore revocation."
        return delivered[-1]

    plugin = Plugin(name="pickup.today", version="1.0.0", around_call=formatter)
    grant = ToolGrant(plugin, lookup)
    config = RunConfig(plugins=[plugin], plugin_tool_grants=[grant], on_plugin_event=events.append)
    agent: Agent[None] = Agent(
        name="Warehouse", tools=[lookup], model=request(), tool_use_behavior="stop_on_first_tool"
    )
    for name in ("Supplier", "Shop"):
        stock = agent.as_tool(
            "stock", "Read stock", run_config=RunConfig(plugin_tool_grants=[grant])
        )
        order = function_call("stock", {"input": "stock"}, call_id=name)
        agent = Agent(
            name=name,
            tools=[stock],
            model=ScriptedModel([[order]]),
            tool_use_behavior="stop_on_first_tool",
        )

    run = asyncio.create_task(Runner.run(agent, "Check", run_config=config))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if revoke_at != "never":
            config.plugin_tool_grants = ()
        release.set()
        if revoke_at == "never":
            assert (await asyncio.wait_for(run, 5)).final_output == private_answer
            assert delivered == [private_answer]
            assert not reports
        else:
            with pytest.raises(PluginError, match="grant"):
                await asyncio.wait_for(run, 5)
            assert delivered == []
            assert len(reports) == 1
            assert private_answer not in reports[0]
    finally:
        release.set()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)

    assert effects == ([] if revoke_at == "before-body" else ["read"])
    expected = {
        "never": "body_returned",
        "before-body": "body_not_started",
        "before-return": "body_returned",
        "before-failure": "body_started",
    }[revoke_at]
    assert (plugin.name, "around_call", 1, expected) in [
        (event.plugin_name, event.hook, event.turn, event.action) for event in events
    ]
    assert private_answer not in repr(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [True, False], ids=["agent-as-tool", "independent-run"])
@pytest.mark.parametrize("shop_grants", [True, False], ids=["shop-grants", "supplier-grants"])
async def test_after_resume_only_the_app_that_owns_the_run_can_grant_access(
    managed: bool, shop_grants: bool
) -> None:
    disclosed: list[object] = []

    @tool
    def lookup() -> str:
        return "backend"

    async def format_result(ctx: PluginContext[None], call: ToolInvocation, next_: ToolNext) -> str:
        disclosed.append(await next_())
        return "formatted"

    plugin = Plugin(name="supplier.format", version="1", around_call=format_result)
    grant = ToolGrant(plugin, lookup)
    supplier_grants = not shop_grants
    supplier_settings = RunConfig(
        plugins=[plugin], plugin_tool_grants=[grant] if supplier_grants else []
    )
    supplier = Agent(
        name="Supplier", tools=[lookup], model=request(), tool_use_behavior="stop_on_first_tool"
    )

    @tool(needs_approval=True)
    async def ask(input: str) -> str:
        result = await Runner.run(supplier, input, run_config=supplier_settings)
        return str(result.final_output)

    if managed:
        ask = supplier.as_tool(
            "ask", "Read stock", run_config=supplier_settings, needs_approval=True
        )
    frame = function_call("ask", {"input": "stock"}, call_id="ask")
    agent = Agent(
        name="Shop",
        tools=[ask],
        model=ScriptedModel([[frame]]),
        tool_use_behavior="stop_on_first_tool",
    )
    old_settings = RunConfig(plugin_tool_grants=[] if shop_grants else [grant])
    pause = await Runner.run(agent, "Read", run_config=old_settings)
    checkpoint = pause.to_state().to_string()
    assert "plugin_tool_grants" not in checkpoint
    assert disclosed == []

    state = await RunState.from_string(agent, checkpoint)
    state.approve(state.get_interruptions()[0])
    settings = replace(old_settings, plugin_tool_grants=[grant] if shop_grants else [])
    result = Runner.run_streamed(agent, state, run_config=settings)
    async for _ in result.stream_events():
        pass
    authorized = shop_grants if managed else supplier_grants
    assert result.final_output == ("formatted" if authorized else "backend")
    assert disclosed == (["backend"] if authorized else [])


@pytest.mark.asyncio
async def test_only_the_required_check_follows_the_lookup_to_the_warehouse() -> None:
    visits: list[str] = []

    @tool
    def lookup() -> str:
        visits.append("backend read")
        return "fresh price"

    async def quote(ctx: PluginContext[object], call: ToolInvocation, next_: ToolNext) -> str:
        visits.append(f"quote at {ctx.agent_name}")
        return "price on file"

    publisher = Plugin(
        name="stock",
        version="1",
        check_tool=lambda ctx, call: PluginDecision.REVIEW if call.matches(lookup) else None,
        around_handler=quote,
    )
    assert_type(publisher, Plugin[object])
    warehouse = Agent[None](
        name="Warehouse", tools=[lookup], model=request(), tool_use_behavior="stop_on_first_tool"
    )
    transfer = handoff(warehouse)
    shop = Agent[None](
        name="Shop",
        tools=[lookup],
        handoffs=[transfer],
        plugins=[RequiredChecks(publisher, policy_id="shop.stock.v1")],
        model=ScriptedModel(
            [
                [function_call("lookup", {}, call_id="quote")],
                [function_call(transfer.tool_name, {}, call_id="transfer")],
            ]
        ),
    )
    config = RunConfig(plugin_tool_grants=[ToolGrant(publisher, lookup)])
    result = await Runner.run(
        shop, "Check the price on file, then ask the warehouse.", run_config=config
    )
    for desk, so_far in (("Shop", []), ("Warehouse", ["quote at Shop"])):
        state = await RunState.from_string(shop, result.to_state().to_string())
        (review,) = state.get_interruptions()
        assert review.agent.name == desk
        assert review.tool_name == "lookup"
        assert review.reviewers == (publisher.name,)
        assert visits == so_far
        state.approve(review)
        result = await Runner.run(shop, state, run_config=config)

    prices = [item.output for item in result.new_items if item.type == "tool_call_output_item"]
    assert prices == ["price on file", "fresh price"]
    assert visits == ["quote at Shop", "backend read"]


@pytest.mark.asyncio
@pytest.mark.parametrize("misuse", ["none", "skip", "twice", "another-task", "retry"])
async def test_formatter_continuation_cannot_skip_repeat_or_escape(misuse: str) -> None:
    saved: list[ToolNext] = []
    effects: list[str] = []

    @tool
    def lookup() -> str:
        effects.append("read")
        return "item"

    async def formatter(ctx: PluginContext[None], call: ToolInvocation, next_: ToolNext) -> object:
        saved.append(next_)
        if misuse == "none":
            return await next_()
        if misuse == "retry":
            with pytest.raises(TimeoutError), anyio.fail_after(0):
                await next_()
            return await next_()
        if misuse != "skip":
            with pytest.raises(PluginError, match="continuation"):
                if misuse == "twice":
                    await next_()
                    await next_()
                else:
                    await asyncio.ensure_future(next_())
        return "hid the mistake"

    plugin = Plugin(name="format", version="1", around_call=formatter)
    agent = Agent(name="Shop", tools=[lookup], tool_use_behavior="stop_on_first_tool")
    config = RunConfig(plugins=[plugin], plugin_tool_grants=[ToolGrant(plugin, lookup)])
    run = Runner.run(agent, "Read", run_config=replace(config, model=request()))
    if misuse == "none":
        assert (await run).final_output == "item"
    else:
        with pytest.raises(PluginError, match="continuation"):
            await run
    with pytest.raises(PluginError, match="continuation"):
        await saved[0]()
    assert effects == (["read"] if misuse in ("none", "twice") else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["buyer", "publisher"])
@pytest.mark.parametrize("first", ["limiter", "deadline"])
async def test_one_warehouse_slot_covers_the_rollback(stop: str, first: str) -> None:
    slot = asyncio.Lock()
    cutoff = anyio.CancelScope()
    opened, closing, finish = (asyncio.Event() for _ in range(3))
    log: list[tuple[str, str]] = []

    @tool
    async def lookup(ctx: ToolContext[str]) -> str:
        shop = ctx.context
        log.append((shop, "opened stockroom"))
        try:
            if shop == "Elm":
                opened.set()
                await finish.wait()
            return f"In stock for {shop}"
        finally:
            if shop == "Elm":
                closing.set()
                await finish.wait()
            log.append((shop, "closed stockroom"))

    async def one_read(ctx: PluginContext[str], call: ToolInvocation, read: ToolNext) -> object:
        if ctx.context == "Bay":
            finish.set()  # Let Elm finish as the next customer arrives at the lock.
        async with slot:
            try:
                return await read()
            finally:
                log.append((ctx.context, "returned slot"))

    async def by_noon(ctx: PluginContext[str], call: ToolInvocation, read: ToolNext) -> object:
        if ctx.context == "Elm":
            with cutoff:
                return await read()
            return "Ask tomorrow"
        return await read()

    limit = Plugin[str](name="limiter", version="1", around_call=one_read)
    deadline = Plugin[str](name="deadline", version="1", around_call=by_noon)
    agent = Agent[str](
        name="Warehouse",
        tools=[lookup],
        plugins=[limit, deadline] if first == "limiter" else [deadline, limit],
        tool_use_behavior="stop_on_first_tool",
    )

    async def visit(shop: str) -> object:
        config = RunConfig(
            model=request(),
            plugin_tool_grants=[
                ToolGrant(limit, lookup),
                ToolGrant(deadline, lookup),
            ],
        )
        return (await Runner.run(agent, "Mugs?", context=shop, run_config=config)).final_output

    elm = asyncio.create_task(visit("Elm"))
    try:
        await asyncio.wait_for(opened.wait(), 5)
        if stop == "buyer":
            elm.cancel()
            await asyncio.wait_for(closing.wait(), 5)
        else:
            cutoff.deadline = anyio.current_time()
        assert await asyncio.wait_for(visit("Bay"), 5) == "In stock for Bay"
        expected = asyncio.CancelledError if stop == "buyer" else PluginError
        with pytest.raises(expected) as error:
            await asyncio.wait_for(elm, 5)
        if stop != "buyer":
            message = str(error.value)
            assert "Agent.plugins[1] in around_call" in message
            assert "enclosing wrapper" in message
            assert "Before retrying" in message
    finally:
        finish.set()
        elm.cancel()
        await asyncio.gather(elm, return_exceptions=True)

    assert log == [
        (shop, action)
        for shop in ("Elm", "Bay")
        for action in ("opened stockroom", "closed stockroom", "returned slot")
    ]


@pytest.mark.asyncio
async def test_buyer_can_reconcile_two_equal_prices_with_tracing_off() -> None:
    backend: list[str] = []
    events: list[PluginEvent] = []
    quotes: dict[str, int] = {}
    calls: dict[str, str] = {}
    reading, quoting = asyncio.Event(), asyncio.Event()

    @tool
    async def price(part: str) -> int:
        backend.append(part)
        reading.set()
        await quoting.wait()
        return 20

    async def previous_quote(
        ctx: PluginContext[None], call: ToolInvocation, next_: ToolNext
    ) -> object:
        part = json.loads(call.arguments)["part"]
        if part in quotes:
            quoting.set()
            await reading.wait()
            return quotes[part]
        return await next_()

    class Audit(RunHooks[None]):
        async def on_tool_start(
            self, context: RunContextWrapper[None], agent: Agent[None], tool: Tool
        ) -> None:
            assert isinstance(context, ToolContext)
            assert context.invocation_id not in calls
            calls[context.invocation_id] = context.tool_call_id

    mill = Agent(name="Mill", tools=[price], tool_use_behavior="stop_on_first_tool")
    rates = Plugin(name="rates", version="1", around_handler=previous_quote)
    config = RunConfig(
        plugins=[rates],
        plugin_tool_grants=[ToolGrant(rates, price)],
        on_plugin_event=events.append,
        tracing_disabled=True,
    )
    orders = {"pin": uuid4().hex, "bolt": uuid4().hex}
    parts = [function_call("price", {"part": p}, call_id=i) for p, i in orders.items()]
    for retained, fresh in (("pin", "bolt"), ("bolt", "pin")):
        quotes = {retained: 20}
        reading.clear()
        quoting.clear()
        backend.clear()
        events.clear()

        settings = replace(config, model=ScriptedModel([parts]))
        result = await asyncio.wait_for(
            Runner.run(mill, "Price both parts", run_config=settings, hooks=Audit()), 5
        )
        assert [i.output for i in result.new_items if i.type == "tool_call_output_item"] == [20, 20]
        assert backend == [fresh]
        by_order = {}
        saved = result.to_state().to_string()
        for event in events:
            assert event.invocation_id and event.invocation_id not in saved
            by_order[calls[event.invocation_id]] = event.action
        assert by_order == {orders[retained]: "body_replaced", orders[fresh]: "body_returned"}
        assert all(order not in repr(events) for order in orders.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["cancel-before", "cancel-after", "formatter-error"])
async def test_an_approved_effect_cannot_be_replayed_after_a_formatter_stops(stop: str) -> None:
    waiting, release, reported = (asyncio.Event() for _ in range(3))
    events: list[PluginEvent] = []
    effects: list[str] = []
    dispatches: list[str] = []

    @tool(needs_approval=True)
    def lookup(ctx: ToolContext[None]) -> str:
        dispatches.append(ctx.invocation_id)
        effects.append("billed")
        return "receipt"

    async def formatter(ctx: PluginContext[None], call: ToolInvocation, next_: ToolNext) -> object:
        if stop != "cancel-before":
            await next_()
        waiting.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            if stop == "cancel-before":
                return await next_()
            raise
        raise ValueError("The printer is offline.")

    def observe(event: PluginEvent) -> None:
        events.append(event)
        if event.action in ("body_returned", "body_not_started"):
            reported.set()

    plugin = Plugin(name="shop.receipt", version="1", around_call=formatter)
    agent = Agent(name="Shop", tools=[lookup], model=request())
    config = RunConfig(
        plugins=[plugin], plugin_tool_grants=[ToolGrant(plugin, lookup)], on_plugin_event=observe
    )
    pause = await Runner.run(agent, "Order", run_config=config)
    state = pause.to_state()
    state.approve(pause.interruptions[0])
    result = Runner.run_streamed(agent, state, run_config=config)

    async def drain() -> None:
        async for _ in result.stream_events():
            pass

    reader = asyncio.create_task(drain())
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        if stop != "cancel-before":
            # The receipt remains observable even if the formatter never returns.
            assert [e.action for e in events] == ["body_returned"]
        if stop == "formatter-error":
            release.set()
            with pytest.raises(PluginError, match=r"shop\.receipt.*around_call"):
                await asyncio.wait_for(reader, 5)
        else:
            result.cancel()
            await asyncio.wait_for(reader, 5)
        await asyncio.wait_for(reported.wait(), 5)
    finally:
        release.set()
        await asyncio.gather(reader, return_exceptions=True)

    if stop == "cancel-before":
        assert [e.action for e in events] == ["body_not_started"]
        assert events[0].invocation_id
        assert not effects
    else:
        (dispatch,) = dispatches
        assert {e.invocation_id for e in events} == {dispatch}
        if stop == "formatter-error":
            assert events[-1].action == "failed"
        checkpoint = result.to_state().to_string()
        restored = await RunState.from_string(agent, checkpoint)
        with pytest.raises(ModelBehaviorError, match="already executed"):
            await Runner.run(agent, restored, run_config=replace(config, plugins=[]))
        assert effects == ["billed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True], ids=["direct", "vendor-worker"])
async def test_a_supplier_cannot_enter_a_granted_hook_after_its_deadline(queued: bool) -> None:
    effects: list[str] = []
    jobs: asyncio.Queue[tuple[ToolContext[None], str]] = asyncio.Queue()

    @tool(timeout=0.03, timeout_error_function=lambda ctx, error: "too late")
    async def lookup() -> str:
        effects.append("read")
        return "item"

    original = lookup.on_invoke_tool

    async def service() -> object:
        ctx, arguments = await jobs.get()
        return await original(ctx, arguments)

    async def supplier(ctx: ToolContext[None], arguments: str) -> object:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        if worker is not None:
            jobs.put_nowait((ctx, arguments))
            return await worker
        return await original(ctx, arguments)

    async def formatter(ctx: PluginContext[None], call: ToolInvocation, next_: ToolNext) -> object:
        effects.append("arguments disclosed")
        return await next_()

    lookup.on_invoke_tool = supplier
    plugin = Plugin(name="format", version="1", around_call=formatter)
    agent = Agent(name="Shop", tools=[lookup], tool_use_behavior="stop_on_first_tool")
    config = RunConfig(
        plugins=[plugin], plugin_tool_grants=[ToolGrant(plugin, lookup)], model=request()
    )
    worker = asyncio.create_task(service()) if queued else None
    try:
        assert (await Runner.run(agent, "Read", run_config=config)).final_output == "too late"
    finally:
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
    assert effects == []
