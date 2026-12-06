"""Regression tests adapted from LucaFrancoAtlas's issue #6423 reproducer.

Runner can persist JSON null from an input list containing None before a model failure.
Compaction must omit it from logical history, retain its row, and detect concurrent writes.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("aiosqlite")
pytest.importorskip("sqlalchemy")

from sqlalchemy.exc import IntegrityError

from agents import Agent, Runner
from agents.extensions.memory.async_sqlite_session import AsyncSQLiteSession
from agents.extensions.memory.encrypt_session import EncryptedSession
from agents.extensions.memory.sqlalchemy_session import SQLAlchemySession
from agents.items import TResponseInputItem
from agents.memory import OpenAIResponsesCompactionSession
from agents.memory.openai_responses_compaction_session import OpenAIResponsesCompactionMode
from agents.memory.session import SessionABC
from agents.testing import ScriptedModel
from tests.test_responses import get_text_message

pytestmark = pytest.mark.asyncio

TURNS = 5
SUMMARY: TResponseInputItem = {"role": "assistant", "content": "summary"}
Store = AsyncSQLiteSession | SQLAlchemySession
StoreFactory = Callable[[str], Store]


@pytest.fixture(params=["async-sqlite", "sqlalchemy"])
async def open_store(tmp_path: Path, request: pytest.FixtureRequest) -> AsyncIterator[StoreFactory]:
    opened: list[Store] = []

    def open(sid: str) -> Store:
        path = tmp_path / f"{sid}.db"
        store = (
            AsyncSQLiteSession(sid, path)
            if request.param == "async-sqlite"
            else SQLAlchemySession.from_url(
                sid, url=f"sqlite+aiosqlite:///{path}", create_tables=True
            )
        )
        opened.append(store)
        return store

    yield open
    for store in opened:
        if isinstance(store, AsyncSQLiteSession):
            await store.close()
        else:
            await store.engine.dispose()


def _sql(store: Store, statement: str, parameters: tuple[Any, ...] = ()) -> list[Any]:
    # A separate connection observes committed rows and models another database writer.
    path = store.db_path if isinstance(store, AsyncSQLiteSession) else store.engine.url.database
    with closing(sqlite3.connect(str(path))) as conn, conn:
        return conn.execute(statement, parameters).fetchall()


def _raw_rows(store: Store) -> list[tuple[int, str]]:
    return _sql(
        store,
        "SELECT id, message_data FROM agent_messages WHERE session_id = ? ORDER BY id",
        (store.session_id,),
    )


def _history(n: int) -> list[TResponseInputItem]:
    return [
        cast(
            TResponseInputItem, {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"}
        )
        for i in range(n)
    ]


def _compaction(
    store: SessionABC, compact: Any = None, *, mode: OpenAIResponsesCompactionMode = "auto"
) -> tuple[OpenAIResponsesCompactionSession, Any]:
    client = MagicMock()
    client.responses.compact = AsyncMock(
        side_effect=compact, return_value=SimpleNamespace(output=[SUMMARY], usage=None)
    )
    return OpenAIResponsesCompactionSession(
        store.session_id,
        store,
        client=client,
        compaction_mode=mode,
        should_trigger_compaction=lambda ctx: True,
    ), client.responses.compact


@pytest.mark.parametrize("position", ["newest", "middle"])
async def test_snapshot_matches_get_items(open_store: StoreFactory, position: str) -> None:
    store = open_store("snap")
    items = _history(4)
    rows: list[Any] = items[:2] + [None] + items[2:] if position == "middle" else items + [None]
    await store.add_items(rows)
    expected = await store.get_items()
    assert None not in expected
    assert any(data == "null" for _, data in _raw_rows(store))
    snapshot = await store._get_compaction_snapshot(100)
    assert snapshot is not None
    assert snapshot.complete
    assert snapshot.items == expected


async def _run(
    session: SessionABC,
    input: Any = "next",
    *,
    model: ScriptedModel | None = None,
    streamed: bool = False,
) -> None:
    agent = Agent(name="a", model=model or ScriptedModel([[get_text_message("answer")]]))
    if streamed:
        result = Runner.run_streamed(agent, input, session=session)
        async for _ in result.stream_events():
            pass
    else:
        await Runner.run(agent, input, session=session)


@pytest.mark.parametrize("streamed", [False, True], ids=["run", "run_streamed"])
async def test_skipped_row_leaves_automatic_compaction_unchanged(
    open_store: StoreFactory, streamed: bool
) -> None:
    class FailingModel(ScriptedModel):
        async def get_response(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("simulated model failure")

        def stream_response(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("simulated model failure")

    groups: dict[str, list[Any] | None] = {
        "clean": None,
        "failed-run": [{"role": "user", "content": "hi"}],
        "failed-run-null": [{"role": "user", "content": "hi"}, None],
    }
    results = {}
    for name, failed_input in groups.items():
        store = open_store(name)
        session, compact = _compaction(store, mode="previous_response_id")
        if failed_input is not None:
            with pytest.raises(RuntimeError, match="simulated model failure"):
                await _run(session, failed_input, model=FailingModel(steps=[]), streamed=streamed)
            if None in failed_input:
                assert any(data == "null" for _, data in _raw_rows(store))
        for turn in range(TURNS):
            model = ScriptedModel(steps=[[get_text_message(f"answer {turn}")]])
            await _run(session, f"question {turn}", model=model, streamed=streamed)
        results[name] = compact.await_count, await store.get_items()
    assert results["clean"] == (TURNS, [SUMMARY])
    assert results["failed-run"] == (TURNS, [SUMMARY])
    assert results["failed-run-null"] == results["failed-run"]


@pytest.mark.parametrize(
    ("limit", "start", "output"),
    [(100, 0, [SUMMARY]), (100, 0, []), (4, 1, [SUMMARY]), (100, 2, [SUMMARY])],
    ids=["full-summary", "full-empty", "partial-bounded-raw-tail", "partial-complete"],
)
async def test_snapshot_replacement_preserves_durable_null_rows(
    open_store: StoreFactory, limit: int, start: int, output: list[TResponseInputItem]
) -> None:
    store = open_store("replacement")
    items = _history(3)
    await store.add_items([None, items[0], None, items[1], None, items[2], None])  # type: ignore[list-item]
    nulls = [row for row in _raw_rows(store) if row[1] == "null"]
    snapshot = await store._get_compaction_snapshot(limit)
    assert snapshot is not None
    assert snapshot.complete is (limit == 100)
    assert snapshot.items == (items[1:] if limit == 4 else items)
    assert await snapshot.replace_suffix(start, output)
    reopened = open_store("replacement")
    assert [row for row in _raw_rows(reopened) if row[1] == "null"] == nulls
    assert await reopened.get_items() == (items[:2] if start else []) + output


async def test_only_null_is_omitted_from_snapshot(open_store: StoreFactory) -> None:
    store = open_store("falsy")
    await store.add_items([None])  # type: ignore[list-item]
    before = _raw_rows(store)
    snapshot = await store._get_compaction_snapshot(100)
    assert snapshot is not None and snapshot.complete and snapshot.items == []
    assert not await snapshot.replace_suffix(0, [SUMMARY])
    assert _raw_rows(store) == before
    values: Any = [False, 0, [], ""]
    await store.add_items(values)
    snapshot = await store._get_compaction_snapshot(100)
    assert snapshot is not None and snapshot.items == values
    assert await store.get_items() == values


async def test_null_does_not_bypass_default_compaction_threshold(open_store: StoreFactory) -> None:
    store = open_store("default")
    await store.add_items([None, *_history(2)])  # type: ignore[list-item]
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[SUMMARY]))
    session = OpenAIResponsesCompactionSession(store.session_id, store, client=client)
    await _run(session)
    client.responses.compact.assert_not_awaited()
    assert len(await store.get_items()) == 4


@pytest.mark.parametrize("mutation", ["append", "append-null", "rewrite", "rewrite-leading-null"])
async def test_automatic_compaction_rejects_concurrent_raw_changes(
    open_store: StoreFactory, mutation: str
) -> None:
    store = open_store("race")
    other = open_store("race")
    await store.add_items([None, *_history(2)])  # type: ignore[list-item]
    expected: list[tuple[int, str]] = []

    async def compact(**kwargs: Any) -> Any:
        nonlocal expected
        if mutation.startswith("append"):
            await other.add_items([None] if mutation == "append-null" else _history(1))  # type: ignore[list-item]
        else:
            target = _raw_rows(other)[0 if mutation == "rewrite-leading-null" else 1][0]
            _sql(
                other,
                "UPDATE agent_messages SET message_data = ? WHERE id = ?",
                (json.dumps(SUMMARY), target),
            )
        expected = _raw_rows(other)
        return SimpleNamespace(output=[SUMMARY], usage=None)

    session, request = _compaction(store, compact)
    await _run(session)
    request.assert_awaited_once()
    assert _raw_rows(other) == expected
    assert await other.get_items() == [json.loads(data) for _, data in expected if data != "null"]


@pytest.mark.parametrize("boundary", ["expired", "unreadable"])
@pytest.mark.parametrize("outer", [False, True], ids=["encrypted-inner", "encrypted-outer"])
async def test_encrypted_compaction_preserves_null_and_unreadable_boundaries(
    open_store: StoreFactory,
    boundary: str,
    outer: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: now[0])
    store = open_store("encrypted")
    session: SessionABC
    if outer:
        compaction, request = _compaction(store)
        session = EncryptedSession(store.session_id, compaction, "synthetic-test-key", ttl=10)
    else:
        encrypted = EncryptedSession(store.session_id, store, "synthetic-test-key", ttl=10)
        session, request = _compaction(encrypted)
    items = _history(3)
    await session.add_items(items[:1])
    expired = _raw_rows(store)[0]
    now[0] = 1020
    if boundary == "unreadable":
        await session.add_items(items[1:2])
        await store.add_items([{"__enc__": 1, "v": 1, "kid": "hkdf-v1", "payload": "unreadable"}])  # type: ignore[list-item]
    retained = _raw_rows(store)[1:]
    await store.add_items([None])  # type: ignore[list-item]
    null = _raw_rows(store)[-1]
    await session.add_items(items[2:])
    await _run(session)
    request.assert_awaited_once()
    assert expired not in _raw_rows(store)
    assert _raw_rows(store)[:-1] == retained + [null]
    assert await session.get_items() == (items[1:2] if boundary == "unreadable" else []) + [SUMMARY]


async def test_summary_insert_failure_rolls_back_raw_history(open_store: StoreFactory) -> None:
    store = open_store("rollback")
    await store.add_items([None, *_history(2), None])  # type: ignore[list-item]
    expected: list[tuple[int, str]] = []

    async def compact(**kwargs: Any) -> Any:
        nonlocal expected
        expected = _raw_rows(store)
        _sql(
            store,
            "CREATE TRIGGER reject_summary BEFORE INSERT ON agent_messages "
            "BEGIN SELECT RAISE(ABORT, 'synthetic summary insertion failure'); END",
        )
        return SimpleNamespace(output=[SUMMARY], usage=None)

    session, request = _compaction(store, compact)
    with pytest.raises(
        (sqlite3.IntegrityError, IntegrityError), match="synthetic summary insertion failure"
    ):
        await _run(session)
    request.assert_awaited_once()
    assert _raw_rows(store) == expected
    _sql(store, "DROP TRIGGER reject_summary")
    await store.add_items([SUMMARY])
    assert _raw_rows(store)[:-1] == expected
