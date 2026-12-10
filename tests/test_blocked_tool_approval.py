"""Read-only inspection of approvals whose recorded attempt has no committed output."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from agents import (
    Agent,
    AgentHooks,
    RunConfig,
    Runner,
    RunState,
    SQLiteSession,
    UserError,
    function_tool,
)
from agents.agent_tool_state import peek_agent_tool_run_result
from agents.testing import ScriptedModel, assistant_message, function_call


def _model(*calls: Any) -> ScriptedModel:
    return ScriptedModel([list(calls)] + [[assistant_message("done")]] * 6)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("depth", "stop"),
    [(0, "cancel"), (1, "cancel"), (2, "cancel"), (1, "timeout"), (2, "timeout")],
)
@pytest.mark.parametrize("restore", [False, True], ids=["live", "restored"])
async def test_blocked_approval_identifies_outer_call_without_changing_state(
    depth: int, restore: bool, stop: str
) -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()
    release = asyncio.Event()
    starts: list[int] = []

    @function_tool(needs_approval=True)
    async def charge(amount: int) -> str:
        starts.append(amount)
        started.set()
        try:
            await release.wait()
        finally:
            stopped.set()
        return "unreachable"

    leaf = Agent(
        name="leaf",
        model=_model(function_call("charge", {"amount": 42}, call_id="charge")),
        tools=[charge],
    )
    parent = leaf
    for level in range(depth):
        tool = parent.as_tool(f"delegate_{level}", "Delegate work.")
        parent = Agent(
            name=f"parent_{level}",
            model=_model(function_call(tool.name, {"input": "go"}, call_id=f"outer_{level}")),
            tools=[tool],
        )
    cfg = RunConfig(tracing_disabled=True)
    first = await Runner.run(parent, "go", run_config=cfg)
    state = first.to_state()
    item = state.get_interruptions()[0]
    assert state.get_blocked_tool_approval_call_id(item) is None
    state.approve(item)
    if stop == "timeout":
        tool.timeout_seconds = 0.2
        result = await Runner.run(parent, state, run_config=cfg)
    else:
        result = Runner.run_streamed(parent, state, run_config=cfg)

        async def cancel_after_start() -> None:
            await started.wait()
            result.cancel()

        cancellation = asyncio.create_task(cancel_after_start())
        try:
            async for _ in result.stream_events():
                pass
        finally:
            await cancellation
    try:
        state = result.to_state()
        if restore:
            state = await RunState.from_json(parent, state.to_json())
        before = state.to_json()
        item = state.get_interruptions()[0]
        expected = f"outer_{depth - 1}" if depth else "charge"
        assert state._last_processed_response is not None
        pending_before = [
            peek_agent_tool_run_result(run.tool_call, scope_id=state._agent_tool_state_scope_id)
            for run in state._last_processed_response.functions
        ]
        assert state.get_blocked_tool_approval_call_id(item) == expected
        assert state.get_blocked_tool_approval_call_id(item) == expected
        assert state.to_json() == before
        assert all(
            peek_agent_tool_run_result(run.tool_call, scope_id=state._agent_tool_state_scope_id)
            is pending
            for run, pending in zip(
                state._last_processed_response.functions, pending_before, strict=True
            )
        )
        assert starts == [42]
    finally:
        release.set()
        await asyncio.wait_for(stopped.wait(), timeout=1)


@pytest.mark.asyncio
async def test_blocked_nested_approval_preserves_parallel_sibling_output() -> None:
    stopped = asyncio.Event()
    starts: list[str] = []

    @function_tool(needs_approval=True)
    async def charge() -> str:
        starts.append("charge")
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return "unreachable"

    @function_tool(needs_approval=True)
    async def ship() -> str:
        starts.append("ship")
        await stopped.wait()
        return "shipped"

    leaf = Agent(
        name="leaf", model=_model(function_call("charge", {}, call_id="same")), tools=[charge]
    )
    pay = leaf.as_tool("pay", "Pay.")
    parent = Agent(
        name="parent",
        model=_model(
            function_call("pay", {"input": "go"}, call_id="outer"),
            function_call("ship", {}, call_id="ship"),
        ),
        tools=[pay, ship],
    )
    session = SQLiteSession("blocked", ":memory:")
    try:
        first = await Runner.run(parent, "go", session=session)
        state = first.to_state()
        for item in state.get_interruptions():
            assert state.get_blocked_tool_approval_call_id(item) is None
            state.approve(item)
        pay.timeout_seconds = 0.2
        result = await Runner.run(parent, state, session=session)
        state = await RunState.from_json(parent, result.to_state().to_json())
        item = state.get_interruptions()[0]
        assert item.tool_name == "charge"
        assert state.get_blocked_tool_approval_call_id(item) == "outer"
        assert sorted(starts) == ["charge", "ship"]
        rows = await session.get_items()
        assert any(
            row.get("type") == "function_call_output"
            and row.get("call_id") == "ship"
            and row.get("output") == "shipped"
            for row in rows
        )
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reject", [False, True], ids=["success", "rejection"])
async def test_unblocked_approval_does_not_imply_success_and_stale_item_raises(
    reject: bool,
) -> None:
    starts: list[str] = []

    @function_tool(needs_approval=True)
    async def work() -> str:
        starts.append("work")
        return "worked"

    agent = Agent(
        name="worker", model=_model(function_call("work", {}, call_id="work")), tools=[work]
    )
    state = (await Runner.run(agent, "go")).to_state()
    item = state.get_interruptions()[0]
    assert state.get_blocked_tool_approval_call_id(item) is None
    assert starts == []
    if reject:
        state.reject(item)
    else:
        state.approve(item)
    done = await Runner.run(agent, state)
    assert starts == ([] if reject else ["work"])
    with pytest.raises(UserError, match="pending approval"):
        done.to_state().get_blocked_tool_approval_call_id(item)


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", [False, True], ids=["live", "restored"])
async def test_same_leaf_call_id_in_distinct_children_is_not_conflated(restore: bool) -> None:
    starts: list[str] = []

    @function_tool(needs_approval=True)
    async def charge() -> str:
        starts.append("charge")
        await asyncio.Event().wait()
        return "unreachable"

    tools = []
    for label in ("first", "second"):
        child = Agent(
            name=label,
            model=_model(function_call("charge", {}, call_id="same")),
            tools=[charge],
        )
        agent_tool = child.as_tool(label, "Delegate work.")
        tools.append(agent_tool)
    parent = Agent(
        name="parent",
        model=_model(
            function_call("first", {"input": "go"}, call_id="outer_first"),
            function_call("second", {"input": "go"}, call_id="outer_second"),
        ),
        tools=tools,
    )
    state = (await Runner.run(parent, "go")).to_state()
    first = next(item for item in state.get_interruptions() if item.agent.name == "first")
    state.approve(first)
    tools[0].timeout_seconds = 0.2
    state = (await Runner.run(parent, state)).to_state()
    if restore:
        state = await RunState.from_json(parent, state.to_json())
    before = state.to_json()
    assert {
        item.agent.name: state.get_blocked_tool_approval_call_id(item)
        for item in state.get_interruptions()
    } == {"first": "outer_first", "second": None}
    assert starts == ["charge"]
    assert state.to_json() == before


@pytest.mark.asyncio
async def test_shared_child_with_duplicate_invocation_identity_raises_without_mutation() -> None:
    @function_tool(needs_approval=True)
    async def charge() -> str:
        return "charged"

    child = Agent(
        name="child",
        model=ScriptedModel([[function_call("charge", {}, call_id="same")]] * 2),
        tools=[charge],
    )
    parent = Agent(
        name="parent",
        model=_model(
            function_call("first", {"input": "go"}, call_id="outer_first"),
            function_call("second", {"input": "go"}, call_id="outer_second"),
        ),
        tools=[child.as_tool("first", "First."), child.as_tool("second", "Second.")],
    )
    state = (await Runner.run(parent, "go")).to_state()
    before = state.to_json()
    assert len(state.get_interruptions()) == 2
    for item in state.get_interruptions():
        with pytest.raises(UserError, match="multiple current pending approvals"):
            state.get_blocked_tool_approval_call_id(item)
    assert state.to_json() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [1, 2])
async def test_failure_before_invocation_remains_unblocked_and_resumable(depth: int) -> None:
    fail = False
    starts: list[str] = []

    async def enabled(context: Any, agent: Any) -> bool:
        nonlocal fail
        if fail:
            fail = False
            raise RuntimeError("unavailable before invocation")
        return True

    @function_tool(needs_approval=True, is_enabled=enabled)
    async def charge() -> str:
        starts.append("charge")
        return "charged"

    parent = Agent(
        name="leaf", model=_model(function_call("charge", {}, call_id="charge")), tools=[charge]
    )
    for level in range(depth):
        tool = parent.as_tool(f"delegate_{level}", "Delegate work.")
        parent = Agent(
            name=f"parent_{level}",
            model=_model(function_call(tool.name, {"input": "go"}, call_id=f"outer_{level}")),
            tools=[tool],
        )
    state = (await Runner.run(parent, "go")).to_state()
    state.approve(state.get_interruptions()[0])
    fail = True
    state = (await Runner.run(parent, state)).to_state()
    state = await RunState.from_json(parent, state.to_json())
    item = state.get_interruptions()[0]
    before = state.to_json()
    assert state.get_blocked_tool_approval_call_id(item) is None
    assert state.to_json() == before
    assert starts == []
    state.approve(item)
    result = await Runner.run(parent, state)
    assert result.final_output == "done"
    assert result.interruptions == []
    assert starts == ["charge"]


@pytest.mark.asyncio
async def test_marker_before_tool_body_is_blocked_without_claiming_body_ran() -> None:
    starts: list[str] = []

    class FailingHooks(AgentHooks):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            raise RuntimeError("hook failed before body")

    @function_tool(needs_approval=True)
    async def charge() -> str:
        starts.append("charge")
        return "charged"

    child = Agent(
        name="child",
        model=_model(function_call("charge", {}, call_id="charge")),
        tools=[charge],
        hooks=FailingHooks(),
    )
    parent = Agent(
        name="parent",
        model=_model(function_call("pay", {"input": "go"}, call_id="outer")),
        tools=[child.as_tool("pay", "Pay.")],
    )
    state = (await Runner.run(parent, "go")).to_state()
    state.approve(state.get_interruptions()[0])
    state = (await Runner.run(parent, state)).to_state()
    state = await RunState.from_json(parent, state.to_json())
    before = state.to_json()
    assert state.get_blocked_tool_approval_call_id(state.get_interruptions()[0]) == "outer"
    assert starts == []
    assert state.to_json() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", [False, True], ids=["live", "restored"])
async def test_nested_approval_inspection_reuses_descendant_resolution(
    restore: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A small nested run must not repeatedly rescan the same descendant approval."""
    starts: list[int] = []

    @function_tool(needs_approval=True)
    async def work(number: int) -> str:
        starts.append(number)
        return str(number)

    parent = Agent(
        name="leaf",
        model=_model(
            *(function_call("work", {"number": i}, call_id=f"work-{i}") for i in range(3))
        ),
        tools=[work],
    )
    for level in range(4):
        delegate = parent.as_tool(f"delegate_{level}", "Delegate work.")
        parent = Agent(
            name=f"parent_{level}",
            model=_model(function_call(delegate.name, {"input": "go"}, call_id=f"outer_{level}")),
            tools=[delegate],
        )
    state = (await Runner.run(parent, "go", run_config=RunConfig(tracing_disabled=True))).to_state()
    if restore:
        state = await RunState.from_json(parent, state.to_json())
    item = state.get_interruptions()[0]
    before = state.to_json()
    comparisons = 0
    original_match = RunState._approval_items_match

    def count_matches(*args: Any, **kwargs: Any) -> bool | None:
        nonlocal comparisons
        comparisons += 1
        return original_match(*args, **kwargs)

    monkeypatch.setattr(RunState, "_approval_items_match", staticmethod(count_matches))
    assert state.get_blocked_tool_approval_call_id(item) is None
    assert comparisons <= 100
    assert state.to_json() == before
    assert starts == []
