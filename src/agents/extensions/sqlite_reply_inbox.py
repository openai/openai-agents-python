"""An optional SQLite inbox for checked background replies on one host."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from contextvars import copy_context
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from agents import Agent, RunConfig, TResponseInputItem
from agents.memory.session import await_session_mutation

from . import background

__all__ = ["InboxMessage", "ReplyInput", "SQLiteReplyInbox"]

TContext = TypeVar("TContext")
_T = TypeVar("_T")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_reply_inbox (
    account_id TEXT NOT NULL, session_id TEXT NOT NULL, result_id TEXT NOT NULL,
    revision TEXT NOT NULL, claim TEXT, claim_until REAL NOT NULL, reply TEXT, input_hash TEXT,
    accepted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (account_id, result_id)
)
"""


@dataclass(kw_only=True, frozen=True, repr=False)
class ReplyInput:
    """Current approved facts and history. Change revision if the approval policy changes."""

    agent_name: str
    output: str
    history: list[TResponseInputItem]
    revision: str = "1"


@dataclass(kw_only=True, frozen=True)
class InboxMessage:
    """One local message. Only the call that first accepts it gets is_new=True."""

    id: str = field(repr=False)
    text: str = field(repr=False)
    is_new: bool


def _check_id(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Supply nonempty account, session, result and revision identifiers.")


def _values(state: background.ReplyState) -> tuple[str | None, float, str | None, str | None]:
    return state.claim, state.claim_until, state.reply, state.input_hash


def _read(db: sqlite3.Connection, query: Callable[[sqlite3.Cursor], _T]) -> _T:
    # A traceback can keep a partially read cursor alive even after connection.close().
    with closing(db.cursor()) as cursor:
        try:
            value = query(cursor)
        except StopIteration as exc:
            # asyncio cannot propagate StopIteration through an executor future.
            raise RuntimeError("The inbox callback raised StopIteration.") from exc
    if not db.in_transaction:
        raise RuntimeError("The callback ended the inbox transaction.")
    return value


async def _run(operation: Callable[[], _T]) -> _T:
    # A Task wrapping to_thread can be cancelled separately at event loop shutdown.
    # Wait for the worker to finish its transaction before releasing a claim.
    work = asyncio.get_running_loop().run_in_executor(None, copy_context().run, operation)
    return await await_session_mutation(work)


class SQLiteReplyInbox:
    """Give one authenticated account and chat access to a local reply store.

    Use a shared database file on one host. The SDK opens and closes its own
    connections. Callbacks run in short transactions on a worker thread.
    Use only the supplied cursor for reads. Do not retain it or end the transaction.
    """

    def __init__(self, db_path: str | Path, *, account_id: str, session_id: str) -> None:
        if str(db_path) in ("", ":memory:"):
            raise ValueError("The reply inbox requires a shared database file.")
        _check_id(account_id)
        _check_id(session_id)
        self._path = Path(db_path).expanduser().resolve()
        self._account = account_id
        self._session = session_id

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # Only the writer commits. A commit can wait for readers even without changes.
        with closing(sqlite3.connect(self._path)) as db:
            db.row_factory = sqlite3.Row
            try:
                yield db
            finally:
                db.rollback()

    @background._preserve_redaction
    async def publish(
        self,
        supervisor: Agent[TContext],
        *,
        result_id: str,
        load: Callable[[sqlite3.Cursor], ReplyInput | None],
        lease_seconds: float = 120,
        context: TContext | None = None,
        run_config: RunConfig | dict[str, Any] | None = None,
    ) -> InboxMessage | None:
        """Prepare or reuse a reply and accept it once for this account and result ID.

        In load, check current access, consent, facts and whether the chat is
        idle. Return fresh inputs or None. The SDK rechecks them before saving
        and again before acceptance. Use the same ID across devices and retries.
        The inbox binds each ID to one session and revision. Change the
        revision if the supervisor, context or approval policy changes.
        A saved reply skips the model and guardrails.

        Return None if the reply is unavailable, including after a change in
        inputs or revision. Use get to read previously accepted messages.
        This inbox never sends a push notification or appends to a session.
        """
        _check_id(result_id)
        key = self._account, result_id

        def current(db: sqlite3.Connection) -> tuple[background.ReplyState, str] | None:
            db.execute("BEGIN IMMEDIATE")
            source = _read(db, load)
            if source is None:
                return None
            _check_id(source.revision)
            db.execute(_SCHEMA)
            row = db.execute(
                "SELECT * FROM agent_reply_inbox WHERE account_id=? AND result_id=?", key
            ).fetchone()
            if row and (row["session_id"] != self._session or row["revision"] != source.revision):
                return None
            state = background.ReplyState(
                agent_name=source.agent_name,
                output=source.output,
                history=source.history,
                now=time.time(),
                claim=row["claim"] if row else None,
                claim_until=row["claim_until"] if row else 0,
                reply=row["reply"] if row else None,
                input_hash=row["input_hash"] if row else None,
            )
            return state, source.revision

        async def update(action: Callable[[background.ReplyState], _T]) -> _T | None:
            # One worker holds the connection for the entire transaction. Never
            # suspend while SQLite holds a lock needed by another connection.
            def apply() -> _T | None:
                with self._connect() as db:
                    snapshot = current(db)
                    if snapshot is None:
                        return None
                    state, revision = snapshot
                    before = _values(state)
                    result = action(state)
                    values = _values(state)
                    if values == before:
                        return result
                    db.execute(
                        """INSERT INTO agent_reply_inbox
                           (account_id, result_id, session_id, revision,
                            claim, claim_until, reply, input_hash)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(account_id, result_id) DO UPDATE SET
                             claim=excluded.claim, claim_until=excluded.claim_until,
                             reply=excluded.reply, input_hash=excluded.input_hash""",
                        (*key, self._session, revision, *values),
                    )
                    db.commit()
                    return result

            return await _run(apply)

        async def release_claim(token: str) -> None:
            # Release only this worker's claim, even when the loader fails or
            # the chat becomes busy. This operation never reads the reply.
            def release() -> None:
                with self._connect() as db:
                    cleared = db.execute(
                        """UPDATE agent_reply_inbox SET claim=NULL, claim_until=0
                           WHERE account_id=? AND result_id=? AND claim=?""",
                        (*key, token),
                    )
                    if cleared.rowcount:
                        db.commit()

            await _run(release)

        text = await background._coordinate_reply(
            supervisor,
            update=update,
            release_claim=release_claim,
            lease_seconds=lease_seconds,
            context=context,
            run_config=run_config,
        )
        if text is None:
            return None

        def accept() -> InboxMessage | None:
            with self._connect() as db:
                snapshot = current(db)
                if snapshot is None:
                    return None
                state, _ = snapshot
                if state.reply != text or state.input_hash != state._input_hash():
                    return None
                update = db.execute(
                    """UPDATE agent_reply_inbox SET accepted=1
                       WHERE account_id=? AND result_id=? AND accepted=0""",
                    key,
                )
                if update.rowcount:
                    db.commit()
                return InboxMessage(id=result_id, text=text, is_new=bool(update.rowcount))

        return await _run(accept)

    async def get(
        self, result_id: str, *, can_read: Callable[[sqlite3.Cursor], bool]
    ) -> InboxMessage | None:
        """Read an accepted message without inference. Check access to history in can_read."""
        _check_id(result_id)

        def read() -> InboxMessage | None:
            with self._connect() as db:
                db.execute("BEGIN")
                if _read(db, can_read) is not True:
                    return None
                if (
                    db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='agent_reply_inbox'"
                    ).fetchone()
                    is None
                ):
                    return None
                row = db.execute(
                    """SELECT reply FROM agent_reply_inbox
                       WHERE account_id=? AND session_id=? AND result_id=? AND accepted=1""",
                    (self._account, self._session, result_id),
                ).fetchone()
                if row is None:
                    return None
                return InboxMessage(id=result_id, text=row["reply"], is_new=False)

        return await _run(read)
