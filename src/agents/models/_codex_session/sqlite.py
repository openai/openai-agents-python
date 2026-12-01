"""File-backed storage for sessions shared by workers on one machine."""

import asyncio
import hashlib
import os
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import ExitStack, asynccontextmanager, closing
from pathlib import Path
from typing import TypeVar

from .result import ConversationState
from .store import StoredConversation, _busy, _validate_id

_T = TypeVar("_T")


async def _io(operation: Callable[[], _T]) -> _T:
    # A cancelled await can leave a database write running in the pool.
    # Finish the operation before the caller releases the session lock.
    future = asyncio.get_running_loop().run_in_executor(None, operation)
    cancelled = False
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            cancelled = True
    result = future.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class SQLiteSessionStorage:
    """Persist snapshots in a local database. Workers share the same file path."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        if os.fspath(path) == ":memory:":
            raise ValueError("Use InMemorySessionStorage for sessions in memory")
        self._path = Path(path).resolve()
        self._locks = self._path.with_name(self._path.name + ".locks")

    def _load(self, stack: ExitStack, key: str) -> StoredConversation:
        # An exclusive lock on an empty SQLite file lasts for the whole turn.
        # This leaves the snapshot database free for other conversations and
        # lets the OS release ownership if the process dies.
        self._locks.mkdir(mode=0o700, exist_ok=True)
        name = hashlib.sha256(key.encode()).hexdigest()
        lock = sqlite3.connect(self._locks / name, timeout=0, check_same_thread=False)
        stack.callback(lock.close)
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if str(error) == "database is locked":
                raise _busy(key) from error
            raise

        try:
            self._path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        with closing(sqlite3.connect(self._path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS agents_codex_conversations "
                "(conversation_id TEXT PRIMARY KEY, snapshot TEXT NOT NULL)"
            )
            row = db.execute(
                "SELECT snapshot FROM agents_codex_conversations WHERE conversation_id = ?",
                (key,),
            ).fetchone()
        return StoredConversation(ConversationState.from_json(row[0]) if row else None)

    def _save(self, key: str, state: ConversationState) -> None:
        snapshot = state.to_json()
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute(
                "INSERT INTO agents_codex_conversations (conversation_id, snapshot) VALUES (?, ?) "
                "ON CONFLICT (conversation_id) DO UPDATE SET snapshot = excluded.snapshot",
                (key, snapshot),
            )

    @asynccontextmanager
    async def lock(self, conversation_id: str) -> AsyncIterator[StoredConversation]:
        _validate_id(conversation_id)
        with ExitStack() as stack:
            record = await _io(lambda: self._load(stack, conversation_id))
            yield record
            state = record.state
            if state is not None:
                await _io(lambda: self._save(conversation_id, state))
