"""Rejoin one owned source without replaying its work."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from traceback import walk_tb

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    EngineError,
    InMemorySessionStorage,
    RunError,
    RunEvent,
    RunResult,
    SessionNotFound,
    StoredConversation,
    TextDelta,
    ToolError,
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

        async with BackgroundTurn(TurnStream(source())) as owner:
            turn_id = await owner.wait_started()
            with pytest.raises(EngineError) as final_failure:
                await owner.get_final_result(turn_id=turn_id)
            if failure == "late":
                assert isinstance(final_failure.value.__cause__, OSError)
                assert str(final_failure.value.__cause__) == "Source cleanup failed"
            observed = []
            with pytest.raises(EngineError) as event_failure:
                async for event in owner.events(turn_id=turn_id):
                    observed.append(event)
            if failure == "late":
                assert event_failure.value.__cause__ is final_failure.value.__cause__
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
            stopping = asyncio.create_task(owner.aclose() if close_owner else owner.interrupt())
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
                await owner.interrupt()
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


@pytest.mark.parametrize("close_owner", [False, True])
def test_immediate_interrupt_or_exit_preserves_caller_cancellation(close_owner: bool) -> None:
    async def run() -> None:
        stream = Agent(model="fixture").stream("Continue", environment=None)
        owner = BackgroundTurn(stream)

        async def own_turn() -> None:
            async with owner:
                caller = asyncio.current_task()
                assert caller is not None
                # Queue cancellation before interrupt/exit first suspends. The
                # collector is cancelled before it can enter Agent.stream.
                asyncio.get_running_loop().call_soon(caller.cancel)
                if not close_owner:
                    await owner.interrupt()

        caller = asyncio.create_task(own_turn())
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert caller.cancelled()
        # Closing the unstarted Agent stream prevents a later reader from opening
        # a session (and needs neither a provider nor a native runtime).
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        with pytest.raises(RuntimeError, match="not open"):
            await owner.wait_started()

    asyncio.run(run())


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("sdk_error", [False, True])
def test_failure_replay_keeps_source_traceback_and_reader_state_separate(
    started: bool, sdk_error: bool
) -> None:
    async def run() -> None:
        initializations = []
        source_failures = []
        cause = ValueError("handler cause")

        class HandlerFailure(RunError):
            __slots__ = ("receipt", "__notes__")

            def __init__(self, message: str, *, receipt: str) -> None:
                initializations.append(receipt)
                super().__init__(message, code="handler_failed", details={"http_status_code": 503})
                self.receipt = receipt

        async def handler() -> None:
            try:
                raise cause
            except ValueError:
                failure = (
                    HandlerFailure("declared failure", receipt="receipt-one")
                    if sdk_error
                    else OSError(2, "declared failure", "state.json")
                )
                if hasattr(failure, "add_note"):
                    failure.add_note("source note")
                source_failures.append(failure)
                raise failure from cause

        async def source() -> AsyncGenerator[RunEvent, None]:
            if started:
                yield TurnStarted(turn_id="turn-one")
            await handler()

        def reader_frames(error: BaseException) -> list[int]:
            readers = []
            pending = [error]
            seen = set()
            while pending:
                current = pending.pop()
                if id(current) in seen:
                    continue
                seen.add(id(current))
                for frame, _ in walk_tb(current.__traceback__):
                    if frame.f_code.co_name == "read_failure":
                        readers.append(frame.f_locals["reader_id"])
                for chained in (current.__cause__, current.__context__):
                    if chained is not None:
                        pending.append(chained)
            return readers

        class FailingStorage:
            @asynccontextmanager
            async def lock(self, conversation_id: str) -> AsyncGenerator[StoredConversation, None]:
                assert conversation_id == "stored-one"
                await handler()
                yield StoredConversation(None)

        stream = (
            Agent(model="fixture").stream(
                "Continue", environment=None, store=FailingStorage(), conversation_id="stored-one"
            )
            if not started and not sdk_error
            else TurnStream(source())
        )
        async with BackgroundTurn(stream) as owner:
            if started:
                assert await owner.wait_started() == "turn-one"
            held = []
            source_traceback = None

            async def read_failure(reader_id: int, previous: BaseException | None):
                # A request can already be handling a different exception. Its
                # chain must not attach earlier requests to the source failure.
                try:
                    raise RuntimeError("request-local context") from previous
                except RuntimeError:
                    try:
                        if not started:
                            await owner.wait_started()
                        elif reader_id % 2:
                            await owner.get_final_result(turn_id="turn-one")
                        else:
                            observed = [event async for event in owner.events(turn_id="turn-one")]
                            pytest.fail(f"failed source returned events: {observed}")
                    except EngineError as error:
                        assert error.__cause__ is source_failures[0]
                        assert source_failures[0].__cause__ is cause
                        assert error.__suppress_context__
                        frames = {frame.f_code.co_name for frame, _ in walk_tb(error.__traceback__)}
                        source_frame = "source" if started or sdk_error else "lock"
                        assert {"handler", "_run", source_frame} <= frames
                        if hasattr(error, "add_note"):
                            assert getattr(error, "__notes__", []) == []
                            error.add_note(f"reader-{reader_id}")
                        if sdk_error:
                            assert type(error) is RunError
                            assert str(error) == str(source_failures[0])
                            assert error.args == ("declared failure",)
                            assert error.code == "handler_failed"
                            assert error.http_status_code == 503
                            assert error.__cause__.receipt == "receipt-one"
                        else:
                            assert type(error) is EngineError
                            assert str(error) == "Background turn failed"
                            assert isinstance(error.__cause__, OSError)
                            assert error.__cause__.errno == 2
                            assert error.__cause__.filename == "state.json"
                            assert error.__cause__.args == (2, "declared failure")
                        return error, error.__traceback__
                pytest.fail("failed source did not raise")

            for reader_id in range(8):
                previous = held[-1][0] if held else None
                error, traceback = await asyncio.create_task(read_failure(reader_id, previous))
                assert set(reader_frames(error)) == {reader_id}
                held.append((error, traceback))
                assert len({id(failure) for failure, _ in held}) == len(held)
                for old, original_traceback in held:
                    assert old.__traceback__ is original_traceback
                if source_traceback is None:
                    source_traceback = source_failures[0].__traceback__
                assert source_failures[0].__traceback__ is source_traceback
                assert reader_frames(source_failures[0]) == []
                assert error.__context__ is cause
                if hasattr(error, "add_note"):
                    assert source_failures[0].__notes__ == ["source note"]
                    for index, (old, _) in enumerate(held):
                        assert old.__notes__ == [f"reader-{index}"]
                if sdk_error:
                    # Replay must not call the keyword-only initializer again.
                    assert initializations == ["receipt-one"]

    asyncio.run(run())


@pytest.mark.parametrize("started", [False, True])
def test_interrupted_readers_hold_separate_cancellation_errors(started: bool) -> None:
    async def run() -> None:
        settled = asyncio.Event()

        async def source() -> AsyncGenerator[RunEvent, None]:
            try:
                yield TurnStarted(turn_id="turn-one")
                await asyncio.Event().wait()
            finally:
                settled.set()

        stream = (
            TurnStream(source())
            if started
            else Agent(model="fixture").stream("Continue", environment=None)
        )
        async with BackgroundTurn(stream) as owner:
            if started:
                assert await owner.wait_started() == "turn-one"
            await owner.interrupt()
            assert settled.is_set() == started
            held = []

            async def read_failure(reader_id: int, previous: BaseException | None):
                try:
                    raise RuntimeError("request-local context") from previous
                except RuntimeError:
                    try:
                        if not started:
                            await owner.wait_started()
                        elif reader_id % 2:
                            await owner.get_final_result(turn_id="turn-one")
                        else:
                            async for _ in owner.events(turn_id="turn-one"):
                                pass
                    except asyncio.CancelledError as error:
                        assert type(error) is asyncio.CancelledError
                        assert error.__context__ is None
                        frames = [
                            frame
                            for frame, _ in walk_tb(error.__traceback__)
                            if frame.f_code.co_name == "read_failure"
                        ]
                        assert [frame.f_locals["reader_id"] for frame in frames] == [reader_id]
                        if hasattr(error, "add_note"):
                            assert getattr(error, "__notes__", []) == []
                            error.add_note(f"reader-{reader_id}")
                        return error, error.__traceback__
                pytest.fail("interrupted reader did not raise cancellation")

            for reader_id in range(6):
                previous = held[-1][0] if held else None
                error, traceback = await asyncio.create_task(read_failure(reader_id, previous))
                held.append((error, traceback))
                assert len({id(old) for old, _ in held}) == len(held)
                for index, (old, saved) in enumerate(held):
                    assert old.__traceback__ is saved
                    if hasattr(old, "add_note"):
                        assert old.__notes__ == [f"reader-{index}"]

    asyncio.run(run())


@pytest.mark.parametrize("started", [False, True])
def test_application_failure_replay_preserves_original_without_hooks(started: bool) -> None:
    async def run() -> None:
        initialized = []

        class ApplicationFailure(Exception):
            def __init__(self, *, token: str) -> None:
                initialized.append(token)
                super().__init__("application failure")
                self.token = token

            def __copy__(self):
                pytest.fail("copy hook must not run")

            def __reduce__(self):
                pytest.fail("reduction hook must not run")

            def with_traceback(self, _traceback):
                pytest.fail("application traceback hook must not run")

        original = ApplicationFailure(token="source-only")
        if hasattr(original, "add_note"):
            original.add_note("source note")

        async def source() -> AsyncGenerator[RunEvent, None]:
            if started:
                yield TurnStarted(turn_id="turn-one")
            raise original

        async with BackgroundTurn(TurnStream(source())) as owner:
            if started:
                await owner.wait_started()
            held = []
            source_traceback = None
            for reader_id in range(4):
                with pytest.raises(EngineError, match="Background turn failed") as raised:
                    if not started:
                        await owner.wait_started()
                    elif reader_id % 2:
                        await owner.get_final_result(turn_id="turn-one")
                    else:
                        async for _ in owner.events(turn_id="turn-one"):
                            pass
                error = raised.value
                assert type(error) is EngineError
                assert error.__cause__ is original
                assert error.__context__ is None
                if source_traceback is None:
                    source_traceback = original.__traceback__
                assert original.__traceback__ is source_traceback
                if hasattr(error, "add_note"):
                    assert getattr(error, "__notes__", []) == []
                    error.add_note(f"reader-{reader_id}")
                    assert original.__notes__ == ["source note"]
                held.append((error, error.__traceback__))
                assert len({id(old) for old, _ in held}) == len(held)
                for index, (old, saved) in enumerate(held):
                    assert old.__traceback__ is saved
                    if hasattr(old, "add_note"):
                        assert old.__notes__ == [f"reader-{index}"]
            assert initialized == ["source-only"]
            assert original.token == "source-only"
            assert original.__cause__ is None
            assert original.__context__ is None

    asyncio.run(run())


@pytest.mark.parametrize("cancel_caller", [False, True])
def test_session_exit_drains_failed_close_without_replacing_cancellation(
    mock_model: MockModel, monkeypatch: pytest.MonkeyPatch, cancel_caller: bool
) -> None:
    async def run() -> None:
        session = Agent(model="fixture").session(environment=None)
        closing = asyncio.Event()
        release = asyncio.Event()
        settled = asyncio.Event()
        failure = EngineError("close request failed")
        request = session._engine._request
        close = session._engine._close
        closes = 0

        async def gated_request(method: str, params: dict[str, object]) -> object:
            if method != "close":
                return await request(method, params)
            closing.set()
            await release.wait()
            raise failure

        async def observed_close() -> None:
            nonlocal closes
            try:
                await close()
            finally:
                closes += 1
                settled.set()

        monkeypatch.setattr(session._engine, "_request", gated_request)
        monkeypatch.setattr(session._engine, "_close", observed_close)

        async def own_session() -> None:
            async with session:
                pass

        caller = asyncio.create_task(own_session())
        try:
            await closing.wait()
            if cancel_caller:
                # Queue the caller before releasing the close request. Its
                # cancellation is delivered while shielded shutdown is pending.
                caller.cancel("caller cancelled")
            release.set()
            with pytest.raises(asyncio.CancelledError if cancel_caller else EngineError) as raised:
                await caller
            assert caller.cancelled() == cancel_caller
            if cancel_caller:
                assert raised.value.args == ("caller cancelled",)
            else:
                assert raised.value is failure
            assert settled.is_set() and closes == 1
            # Shared shutdown remains settled and its failure stays observable
            # to an explicit close caller, without another shutdown attempt.
            with pytest.raises(EngineError) as repeated:
                await session.close()
            assert repeated.value is failure
            assert settled.is_set() and closes == 1
        finally:
            release.set()
            await asyncio.gather(caller, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 15))
    assert not mock_model.requests


@pytest.mark.parametrize(
    "failure",
    [
        OSError(2, "missing", "state.json"),
        OSError(18, "rename failed", "old.json", None, "new.json"),
        BlockingIOError(11, "write blocked", 3),
    ],
)
def test_native_oserror_diagnostics_survive_replay(failure: OSError) -> None:
    async def run() -> None:
        async def source() -> AsyncGenerator[RunEvent, None]:
            raise failure
            yield TurnStarted(turn_id="unreachable")

        async with BackgroundTurn(TurnStream(source())) as owner:
            for _ in range(2):
                with pytest.raises(EngineError) as raised:
                    await owner.wait_started()
                error = raised.value
                assert error is not failure
                assert type(error) is EngineError
                assert error.__cause__ is failure
                assert type(error.__cause__) is type(failure)
                assert str(error.__cause__) == str(failure)
                assert error.__cause__.args == failure.args
                for name in ("errno", "strerror", "filename", "filename2", "characters_written"):
                    assert getattr(error.__cause__, name, None) == getattr(failure, name, None)

    asyncio.run(run())


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("kind", ["engine", "transient", "refusal", "tool", "missing-session"])
def test_owned_sdk_failure_fields_and_notes_survive_each_observer(started: bool, kind: str) -> None:
    async def run() -> None:
        cause = ValueError("source diagnostic")
        if kind == "engine":
            failure: EngineError = EngineError("protocol failed")
        elif kind == "tool":
            failure = ToolError("handler failed", tool_name="lookup", call_id="call-one")
        elif kind == "missing-session":
            failure = SessionNotFound("missing-session")
        else:
            code, status = (
                ("cyber_policy", 403) if kind == "refusal" else ("server_overloaded", 503)
            )
            failure = RunError("run failed", code=code, details={"http_status_code": status})
        if isinstance(failure, RunError):
            failure.turn_id = "turn-one"
            failure.new_items = []
            failure.state = ConversationState(thread_id="thread", version=1, items=[])
        if hasattr(failure, "add_note"):
            failure.add_note("source note")

        async def source() -> AsyncGenerator[RunEvent, None]:
            if started:
                yield TurnStarted(turn_id="turn-one")
            raise failure from cause

        async with BackgroundTurn(TurnStream(source())) as owner:
            if started:
                await owner.wait_started()
            held = []
            source_traceback = None
            for reader_id in range(6):
                with pytest.raises(EngineError) as raised:
                    if not started:
                        await owner.wait_started()
                    elif reader_id % 2:
                        await owner.get_final_result(turn_id="turn-one")
                    else:
                        async for _ in owner.events(turn_id="turn-one"):
                            pass
                error = raised.value
                assert type(error) is type(failure)
                assert error.args == failure.args
                assert error.__cause__ is cause and error.__context__ is None
                if hasattr(error, "add_note"):
                    assert error.__notes__ == ["source note"]
                    error.add_note(f"reader-{reader_id}")
                held.append((error, error.__traceback__))
                assert len({id(old) for old, _ in held}) == len(held)
                for index, (old, traceback) in enumerate(held):
                    assert old.__traceback__ is traceback
                    if hasattr(old, "add_note"):
                        assert old.__notes__ == ["source note", f"reader-{index}"]
                if source_traceback is None:
                    source_traceback = failure.__traceback__
                assert failure.__traceback__ is source_traceback
                if hasattr(failure, "add_note"):
                    assert failure.__notes__ == ["source note"]
                if isinstance(failure, RunError):
                    assert isinstance(error, RunError)
                    assert error.code == failure.code
                    assert error.details is failure.details
                    assert error.turn_id == failure.turn_id
                    assert error.new_items is failure.new_items
                    assert error.usage is failure.usage
                    assert error.state is failure.state
                    assert error.http_status_code == failure.http_status_code
                    assert error.retryable == failure.retryable
                    assert error.state is not None
                    assert ConversationState.from_json(error.state.to_json()) == failure.state
                if isinstance(failure, ToolError):
                    assert isinstance(error, ToolError)
                    assert (error.tool_name, error.call_id) == (failure.tool_name, failure.call_id)

    asyncio.run(run())


def test_closed_application_failure_keeps_its_layout_on_the_original_cause() -> None:
    async def run() -> None:
        initializations = []

        class Closed(EngineError):
            __slots__ = ("receipt",)

            def __init__(self, *, receipt: str) -> None:
                initializations.append(receipt)
                super().__init__("storage closed")
                self.receipt = receipt

            def __getattribute__(self, name):
                if name in ("__dict__", "__class__", "args"):
                    pytest.fail("application attribute hooks must not run on replay")
                return super().__getattribute__(name)

            def __copy__(self):
                pytest.fail("application copy hook must not run")

            def __reduce__(self):
                pytest.fail("application reduction hook must not run")

            def with_traceback(self, _traceback):
                pytest.fail("application traceback hook must not run")

        original = Closed(receipt="source-only")

        async def source() -> AsyncGenerator[RunEvent, None]:
            raise original
            yield TurnStarted(turn_id="unreachable")

        async with BackgroundTurn(TurnStream(source())) as owner:
            held = []
            source_traceback = None
            for index in range(3):
                with pytest.raises(EngineError, match="Background turn failed") as raised:
                    await owner.wait_started()
                error = raised.value
                assert type(error) is EngineError
                assert error.__cause__ is original
                assert original.receipt == "source-only"
                assert error.__context__ is None
                assert getattr(error, "__notes__", []) == []
                if hasattr(error, "add_note"):
                    error.add_note(str(index))
                held.append((error, error.__traceback__))
                assert len({id(old) for old, _ in held}) == len(held)
                for previous, traceback in held:
                    assert previous.__traceback__ is traceback
                if source_traceback is None:
                    source_traceback = original.__traceback__
                assert original.__traceback__ is source_traceback
            assert initializations == ["source-only"]

    asyncio.run(run())


def test_ordinary_stream_keeps_oserror_identity() -> None:
    async def run() -> None:
        failure = OSError(2, "missing", "state.json")

        async def source() -> AsyncGenerator[RunEvent, None]:
            raise failure
            yield TurnStarted(turn_id="unreachable")

        with pytest.raises(OSError) as raised:
            await TurnStream(source()).get_final_result()
        assert raised.value is failure

    asyncio.run(run())


@pytest.mark.parametrize("started", [False, True])
def test_source_cancellation_args_and_notes_are_replayed(started: bool) -> None:
    async def run() -> None:
        failure = asyncio.CancelledError("source stop")
        if hasattr(failure, "add_note"):
            failure.add_note("source note")

        async def source() -> AsyncGenerator[RunEvent, None]:
            if started:
                yield TurnStarted(turn_id="turn-one")
            raise failure

        async with BackgroundTurn(TurnStream(source())) as owner:
            if started:
                await owner.wait_started()
            held = []
            source_traceback = None
            for index in range(3):
                with pytest.raises(asyncio.CancelledError) as raised:
                    if started:
                        await owner.get_final_result(turn_id="turn-one")
                    else:
                        await owner.wait_started()
                error = raised.value
                assert type(error) is asyncio.CancelledError
                assert error.args == ("source stop",)
                assert error.__cause__ is None and error.__context__ is None
                if hasattr(error, "add_note"):
                    assert error.__notes__ == ["source note"]
                    error.add_note(str(index))
                    assert failure.__notes__ == ["source note"]
                held.append((error, error.__traceback__))
                assert len({id(old) for old, _ in held}) == len(held)
                for previous, traceback in held:
                    assert previous.__traceback__ is traceback
                if source_traceback is None:
                    source_traceback = failure.__traceback__
                assert failure.__traceback__ is source_traceback

    asyncio.run(run())


def test_missing_session_replays_sdk_error_before_model_request(mock_model: MockModel) -> None:
    async def run() -> None:
        stream = Agent(model="fixture").stream(
            "Continue",
            environment=None,
            storage=InMemorySessionStorage(),
            session_id="missing-session",
        )
        async with BackgroundTurn(stream) as owner:
            held = []
            for _ in range(2):
                with pytest.raises(SessionNotFound) as raised:
                    await owner.wait_started()
                error = raised.value
                assert error.code == "session_not_found"
                assert error.details == {"session_id": "missing-session"}
                assert error.__cause__ is None
                held.append((error, error.__traceback__))
            assert held[0][0] is not held[1][0]
            for error, traceback in held:
                assert error.__traceback__ is traceback

    asyncio.run(run())
    assert not mock_model.requests
