"""PostgreSQL storage for the opaque checkpoints owned by ResumableSession."""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, TypeAlias

from ...memory._checkpoint_stores import (
    _check_id,
    _data_redacted_error_boundary,
    _store_errors,
    _Turn,
)
from ...memory.resumable_session import ResumableSessionError
from ...memory.session import await_session_mutation

if TYPE_CHECKING:
    from asyncpg import Connection, Pool, pool  # type: ignore[import-untyped]

    _StoreConnection: TypeAlias = Connection | pool.PoolConnectionProxy


class PostgresSessionStore:
    """Keep ordinary Runner claims and optional live turns in separate tables.

    Initialize before use. Scope the namespace to the authenticated tenant. The caller
    owns its pool and timeouts. For lock(), connect must open a fresh, unpooled connection
    to the same database and schema. The store closes that connection at the end of the turn.
    """

    def __init__(
        self,
        pool: Pool | None = None,
        *,
        namespace: str,
        connect: Callable[[], Awaitable[Connection]] | None = None,
    ) -> None:
        if pool is None and connect is None:
            raise ValueError("Pass a pool or a connection factory")
        self._pool = pool
        self._namespace = namespace
        self._connect = connect

    @asynccontextmanager
    async def _connection(self, *, live: bool = False) -> AsyncIterator[_StoreConnection]:
        stack = AsyncExitStack()
        try:
            with _store_errors():
                if not live and self._pool is not None:
                    conn = await stack.enter_async_context(self._pool.acquire())
                else:
                    if self._connect is None:
                        raise ResumableSessionError("unavailable")
                    conn = await self._connect()
                    stack.push_async_callback(conn.close)
                if live:
                    await stack.enter_async_context(conn.transaction(isolation="read_committed"))
            yield conn
        except BaseException:
            # A lost connection during rollback must not hide the caller's failure.
            try:
                await await_session_mutation(stack.__aexit__(*sys.exc_info()))
            except BaseException:
                pass
            raise
        else:
            with _store_errors():
                await await_session_mutation(stack.aclose())

    @_data_redacted_error_boundary
    async def initialize(self) -> None:
        with _store_errors():
            async with self._connection() as conn, conn.transaction(isolation="read_committed"):
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended('agents:resumable:setup', 0))"
                )
                tables = ["agents_resumable_sessions"]
                if self._connect is not None:
                    tables.append("agents_live_turns")
                for table in tables:
                    await conn.execute(
                        f"CREATE TABLE IF NOT EXISTS {table} ("
                        'namespace TEXT COLLATE "C" NOT NULL, '
                        'session_id TEXT COLLATE "C" NOT NULL, '
                        'checkpoint TEXT COLLATE "C" NOT NULL, PRIMARY KEY (namespace, session_id))'
                    )

    async def _read(
        self, conn: _StoreConnection, session_id: str, *, live: bool = False
    ) -> str | None:
        table = "agents_live_turns" if live else "agents_resumable_sessions"
        value: str | None = await conn.fetchval(
            f"SELECT checkpoint FROM {table} WHERE namespace = $1 AND session_id = $2",
            self._namespace,
            session_id,
        )
        return value

    async def _write(
        self,
        conn: _StoreConnection,
        session_id: str,
        value: str,
        expected: str | None,
        *,
        live: bool = False,
    ) -> bool:
        table = "agents_live_turns" if live else "agents_resumable_sessions"
        args = (self._namespace, session_id, value)
        if expected is None:
            saved = await conn.fetchval(
                f"INSERT INTO {table} (namespace, session_id, checkpoint) "
                "VALUES ($1, $2, $3) ON CONFLICT (namespace, session_id) DO NOTHING RETURNING TRUE",
                *args,
            )
        else:
            saved = await conn.fetchval(
                f"UPDATE {table} SET checkpoint = $3 "
                "WHERE namespace = $1 AND session_id = $2 AND checkpoint = $4 RETURNING TRUE",
                *args,
                expected,
            )
        return saved is True

    @_data_redacted_error_boundary
    async def load(self, session_id: str) -> str | None:
        with _store_errors():
            async with self._connection() as conn:
                return await self._read(conn, session_id)

    @_data_redacted_error_boundary
    async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
        async def write() -> bool:
            async with self._connection() as conn:
                return await self._write(conn, session_id, value, expected)

        with _store_errors():
            return await await_session_mutation(write())

    @asynccontextmanager
    async def lock(self, session_id: str) -> AsyncIterator[_Turn]:
        _check_id(session_id)
        async with self._connection(live=True) as conn:
            with _store_errors():
                key = f"agents:live:{len(self._namespace)}:{self._namespace}{session_id}"
                owned = await conn.fetchval(
                    'SELECT pg_try_advisory_xact_lock(hashtextextended($1 COLLATE "C", 0))', key
                )
                if not owned:
                    raise ResumableSessionError("active")
                previous = await self._read(conn, session_id, live=True)
            turn = _Turn(previous)
            yield turn
            if turn.value is not None and turn.value != previous:
                with _store_errors():
                    if not await self._write(conn, session_id, turn.value, previous, live=True):
                        raise ResumableSessionError("conflict")
