import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from copy import deepcopy

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    InMemorySessionStorage,
    SQLiteSessionStorage,
    StoredConversation,
)
from openai_agents.codex.extensions.store_filter import FilteredConversationStore

SECRET = "fixture-secret-7"
REDACTED = "[removed]"


async def redact_messages(state: ConversationState) -> ConversationState:
    # This fixture explicitly owns these plaintext fields, including duplicated events.
    for item in state["items"]:
        payload = item.get("payload", {})
        if item["type"] == "response_item" and payload.get("type") == "message":
            for part in payload["content"]:
                if part["type"] in ("input_text", "output_text"):
                    part["text"] = part["text"].replace(SECRET, REDACTED)
        elif item["type"] == "event_msg":
            field = {
                "user_message": "message",
                "agent_message": "message",
                "task_complete": "last_agent_message",
            }.get(payload.get("type"))
            if field and isinstance(payload.get(field), str):
                payload[field] = payload[field].replace(SECRET, REDACTED)
    return state


def snapshot(text=SECRET):
    # These store-level fixtures exercise the Python contract without native replay.
    return ConversationState(
        version=1,
        thread_id="thread",
        session_id="session",
        items=[
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        ],
    )


class TransactionStore:
    """Expose commit, rollback, and ownership independently of built-in stores."""

    def __init__(self):
        self.saved = None
        self.active = False
        self.writes = 0
        self.fail_commit = False

    @asynccontextmanager
    async def lock(self, conversation_id):
        assert conversation_id == "session"
        if self.active:
            raise RuntimeError("busy")
        self.active = True
        try:
            record = StoredConversation(deepcopy(self.saved))
            yield record
            if self.fail_commit:
                raise OSError("commit failed")
            if record.state is not None:
                self.saved = deepcopy(record.state)
                self.writes += 1
        finally:
            self.active = False


@pytest.fixture(params=["memory", "sqlite", "generic"])
def backend(request, tmp_path):
    if request.param == "memory":
        return InMemorySessionStorage()
    if request.param == "sqlite":
        return SQLiteSessionStorage(tmp_path / "snapshots.db")
    return TransactionStore()


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
@pytest.mark.parametrize("api", ["store", "storage"])
def test_agent_filters_first_write_and_resumes(mock_model, tmp_path, kind, api):
    path = tmp_path / "snapshots.db"
    backend = InMemorySessionStorage() if kind == "memory" else SQLiteSessionStorage(path)
    filtered = FilteredConversationStore(backend, transform=redact_messages)
    mock_model.reply(f"First {SECRET}.")
    mock_model.reply("Second.")
    mock_model.reply("Reopened.")

    async def run():
        agent = Agent(model="test")
        if api == "store":
            first = await agent.run(
                f"Remember {SECRET}.",
                store=filtered,
                conversation_id="session",
                environment=None,
            )
            second = await agent.run(
                "Continue.", store=filtered, conversation_id="session", environment=None
            )
        else:
            async with agent.session(storage=filtered, environment=None) as session:
                first = await session.run(f"Remember {SECRET}.")
                second = await session.run("Continue.")
                assert SECRET not in session.snapshot().to_json()
        assert SECRET in first.state.to_json()
        assert first.final_output == f"First {SECRET}."
        assert first.session_id == second.session_id
        key = first.session_id
        reopened_backend = backend if kind == "memory" else SQLiteSessionStorage(path)
        async with reopened_backend.lock(key) as stored:
            assert SECRET not in stored.state.to_json()
            assert REDACTED in stored.state.to_json()
            assert stored.state.thread_id == first.state.thread_id
            stored.state = None
        reopened = await agent.run(
            "Recall.",
            storage=FilteredConversationStore(reopened_backend, transform=redact_messages),
            session_id=key,
            environment=None,
        )
        assert reopened.state.thread_id == first.state.thread_id
        assert reopened.final_output == "Reopened."

    asyncio.run(run())
    assert SECRET not in str(mock_model.requests[2]["input"])
    assert REDACTED in str(mock_model.requests[2]["input"])
    if kind == "sqlite":
        with closing(sqlite3.connect(path)) as db:
            payloads = db.execute("SELECT snapshot FROM agents_codex_conversations").fetchall()
        assert payloads and all(SECRET not in row[0] for row in payloads)
        assert all(
            SECRET.encode() not in file.read_bytes()
            for file in tmp_path.rglob("*")
            if file.is_file()
        )


def test_private_copies_and_untouched_reads(backend):
    retained = []

    async def transform(state):
        retained.append(state)
        return await redact_messages(state)

    async def run():
        filtered = FilteredConversationStore(backend, transform=transform)
        source = snapshot()
        async with filtered.lock("session") as record:
            record.state = source
        assert SECRET in source.to_json()
        assert SECRET not in record.state.to_json()
        retained[0].clear()
        record.state.clear()
        async with filtered.lock("session") as loaded:
            assert loaded.state == await redact_messages(snapshot())
        assert len(retained) == 1
        if isinstance(backend, TransactionStore):
            assert backend.writes == 1
        async with filtered.lock("session") as record:
            record.state = None
        async with backend.lock("session") as loaded:
            assert loaded.state == await redact_messages(snapshot())

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["body", "transform", "cancel"])
def test_failure_rolls_back_and_releases_lock(backend, failure):
    async def run():
        initial = snapshot("previous")
        async with backend.lock("session") as record:
            record.state = initial
        entered = asyncio.Event()

        async def transform(state):
            state.clear()
            entered.set()
            if failure == "cancel":
                await asyncio.Event().wait()
            raise ValueError("rejected")

        filtered = FilteredConversationStore(backend, transform=transform)

        async def update():
            async with filtered.lock("session") as record:
                record.state = snapshot()
                if failure == "body":
                    raise ValueError("body failed")

        if failure == "cancel":
            task = asyncio.create_task(update())
            try:
                await entered.wait()
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        else:
            with pytest.raises(ValueError, match="body failed|rejected"):
                await update()
            assert entered.is_set() == (failure == "transform")
        async with backend.lock("session") as record:
            assert record.state == initial

    asyncio.run(asyncio.wait_for(run(), timeout=10))


@pytest.mark.parametrize(
    "change",
    [
        "thread_id",
        "session_id",
        "missing_id",
        "wrong_type",
        "version",
        "codex_revision",
        "children",
    ],
)
def test_invalid_transform_rolls_back(backend, change):
    async def transform(state):
        if change == "wrong_type":
            return dict(state)
        if change == "children":
            state["children"] = [{"thread_id": "other"}]
        elif change == "missing_id":
            del state["session_id"]
        else:
            state[change] = "changed"
        return state

    async def run():
        filtered = FilteredConversationStore(backend, transform=transform)
        with pytest.raises((TypeError, ValueError), match="ConversationState|identities"):
            async with filtered.lock("session") as record:
                record.state = snapshot()
        async with backend.lock("session") as record:
            assert record.state is None

    asyncio.run(run())


def test_backend_keeps_lock_during_transform_and_commit_failure():
    backend = TransactionStore()
    retained = []

    async def transform(state):
        assert backend.active
        with pytest.raises(RuntimeError, match="busy"):
            async with backend.lock("session"):
                pytest.fail("Acquired overlapping lock")
        retained.append(state)
        return await redact_messages(state)

    async def run():
        filtered = FilteredConversationStore(backend, transform=transform)
        backend.fail_commit = True
        source = snapshot()
        with pytest.raises(OSError, match="commit failed"):
            async with filtered.lock("session") as record:
                record.state = source
        assert backend.saved is None
        assert backend.writes == 0
        assert record.state is source
        assert SECRET in source.to_json()
        assert len(retained) == 1
        assert not backend.active
        backend.fail_commit = False
        async with filtered.lock("session") as record:
            record.state = source
        assert backend.writes == 1
        assert SECRET not in backend.saved.to_json()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_session_tracks_the_initial_filtered_checkpoint(mock_model, tmp_path, kind):
    async def redact_name(state):
        state["sdk_settings"]["agent"]["name"] = "[removed]"
        return state

    async def run():
        backend = (
            InMemorySessionStorage()
            if kind == "memory"
            else SQLiteSessionStorage(tmp_path / "checkpoint.db")
        )
        filtered = FilteredConversationStore(backend, transform=redact_name)
        agent = Agent(model="test", name=SECRET)
        async with agent.session(storage=filtered, environment=None) as session:
            async with backend.lock(session.id) as record:
                saved = record.state
                assert saved["sdk_settings"]["agent"]["name"] == "[removed]"
                record.state = None
            assert session.snapshot() == saved
            mock_model.reply("Continued.")
            assert (await session.run("Continue.")).final_output == "Continued."
        mock_model.reply("Resumed.")
        async with agent.session(
            storage=filtered, session_id=session.id, environment=None
        ) as reopened:
            assert (await reopened.run("Continue.")).final_output == "Resumed."

    asyncio.run(run())


def test_session_tracks_the_innermost_commit(mock_model):
    async def redact_name(state):
        state["sdk_settings"]["agent"]["name"] = REDACTED
        return state

    async def run():
        backend = InMemorySessionStorage()
        inner = FilteredConversationStore(backend, transform=redact_name)
        outer = FilteredConversationStore(inner, transform=redact_messages)
        agent = Agent(model="test", name=SECRET)
        async with agent.session(storage=outer, environment=None) as session:
            async with backend.lock(session.id) as saved:
                assert session.snapshot() == saved.state
                assert saved.state["sdk_settings"]["agent"]["name"] == REDACTED
            mock_model.reply(f"Remember {SECRET}.")
            await session.run(f"Remember {SECRET}.")
            async with backend.lock(session.id) as saved:
                assert session.snapshot() == saved.state
                assert SECRET not in saved.state.to_json()
                assert REDACTED in saved.state.to_json()
            mock_model.reply("Continued.")
            assert (await session.run("Continue.")).final_output == "Continued."

    asyncio.run(run())
