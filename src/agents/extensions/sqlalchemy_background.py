"""Optional SQLAlchemy storage for background conversations and their public events."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import TypeVar

from sqlalchemy import (
    BigInteger,
    Column,
    ColumnElement,
    Float,
    Index,
    MetaData,
    Table,
    Text,
    case,
    false,
    literal_column,
    or_,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateIndex, CreateTable

from agents.exceptions import _mark_error_data_redacted
from agents.memory.session import await_session_mutation

from ._background_store import BackgroundStoreError, Conversation, StoredConversation, WorkQueue
from .background import _preserve_redaction

__all__ = ["SQLAlchemyBackgroundStore"]

_T = TypeVar("_T")
_metadata = MetaData()
_conversations = Table(
    "agent_background_conversations",
    _metadata,
    Column("namespace", Text, primary_key=True),
    Column("account_id", Text, primary_key=True),
    Column("session_id", Text, primary_key=True),
    Column("state", Text),
    Column("background_due_at", Float),
    Column("foreground_due_at", Float),
    Column("cursor", BigInteger, nullable=False),
)
_due = Index(
    "ix_agent_background_due", _conversations.c.namespace, _conversations.c.background_due_at
)
_foreground_due = Index(
    "ix_agent_background_foreground", _conversations.c.namespace, _conversations.c.foreground_due_at
)
_events = Table(
    "agent_background_events",
    _metadata,
    Column("namespace", Text, primary_key=True),
    Column("account_id", Text, primary_key=True),
    Column("session_id", Text, primary_key=True),
    Column("cursor", BigInteger, primary_key=True),
    Column("data", Text, nullable=False),
)


class _ChangeFailed(Exception):
    """Distinguish the caller's exception from an error in the database driver."""

    def __init__(self, error: Exception) -> None:
        self.error = error


async def _execute(operation: Awaitable[_T]) -> _T:
    try:
        return await operation
    except _ChangeFailed as aborted:
        failure: Exception = aborted.error
    except Exception as error:
        # Connection failures can escape SQLAlchemy directly from the driver.
        # Even with hide_parameters, they can retain private connection or row data.
        failure = BackgroundStoreError(f"Background storage failed ({type(error).__name__}).")
        _mark_error_data_redacted(failure)
    del operation
    raise failure


async def _postgres_lock(connection: AsyncConnection, scope: str) -> None:
    # Neither a missing table nor a missing conversation has a row to lock.
    await connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"), {"scope": scope}
    )


class SQLAlchemyBackgroundStore:
    """Share background work through an application-owned SQLAlchemy async engine.

    Use postgresql+asyncpg or a sqlite+aiosqlite file on one host.
    Call create_tables() before starting workers. Use one namespace per deployment.

    Protect the database, backups and query traces as private conversation data.
    Keep DEBUG logging off for SQLAlchemy and the driver. It can expose rows and parameters.

    Configure database timeouts on the engine. Cancellation waits for a mutation to finish.
    A cancelled call may have committed. The application disposes the engine.
    """

    def __init__(self, engine: AsyncEngine, *, namespace: str = "default") -> None:
        if not namespace.strip():
            raise ValueError("Supply a nonempty background store namespace.")
        dialect = engine.dialect.name, engine.dialect.driver
        self._sqlite = dialect == ("sqlite", "aiosqlite")
        if not self._sqlite and dialect != ("postgresql", "asyncpg"):
            raise ValueError("Use sqlite+aiosqlite or postgresql+asyncpg.")
        if self._sqlite and (
            engine.url.database in (None, "", ":memory:", "file::memory:")
            or engine.url.query.get("mode") == "memory"
        ):
            raise ValueError("SQLite background storage requires a shared database file.")
        if isinstance(engine.pool, StaticPool):
            raise ValueError(
                "Background storage requires separate connections for concurrent work."
            )
        self._namespace = namespace
        # Share the caller's pool without changing transaction or logging settings for other users.
        self._engine = engine.execution_options(
            isolation_level="SERIALIZABLE" if self._sqlite else "READ COMMITTED"
        )
        self._engine.sync_engine.hide_parameters = True
        self._engine.echo = False
        self._now = literal_column(
            "(julianday('now') - 2440587.5) * 86400.0"
            if self._sqlite
            else "EXTRACT(EPOCH FROM statement_timestamp())::double precision",
            Float(),
        )

    def _scope(self, key: Conversation) -> dict[str, str]:
        return {
            "namespace": self._namespace,
            "account_id": key.account_id,
            "session_id": key.session_id,
        }

    async def create_tables(self) -> None:
        """Create missing tables and indexes. Concurrent workers may all call this."""

        async def create() -> None:
            async with self._engine.connect() as connection:
                if self._sqlite:
                    # Finish each check before the next DDL statement can need a writer lock.
                    for ddl in (
                        CreateTable(_conversations, if_not_exists=True),
                        CreateTable(_events, if_not_exists=True),
                        CreateIndex(_due, if_not_exists=True),
                        CreateIndex(_foreground_due, if_not_exists=True),
                    ):
                        await connection.execute(ddl)
                        await connection.commit()
                else:
                    async with connection.begin():
                        await _postgres_lock(connection, _conversations.name)
                        await connection.run_sync(_metadata.create_all)

        await await_session_mutation(_execute(create()))

    @_preserve_redaction
    async def transact(
        self,
        key: Conversation | None,
        change: Callable[[StoredConversation], _T],
        *,
        queue: WorkQueue = "all",
    ) -> _T | None:
        """Apply one synchronous change to a named conversation or the next due conversation."""
        return await await_session_mutation(_execute(self._transact(key, change, queue=queue)))

    async def _transact(
        self,
        key: Conversation | None,
        change: Callable[[StoredConversation], _T],
        *,
        queue: WorkQueue = "all",
    ) -> _T | None:
        query = select(_conversations)
        if key is None:
            foreground, background = (
                _conversations.c.foreground_due_at,
                _conversations.c.background_due_at,
            )
            first: ColumnElement[float]
            if queue == "all":
                eligible = or_(foreground <= self._now, background <= self._now)
                first = case(
                    (or_(background.is_(None), foreground < background), foreground),
                    else_=background,
                )
            else:
                first = foreground if queue == "foreground" else background
                eligible = first <= self._now
            query = (
                query.filter_by(namespace=self._namespace).where(eligible).order_by(first).limit(1)
            )
            if self._sqlite:
                # Idle workers only read. End this read before reserving the writer and rechecking.
                async with self._engine.connect() as reader:
                    due = await reader.scalar(query.with_only_columns(_conversations.c.cursor))
                    if due is None:
                        return None
        else:
            query = query.filter_by(**self._scope(key))

        async with self._engine.begin() as connection:
            if self._sqlite:
                # Reserve SQLite's writer without changing any rows, even with an existing BEGIN.
                await connection.execute(_conversations.update().where(false()).values(cursor=0))
                driver = (await connection.get_raw_connection()).driver_connection
                if driver is None or not driver.in_transaction:
                    raise ValueError("SQLite background storage requires transactions.")
            else:
                query = query.with_for_update(skip_locked=key is None)
            row = (await connection.execute(query)).one_or_none()
            if key is None:
                if row is None:
                    return None
                key = Conversation(row.account_id, row.session_id)
            elif row is None and not self._sqlite:
                await _postgres_lock(connection, json.dumps(self._scope(key)))
                row = (await connection.execute(query)).one_or_none()

            # Fetch a fresh timestamp after waiting for a lock, so expired leases stay expired.
            now = (await connection.execute(select(self._now))).scalar_one()
            conversation = StoredConversation(key, now)
            if row is not None:
                conversation.cursor = row.cursor
                conversation.state = row.state
                conversation.foreground_due_at = row.foreground_due_at
                conversation.background_due_at = row.background_due_at
            cursor = conversation.cursor
            try:
                value = change(conversation)
            except Exception as error:
                raise _ChangeFailed(error) from None
            events = conversation.events
            # A preview only advances the cursor. Avoid rewriting the conversation snapshot.
            updates = {
                column: getattr(conversation, column)
                for column in ("state", "foreground_due_at", "background_due_at")
                if getattr(conversation, column) != getattr(row, column, None)
            }
            if not events and not updates:
                return value

            scope = self._scope(key)
            write = (
                _conversations.insert().values(**scope)
                if row is None
                else _conversations.update().filter_by(**scope)
            )
            await connection.execute(write.values(**updates, cursor=cursor + len(events)))
            if events:
                await connection.execute(
                    _events.insert(),
                    [
                        dict(**scope, cursor=i, data=data)
                        for i, data in enumerate(events, cursor + 1)
                    ],
                )
            return value

    async def read_events(
        self, key: Conversation, *, after: int, limit: int
    ) -> list[tuple[int, str]]:
        """Read a page of committed events in cursor order without consuming them."""
        if limit <= 0:
            return []

        async def read() -> list[tuple[int, str]]:
            query = (
                select(_events.c.cursor, _events.c.data)
                .filter_by(**self._scope(key))
                .where(_events.c.cursor > after)
                .order_by(_events.c.cursor)
                .limit(limit)
            )
            async with self._engine.connect() as connection:
                return [(row.cursor, row.data) for row in await connection.execute(query)]

        return await _execute(read())
