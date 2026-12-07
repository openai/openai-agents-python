import asyncio
import gc
import weakref

import pytest

from openai_agents.codex import (
    Agent,
    EngineError,
    RunError,
    RunHooks,
    SQLiteSessionStorage,
    ToolCallOutputItem,
    function_tool,
)


@pytest.mark.parametrize("session_stream", [False, True], ids=["agent", "session"])
@pytest.mark.parametrize("guarded", [False, True], ids=["plain", "guarded"])
def test_detached_stream_finishes_saves_and_resumes(mock_model, tmp_path, session_stream, guarded):
    mock_model.call("lookup", {})
    mock_model.reply("Forecast saved.")
    mock_model.reply("Continued.")
    calls = []
    storage = SQLiteSessionStorage(tmp_path / "turns.sqlite")

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        @function_tool
        async def lookup() -> str:
            started.set()
            await release.wait()
            calls.append("saved")
            return "Rain expected."

        agent = Agent(model="test", tools=[lookup])
        options = {"storage": storage, "output_guardrail": (lambda _: True) if guarded else None}

        async def finish(owner):
            async with owner.stream("Look up the forecast.") as events:
                await anext(events)
                await asyncio.wait_for(events.detach(), 1)
                await events.detach()
            try:
                await started.wait()
                assert not calls
                with pytest.raises(StopAsyncIteration):
                    await anext(events)
                waiter = asyncio.create_task(events.get_final_result())
                await asyncio.sleep(0)
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiter
                assert not calls
                release.set()
                result = await events.get_final_result()
                assert await events.get_final_result() is result
                return result
            finally:
                release.set()
                await events.aclose()

        if session_stream:
            async with agent.session(**options) as session:
                result = await finish(session)
                assert session.snapshot() == result.state
        else:
            # Agent.stream owns and closes its session after the detached turn.
            async with agent.stream("Look up the forecast.", **options) as events:
                await anext(events)
                await asyncio.wait_for(events.detach(), 1)
            try:
                await started.wait()
                assert not calls
                release.set()
                result = await events.get_final_result()
            finally:
                release.set()
                await events.aclose()

        assert result.final_output == "Forecast saved."
        assert any(
            isinstance(item, ToolCallOutputItem) and item.output == "Rain expected."
            for item in result.new_items
        )
        async with agent.session(session_id=result.session_id, **options) as resumed:
            if session_stream:
                followup = await resumed.stream("Continue.").get_final_result()
            else:
                followup = await resumed.run("Continue.")
            assert followup.final_output == "Continued."
            assert "Forecast saved." in followup.state.to_json()

    asyncio.run(asyncio.wait_for(run(), 15))
    assert calls == ["saved"]
    assert len(mock_model.requests) == 3


@pytest.mark.parametrize("stop", ["close", "interrupt", "session_exit"])
def test_explicit_shutdown_stops_detached_work(mock_model, stop):
    mock_model.call("lookup", {})

    async def run():
        started, cleaned = asyncio.Event(), asyncio.Event()

        @function_tool
        async def lookup() -> str:
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleaned.set()
            return "Unreachable."

        agent = Agent(model="test", tools=[lookup])
        async with agent.session() as session:
            async with session.stream("Wait.") as events:
                await anext(events)
                await events.detach()
            await started.wait()
            if stop == "close":
                await events.aclose()
            elif stop == "interrupt":
                await session.interrupt()
        assert cleaned.is_set()
        if stop == "close":
            with pytest.raises(asyncio.CancelledError):
                await events.get_final_result()
        else:
            with pytest.raises(RunError) as stopped:
                await events.get_final_result()
            assert stopped.value.code == "turn_aborted"

    asyncio.run(asyncio.wait_for(run(), 15))
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("failure", ["rejected", "guardrail", "observer"])
def test_detached_failure_remains_retrievable_and_private(mock_model, tmp_path, failure):
    secret = "Private candidate."
    mock_model.reply(secret)
    storage = SQLiteSessionStorage(tmp_path / "turns.sqlite")
    seen = []
    application_error = ValueError("Observer failed.")

    class Watch(RunHooks):
        async def on_model_response(self, _context, _agent, response):
            seen.append(response)

        async def on_final_output(self, *_args):
            if failure == "observer":
                raise application_error

    def check(candidate):
        if failure == "guardrail":
            raise ValueError(candidate)
        return failure != "rejected"

    async def run():
        agent = Agent(model="test")
        async with agent.session(storage=storage, hooks=Watch(), output_guardrail=check) as session:
            async with session.stream("Answer.") as events:
                await anext(events)
                await events.detach()
            for _ in range(2):
                if failure == "observer":
                    with pytest.raises(ValueError) as caught:
                        await events.get_final_result()
                    assert caught.value is application_error
                    snapshot = session.snapshot()
                    assert snapshot is not None and secret in snapshot.to_json()
                else:
                    with pytest.raises(RunError) as caught:
                        await events.get_final_result()
                    expected = (
                        "output_rejected" if failure == "rejected" else "output_guardrail_failed"
                    )
                    assert caught.value.code == expected
                    assert secret not in repr(vars(caught.value))
                    snapshot = session.snapshot()
                    assert snapshot is not None and secret not in snapshot.to_json()
                    assert not seen

    asyncio.run(asyncio.wait_for(run(), 15))


def test_abandoned_detached_handle_keeps_its_owned_session_alive(mock_model, tmp_path):
    mock_model.reply("Ready.")
    mock_model.call("lookup", {})
    mock_model.reply("Saved.")
    mock_model.reply("Resumed.")
    storage = SQLiteSessionStorage(tmp_path / "turns.sqlite")
    calls = []

    async def run():
        started, release, saved = asyncio.Event(), asyncio.Event(), asyncio.Event()

        @function_tool
        async def lookup() -> str:
            started.set()
            await release.wait()
            calls.append("lookup")
            return "Receipt."

        class Watch(RunHooks):
            async def on_final_output(self, *_args):
                saved.set()

        agent = Agent(model="test", tools=[lookup])
        first = await agent.run("Begin.", storage=storage)
        events = agent.stream(
            "Lookup.", storage=storage, session_id=first.session_id, hooks=Watch()
        )
        await anext(events)
        await events.detach()
        handle = weakref.ref(events)
        del events
        try:
            await started.wait()
            gc.collect()
            assert handle() is not None
            release.set()
            await saved.wait()
        finally:
            release.set()
            remaining = handle()
            if remaining is not None:
                await remaining.get_final_result()
        resumed = await agent.run("Continue.", storage=storage, session_id=first.session_id)
        assert resumed.final_output == "Resumed."
        assert "Receipt." in resumed.state.to_json()

    asyncio.run(asyncio.wait_for(run(), 15))
    assert calls == ["lookup"]


def test_detachment_rejects_an_inflight_read_without_stopping_it(mock_model):
    mock_model.call("lookup", {})
    mock_model.reply("Done.")

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        @function_tool
        async def lookup() -> str:
            started.set()
            await release.wait()
            return "Receipt."

        async with Agent(model="test", tools=[lookup]).stream("Lookup.") as events:
            reader = asyncio.create_task(events.get_final_result())
            try:
                await started.wait()
                with pytest.raises(EngineError, match="reader is awaiting"):
                    await events.detach()
                release.set()
                assert (await reader).final_output == "Done."
            finally:
                release.set()
                await reader

    asyncio.run(asyncio.wait_for(run(), 15))


def test_close_immediately_after_detach_cleans_up(mock_model):

    async def run():
        events = Agent(model="test").stream("Answer.")
        await events.detach()
        await events.aclose()
        await events.aclose()
        with pytest.raises(asyncio.CancelledError):
            await events.get_final_result()

    asyncio.run(asyncio.wait_for(run(), 15))
    assert not mock_model.requests


def test_agent_detachment_survives_reader_scope_exception(mock_model):
    mock_model.call("lookup", {})
    mock_model.reply("Saved.")

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        @function_tool
        async def lookup() -> str:
            started.set()
            await release.wait()
            return "Receipt."

        agent = Agent(model="test", tools=[lookup])
        with pytest.raises(ValueError, match="Reader left"):
            async with agent.stream("Lookup.") as events:
                await anext(events)
                await events.detach()
                raise ValueError("Reader left.")
        try:
            await started.wait()
            release.set()
            assert (await events.get_final_result()).final_output == "Saved."
        finally:
            release.set()
            await events.aclose()

    asyncio.run(asyncio.wait_for(run(), 15))
