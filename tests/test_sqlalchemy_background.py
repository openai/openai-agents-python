from __future__ import annotations

import asyncio
import logging
import traceback
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from agents import Agent
from agents.decorators import tool
from agents.extensions.durable_background import (
    BackgroundStoreError,
    Conversation,
    DurableBackgroundAgents,
    StoredConversation,
)
from agents.extensions.sqlalchemy_background import SQLAlchemyBackgroundStore
from agents.testing import ScriptedModel, assistant_message, function_call

_Engines = tuple[AsyncEngine, AsyncEngine]
_key = Conversation("shopper", "billing")


@pytest_asyncio.fixture(loop_scope="function")
async def engines(tmp_path: Path) -> AsyncIterator[_Engines]:
    url = f"sqlite+aiosqlite:///{tmp_path / 'background.db'}"
    first, second = create_async_engine(url), create_async_engine(url)
    try:
        yield first, second
    finally:
        await asyncio.gather(first.dispose(), second.dispose())


async def test_first_writers_and_workers_share_one_cursor_and_claim(engines: _Engines) -> None:
    stores = [SQLAlchemyBackgroundStore(engine) for engine in engines]
    created = await asyncio.gather(*(s.create_tables() for s in stores), return_exceptions=True)
    assert created == [None, None]

    def append(row: StoredConversation) -> int:
        n = int(row.state or "0")
        assert n == row.cursor
        row.state = str(n + 1)
        row.events.append(row.state)
        row.background_due_at = row.now
        return n

    results = await asyncio.gather(
        *(s.transact(_key, append) for s in stores * 2), return_exceptions=True
    )
    assert set(results) == {0, 1, 2, 3}
    assert await stores[0].read_events(_key, after=1, limit=2) == [(2, "2"), (3, "3")]
    assert await stores[1].read_events(_key, after=2, limit=5) == [(3, "3"), (4, "4")]

    def claim(row: StoredConversation) -> bool:
        assert row.key == _key
        assert row.background_due_at is not None and row.background_due_at <= row.now
        row.background_due_at = row.now + 60
        return False

    claims = await asyncio.gather(
        *(s.transact(None, claim) for s in stores), return_exceptions=True
    )
    assert any(result is False for result in claims)
    assert claims.count(None) == 1
    # An idle worker can check for work while another connection owns the SQLite writer.
    async with engines[0].begin() as holder:
        await holder.exec_driver_sql("BEGIN IMMEDIATE")
        assert await stores[1].transact(None, claim) is None


async def test_namespace_account_and_session_isolate_work_and_events(engines: _Engines) -> None:
    primary = SQLAlchemyBackgroundStore(engines[0])
    other = SQLAlchemyBackgroundStore(engines[1], namespace="other")
    await primary.create_tables()

    def schedule(row: StoredConversation) -> None:
        row.state = "1"
        row.events.extend(["1", "2"])
        row.background_due_at = 0

    await primary.transact(_key, schedule)
    for store, key in [
        (other, _key),
        (primary, Conversation("another", _key.session_id)),
        (primary, Conversation(_key.account_id, "another")),
    ]:
        assert await store.read_events(key, after=0, limit=1) == []
        assert await store.transact(key, lambda row: (row.state, row.cursor)) == (None, 0)
    assert await other.transact(None, lambda row: row.key) is None
    assert await primary.transact(None, lambda row: row.key) == _key
    assert await primary.read_events(_key, after=0, limit=2) == [(1, "1"), (2, "2")]


async def test_failed_change_and_event_batch_roll_back_without_leaking_data(
    engines: _Engines, caplog: pytest.LogCaptureFixture
) -> None:
    writer, reader = (SQLAlchemyBackgroundStore(engine) for engine in engines)
    await writer.create_tables()
    # Abort on the second event after the state and first event have been written.
    async with engines[0].begin() as db:
        await db.exec_driver_sql(
            """CREATE TRIGGER reject_batch BEFORE INSERT ON agent_background_events
               WHEN NEW.cursor = 2 BEGIN SELECT RAISE(ABORT, 'private-event'); END"""
        )

    def batch(row: StoredConversation) -> None:
        row.state = '"private-state"'
        row.events.extend(['"first"', '"private-event"'])
        row.background_due_at = row.now

    def abort(row: StoredConversation) -> None:
        batch(row)
        raise LookupError("cancel change")

    with pytest.raises(LookupError, match="cancel change"):
        await writer.transact(_key, abort)
    with caplog.at_level(logging.INFO, logger="sqlalchemy.engine"):
        with pytest.raises(BackgroundStoreError, match="IntegrityError") as failure:
            await writer.transact(_key, batch)
    assert failure.value.__cause__ is failure.value.__context__ is None
    assert "private-" not in str(failure.value) + caplog.text
    assert engines[0].sync_engine.hide_parameters is False
    assert await reader.read_events(_key, after=0, limit=2) == []
    assert await reader.transact(
        _key, lambda row: (row.state, row.background_due_at, row.cursor)
    ) == (
        None,
        None,
        0,
    )


async def test_repeated_cancellation_waits_for_the_transaction_to_settle(engines: _Engines) -> None:
    writer, reader = (SQLAlchemyBackgroundStore(engine) for engine in engines)
    await writer.create_tables()

    async def submit() -> None:
        owner = asyncio.current_task()
        assert owner is not None

        def change(row: StoredConversation) -> None:
            row.state = "1"
            row.events.append("1")
            # Cancel the caller after the decision but before the database writes.
            owner.cancel()
            asyncio.get_running_loop().call_soon(owner.cancel)

        await writer.transact(_key, change)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(submit())
    assert await reader.read_events(_key, after=0, limit=1) == [(1, "1")]
    assert await reader.transact(_key, lambda row: (row.state, row.cursor)) == ("1", 1)


async def test_sqlite_requires_a_file() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        with pytest.raises(ValueError, match="database file"):
            SQLAlchemyBackgroundStore(engine)
    finally:
        await engine.dispose()


async def test_new_worker_resumes_one_approval_and_commits_one_reply(engines: _Engines) -> None:
    purchases = []

    async def authorize(key: Conversation) -> bool:
        return key == _key

    @tool(needs_approval=True)
    async def reserve() -> str:
        purchases.append("reservation")
        return "Reserved."

    def service(store: SQLAlchemyBackgroundStore, starting: bool) -> DurableBackgroundAgents:
        specialist = ScriptedModel(
            [[function_call("reserve", {}, call_id="one")]]
            if starting
            else [[assistant_message("Reserved.")]]
        )
        main = ScriptedModel(
            [
                [function_call("read_background_result", {}, call_id="read")],
                [assistant_message("Your phone is reserved.")],
            ]
        )
        return DurableBackgroundAgents(
            store,
            Agent(name="assistant", model=main),
            [Agent(name="shop", model=specialist, tools=[reserve])],
            authorize=authorize,
        )

    a, b = (SQLAlchemyBackgroundStore(engine) for engine in engines)
    await a.create_tables()
    first = service(a, True)
    phone = first.chat(account_id=_key.account_id, session_id=_key.session_id)
    task_id = await phone.start("shop", "Reserve", request_id="watch")
    assert not await first.run_once(queue="foreground")
    assert await first.run_once(queue="background")
    before = (await phone.events())[-1]
    assert before.status == "waiting" and not purchases

    replacement = service(b, False)
    tablet = replacement.chat(account_id=_key.account_id, session_id=_key.session_id)
    assert await tablet.start("shop", "Reserve", request_id="watch") == task_id
    snapshot = await tablet.get(task_id)
    assert snapshot and len(snapshot.approvals) == 1
    await asyncio.gather(
        *(device.approve(task_id, snapshot.approvals[0].id) for device in (phone, tablet))
    )
    assert await replacement.run_once(queue="background")
    assert purchases == ["reservation"]
    assert not await first.run_once(queue="background")
    assert (
        sum(
            await asyncio.gather(
                first.run_once(queue="foreground"),
                replacement.run_once(queue="foreground"),
            )
        )
        == 1
    )
    replay = await phone.events(after=before.cursor)
    assert replay == await tablet.events(after=before.cursor)
    assert [e.text for e in replay if e.type == "reply"] == ["Your phone is reserved."]
    assert not await replacement.run_once()


@pytest.mark.parametrize("error", [ConnectionRefusedError, asyncio.TimeoutError])
async def test_database_outages_are_redacted_store_errors(error: type[Exception]) -> None:
    async def unavailable():
        raise error("private database address")

    engine = create_async_engine("postgresql+asyncpg://", async_creator=unavailable)
    try:
        store = SQLAlchemyBackgroundStore(engine)
        with pytest.raises(BackgroundStoreError) as failed:
            await store.transact(None, lambda row: row.key)
        assert failed.value.__context__ is None and failed.value.__cause__ is None
        assert "private database address" not in str(failed.value)
    finally:
        await engine.dispose()


async def test_change_exceptions_do_not_look_like_connection_failures(engines: _Engines) -> None:
    store = SQLAlchemyBackgroundStore(engines[0])
    await store.create_tables()
    failure = TimeoutError("change failed")

    def abort(row: StoredConversation) -> None:
        row.state = "uncommitted"
        raise failure

    with pytest.raises(TimeoutError) as caught:
        await store.transact(_key, abort)
    assert caught.value is failure
    assert await store.transact(_key, lambda row: row.state) is None


async def test_redacted_storage_errors_exclude_chat_inputs(engines: _Engines) -> None:
    async def allow(key: Conversation) -> bool:
        return key == _key

    # Before create_tables(), every request fails with a database error.
    service = DurableBackgroundAgents(
        SQLAlchemyBackgroundStore(engines[0]),
        Agent(name="assistant"),
        [Agent(name="stock")],
        authorize=allow,
    )
    chat = service.chat(account_id=_key.account_id, session_id=_key.session_id)
    for command in (
        lambda: chat.send("private text", request_id="user"),
        lambda: chat.start("stock", "private text", request_id="watch"),
        lambda: chat.answer("task", "question", "private text"),
        lambda: chat.update("task", "private text", request_id="update"),
    ):
        with pytest.raises(BackgroundStoreError) as raised:
            await command()
        frames = traceback.TracebackException.from_exception(
            raised.value, capture_locals=True
        ).stack
        assert not any("private text" in str(frame.locals) for frame in frames[1:])
