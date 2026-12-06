"""Read and import completed v0 SQLite conversations without modifying their source."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, get_args

from openai_agents.codex._threads import run_sync
from openai_agents.codex.errors import RunError
from openai_agents.codex.result import ConversationState
from openai_agents.codex.store import _validate_id

if TYPE_CHECKING:
    from openai_agents.codex.agent import Agent
    from openai_agents.codex.environment import Environment
    from openai_agents.codex.provider import ModelProvider
    from openai_agents.codex.sqlite import SQLiteSessionStorage

__all__ = ["SQLiteHistory"]

_SQLiteSourceVersion = Literal["0.26.0", "0.26.1", "0.26.2"]
_SOURCE_VERSIONS = get_args(_SQLiteSourceVersion)
_DEFAULT_MAX_BYTES = 8 * 1024 * 1024
_DEFAULT_MAX_ITEMS = 2048
_MAX_BYTES = 64 * 1024 * 1024
_MAX_ITEMS = 100_000
_STRING_END = re.compile(r'["\\]')
_Turn = list[dict[str, Any]]
_Approve = Callable[[_Turn], Awaitable[bool]]
_UNSUPPORTED = (
    "Unsupported SQLite history. Resume it in its original v0 runtime with current policies; "
    "pending approvals, opaque records and non-text history cannot be imported. "
    "SQLite messages do not contain the RunState approval, identity and policy bindings."
)


def _unsupported() -> RunError:
    return RunError(_UNSUPPORTED, code="unsupported_history")


_SOURCE_SCHEMA = {
    ("table", "agent_sessions"): """CREATE TABLE agent_sessions (
        session_id TEXT PRIMARY KEY,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""",
    ("table", "agent_messages"): """CREATE TABLE agent_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        message_data TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (session_id) REFERENCES agent_sessions (session_id) ON DELETE CASCADE
    )""",
    ("index", "idx_agent_messages_session_id"): """CREATE INDEX idx_agent_messages_session_id
        ON agent_messages (session_id, id)""",
}


def _schema_sql(sql: str) -> tuple[str, ...]:
    # Preserve token boundaries: TEXT and the foreign declared type TE XT differ.
    # These exact released layouts have no quoted identifiers or string literals.
    tokens = [token.lower() for token in re.findall(r"\w+|[^\s\w]", sql, flags=re.ASCII)]
    if tokens[:2] in (["create", "table"], ["create", "index"]):
        if tokens[2:5] == ["if", "not", "exists"]:
            del tokens[2:5]
    if tokens[-1:] == [";"]:
        tokens.pop()
    return tuple(tokens)


def _check_source_schema(db: sqlite3.Connection, byte_length: str) -> None:
    """Recognize the default writer's keys, types, collation and row ordering."""
    selection = "FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' LIMIT 4"
    sizes = list(
        db.execute(f"SELECT {byte_length.format('name')}, {byte_length.format('sql')} {selection}")
    )
    if len(sizes) > len(_SOURCE_SCHEMA) or any(
        type(name) is not int or type(sql) is not int or not 0 < name <= 128 or not 0 < sql <= 4096
        for name, sql in sizes
    ):
        raise ValueError
    objects = {
        (kind, name): sql for kind, name, sql in db.execute(f"SELECT type, name, sql {selection}")
    }
    if not {("table", "agent_sessions"), ("table", "agent_messages")} <= objects.keys():
        raise ValueError
    for key, sql in objects.items():
        if key not in _SOURCE_SCHEMA or _schema_sql(sql) != _schema_sql(_SOURCE_SCHEMA[key]):
            raise ValueError
    # The optional lookup index affects performance, not the selected rows or their order.
    # Extra tables, views and triggers include AdvancedSQLiteSession branch metadata.


def _separate_destination(destination: Path, source: Path | None) -> None:
    """Inspect existing storage without creating a database, lock directory or sidecars."""
    destination = destination.resolve()
    if source is not None:
        source = source.resolve(strict=True)
        if source == destination or (
            destination.exists() and os.path.samefile(source, destination)
        ):
            raise ValueError("Source and destination must be separate SQLite files")
    if not destination.exists():
        return
    if any(
        destination.with_name(destination.name + suffix).exists()
        for suffix in ("-wal", "-shm", "-journal")
    ):
        raise ValueError("Import into a separate, closed SQLite destination")
    invalid = False
    try:
        with closing(
            sqlite3.connect(destination.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            for (name,) in db.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
                "AND name NOT GLOB 'sqlite_*'"
            ):
                # Exports intentionally carry no source path. Recognize legacy stores,
                # including configured Classic table names, before native storage writes.
                if name in ("agent_sessions", "agent_messages", "message_structure"):
                    invalid = True
                    break
                columns = {
                    row[0] for row in db.execute("SELECT name FROM pragma_table_info(?)", (name,))
                }
                if {"id", "session_id", "message_data"} <= columns:
                    invalid = True
                    break
    except sqlite3.DatabaseError:
        invalid = True
    if invalid:
        raise ValueError("Source and destination must be separate SQLite files")


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _constant(_value: str) -> Any:
    raise ValueError("Non-finite JSON")


def _json(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_object, parse_constant=_constant)


def _limits(max_bytes: int, max_items: int) -> None:
    if type(max_bytes) is not int or not 0 < max_bytes <= _MAX_BYTES:
        raise ValueError("max_bytes must be a positive integer no greater than 64 MiB")
    if type(max_items) is not int or not 0 < max_items <= _MAX_ITEMS:
        raise ValueError("max_items must be a positive integer no greater than 100000")


def _export_preflight(data: str, max_bytes: int, max_items: int) -> None:
    """Bound JSON acquisition; the existing decoder still owns JSON and object validation."""
    if not isinstance(data, str):
        raise ValueError
    size = 0
    if len(data) > max_bytes:
        size = max_bytes + 1
    else:
        for offset in range(0, len(data), 8192):
            size += len(data[offset : offset + 8192].encode("utf-8"))
            if size > max_bytes:
                break
    if size > max_bytes:
        raise RunError(
            "SQLite export exceeds max_bytes or max_items", code="history_import_too_large"
        )
    stack: list[str] = []
    keys: set[str] = set()
    key = ""
    previous = ""
    turns_depth = 0
    turns = items = 0
    offset = 0
    while offset < len(data):
        char = data[offset]
        if char in " \t\r\n":
            offset += 1
            continue
        # Count every entry, including primitives, before decoding its value.
        if turns_depth and previous in ("[", ",") and char not in "]}":
            if len(stack) == turns_depth:
                turns += 1
            elif len(stack) == turns_depth + 1 and stack[-1] == "[":
                items += 1
            if turns > max_items or items > max_items:
                raise RunError(
                    "SQLite export exceeds max_bytes or max_items", code="history_import_too_large"
                )
        if char == '"':
            end = offset + 1
            while match := _STRING_END.search(data, end):
                if match.group() == '"':
                    end = match.end()
                    break
                end = match.end() + 1
            else:
                raise ValueError
            if len(stack) == 1 and previous in ("{", ","):
                # Only root member names need decoding; never decode message strings here.
                if end - offset > 128:
                    raise ValueError
                key = json.loads(data[offset:end])
                if key in keys or key not in ("version", "source_version", "session_id", "turns"):
                    raise ValueError
                keys.add(key)
            offset = end
        else:
            if char in "[{":
                if len(stack) == 1:
                    if char != "[" or key != "turns":
                        raise ValueError
                    turns_depth = 2
                stack.append(char)
                # Normalized exports need at most six container levels.
                if len(stack) > 16:
                    raise ValueError
            elif char in "]}":
                if not stack or stack.pop() != ("[" if char == "]" else "{"):
                    raise ValueError
                if len(stack) < turns_depth:
                    turns_depth = 0
            offset += 1
        previous = char


def _turns(items: list[Any]) -> list[_Turn]:
    """Normalize completed SQLite exchanges without inferring approval state."""
    turns: list[_Turn] = []
    turn: _Turn = []
    seen: set[str] = set()
    pending: set[str] = set()
    for raw in items:
        if not isinstance(raw, dict) or raw.get("status", "completed") != "completed":
            raise ValueError
        item = deepcopy(raw)
        kind, role = item.get("type"), item.get("role")
        if kind in (None, "message") and role in ("user", "assistant"):
            if item.keys() - {"type", "role", "content", "status", "id", "phase"}:
                raise ValueError
            if pending or (role == "assistant" and not turn):
                raise ValueError
            # An assistant message may precede a tool call in the same exchange.
            if (
                role == "user"
                and turn
                and (
                    turn[-1]["type"] == "function_call_output"
                    or turn[-1].get("role") == "assistant"
                )
            ):
                turns.append(turn)
                turn = []
            if item.get("phase") not in (None, "final_answer"):
                raise ValueError
            content = item.get("content")
            part_type = "input_text" if role == "user" else "output_text"
            if isinstance(content, str):
                content = [{"type": part_type, "text": content}]
            if not isinstance(content, list) or not content:
                raise ValueError
            # Classic also stores assistant input_text; normalize it to the native role's type.
            for part in content:
                if (
                    not isinstance(part, dict)
                    or part.keys() - {"type", "text", "annotations", "logprobs"}
                    or part.get("type") not in ("input_text", part_type)
                    or not isinstance(part.get("text"), str)
                    or part.get("annotations", []) != []
                    or part.get("logprobs", []) != []
                ):
                    raise ValueError
            # Codex ContentItem owns its wire shape, without Classic-only annotations.
            item["content"] = [{"type": part_type, "text": part["text"]} for part in content]
            item["type"] = "message"
        elif kind == "function_call" and turn:
            if item.keys() - {"type", "name", "call_id", "arguments", "id", "status"}:
                raise ValueError
            call_id, name = item.get("call_id"), item.get("name")
            if not isinstance(call_id, str) or not call_id.strip() or call_id in seen:
                raise ValueError
            if not isinstance(name, str) or not name.strip():
                raise ValueError
            arguments = _json(item["arguments"])
            if not isinstance(arguments, dict):
                raise ValueError
            json.dumps(arguments, allow_nan=False).encode()
            seen.add(call_id)
            pending.add(call_id)
        elif kind == "function_call_output" and turn:
            if item.keys() - {"type", "call_id", "output", "id", "status"}:
                raise ValueError
            if item.get("call_id") not in pending or not isinstance(item.get("output"), str):
                raise ValueError
            pending.remove(item["call_id"])
        else:
            raise ValueError
        if "id" in item and (not isinstance(item["id"], str) or not item["id"].strip()):
            raise ValueError
        item.pop("status", None)
        turn.append(item)
    if turn:
        # stop_on_first_tool completes a run without a final assistant message.
        if pending or (
            turn[-1]["type"] != "function_call_output" and turn[-1].get("role") != "assistant"
        ):
            raise ValueError
        turns.append(turn)
    return turns


class SQLiteHistory:
    """A private export of a named SQLite conversation from v0.26.0 through v0.26.2.

    Call read() with the source file, session name and explicit source_version.
    v0 SQLite records no SDK version, callbacks, permissions or credentials. The
    caller must verify the writer version and stop source writers before import.
    Only the default agent_sessions/agent_messages schema and complete text turns
    with paired direct function results are supported. No history window applies.

    export() contains sensitive text, arguments and results, but no executable
    approvals or live bindings. Keep it private. Import through Agent.import_sqlite
    into a separate native store. Keep the original file for rollback; importing
    neither deletes it nor grants permission to execute any historical action.
    """

    def __init__(self, session_id: str, turns: list[_Turn], *, source_version: str) -> None:
        self._session_id = session_id
        self._source_version = source_version
        self._turns = deepcopy(turns)
        self._max_bytes = _DEFAULT_MAX_BYTES
        self._max_items = _DEFAULT_MAX_ITEMS

    @classmethod
    async def read(
        cls,
        path: str | os.PathLike[str],
        *,
        session_id: str,
        source_version: str,
        max_bytes: int = _DEFAULT_MAX_BYTES,
        max_items: int = _DEFAULT_MAX_ITEMS,
    ) -> SQLiteHistory:
        """Read the entire selected session in one read-only SQLite transaction.

        Unsupported versions and schemas fail without opening an Agent or writing
        source data. Checkpoint and close the original writer first. A remaining
        WAL or shared-memory sidecar is rejected; no uncheckpointed rows are omitted.

        Before decoding or parsing any message, reject sessions exceeding 8 MiB
        of stored message_data bytes or 2,048 rows by default. Bytes include all
        JSON syntax and use the database's UTF-8/UTF-16 encoding, including NULs.
        These are acquisition limits, never a history window: no rows are truncated.
        Trusted callers may set positive integer max_bytes up to 64 MiB and
        max_items up to 100,000, then pass this history to Agent.import_sqlite.
        None, booleans, non-integers and out-of-range limits are rejected.
        Older SQLite without octet_length requires Python's SQLite setlimit API
        to bound internal values before byte-size checks; otherwise reading fails closed.
        """
        _limits(max_bytes, max_items)
        _validate_id(session_id)
        if source_version not in _SOURCE_VERSIONS:
            raise RunError(
                "Supply the original SQLite writer version from 0.26.0 through 0.26.2",
                code="unsupported_history_version",
            )

        def read() -> list[Any]:
            source = Path(path).resolve(strict=True)
            if any(
                source.with_name(source.name + suffix).exists()
                for suffix in ("-wal", "-shm", "-journal")
            ):
                raise RunError(
                    "Checkpoint and close the v0 SQLite writer before importing",
                    code="history_source_busy",
                )
            # Immutable mode also prevents SQLite from creating source sidecars.
            # The caller must keep all source writers stopped for this operation.
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                # Old SQLite must materialize a value to cast it to BLOB for length().
                # Cap that allocation, including row overhead, independently of the import budget.
                setlimit = getattr(db, "setlimit", None)
                if setlimit is not None:
                    setlimit(0, 2 * _MAX_BYTES)  # SQLITE_LIMIT_LENGTH is SQLite limit category 0.
                if sqlite3.sqlite_version_info >= (3, 43, 0):
                    byte_length = "octet_length({})"
                elif setlimit is not None:
                    byte_length = "length(CAST({} AS BLOB))"
                else:
                    raise _unsupported()
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                _check_source_schema(db, byte_length)
                if (
                    db.execute(
                        "SELECT 1 FROM agent_sessions WHERE session_id=? COLLATE BINARY",
                        (session_id,),
                    ).fetchone()
                    is None
                ):
                    from openai_agents.codex.store import SessionNotFound

                    raise SessionNotFound(session_id)
                total = 0
                for count, (kind, size) in enumerate(
                    db.execute(
                        f"SELECT typeof(message_data), {byte_length.format('message_data')} "
                        "FROM agent_messages WHERE session_id=? COLLATE BINARY ORDER BY id LIMIT ?",
                        (session_id, max_items + 1),
                    ),
                    1,
                ):
                    if kind != "text" or type(size) is not int or size < 0:
                        raise ValueError
                    if count > max_items or size > max_bytes - total:
                        raise RunError(
                            "SQLite session exceeds max_bytes or max_items; read the complete "
                            "session with explicit bounded SQLiteHistory.read limits",
                            code="history_import_too_large",
                        )
                    total += size
                (encoding,) = db.execute("PRAGMA encoding").fetchone()
                items: list[Any] = []
                remaining = max_bytes
                for (data,) in db.execute(
                    "SELECT CAST(message_data AS BLOB) FROM agent_messages "
                    "WHERE session_id=? COLLATE BINARY ORDER BY id LIMIT ?",
                    (session_id, max_items + 1),
                ):
                    if (
                        len(items) >= max_items
                        or not isinstance(data, bytes)
                        or len(data) > remaining
                    ):
                        raise ValueError
                    remaining -= len(data)
                    items.append(_json(data.decode(encoding)))
                return items

        try:
            items = await run_sync(read)
            turns = _turns(items)
        except (
            sqlite3.DatabaseError,
            ValueError,
            TypeError,
            KeyError,
            RecursionError,
            OverflowError,
        ):
            turns = None
        if turns is None:
            # Do not keep a parsing exception with source content as exception context.
            raise _unsupported()
        history = cls(session_id, turns, source_version=source_version)
        # File acquisition was already bounded; allow normalized export framing and escaping.
        history._max_bytes = _MAX_BYTES
        history._max_items = max_items
        return history

    def export(self) -> str:
        """Return a private version-1 JSON export, without a source path or live authority."""
        return json.dumps(
            {
                "version": 1,
                "source_version": self._source_version,
                "session_id": self._session_id,
                "turns": self._turns,
            },
            allow_nan=False,
        )

    @classmethod
    def from_export(
        cls,
        data: str,
        *,
        max_bytes: int = _DEFAULT_MAX_BYTES,
        max_items: int = _DEFAULT_MAX_ITEMS,
    ) -> SQLiteHistory:
        """Read this class's version-1 export for a reviewed Agent.import_sqlite call.

        Exports carry history, not approval or executor authority. Importing them
        still requires current review, bindings and a separate empty destination.

        UTF-8 serialized input defaults to 8 MiB and 2,048 messages, without
        truncation. Trusted callers may raise these limits to 64 MiB and 100,000
        messages, as with read(). Agent revalidation retains the message limit and
        allows canonical spacing/escaping within the 64 MiB ceiling. These limits
        are never trusted from stored JSON. Nesting beyond 16 levels is rejected.
        """
        _limits(max_bytes, max_items)
        too_large = False
        try:
            _export_preflight(data, max_bytes, max_items)
            value = _json(data)
            if not isinstance(value, dict) or value.keys() != {
                "version",
                "source_version",
                "session_id",
                "turns",
            }:
                raise ValueError
            if (
                type(value["version"]) is not int
                or value["version"] != 1
                or value["source_version"] not in _SOURCE_VERSIONS
            ):
                raise ValueError
            _validate_id(value["session_id"])
            turns = value["turns"]
            if not isinstance(turns, list) or any(not isinstance(turn, list) for turn in turns):
                raise ValueError
            normalized = _turns([item for turn in turns for item in turn])
            if normalized != turns:
                raise ValueError
            history = cls(value["session_id"], normalized, source_version=value["source_version"])
            # Canonical export spacing and Unicode escaping can grow a valid input.
            history._max_bytes = min(
                _MAX_BYTES, max(max_bytes, len(history.export().encode("utf-8")))
            )
            history._max_items = max_items
            return history
        except RunError as error:
            too_large = error.code == "history_import_too_large"
        except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
            pass
        # The parser's exception can contain private source data.
        if too_large:
            raise RunError(
                "SQLite export exceeds max_bytes or max_items", code="history_import_too_large"
            )
        raise _unsupported()


async def _import_sqlite(
    agent: Agent,
    path: str | os.PathLike[str] | SQLiteHistory,
    *,
    session_id: str,
    source_version: str,
    storage: SQLiteSessionStorage,
    approve: _Approve,
    environment: Environment,
    provider: ModelProvider | None,
) -> ConversationState:
    from openai_agents.codex._settings import settings_for
    from openai_agents.codex.engine import Engine
    from openai_agents.codex.sqlite import SQLiteSessionStorage

    if type(storage) is not SQLiteSessionStorage:
        raise TypeError("Import into a separate SQLiteSessionStorage")

    source_path = None
    if isinstance(path, SQLiteHistory):
        history = SQLiteHistory.from_export(
            path.export(), max_bytes=path._max_bytes, max_items=path._max_items
        )
        if source_version != history._source_version:
            raise RunError(
                "SQLite export and source versions differ", code="unsupported_history_version"
            )
        if session_id != history._session_id:
            raise RunError("SQLite export session identity changed", code="invalid_state")
    else:
        history = await SQLiteHistory.read(
            path, session_id=session_id, source_version=source_version
        )
        source_path = Path(path)
    await run_sync(lambda: _separate_destination(storage._path, source_path))
    if not callable(approve):
        raise TypeError("Supply a whole-turn approval callback")
    # Approval is data release, never a saved tool-execution approval.
    accepted: bool | None = False
    try:
        for turn in history._turns:
            # A callback may suppress cancellation; settle it before scheduling another review.
            (verdict,) = await asyncio.gather(approve(deepcopy(turn)))
            if verdict is not True:
                break
        else:
            accepted = True
    except asyncio.CancelledError:
        accepted = None
    except Exception:
        pass
    if accepted is None:
        raise asyncio.CancelledError
    if not accepted:
        raise RunError("History import was not approved", code="history_import_rejected")
    # Review can suspend or replace the destination. Recheck before storage creates anything.
    await run_sync(lambda: _separate_destination(storage._path, source_path))
    async with storage.lock(session_id) as record:
        if record.state is not None:
            raise RunError("Destination session already exists", code="session_exists")
        if agent.hooks and environment is None:
            raise RunError("command hooks require an environment", code="invalid_input")
        async with Engine() as engine:
            # Preparation must not execute command hooks, including native shutdown hooks.
            await engine._open_session(
                replace(agent, hooks=[]), environment, None, provider=provider
            )
            state = ConversationState(
                await engine._request("import_history", {"turns": history._turns})
            )
        state["session_id"] = session_id
        settings = settings_for(agent, environment, provider_required=provider is not None)
        settings.update(
            version=4,
            sqlite_import={
                "version": 1,
                "source_version": source_version,
                "session_id": session_id,
                "provider_required": provider is not None,
                "call_ids": sorted(
                    hashlib.sha256(item["call_id"].encode()).hexdigest()
                    for turn in history._turns
                    for item in turn
                    if item["type"] == "function_call"
                ),
            },
        )
        # State/settings 5/4 identifies imports independently of Python model state 4/3.
        state.update(version=5, sdk_settings=settings)
        record.state = state
    if record.state is None:
        raise RunError("Import did not commit a checkpoint", code="invalid_state")
    return deepcopy(record.state)
