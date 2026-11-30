"""Restored approvals are visible without blocking snapshots on application work."""

from __future__ import annotations

import asyncio

import pytest

from agents import Agent, FunctionTool, Session, function_tool
from tests._asyncio import timeout
from tests.native_fixtures import (
    assistant_output,
    function_call,
    responses as responses,
    tool_output,
)
from tests.test_native_configured_agent_tool import fixture as configured_agents
from tests.test_native_manual_tools import LookupArgs, next_request, provider


async def test_restored_session_lists_pending_approval(responses):
    ran: list[str] = []

    @function_tool(needs_approval=True)
    async def delete_file(path: str) -> str:
        ran.append(path)
        return f"deleted {path}"

    responses.respond(function_call("delete_file", {"path": "a.txt"}, "call_1"))
    responses.respond(assistant_output("done"))
    agent = Agent(instructions="Delete files.", tools=[delete_file], provider=provider(responses))
    async with timeout(25):
        async with agent.session() as source:
            turn = await source.submit("Delete a.txt.")
            await turn.wait_for_request_or_result()
            state = await source.suspend()

        async with agent.session(state=state) as restored:
            requests = await restored.pending_interactions()
            assert [request.call_id for request in requests] == ["call_1"]
            await requests[0].approve()
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "done"
    assert ran == ["a.txt"]
    assert tool_output(responses.requests[-1], "call_1") == "deleted a.txt"


async def test_restored_snapshot_includes_multiple_approvals_with_one_slot(responses):
    @function_tool(needs_approval=True)
    async def review(key: str) -> str:
        return key

    # A task factory can defer coroutine entry beyond the first event-loop turn.
    def deferred_factory(loop, coro, **kwargs):
        async def deferred():
            await asyncio.sleep(0)
            return await coro

        return asyncio.Task(deferred(), loop=loop, **kwargs)

    responses.respond(
        function_call("review", {"key": "a"}, "first"),
        function_call("review", {"key": "b"}, "second"),
    )
    responses.respond(assistant_output("done"))
    agent = Agent(instructions="Review both.", tools=[review], provider=provider(responses))
    async with timeout(25):
        async with agent.session(max_function_concurrency=1) as source:
            await source.submit("begin")
            stream = source.interactions()
            assert {(await anext(stream)).call_id, (await anext(stream)).call_id} == {
                "first",
                "second",
            }
            state = await source.suspend()

        loop = asyncio.get_running_loop()
        original = loop.get_task_factory()
        loop.set_task_factory(deferred_factory)
        try:
            async with agent.session(state=state, max_function_concurrency=1) as restored:
                requests = await restored.pending_interactions()
                assert {r.call_id for r in requests} == {"first", "second"}
                for request in requests:
                    await request.approve()
                assert restored.restored_turn is not None
                assert (await restored.restored_turn.get_result()).final_output == "done"
        finally:
            loop.set_task_factory(original)


async def suspend_mixed_requests(responses):
    @function_tool(needs_approval=True)
    async def delete_file(path: str) -> str:
        return f"deleted {path}"

    manual = FunctionTool(
        name="lookup", description="Look up.", input_type=LookupArgs, output_type=str
    )
    responses.respond(
        function_call("delete_file", {"path": "a.txt"}, "approval"),
        function_call("lookup", {"key": "a"}, "manual"),
    )
    responses.respond(assistant_output("done"))
    agent = Agent(
        instructions="Use both.", tools=[delete_file, manual], provider=provider(responses)
    )
    async with agent.session() as source:
        await source.submit("begin")
        await next_request(source.interactions(), delete_file)
        await next_request(source.interactions(), manual)
        return agent, await source.suspend()


async def test_restored_snapshot_rechecks_live_manual_and_managed_requests(responses):
    async with timeout(25):
        agent, state = await suspend_mixed_requests(responses)
        async with agent.session(state=state) as restored:
            requests = {r.call_id: r for r in await restored.pending_interactions()}
            assert requests.keys() == {"approval", "manual"}
            await requests["approval"].approve()
            snapshot = await restored.pending_interactions()
            assert [r.call_id for r in snapshot] == ["manual"]
            await requests["manual"].respond("found")
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "done"
            assert await restored.pending_interactions() == ()


def delay_preparation(monkeypatch, call_id):
    entered, release = asyncio.Event(), asyncio.Event()
    prepare = Session._prepare_managed_approval

    async def delayed(self, state, entry, request, *args):
        if request.call_id == call_id:
            entered.set()
            await release.wait()
        await prepare(self, state, entry, request, *args)

    monkeypatch.setattr(Session, "_prepare_managed_approval", delayed)
    return entered, release


async def start_snapshot(session):
    reading = asyncio.Event()

    async def snapshot():
        reading.set()
        return await session.pending_interactions()

    task = asyncio.create_task(snapshot())
    await reading.wait()
    return task


async def test_cancelled_snapshot_does_not_cancel_restored_preparation(responses, monkeypatch):
    async with timeout(25):
        agent, state = await suspend_mixed_requests(responses)
        entered, release = delay_preparation(monkeypatch, "approval")
        async with agent.session(state=state) as restored:
            try:
                await entered.wait()
                cancelled = await start_snapshot(restored)
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
                snapshot = await start_snapshot(restored)
            finally:
                release.set()
            requests = {r.call_id: r for r in await snapshot}
            assert requests.keys() == {"approval", "manual"}
            await requests["approval"].approve()
            await requests["manual"].respond("found")
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "done"


async def test_parent_snapshot_during_child_restore(monkeypatch):
    async with timeout(25), configured_agents(sibling_approval=True) as values:
        parent, _, context, _, _, effects, _, sibling_done = values
        async with parent.session(context=context) as source:
            await source.submit("begin")
            stream = source.interactions()
            assert {(await anext(stream)).call_id, (await anext(stream)).call_id} == {
                "held-sibling-call",
                "child-approval-call",
            }
            await stream.aclose()
            state = await source.suspend()

        entered, release = delay_preparation(monkeypatch, "child-approval-call")
        async with parent.session(context=context, state=state) as restored:
            try:
                stream = restored.interactions()
                sibling = await anext(stream)
                await stream.aclose()
                assert sibling.call_id == "held-sibling-call"
                await entered.wait()
                # Native preparation can start before the child joins the parent.
                while not any(
                    restored._configured_child_active(child)
                    for child in restored._configured_children
                ):
                    await asyncio.sleep(0)
                snapshot = await start_snapshot(restored)
                await sibling.approve()
                await sibling_done.wait()
            finally:
                release.set()
            [child] = await snapshot
            assert child.call_id == "child-approval-call"
            assert [r.call_id for r in await restored.pending_interactions()] == [child.call_id]
            await child.approve()
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "parent complete"
            assert effects == ["accepted-sibling", "child-effect"]


@pytest.mark.parametrize("cancel", [False, True])
async def test_snapshot_does_not_wait_for_running_approval_predicate(responses, cancel):
    started, release = asyncio.Event(), asyncio.Event()

    async def needs_approval(*_args) -> bool:
        started.set()
        await release.wait()
        return True

    @function_tool(needs_approval=needs_approval)
    async def delete_file(path: str) -> str:
        return f"deleted {path}"

    responses.respond(function_call("delete_file", {"path": "a.txt"}, "call_1"))
    responses.respond(assistant_output("done"))
    agent = Agent(instructions="Delete files.", tools=[delete_file], provider=provider(responses))
    async with timeout(25), agent.session() as session:
        turn = await session.submit("Delete a.txt.")
        try:
            await started.wait()
            assert await session.pending_interactions() == ()
            if cancel:
                await session.cancel_all(mode="force")
                assert await session.pending_interactions() == ()
                return
        finally:
            release.set()
        request = await next_request(session.interactions(), delete_file)
        await request.approve()
        assert (await turn.get_result()).final_output == "done"


async def test_snapshot_does_not_wait_for_occupied_function_slot(responses):
    started, release = asyncio.Event(), asyncio.Event()

    @function_tool
    async def hold() -> str:
        started.set()
        await release.wait()
        return "released"

    @function_tool(needs_approval=True)
    async def review() -> str:
        return "approved"

    async def before_event(event):
        if event.get("item", {}).get("call_id") == "approval":
            await started.wait()

    responses.before_event = before_event
    manual = FunctionTool(
        name="lookup", description="Look up.", input_type=LookupArgs, output_type=str
    )
    responses.respond(
        function_call("hold", {}, "hold"),
        function_call("review", {}, "approval"),
        function_call("lookup", {"key": "a"}, "manual"),
    )
    responses.respond(assistant_output("done"))
    agent = Agent(
        instructions="Use the tools.", tools=[hold, review, manual], provider=provider(responses)
    )
    async with timeout(25), agent.session(max_function_concurrency=1) as session:
        turn = await session.submit("begin")
        try:
            request = await next_request(session.interactions(), manual)
            assert [r.call_id for r in await session.pending_interactions()] == ["manual"]
            await request.respond("found")
        finally:
            release.set()
        approval = await next_request(session.interactions(), review)
        await approval.approve()
        assert (await turn.get_result()).final_output == "done"


async def test_snapshot_does_not_wait_when_nothing_is_preparing(responses):
    @function_tool(needs_approval=True)
    async def delete_file(path: str) -> str:
        return f"deleted {path}"

    agent = Agent(instructions="Delete files.", tools=[delete_file], provider=provider(responses))
    async with timeout(25), agent.session() as session:
        assert await asyncio.wait_for(session.pending_interactions(), 1) == ()
