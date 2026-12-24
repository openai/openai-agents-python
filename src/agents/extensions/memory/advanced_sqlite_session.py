from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from contextlib import closing
from pathlib import Path
from typing import Any, ClassVar, NamedTuple, TypeVar, cast
from weakref import ReferenceType, ref

from agents.result import RunResult
from agents.usage import Usage

from ... import _debug
from ..._tool_identity import is_reserved_synthetic_tool_namespace, tool_qualified_name
from ...items import TResponseInputItem
from ...logger import (
    log_model_action_error,
    log_model_action_warning,
    log_model_and_tool_action_error,
)
from ...memory import SQLiteSession
from ...memory.session import _compaction_tail, _CompactionSnapshot, _CompactionTail
from ...memory.session_settings import SessionSettings, resolve_session_limit
from ...memory.sqlite_session import _await_mutation

_T = TypeVar("_T")


class _UsageTarget(NamedTuple):
    owner: ReferenceType[AdvancedSQLiteSession]
    turn: tuple[int, str, int | None]


def _allow_all_sqlite_actions(
    _action: int,
    _arg1: str | None,
    _arg2: str | None,
    _database: str | None,
    _source: str | None,
) -> int:
    """Keep SQL authorized when an older Python cannot remove an authorizer."""
    return sqlite3.SQLITE_OK


def _content_preview(content: Any, max_length: int | None = None) -> str:
    """Return a string preview of a stored user-message ``content``.

    User-message ``content`` may be a plain string or a list of structured parts
    (for example multimodal ``input_text``/``input_image`` items). Both shapes are
    coerced to a string so callers always receive the documented preview type, then
    truncated to ``max_length`` characters when a limit is provided.
    """
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    if max_length is not None and len(text) > max_length:
        return text[:max_length] + "..."
    return text


class AdvancedSQLiteSession(SQLiteSession):
    """Enhanced SQLite session with conversation branching and usage analytics."""

    def __init__(
        self,
        *,
        session_id: str,
        db_path: str | Path = ":memory:",
        create_tables: bool = False,
        logger: logging.Logger | None = None,
        session_settings: SessionSettings | dict[str, Any] | None = None,
        **kwargs,
    ):
        """Initialize the AdvancedSQLiteSession.

        Args:
            session_id: The ID of the session
            db_path: The path to the SQLite database file. Defaults to `:memory:` for in-memory storage
            create_tables: Whether to create the structure tables
            logger: The logger to use. Defaults to the module logger
            **kwargs: Additional keyword arguments to pass to the superclass
        """  # noqa: E501
        # Publish branch and generation together so caller-thread snapshots cannot
        # combine a cleared branch with the new generation from a worker update.
        self._branch_state: tuple[str, int] = ("main", 0)
        # Order history mutations and usage capture before dispatching workers.
        # The bookkeeping lock never protects SQLite work or an await.
        self._turn_operation_lock = threading.Lock()
        self._turn_operation_tail: Future[None] | None = None
        self._create_structure_tables_on_init = create_tables
        try:
            super().__init__(
                session_id=session_id,
                db_path=db_path,
                session_settings=session_settings,
                **kwargs,
            )
        except BaseException:
            try:
                self.close()
            except BaseException:
                pass
            raise
        self._logger = logger if logger is not None else logging.getLogger(__name__)

    @property
    def _current_branch_id(self) -> str:
        return self._branch_state[0]

    @property
    def _generation(self) -> int:
        return self._branch_state[1]

    def _init_db_for_connection(self, conn: sqlite3.Connection) -> None:
        """Initialize base tables only after validating advanced-table ownership."""
        if self._create_structure_tables_on_init:
            conn.execute("BEGIN IMMEDIATE")
            self._create_schema_for_connection(conn)
            self._init_structure_tables(conn)
        else:
            self._claim_structure_tables(conn)
            self._create_schema_for_connection(conn)
        # A partial index cannot divert unrelated lookups when only older indexes have statistics.
        # Preserve existing schema objects, including indexes with different definitions.
        index_name = "idx_structure_branch_turn"
        while True:
            create_index = (
                f"CREATE INDEX {index_name} "
                "ON message_structure(session_id, branch_id, branch_turn_number) "
                "WHERE branch_turn_number IS NOT NULL"
            )
            existing = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = ? COLLATE NOCASE AND type != 'trigger'",
                (index_name,),
            ).fetchone()
            if existing is None:
                if self._create_structure_tables_on_init:
                    conn.execute(create_index)
                break
            if existing[0] == create_index:
                break
            index_name += "_"
        self._branch_turn_index = (index_name, create_index)
        self._init_branch_reservations(conn)
        conn.commit()
        self._refresh_branch_after_external_clear(conn, initialize=False)

    def _commit_branch_pointer(self, branch_id: str, generation: int) -> bool:
        """Set the current-branch pointer unless a clear has committed meanwhile.

        Acquires the connection lock so the generation check and the assignment
        are atomic with clear_session's reset. Returns True if the pointer was
        updated, False if a clear_session committed after ``generation`` was
        captured (in which case its reset to 'main' wins).
        """
        with self._locked_connection() as conn:
            row = conn.execute(
                """
                SELECT generation FROM session_clear_generations
                WHERE session_id = ?
                """,
                (self.session_id,),
            ).fetchone()
            durable_generation = row[0] if row is not None else 0
            if durable_generation != generation:
                self._branch_state = ("main", durable_generation)
                return False
            self._branch_state = (branch_id, durable_generation)
            return True

    # The structure tables that record which base-table pair owns a database file, and the
    # foreign keys that record it. `branch_reservations` and `session_clear_generations` carry no
    # foreign keys, but enforcing one pair per file keeps them unambiguous too.
    _STRUCTURE_TABLE_OWNERS: ClassVar[dict[str, tuple[str, ...]]] = {
        "message_structure": ("session_id", "message_id"),
        "turn_usage": ("session_id",),
    }
    _OWNER_TARGET_COLUMNS: ClassVar[dict[str, str]] = {
        "session_id": "session_id",
        "message_id": "id",
    }

    def _claim_structure_tables(self, conn: sqlite3.Connection) -> None:
        """Require a complete structure-table layout owned by the configured base-table pair.

        The structure tables are not named after ``sessions_table``/``messages_table``, so a
        database file can only hold the structure rows of a single pair. ``CREATE TABLE IF NOT
        EXISTS`` keeps the first pair's foreign keys, so a second session configured with
        different base table names would join ``message_structure`` against the wrong messages
        table and read back rows that belong to the other pair.

        Missing or ambiguous ownership is rejected rather than accepted, so a
        ``create_tables=False`` session cannot open a file before any pair has claimed it and
        then have another pair claim it underneath.
        """
        owners_by_table: dict[str, dict[str, list[tuple[Any, ...]]]] = {}
        for table, columns in self._STRUCTURE_TABLE_OWNERS.items():
            foreign_keys = conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
            owner_rows = {
                column: [
                    row for row in foreign_keys if self._identifiers_equal(conn, row[3], column)
                ]
                for column in columns
            }
            if any(len(owner_rows[column]) != 1 for column in columns):
                raise ValueError(
                    f"The `{table}` table in {self.db_path} does not record exactly one owner "
                    "foreign key for each required base-table column. Construct an "
                    "AdvancedSQLiteSession with create_tables=True to create and claim the "
                    "structure tables before opening the database without them."
                )
            owners_by_table[table] = owner_rows

        owned_by = self._resolve_base_table_owners(conn)
        for table, columns in self._STRUCTURE_TABLE_OWNERS.items():
            owner_rows = owners_by_table[table]
            if any(
                not self._identifiers_equal(conn, owner_rows[column][0][2], owned_by[column])
                or not self._identifiers_equal(
                    conn, owner_rows[column][0][4], self._OWNER_TARGET_COLUMNS[column]
                )
                for column in columns
            ):
                found = "/".join(
                    f"{owner_rows[column][0][2]}({owner_rows[column][0][4]})" for column in columns
                )
                configured = "/".join(owned_by[column] for column in columns)
                raise ValueError(
                    f"The `{table}` table in {self.db_path} already belongs to '{found}', not to "
                    f"the configured '{configured}'. Structure tables are shared per database "
                    "file, so give each sessions_table/messages_table pair its own db_path."
                )

    def _resolve_base_table_owners(self, conn: sqlite3.Connection) -> dict[str, str]:
        """Return the base-table names after SQLite has resolved configured identifiers."""
        try:
            sessions_table = self._resolve_table_identifier(conn, self.sessions_table)
            messages_table = self._resolve_table_identifier(conn, self.messages_table)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise
            raise ValueError(
                f"The configured base tables in {self.db_path} are missing. Construct an "
                "AdvancedSQLiteSession with create_tables=True to initialize and claim the "
                "database before opening it without table creation."
            ) from exc

        base_foreign_keys = conn.execute(
            f"PRAGMA foreign_key_list({self.messages_table})"
        ).fetchall()
        sessions_rows = [
            row
            for row in base_foreign_keys
            if self._identifiers_equal(conn, row[3], "session_id")
            and self._identifiers_equal(conn, row[4], "session_id")
        ]
        if len(sessions_rows) != 1 or not self._identifiers_equal(
            conn, sessions_rows[0][2], sessions_table
        ):
            found = sessions_rows[0][2] if len(sessions_rows) == 1 else "ambiguous ownership"
            raise ValueError(
                f"The configured messages table '{messages_table}' in {self.db_path} belongs to "
                f"sessions table '{found}', not to the configured '{sessions_table}'. Give each "
                "sessions_table/messages_table pair its own db_path."
            )
        return {"session_id": sessions_table, "message_id": messages_table}

    @staticmethod
    def _resolve_table_identifier(conn: sqlite3.Connection, identifier: str) -> str:
        """Ask SQLite for the table object selected by a configured identifier token."""
        tables: set[str] = set()

        def authorizer(
            action: int,
            arg1: str | None,
            _arg2: str | None,
            _database: str | None,
            _source: str | None,
        ) -> int:
            if action == sqlite3.SQLITE_READ and arg1 is not None:
                tables.add(arg1)
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorizer)
        try:
            conn.execute(f"SELECT * FROM {identifier} LIMIT 0").fetchall()
        finally:
            conn.set_authorizer(None)
            try:
                conn.execute("SELECT 1").fetchone()
            except sqlite3.DatabaseError as exc:
                if "not authorized" not in str(exc).lower():
                    raise
                conn.set_authorizer(_allow_all_sqlite_actions)
        if len(tables) != 1:
            raise ValueError(f"The configured table identifier '{identifier}' is ambiguous.")
        return tables.pop()

    @staticmethod
    def _identifiers_equal(conn: sqlite3.Connection, left: str, right: str) -> bool:
        """Compare two table names the way SQLite compares identifiers.

        SQLite folds identifiers with ASCII rules only, so `NOCASE` is asked directly rather than
        reimplemented. Python's ``casefold()`` would equate names SQLite keeps distinct, for
        example ``ßsessions`` and ``sssessions``.
        """
        row = conn.execute("SELECT ? = ? COLLATE NOCASE", (left, right)).fetchone()
        return bool(row[0])

    def _init_structure_tables(self, conn: sqlite3.Connection) -> None:
        """Add structure and usage tracking tables.

        Creates the message_structure, branch_reservations, session_clear_generations,
        and turn_usage tables with appropriate indexes for conversation branching
        and usage analytics.
        """
        # Message structure with branch support
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS message_structure (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                branch_id TEXT NOT NULL DEFAULT 'main',
                message_type TEXT NOT NULL,
                sequence_number INTEGER NOT NULL,
                user_turn_number INTEGER,
                branch_turn_number INTEGER,
                tool_name TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (session_id)
                    REFERENCES {self.sessions_table}(session_id) ON DELETE CASCADE,
                FOREIGN KEY (message_id)
                    REFERENCES {self.messages_table}(id) ON DELETE CASCADE
            )
        """)

        # Turn-level usage tracking with branch support and full JSON details
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS turn_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                branch_id TEXT NOT NULL DEFAULT 'main',
                user_turn_number INTEGER NOT NULL,
                requests INTEGER DEFAULT 0,
                input_tokens INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0,
                total_tokens INTEGER DEFAULT 0,
                input_tokens_details JSON,
                output_tokens_details JSON,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (session_id)
                    REFERENCES {self.sessions_table}(session_id) ON DELETE CASCADE,
                UNIQUE(session_id, branch_id, user_turn_number)
            )
        """)

        # Validate the owner-bearing tables before any helper queries or indexes consume them.
        self._claim_structure_tables(conn)

        self._ensure_session_clear_generations_table(conn)

        # Indexes
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_structure_session_seq
            ON message_structure(session_id, sequence_number)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_structure_branch
            ON message_structure(session_id, branch_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_structure_turn
            ON message_structure(session_id, branch_id, user_turn_number)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_structure_branch_seq
            ON message_structure(session_id, branch_id, sequence_number)
        """)
        # Put message_id first so SQLite can also check the foreign key on delete.
        # Preserve other schema objects, including indexes with a different column order.
        index_name = "idx_structure_message"
        while True:
            create_index = f"CREATE INDEX {index_name} ON message_structure(message_id, session_id)"
            existing = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = ? COLLATE NOCASE AND type != 'trigger'",
                (index_name,),
            ).fetchone()
            if existing is None:
                conn.execute(create_index)
                break
            if existing[0] == create_index:
                break
            index_name += "_"
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_turn_usage_session_turn
            ON turn_usage(session_id, branch_id, user_turn_number)
        """)

    def _run_ordered_turn_operation(
        self, worker: Callable[..., _T], *args: Any
    ) -> Coroutine[Any, Any, _T]:
        """Reserve history/capture order before the caller first yields.

        Completion futures are independent of any event loop, like the session's
        thread-local database connections. A failed operation still releases its
        successor; each caller owns cancellation settlement via _await_mutation.
        """
        completion: Future[None] = Future()
        with self._turn_operation_lock:
            predecessor = self._turn_operation_tail
            self._turn_operation_tail = completion

        async def _run() -> _T:
            try:
                if predecessor is not None:
                    await asyncio.wrap_future(predecessor)
                return await asyncio.to_thread(worker, *args)
            finally:
                completion.set_result(None)
                with self._turn_operation_lock:
                    if self._turn_operation_tail is completion:
                        self._turn_operation_tail = None

        return _run()

    def _branch_tail_id(self, conn: sqlite3.Connection, branch: str) -> int:
        row = conn.execute(
            "SELECT id FROM message_structure WHERE session_id = ? AND branch_id = ? "
            "ORDER BY sequence_number DESC LIMIT 1",
            (self.session_id, branch),
        ).fetchone()
        return int(row[0]) if row else 0

    async def add_items(self, items: list[TResponseInputItem]) -> None:
        """Add items to the session.

        Args:
            items: The items to add to the session
        """
        # Checked before the empty-list fast path, which would otherwise return
        # successfully on a closed session.
        self._check_not_closed()
        if not items:
            return

        branch_id, generation = self._branch_state

        def _add_items_sync():
            """Synchronous helper to add items and structure metadata together."""
            with self._write_connection() as conn:
                self._refresh_branch_after_external_clear(conn)
                # Match pop_item's reset behavior after a clear, while keeping a
                # later branch switch from redirecting an already queued append.
                target_branch = (
                    self._current_branch_id if self._generation != generation else branch_id
                )
                if target_branch != "main":
                    self._require_active_branch(conn, target_branch)
                # Keep both writes in one transaction so metadata failures do not leave orphans.
                self._insert_items(conn, items)
                # The message insert holds the write lock. Check the predecessor before
                # adding structure rows so an intervening writer cannot join this run.
                tail = _compaction_tail.get()
                if tail is not None and tail.row_id != self._branch_tail_id(conn, target_branch):
                    tail.row_id = None
                self._insert_structure_metadata(conn, items, target_branch)
                if tail is not None and tail.row_id is not None and items:
                    tail.row_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                    # Pin the turn before a later writer can advance the branch.
                    turn = self._capture_current_turn(target_branch, generation)
                    tail.usage_target = _UsageTarget(ref(self), turn)
                conn.commit()

        try:
            await _await_mutation(self._run_ordered_turn_operation(_add_items_sync))
        except Exception as exc:
            log_model_and_tool_action_error(self._logger, "Failed to add session items", exc)
            raise

    async def get_items(
        self,
        limit: int | None = None,
        branch_id: str | None = None,
    ) -> list[TResponseInputItem]:
        """Get items from current or specified branch.

        Args:
            limit: Maximum number of items to return. If None, uses session_settings.limit.
            branch_id: Branch to get items from. If None, uses current branch.

        Returns:
            List of conversation items from the specified branch.
        """
        history_window = self._take_history_window()
        session_limit = resolve_session_limit(limit, self.session_settings)
        if history_window is not None:
            history_window.limit = session_limit

        def _decode_rows(rows: list[Any]) -> list[TResponseInputItem]:
            items: list[TResponseInputItem] = []
            tail = _compaction_tail.get()
            if tail is not None:
                tail.row_id = rows[-1][1] if rows else 0
            for message_data, _ in rows:
                try:
                    item = json.loads(message_data)
                    if item is not None:
                        items.append(item)
                except json.JSONDecodeError:
                    continue
            return items

        def _get_items_sync():
            """Synchronous helper to get items for a specific branch."""
            with self._locked_connection() as conn:
                resolved_branch_id = self._resolve_read_branch(conn, branch_id)
                if session_limit == 0:
                    # No replay still needs a predecessor for the next append.
                    tail = _compaction_tail.get()
                    if tail is not None:
                        tail.row_id = self._branch_tail_id(conn, resolved_branch_id)
                    return []
                with closing(conn.cursor()) as cursor:
                    # Get message IDs in correct order for this branch
                    if session_limit is None:
                        cursor.execute(
                            f"""
                            SELECT m.message_data, s.id
                            FROM {self.messages_table} m
                            JOIN message_structure s ON m.id = s.message_id
                                AND m.session_id = s.session_id
                            WHERE m.session_id = ? AND s.branch_id = ?
                            ORDER BY s.sequence_number ASC
                        """,
                            (self.session_id, resolved_branch_id),
                        )
                        return _decode_rows(cursor.fetchall())

                    if session_limit > 0:
                        # Expand the fetch window when corrupt rows sit among the newest
                        # entries so limit counts valid conversation items, matching
                        # SQLiteSession.get_items and the inherited pop_item.
                        window = session_limit
                        while True:
                            cursor.execute(
                                f"""
                                SELECT m.message_data, s.id
                                FROM {self.messages_table} m
                                JOIN message_structure s ON m.id = s.message_id
                                    AND m.session_id = s.session_id
                                WHERE m.session_id = ? AND s.branch_id = ?
                                ORDER BY s.sequence_number DESC
                                LIMIT ?
                            """,
                                (self.session_id, resolved_branch_id, window),
                            )
                            rows = cursor.fetchall()
                            items = _decode_rows(list(reversed(rows)))
                            if len(items) >= session_limit:
                                return items[-session_limit:]
                            if len(rows) < window:
                                return items
                            window *= 2

                    # Preserve historical non-positive LIMIT semantics (including SQLite's
                    # unlimited behavior for negative values).
                    cursor.execute(
                        f"""
                        SELECT m.message_data, s.id
                        FROM {self.messages_table} m
                        JOIN message_structure s ON m.id = s.message_id
                            AND m.session_id = s.session_id
                        WHERE m.session_id = ? AND s.branch_id = ?
                        ORDER BY s.sequence_number DESC
                        LIMIT ?
                    """,
                        (self.session_id, resolved_branch_id, session_limit),
                    )
                    return _decode_rows(list(reversed(cursor.fetchall())))

        return await asyncio.to_thread(_get_items_sync)

    _windowed_get_items = get_items

    @property
    def _compaction_scope(self) -> tuple[str, int]:
        # Every switch publishes a new tuple, even when returning to the same branch.
        # Replacement must use a snapshot because clearing would destroy every branch.
        return self._branch_state

    async def _get_compaction_snapshot(
        self, limit: int, *, prune_prefix: Callable[[TResponseInputItem], bool] | None = None
    ) -> _CompactionSnapshot | None:
        if type(self) is not AdvancedSQLiteSession:
            return None
        self._check_not_closed()

        def rows(
            conn: sqlite3.Connection, branch: str, *, oldest: bool = False
        ) -> list[tuple[int, int, str, int]]:
            order = "ASC" if oldest else "DESC"
            return conn.execute(
                f"""
                SELECT s.id, s.message_id, m.message_data, s.user_turn_number
                FROM message_structure s JOIN {self.messages_table} m
                ON m.id = s.message_id AND m.session_id = s.session_id
                WHERE s.session_id = ? AND s.branch_id = ?
                ORDER BY s.sequence_number {order} LIMIT ?
                """,
                (self.session_id, branch, limit),
            ).fetchall()

        def read() -> tuple[str, int, list[tuple[int, int, str, int]], bool]:
            with self._locked_connection() as conn:
                branch = self._resolve_read_branch(conn, None)
                window = rows(conn, branch)
                complete = (
                    len(window) < limit
                    or not conn.execute(
                        "SELECT 1 FROM message_structure WHERE session_id = ? AND branch_id = ? "
                        "LIMIT 1 OFFSET ?",
                        (self.session_id, branch, limit),
                    ).fetchone()
                )
                return branch, self._generation, window, complete

        branch, generation, observed, complete = await asyncio.to_thread(read)
        window = observed[::-1]
        try:
            items = [json.loads(data) for _, _, data, _ in window]
        except (json.JSONDecodeError, TypeError):
            return None
        # A skipped row would shift the correspondence between logical and stored items.
        if any(item is None for item in items):
            return None

        replacement_tail = _CompactionTail()

        async def replace_suffix(start: int, output: list[TResponseInputItem]) -> bool:
            def replace() -> bool:
                with self._write_connection() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    self._refresh_branch_after_external_clear(conn)
                    if generation != self._generation or rows(conn, branch) != observed:
                        conn.rollback()
                        return False
                    if branch != "main":
                        self._require_active_branch(conn, branch)

                    # Only the selected structure links belong to this replacement.
                    # Shared message rows remain owned by their other branches.
                    def unlink(links: list[tuple[int, int, str, int]]) -> None:
                        conn.executemany(
                            "DELETE FROM message_structure WHERE session_id = ? "
                            "AND branch_id = ? AND id = ?",
                            ((self.session_id, branch, row_id) for row_id, _, _, _ in links),
                        )
                        for _, message_id, _, _ in links:
                            self._cleanup_orphaned_messages_sync(conn, message_id=message_id)

                    unlink(window[start:])
                    # Only the authenticated, contiguous expired prefix may be reclaimed.
                    if prune_prefix is not None:
                        while prefix := rows(conn, branch, oldest=True):
                            expired = 0
                            for _, _, data, _ in prefix:
                                try:
                                    item = json.loads(data)
                                except (json.JSONDecodeError, TypeError):
                                    break
                                if not prune_prefix(item):
                                    break
                                expired += 1
                            unlink(prefix[:expired])
                            if expired < limit:
                                break
                    removed_usage = conn.execute(
                        """
                        SELECT user_turn_number FROM turn_usage
                        WHERE session_id = ? AND branch_id = ?
                        AND NOT EXISTS (
                            SELECT 1 FROM message_structure s
                            WHERE s.session_id = turn_usage.session_id
                            AND s.branch_id = turn_usage.branch_id
                            AND s.user_turn_number = turn_usage.user_turn_number
                        )
                        ORDER BY user_turn_number
                        """,
                        (self.session_id, branch),
                    ).fetchall()
                    retained: dict[int, int] = {}
                    if output:
                        self._insert_items(conn, output)
                        self._insert_structure_metadata(conn, output, branch)
                        source = [
                            (row[3], self._user_content(item))
                            for row, item in zip(window[start:], items[start:], strict=True)
                            if self._is_user_message(item)
                        ]
                        users = [
                            self._user_content(item)
                            for item in output
                            if self._is_user_message(item)
                        ]
                        if source and users:
                            # Capture the new row before releasing the transaction. Both usage
                            # migration and post-run attribution use the same occurrence mapping.
                            turn = self._capture_current_turn(branch, generation)
                            retained = self._retained_turns(source, users, turn[0])
                            if retained.get(source[-1][0]) == turn[0]:
                                replacement_tail.row_id = self._branch_tail_id(conn, branch)
                                replacement_tail.usage_target = _UsageTarget(ref(self), turn)
                    else:
                        conn.execute(
                            """UPDATE branch_reservations SET is_empty = 1
                               WHERE session_id = ? AND branch_id = ? AND clear_generation = ?
                               AND NOT EXISTS (SELECT 1 FROM message_structure
                                               WHERE session_id = ? AND branch_id = ?)""",
                            (self.session_id, branch, generation, self.session_id, branch),
                        )
                    # A retained subsequence only shifts turns down. Processing in order
                    # frees each destination before moving its surviving usage row.
                    for (old_turn,) in removed_usage:
                        new_turn = retained.get(old_turn)
                        if new_turn is None:
                            conn.execute(
                                "DELETE FROM turn_usage WHERE session_id = ? AND branch_id = ? "
                                "AND user_turn_number = ?",
                                (self.session_id, branch, old_turn),
                            )
                        elif new_turn != old_turn:
                            conn.execute(
                                "UPDATE turn_usage SET user_turn_number = ? WHERE session_id = ? "
                                "AND branch_id = ? AND user_turn_number = ?",
                                (new_turn, self.session_id, branch, old_turn),
                            )
                    conn.commit()
                    return True

            return await _await_mutation(self._run_ordered_turn_operation(replace))

        return _CompactionSnapshot(
            items,
            complete,
            replace_suffix,
            replacement_tail,
            tail_id=observed[0][0] if observed else None,
        )

    @staticmethod
    def _user_content(item: TResponseInputItem) -> Any:
        content = item.get("content")
        # Responses can expand a string prompt into an input_text part.
        return [{"type": "input_text", "text": content}] if isinstance(content, str) else content

    @staticmethod
    def _retained_turns(
        source: list[tuple[int, Any]], users: list[Any], last_turn: int
    ) -> dict[int, int]:
        # Match the returned users as an ordered subsequence in both directions.
        # Only identical earliest and latest matches identify a repeated prompt safely.
        forward = iter(source)
        backward = reversed(source)
        try:
            first = [next(turn for turn, value in forward if value == user) for user in users]
            last = [
                next(turn for turn, value in backward if value == user) for user in reversed(users)
            ]
        except StopIteration:
            return {}
        return {
            old: last_turn - offset
            for offset, (old, latest) in enumerate(zip(reversed(first), last, strict=True))
            if old == latest
        }

    async def pop_item(self) -> TResponseInputItem | None:
        """Remove and return the most recent item from the current branch.

        Overrides the base implementation so the popped message's
        `message_structure` row is removed in the same transaction and only the
        current branch is affected. The underlying message row is deleted only
        when no other branch still references it, mirroring `delete_branch`. When
        popping empties a turn on the current branch, its `turn_usage` row is
        removed as well so usage analytics do not report a turn that no longer
        exists.
        """

        return await self._pop_item_with_validation()

    _validatable_pop = pop_item

    async def _pop_item_with_validation(
        self, validate: Callable[[TResponseInputItem], None] | None = None
    ) -> TResponseInputItem | None:
        # Snapshot the current branch at call time so a concurrent
        # switch_to_branch() cannot redirect this pop to a different branch once
        # it has been dispatched to the worker thread.
        branch_id, generation = self._branch_state

        def _pop_item_sync():
            with self._write_connection() as conn:
                self._refresh_branch_after_external_clear(conn)
                resolved_branch_id = (
                    self._current_branch_id if self._generation != generation else branch_id
                )
                while True:
                    with closing(conn.cursor()) as cursor:
                        # Atomically claim the newest structure row across processes.
                        cursor.execute(
                            """
                            DELETE FROM message_structure
                            WHERE id = (
                                SELECT id FROM message_structure
                                WHERE session_id = ? AND branch_id = ?
                                ORDER BY sequence_number DESC
                                LIMIT 1
                            )
                            RETURNING message_id, user_turn_number
                            """,
                            (self.session_id, resolved_branch_id),
                        )
                        claimed_row = cursor.fetchone()
                        if claimed_row is None:
                            conn.commit()
                            return None

                        message_id, user_turn_number = claimed_row
                        cursor.execute(
                            f"SELECT message_data FROM {self.messages_table} WHERE id = ?",
                            (message_id,),
                        )
                        message_row = cursor.fetchone()

                        # Validate the claimed branch entry before cleaning up shared state.
                        item = None
                        if message_row is not None:
                            try:
                                item = json.loads(message_row[0])
                            except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
                                message_row = None
                            else:
                                if validate is not None:
                                    validate(item)

                        # Drop the underlying message only if no other branch references it.
                        self._cleanup_orphaned_messages_sync(conn, message_id=message_id)

                        # If this was the last item of the turn on this
                        # branch, drop the now-stale turn_usage row for it.
                        if user_turn_number is not None:
                            cursor.execute(
                                """
                                SELECT COUNT(*) FROM message_structure
                                WHERE session_id = ? AND branch_id = ?
                                AND user_turn_number = ?
                                """,
                                (self.session_id, resolved_branch_id, user_turn_number),
                            )
                            if cursor.fetchone()[0] == 0:
                                cursor.execute(
                                    """
                                    DELETE FROM turn_usage
                                    WHERE session_id = ? AND branch_id = ?
                                    AND user_turn_number = ?
                                    """,
                                    (self.session_id, resolved_branch_id, user_turn_number),
                                )

                        # Only a successful pop supplies evidence for a newly empty branch.
                        cursor.execute(
                            """
                            UPDATE branch_reservations SET is_empty = 1
                            WHERE session_id = ? AND branch_id = ? AND clear_generation = ?
                            AND NOT EXISTS (
                                SELECT 1 FROM message_structure
                                WHERE session_id = ? AND branch_id = ?
                            )
                            """,
                            (
                                self.session_id,
                                resolved_branch_id,
                                self._generation,
                                self.session_id,
                                resolved_branch_id,
                            ),
                        )
                        conn.commit()

                        # Keep looking after missing messages or corrupt JSON.
                        if message_row is not None:
                            return item

        return await _await_mutation(self._run_ordered_turn_operation(_pop_item_sync))

    async def clear_session(self) -> None:
        """Clear all items for this session.

        Overrides the base implementation so the `message_structure` and
        `turn_usage` metadata tables are cleared in the same transaction. Those
        rows declare an `ON DELETE CASCADE` foreign key, but SQLite does not
        enforce foreign keys unless `PRAGMA foreign_keys=ON` is set, so they must
        be deleted explicitly to avoid leaking stale structure and usage data.

        Previously used branch IDs remain reserved so a stale session instance
        cannot write into a later branch that reused the same ID.
        """

        def _clear_session_sync():
            with self._write_connection() as conn:
                conn.execute(
                    "UPDATE branch_reservations SET is_empty = 0 WHERE session_id = ?",
                    (self.session_id,),
                )
                self._ensure_session_clear_generations_table(conn)
                conn.execute(
                    f"DELETE FROM {self.messages_table} WHERE session_id = ?",
                    (self.session_id,),
                )
                conn.execute(
                    f"DELETE FROM {self.sessions_table} WHERE session_id = ?",
                    (self.session_id,),
                )
                conn.execute(
                    "DELETE FROM message_structure WHERE session_id = ?",
                    (self.session_id,),
                )
                conn.execute(
                    "DELETE FROM turn_usage WHERE session_id = ?",
                    (self.session_id,),
                )
                conn.execute(
                    """
                    UPDATE session_clear_generations
                    SET generation = generation + 1
                    WHERE session_id = ?
                    """,
                    (self.session_id,),
                )
                generation = conn.execute(
                    """
                    SELECT generation FROM session_clear_generations
                    WHERE session_id = ?
                    """,
                    (self.session_id,),
                ).fetchone()[0]
                conn.commit()
                # All branches were removed, so reset the in-memory pointer to
                # 'main' while still holding the lock. Doing this inside the
                # locked operation keeps the reset atomic with the clear, so no
                # other locked operation observes the session as cleared while
                # the pointer still references a deleted branch. Bumping the
                # generation invalidates any in-flight switch/create that
                # captured the pre-clear generation.
                self._branch_state = ("main", generation)

        await _await_mutation(asyncio.to_thread(_clear_session_sync))

    async def store_run_usage(self, result: RunResult) -> None:
        """Store usage data for the current conversation turn.

        This is designed to be called after `Runner.run()` completes.
        Session-level usage can be aggregated from turn data when needed.
        Appends and pops started later on this session instance cannot change
        which turn this call captures.

        Args:
            result: The result from the run
        """
        try:
            if result.context_wrapper.usage is not None:
                # Capture the current turn together with an anchor that pins the
                # exact turn incarnation: the id of its first message_structure
                # row (ids are monotonic and never reused). If that turn is
                # removed before the write commits — even if a new turn later
                # reuses the same numeric id — the anchor row is gone and the
                # write is skipped. The anchor is scoped to this branch/turn, so
                # unrelated removals (e.g. delete_branch on another branch) do
                # not drop this write.
                usage = result.context_wrapper.usage
                target = None
                if (
                    "_session_compaction_usage_target" in vars(result.context_wrapper)
                    or getattr(result.context_wrapper, "_session_compaction_completed", False)
                    is True
                ):
                    target = getattr(
                        result.context_wrapper, "_session_compaction_usage_target", None
                    )
                    if not isinstance(target, _UsageTarget) or target.owner() is not self:
                        return
                else:
                    branch_id, generation = self._branch_state
                    capture = self._run_ordered_turn_operation(
                        self._capture_current_turn, branch_id, generation
                    )

                async def _store_usage() -> None:
                    current_turn, captured_branch, turn_anchor = (
                        target.turn if target is not None else await capture
                    )
                    # Only update turn-level usage; session usage is aggregated on demand.
                    await self._update_turn_usage_internal(
                        current_turn,
                        usage,
                        branch_id=captured_branch,
                        turn_anchor=turn_anchor,
                    )

                # Capture and write must both settle before caller cancellation propagates.
                await _await_mutation(_store_usage())
        except Exception as e:

            def diagnostic_extra() -> dict[str, object]:
                return {"session_id": self.session_id}

            log_model_action_error(
                self._logger,
                "Failed to store session usage",
                e,
                diagnostic_extra=diagnostic_extra,
            )

    def _capture_current_turn(self, branch_id: str, generation: int) -> tuple[int, str, int | None]:
        """Return (current_turn, branch_id, turn_anchor) in one locked read.

        ``turn_anchor`` is the smallest ``message_structure.id`` of the current
        turn on the captured branch (``None`` if the turn has no rows). Because
        ids are monotonic and never reused, it uniquely identifies this turn
        incarnation, so a later pop+recreate that reuses the numeric turn id
        yields a different anchor.
        """
        with self._locked_connection() as conn:
            self._refresh_branch_after_external_clear(conn, initialize=False)
            if self._generation != generation:
                # A clear invalidates usage belonging to the previous session history.
                return 0, branch_id, None
            with closing(conn.cursor()) as cursor:
                cursor.execute(
                    """
                    SELECT COALESCE(MAX(user_turn_number), 0)
                    FROM message_structure
                    WHERE session_id = ? AND branch_id = ?
                    """,
                    (self.session_id, branch_id),
                )
                current_turn = cursor.fetchone()[0]
                cursor.execute(
                    """
                    SELECT MIN(id) FROM message_structure
                    WHERE session_id = ? AND branch_id = ? AND user_turn_number = ?
                    """,
                    (self.session_id, branch_id, current_turn),
                )
                turn_anchor = cursor.fetchone()[0]
                return current_turn, branch_id, turn_anchor

    def _get_next_turn_number(self, branch_id: str) -> int:
        """Get the next turn number for a specific branch.

        Args:
            branch_id: The branch ID to get the next turn number for.

        Returns:
            The next available turn number for the specified branch.
        """
        with self._locked_connection() as conn:
            with closing(conn.cursor()) as cursor:
                cursor.execute(
                    """
                    SELECT COALESCE(MAX(user_turn_number), 0)
                    FROM message_structure
                    WHERE session_id = ? AND branch_id = ?
                """,
                    (self.session_id, branch_id),
                )
                result = cursor.fetchone()
                max_turn = result[0] if result else 0
                return max_turn + 1

    def _get_next_branch_turn_number(self, branch_id: str) -> int:
        """Get the next branch turn number for a specific branch.

        Args:
            branch_id: The branch ID to get the next branch turn number for.

        Returns:
            The next available branch turn number for the specified branch.
        """
        with self._locked_connection() as conn:
            with closing(conn.cursor()) as cursor:
                cursor.execute(
                    """
                    SELECT COALESCE(MAX(branch_turn_number), 0)
                    FROM message_structure
                    WHERE session_id = ? AND branch_id = ?
                """,
                    (self.session_id, branch_id),
                )
                result = cursor.fetchone()
                max_turn = result[0] if result else 0
                return max_turn + 1

    def _get_current_turn_number(self) -> int:
        """Get the current turn number for the current branch.

        Returns:
            The current turn number for the active branch.
        """
        with self._locked_connection() as conn:
            branch_id = self._resolve_read_branch(conn, None)
            with closing(conn.cursor()) as cursor:
                cursor.execute(
                    """
                    SELECT COALESCE(MAX(user_turn_number), 0)
                    FROM message_structure
                    WHERE session_id = ? AND branch_id = ?
                    """,
                    (self.session_id, branch_id),
                )
                result = cursor.fetchone()
                return result[0] if result else 0

    async def _add_structure_metadata(self, items: list[TResponseInputItem]) -> None:
        """Extract structure metadata with branch-aware turn tracking.

        This method:
        - Assigns turn numbers per branch (not globally)
        - Assigns explicit sequence numbers for precise ordering
        - Links messages to their database IDs for structure tracking
        - Handles multiple user messages in a single batch correctly

        Args:
            items: The items to add to the session
        """

        def _add_structure_sync():
            """Synchronous helper to add structure metadata to database."""
            with self._write_connection() as conn:
                self._insert_structure_metadata(conn, items)
                conn.commit()

        try:
            await _await_mutation(asyncio.to_thread(_add_structure_sync))
        except Exception as exc:
            log_model_and_tool_action_error(
                self._logger,
                "Failed to add session structure metadata",
                exc,
            )
            # Try to clean up any orphaned messages to maintain consistency.
            try:
                await self._cleanup_orphaned_messages()
            except Exception as cleanup_exc:
                log_model_and_tool_action_error(
                    self._logger, "Failed to cleanup orphaned session messages", cleanup_exc
                )
            raise

    def _insert_structure_metadata(
        self,
        conn: sqlite3.Connection,
        items: list[TResponseInputItem],
        branch_id: str | None = None,
    ) -> None:
        target_branch = self._current_branch_id if branch_id is None else branch_id
        # Get the IDs of messages we just inserted, in order.
        with closing(conn.cursor()) as cursor:
            cursor.execute(
                f"SELECT id FROM {self.messages_table} "
                f"WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (self.session_id, len(items)),
            )
            message_ids = [row[0] for row in cursor.fetchall()]
            message_ids.reverse()

        if len(message_ids) != len(items):
            raise RuntimeError(
                "Failed to resolve inserted message IDs while writing structure metadata"
            )

        # Mixed planner statistics can make SQLite scan a different index for any of the maxima.
        # Check the current schema inside the write transaction so older files need no migration.
        usable_indexes = {
            row[1] for row in conn.execute("PRAGMA index_list(message_structure)") if not row[4]
        }
        branch_index, branch_index_sql = self._branch_turn_index
        if conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?", (branch_index,)
        ).fetchone() == (branch_index_sql,):
            usable_indexes.add(branch_index)

        def indexed_by(name: str) -> str:
            return f"INDEXED BY {name}" if name in usable_indexes else ""

        # Get current max sequence number (global).
        with closing(conn.cursor()) as cursor:
            cursor.execute(
                f"""
                SELECT COALESCE(MAX(sequence_number), 0)
                FROM message_structure {indexed_by("idx_structure_session_seq")}
                WHERE session_id = ?
            """,
                (self.session_id,),
            )
            seq_start = cursor.fetchone()[0]

        # Separate the maxima so SQLite can seek to the end of each turn index.
        with closing(conn.cursor()) as cursor:
            cursor.execute(
                f"""
                SELECT
                    (SELECT COALESCE(MAX(user_turn_number), 0)
                     FROM message_structure {indexed_by("idx_structure_turn")}
                     WHERE session_id = ? AND branch_id = ?),
                    (SELECT COALESCE(MAX(branch_turn_number), 0)
                     FROM message_structure {indexed_by(branch_index)}
                     WHERE session_id = ? AND branch_id = ? AND branch_turn_number IS NOT NULL)
            """,
                (self.session_id, target_branch, self.session_id, target_branch),
            )
            result = cursor.fetchone()
            current_turn = result[0] if result else 0
            current_branch_turn = result[1] if result else 0

        # Process items and assign turn numbers correctly.
        structure_data = []
        user_message_count = 0

        for i, (item, msg_id) in enumerate(zip(items, message_ids, strict=False)):
            msg_type = self._classify_message_type(item)
            tool_name = self._extract_tool_name(item)

            if self._is_user_message(item):
                user_message_count += 1
                item_turn = current_turn + user_message_count
                item_branch_turn = current_branch_turn + user_message_count
            else:
                item_turn = current_turn + user_message_count
                item_branch_turn = current_branch_turn + user_message_count

            structure_data.append(
                (
                    self.session_id,
                    msg_id,
                    target_branch,
                    msg_type,
                    seq_start + i + 1,
                    item_turn,
                    item_branch_turn,
                    tool_name,
                )
            )

        with closing(conn.cursor()) as cursor:
            cursor.executemany(
                """
                INSERT INTO message_structure
                (session_id, message_id, branch_id, message_type, sequence_number,
                 user_turn_number, branch_turn_number, tool_name)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
                structure_data,
            )

    async def _cleanup_orphaned_messages(self) -> int:
        """Remove messages that exist in the configured message table but not in message_structure.

        This can happen for rows written by older or non-atomic structure metadata paths.
        `add_items()` writes message rows and structure metadata in a single transaction.
        """

        def _cleanup_sync():
            """Synchronous helper to cleanup orphaned messages."""
            with self._write_connection() as conn:
                deleted_count = self._cleanup_orphaned_messages_sync(conn)
                conn.commit()
                return deleted_count

        return await _await_mutation(asyncio.to_thread(_cleanup_sync))

    def _cleanup_orphaned_messages_sync(
        self, conn: sqlite3.Connection, *, message_id: int | None = None
    ) -> int:
        with closing(conn.cursor()) as cursor:
            if message_id is not None:
                cursor.execute(
                    f"""
                    DELETE FROM {self.messages_table}
                    WHERE id = ? AND session_id = ?
                    AND NOT EXISTS (
                        SELECT 1
                        FROM message_structure
                        WHERE session_id = ? AND message_id = ?
                    )
                    """,
                    (message_id, self.session_id, self.session_id, message_id),
                )
            else:
                cursor.execute(
                    f"""
                    DELETE FROM {self.messages_table}
                    WHERE session_id = ?
                    AND id NOT IN (
                        SELECT message_id
                        FROM message_structure ms
                        WHERE ms.session_id = ?
                    )
                    """,
                    (self.session_id, self.session_id),
                )

            deleted_count = cursor.rowcount
            if deleted_count:
                self._logger.info("Cleaned up %s orphaned messages", deleted_count)
            return deleted_count

    def _classify_message_type(self, item: TResponseInputItem) -> str:
        """Classify the type of a message item.

        Args:
            item: The message item to classify.

        Returns:
            String representing the message type (user, assistant, etc.).
        """
        if isinstance(item, dict):
            if item.get("role") == "user":
                return "user"
            elif item.get("role") == "assistant":
                return "assistant"
            elif item.get("type"):
                return str(item.get("type"))
        return "other"

    def _extract_tool_name(self, item: TResponseInputItem) -> str | None:
        """Extract tool name if this is a tool call/output.

        Args:
            item: The message item to extract tool name from.

        Returns:
            Tool name if item is a tool call, None otherwise.
        """
        if isinstance(item, dict):
            item_type = item.get("type")

            # For MCP tools, try to extract from server_label if available
            if item_type in {"mcp_call", "mcp_approval_request"} and "server_label" in item:
                server_label = item.get("server_label")
                tool_name = item.get("name")
                if tool_name and server_label:
                    return f"{server_label}.{tool_name}"
                elif server_label:
                    return str(server_label)
                elif tool_name:
                    return str(tool_name)

            # For tool types without a 'name' field, derive from the type
            elif item_type in {
                "computer_call",
                "file_search_call",
                "web_search_call",
                "code_interpreter_call",
                "shell_call",
                "apply_patch_call",
                "tool_search_call",
                "tool_search_output",
            }:
                if item_type in {"tool_search_call", "tool_search_output"}:
                    return "tool_search"
                return item_type

            # Most other tool calls have a 'name' field
            elif "name" in item:
                name = item.get("name")
                namespace = item.get("namespace")
                if name is not None:
                    name_str = str(name)
                    namespace_str = str(namespace) if namespace is not None else None
                    if is_reserved_synthetic_tool_namespace(name_str, namespace_str):
                        return name_str
                    qualified_name = tool_qualified_name(
                        name_str,
                        namespace_str,
                    )
                    return qualified_name or name_str
                return None

        return None

    def _is_user_message(self, item: TResponseInputItem) -> bool:
        """Check if this is a user message.

        Args:
            item: The message item to check.

        Returns:
            True if the item is a user message, False otherwise.
        """
        return isinstance(item, dict) and item.get("role") == "user"

    async def create_branch_from_turn(
        self, turn_number: int, branch_name: str | None = None
    ) -> str:
        """Create a new branch starting from a specific user message turn.

        Args:
            turn_number: The branch turn number of the user message to branch from
            branch_name: Optional name for the branch. Must not use a previously used branch ID.
                Auto-generated if None.

        Returns:
            The branch_id of the newly created branch

        Raises:
            ValueError: If turn doesn't exist, doesn't contain a user message, or
                `branch_name` is blank or has already been used in this session.
        """
        return await self._create_branch(lambda conn, branch_id: turn_number, branch_name)

    async def _create_branch(
        self, resolve_turn: Callable[[sqlite3.Connection, str], int], branch_name: str | None
    ) -> str:
        if branch_name is not None and not branch_name.strip():
            raise ValueError("Branch name cannot be empty")

        async def _create_and_switch() -> tuple[str, Any, str, int]:
            # Copying the branch is the first durable side effect. Keep the
            # generation-guarded pointer update in the same completion-owned task.
            (
                resolved_name,
                turn_content,
                source_branch_id,
                generation,
                turn_number,
            ) = await self._copy_messages_to_new_branch(branch_name, resolve_turn)
            await asyncio.to_thread(
                self._commit_branch_pointer,
                resolved_name,
                generation,
            )
            return resolved_name, turn_content, source_branch_id, turn_number

        resolved_branch_name, turn_content, source_branch_id, turn_number = await _await_mutation(
            _create_and_switch()
        )

        if _debug.DONT_LOG_MODEL_DATA:
            self._logger.debug(
                "Created branch '%s' from turn %s in '%s'",
                resolved_branch_name,
                turn_number,
                source_branch_id,
            )
        else:
            self._logger.debug(
                "Created branch '%s' from turn %s ('%s') in '%s'",
                resolved_branch_name,
                turn_number,
                turn_content,
                source_branch_id,
            )
        return resolved_branch_name

    async def create_branch_from_content(
        self, search_term: str, branch_name: str | None = None
    ) -> str:
        """Create branch from the first user turn matching the search term.

        Args:
            search_term: Text to search for in user messages.
            branch_name: Optional name for the branch. Must not use a previously used branch ID.
                Auto-generated if None.

        Returns:
            The branch_id of the newly created branch.

        Raises:
            ValueError: If no matching turns are found or `branch_name` is blank or has
                already been used in this session.
        """

        def _resolve_turn(conn: sqlite3.Connection, branch_id: str) -> int:
            matches = self._find_turns_by_content(conn, branch_id, search_term, first_only=True)
            if not matches:
                raise ValueError(f"No user turns found containing '{search_term}'")
            return cast(int, matches[0]["turn"])

        return await self._create_branch(_resolve_turn, branch_name)

    async def switch_to_branch(self, branch_id: str) -> None:
        """Switch to a different branch.

        Args:
            branch_id: The branch to switch to.

        Raises:
            ValueError: If the branch doesn't exist.
        """

        # Validate branch exists
        def _validate_branch() -> int:
            """Validate the branch and return its current durable clear generation."""
            with self._write_connection() as conn:
                self._ensure_session_clear_generations_table(conn)
                with closing(conn.cursor()) as cursor:
                    self._require_active_branch(conn, branch_id)
                    generation = cast(
                        int,
                        cursor.execute(
                            """
                            SELECT generation FROM session_clear_generations
                            WHERE session_id = ?
                            """,
                            (self.session_id,),
                        ).fetchone()[0],
                    )
                conn.commit()
                return generation

        generation = await _await_mutation(asyncio.to_thread(_validate_branch))

        old_branch = self._current_branch_id
        # Update the pointer under the lock; a no-op if a clear_session has
        # committed since `generation` was captured (its reset to 'main' wins).
        switched = await _await_mutation(
            asyncio.to_thread(self._commit_branch_pointer, branch_id, generation)
        )
        if switched:
            self._logger.info("Switched from branch '%s' to '%s'", old_branch, branch_id)

    async def delete_branch(self, branch_id: str, force: bool = False) -> None:
        """Delete a branch and all its associated data.

        The branch ID remains reserved and cannot be reused in this session.

        Args:
            branch_id: The branch to delete.
            force: If True, allows deleting the current branch (will switch to 'main').

        Raises:
            ValueError: If branch doesn't exist, is 'main', or is current branch without force.
        """
        if not branch_id or not branch_id.strip():
            raise ValueError("Branch ID cannot be empty")

        # Protect main branch
        if branch_id == "main":
            raise ValueError("Cannot delete the 'main' branch")

        def _delete_sync():
            """Synchronous helper to delete branch and associated data."""
            with self._write_connection() as conn:
                if branch_id == self._current_branch_id and not force:
                    raise ValueError(
                        f"Cannot delete current branch '{branch_id}'. "
                        "Use force=True or switch branches first"
                    )
                with closing(conn.cursor()) as cursor:
                    self._require_active_branch(conn, branch_id)
                    cursor.execute(
                        """
                        UPDATE branch_reservations SET is_empty = 0
                        WHERE session_id = ? AND branch_id = ?
                        """,
                        (self.session_id, branch_id),
                    )

                    # Delete from turn_usage first (foreign key constraint)
                    cursor.execute(
                        """
                        DELETE FROM turn_usage
                        WHERE session_id = ? AND branch_id = ?
                    """,
                        (self.session_id, branch_id),
                    )

                    usage_deleted = cursor.rowcount

                    # Delete from message_structure
                    cursor.execute(
                        """
                        DELETE FROM message_structure
                        WHERE session_id = ? AND branch_id = ?
                    """,
                        (self.session_id, branch_id),
                    )

                    structure_deleted = cursor.rowcount

                    orphaned_messages_deleted = self._cleanup_orphaned_messages_sync(conn)

                conn.commit()
                if branch_id == self._current_branch_id:
                    self._branch_state = ("main", self._generation)

                return usage_deleted, structure_deleted, orphaned_messages_deleted

        usage_deleted, structure_deleted, orphaned_messages_deleted = await _await_mutation(
            # Earlier queued appends must settle before deletion, or their captured
            # branch target could recreate rows after this deletion commits.
            self._run_ordered_turn_operation(_delete_sync)
        )

        self._logger.info(
            "Deleted branch '%s': %s message entries, %s usage entries, %s orphaned messages",
            branch_id,
            structure_deleted,
            usage_deleted,
            orphaned_messages_deleted,
        )

    async def list_branches(self) -> list[dict[str, Any]]:
        """List all branches in this session.

        Returns:
            List of dicts with branch info containing:
                - 'branch_id': Branch identifier
                - 'message_count': Number of messages in branch
                - 'user_turns': Number of user turns in branch
                - 'is_current': Whether this is the current branch
                - 'created_at': When the branch was first created
        """

        def _list_branches_sync():
            """Synchronous helper to list all branches."""
            with self._locked_connection() as conn:
                current_branch_id = self._resolve_read_branch(conn, None)
                with closing(conn.cursor()) as cursor:
                    cursor.execute(
                        """
                        SELECT
                            br.branch_id,
                            COUNT(ms.id) as message_count,
                            COUNT(CASE WHEN ms.message_type = 'user' THEN 1 END) as user_turns,
                            br.active_since as created_at
                        FROM branch_reservations br
                        LEFT JOIN message_structure ms
                            ON ms.session_id = br.session_id AND ms.branch_id = br.branch_id
                        WHERE br.session_id = ? AND (
                            ms.id IS NOT NULL OR (
                                br.is_empty = 1 AND br.clear_generation = COALESCE((
                                    SELECT generation FROM session_clear_generations
                                    WHERE session_id = br.session_id
                                ), 0)
                            )
                        )
                        GROUP BY br.branch_id
                        ORDER BY created_at
                    """,
                        (self.session_id,),
                    )

                    branches = []
                    for row in cursor.fetchall():
                        branch_id, msg_count, user_turns, created_at = row
                        branches.append(
                            {
                                "branch_id": branch_id,
                                "message_count": msg_count,
                                "user_turns": user_turns,
                                "is_current": branch_id == current_branch_id,
                                "created_at": created_at,
                            }
                        )

                    return branches

        return await asyncio.to_thread(_list_branches_sync)

    def _require_active_branch(self, conn: sqlite3.Connection, branch_id: str) -> None:
        row = conn.execute(
            """
            SELECT 1 FROM branch_reservations br
            WHERE session_id = ? AND branch_id = ? AND (
                EXISTS (
                    SELECT 1 FROM message_structure ms
                    WHERE ms.session_id = br.session_id AND ms.branch_id = br.branch_id
                ) OR (
                    is_empty = 1 AND clear_generation = COALESCE((
                        SELECT generation FROM session_clear_generations
                        WHERE session_id = br.session_id
                    ), 0)
                )
            )
            """,
            (self.session_id, branch_id),
        ).fetchone()
        if row is None:
            raise ValueError(f"Branch '{branch_id}' does not exist")

    def _init_branch_reservations(self, conn: sqlite3.Connection) -> None:
        """Keep populated history authoritative and record explicit emptiness separately."""
        columns = {row[1] for row in conn.execute("PRAGMA table_info(branch_reservations)")}
        if "is_empty" in columns:
            return
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        # A concurrent opener may have finished initialization while this one waited.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(branch_reservations)")}
        if "is_empty" in columns:
            return
        self._ensure_session_clear_generations_table(conn)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS branch_reservations (
                session_id TEXT NOT NULL,
                branch_id TEXT NOT NULL,
                PRIMARY KEY (session_id, branch_id)
            )
        """)
        had_active_since = "active_since" in columns
        if not had_active_since:
            conn.execute("ALTER TABLE branch_reservations ADD COLUMN active_since TIMESTAMP")
        conn.execute(
            "ALTER TABLE branch_reservations ADD COLUMN clear_generation INTEGER NOT NULL DEFAULT 0"
        )
        conn.execute(
            "ALTER TABLE branch_reservations ADD COLUMN is_empty INTEGER NOT NULL DEFAULT 0"
        )
        conn.execute("""
            INSERT OR IGNORE INTO branch_reservations (session_id, branch_id)
            SELECT DISTINCT session_id, branch_id FROM message_structure
        """)
        # A non-null prototype timestamp records an explicitly active branch.
        if had_active_since:
            conn.execute("""
                UPDATE branch_reservations SET is_empty = 1
                WHERE active_since IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM message_structure ms
                    WHERE ms.session_id = branch_reservations.session_id
                    AND ms.branch_id = branch_reservations.branch_id
                )
            """)
        # Preserve populated legacy birth times without reviving NULL-only reservations.
        conn.execute("""
            UPDATE branch_reservations SET
                active_since = COALESCE(active_since, (
                    SELECT MIN(created_at) FROM message_structure ms
                    WHERE ms.session_id = branch_reservations.session_id
                    AND ms.branch_id = branch_reservations.branch_id
                )),
                clear_generation = COALESCE((
                    SELECT generation FROM session_clear_generations sg
                    WHERE sg.session_id = branch_reservations.session_id
                ), 0)
        """)

        # Older writers cannot retire our empty marker themselves. Retire it on their
        # first actual insert, so a subsequent older delete cannot revive an empty branch.
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS branch_reservations_record_fill
            AFTER INSERT ON message_structure
            BEGIN
                INSERT INTO branch_reservations
                    (session_id, branch_id, active_since, clear_generation, is_empty)
                VALUES (
                    NEW.session_id, NEW.branch_id, NEW.created_at,
                    COALESCE((SELECT generation FROM session_clear_generations
                              WHERE session_id = NEW.session_id), 0),
                    0
                )
                ON CONFLICT (session_id, branch_id) DO UPDATE SET
                    active_since = CASE
                        WHEN clear_generation = excluded.clear_generation
                        THEN COALESCE(active_since, excluded.active_since)
                        ELSE excluded.active_since
                    END,
                    clear_generation = excluded.clear_generation,
                    is_empty = 0
                WHERE is_empty = 1 OR active_since IS NULL
                    OR clear_generation != excluded.clear_generation;
            END
        """)

    def _ensure_session_clear_generations_table(self, conn: sqlite3.Connection) -> None:
        """Create and initialize the durable clear generation for this session."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS session_clear_generations (
                session_id TEXT PRIMARY KEY,
                generation INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute(
            """
            INSERT OR IGNORE INTO session_clear_generations (session_id, generation)
            VALUES (?, 0)
            """,
            (self.session_id,),
        )

    def _refresh_branch_after_external_clear(
        self,
        conn: sqlite3.Connection,
        *,
        initialize: bool = True,
    ) -> None:
        """Reset a stale branch pointer after another session instance clears history."""
        if initialize:
            self._ensure_session_clear_generations_table(conn)
        else:
            table_exists = conn.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'session_clear_generations'
                """
            ).fetchone()
            if table_exists is None:
                return

        row = conn.execute(
            """
            SELECT generation FROM session_clear_generations
            WHERE session_id = ?
            """,
            (self.session_id,),
        ).fetchone()
        generation = row[0] if row is not None else 0
        if generation != self._generation:
            self._branch_state = ("main", generation)

    def _resolve_read_branch(
        self,
        conn: sqlite3.Connection,
        branch_id: str | None,
    ) -> str:
        """Resolve an implicit branch after synchronizing an external clear."""
        if branch_id is not None:
            return branch_id
        self._refresh_branch_after_external_clear(conn, initialize=False)
        return self._current_branch_id

    def _reserve_branch_id(
        self, cursor: sqlite3.Cursor, new_branch_id: str | None, from_turn_number: int
    ) -> str:
        """Reserve and return a new branch ID for this session."""
        if new_branch_id is not None:
            cursor.execute(
                """
                INSERT OR IGNORE INTO branch_reservations
                    (session_id, branch_id, active_since, clear_generation, is_empty)
                VALUES (?, ?, CURRENT_TIMESTAMP, ?, 1)
                """,
                (self.session_id, new_branch_id, self._generation),
            )
            if cursor.rowcount == 0:
                raise ValueError(
                    f"Branch ID '{new_branch_id}' has already been used. Choose a new branch ID."
                )
            return new_branch_id

        base_branch_id = f"branch_from_turn_{from_turn_number}_{int(time.time())}"
        branch_id = base_branch_id
        suffix = 1
        while True:
            cursor.execute(
                """
                INSERT OR IGNORE INTO branch_reservations
                    (session_id, branch_id, active_since, clear_generation, is_empty)
                VALUES (?, ?, CURRENT_TIMESTAMP, ?, 1)
                """,
                (self.session_id, branch_id, self._generation),
            )
            if cursor.rowcount == 1:
                return branch_id
            suffix += 1
            branch_id = f"{base_branch_id}_{suffix}"

    async def _copy_messages_to_new_branch(
        self, new_branch_id: str | None, resolve_turn: Callable[[sqlite3.Connection, str], int]
    ) -> tuple[str, Any, str, int, int]:
        """Copy messages before the branch point to the new branch.

        Args:
            new_branch_id: The ID of the new branch, or None to generate an unused ID.
            resolve_turn: Resolve the branch point in the same transaction as the copy.
        Returns:
            The new branch ID, source preview, source branch, generation, and matched turn.

        Raises:
            ValueError: If `new_branch_id` has already been used in this session.
        """

        def _copy_sync() -> tuple[str, Any, str, int, int]:
            """Synchronous helper to copy messages to new branch."""
            with self._write_connection() as conn:
                # Acquire SQLite's write reservation before checking the branch ID so
                # sessions in other processes cannot pass the same check concurrently.
                conn.execute("BEGIN IMMEDIATE")
                self._refresh_branch_after_external_clear(conn)
                source_branch_id, generation = self._branch_state
                from_turn_number = resolve_turn(conn, source_branch_id)
                with closing(conn.cursor()) as cursor:
                    cursor.execute(
                        f"""
                        SELECT am.message_data
                        FROM message_structure ms
                        JOIN {self.messages_table} am ON ms.message_id = am.id
                        WHERE ms.session_id = ? AND ms.branch_id = ?
                        AND ms.branch_turn_number = ? AND ms.message_type = 'user'
                        """,
                        (self.session_id, source_branch_id, from_turn_number),
                    )
                    result = cursor.fetchone()
                    if result is None:
                        raise ValueError(
                            f"Turn {from_turn_number} does not contain a user message "
                            f"in branch '{source_branch_id}'"
                        )

                    try:
                        content = json.loads(result[0]).get("content", "")
                        turn_content = content[:50] + "..." if len(content) > 50 else content
                    except Exception:
                        turn_content = "Unable to parse content"

                    branch_id = self._reserve_branch_id(cursor, new_branch_id, from_turn_number)

                    # Get all messages before the branch point
                    cursor.execute(
                        """
                        SELECT
                            ms.message_id,
                            ms.message_type,
                            ms.sequence_number,
                            ms.user_turn_number,
                            ms.branch_turn_number,
                            ms.tool_name
                        FROM message_structure ms
                        WHERE ms.session_id = ? AND ms.branch_id = ?
                        AND ms.branch_turn_number < ?
                        ORDER BY ms.sequence_number
                    """,
                        (self.session_id, source_branch_id, from_turn_number),
                    )

                    messages_to_copy = cursor.fetchall()

                    if messages_to_copy:
                        # Get the max sequence number for the new inserts
                        cursor.execute(
                            """
                            SELECT COALESCE(MAX(sequence_number), 0)
                            FROM message_structure
                            WHERE session_id = ?
                        """,
                            (self.session_id,),
                        )

                        seq_start = cursor.fetchone()[0]

                        # Insert copied messages with new branch_id
                        new_structure_data = []
                        for i, (
                            msg_id,
                            msg_type,
                            _,
                            user_turn,
                            branch_turn,
                            tool_name,
                        ) in enumerate(messages_to_copy):
                            new_structure_data.append(
                                (
                                    self.session_id,
                                    msg_id,  # Same message_id (sharing the actual message data)
                                    branch_id,
                                    msg_type,
                                    seq_start + i + 1,  # New sequence number
                                    user_turn,  # Keep same global turn number
                                    branch_turn,  # Keep same branch turn number
                                    tool_name,
                                )
                            )

                        cursor.executemany(
                            """
                            INSERT INTO message_structure
                            (session_id, message_id, branch_id, message_type, sequence_number,
                             user_turn_number, branch_turn_number, tool_name)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                            new_structure_data,
                        )

                conn.commit()
                return branch_id, turn_content, source_branch_id, generation, from_turn_number

        return await asyncio.to_thread(_copy_sync)

    async def get_conversation_turns(self, branch_id: str | None = None) -> list[dict[str, Any]]:
        """Get user turns with content for easy browsing and branching decisions.

        Args:
            branch_id: Branch to get turns from (current branch if None).

        Returns:
            List of dicts with turn info containing:
                - 'turn': Branch turn number
                - 'content': User message content (truncated)
                - 'full_content': Full user message content
                - 'timestamp': When the turn was created
                - 'can_branch': Always True (all user messages can branch)
        """

        def _get_turns_sync():
            """Synchronous helper to get conversation turns."""
            with self._locked_connection() as conn:
                resolved_branch_id = self._resolve_read_branch(conn, branch_id)
                with closing(conn.cursor()) as cursor:
                    cursor.execute(
                        f"""
                        SELECT
                            ms.branch_turn_number,
                            am.message_data,
                            ms.created_at
                        FROM message_structure ms
                        JOIN {self.messages_table} am ON ms.message_id = am.id
                        WHERE ms.session_id = ? AND ms.branch_id = ?
                        AND ms.message_type = 'user'
                        ORDER BY ms.branch_turn_number
                    """,
                        (self.session_id, resolved_branch_id),
                    )

                    turns = []
                    for row in cursor.fetchall():
                        turn_num, message_data, created_at = row
                        try:
                            content = json.loads(message_data).get("content", "")
                            turns.append(
                                {
                                    "turn": turn_num,
                                    "content": _content_preview(content, 100),
                                    "full_content": content,
                                    "timestamp": created_at,
                                    "can_branch": True,
                                }
                            )
                        except (json.JSONDecodeError, AttributeError):
                            continue

                    return turns

        return await asyncio.to_thread(_get_turns_sync)

    async def find_turns_by_content(
        self, search_term: str, branch_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Find user turns containing specific content.

        Args:
            search_term: Text to search for in user messages.
            branch_id: Branch to search in (current branch if None).

        Returns:
            List of matching turns with same format as get_conversation_turns().
        """

        def _search_sync():
            with self._locked_connection() as conn:
                resolved_branch_id = self._resolve_read_branch(conn, branch_id)
                return self._find_turns_by_content(conn, resolved_branch_id, search_term)

        return await asyncio.to_thread(_search_sync)

    def _find_turns_by_content(
        self,
        conn: sqlite3.Connection,
        branch_id: str,
        search_term: str,
        *,
        first_only: bool = False,
    ) -> list[dict[str, Any]]:
        encoded_term = json.dumps(search_term)[1:-1]
        for char in ("\\", "%", "_"):
            encoded_term = encoded_term.replace(char, "\\" + char)
        # Preserve SQLite LIKE's ASCII-only case-insensitive matching.
        search_pattern = re.compile(re.escape(search_term), re.IGNORECASE | re.ASCII)
        with closing(conn.cursor()) as cursor:
            cursor.execute(
                f"""
                SELECT
                    ms.branch_turn_number,
                    am.message_data,
                    ms.created_at
                FROM message_structure ms
                JOIN {self.messages_table} am ON ms.message_id = am.id
                WHERE ms.session_id = ? AND ms.branch_id = ?
                AND ms.message_type = 'user'
                AND am.message_data LIKE ? ESCAPE '\\'
                ORDER BY ms.branch_turn_number
            """,
                (self.session_id, branch_id, f"%{encoded_term}%"),
            )

            matches = []
            for row in cursor:
                turn_num, message_data, created_at = row
                try:
                    content = json.loads(message_data).get("content", "")
                    # An encoded match can start inside a literal JSON escape.
                    texts = (
                        [content]
                        if isinstance(content, str)
                        else [part.get("text", "") for part in content]
                    )
                    if not any(search_pattern.search(text) for text in texts):
                        continue
                    matches.append(
                        {
                            "turn": turn_num,
                            "content": _content_preview(content),
                            "full_content": content,
                            "timestamp": created_at,
                            "can_branch": True,
                        }
                    )
                    if first_only:
                        break
                except (json.JSONDecodeError, AttributeError):
                    continue

            return matches

    async def get_conversation_by_turns(
        self, branch_id: str | None = None
    ) -> dict[int, list[dict[str, str | None]]]:
        """Get conversation grouped by user turns for specified branch.

        Args:
            branch_id: Branch to get conversation from (current branch if None).

        Returns:
            Dictionary mapping turn numbers to lists of message metadata.
        """

        def _get_conversation_sync():
            """Synchronous helper to get conversation by turns."""
            with self._locked_connection() as conn:
                resolved_branch_id = self._resolve_read_branch(conn, branch_id)
                with closing(conn.cursor()) as cursor:
                    cursor.execute(
                        """
                        SELECT user_turn_number, message_type, tool_name
                        FROM message_structure
                        WHERE session_id = ? AND branch_id = ?
                        ORDER BY sequence_number
                    """,
                        (self.session_id, resolved_branch_id),
                    )

                    turns: dict[int, list[dict[str, str | None]]] = {}
                    for row in cursor.fetchall():
                        turn_num, msg_type, tool_name = row
                        if turn_num not in turns:
                            turns[turn_num] = []
                        turns[turn_num].append({"type": msg_type, "tool_name": tool_name})
                    return turns

        return await asyncio.to_thread(_get_conversation_sync)

    async def get_tool_usage(self, branch_id: str | None = None) -> list[tuple[str, int, int]]:
        """Get all tool usage by turn for specified branch.

        Args:
            branch_id: Branch to get tool usage from (current branch if None).

        Returns:
            List of tuples containing (tool_name, usage_count, turn_number).
        """

        def _get_tool_usage_sync():
            """Synchronous helper to get tool usage statistics."""
            with self._locked_connection() as conn:
                resolved_branch_id = self._resolve_read_branch(conn, branch_id)
                with closing(conn.cursor()) as cursor:
                    cursor.execute(
                        """
                        SELECT tool_name, SUM(usage_count), user_turn_number
                        FROM (
                            SELECT COALESCE(
                                tool_name,
                                CASE WHEN message_type IN ('shell_call', 'apply_patch_call')
                                    THEN message_type END
                            ) AS tool_name, 1 AS usage_count, user_turn_number
                            FROM message_structure
                            WHERE session_id = ? AND branch_id = ? AND message_type IN (
                                'tool_call', 'function_call', 'computer_call', 'file_search_call',
                                'web_search_call', 'code_interpreter_call', 'tool_search_call',
                                'custom_tool_call', 'mcp_call', 'mcp_approval_request',
                                'shell_call', 'apply_patch_call'
                            )

                            UNION ALL

                            SELECT ms.tool_name, 1 AS usage_count, ms.user_turn_number
                            FROM message_structure ms
                            WHERE ms.session_id = ? AND ms.branch_id = ?
                              AND ms.message_type = 'tool_search_output'
                              AND NOT EXISTS (
                                  SELECT 1
                                  FROM message_structure calls
                                  WHERE calls.session_id = ms.session_id
                                    AND calls.branch_id = ms.branch_id
                                    AND calls.user_turn_number = ms.user_turn_number
                                    AND calls.tool_name = ms.tool_name
                                    AND calls.message_type = 'tool_search_call'
                              )
                        )
                        GROUP BY tool_name, user_turn_number
                        ORDER BY user_turn_number
                    """,
                        (
                            self.session_id,
                            resolved_branch_id,
                            self.session_id,
                            resolved_branch_id,
                        ),
                    )
                    return cursor.fetchall()

        return await asyncio.to_thread(_get_tool_usage_sync)

    async def get_session_usage(self, branch_id: str | None = None) -> dict[str, int] | None:
        """Get cumulative usage for session or specific branch.

        Args:
            branch_id: If provided, only get usage for that branch. If None, get all branches.

        Returns:
            Dictionary with usage statistics or None if no usage data found.
        """

        def _get_usage_sync():
            """Synchronous helper to get session usage data."""
            with self._locked_connection() as conn:
                if branch_id:
                    # Branch-specific usage
                    query = """
                        SELECT
                            SUM(requests) as total_requests,
                            SUM(input_tokens) as total_input_tokens,
                            SUM(output_tokens) as total_output_tokens,
                            SUM(total_tokens) as total_total_tokens,
                            COUNT(*) as total_turns
                        FROM turn_usage
                        WHERE session_id = ? AND branch_id = ?
                    """
                    params: tuple[str, ...] = (self.session_id, branch_id)
                else:
                    # All branches
                    query = """
                        SELECT
                            SUM(requests) as total_requests,
                            SUM(input_tokens) as total_input_tokens,
                            SUM(output_tokens) as total_output_tokens,
                            SUM(total_tokens) as total_total_tokens,
                            COUNT(*) as total_turns
                        FROM turn_usage
                        WHERE session_id = ?
                    """
                    params = (self.session_id,)

                with closing(conn.cursor()) as cursor:
                    cursor.execute(query, params)
                    row = cursor.fetchone()

                    if row and row[0] is not None:
                        return {
                            "requests": row[0] or 0,
                            "input_tokens": row[1] or 0,
                            "output_tokens": row[2] or 0,
                            "total_tokens": row[3] or 0,
                            "total_turns": row[4] or 0,
                        }
                    return None

        result = await asyncio.to_thread(_get_usage_sync)

        return cast(dict[str, int] | None, result)

    async def get_turn_usage(
        self,
        user_turn_number: int | None = None,
        branch_id: str | None = None,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """Get usage statistics by turn with full JSON token details.

        Args:
            user_turn_number: Specific turn to get usage for. If None, returns all turns.
            branch_id: Branch to get usage from (current branch if None).

        Returns:
            Dictionary with usage data for specific turn, or list of dictionaries for all turns.
        """

        def _get_turn_usage_sync():
            """Synchronous helper to get turn usage statistics."""
            with self._locked_connection() as conn:
                resolved_branch_id = self._resolve_read_branch(conn, branch_id)
                if user_turn_number is not None:
                    query = """
                        SELECT requests, input_tokens, output_tokens, total_tokens,
                               input_tokens_details, output_tokens_details
                        FROM turn_usage
                        WHERE session_id = ? AND branch_id = ? AND user_turn_number = ?
                    """

                    with closing(conn.cursor()) as cursor:
                        cursor.execute(
                            query,
                            (self.session_id, resolved_branch_id, user_turn_number),
                        )
                        row = cursor.fetchone()

                        if row:
                            # Parse JSON details if present
                            input_details = None
                            output_details = None

                            if row[4]:  # input_tokens_details
                                try:
                                    input_details = json.loads(row[4])
                                except json.JSONDecodeError:
                                    pass

                            if row[5]:  # output_tokens_details
                                try:
                                    output_details = json.loads(row[5])
                                except json.JSONDecodeError:
                                    pass

                            return {
                                "requests": row[0],
                                "input_tokens": row[1],
                                "output_tokens": row[2],
                                "total_tokens": row[3],
                                "input_tokens_details": input_details,
                                "output_tokens_details": output_details,
                            }
                        return {}

                query = """
                    SELECT user_turn_number, requests, input_tokens, output_tokens,
                           total_tokens, input_tokens_details, output_tokens_details
                    FROM turn_usage
                    WHERE session_id = ? AND branch_id = ?
                    ORDER BY user_turn_number
                """

                with closing(conn.cursor()) as cursor:
                    cursor.execute(query, (self.session_id, resolved_branch_id))
                    results = []
                    for row in cursor.fetchall():
                        # Parse JSON details if present
                        input_details = None
                        output_details = None

                        if row[5]:  # input_tokens_details
                            try:
                                input_details = json.loads(row[5])
                            except json.JSONDecodeError:
                                pass

                        if row[6]:  # output_tokens_details
                            try:
                                output_details = json.loads(row[6])
                            except json.JSONDecodeError:
                                pass

                        results.append(
                            {
                                "user_turn_number": row[0],
                                "requests": row[1],
                                "input_tokens": row[2],
                                "output_tokens": row[3],
                                "total_tokens": row[4],
                                "input_tokens_details": input_details,
                                "output_tokens_details": output_details,
                            }
                        )
                    return results

        result = await asyncio.to_thread(_get_turn_usage_sync)

        return cast(list[dict[str, Any]] | dict[str, Any], result)

    async def _update_turn_usage_internal(
        self,
        user_turn_number: int,
        usage_data: Usage,
        branch_id: str | None = None,
        turn_anchor: int | None = None,
    ) -> None:
        """Internal method to update usage for a specific turn with full JSON details.

        Args:
            user_turn_number: The turn number to update usage for.
            usage_data: The usage data to store.
            branch_id: The branch the turn was read from. Defaults to the current
                branch when not provided.
            turn_anchor: The id of the turn's first ``message_structure`` row,
                captured when the turn was read. The write is skipped unless that
                exact row still exists for the given branch/turn, so usage is
                never recorded against a turn that was removed — even if a new
                turn reused the same numeric id. Because the check is scoped to
                this branch/turn, unrelated removals (e.g. delete_branch on
                another branch) do not drop this write. ``None`` means the branch
                had no turn when it was read or a session clear invalidated the
                pending capture, so the write is skipped.
        """

        target_branch = branch_id if branch_id is not None else self._current_branch_id

        if turn_anchor is None:
            # A missing anchor means there is no captured turn or a session clear
            # invalidated the capture; neither case can safely receive usage.
            self._logger.debug("Skipping usage store: no current turn on branch %r", target_branch)
            return

        def _update_sync():
            """Synchronous helper to update turn usage data."""
            with self._write_connection() as conn:
                # Serialize token details as JSON
                input_details_json = None
                output_details_json = None

                if hasattr(usage_data, "input_tokens_details") and usage_data.input_tokens_details:
                    try:
                        details = usage_data.input_tokens_details
                        input_details_json = json.dumps(
                            details.model_dump(include=set(type(details).model_fields))
                        )
                    except (TypeError, ValueError) as e:
                        log_model_action_warning(
                            self._logger, "Failed to serialize input token details", e
                        )
                        input_details_json = None

                if (
                    hasattr(usage_data, "output_tokens_details")
                    and usage_data.output_tokens_details
                ):
                    try:
                        output_details_json = json.dumps(usage_data.output_tokens_details.__dict__)
                    except (TypeError, ValueError) as e:
                        log_model_action_warning(
                            self._logger, "Failed to serialize output token details", e
                        )
                        output_details_json = None

                with closing(conn.cursor()) as cursor:
                    cursor.execute(
                        """
                        INSERT OR REPLACE INTO turn_usage
                        (session_id, branch_id, user_turn_number, requests, input_tokens, output_tokens,
                         total_tokens, input_tokens_details, output_tokens_details)
                        SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?
                        WHERE EXISTS (
                            SELECT 1 FROM message_structure
                            WHERE session_id = ? AND branch_id = ?
                            AND user_turn_number = ? AND id = ?
                        )
                    """,  # noqa: E501
                        (
                            self.session_id,
                            target_branch,
                            user_turn_number,
                            usage_data.requests or 0,
                            usage_data.input_tokens or 0,
                            usage_data.output_tokens or 0,
                            usage_data.total_tokens or 0,
                            input_details_json,
                            output_details_json,
                            self.session_id,
                            target_branch,
                            user_turn_number,
                            turn_anchor,
                        ),
                    )
                    conn.commit()

        await _await_mutation(asyncio.to_thread(_update_sync))
