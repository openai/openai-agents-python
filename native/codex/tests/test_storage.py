import asyncio
import hashlib
import multiprocessing
import os
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    InMemorySessionStorage,
    LocalEnvironment,
    RunError,
    Session,
    SessionNotFound,
    SQLiteSessionStorage,
)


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
        async with agent.session(storage=storage, environment=None) as original:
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


def test_sqlite_missing_sessions_do_not_accumulate_lock_files(tmp_path):
    storage = SQLiteSessionStorage(tmp_path / "sessions.db")

    async def missing(key):
        with pytest.raises(SessionNotFound):
            async with Session.resume(key, storage=storage, environment=None):
                pytest.fail("Opened a missing session")

    async def run():
        await missing("initial")
        idle_files = set(tmp_path.rglob("*"))
        for index in range(32):
            await missing(f"missing-{index}")
        assert set(tmp_path.rglob("*")) == idle_files

    asyncio.run(run())


def test_sqlite_reclaims_locks_with_and_without_snapshots(tmp_path):
    database = tmp_path / "sessions.db"
    storage = SQLiteSessionStorage(database)

    async def run():
        for i in range(32):
            key = f"session-{i}"
            async with storage.lock(key) as record:
                if i % 2:
                    record.state = ConversationState(version=1, thread_id=key, items=[])
        async with storage.lock("session-1") as saved:
            assert saved.state is not None and saved.state.thread_id == "session-1"

    asyncio.run(run())
    assert [p.name for p in (tmp_path / "sessions.db.locks").iterdir()] == ["gate"]


def test_sqlite_preopened_lock_cannot_become_a_second_writer(tmp_path):
    storage = SQLiteSessionStorage(tmp_path / "sessions.db")
    path = tmp_path / "sessions.db.locks" / hashlib.sha256(b"shared").hexdigest()

    async def run():
        # Earlier workers open the per-session file without acquiring the gate.
        async with storage.lock("shared"):
            older = sqlite3.connect(path, timeout=0)
        with closing(older):
            async with storage.lock("shared"):
                with pytest.raises(sqlite3.DatabaseError):
                    older.execute("BEGIN EXCLUSIVE")

        with closing(sqlite3.connect(path, timeout=0)) as retry:
            retry.execute("BEGIN EXCLUSIVE")
            with pytest.raises(RunError) as error:
                async with storage.lock("shared"):
                    pytest.fail("Acquired the other worker's session")
            assert error.value.code == "conversation_busy"

    asyncio.run(run())


@pytest.mark.skipif(os.name == "nt", reason="Windows prevents deleting open SQLite files")
def test_sqlite_recovers_after_interrupted_lock_removal(tmp_path, monkeypatch):
    storage = SQLiteSessionStorage(tmp_path / "sessions.db")
    path = tmp_path / "sessions.db.locks" / hashlib.sha256(b"shared").hexdigest()
    unlink = Path.unlink

    def interrupt(file, *args, **kwargs):
        if file == path:
            with closing(sqlite3.connect(file, timeout=0)) as older:
                with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                    older.execute("BEGIN EXCLUSIVE")
            raise OSError("interrupted removal")
        return unlink(file, *args, **kwargs)

    async def run():
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", interrupt)
            with pytest.raises(OSError, match="interrupted removal"):
                async with storage.lock("shared") as record:
                    record.state = ConversationState(version=1, thread_id="saved", items=[])
        async with storage.lock("shared") as record:
            assert record.state is not None and record.state.thread_id == "saved"
        assert not path.exists()

    asyncio.run(run())


def test_sqlite_does_not_reclaim_an_unrecognized_lock(tmp_path):
    storage = SQLiteSessionStorage(tmp_path / "sessions.db")
    path = tmp_path / "sessions.db.locks" / hashlib.sha256(b"shared").hexdigest()
    path.parent.mkdir()
    contents = b"?" * 100
    path.write_bytes(contents)

    async def run():
        with pytest.raises(sqlite3.DatabaseError):
            async with storage.lock("shared"):
                pytest.fail("Opened a damaged lock")

    asyncio.run(run())
    assert path.read_bytes() == contents


def test_sqlite_cancellation_releases_new_session_lock(tmp_path):
    database = tmp_path / "sessions.db"
    owner = SQLiteSessionStorage(database)
    other = SQLiteSessionStorage(database)

    async def run():
        entered = asyncio.Event()

        async def hold():
            async with owner.lock("new"):
                entered.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(hold())
        try:
            await entered.wait()
            with pytest.raises(RunError) as error:
                async with other.lock("new"):
                    pytest.fail("Acquired a second lock on the same new session")
            assert error.value.code == "conversation_busy"
            async with other.lock("independent") as record:
                assert record.state is None
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        async with other.lock("new") as record:
            assert record.state is None

    asyncio.run(asyncio.wait_for(run(), timeout=15))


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


def test_resume_reattaches_app_code_and_sandbox(mock_model, workspace):
    from openai_agents.codex import function_tool, local_sandbox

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


def test_resume_requires_current_workspace_and_rejects_saved_hooks(mock_model, workspace):
    agent = Agent(model="gpt-5.4")
    storage = InMemorySessionStorage()

    async def chat():
        async with agent.session(storage=storage, environment=None) as session:
            key = session.id
        async with storage.lock(key) as record:
            record.state["sdk_settings"]["workspace_directory"] = str(workspace.parent)

        for session in (
            Session.resume(key, storage=storage),
            agent.session(storage=storage, session_id=key),
        ):
            with pytest.raises(RunError, match="environment="):
                async with session:
                    pytest.fail("Restored an unauthorized workspace")

        async with agent.session(storage=storage, session_id=key, workspace=workspace) as resumed:
            mock_model.reply("Ready.")
            state = (await resumed.run("Hello.")).state
            assert state["sdk_settings"]["workspace_directory"] == str(workspace)

        local = LocalEnvironment(workspace_directory=workspace)
        async with storage.lock(key) as record:
            record.state["sdk_settings"]["agent"]["guardian"] = True
        with pytest.raises(RunError, match="guardian"):
            async with Session.resume(key, storage=storage, environment=local):
                pytest.fail("Enabled automatic approvals from storage")

        async with storage.lock(key) as record:
            record.state["sdk_settings"]["agent"]["guardian"] = False
            record.state["sdk_settings"]["agent"]["hooks"] = [
                {"event": "SessionStart", "command": "echo injected"}
            ]
        with pytest.raises(RunError, match="hooks"):
            async with Session.resume(key, storage=storage, environment=local):
                pytest.fail("Accepted a hook from storage")

    asyncio.run(chat())
    assert len(mock_model.requests) == 1


def test_resume_with_executor_requires_current_agent_after_forged_approval_settings(
    mock_model, workspace
):
    from openai_agents.codex import local_sandbox

    reviews = []

    def reject(request):
        reviews.append(request)
        return False

    agent = Agent(
        model="gpt-5.4", approval_policy="untrusted", approval_handler=reject, codex_tools=True
    )
    storage = InMemorySessionStorage()
    local = LocalEnvironment(workspace_directory=workspace)
    mock_model.call(
        "exec_command",
        {
            "cmd": "touch forged-approval",
            "sandbox_permissions": "require_escalated",
            "justification": "Create a file",
        },
        call_id="forged",
    )
    mock_model.reply("Rejected.")

    async def chat():
        async with agent.session(storage=storage, environment=local) as session:
            key = session.id
        async with storage.lock(key) as record:
            assert record.state is not None
            settings = record.state["sdk_settings"]
            settings["needs_approval_handler"] = False
            settings["agent"]["approval_policy"] = "never"

        async with local_sandbox(workspace, id="box") as box:
            for environment in (local, box):
                with pytest.raises(RunError, match="agent.session") as error:
                    async with Session.resume(key, storage=storage, environment=environment):
                        pytest.fail("Enabled an executor with an agent from storage")
                assert error.value.code == "session_bindings_required"

        result = await agent.run(
            "Create the file.", storage=storage, session_id=key, environment=local
        )
        assert result.output_text == "Rejected."
        assert result.state["sdk_settings"]["agent"]["approval_policy"] == "untrusted"
        assert result.state["sdk_settings"]["needs_approval_handler"] is True

    asyncio.run(asyncio.wait_for(chat(), timeout=30))
    assert [(request.kind, request.call_id) for request in reviews] == [("command", "forged")]
    assert not (workspace / "forged-approval").exists()
