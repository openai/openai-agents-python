import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import Literal

import pytest

from openai_agents import Agent, Runner
from openai_agents.codex import (
    ConversationState,
    EngineError,
    InMemorySessionStorage,
    RunError,
    RunEvent,
    RunResult,
    StoredConversation,
    TextDelta,
    function_tool,
)
from openai_agents.codex.extensions.output import AcceptedOutput, OutputRejected, accept_output
from openai_agents.codex.stream import TurnStream
from openai_agents.codex.testing import MockModel
from openai_agents.codex.usage import Usage


def result(text: str | None = "settled") -> RunResult:
    return RunResult(
        turn_id="turn_test",
        final_output=text,
        new_items=[],
        usage=Usage(responses=[]),
        state=ConversationState(thread_id="thread_test"),
    )


def test_provisional_text_stays_internal_and_only_settled_text_is_checked() -> None:
    # The controlled stream preserves provisional text and cleanup ordering independently.
    async def run() -> None:
        closed = False
        progress: list[str] = []
        checked: list[str] = []

        async def events() -> AsyncGenerator[RunEvent, None]:
            nonlocal closed
            try:
                yield TextDelta(item_id="item_test", delta="rejected draft")
                yield result()
            finally:
                closed = True

        async def on_progress() -> None:
            progress.append("Working")

        async def check(text: str) -> bool:
            assert closed
            checked.append(text)
            return True

        accepted = await accept_output(TurnStream(events()), check=check, on_progress=on_progress)
        assert accepted == AcceptedOutput(text="settled", turn_id="turn_test")
        assert accepted.type == "accepted_output"
        assert checked == ["settled"]
        assert progress == ["Working"]

    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize(
    ("phases", "expected"),
    [
        (["commentary"], None),
        (["final_answer", "commentary"], None),
        (["commentary", "final_answer"], "settled"),
    ],
    ids=["commentary-only", "trailing-commentary", "final-after-commentary"],
)
def test_last_assistant_message_controls_acceptance(
    mock_model: MockModel, stream: bool, phases: list[str], expected: str | None
) -> None:
    mock_model.respond(
        *(
            {
                "type": "message",
                "role": "assistant",
                "phase": phase,
                "content": [{"type": "output_text", "text": "settled"}],
            }
            for phase in phases
        )
    )

    async def run() -> None:
        checked: list[str] = []

        async def check(text: str) -> bool:
            checked.append(text)
            return True

        agent = Agent(model="offline")
        source = (
            agent.stream("Answer", environment=None)
            if stream
            else agent.run("Answer", environment=None)
        )
        if expected is None:
            with pytest.raises(OutputRejected) as exc:
                await accept_output(source, check=check)
            assert "settled" not in str(exc.value)
            assert not checked
        else:
            assert (await accept_output(source, check=check)).text == expected
            assert checked == [expected]

    asyncio.run(run())


@pytest.mark.parametrize("terminal", ["missing", "late_error"])
def test_exhaustion_and_cleanup_precede_acceptance(terminal: str) -> None:
    async def run() -> None:
        checked = False
        closed = False

        async def events() -> AsyncGenerator[RunEvent, None]:
            nonlocal closed
            try:
                if terminal == "late_error":
                    yield result()
                    raise EngineError("Finalization failed")
                yield TextDelta(item_id="item_test", delta="unfinished")
            finally:
                closed = True

        async def check(_text: str) -> bool:
            nonlocal checked
            checked = True
            return True

        with pytest.raises(EngineError):
            await accept_output(TurnStream(events()), check=check)
        assert closed and not checked

    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["progress", "check"])
def test_cancellation_withholds_output_and_closes_stream(boundary: str) -> None:
    async def run() -> None:
        entered = asyncio.Event()
        closed = False

        async def events() -> AsyncGenerator[RunEvent, None]:
            nonlocal closed
            try:
                yield TextDelta(item_id="item_test", delta="private")
                yield result()
            finally:
                closed = True

        async def progress() -> None:
            if boundary == "progress":
                entered.set()
                await asyncio.Event().wait()

        async def check(_text: str) -> bool:
            assert closed
            entered.set()
            await asyncio.Event().wait()
            return True

        task = asyncio.create_task(
            accept_output(TurnStream(events()), check=check, on_progress=progress)
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert closed

    asyncio.run(run())


class GatedStorage(InMemorySessionStorage):
    # This storage double controls commit completion, retaining the real native turn.
    def __init__(self, *, fail: bool = False) -> None:
        super().__init__()
        self.commits = 0
        self.pending = asyncio.Event()
        self.release = asyncio.Event()
        self.fail = fail

    @asynccontextmanager
    async def lock(self, conversation_id: str) -> AsyncIterator[StoredConversation]:
        async with super().lock(conversation_id) as record:
            yield record
            if self.commits == 1:
                self.pending.set()
                await self.release.wait()
                if self.fail:
                    raise OSError("Storage failed")
        self.commits += 1


Source = Literal["runner", "agent_run", "session_run", "agent_stream", "session_stream"]


@pytest.mark.parametrize(
    "source_kind", ["runner", "agent_run", "session_run", "agent_stream", "session_stream"]
)
def test_public_entry_points_wait_for_storage(mock_model: MockModel, source_kind: Source) -> None:
    mock_model.reply("settled")

    async def run() -> None:
        agent = Agent(model="offline")
        storage = GatedStorage()
        checked: list[str] = []

        async def check(text: str) -> bool:
            assert storage.commits == 2
            checked.append(text)
            return True

        async def consume(source: TurnStream | Awaitable[RunResult]) -> None:
            task = asyncio.create_task(accept_output(source, check=check))
            try:
                await asyncio.wait_for(storage.pending.wait(), timeout=10)
                assert not checked and not task.done()
                storage.release.set()
                accepted = await asyncio.wait_for(task, timeout=10)
                assert accepted.text == "settled"
                assert checked == ["settled"]
            finally:
                storage.release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        if source_kind.startswith("session_"):
            async with agent.session(storage=storage, environment=None) as session:
                await consume(
                    session.stream("Answer")
                    if source_kind == "session_stream"
                    else session.run("Answer")
                )
        elif source_kind == "runner":
            await consume(Runner.run(agent, "Answer", storage=storage, environment=None))
        elif source_kind == "agent_run":
            await consume(agent.run("Answer", storage=storage, environment=None))
        else:
            await consume(agent.stream("Answer", storage=storage, environment=None))

    asyncio.run(run())
    assert len(mock_model.requests) == 1


def test_storage_failure_never_reaches_application_check(mock_model: MockModel) -> None:
    mock_model.reply("private candidate")

    async def run() -> None:
        storage = GatedStorage(fail=True)
        storage.release.set()

        async def check(_text: str) -> bool:
            raise AssertionError("Acceptance check after storage failure")

        with pytest.raises(OSError, match="Storage failed"):
            await accept_output(
                Agent(model="offline").stream("Answer", storage=storage, environment=None),
                check=check,
            )
        assert storage.commits == 1

    asyncio.run(run())


@pytest.mark.parametrize("stop", ["interrupt", "consumer_cancel"])
def test_session_stop_never_reaches_application_check(mock_model: MockModel, stop: str) -> None:
    mock_model.call("wait", {})

    async def run() -> None:
        entered = asyncio.Event()
        cleaned = asyncio.Event()

        @function_tool
        async def wait() -> str:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()
            return "Done"

        async def check(_text: str) -> bool:
            raise AssertionError("Acceptance check after interruption")

        async with Agent(model="offline", tools=[wait]).session(environment=None) as session:
            task = asyncio.create_task(accept_output(session.stream("Wait"), check=check))
            try:
                await asyncio.wait_for(entered.wait(), timeout=10)
                if stop == "interrupt":
                    await asyncio.wait_for(session.interrupt(), timeout=10)
                    with pytest.raises(RunError) as error:
                        await task
                    assert error.value.code == "turn_aborted"
                else:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                assert cleaned.is_set()
                assert session.snapshot() is not None
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure", ["rejection", "check_error", "missing_text", "stream_error", "progress_error"]
)
def test_no_accepted_output_on_failure(failure: str) -> None:
    async def run() -> None:
        checked: list[str] = []

        async def events() -> AsyncGenerator[RunEvent, None]:
            yield TextDelta(item_id="item_test", delta="private draft")
            if failure == "stream_error":
                raise EngineError("Stream failed")
            yield result(None if failure == "missing_text" else "private candidate")

        async def check(text: str) -> bool:
            checked.append(text)
            if failure == "check_error":
                raise ValueError("Check failed")
            return False

        async def progress() -> None:
            if failure == "progress_error":
                raise ValueError("Progress failed")

        expected = {
            "rejection": OutputRejected,
            "check_error": ValueError,
            "missing_text": OutputRejected,
            "stream_error": EngineError,
            "progress_error": ValueError,
        }[failure]
        with pytest.raises(expected) as error:
            await accept_output(TurnStream(events()), check=check, on_progress=progress)
        assert "private" not in str(error.value)
        assert checked == (
            []
            if failure in ("missing_text", "stream_error", "progress_error")
            else ["private candidate"]
        )

    asyncio.run(run())
