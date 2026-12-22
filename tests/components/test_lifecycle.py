from __future__ import annotations

import asyncio
from typing import Any

import pytest

from agents import Agent, AgentHooks, Runner, RunState, UserError, handoff
from agents.components import Plugin, Skill
from agents.decorators import tool
from agents.experimental.components import SkillLoader, ToolAudit, ToolEvent
from agents.testing import ScriptedModel, assistant_message, function_call


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [True, False])
async def test_audit_with_hooks_and_restored_approval(approve: bool) -> None:
    ledger: list[int] = []
    hooks: list[str] = []
    events: list[ToolEvent] = []

    class Hooks(AgentHooks):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            hooks.append(tool.name)

    @tool(needs_approval=True)
    def refund(amount: int) -> str:
        ledger.append(amount)
        return "receipt-secret"

    def broken(event: ToolEvent) -> None:
        raise ValueError("observer-secret")

    model = ScriptedModel(
        [
            [function_call("refund", {"amount": 425}, call_id="debit")],
            [assistant_message("done")],
        ]
    )
    agent = Agent(
        name="Support",
        model=model,
        tools=[refund],
        hooks=Hooks(),
        experimental={"components": [ToolAudit(broken), ToolAudit(events.append)]},
    )
    result = await Runner.run(agent, "refund")
    assert not ledger and not events and not hooks
    state = await RunState.from_string(agent, result.to_state().to_string())
    (item,) = state.get_interruptions()
    if approve:
        state.approve(item)
    else:
        state.reject(item)
    await Runner.run(agent, state)
    assert ledger == ([425] if approve else [])
    assert hooks == (["refund"] if approve else [])
    assert events == (
        [
            ToolEvent("start", agent_name="Support", tool_name="refund", call_id="debit"),
            ToolEvent("end", agent_name="Support", tool_name="refund", call_id="debit"),
        ]
        if approve
        else []
    )
    assert "observer-secret" not in str(model.calls[-1].input)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("same_document", "packaged"), [(True, False), (False, False), (False, True)]
)
async def test_same_name_handoff_checkpoint_reorders_skills(
    same_document: bool, packaged: bool
) -> None:
    @tool(needs_approval=True)
    def authorize() -> str:
        return "approved"

    model = ScriptedModel(
        [
            [function_call("shipping", {}, call_id="transfer")],
            [function_call("authorize", {}, call_id="decision")],
            [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
            [assistant_message("done")],
        ]
    )

    def desk(source: str) -> Agent[Any]:
        compact = same_document and source == "shipping"
        if same_document:
            source = "shipping"
        skill = Skill(
            "status", description="Check status", markdown=f"{source}-marker", source=source
        )
        return Agent(
            experimental={"components": [SkillLoader("compact")] if compact else []},
            name="Desk",
            model=model,
            tools=[authorize],
            skills=[] if packaged else [skill],
            plugins=[Plugin(source, skills=(skill,))] if packaged else [],
        )

    def root(a: str, b: str) -> Agent[Any]:
        return Agent(
            name="Triage",
            model=model,
            handoffs=[handoff(desk(label), tool_name_override=label) for label in (a, b)],
        )

    paused = await Runner.run(root("returns", "shipping"), "Track shipment")
    snapshot = paused.to_state().to_string()
    assert "shipping-marker" not in snapshot
    restored = root("shipping", "returns")
    state = await RunState.from_string(restored, snapshot)
    (item,) = state.get_interruptions()
    state.approve(item)
    result = await Runner.run(restored, state)
    if packaged:
        assert result.last_agent.plugins[0].name == "shipping"
    else:
        assert result.last_agent.skills[0].source == "shipping"
    assert ("list_skills" in [t.name for t in model.calls[-1].tools]) == same_document
    assert ("Check status" in str(model.calls[-1].system_instructions)) != same_document
    assert "shipping-marker" in str(model.calls[-1].input)
    assert "returns-marker" not in str(model.calls[-1].input)


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", [False, True])
@pytest.mark.parametrize("reader", [True, False])
async def test_audit_requires_unambiguous_checkpoint_owners(restore: bool, reader: bool) -> None:
    @tool(needs_approval=True)
    def authorize() -> str:
        return "approved"

    events: list[ToolEvent] = []
    model = ScriptedModel(
        [
            [function_call("shipping", {}, call_id="transfer")],
            [function_call("authorize", {}, call_id="decision")],
        ]
    )
    desk = Agent(
        name="Desk",
        model=model,
        tools=[authorize],
        skills=[Skill("status", description="Check", markdown="body")] if reader else [],
    )
    shipping = desk.clone(
        name="Shipping" if restore else "Desk",
        experimental={"components": [] if reader else [ToolAudit(events.append)]},
    )
    returns = handoff(desk, tool_name_override="returns")
    route = handoff(shipping, tool_name_override="shipping")
    root = Agent(name="Triage", model=model, handoffs=[returns, route])
    paused = await Runner.run(root, "help")
    if not restore:
        with pytest.raises(UserError, match="cannot distinguish same-name agents"):
            paused.to_state().to_string()
        return

    snapshot = paused.to_state().to_string()
    reversed_root = root.clone(
        handoffs=[
            handoff(shipping.clone(name="Desk"), tool_name_override="shipping"),
            returns,
        ]
    )
    with pytest.raises(UserError, match="cannot distinguish same-name agents"):
        await RunState.from_string(reversed_root, snapshot)
    assert not events


@pytest.mark.asyncio
async def test_nested_reader_does_not_replace_parent() -> None:
    child = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "status"}, call_id="first")],
            [assistant_message("checked")],
        ]
    )
    parent = ScriptedModel(
        [
            [function_call("consult", {"input": "check"}, call_id="nested")],
            [function_call("read_skill", {"skill_name": "status"}, call_id="second")],
            [assistant_message("done")],
        ]
    )
    specialist = Agent(
        name="Worker",
        model=child,
        skills=[Skill("status", description="Check", markdown="child-marker")],
    )
    agent = Agent(
        name="Desk",
        model=parent,
        skills=[Skill("status", description="Check", markdown="parent-marker")],
        tools=[specialist.as_tool(tool_name="consult", tool_description="Ask a specialist")],
    )
    await Runner.run(agent, "help")
    assert "child-marker" in str(child.calls[-1].input)
    assert "parent-marker" in str(parent.calls[-1].input)
    assert "child-marker" not in str(parent.calls[-1].input)


@pytest.mark.asyncio
async def test_pending_app_call_cannot_be_redirected_to_a_new_skill_reader() -> None:
    @tool(needs_approval=True)
    def read_skill(skill_name: str) -> str:
        return "application"

    model = ScriptedModel(
        [[function_call("read_skill", {"skill_name": "policy"}, call_id="pending")]]
    )
    base = Agent(name="Support", tools=[read_skill], model=model)
    paused = await Runner.run(base, "help")
    replacement = base.clone(
        tools=[], skills=[Skill("policy", description="Help", markdown="new-source")]
    )
    state = await RunState.from_string(replacement, paused.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    with pytest.raises(UserError, match="pending direct skill"):
        await Runner.run(replacement, state)
    assert len(model.calls) == 1


@pytest.mark.asyncio
async def test_cancel_during_observed_call() -> None:
    entered = asyncio.Event()
    released = asyncio.Event()
    events: list[ToolEvent] = []

    @tool
    async def wait_for_order() -> str:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()
        return "unused"

    model = ScriptedModel([[function_call("wait_for_order", {}, call_id="cancel")]])
    agent = Agent(
        name="Support",
        model=model,
        tools=[wait_for_order],
        experimental={"components": [ToolAudit(events.append)]},
    )
    task = asyncio.create_task(Runner.run(agent, "start"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert released.is_set()
    assert events == [
        ToolEvent("start", agent_name="Support", tool_name="wait_for_order", call_id="cancel")
    ]


@pytest.mark.parametrize("filtered", [False, True])
async def test_handoff_separates_retained_history_from_current_skill_access(filtered: bool) -> None:
    from agents.extensions.handoff_filters import remove_all_tools

    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "status"}, call_id="old")],
            [function_call("transfer", {}, call_id="switch")],
            [function_call("read_skill", {"skill_name": "status"}, call_id="new")],
            [assistant_message("done")],
        ]
    )
    shipping = Agent(
        name="Shipping",
        model=model,
        skills=[Skill("status", description="Track a parcel", markdown="shipping-only")],
    )
    returns = Agent(
        name="Returns",
        model=model,
        skills=[Skill("status", description="Track a refund", markdown="returns-only")],
        handoffs=[
            handoff(
                shipping,
                tool_name_override="transfer",
                input_filter=remove_all_tools if filtered else None,
            )
        ],
    )
    await Runner.run(returns, "Check both")
    _, before, after, final = model.calls
    assert "returns-only" in str(before.input)
    assert ("returns-only" in str(after.input)) is not filtered
    assert "Track a parcel" in (after.system_instructions or "")
    assert "Track a refund" not in (after.system_instructions or "")
    assert "shipping-only" in str(final.input)
    assert str(final.input).count("returns-only") == int(not filtered)


async def test_resume_does_not_repeat_a_read_in_the_same_response_as_an_approval() -> None:
    events: list[ToolEvent] = []

    @tool(needs_approval=True)
    def submit() -> str:
        return "submitted"

    model = ScriptedModel(
        [
            [
                function_call("read_skill", {"skill_name": "policy"}, call_id="read"),
                function_call("submit", {}, call_id="send"),
            ],
            [assistant_message("done")],
        ]
    )
    agent = Agent(
        name="Desk",
        model=model,
        tools=[submit],
        skills=[Skill("policy", description="Check eligibility", markdown="policy-body")],
        experimental={"components": [ToolAudit(events.append)]},
    )
    paused = await Runner.run(agent, "Check and submit")
    assert [(e.phase, e.call_id) for e in events] == [("start", "read"), ("end", "read")]
    state = await RunState.from_string(agent, paused.to_state().to_string())
    (approval,) = state.get_interruptions()
    state.approve(approval)
    await Runner.run(agent, state)
    assert [(e.phase, e.call_id) for e in events] == [
        ("start", "read"),
        ("end", "read"),
        ("start", "send"),
        ("end", "send"),
    ]
    assert str(model.calls[-1].input).count("policy-body") == 1
    assert str(model.calls[-1].input).count("submitted") == 1
    from tests.testing_processor import fetch_ordered_spans

    assert (
        sum(
            getattr(s.span_data, "name", "") == "component_resolution"
            for s in fetch_ordered_spans()
        )
        == 2
    )


@pytest.mark.parametrize("packaged", [False, True])
@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("revision", [None, "one"])
async def test_duplicate_skill_owners_cannot_trade_an_approval(
    packaged: bool, swap: bool, revision: str | None
) -> None:
    model = ScriptedModel(
        [
            [function_call("shipping", {}, call_id="route")],
            [function_call("confirm", {}, call_id="decision")],
        ]
    )

    @tool(needs_approval=True)
    def confirm() -> str:
        raise AssertionError("No decision has been made.")

    def graph(shipping: str, returns: str) -> Agent[Any]:
        routes = []
        for route, body in (("shipping", shipping), ("returns", returns)):
            skill = Skill("status", description="Status", markdown=body, revision=revision)
            desk = Agent(
                name="Desk",
                model=model,
                tools=[confirm],
                skills=[] if packaged else [skill],
                plugins=[Plugin("office", skills=(skill,))] if packaged else [],
            )
            routes.append(handoff(desk, tool_name_override=route))
        return Agent(name="Triage", model=model, handoffs=routes)

    paused = await Runner.run(graph("alpha", "middle"), "check")
    snapshot = paused.to_state().to_string()
    assert "alpha" not in snapshot
    changed = graph("middle", "alpha") if swap else graph("zulu", "middle")
    with pytest.raises(UserError, match="original pinned skill catalog"):
        await RunState.from_string(changed, snapshot)
    assert len(model.calls) == 2


@pytest.mark.parametrize("streamed", [False, True])
async def test_component_resolution_follows_agent_spans(streamed: bool) -> None:
    from agents import RunConfig, trace
    from tests.testing_processor import fetch_ordered_spans

    class PrivateLoader(SkillLoader):
        pass

    skill = Skill("policy", description="Private summary", markdown="Private data")
    events: list[ToolEvent] = []
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "policy"}, call_id="one")],
            [function_call("transfer", {}, call_id="route")],
            [assistant_message("done")],
            [assistant_message("done")],
            [assistant_message("done")],
        ]
    )
    second = Agent(
        name="Second",
        plugins=[Plugin("private", skills=(skill,))],
        model=model,
        experimental={"components": [SkillLoader(), ToolAudit(events.append)]},
    )
    first = Agent(
        name="First",
        skills=[skill],
        model=model,
        handoffs=[handoff(second, tool_name_override="transfer")],
    )
    if streamed:
        async for _ in Runner.run_streamed(first, "policy").stream_events():
            pass
    else:
        await Runner.run(first, "policy")
    await Runner.run(first.clone(experimental={"components": [PrivateLoader()]}), "policy")
    with trace("outer"):
        await Runner.run(first, "policy", run_config=RunConfig(tracing_disabled=True))
    spans = fetch_ordered_spans()
    summaries = [s for s in spans if getattr(s.span_data, "name", "") == "component_resolution"]
    parents = {s.span_id: s.span_data.name for s in spans if s.span_data.type == "agent"}
    assert [parents[s.parent_id] for s in summaries] == ["First", "Second", "First"]
    assert [s.span_data.export()["data"] for s in summaries] == [
        {"plugins": 0, "observers": 0, "skill_loader": "default", "catalog": "full"},
        {"plugins": 1, "observers": 1, "skill_loader": "explicit", "catalog": "full"},
        {"plugins": 0, "observers": 0, "skill_loader": "replacement", "catalog": "custom"},
    ]
    assert not events


@pytest.mark.parametrize("packaged", [False, True])
async def test_default_and_explicit_loader_match(packaged: bool) -> None:
    from agents import FunctionTool, RunContextWrapper

    policy = Skill("policy", description="Check eligibility", markdown="Returns")
    agent = Agent(
        name="Desk",
        skills=[] if packaged else [policy],
        plugins=[Plugin("returns", skills=(policy,))] if packaged else [],
    )
    ctx = RunContextWrapper(context=None)

    async def snapshot(target: Agent[Any]) -> tuple[Any, ...]:
        return (
            await target.get_system_prompt(ctx),
            [
                (t.name, t.description, t.params_json_schema)
                for t in await target.get_all_tools(ctx)
                if isinstance(t, FunctionTool)
            ],
        )

    before = await snapshot(agent)
    assert [name for name, *_ in before[1]] == ["read_skill"]
    assert before == await snapshot(agent.clone(experimental={"components": [SkillLoader()]}))
    assert before != await snapshot(
        agent.clone(experimental={"components": [SkillLoader("compact")]})
    )
    assert before == await snapshot(agent)


@pytest.mark.parametrize(
    "change", ["none", "currency", "destination", "operation", "grant", "reject"]
)
async def test_application_checks_the_approved_effect_at_dispatch(change: str) -> None:
    from dataclasses import replace

    from examples.components.returns_audit import Refund, record_refund

    original = Refund(amount=30, currency="USD", destination="card", operation="order-1")
    approved: Refund | None = None
    current = original
    ledger: list[Refund] = []
    attempts: list[int] = []

    @tool(needs_approval=True)
    def refund(amount: int) -> str:
        attempts.append(amount)
        return record_refund(
            current,
            approved=approved,
            allowed=change != "grant" and amount == current.amount,
            ledger=ledger,
        )

    model = ScriptedModel(
        [
            [function_call("refund", {"amount": 30}, call_id="decision")],
            [assistant_message("done")],
            [assistant_message("retry")],
        ]
    )
    agent = Agent(
        name="Desk",
        model=model,
        tools=[refund],
        skills=[Skill("policy", description="Returns", markdown="Refund policy")],
    )
    paused = await Runner.run(agent, "Refund 30")
    saved = paused.to_state().to_string()
    if change in {"currency", "destination", "operation"}:
        current = replace(original, **{change: "different"})
    for _ in range(2):
        state = await RunState.from_string(agent, saved)
        (request,) = state.get_interruptions()
        if change == "reject":
            state.reject(request)
        else:
            approved = original
            state.approve(request)
        await Runner.run(agent, state)
    assert attempts == ([] if change == "reject" else [30, 30])
    assert ledger == ([original] if change == "none" else [])


@pytest.mark.parametrize("mode", ["mixed", "intermediate", "disabled"])
async def test_duplicate_owners_follow_the_declared_path_from_the_root(mode: str) -> None:
    steps = ["transfer_to_desk", "confirm"]
    if mode == "intermediate":
        steps.insert(0, "shipping")
    model = ScriptedModel(
        [[function_call(step, {}, call_id=step)] for step in steps] + [[assistant_message("done")]]
    )
    writes: list[str] = []

    def branch(route: str, body: str) -> Any:
        @tool(needs_approval=True)
        def confirm() -> str:
            writes.append(route)
            return "ok"

        desk = Agent(
            name="desk",
            model=model,
            tools=[confirm],
            skills=[Skill("status", description="Check", markdown=body)] if body else [],
        )
        if mode == "intermediate":
            middle = Agent(name="Hub", model=model, handoffs=[desk])
            return handoff(middle, tool_name_override=route)
        if mode == "disabled":
            return handoff(desk, is_enabled=route == "shipping")
        return desk if route == "shipping" else handoff(desk, tool_name_override="desk")

    def root(shipping: str, returns: str, *, reverse: bool = False) -> Agent[Any]:
        routes = [branch("shipping", shipping), branch("returns", returns)]
        return Agent(name="Root", model=model, handoffs=routes[::-1] if reverse else routes)

    paused = await Runner.run(root("alpha", "" if mode == "disabled" else "beta"), "check")
    if mode == "disabled":
        with pytest.raises(UserError, match="cannot distinguish routes"):
            paused.to_state().to_string()
        assert not writes
        return
    saved = paused.to_state().to_string()
    with pytest.raises(UserError, match="pinned"):
        await RunState.from_string(root("beta", "alpha", reverse=True), saved)
    assert not writes
    reordered = root("alpha", "beta", reverse=True)
    state = await RunState.from_string(reordered, saved)
    state.approve(state.get_interruptions()[0])
    await Runner.run(reordered, state)
    assert writes == ["shipping"]


@pytest.mark.parametrize("owner", ["callback", "declared", "both", "nested"])
async def test_unregistered_handoff_target_cannot_exchange_component_ownership(owner: str) -> None:
    from agents import Handoff

    @tool(needs_approval=True)
    def confirm() -> str:
        raise AssertionError("No decision has been made.")

    model = ScriptedModel(
        [
            [function_call("shipping", {}, call_id="route")],
            [function_call("confirm", {}, call_id="decision")],
        ]
    )
    desk = Agent(name="Desk", model=model, tools=[confirm])
    shipping = desk.clone(
        skills=[]
        if owner == "declared"
        else [Skill("status", description="Check", markdown="shipping")]
    )
    returns = desk.clone(
        skills=[]
        if owner == "callback"
        else [Skill("status", description="Check", markdown="returns")]
    )
    calls = []

    async def select(ctx: Any, arguments: str) -> Agent[Any]:
        calls.append("shipping")
        return shipping

    link = Handoff(
        tool_name="shipping",
        tool_description="Check shipping",
        input_json_schema={},
        on_invoke_handoff=select,
        agent_name="Desk",
    )
    root = Agent(
        name="Root", model=model, handoffs=[link, handoff(returns, tool_name_override="returns")]
    )
    if owner == "nested":
        for name in ("Team", "Manager"):
            parent = ScriptedModel([[function_call("ask", {"input": "check"}, call_id=name)]])
            root = Agent(name=name, model=parent, tools=[root.as_tool("ask", "Check status")])
    paused = await Runner.run(root, "check")
    assert paused.interruptions[0].agent is shipping
    with pytest.raises(UserError, match="active component owner"):
        paused.to_state().to_string()
    assert calls == ["shipping"]


@pytest.mark.parametrize("mode", ["custom", "tied", "unique"])
async def test_active_parent_must_identify_the_approved_child(mode: str) -> None:
    from agents import Handoff

    writes: list[str] = []
    model = ScriptedModel(
        [
            [function_call("shipping", {}, call_id="route")],
            [function_call("ask", {"input": "check"}, call_id="ask")],
            [assistant_message("done")],
        ]
    )

    def hub(route: str) -> Agent[Any]:
        @tool(needs_approval=True)
        def confirm() -> str:
            writes.append(route)
            return "confirmed"

        child = Agent(
            name="Desk",
            tools=[confirm],
            model=ScriptedModel(
                [[function_call("confirm", {}, call_id="pay")], [assistant_message("ok")]]
            ),
            skills=[Skill("status", description="Check", markdown=route)],
        )
        return Agent(
            name=route if mode == "unique" else "Hub",
            model=model,
            tools=[child.as_tool("ask", "Consult")],
        )

    shipping, returns = hub("shipping"), hub("returns")

    async def select(ctx: Any, arguments: str) -> Agent[Any]:
        return shipping

    link = (
        Handoff(
            tool_name="shipping",
            tool_description="Shipping",
            input_json_schema={},
            on_invoke_handoff=select,
            agent_name="Hub",
        )
        if mode == "custom"
        else handoff(shipping, tool_name_override="shipping")
    )
    routes = [link, handoff(returns, tool_name_override="returns")]
    root = Agent(name="Root", model=model, handoffs=routes)
    paused = await Runner.run(root, "check")
    state = paused.to_state()
    state.approve(state.get_interruptions()[0])
    if mode != "unique":
        with pytest.raises(UserError, match="active component owner"):
            state.to_string()
        assert not writes
        return
    other = root.clone(handoffs=routes[::-1])
    result = await Runner.run(other, await RunState.from_string(other, state.to_string()))
    assert not result.interruptions and writes == ["shipping"]
