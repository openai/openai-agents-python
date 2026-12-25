"""File-backed live input shared by workers on one host."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from pathlib import Path

from ..memory.session import await_session_mutation
from .remote import RemoteRunInputQueue


class SQLiteRunInputQueue(RemoteRunInputQueue):
    """Share live input through a local SQLite file across processes on one machine.

    Supply the same application-generated run ID and database path to each
    producer and the runner. Use a new ID for each independent run and reuse
    it when resuming that run. Keep the file on a local filesystem. Restrict
    file access as you would for the conversation itself.

    The first operation creates the table if needed. Each operation opens and
    closes its own connection in a worker thread. Cancellation waits for a
    started operation to finish. The runner polls for steering every 0.1 seconds
    by default. Override ``poll_interval`` in seconds.
    """

    def __init__(self, run_id: str, *, db_path: str | Path, poll_interval: float = 0.1) -> None:
        super().__init__(poll_interval=poll_interval)
        if not run_id:
            raise ValueError("run_id must not be empty.")
        if str(db_path) in ("", ":memory:"):
            raise ValueError("SQLiteRunInputQueue requires a database file.")
        self._path = Path(db_path).absolute()
        self._run_id = run_id
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path)
        if not self._initialized:
            try:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS run_input_queue ("
                    "run_id TEXT NOT NULL, field TEXT NOT NULL, value BLOB NOT NULL, "
                    "PRIMARY KEY (run_id, field))"
                )
                self._initialized = True
            except BaseException:
                db.close()
                raise
        return db

    def _read_fields(self, names: Sequence[str]) -> dict[str, bytes]:
        marks = ",".join("?" for _ in names)
        with closing(self._connect()) as db:
            return dict(
                db.execute(
                    "SELECT field, value FROM run_input_queue WHERE run_id = ? "
                    f"AND field IN ({marks})",
                    (self._run_id, *names),
                )
            )

    async def read_fields(self, names: Sequence[str]) -> dict[str, bytes]:
        """Read a consistent snapshot of the requested fields in one SELECT."""
        return await await_session_mutation(asyncio.to_thread(self._read_fields, names))

    def _write(self, expected_head: bytes | None, changes: Mapping[str, bytes | None]) -> bool:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT value FROM run_input_queue WHERE run_id = ? AND field = 'head'",
                (self._run_id,),
            ).fetchone()
            if (row[0] if row else None) != expected_head:
                return False
            db.executemany(
                "INSERT INTO run_input_queue (run_id, field, value) VALUES (?, ?, ?) "
                "ON CONFLICT(run_id, field) DO UPDATE SET value = excluded.value",
                ((self._run_id, k, v) for k, v in changes.items() if v is not None),
            )
            db.executemany(
                "DELETE FROM run_input_queue WHERE run_id = ? AND field = ?",
                ((self._run_id, k) for k, v in changes.items() if v is None),
            )
            return True

    async def commit(
        self, expected_head: bytes | None, changes: Mapping[str, bytes | None], *, notify: bool
    ) -> bool:
        """Check the header and write changed fields under one SQLite write lock."""
        return await await_session_mutation(asyncio.to_thread(self._write, expected_head, changes))
