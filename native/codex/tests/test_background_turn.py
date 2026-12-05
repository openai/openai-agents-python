"""Rejoin one owned source without replaying its work."""

import asyncio
from collections.abc import AsyncGenerator

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    EngineError,
    RunEvent,
    RunResult,
    TextDelta,
    TurnStarted,
    function_tool,
)
from openai_agents.codex.extensions.background import BackgroundTurn, CursorExpired
from openai_agents.codex.stream import TurnStream
from openai_agents.codex.testing import MockModel
from openai_agents.codex.usage import Usage


def result(turn_id: str = "turn-one") -> RunResult:
    return RunResult(
        turn_id=turn_id,
        final_output="accepted answer",
        new_items=[],
        usage=Usage(responses=[]),
        state=ConversationState(thread_id="thread-one"),
    )


def test_readers_rejoin_ordered_events_without_restarting_or_cancelling_source() -> None:
    # Gates preserve execution ownership and controlled reader disconnection.
    async def run() -> None:
        release = asyncio.Event()
        waiting = asyncio.Event()
        calls = 0
        closed = False
        final = result()

        async def source() -> AsyncGenerator[RunEvent, None]:
            nonlocal calls, closed
            calls += 1
            try:
                yield TurnStarted(turn_id="turn-one")
                yield TextDelta(item_id="answer", delta="one")
                waiting.set()
                await release.wait()
                yield TextDelta(item_id="answer", delta="two")
                yield final
            finally:
                closed = True

        async with BackgroundTurn(TurnStream(source()), max_events=8) as owner:
            turn_id = await owner.wait_started()
            reader = owner.events(turn_id=turn_id)
            first = await anext(reader)
            second = await anext(reader)
            assert [first.index, second.index] == [1, 2]
            await reader.aclose()
            await waiting.wait()
            following = owner.events(turn_id=turn_id, after=second.index)
            reading_started = asyncio.Event()

            async def read_one():
                reading_started.set()
                return await anext(following)

            reading = asyncio.create_task(read_one())
            await reading_started.wait()
            reading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reading
            await following.aclose()
            waiter_started = asyncio.Event()

            async def wait_final():
                waiter_started.set()
                return await owner.get_final_result(turn_id=turn_id)

            waiter = asyncio.create_task(wait_final())
            await waiter_started.wait()
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert not closed
            release.set()
            assert await owner.get_final_result(turn_id=turn_id) is final
            rejoined = [event async for event in owner.events(turn_id=turn_id, after=2)]
            assert [event.index for event in rejoined] == [3, 4]
            assert [event.event.type for event in rejoined] == ["text_delta", "result"]
            assert closed and calls == 1

    asyncio.run(run())


def test_bounded_expiry_and_same_turn_binding() -> None:
    async def run() -> None:
        async def source() -> AsyncGenerator[RunEvent, None]:
            yield TurnStarted(turn_id="turn-one")
            yield TextDelta(item_id="answer", delta="one")
            yield TextDelta(item_id="answer", delta="two")
            yield result()

        async with BackgroundTurn(TurnStream(source()), max_events=2) as owner:
            turn_id = await owner.wait_started()
            assert (await owner.get_final_result(turn_id=turn_id)).turn_id == turn_id
            with pytest.raises(CursorExpired) as expired:
                await anext(owner.events(turn_id=turn_id))
            assert expired.value.oldest_index == 3
            assert [event.index async for event in owner.events(turn_id=turn_id, after=2)] == [3, 4]
            with pytest.raises(ValueError, match="ID does not match"):
                await anext(owner.events(turn_id="another-turn", after=2))
            with pytest.raises(ValueError, match="ID does not match"):
                await owner.get_final_result(turn_id="another-turn")
            with pytest.raises(ValueError, match="exceeds"):
                await anext(owner.events(turn_id=turn_id, after=5))

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["missing", "late", "changed-turn", "wrong-result"])
def test_incomplete_or_failed_source_never_publishes_success(failure: str) -> None:
    async def run() -> None:
        closed = False

        async def source() -> AsyncGenerator[RunEvent, None]:
            nonlocal closed
            try:
                yield TurnStarted(turn_id="turn-one")
                if failure == "changed-turn":
                    yield TurnStarted(turn_id="turn-two")
                elif failure == "wrong-result":
                    yield result("turn-two")
                elif failure == "late":
                    yield result()
                    raise OSError("Source cleanup failed")
            finally:
                closed = True

        expected = OSError if failure == "late" else EngineError
        async with BackgroundTurn(TurnStream(source())) as owner:
            turn_id = await owner.wait_started()
            with pytest.raises(expected):
                await owner.get_final_result(turn_id=turn_id)
            observed = []
            with pytest.raises(expected):
                async for event in owner.events(turn_id=turn_id):
                    observed.append(event)
            assert [event.event.type for event in observed] == ["turn_started"]
            assert closed

    asyncio.run(run())


@pytest.mark.parametrize("close_owner", [False, True])
def test_stop_and_close_drain_cleanup_despite_caller_cancellation(close_owner: bool) -> None:
    async def run() -> None:
        entered = asyncio.Event()
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()
        closed = asyncio.Event()

        async def source() -> AsyncGenerator[RunEvent, None]:
            try:
                yield TurnStarted(turn_id="turn-one")
                entered.set()
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await release_cleanup.wait()
                closed.set()

        async with BackgroundTurn(TurnStream(source())) as owner:
            turn_id = await owner.wait_started()
            await entered.wait()
            stopping = asyncio.create_task(owner.aclose() if close_owner else owner.stop())
            try:
                await cleanup_started.wait()
                stopping.cancel()
                assert not closed.is_set()
                release_cleanup.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(stopping, 2)
                assert closed.is_set()
                with pytest.raises(RuntimeError if close_owner else asyncio.CancelledError):
                    await owner.get_final_result(turn_id=turn_id)
            finally:
                release_cleanup.set()
                await asyncio.gather(stopping, return_exceptions=True)

    asyncio.run(run())


def test_immediate_owner_close_closes_unstarted_source() -> None:
    async def run() -> None:
        calls = 0

        async def source() -> AsyncGenerator[RunEvent, None]:
            nonlocal calls
            calls += 1
            yield TurnStarted(turn_id="turn-one")

        events = TurnStream(source())
        owner = BackgroundTurn(events)
        async with owner:
            pass
        assert calls == 0
        with pytest.raises(StopAsyncIteration):
            await anext(events)
        with pytest.raises(RuntimeError, match="once"):
            await owner.__aenter__()
        with pytest.raises(RuntimeError, match="not open"):
            await owner.wait_started()

    asyncio.run(run())


def test_real_owner_exit_cancels_and_drains_active_tool(mock_model: MockModel) -> None:
    mock_model.call("gated_action", {})

    async def run() -> None:
        entered = asyncio.Event()
        stopped = asyncio.Event()

        @function_tool
        async def gated_action() -> str:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
            return "Unreachable"

        async with BackgroundTurn(
            Agent(model="fixture", tools=[gated_action]).stream("Continue", environment=None)
        ) as owner:
            await owner.wait_started()
            await asyncio.wait_for(entered.wait(), 5)
        assert stopped.is_set()
        with pytest.raises(RuntimeError, match="not open"):
            await owner.get_final_result(turn_id="irrelevant-after-close")

    asyncio.run(run())
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("source_kind", ["agent", "session"])
def test_real_turn_rejoins_without_repeating_the_tool(
    mock_model: MockModel, source_kind: str
) -> None:
    mock_model.call("gated_lookup", {})
    mock_model.reply("complete")

    async def run() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        @function_tool
        async def gated_lookup() -> str:
            calls.append("lookup")
            entered.set()
            await release.wait()
            return "receipt"

        async def consume(stream: TurnStream) -> None:
            async with BackgroundTurn(stream) as owner:
                turn_id = await owner.wait_started()
                reader = owner.events(turn_id=turn_id)
                first = await anext(reader)
                await reader.aclose()
                await asyncio.wait_for(entered.wait(), 5)
                release.set()
                result = await asyncio.wait_for(owner.get_final_result(turn_id=turn_id), 5)
                remaining = [
                    item async for item in owner.events(turn_id=turn_id, after=first.index)
                ]
                assert remaining[-1].event is result
                assert result.final_output == "complete"
                assert calls == ["lookup"]

        agent = Agent(model="fixture", tools=[gated_lookup])
        if source_kind == "session":
            async with agent.session(environment=None) as session:
                await consume(session.stream("Continue"))
        else:
            await consume(agent.stream("Continue", environment=None))

    asyncio.run(run())
    assert len(mock_model.requests) == 2


def test_stop_during_normal_agent_shutdown_drains_the_session(
    mock_model: MockModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openai_agents.codex.session import Session

    mock_model.reply("complete")

    async def run() -> None:
        closing = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        shutdown = Session._shutdown

        async def delayed_shutdown(session: Session) -> None:
            closing.set()
            await release.wait()
            await shutdown(session)
            finished.set()

        monkeypatch.setattr(Session, "_shutdown", delayed_shutdown)
        source = Agent(model="fixture").stream("Continue", environment=None)
        async with BackgroundTurn(source) as owner:
            turn_id = await owner.wait_started()
            await closing.wait()
            # Stop the collector while Agent.stream is waiting for its own session to close.
            asyncio.get_running_loop().call_soon(release.set)
            try:
                await owner.stop()
                assert finished.is_set()
                with pytest.raises(asyncio.CancelledError):
                    await owner.get_final_result(turn_id=turn_id)
            finally:
                release.set()
                await finished.wait()

    asyncio.run(asyncio.wait_for(run(), 15))


def test_parallel_sessions_rejoin_only_their_own_turn(mock_model: MockModel) -> None:
    mock_model.call("lookup", {}, call_id="read-once")
    mock_model.reply("second complete")
    mock_model.reply("first complete")

    async def run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        @function_tool
        async def lookup() -> str:
            calls.append("lookup")
            started.set()
            await release.wait()
            return "first receipt"

        agent = Agent(model="fixture", subagents=False, tools=[lookup])
        async with (
            agent.session(environment=None) as first,
            agent.session(environment=None) as second,
            BackgroundTurn(first.stream("First question")) as one,
        ):
            first_id = await one.wait_started()
            await started.wait()
            reader = one.events(turn_id=first_id)
            cursor = (await anext(reader)).index
            await reader.aclose()
            try:
                async with BackgroundTurn(second.stream("Second question")) as two:
                    second_id = await two.wait_started()
                    assert first_id != second_id
                    # Finish an independent turn without subscribing to its events.
                    other = await two.get_final_result(turn_id=second_id)
                    assert other.final_output == "second complete"
                    assert "First question" not in other.state.to_json()
                    with pytest.raises(ValueError):
                        await two.get_final_result(turn_id=first_id)
            finally:
                release.set()
            final = await one.get_final_result(turn_id=first_id)
            assert final.final_output == "first complete"
            assert "Second question" not in final.state.to_json()
            for _ in range(2):
                replay = [e async for e in one.events(turn_id=first_id, after=cursor)]
                assert [e.index for e in replay] == list(
                    range(cursor + 1, cursor + 1 + len(replay))
                )
                assert [e.event for e in replay if isinstance(e.event, RunResult)] == [final]
            assert calls == ["lookup"]

    asyncio.run(asyncio.wait_for(run(), 15))
    assert len(mock_model.requests) == 3
