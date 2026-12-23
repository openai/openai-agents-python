from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("aiosqlite")
pytest.importorskip("cryptography")

from agents import Agent, RunConfig, RunContextWrapper, Runner
from agents.decorators import tool
from agents.extensions.memory.advanced_sqlite_session import AdvancedSQLiteSession
from agents.extensions.memory.async_sqlite_session import AsyncSQLiteSession
from agents.extensions.memory.encrypt_session import EncryptedSession
from agents.items import TResponseInputItem
from agents.memory import OpenAIResponsesCompactionSession, SQLiteSession
from agents.memory.session import SessionABC
from agents.run_config import CallModelData, ModelInputData
from agents.testing import ModelStep, ScriptedModel
from agents.usage import Usage
from tests.test_responses import get_function_tool, get_function_tool_call, get_text_message

pytestmark = pytest.mark.asyncio


@pytest.fixture(params=[False, True], ids=["sqlite", "async-sqlite"])
async def backend(request: pytest.FixtureRequest, tmp_path: Path):
    factory = AsyncSQLiteSession if request.param else SQLiteSession
    store = factory("suffix", tmp_path / "history.db", session_settings={"limit": 20})
    await store.get_items()
    yield store
    if isinstance(store, AsyncSQLiteSession):
        await store.close()
    else:
        store.close()


@pytest.mark.parametrize("outer", [False, True])
@pytest.mark.parametrize("expired_count", [1, 40])
async def test_expired_prefix_does_not_block_full_live_window(
    backend: SQLiteSession | AsyncSQLiteSession,
    outer: bool,
    expired_count: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session: SessionABC
    if outer:
        session = EncryptedSession(
            "suffix",
            OpenAIResponsesCompactionSession("suffix", backend, client=client),
            encryption_key="synthetic-key",
            ttl=10,
        )
    else:
        session = OpenAIResponsesCompactionSession(
            "suffix",
            EncryptedSession("suffix", backend, encryption_key="synthetic-key", ttl=10),
            client=client,
        )
    await session.add_items([{"role": "user", "content": "expired"}] * expired_count)
    clock[0] += 11
    await session.add_items(
        [{"role": "assistant" if i % 2 else "user", "content": f"live {i}"} for i in range(20)]
    )
    model = ScriptedModel(steps=[[get_text_message("done")]])
    agent = Agent(name="worker", model=model)
    config = RunConfig()
    if isinstance(backend, AsyncSQLiteSession):
        result = Runner.run_streamed(agent, "continue", session=session, run_config=config)
        async for _ in result.stream_events():
            pass
    else:
        await Runner.run(agent, "continue", session=session, run_config=config)
    client.responses.compact.assert_awaited_once()
    assert "expired" not in str(client.responses.compact.call_args.kwargs)
    if expired_count > 1:
        # Auto mode must scope the request to the suffix, not the whole response chain.
        assert len(client.responses.compact.call_args.kwargs["input"]) == 22
    remaining = await backend.get_items(limit=100)
    assert remaining == []


async def test_suffix_transaction_rolls_back_failed_insert(
    backend: SQLiteSession | AsyncSQLiteSession,
) -> None:
    original: list[TResponseInputItem] = [{"role": "user", "content": str(i)} for i in range(4)]
    await backend.add_items(original)
    with sqlite3.connect(backend.db_path) as conn:
        conn.execute(
            "CREATE TRIGGER reject_summary BEFORE INSERT ON agent_messages "
            "WHEN NEW.message_data LIKE '%compaction%' "
            "BEGIN SELECT RAISE(ABORT, 'synthetic insert failure'); END"
        )
    client = MagicMock()
    client.responses.compact = AsyncMock(
        return_value=SimpleNamespace(
            output=[{"type": "compaction", "id": "cmp", "encrypted_content": "synthetic-summary"}]
        )
    )
    session = OpenAIResponsesCompactionSession(
        "suffix",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    reply = get_text_message("done")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic insert failure"):
        await Runner.run(
            Agent(name="worker", model=ScriptedModel(steps=[[reply]])),
            "continue",
            session=session,
            run_config=RunConfig(session_settings={"limit": 1}),
        )
    assert await backend.get_items(limit=100) == original + [
        {"role": "user", "content": "continue"},
        reply.model_dump(exclude_unset=True),
    ]


async def test_new_backend_write_invalidates_snapshot(
    backend: SQLiteSession | AsyncSQLiteSession,
) -> None:
    original: list[TResponseInputItem] = [{"role": "user", "content": str(i)} for i in range(4)]
    await backend.add_items(original)
    newer: TResponseInputItem = {"role": "user", "content": "concurrent backend append"}

    async def compact(**kwargs: Any):
        await backend.add_items([newer])
        return SimpleNamespace(output=[])

    client = MagicMock()
    client.responses.compact = AsyncMock(side_effect=compact)
    session = OpenAIResponsesCompactionSession(
        "suffix",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    reply = get_text_message("done")
    await Runner.run(
        Agent(name="worker", model=ScriptedModel(steps=[[reply]])),
        "continue",
        session=session,
        run_config=RunConfig(session_settings={"limit": 1}),
    )
    assert await backend.get_items(limit=100) == original + [
        {"role": "user", "content": "continue"},
        reply.model_dump(exclude_unset=True),
        newer,
    ]


async def test_partial_previous_response_mode_preserves_history(
    backend: SQLiteSession | AsyncSQLiteSession,
) -> None:
    await backend.add_items([{"role": "user", "content": str(i)} for i in range(4)])
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "suffix",
        backend,
        client=client,
        compaction_mode="previous_response_id",
        should_trigger_compaction=lambda _: True,
    )
    await Runner.run(
        Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("done")]])),
        "continue",
        session=session,
        run_config=RunConfig(session_settings={"limit": 1}),
    )
    client.responses.compact.assert_not_awaited()
    assert len(await backend.get_items(limit=100)) == 6


async def test_cancelled_suffix_transaction_settles_before_newer_append(
    backend: SQLiteSession | AsyncSQLiteSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading

    original: list[TResponseInputItem] = [{"role": "user", "content": str(i)} for i in range(4)]
    await backend.add_items(original)
    started = asyncio.Event()
    release = threading.Event()
    async_release = asyncio.Event()
    loop = asyncio.get_running_loop()
    if isinstance(backend, SQLiteSession):
        insert_sync = backend._insert_items

        def gated_insert(conn: Any, items: Any) -> None:
            if items and items[0].get("type") == "compaction":
                loop.call_soon_threadsafe(started.set)
                if not release.wait(10):
                    raise RuntimeError("test release timeout")
            insert_sync(conn, items)

        monkeypatch.setattr(backend, "_insert_items", gated_insert)
    else:
        insert_async = backend._insert_items

        async def gated_async_insert(conn: Any, items: Any) -> None:
            if items and items[0].get("type") == "compaction":
                started.set()
                await async_release.wait()
            await insert_async(conn, items)

        monkeypatch.setattr(backend, "_insert_items", gated_async_insert)
    summary: TResponseInputItem = {
        "type": "compaction",
        "id": "cmp",
        "encrypted_content": "synthetic",
    }
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[summary]))
    session = OpenAIResponsesCompactionSession(
        "suffix",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    work = asyncio.create_task(
        Runner.run(
            Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("done")]])),
            "continue",
            session=session,
            run_config=RunConfig(session_settings={"limit": 1}),
        )
    )
    newer: TResponseInputItem = {"role": "user", "content": "newer"}
    append = None
    try:
        await asyncio.wait_for(started.wait(), 5)
        work.cancel()
        append = asyncio.create_task(session.add_items([newer]))
        await asyncio.sleep(0)
        work.cancel()
        await asyncio.sleep(0)
        assert not append.done()
        release.set()
        async_release.set()
        results = await asyncio.gather(work, append, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)
        assert results[1] is None
        assert await backend.get_items(limit=100) == original[:-1] + [summary, newer]
    finally:
        release.set()
        async_release.set()
        if not work.done():
            work.cancel()
        await asyncio.gather(
            work, *([append] if append is not None else []), return_exceptions=True
        )


@pytest.mark.parametrize("outer", [False, True])
async def test_failed_encrypted_suffix_transaction_preserves_original_tokens(
    backend: SQLiteSession | AsyncSQLiteSession,
    outer: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
    client = MagicMock()
    session: SessionABC
    if outer:
        session = EncryptedSession(
            "suffix",
            OpenAIResponsesCompactionSession(
                "suffix",
                backend,
                client=client,
                compaction_mode="input",
                should_trigger_compaction=lambda _: True,
            ),
            encryption_key="synthetic-key",
            ttl=10,
        )
    else:
        session = OpenAIResponsesCompactionSession(
            "suffix",
            EncryptedSession("suffix", backend, encryption_key="synthetic-key", ttl=10),
            client=client,
            compaction_mode="input",
            should_trigger_compaction=lambda _: True,
        )
    await session.add_items([{"role": "user", "content": "expired"}] * 4)
    clock[0] += 11
    await session.add_items([{"role": "user", "content": str(i)} for i in range(4)])
    saved: list[TResponseInputItem] = []

    async def compact(**kwargs: Any):
        saved.extend(await backend.get_items(limit=100))
        with sqlite3.connect(backend.db_path) as conn:
            conn.execute(
                "CREATE TRIGGER reject_all BEFORE INSERT ON agent_messages "
                "BEGIN SELECT RAISE(ABORT, 'synthetic insert failure'); END"
            )
        return SimpleNamespace(
            output=[{"type": "compaction", "id": "cmp", "encrypted_content": "synthetic-summary"}]
        )

    client.responses.compact = AsyncMock(side_effect=compact)
    with pytest.raises(sqlite3.IntegrityError, match="synthetic insert failure"):
        await Runner.run(
            Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("done")]])),
            "continue",
            session=session,
            run_config=RunConfig(session_settings={"limit": 1}),
        )
    assert len(saved) == 10
    assert await backend.get_items(limit=100) == saved


@pytest.mark.parametrize("outer", [False, True])
async def test_repeated_ttl_bursts_do_not_accumulate_expired_rows(
    backend: SQLiteSession | AsyncSQLiteSession, outer: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session: SessionABC
    if outer:
        session = EncryptedSession(
            "suffix",
            OpenAIResponsesCompactionSession("suffix", backend, client=client),
            encryption_key="synthetic-key",
            ttl=10,
        )
    else:
        session = OpenAIResponsesCompactionSession(
            "suffix",
            EncryptedSession("suffix", backend, encryption_key="synthetic-key", ttl=10),
            client=client,
        )
    model = ScriptedModel(steps=[[get_text_message("done")] for _ in range(20)])
    agent = Agent(name="worker", model=model)
    for cycle in range(2):
        for _ in range(3):
            for _ in range(3):
                await Runner.run(agent, "below threshold", session=session)
            clock[0] += 11
        assert client.responses.compact.await_count == cycle
        await session.add_items(
            [{"role": "assistant" if i % 2 else "user", "content": f"live {i}"} for i in range(20)]
        )
        await Runner.run(agent, "cross threshold", session=session)
        assert client.responses.compact.await_count == cycle + 1
        assert await backend.get_items(limit=100) == []


@pytest.mark.parametrize("untrusted", [False, True], ids=["live", "wrong-key"])
async def test_prefix_cleanup_stops_before_retained_history(
    backend: SQLiteSession | AsyncSQLiteSession, untrusted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
    encrypted = EncryptedSession("suffix", backend, encryption_key="synthetic-key", ttl=10)
    await encrypted.add_items([{"role": "user", "content": "expired"}] * 40)
    retained: list[TResponseInputItem] = []
    if untrusted:
        other = EncryptedSession("suffix", backend, encryption_key="other-synthetic-key", ttl=10)
        await other.add_items([{"role": "user", "content": "unknown key"}])
        retained.extend(await backend.get_items(limit=1))
    clock[0] += 11
    await encrypted.add_items([{"role": "user", "content": "retained live"}] * 2)
    retained.extend(await backend.get_items(limit=2))
    await encrypted.add_items(
        [{"role": "assistant" if i % 2 else "user", "content": f"live {i}"} for i in range(20)]
    )
    # Fernet accepts a token exactly at its TTL boundary; cleanup must do so too.
    clock[0] += 10
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession("suffix", encrypted, client=client)
    await Runner.run(
        Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("done")]])),
        "cross threshold",
        session=session,
    )
    client.responses.compact.assert_awaited_once()
    assert "retained live" not in str(client.responses.compact.call_args.kwargs)
    assert await backend.get_items(limit=100) == retained


async def test_partial_compaction_does_not_split_tool_call_and_output(
    backend: SQLiteSession | AsyncSQLiteSession,
) -> None:
    history: list[TResponseInputItem] = [
        {"type": "function_call", "call_id": "call", "name": "lookup", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call", "output": "synthetic"},
    ]
    await backend.add_items(history)
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "suffix",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )

    def rewrite_call(data: CallModelData[Any]) -> ModelInputData:
        items = list(data.model_data.input)
        items[0] = {
            "type": "function_call",
            "call_id": "call",
            "name": "lookup",
            "arguments": '{"query":"model-visible"}',
        }
        return ModelInputData(input=items, instructions=data.model_data.instructions)

    model = ScriptedModel(steps=[[get_text_message("done")]])
    await Runner.run(
        Agent(name="worker", model=model),
        "continue",
        session=session,
        run_config=RunConfig(call_model_input_filter=rewrite_call),
    )
    assert "model-visible" in str(model.calls[0].input)
    client.responses.compact.assert_awaited_once()
    assert client.responses.compact.call_args.kwargs["input"][0] == {
        "role": "user",
        "content": "continue",
    }
    assert await backend.get_items(limit=100) == history


@pytest.mark.parametrize("outer", [False, True])
@pytest.mark.parametrize("interspersed", [False, True], ids=["prefix", "interspersed"])
async def test_unverifiable_rows_inside_snapshot_are_retained(
    backend: SQLiteSession | AsyncSQLiteSession, outer: bool, interspersed: bool
) -> None:
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session: SessionABC
    if outer:
        session = EncryptedSession(
            "suffix",
            OpenAIResponsesCompactionSession(
                "suffix", backend, client=client, should_trigger_compaction=lambda _: True
            ),
            encryption_key="synthetic-key",
        )
    else:
        session = OpenAIResponsesCompactionSession(
            "suffix",
            EncryptedSession("suffix", backend, encryption_key="synthetic-key"),
            client=client,
            should_trigger_compaction=lambda _: True,
        )
    if interspersed:
        await session.add_items([{"role": "user", "content": "earlier visible history"}])
    other = EncryptedSession("suffix", backend, encryption_key="other-synthetic-key")
    await other.add_items([{"role": "user", "content": "retained under another key"}])
    retained = await backend.get_items(limit=100)
    reply = get_text_message("done")
    await Runner.run(
        Agent(name="worker", model=ScriptedModel(steps=[[reply]])),
        "continue",
        session=session,
    )
    client.responses.compact.assert_awaited_once()
    assert await backend.get_items(limit=100) == retained
    assert client.responses.compact.call_args.kwargs["input"] == [
        {"role": "user", "content": "continue"},
        reply.model_dump(exclude_unset=True),
    ]


@pytest.mark.parametrize("follower", ["tool", "message"])
@pytest.mark.parametrize("filtered", [False, True], ids=["limited", "filtered"])
async def test_partial_compaction_preserves_reasoning_and_its_follower(
    backend: SQLiteSession | AsyncSQLiteSession, follower: str, filtered: bool
) -> None:
    history: list[TResponseInputItem] = [{"type": "reasoning", "id": "rs_stored", "summary": []}]
    if follower == "tool":
        history.extend(
            [
                {"type": "function_call", "call_id": "call", "name": "lookup", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "call", "output": "synthetic"},
            ]
        )
    else:
        history.append(
            cast(
                TResponseInputItem, get_text_message("stored reply").model_dump(exclude_unset=True)
            )
        )
    await backend.add_items(history)
    summary: TResponseInputItem = {
        "type": "compaction",
        "id": "cmp",
        "encrypted_content": "synthetic",
    }
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[summary]))
    session = OpenAIResponsesCompactionSession(
        "suffix",
        backend,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )

    def omit_reasoning(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(
            input=[item for item in data.model_data.input if item.get("type") != "reasoning"],
            instructions=data.model_data.instructions,
        )

    reply = get_text_message("done")
    model = ScriptedModel(steps=[[reply], [get_text_message("replayed")]])
    agent = Agent(name="worker", model=model)
    config = (
        RunConfig(call_model_input_filter=omit_reasoning)
        if filtered
        else RunConfig(session_settings={"limit": len(history) - 1})
    )
    await Runner.run(agent, "continue", session=session, run_config=config)
    assert all(item.get("type") != "reasoning" for item in model.calls[0].input)
    client.responses.compact.assert_awaited_once()
    assert client.responses.compact.call_args.kwargs["input"] == [
        {"role": "user", "content": "continue"},
        reply.model_dump(exclude_unset=True),
    ]
    assert await backend.get_items(limit=100) == history + [summary]

    session.should_trigger_compaction = lambda _: False
    await Runner.run(
        agent, "replay", session=session, run_config=RunConfig(session_settings={"limit": 100})
    )
    assert model.calls[1].input[: len(history)] == history


@pytest.mark.parametrize("action", ["automatic", "manual", "switch", "append", "failure"])
async def test_advanced_branch_compaction(tmp_path: Path, action: str) -> None:
    path = tmp_path / "branches.db"
    store = AdvancedSQLiteSession(session_id="branches", db_path=path, create_tables=True)
    client = MagicMock()
    session = OpenAIResponsesCompactionSession(
        "branches",
        store,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    agent = Agent(
        name="worker",
        model=ScriptedModel(steps=[[get_text_message("one")], [get_text_message("two")]]),
    )
    later: TResponseInputItem = {"role": "user", "content": "later"}
    summary = {"type": "compaction", "id": "cmp_test", "encrypted_content": "summary"}

    async def compact(**kwargs: Any) -> Any:
        assert "alternative" in str(kwargs["input"])
        if action == "switch":
            await store.switch_to_branch("main")
        if action in ("append", "switch"):
            await store.add_items([later])
        return SimpleNamespace(output=[summary])

    client.responses.compact = AsyncMock(side_effect=compact)
    try:
        await store.add_items([{"role": "user", "content": "shared"}])
        await store.store_run_usage(await Runner.run(agent, "original", session=store))
        main = await store.get_items()
        usage = await store.get_session_usage("main")
        assert usage is not None
        await store.create_branch_from_turn(2, branch_name="alt")
        before: list[TResponseInputItem] = []
        alt_usage: dict[str, int] | None = None
        if action == "automatic":
            await Runner.run(agent, "alternative", session=session)
        else:
            await store.store_run_usage(await Runner.run(agent, "alternative", session=store))
            before = await store.get_items()
            alt_usage = await store.get_session_usage("alt")
            assert alt_usage is not None
            if action == "failure":
                with sqlite3.connect(path) as db:
                    db.execute("""CREATE TRIGGER reject_summary BEFORE INSERT ON message_structure
                                  BEGIN SELECT RAISE(ABORT, 'reject summary'); END""")
                with pytest.raises(sqlite3.IntegrityError, match="reject summary"):
                    await session.run_compaction({"force": True})
            else:
                await session.run_compaction({"force": True})
        client.responses.compact.assert_awaited_once()
        assert await store.get_items(branch_id="main") == main + (
            [later] if action == "switch" else []
        )
        assert await store.get_session_usage("main") == usage
        if action in ("failure", "append"):
            assert await store.get_items() == before + ([later] if action == "append" else [])
            assert await store.get_session_usage("alt") == alt_usage
        else:
            assert await store.get_items(branch_id="alt") == [summary]
            assert await store.get_session_usage("alt") is None
            assert await store.get_items() == (main + [later] if action == "switch" else [summary])
    finally:
        store.close()


@pytest.mark.parametrize("default_limit", [1, -1])
async def test_advanced_manual_limits_and_empty_replacement(default_limit: int) -> None:
    store = AdvancedSQLiteSession(
        session_id="limited", create_tables=True, session_settings={"limit": default_limit}
    )
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "limited", store, client=client, compaction_mode="input", max_rollback_items=2
    )
    try:
        await store.add_items([{"role": "user", "content": str(i)} for i in range(3)])
        with pytest.raises(ValueError, match="max_rollback_items"):
            await session.run_compaction({"force": True})
        client.responses.compact.assert_not_awaited()
        await store.create_branch_from_turn(3, branch_name="short")
        visible = await store.get_items()
        await session.run_compaction({"force": True})
        assert client.responses.compact.call_args.kwargs["input"] == visible
        await store.switch_to_branch("main")
        assert len(await store.get_items(limit=10)) == 3
        await store.switch_to_branch("short")
        assert await store.get_items() == []
    finally:
        store.close()


async def test_advanced_encrypted_manual_scan_limit() -> None:
    store = AdvancedSQLiteSession(session_id="encrypted", create_tables=True)
    client = MagicMock()
    encrypted = EncryptedSession(
        "encrypted", store, encryption_key="synthetic-key", max_scan_items=1
    )
    session = OpenAIResponsesCompactionSession(
        "encrypted", encrypted, client=client, compaction_mode="input"
    )
    try:
        await session.add_items([{"role": "user", "content": "private"}] * 2)
        with pytest.raises(ValueError, match="incomplete branch"):
            await session.run_compaction({"force": True})
        client.responses.compact.assert_not_called()
        assert len(await store.get_items()) == 2
    finally:
        store.close()


@pytest.mark.parametrize("summary", [False, True])
async def test_advanced_automatic_compaction_keeps_prefix_usage(summary: bool) -> None:
    store = AdvancedSQLiteSession(
        session_id="prefix", create_tables=True, session_settings={"limit": 1}
    )
    client = MagicMock()
    output: list[TResponseInputItem] = (
        [{"type": "compaction", "id": "cmp_test", "encrypted_content": "summary"}]
        if summary
        else []
    )
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=output))
    session = OpenAIResponsesCompactionSession(
        "prefix",
        store,
        client=client,
        compaction_mode="input",
        should_trigger_compaction=lambda _: True,
    )
    agent = Agent(
        name="worker",
        model=ScriptedModel(
            steps=[
                ModelStep(
                    output=[get_text_message("old")], usage=Usage(requests=1, total_tokens=10)
                ),
                ModelStep(
                    output=[get_text_message("new")], usage=Usage(requests=1, total_tokens=20)
                ),
            ]
        ),
    )
    try:
        await store.store_run_usage(await Runner.run(agent, "first", session=store))
        prefix = await store.get_items(limit=10)
        usage = await store.get_session_usage()
        assert usage is not None
        second = await Runner.run(agent, "second", session=session)
        await store.store_run_usage(second)
        client.responses.compact.assert_awaited_once()
        assert await store.get_items(limit=10) == prefix + output
        assert await store.get_session_usage() == usage
    finally:
        store.close()


async def test_manual_compaction_does_not_reuse_another_branch_response() -> None:
    store = AdvancedSQLiteSession(session_id="switch", create_tables=True)
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "switch", store, client=client, should_trigger_compaction=lambda _: False
    )
    try:
        await store.add_items([{"role": "user", "content": "shared"}])
        agent = Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("reply")]]))
        await Runner.run(agent, "original", session=session)
        main = await store.get_items()
        await store.create_branch_from_turn(2, branch_name="alt")
        await store.add_items([{"role": "user", "content": "alternative"}])
        alternative = await store.get_items()
        with pytest.raises(ValueError, match="response_id"):
            await session.run_compaction({"force": True, "compaction_mode": "previous_response_id"})
        client.responses.compact.assert_not_awaited()
        await session.run_compaction({"force": True})
        assert client.responses.compact.call_args.kwargs["input"] == alternative
        assert await store.get_items(branch_id="main") == main
        assert await store.get_items() == []
    finally:
        store.close()


@pytest.mark.parametrize("before_policy", [False, True])
async def test_automatic_compaction_skips_switch_before_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    before_policy: bool,
) -> None:
    store = AdvancedSQLiteSession(session_id="race", create_tables=True)
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "race",
        store,
        client=client,
        should_trigger_compaction=lambda args: "next" in str(args["session_items"]),
    )
    try:
        await store.add_items(
            [{"role": "user", "content": "shared"}, {"role": "user", "content": "original"}]
        )
        await store.create_branch_from_turn(2, branch_name="sibling")
        sibling = await store.get_items()
        await store.switch_to_branch("main")
        # Switch either before the policy read or during the subsequent snapshot read.
        if before_policy:
            candidates = session._ensure_compaction_candidates

            async def switch_then_load(*args: Any, **kwargs: Any) -> Any:
                await store.switch_to_branch("sibling")
                return await candidates(*args, **kwargs)

            monkeypatch.setattr(session, "_ensure_compaction_candidates", switch_then_load)
        else:
            read = store._get_compaction_snapshot

            async def switch_then_read(limit: int) -> Any:
                await store.switch_to_branch("sibling")
                return await read(limit)

            monkeypatch.setattr(store, "_get_compaction_snapshot", switch_then_read)
        agent = Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("reply")]]))
        before_usage = await store.get_turn_usage(branch_id="sibling")
        result = await Runner.run(agent, "next", session=session)
        await store.store_run_usage(result)
        assert await store.get_turn_usage(branch_id="sibling") == before_usage
        assert await store.get_items() == sibling
        client.responses.compact.assert_not_called()
        assert len(await store.get_items(branch_id="main")) == 4
    finally:
        store.close()


async def test_branch_switch_during_model_revokes_automatic_compaction() -> None:
    store = AdvancedSQLiteSession(session_id="model", create_tables=True)
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "model", store, client=client, should_trigger_compaction=lambda _: True
    )

    async def switch_branch(_: Any) -> Any:
        await store.switch_to_branch("sibling")
        return [get_text_message("reply")]

    try:
        await store.add_items(
            [{"role": "user", "content": "shared"}, {"role": "user", "content": "original"}]
        )
        await store.create_branch_from_turn(2, branch_name="sibling")
        await store.switch_to_branch("main")
        agent = Agent(name="worker", model=ScriptedModel(steps=[ModelStep.respond(switch_branch)]))
        await Runner.run(agent, "next", session=session)
        client.responses.compact.assert_not_called()
        assert (await store.get_items())[0].get("content") == "shared"
    finally:
        store.close()


async def test_deferred_compaction_stays_on_original_branch() -> None:
    store = AdvancedSQLiteSession(session_id="deferred", create_tables=True)
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    decisions: list[bool] = []

    def policy(context: Any) -> bool:
        decisions.append(
            any(item.get("content") == "original" for item in context["session_items"])
        )
        return decisions[-1]

    session = OpenAIResponsesCompactionSession(
        "deferred", store, client=client, should_trigger_compaction=policy
    )
    agent = Agent(
        name="worker",
        tools=[get_function_tool(name="work", return_value="ok")],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel(steps=[[get_function_tool_call("work")], [get_text_message("reply")]]),
    )
    try:
        await store.add_items(
            [{"role": "user", "content": "shared"}, {"role": "user", "content": "original"}]
        )
        await store.create_branch_from_turn(2, branch_name="sibling")
        await store.switch_to_branch("main")
        await Runner.run(agent, "tool", session=session)
        assert decisions == [True]
        await store.switch_to_branch("sibling")
        await Runner.run(agent, "next", session=session)
        assert decisions == [True, False]
        client.responses.compact.assert_not_called()
    finally:
        store.close()


@pytest.mark.parametrize("bad", ["{", "null"])
async def test_corrupt_branch_snapshot_skips_compaction(tmp_path: Path, bad: str) -> None:
    path = tmp_path / "corrupt.db"
    store = AdvancedSQLiteSession(session_id="corrupt", db_path=path, create_tables=True)
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "corrupt", store, client=client, should_trigger_compaction=lambda _: True
    )
    try:
        await store.add_items([{"role": "user", "content": "old"}])
        with sqlite3.connect(path) as db:
            db.execute("UPDATE agent_messages SET message_data = ?", (bad,))
        agent = Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("reply")]]))
        result = await Runner.run(agent, "next", session=session)
        assert result.final_output == "reply"
        client.responses.compact.assert_not_called()
        assert len(await store.get_items()) == 2
        await store.store_run_usage(result)
        turns = await store.get_turn_usage()
        assert isinstance(turns, list)
        assert [(t["user_turn_number"], t["requests"]) for t in turns] == [(2, 1)]
    finally:
        store.close()


async def test_advanced_encrypted_compaction_prunes_only_expired_branch_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000]
    monkeypatch.setattr("cryptography.fernet.time.time", lambda: clock[0])
    store = AdvancedSQLiteSession(session_id="expiry", create_tables=True)
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    encrypted = EncryptedSession("expiry", store, encryption_key="synthetic-key", ttl=10)
    session = OpenAIResponsesCompactionSession(
        "expiry", encrypted, client=client, should_trigger_compaction=lambda _: True
    )
    try:
        await encrypted.add_items([{"role": "user", "content": "expired"}] * 40)
        # A plaintext branch point lets the two branches share the opaque envelopes.
        await store.add_items([{"role": "user", "content": "branch point"}])
        main = await store.get_items()
        await store.create_branch_from_turn(1, branch_name="alt")
        assert len(await store.get_items()) == 40
        clock[0] += 11
        agent = Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("reply")]]))
        await Runner.run(agent, "next", session=session)
        client.responses.compact.assert_awaited_once()
        assert await store.get_items() == []
        assert await store.get_items(branch_id="main") == main
        await store.switch_to_branch("main")
        await store.switch_to_branch("alt")
    finally:
        store.close()


async def test_stale_tool_turn_cannot_defer_after_another_branch_run() -> None:
    store = AdvancedSQLiteSession(session_id="interleaved", create_tables=True)
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "interleaved",
        store,
        client=client,
        should_trigger_compaction=lambda ctx: ctx["response_id"] == "resp_original",
    )
    other = Agent(
        name="other",
        model=ScriptedModel(
            steps=[
                ModelStep(
                    output=[get_text_message("first")], usage=Usage(requests=1, total_tokens=42)
                ),
                [get_text_message("second")],
            ]
        ),
    )

    @tool
    async def work() -> str:
        """Finish another run while this tool is pending."""
        await store.switch_to_branch("sibling")
        await store.store_run_usage(await Runner.run(other, "other", session=session))
        return "done"

    agent = Agent(
        name="worker",
        tools=[work],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel(
            steps=[ModelStep(output=[get_function_tool_call("work")], response_id="resp_original")]
        ),
    )
    try:
        await store.add_items(
            [{"role": "user", "content": "shared"}, {"role": "user", "content": "original"}]
        )
        await store.create_branch_from_turn(2, branch_name="sibling")
        await store.switch_to_branch("main")
        result = await Runner.run(agent, "tool", session=session)
        assert result.final_output == "done"
        before = await store.get_session_usage("sibling")
        assert before is not None and before["total_tokens"] == 42
        await store.store_run_usage(result)
        assert await store.get_session_usage("sibling") == before
        await Runner.run(other, "followup", session=session)
        client.responses.compact.assert_not_called()
    finally:
        store.close()


async def test_encrypted_branch_honors_same_branch_deferral() -> None:
    store = AdvancedSQLiteSession(session_id="same", create_tables=True)
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    compact = OpenAIResponsesCompactionSession(
        "same",
        store,
        client=client,
        should_trigger_compaction=lambda ctx: ctx["response_id"] == "resp_tool",
    )
    session = EncryptedSession("same", compact, encryption_key="synthetic-key")
    agent = Agent(
        name="worker",
        tools=[get_function_tool(name="work", return_value="ok")],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel(
            steps=[
                ModelStep(output=[get_function_tool_call("work")], response_id="resp_tool"),
                [get_text_message("done")],
            ]
        ),
    )
    try:
        await Runner.run(agent, "tool", session=session)
        client.responses.compact.assert_not_called()
        await Runner.run(agent, "followup", session=session)
        client.responses.compact.assert_awaited_once()
        assert await store.get_items() == []
    finally:
        store.close()


@pytest.mark.parametrize("change", ["none", "switch", "recreate"])
async def test_compacted_user_usage_follows_surviving_row(change: str) -> None:
    store = AdvancedSQLiteSession(session_id="retained", create_tables=True)
    client = MagicMock()
    client.responses.compact = AsyncMock(
        return_value=SimpleNamespace(
            output=[
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "first"}],
                },
                {"type": "compaction", "id": "cmp_test", "encrypted_content": "summary"},
            ]
        )
    )
    session = OpenAIResponsesCompactionSession(
        "retained", store, client=client, should_trigger_compaction=lambda _: True
    )
    agent = Agent(
        name="worker",
        model=ScriptedModel(
            steps=[
                ModelStep(
                    output=[get_text_message("answer")], usage=Usage(requests=1, total_tokens=20)
                )
            ]
        ),
    )
    try:
        result = await Runner.run(agent, "first", session=session)
        if change == "switch":
            await store.create_branch_from_turn(1, branch_name="other")
            await store.add_items([{"role": "user", "content": "other"}])
        elif change == "recreate":
            await store.pop_item()
            await store.pop_item()
            await store.add_items([{"role": "user", "content": "first"}])
        await store.store_run_usage(result)
        client.responses.compact.assert_awaited_once()
        usage = await store.get_session_usage("main")
        if change == "recreate":
            assert usage is None
        else:
            assert usage is not None and usage["total_tokens"] == 20
        assert await store.get_session_usage("other") is None
    finally:
        store.close()


async def test_advanced_default_trigger_counts_full_model_exchange() -> None:
    store = AdvancedSQLiteSession(
        session_id="threshold", create_tables=True, session_settings={"limit": 18}
    )
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "threshold", store, client=client, compaction_mode="input"
    )
    agent = Agent(
        name="worker", model=ScriptedModel(steps=[[get_text_message(str(i))] for i in range(10)])
    )
    try:
        for i in range(9):
            await Runner.run(agent, f"question {i}", session=session)
        client.responses.compact.assert_not_called()
        await Runner.run(agent, "question 9", session=session)
        client.responses.compact.assert_awaited_once()
        assert len(client.responses.compact.call_args.kwargs["input"]) == 20
        assert await store.get_items() == []
    finally:
        store.close()


async def test_compaction_preserves_usage_for_both_returned_users() -> None:
    store = AdvancedSQLiteSession(session_id="both", create_tables=True)
    client = MagicMock()
    client.responses.compact = AsyncMock(
        return_value=SimpleNamespace(
            output=[
                {"role": "user", "content": "first"},
                {"role": "user", "content": "second"},
                {"type": "compaction", "id": "cmp_test", "encrypted_content": "summary"},
            ]
        )
    )
    session = OpenAIResponsesCompactionSession(
        "both", store, client=client, should_trigger_compaction=lambda _: True
    )
    agent = Agent(
        name="worker",
        model=ScriptedModel(
            steps=[
                ModelStep(
                    output=[get_text_message("reply")], usage=Usage(requests=1, total_tokens=tokens)
                )
                for tokens in (10, 20)
            ]
        ),
    )
    try:
        await store.store_run_usage(await Runner.run(agent, "first", session=store))
        await store.store_run_usage(await Runner.run(agent, "second", session=session))
        client.responses.compact.assert_awaited_once()
        totals = await store.get_session_usage()
        assert totals is not None and totals["total_tokens"] == 30
        turns = await store.get_turn_usage()
        assert isinstance(turns, list)
        assert [turn["total_tokens"] for turn in turns] == [10, 20]

        # A later replacement can keep just the second turn under a new number.
        client.responses.compact.return_value = SimpleNamespace(
            output=[{"role": "user", "content": "second"}]
        )
        await session.run_compaction({"force": True})
        remaining = await store.get_turn_usage()
        assert isinstance(remaining, list)
        assert [(t["user_turn_number"], t["total_tokens"]) for t in remaining] == [(1, 20)]

        # With two identical prompts the surviving occurrence is ambiguous.
        await store.add_items([{"role": "user", "content": "second"}])
        await session.run_compaction({"force": True})
        assert await store.get_turn_usage() == []
    finally:
        store.close()


async def test_compacted_usage_rechecks_anchor_at_insert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "compacted.db"
    store = AdvancedSQLiteSession(session_id="race", db_path=path, create_tables=True)
    client = MagicMock()
    client.responses.compact = AsyncMock(
        return_value=SimpleNamespace(output=[{"role": "user", "content": "first"}])
    )
    session = OpenAIResponsesCompactionSession(
        "race", store, client=client, should_trigger_compaction=lambda _: True
    )
    agent = Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("reply")]]))
    recreated = False

    def recreate(sql: str) -> None:
        nonlocal recreated
        if not recreated and "INSERT OR REPLACE INTO turn_usage" in sql:
            # A second connection replaces the turn after capture, just before SQLite
            # executes the usage statement. Reuse the number with a new structure ID.
            with sqlite3.connect(path, timeout=0) as other:
                other.execute("UPDATE message_structure SET id = id + 1")
                other.execute("""INSERT INTO turn_usage
                    (session_id, branch_id, user_turn_number, total_tokens)
                    VALUES ('race', 'main', 1, 42)""")
            recreated = True

    connection = store._get_connection

    def traced_connection() -> sqlite3.Connection:
        db = connection()
        db.set_trace_callback(recreate)
        return db

    try:
        result = await Runner.run(agent, "first", session=session)
        monkeypatch.setattr(store, "_get_connection", traced_connection)
        await store.store_run_usage(result)
        assert recreated
        totals = await store.get_session_usage()
        assert totals is not None and totals["total_tokens"] == 42
    finally:
        store.close()


async def test_stale_compaction_cannot_charge_newer_writer(tmp_path: Path) -> None:
    path = tmp_path / "writers.db"
    store = AdvancedSQLiteSession(session_id="writers", db_path=path, create_tables=True)
    writer = AdvancedSQLiteSession(session_id="writers", db_path=path)
    agent = Agent(
        name="worker",
        model=ScriptedModel(
            steps=[
                ModelStep(
                    output=[get_text_message("reply")], usage=Usage(requests=1, total_tokens=tokens)
                )
                for tokens in (10, 42)
            ]
        ),
    )

    # Complete the competing write while the first run awaits the compaction response.
    async def compact(**kwargs: Any) -> Any:
        await writer.store_run_usage(await Runner.run(agent, "second", session=writer))
        return SimpleNamespace(output=[])

    client = MagicMock()
    client.responses.compact = AsyncMock(side_effect=compact)
    session = OpenAIResponsesCompactionSession(
        "writers", store, client=client, should_trigger_compaction=lambda _: True
    )
    try:
        result = await Runner.run(agent, "first", session=session)
        client.responses.compact.assert_awaited_once()
        before = await writer.get_items()
        assert len(before) == 4
        await store.store_run_usage(result)
        assert await writer.get_items() == before
        turns = await writer.get_turn_usage()
        assert isinstance(turns, list)
        assert [(t["user_turn_number"], t["total_tokens"]) for t in turns] == [(2, 42)]
    finally:
        writer.close()
        store.close()


async def test_identical_append_before_compaction_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "same.db"
    store = AdvancedSQLiteSession(session_id="same", db_path=path, create_tables=True)
    writer = AdvancedSQLiteSession(session_id="same", db_path=path)
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "same", store, client=client, should_trigger_compaction=lambda _: True
    )
    read = store._get_compaction_snapshot
    before: list[TResponseInputItem] = []

    # Insert the same prompt from another connection just before the snapshot read.
    async def append_then_read(limit: int) -> Any:
        await writer.add_items([{"role": "user", "content": "first"}])
        before.extend(await writer.get_items())
        return await read(limit)

    monkeypatch.setattr(store, "_get_compaction_snapshot", append_then_read)
    try:
        agent = Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("reply")]]))
        result = await Runner.run(agent, "first", session=session)
        assert len(before) == 3
        assert await writer.get_items() == before
        client.responses.compact.assert_not_called()
        await store.store_run_usage(result)
        assert await writer.get_turn_usage() == []
    finally:
        writer.close()
        store.close()


async def test_identical_append_during_model_preserves_both_prompts(tmp_path: Path) -> None:
    path = tmp_path / "during.db"
    store = AdvancedSQLiteSession(session_id="during", db_path=path, create_tables=True)
    writer = AdvancedSQLiteSession(session_id="during", db_path=path)
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    session = OpenAIResponsesCompactionSession(
        "during", store, client=client, should_trigger_compaction=lambda _: True
    )
    prompt: TResponseInputItem = {"role": "user", "content": "first"}

    async def reply(_: Any) -> Any:
        assert await writer.get_items() == [prompt]
        await writer.add_items([prompt])
        return [get_text_message("reply")]

    try:
        agent = Agent(name="worker", model=ScriptedModel(steps=[ModelStep.respond(reply)]))
        result = await Runner.run(agent, "first", session=session)
        history = await writer.get_items()
        assert history[:2] == [prompt, prompt]
        assert len(history) == 3
        client.responses.compact.assert_not_called()
        await store.store_run_usage(result)
        assert await writer.get_turn_usage() == []
    finally:
        writer.close()
        store.close()


async def test_zero_history_limit_preserves_new_turn_usage() -> None:
    store = AdvancedSQLiteSession(session_id="zero", create_tables=True)
    session = OpenAIResponsesCompactionSession(
        "zero", store, client=MagicMock(), should_trigger_compaction=lambda _: False
    )
    model = ScriptedModel(steps=[[get_text_message("reply")]])
    try:
        await store.add_items([{"role": "user", "content": "earlier"}])
        result = await Runner.run(
            Agent(name="worker", model=model),
            "new",
            session=session,
            run_config=RunConfig(session_settings={"limit": 0}),
        )
        assert len(model.calls[-1].input) == 1
        await store.store_run_usage(result)
        turns = await store.get_turn_usage()
        assert isinstance(turns, list)
        assert [(t["user_turn_number"], t["requests"]) for t in turns] == [(2, 1)]
    finally:
        store.close()


async def test_reused_context_does_not_reuse_compacted_turn_on_another_branch() -> None:
    store = AdvancedSQLiteSession(session_id="reuse", create_tables=True)
    client = MagicMock()
    client.responses.compact = AsyncMock(
        return_value=SimpleNamespace(output=[{"role": "user", "content": "first"}])
    )
    session = OpenAIResponsesCompactionSession(
        "reuse", store, client=client, should_trigger_compaction=lambda _: True
    )
    context = RunContextWrapper(context=None)
    agent = Agent(
        name="worker",
        model=ScriptedModel(
            steps=[
                ModelStep(
                    output=[get_text_message("reply")], usage=Usage(requests=1, total_tokens=tokens)
                )
                for tokens in (10, 42)
            ]
        ),
    )
    try:
        first = await Runner.run(agent, "first", session=session, context=context)
        await store.store_run_usage(first)
        original = await store.get_session_usage("main")
        assert original is not None and original["total_tokens"] == 10

        await store.create_branch_from_turn(1, branch_name="other")
        session.should_trigger_compaction = lambda _: False
        second = await Runner.run(agent, "second", session=session, context=context)
        await store.store_run_usage(second)
        client.responses.compact.assert_awaited_once()
        assert await store.get_session_usage("main") == original
        other = await store.get_session_usage("other")
        # The reused wrapper accumulates usage across both runs.
        assert other is not None and other["total_tokens"] == 52
    finally:
        store.close()


async def test_default_veto_keeps_usage_on_original_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "veto.db"
    store = AdvancedSQLiteSession(session_id="veto", db_path=path, create_tables=True)
    writer = AdvancedSQLiteSession(session_id="veto", db_path=path)
    client = MagicMock()
    session = OpenAIResponsesCompactionSession("veto", store, client=client)
    agent = Agent(
        name="worker",
        model=ScriptedModel(
            steps=[
                ModelStep(
                    output=[get_text_message("reply")], usage=Usage(requests=1, total_tokens=n)
                )
                for n in (10, 42)
            ]
        ),
    )
    candidates = session._ensure_compaction_candidates

    # Complete a separate turn between the first response append and the policy read.
    async def write_then_load(*args: Any, **kwargs: Any) -> Any:
        await writer.store_run_usage(await Runner.run(agent, "second", session=writer))
        return await candidates(*args, **kwargs)

    monkeypatch.setattr(session, "_ensure_compaction_candidates", write_then_load)
    try:
        result = await Runner.run(agent, "first", session=session)
        await store.store_run_usage(result)
        client.responses.compact.assert_not_called()
        turns = await writer.get_turn_usage()
        assert isinstance(turns, list)
        assert [(t["user_turn_number"], t["total_tokens"]) for t in turns] == [(1, 10), (2, 42)]
    finally:
        writer.close()
        store.close()
