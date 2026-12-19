import asyncio
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from agents.extensions.alerts import Alert, AlertInbox, SQLiteAlertInbox
from examples.agent_patterns.restock_alert import inbox


@pytest.fixture
def store(tmp_path: Path) -> Path:
    path = tmp_path / "alerts.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE watches (account TEXT, id TEXT, enabled INTEGER)")
        db.executemany("INSERT INTO watches VALUES (?, 'watch', 1)", [("a",), ("b",)])
    return path


async def test_two_devices_recover_one_alert_after_duplicate_publication(store: Path) -> None:
    def worker() -> AlertInbox:
        return inbox(store, "a", "publish")

    def device() -> AlertInbox:
        return inbox(store, "a", "receive")

    await asyncio.gather(
        worker().publish("watch", "Available this morning."),
        worker().publish("watch", "Available this morning."),
    )
    phone, tablet = await asyncio.gather(device().receive("watch"), device().receive("watch"))
    assert phone and tablet and phone.is_new != tablet.is_new
    assert phone.text == tablet.text == "Available this morning."
    assert phone.id == tablet.id == "watch"

    # A worker or device can retry after losing an acknowledgment.
    await worker().publish("watch", phone.text)
    with pytest.raises(ValueError, match="different text"):
        await worker().publish("watch", "A different observation.")
    assert await device().receive("watch") == Alert(id="watch", text=phone.text, is_new=False)


async def test_account_and_role_are_checked_before_returning_or_marking_a_message(
    store: Path,
) -> None:
    sender = inbox(store, "a", "publish")
    receiver = inbox(store, "a", "receive")
    other = inbox(store, "b", "receive")
    with pytest.raises(PermissionError):
        await receiver.publish("watch", "Fake restock.")
    assert await receiver.receive("watch") is None
    await sender.publish("watch", "Blue phone.")
    with pytest.raises(PermissionError):
        await sender.receive("watch")
    assert await other.receive("watch") is None
    await inbox(store, "b", "publish").publish("watch", "Green phone.")
    assert await receiver.receive("watch") == Alert(id="watch", text="Blue phone.", is_new=True)
    assert await other.receive("watch") == Alert(id="watch", text="Green phone.", is_new=True)


async def test_opt_out_blocks_replay_and_new_opt_in_has_its_own_alert(store: Path) -> None:
    worker = inbox(store, "a", "publish")
    device = inbox(store, "a", "receive")
    await worker.publish("watch", "First restock.")
    assert await device.receive("watch")
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("UPDATE watches SET enabled=0 WHERE account='a'")
        db.execute("INSERT INTO watches VALUES ('a','new-watch',1)")
    with pytest.raises(PermissionError):
        await worker.publish("watch", "First restock.")
    with pytest.raises(PermissionError):
        await device.receive("watch")
    assert await device.receive("new-watch") is None
    await worker.publish("new-watch", "Second restock.")
    assert await device.receive("new-watch") == Alert(
        id="new-watch", text="Second restock.", is_new=True
    )


async def test_cancelled_receive_finishes_its_transaction_and_leaves_the_card_readable(
    store: Path,
) -> None:
    await inbox(store, "a", "publish").publish("watch", "A restock.")
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def authorize(cursor: sqlite3.Cursor, owner: str, watch: str, operation: str) -> bool:
        # Hold the transaction open until the caller disconnects.
        loop.call_soon_threadsafe(entered.set)
        return release.wait(5)

    reader = SQLiteAlertInbox(store, account_id="a", authorize=authorize)
    request = asyncio.create_task(reader.receive("watch"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        request.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, 5)
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
    assert await inbox(store, "a", "receive").receive("watch") == Alert(
        id="watch", text="A restock.", is_new=False
    )


async def test_failed_authorization_releases_the_transaction_without_claiming(store: Path) -> None:
    await inbox(store, "a", "publish").publish("watch", "A restock.")

    def authorize(cursor: sqlite3.Cursor, owner: str, watch: str, operation: str) -> bool:
        return bool(next(cursor.execute("SELECT id FROM watches WHERE enabled=0")))

    reader = SQLiteAlertInbox(store, account_id="a", authorize=authorize)
    with pytest.raises(RuntimeError, match="StopIteration"):
        await asyncio.wait_for(reader.receive("watch"), 5)
    receipt = await inbox(store, "a", "receive").receive("watch")
    assert receipt and receipt.is_new


async def test_inbox_requires_a_durable_file_and_identifiable_alert(store: Path) -> None:
    with pytest.raises(ValueError, match="shared SQLite"):
        SQLiteAlertInbox(":memory:", account_id="a", authorize=lambda *_: True)
    with pytest.raises(ValueError, match="nonempty"):
        inbox(store, "", "publish")
    worker = inbox(store, "a", "publish")
    with pytest.raises(ValueError, match="nonempty"):
        await worker.publish("", "A restock.")
    with pytest.raises(ValueError, match="nonempty"):
        await worker.publish("watch", " ")
    assert await inbox(store, "a", "receive").receive("watch") is None
