import asyncio
import multiprocessing
from concurrent.futures import ProcessPoolExecutor

import pytest

from agents.models._codex_session.agent import Agent
from agents.models._codex_session.errors import RunError
from agents.models._codex_session.session import Session
from agents.models._codex_session.sqlite import SQLiteSessionStorage
from agents.models._codex_session.store import InMemorySessionStorage, SessionNotFound


def test_resume_empty_session_then_hand_off_between_storage_and_state(mock_model):
    mock_model.reply("Alfama.")
    mock_model.reply("Hotel A.")
    mock_model.reply("Booked.")
    agent = Agent(model="gpt-5.4")
    storage = InMemorySessionStorage()

    async def chat():
        with pytest.raises(SessionNotFound):
            async with agent.session(storage=storage, session_id="missing"):
                pytest.fail("Opened a missing session")
        async with agent.session(storage=storage) as original:
            key = original.id
            first = await agent.run("Pick a neighborhood.", storage=storage, session_id=key)
            with pytest.raises(RunError) as error:
                await original.run("Stale request")
            assert error.value.code == "session_changed"
        second = await agent.run("Find a hotel there.", state=first.state)
        assert second.session_id == first.session_id == key
        third = await agent.run("Book it.", storage=storage, state=second.state)
        assert third.session_id != key
        assert third.state.thread_id == first.state.thread_id

    asyncio.run(chat())
    assert "Alfama." in str(mock_model.requests[1]["input"])
    assert "Hotel A." in str(mock_model.requests[2]["input"])


def _follow_up(database, key):
    try:

        async def run():
            storage = SQLiteSessionStorage(database)
            session = (
                Session.resume(key, storage=storage)
                if key
                else Agent(model="gpt-5.4").session(storage=storage)
            )
            async with session:
                return (await session.run("Find a hotel there.")).session_id

        return asyncio.run(run())
    except RunError as error:
        return error.code


def test_sqlite_resumes_in_another_process(mock_model, tmp_path):
    mock_model.reply("Alfama.")
    mock_model.reply("Independent.")
    mock_model.reply("Hotel A.")
    database = tmp_path / "sessions.db"

    async def chat(pool):
        storage = SQLiteSessionStorage(database)
        agent = Agent(model="gpt-5.4", instructions="Prefer waterfront hotels.")
        first = await agent.run("Pick a neighborhood.", storage=storage, environment=None)

        async def follow_up(key):
            return await asyncio.get_running_loop().run_in_executor(pool, _follow_up, database, key)

        async def failed_update():
            async with storage.lock(first.session_id) as record:
                assert record.state is not None
                record.state.clear()
                assert await follow_up(first.session_id) == "conversation_busy"
                assert (await follow_up(None)).startswith("sess_")
                raise ValueError("rollback")

        with pytest.raises(ValueError, match="rollback"):
            await failed_update()
        assert await follow_up(first.session_id) == first.session_id

    with ProcessPoolExecutor(
        max_workers=1, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        asyncio.run(asyncio.wait_for(chat(pool), timeout=30))
    assert "Alfama." not in str(mock_model.requests[1]["input"])
    assert "Alfama." in str(mock_model.requests[2]["input"])
    assert "Prefer waterfront hotels." in str(mock_model.requests[2])
    assert "exec_command" not in str(mock_model.requests[2]["tools"])


@pytest.mark.usefixtures("native_runtime", "cli")
def test_resume_reattaches_app_code_and_sandbox(mock_model, workspace):
    from agents.models._codex_sandbox import local_sandbox
    from agents.models._codex_session.tool import function_tool

    @function_tool
    def destination() -> str:
        return "Lisbon"

    agent = Agent(model="gpt-5.4", tools=[destination])
    storage = InMemorySessionStorage()
    mock_model.call("destination", {})
    mock_model.reply("Done.")

    async def run():
        async with local_sandbox(workspace, id="box") as old:
            async with agent.session(storage=storage, environment=old) as session:
                key = session.id
                state = session.snapshot()
                assert state is not None
                assert old.token not in state.to_json() and old.url not in state.to_json()
        with pytest.raises(RunError, match="sandbox 'box'"):
            await agent.run("Find it.", storage=storage, session_id=key)
        async with local_sandbox(workspace, id="box") as box:
            with pytest.raises(RunError, match="destination"):
                async with Session.resume(key, storage=storage, environment=box):
                    pytest.fail("Missing Python tool")
            await agent.run("Find it.", storage=storage, session_id=key, environment=box)

    asyncio.run(run())
    assert "Lisbon" in str(mock_model.requests[1]["input"])
