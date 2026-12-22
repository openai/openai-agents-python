"""Exercise the example's service contract across independent SQLite connections."""

import asyncio
import sqlite3
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path

import pytest
from a2a.helpers.proto_helpers import get_artifact_text
from a2a.types import TaskState

from examples.a2a.recovery import Order, Warehouse

ORDER = Order(context_id="cart", message_id="request", revision=1, quantity=2)


async def test_lookup_after_lost_first_reply_and_concurrent_replays(tmp_path: Path) -> None:
    path = tmp_path / "warehouse.db"
    with ExitStack() as stack:
        workers = [Warehouse(stack.enter_context(closing(sqlite3.connect(path)))) for _ in range(8)]
        # None of these task IDs is available to the client after a lost reply.
        replies = await asyncio.gather(*(worker.send("alice", ORDER) for worker in workers))
        assert len({task.id for task in replies}) == 1

    with closing(sqlite3.connect(path)) as db:
        service = Warehouse(db)
        task = service.lookup("alice", ORDER.context_id, ORDER.message_id)
        assert task is not None and task.status.state == TaskState.TASK_STATE_COMPLETED
        assert get_artifact_text(task.artifacts[0]) == "Reserved 2 blue mugs."
        assert task.id == replies[0].id
        assert await service.send("alice", ORDER) == task
        for changed in (replace(ORDER, quantity=3), replace(ORDER, revision=2)):
            with pytest.raises(ValueError, match="different input"):
                await service.send("alice", changed)
        assert db.execute("SELECT count(*) FROM reservations").fetchone() == (1,)
        assert service.lookup("bob", ORDER.context_id, ORDER.message_id) is None
        assert (await service.send("bob", ORDER)).id != task.id


@pytest.mark.parametrize("stage", ["claimed", "dispatched", "committed"])
async def test_restart_before_reply_is_saved(tmp_path: Path, stage: str) -> None:
    path = tmp_path / "warehouse.db"
    with closing(sqlite3.connect(path)) as db:
        previous = Warehouse(db)
        task, claimed = previous.claim("alice", ORDER)
        assert claimed
        if stage == "dispatched":
            previous.dispatch(task.id)
        elif stage == "committed":
            previous.reserve(task.id, ORDER.quantity)
        stopped = previous.worker

    with closing(sqlite3.connect(path)) as db:
        service = Warehouse(db)
        # A stale status alone does not allow takeover from a different worker.
        assert service.recover("some-other-worker") == []
        assert await service.send("alice", ORDER) == task

        review = service.recover(stopped)
        if stage == "dispatched":
            assert review == [task.id]
            assert await service.send("alice", ORDER) == task
            assert db.execute("SELECT count(*) FROM reservations").fetchone() == (0,)
            return

        assert review == []
        if stage == "committed":
            # The receipt alone must restore the result, before any retry.
            recovered = service.lookup("alice", ORDER.context_id, ORDER.message_id)
            assert recovered is not None
            assert recovered.status.state == TaskState.TASK_STATE_COMPLETED
        result = await service.send("alice", ORDER)
        assert result.id == task.id
        assert result.status.state == TaskState.TASK_STATE_COMPLETED
        assert get_artifact_text(result.artifacts[0]) == "Reserved 2 blue mugs."
        assert db.execute("SELECT count(*) FROM reservations").fetchone() == (1,)


def test_superseded_worker_cannot_dispatch(tmp_path: Path) -> None:
    path = tmp_path / "warehouse.db"
    with closing(sqlite3.connect(path)) as first, closing(sqlite3.connect(path)) as second:
        old, new = Warehouse(first), Warehouse(second)
        task, claimed = old.claim("alice", ORDER)
        assert claimed
        assert new.recover(old.worker) == []
        assert new.claim("alice", ORDER) == (task, True)
        # Even a delayed dispatch from the old worker must check its ownership again.
        with pytest.raises(RuntimeError, match="Lost ownership"):
            old.reserve(task.id, ORDER.quantity)
        new.reserve(task.id, ORDER.quantity)
        assert second.execute("SELECT count(*) FROM reservations").fetchone() == (1,)


async def test_tool_timeout_after_warehouse_commit(tmp_path: Path) -> None:
    class LostReceipt(Warehouse):
        def reserve(self, task_id: str, quantity: int) -> str:
            super().reserve(task_id, quantity)
            raise TimeoutError("The warehouse reply was lost")

    path = tmp_path / "warehouse.db"
    with closing(sqlite3.connect(path)) as db:
        previous = LostReceipt(db)
        with pytest.raises(RuntimeError, match="Check the reservation"):
            await previous.send("alice", ORDER)
        stopped = previous.worker

    with closing(sqlite3.connect(path)) as db:
        service = Warehouse(db)
        assert service.recover(stopped) == []
        task = service.lookup("alice", ORDER.context_id, ORDER.message_id)
        assert task is not None and task.status.state == TaskState.TASK_STATE_COMPLETED
        assert get_artifact_text(task.artifacts[0]) == "Reserved 2 blue mugs."
        assert db.execute("SELECT count(*) FROM reservations").fetchone() == (1,)
