"""pending_interactions() includes managed approvals that are still being prepared."""

from __future__ import annotations

import asyncio

from agents import Agent, function_tool
from tests._asyncio import timeout
from tests.native_fixtures import (
    assistant_output,
    function_call,
    responses as responses,
    tool_output,
)
from tests.test_native_manual_tools import next_request, provider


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


def _gated_tool(started: asyncio.Event, release: asyncio.Event, required: list[bool]):
    async def needs_approval(*_args) -> bool:
        started.set()
        await release.wait()
        return required[0]

    @function_tool(needs_approval=needs_approval)
    async def delete_file(path: str) -> str:
        return f"deleted {path}"

    return delete_file


async def test_snapshot_waits_for_running_approval_predicate(responses):
    started, release = asyncio.Event(), asyncio.Event()
    tool = _gated_tool(started, release, [True])
    responses.respond(function_call("delete_file", {"path": "a.txt"}, "call_1"))
    responses.respond(assistant_output("done"))
    agent = Agent(instructions="Delete files.", tools=[tool], provider=provider(responses))
    async with timeout(25), agent.session() as session:
        turn = await session.submit("Delete a.txt.")
        await started.wait()
        snapshot = asyncio.create_task(session.pending_interactions())
        await asyncio.sleep(0.2)
        assert not snapshot.done()
        release.set()
        requests = await snapshot
        assert [request.call_id for request in requests] == ["call_1"]
        await requests[0].approve()
        assert (await turn.get_result()).final_output == "done"


async def test_snapshot_is_empty_when_predicate_skips_approval(responses):
    started, release = asyncio.Event(), asyncio.Event()
    tool = _gated_tool(started, release, [False])
    responses.respond(function_call("delete_file", {"path": "a.txt"}, "call_1"))
    responses.respond(assistant_output("done"))
    agent = Agent(instructions="Delete files.", tools=[tool], provider=provider(responses))
    async with timeout(25), agent.session() as session:
        turn = await session.submit("Delete a.txt.")
        await started.wait()
        snapshot = asyncio.create_task(session.pending_interactions())
        await asyncio.sleep(0.05)
        assert not snapshot.done()
        release.set()
        assert await snapshot == ()
        assert (await turn.get_result()).final_output == "done"


async def test_snapshot_skips_request_answered_while_it_waits(responses):
    started, release = asyncio.Event(), asyncio.Event()
    tool = _gated_tool(started, release, [True])
    responses.respond(function_call("delete_file", {"path": "a.txt"}, "call_1"))
    responses.respond(assistant_output("done"))
    agent = Agent(instructions="Delete files.", tools=[tool], provider=provider(responses))
    async with timeout(25), agent.session() as session:
        turn = await session.submit("Delete a.txt.")
        stream = asyncio.create_task(next_request(session.interactions(), tool))
        await started.wait()
        snapshot = asyncio.create_task(session.pending_interactions())
        await asyncio.sleep(0.05)
        release.set()
        await (await stream).approve()
        assert await snapshot == ()
        assert (await turn.get_result()).final_output == "done"


async def test_snapshot_returns_when_turn_is_cancelled_during_preparation(responses):
    started, release = asyncio.Event(), asyncio.Event()
    tool = _gated_tool(started, release, [True])
    responses.respond(function_call("delete_file", {"path": "a.txt"}, "call_1"))
    agent = Agent(instructions="Delete files.", tools=[tool], provider=provider(responses))
    async with timeout(25), agent.session() as session:
        await session.submit("Delete a.txt.")
        await started.wait()
        snapshot = asyncio.create_task(session.pending_interactions())
        await asyncio.sleep(0.05)
        assert not snapshot.done()
        await session.cancel_all(mode="force")
        assert await asyncio.wait_for(snapshot, 5) == ()


async def test_cancelled_snapshot_does_not_cancel_preparation(responses):
    started, release = asyncio.Event(), asyncio.Event()
    tool = _gated_tool(started, release, [True])
    responses.respond(function_call("delete_file", {"path": "a.txt"}, "call_1"))
    responses.respond(assistant_output("done"))
    agent = Agent(instructions="Delete files.", tools=[tool], provider=provider(responses))
    async with timeout(25), agent.session() as session:
        turn = await session.submit("Delete a.txt.")
        await started.wait()
        snapshot = asyncio.create_task(session.pending_interactions())
        await asyncio.sleep(0.05)
        snapshot.cancel()
        await asyncio.gather(snapshot, return_exceptions=True)
        release.set()
        requests = await session.pending_interactions()
        assert [request.call_id for request in requests] == ["call_1"]
        await requests[0].approve()
        assert (await turn.get_result()).final_output == "done"


async def test_snapshot_does_not_wait_when_nothing_is_preparing(responses):
    @function_tool(needs_approval=True)
    async def delete_file(path: str) -> str:
        return f"deleted {path}"

    agent = Agent(instructions="Delete files.", tools=[delete_file], provider=provider(responses))
    async with timeout(25), agent.session() as session:
        assert await asyncio.wait_for(session.pending_interactions(), 1) == ()
