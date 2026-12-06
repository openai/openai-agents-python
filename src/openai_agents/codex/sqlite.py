"""File-backed storage for sessions shared by workers on one machine."""

import asyncio
import hashlib
import os
import sqlite3
import stat
import sys
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager, closing
from pathlib import Path

from openai_agents.codex._threads import run_sync
from openai_agents.codex.result import ConversationState
from openai_agents.codex.store import StoredConversation, _busy, _validate_id

# An empty lock has no database pages. An all-zero SQLite header marks it as retired.
_RETIRED = bytes(100)


class SQLiteSessionStorage:
    """Persist snapshots in a local database. Workers share the same file path.

    With persist_progress=True, sessions also save accepted input and completed
    SDK items before finishing a turn. After worker loss, Session.resume() exposes
    this progress as an interrupted, read-only snapshot. It cannot be executed;
    progress items are not a portable native history or permission to retry.
    Progress uses an incompatible version-4 envelope with the original portable
    snapshot in sdk_native_state. Older readers must not execute its predecessor.
    Wrap this store in FilteredConversationStore to redact every checkpoint.
    Use storage= or agent.session(storage=...); the deprecated store= path
    rejects progress mode before opening a session.
    The default retains final-turn commit and rollback behavior.
    """

    def __init__(self, path: str | os.PathLike[str], *, persist_progress: bool = False) -> None:
        if os.fspath(path) == ":memory:":
            raise ValueError("Use InMemorySessionStorage for sessions in memory")
        self._path = Path(path).resolve()
        self._locks = self._path.with_name(self._path.name + ".locks")
        self._persist_progress = persist_progress

    @staticmethod
    def _release(gate: sqlite3.Connection, lock: sqlite3.Connection, path: Path) -> None:
        # Closing any descriptor for this file drops the process's POSIX locks.
        with ExitStack() as descriptors, closing(lock):
            gate.execute("BEGIN EXCLUSIVE")
            if sys.platform != "win32":
                # An older worker can open the file before unlink and try to lock
                # it after the name is reused. Make SQLite reject the stale handle
                # while we still own the empty lock file and the gate.
                fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                descriptors.callback(os.close, fd)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size:
                    return
                os.ftruncate(fd, len(_RETIRED))
                path.unlink()
                return

        # Windows prevents removal while any SQLite handle is open.
        try:
            path.unlink()
        except PermissionError as error:
            if error.winerror != 32:  # ERROR_SHARING_VIOLATION
                raise

    def _load(self, stack: ExitStack, key: str) -> StoredConversation:
        self._locks.mkdir(mode=0o700, exist_ok=True)
        path = self._locks / hashlib.sha256(key.encode()).hexdigest()
        # Serialize file creation and removal. Only the per-ID lock spans the turn.
        gate = stack.enter_context(
            closing(sqlite3.connect(self._locks / "gate", check_same_thread=False))
        )
        with gate:
            gate.execute("BEGIN EXCLUSIVE")
            # Recover a lock if its owner exited between retirement and unlink.
            if sys.platform != "win32" and path.exists():
                info = path.lstat()
                if (
                    stat.S_ISREG(info.st_mode)
                    and info.st_nlink == 1
                    and info.st_size == len(_RETIRED)
                    and path.read_bytes() == _RETIRED
                ):
                    path.unlink()
            lock = sqlite3.connect(path, timeout=0, check_same_thread=False)
            try:
                lock.execute("BEGIN EXCLUSIVE")
            except sqlite3.Error as error:
                lock.close()
                if str(error) == "database is locked":
                    raise _busy(key) from error
                raise
            stack.callback(self._release, gate, lock, path)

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
        stack = ExitStack()
        owner = asyncio.current_task()
        active = True
        record = None
        try:
            record = await run_sync(lambda: self._load(stack, conversation_id))
            if self._persist_progress:

                async def checkpoint() -> None:
                    if not active:
                        raise RuntimeError("Conversation lease has ended")
                    if asyncio.current_task() is not owner:
                        raise RuntimeError(
                            "Checkpoint requires the task owning the conversation lease"
                        )
                    state = record.state
                    if state is not None:
                        await run_sync(lambda: self._save(conversation_id, state))

                record._checkpoint = checkpoint
            yield record
            state = record.state
            if state is not None:
                if self._persist_progress:
                    await record.checkpoint()
                else:
                    await run_sync(lambda: self._save(conversation_id, state))
        finally:
            active = False
            if record is not None:
                record._checkpoint = None
            await run_sync(stack.close)
