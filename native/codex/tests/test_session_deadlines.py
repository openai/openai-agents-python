"""Offline deadline and interruption checks against the installed stock engine."""

import asyncio
from http.server import HTTPServer
from threading import Event, Thread

import pytest

from openai_agents.codex import (
    Agent,
    ApprovalRequest,
    InMemorySessionStorage,
    RunError,
    function_tool,
)
from openai_agents.codex.testing import MockModel, _handler


@pytest.mark.parametrize("stop", ["timeout", "cancel", "interrupt"])
def test_stop_cleans_up_async_tool_before_reusing_session(mock_model: MockModel, stop: str) -> None:
    mock_model.call("wait", {})
    mock_model.reply("Continued.")

    async def exercise() -> None:
        started = asyncio.Event()
        cleaned = asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.set()
            try:
                await asyncio.Future[None]()
            except asyncio.CancelledError:
                if stop == "timeout":
                    return "Discarded late result."
                raise
            finally:
                await asyncio.sleep(0)
                cleaned.set()
            return "Unused."

        storage = InMemorySessionStorage()
        agent = Agent(model="test", tools=[wait])
        async with agent.session(environment=None, storage=storage) as session:
            run = asyncio.create_task(session.run("Wait."))
            await asyncio.wait_for(started.wait(), timeout=10)
            if stop == "timeout":
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(run, timeout=0.01)
            elif stop == "cancel":
                run.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await run
            else:
                await session.interrupt()
                with pytest.raises(RunError) as error:
                    await run
                assert error.value.code == "turn_aborted"
                assert error.value.turn_id
            assert cleaned.is_set()
            assert run.done()
            assert len(mock_model.requests) == 1
            snapshot = session.snapshot()
            assert snapshot is not None
            async with agent.session(
                environment=None, storage=storage, session_id=session.id
            ) as restored:
                assert restored.snapshot() == snapshot
            result = await session.run("Continue.")
            assert result.output_text == "Continued."
            assert result.session_id == session.id

    asyncio.run(asyncio.wait_for(exercise(), timeout=20))
    assert len(mock_model.requests) == 2
    assert "Discarded late result." not in str(mock_model.requests[-1]["input"])


def test_repeated_cancellation_retains_turn_until_async_cleanup_finishes(
    mock_model: MockModel,
) -> None:
    mock_model.call("wait", {})
    mock_model.reply("Continued.")

    async def exercise() -> None:
        started = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()
        cleaned = asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.set()
            try:
                await asyncio.Future[None]()
            finally:
                cleaning.set()
                await release.wait()
                cleaned.set()
            return "Unused."

        async with Agent(model="test", tools=[wait]).session(environment=None) as session:
            run = asyncio.create_task(session.run("Wait."))
            try:
                await asyncio.wait_for(started.wait(), timeout=10)
                run.cancel()
                await asyncio.wait_for(cleaning.wait(), timeout=10)
                run.cancel()
                # A loop barrier lets cancellation reach the waiting consumer.
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                assert not run.done()
            finally:
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await run
            assert cleaned.is_set()
            assert len(mock_model.requests) == 1
            assert (await session.run("Continue.")).output_text == "Continued."

    asyncio.run(asyncio.wait_for(exercise(), timeout=20))


def test_deadline_interrupts_stalled_response_and_preserves_session(
    mock_model: MockModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A response barrier exercises native request interruption without replacing the engine.
    started = Event()
    release = Event()
    mock_model.reply("Expired response.")
    mock_model.reply("Continued.")

    class StalledResponse(_handler(mock_model)):  # type: ignore[misc]
        def respond(self, status: int, content_type: str, body: bytes) -> None:
            if content_type == "text/event-stream" and not started.is_set():
                started.set()
                release.wait(timeout=10)
            try:
                super().respond(status, content_type, body)  # pyright: ignore[reportAttributeAccessIssue]
            except (BrokenPipeError, ConnectionResetError):
                pass

    async def exercise() -> None:
        async with Agent(model="test").session(environment=None) as session:
            run = asyncio.create_task(session.run("Wait for a response."))
            bounded: asyncio.Task[object] | None = None
            try:
                assert await asyncio.to_thread(started.wait, 10)
                bounded = asyncio.create_task(asyncio.wait_for(run, timeout=0.01))
                done, _ = await asyncio.wait({bounded}, timeout=2)
                assert done, "Interruption must finish while the response is still stalled"
                with pytest.raises(asyncio.TimeoutError):
                    await bounded
                assert run.done()
                assert session.snapshot() is not None
                assert len(mock_model.requests) == 1
            finally:
                release.set()
                if bounded is not None:
                    await asyncio.gather(bounded, return_exceptions=True)
            assert (await session.run("Continue.")).output_text == "Continued."

    with HTTPServer(("127.0.0.1", 0), StalledResponse) as server:
        monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            asyncio.run(asyncio.wait_for(exercise(), timeout=20))
        finally:
            release.set()
            server.shutdown()
            thread.join()
    assert len(mock_model.requests) == 2


def test_pending_approval_and_async_tool_wait_for_application_decisions(
    mock_model: MockModel,
) -> None:
    mock_model.call("wait", {})
    mock_model.reply("Finished.")

    async def exercise() -> None:
        approval_started = asyncio.Event()
        tool_started = asyncio.Event()
        approve = asyncio.Future[bool]()
        result = asyncio.Future[str]()

        async def review(request: ApprovalRequest) -> bool:
            assert request.kind == "function_tool"
            approval_started.set()
            return await approve

        @function_tool(needs_approval=True)
        async def wait() -> str:
            tool_started.set()
            return await result

        agent = Agent(model="test", tools=[wait], approval_handler=review)
        async with agent.session(environment=None) as session:
            run = asyncio.create_task(session.run("Wait for an approved result."))
            try:
                await asyncio.wait_for(approval_started.wait(), timeout=10)
                assert not tool_started.is_set()
                assert not run.done()
                assert len(mock_model.requests) == 1
                approve.set_result(True)
                await asyncio.wait_for(tool_started.wait(), timeout=10)
                assert not run.done()
                assert len(mock_model.requests) == 1
                result.set_result("Resolved asynchronously.")
                assert (await run).output_text == "Finished."
            finally:
                if not run.done():
                    run.cancel()
                await asyncio.gather(run, return_exceptions=True)

    asyncio.run(asyncio.wait_for(exercise(), timeout=20))
    assert len(mock_model.requests) == 2
    assert "Resolved asynchronously." in str(mock_model.requests[-1]["input"])
