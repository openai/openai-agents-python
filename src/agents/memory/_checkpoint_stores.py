"""Local stores for the opaque checkpoints owned by ResumableSession."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from .resumable_session import ResumableSessionError
from .session import await_session_mutation

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from types import CoroutineType
    from typing import Any, ParamSpec, TypeVar

    _P = ParamSpec("_P")
    _T = TypeVar("_T")

    # The async wrapper returns a native coroutine, as required by ResumableSessionStore.
    def _data_redacted_error_boundary(
        method: Callable[_P, Awaitable[_T]],
    ) -> Callable[_P, CoroutineType[Any, Any, _T]]: ...
else:
    from ..exceptions import _data_redacted_error_boundary


@dataclass
class _Turn:
    """Only a changed string publishes a new checkpoint when the context exits normally."""

    value: str | None


def _check_id(session_id: str) -> None:
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("Expected a non-empty session ID")


@contextmanager
def _store_errors() -> Iterator[None]:
    try:
        yield
        return
    except ResumableSessionError:
        raise
    except Exception:
        pass
    raise ResumableSessionError("unavailable")


class InMemorySessionStore:
    """Share a tenant's checkpoints within this process for the lifetime of this object."""

    def __init__(self) -> None:
        self._records: dict[str, str] = {}
        self._turns: dict[str, str] = {}
        self._active: set[str] = set()
        self._lock = Lock()

    async def load(self, session_id: str) -> str | None:
        with self._lock:
            return self._records.get(session_id)

    async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
        with self._lock:
            if self._records.get(session_id) != expected:
                return False
            self._records[session_id] = value
            return True

    @asynccontextmanager
    async def lock(self, session_id: str) -> AsyncIterator[_Turn]:
        _check_id(session_id)
        with self._lock:
            if session_id in self._active:
                raise ResumableSessionError("active")
            self._active.add(session_id)
            previous = self._turns.get(session_id)
        try:
            turn = _Turn(previous)
            yield turn
            if turn.value is not None and turn.value != previous:
                with self._lock:
                    self._turns[session_id] = turn.value
        finally:
            with self._lock:
                self._active.remove(session_id)


class SQLiteSessionStore:
    """Share a private, tenant-scoped file across workers on a local filesystem.

    Workers using lock() must share the database path and its adjacent lock directory.
    Keep both in place while live turns are running.
    """

    def __init__(self, path: str | os.PathLike[str], *, timeout: float = 5.0) -> None:
        if os.fspath(path) in ("", ":memory:"):
            raise ValueError("Use a persistent SQLite file or an in-memory checkpoint store.")
        self._path = Path(path).absolute()
        self._timeout = timeout

    @contextmanager
    def _connection(self, *, live: bool = False) -> Iterator[tuple[sqlite3.Connection, str]]:
        table = "agents_live_turns" if live else "agents_resumable_sessions"
        try:
            self._path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        with closing(sqlite3.connect(self._path, timeout=self._timeout)) as db, db:
            db.execute(
                f"CREATE TABLE IF NOT EXISTS {table} ("
                "session_id TEXT PRIMARY KEY, checkpoint TEXT NOT NULL)"
            )
            yield db, table

    def _read(self, session_id: str, *, live: bool = False) -> str | None:
        with self._connection(live=live) as (db, table):
            row = db.execute(
                f"SELECT checkpoint FROM {table} WHERE session_id = ?", (session_id,)
            ).fetchone()
            return None if row is None else row[0]

    def _write(
        self, session_id: str, value: str, expected: str | None, *, live: bool = False
    ) -> bool:
        with self._connection(live=live) as (db, table):
            if expected is None:
                result = db.execute(
                    f"INSERT INTO {table} (session_id, checkpoint) "
                    "VALUES (?, ?) ON CONFLICT (session_id) DO NOTHING",
                    (session_id, value),
                )
            else:
                result = db.execute(
                    f"UPDATE {table} SET checkpoint = ? WHERE session_id = ? AND checkpoint = ?",
                    (value, session_id, expected),
                )
            return result.rowcount == 1

    @_data_redacted_error_boundary
    async def load(self, session_id: str) -> str | None:
        with _store_errors():
            return await asyncio.to_thread(self._read, session_id)

    @_data_redacted_error_boundary
    async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
        with _store_errors():
            return await await_session_mutation(
                asyncio.to_thread(self._write, session_id, value, expected)
            )

    def _acquire(self, stack: ExitStack, session_id: str) -> str | None:
        path = self._path.resolve()
        locks = path.with_name(path.name + ".locks")
        locks.mkdir(mode=0o700, exist_ok=True)
        key = hashlib.sha256(session_id.encode()).hexdigest()
        # Only this key's empty lock file stays in a transaction during the turn.
        lease = stack.enter_context(
            closing(sqlite3.connect(locks / key, timeout=0, check_same_thread=False))
        )
        try:
            lease.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if (
                getattr(exc, "sqlite_errorcode", None) != getattr(sqlite3, "SQLITE_BUSY", 5)
                and str(exc) != "database is locked"
            ):
                raise
        else:
            return self._read(session_id, live=True)
        raise ResumableSessionError("active")

    @asynccontextmanager
    async def lock(self, session_id: str) -> AsyncIterator[_Turn]:
        _check_id(session_id)
        stack = ExitStack()
        try:
            with _store_errors():
                previous = await await_session_mutation(
                    asyncio.to_thread(self._acquire, stack, session_id)
                )
            turn = _Turn(previous)
            yield turn
            if turn.value is not None and turn.value != previous:
                with _store_errors():
                    saved = await await_session_mutation(
                        asyncio.to_thread(self._write, session_id, turn.value, previous, live=True)
                    )
                    if not saved:
                        raise ResumableSessionError("conflict")
        finally:
            await await_session_mutation(asyncio.to_thread(stack.close))
