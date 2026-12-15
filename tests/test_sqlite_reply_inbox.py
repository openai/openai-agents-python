from __future__ import annotations

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path

import pytest

from agents import Agent
from agents.extensions import background
from agents.extensions.sqlite_reply_inbox import ReplyInput, SQLiteReplyInbox
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call


def result(cursor: sqlite3.Cursor) -> ReplyInput | None:
    row = cursor.execute("SELECT item FROM stock WHERE approved=1").fetchone()
    if row is None:
        return None
    return ReplyInput(
        agent_name="Inventory",
        output=row[0],
        history=[{"role": "user", "content": "Tell me when it's back."}],
    )


def assistant() -> tuple[Agent, ScriptedModel]:
    model = ScriptedModel(
        [
            [function_call("read_background_result", {}, call_id="read")],
            [assistant_message("Pick up your phone at Pine Street.")],
        ]
    )
    return Agent(name="Assistant", model=model), model


@pytest.fixture
def store(tmp_path: Path) -> Path:
    path = tmp_path / "watch.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE stock(approved INTEGER, item TEXT)")
        db.execute("INSERT INTO stock VALUES(1, 'The phone is back at Pine Street.')")
    return path


async def test_two_devices_publish_one_message_and_see_it_after_restart(store: Path) -> None:
    def connect() -> SQLiteReplyInbox:
        return SQLiteReplyInbox(store, account_id="alex", session_id="chat")

    agent, model = assistant()
    phone, tablet = await asyncio.gather(
        connect().publish(agent, result_id="watch", load=result),
        connect().publish(agent, result_id="watch", load=result),
    )
    assert phone is not None and tablet is not None
    assert phone.id == tablet.id == "watch"
    assert phone.text == tablet.text == "Pick up your phone at Pine Street."
    assert phone.is_new != tablet.is_new and len(model.calls) == 2

    # A missing acknowledgment must not create another message or rerun the model.
    retry = await connect().publish(agent, result_id="watch", load=result)
    assert retry is not None and not retry.is_new and retry.text == phone.text
    assert len(model.calls) == 2
    assert await connect().get("watch", can_read=lambda cursor: True) == retry


def test_contenders_cannot_starve_the_worker_that_holds_the_write_lock(store: Path) -> None:
    async def run() -> None:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        await test_two_devices_publish_one_message_and_see_it_after_restart(store)

    asyncio.run(run())


async def test_account_chat_and_read_permission_scope_access(store: Path) -> None:
    agent, model = assistant()
    inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")
    assert await inbox.get("watch", can_read=lambda cursor: True) is None
    assert await inbox.publish(agent, result_id="watch", load=lambda cursor: None) is None
    assert not model.calls
    saved = await inbox.publish(agent, result_id="watch", load=result)
    assert saved is not None and saved.is_new
    assert await inbox.get("watch", can_read=lambda cursor: False) is None

    other_chat = SQLiteReplyInbox(store, account_id="alex", session_id="other-chat")
    assert await other_chat.publish(agent, result_id="watch", load=result) is None
    assert await other_chat.get("watch", can_read=lambda cursor: True) is None
    other_account = SQLiteReplyInbox(store, account_id="bob", session_id="chat")
    assert await other_account.get("watch", can_read=lambda cursor: True) is None
    other_agent, _ = assistant()
    independent = await other_account.publish(other_agent, result_id="watch", load=result)
    assert independent is not None and independent.is_new

    # Losing stock prevents a new alert. Existing messages have a separate read policy.
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("UPDATE stock SET approved=0")
    assert await inbox.publish(agent, result_id="watch", load=result) is None
    assert await inbox.get("watch", can_read=lambda cursor: True) == replace(saved, is_new=False)
    assert len(model.calls) == 2


@pytest.mark.parametrize("change", ["consent", "history", "policy"])
async def test_recheck_at_acceptance_and_reuse_saved_text_on_retry(
    store: Path, change: str
) -> None:
    agent, model = assistant()
    inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")

    def load(cursor: sqlite3.Cursor) -> ReplyInput | None:
        source = result(cursor)
        assert source is not None
        # The first read claims the work. The next one saves the reply.
        nonlocal reads
        reads += 1
        if reads <= 2:
            return source
        if change == "history":
            return replace(source, history=[])
        if change == "policy":
            return replace(source, revision="2")
        return None

    reads = 0
    assert await inbox.publish(agent, result_id="watch", load=load) is None
    assert await inbox.get("watch", can_read=lambda cursor: True) is None
    receipt = await inbox.publish(agent, result_id="watch", load=result)
    assert receipt is not None and receipt.is_new
    assert len(model.calls) == 2


async def test_acceptance_failure_rolls_back_without_losing_saved_text(store: Path) -> None:
    inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")
    # Create the inbox with an independent, accepted result.
    await inbox.publish(assistant()[0], result_id="first", load=result)
    with closing(sqlite3.connect(store)) as db, db:
        db.execute(
            """CREATE TRIGGER reject_acceptance BEFORE UPDATE OF accepted
               ON agent_reply_inbox BEGIN SELECT RAISE(ABORT, 'rejected'); END"""
        )
    agent, model = assistant()
    with pytest.raises(sqlite3.IntegrityError, match="rejected"):
        await inbox.publish(agent, result_id="watch", load=result)
    assert await inbox.get("watch", can_read=lambda cursor: True) is None
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("DROP TRIGGER reject_acceptance")
    retry = await inbox.publish(agent, result_id="watch", load=result)
    assert retry is not None and retry.is_new and len(model.calls) == 2


async def test_cancellation_during_acceptance_settles_before_retry(store: Path) -> None:
    inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")
    agent, model = assistant()
    entered, finish = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    reads = 0

    def load(cursor: sqlite3.Cursor) -> ReplyInput | None:
        nonlocal reads
        reads += 1
        if reads == 3:
            loop.call_soon_threadsafe(entered.set)
            assert finish.wait(5)
        return result(cursor)

    call = asyncio.create_task(inbox.publish(agent, result_id="watch", load=load))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        call.cancel()
        await asyncio.sleep(0)
        call.cancel()
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    retry = await inbox.publish(agent, result_id="watch", load=result)
    assert retry is not None and not retry.is_new and len(model.calls) == 2


async def test_loader_error_releases_the_write_lock_even_with_a_live_cursor(store: Path) -> None:
    agent, _ = assistant()
    inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")

    def broken(cursor: sqlite3.Cursor) -> None:
        rows = cursor.execute("SELECT item FROM stock UNION ALL SELECT item FROM stock")
        next(rows)
        raise ValueError("invalid input")

    with pytest.raises(ValueError) as error:
        await inbox.publish(agent, result_id="watch", load=broken)
    with closing(sqlite3.connect(store, timeout=0)) as db, db:
        db.execute("UPDATE stock SET approved=0")
    assert str(error.value) == "invalid input"


def test_shutdown_waits_for_the_loader_to_finish_using_its_connection(store: Path) -> None:
    user = ContextVar("user")
    seen = []

    async def run() -> None:
        user.set("alex")
        loop = asyncio.get_running_loop()
        entered, finish = asyncio.Event(), threading.Event()

        def load(cursor: sqlite3.Cursor) -> ReplyInput | None:
            if not finish.is_set():
                loop.call_soon_threadsafe(entered.set)
                assert finish.wait(5)
                seen.append(user.get())
            return result(cursor)

        inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")
        task = asyncio.create_task(inbox.publish(assistant()[0], result_id="watch", load=load))
        await asyncio.wait_for(entered.wait(), 5)
        assert not task.done()
        loop.call_later(0.1, finish.set)
        # Returning makes asyncio.run cancel every remaining task on this loop.

    asyncio.run(run())
    assert seen == ["alex"]

    async def retry() -> None:
        inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")
        message = await asyncio.wait_for(
            inbox.publish(assistant()[0], result_id="watch", load=result), 5
        )
        assert message is not None and message.is_new

    asyncio.run(retry())


async def test_an_existing_reader_does_not_block_a_denied_publish(store: Path) -> None:
    agent, model = assistant()
    inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")
    with closing(sqlite3.connect(store)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT item FROM stock").fetchone()
        assert await inbox.publish(agent, result_id="watch", load=lambda cursor: None) is None
    assert not model.calls


async def test_empty_iterator_in_loader_propagates_and_releases_lock(store: Path) -> None:
    inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")
    agent, _ = assistant()

    def load(cursor: sqlite3.Cursor) -> None:
        next(cursor.execute("SELECT item FROM stock WHERE approved=0"))

    with pytest.raises(RuntimeError, match="StopIteration"):
        await inbox.publish(agent, result_id="watch", load=load)
    assert await inbox.publish(agent, result_id="watch", load=result)


async def test_an_app_write_can_revoke_consent_while_a_device_reconnects(store: Path) -> None:
    loop = asyncio.get_running_loop()
    reading, proceed = asyncio.Event(), threading.Event()

    def load(cursor: sqlite3.Cursor) -> ReplyInput | None:
        source = result(cursor)
        if source is not None:
            loop.call_soon_threadsafe(reading.set)
            assert proceed.wait(5)
        return source

    inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")
    job = asyncio.create_task(inbox.publish(assistant()[0], result_id="watch", load=load))
    try:
        await asyncio.wait_for(reading.wait(), 5)
    finally:
        proceed.set()
    # The worker must be able to commit its claim without this event loop.
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("UPDATE stock SET approved=0")
    assert await job is None
    assert await inbox.get("watch", can_read=lambda cursor: True) is None

    # Restoring eligibility must not leave the chat waiting for an idle claim to expire.
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("UPDATE stock SET approved=1")
    retry = await asyncio.wait_for(inbox.publish(assistant()[0], result_id="watch", load=result), 5)
    assert retry is not None and retry.is_new


async def test_failure_after_claim_allows_immediate_retry(store: Path) -> None:
    inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")
    entered = False

    def load(cursor: sqlite3.Cursor) -> ReplyInput | None:
        nonlocal entered
        if entered:
            raise OSError("loader unavailable")
        entered = True
        return result(cursor)

    with pytest.raises(OSError, match="loader unavailable"):
        await inbox.publish(assistant()[0], result_id="watch", load=load)
    assert await inbox.get("watch", can_read=lambda cursor: True) is None
    retry = await asyncio.wait_for(inbox.publish(assistant()[0], result_id="watch", load=result), 5)
    assert retry is not None and retry.is_new


async def test_stale_worker_returns_without_waiting_for_other_readers(store: Path) -> None:
    entered, finish = asyncio.Event(), asyncio.Event()

    async def delayed_reply(call: ModelCall):
        entered.set()
        await finish.wait()
        return [assistant_message("Old reply")]

    slow = ScriptedModel(
        [
            [function_call("read_background_result", {}, call_id="read")],
            ModelStep.respond(delayed_reply),
        ]
    )
    inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")
    job = asyncio.create_task(
        inbox.publish(
            Agent(name="Assistant", model=slow), result_id="watch", load=result, lease_seconds=0.1
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        replacement = await inbox.publish(assistant()[0], result_id="watch", load=result)
        assert replacement is not None and replacement.is_new
        with closing(sqlite3.connect(store)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT item FROM stock").fetchone()
            finish.set()
            assert await job is None
        assert await inbox.get("watch", can_read=lambda cursor: True) == replace(
            replacement, is_new=False
        )
    finally:
        finish.set()
        await asyncio.gather(job, return_exceptions=True)


def test_shutdown_just_after_cancellation_releases_the_committed_claim(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = SQLiteReplyInbox(store, account_id="alex", session_id="chat")

    async def cancel() -> None:
        started = asyncio.Event()

        async def prepare(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(background, "prepare_reply", prepare)
            task = asyncio.create_task(
                inbox.publish(assistant()[0], result_id="watch", load=result)
            )
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            # Shutdown immediately. A separate cleanup task can be cancelled before it starts.

    asyncio.run(cancel())
    retry = asyncio.run(
        asyncio.wait_for(inbox.publish(assistant()[0], result_id="watch", load=result), 5)
    )
    assert retry is not None and retry.is_new
