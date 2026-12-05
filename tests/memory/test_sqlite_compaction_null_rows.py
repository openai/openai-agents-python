from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agents import Agent, RunConfig, Runner, SQLiteSession, TResponseInputItem
from agents.memory import OpenAIResponsesCompactionSession
from agents.run_config import CallModelData, ModelInputData
from agents.testing import ScriptedModel
from tests.test_responses import get_text_message

pytestmark = pytest.mark.asyncio

SUMMARY: TResponseInputItem = {
    "type": "compaction",
    "id": "cmp",
    "encrypted_content": "synthetic-summary",
}


@pytest.fixture
def backend(tmp_path: Path):
    session = SQLiteSession("null-compaction", tmp_path / "history.db")
    yield session
    session.close()


def raw_rows(backend: SQLiteSession) -> list[tuple[int, str]]:
    with sqlite3.connect(backend.db_path) as conn:
        return conn.execute(
            "SELECT id, message_data FROM agent_messages WHERE session_id = ? ORDER BY id",
            (backend.session_id,),
        ).fetchall()


def append_raw(backend: SQLiteSession, payloads: list[str]) -> None:
    with sqlite3.connect(backend.db_path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO agent_sessions (session_id) VALUES (?)", (backend.session_id,)
        )
        conn.executemany(
            "INSERT INTO agent_messages (session_id, message_data) VALUES (?, ?)",
            [(backend.session_id, payload) for payload in payloads],
        )


def compaction_session(backend: Any, **kwargs: Any):
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[SUMMARY]))
    session = OpenAIResponsesCompactionSession(
        backend.session_id,
        backend,
        client=client,
        should_trigger_compaction=lambda _: True,
        **kwargs,
    )
    return session, client


@pytest.mark.parametrize("stream_first", [False, True])
async def test_auto_compaction_keeps_null_rows_across_mixed_runs(
    backend: SQLiteSession, stream_first: bool
) -> None:
    # Persisted rows, rather than a new write-side validation policy, are the boundary under test.
    append_raw(
        backend,
        [
            json.dumps({"role": "user", "content": "older"}),
            "null",
            json.dumps({"role": "assistant", "content": "latest"}),
        ],
    )
    retained = [(row_id, data) for row_id, data in raw_rows(backend) if data == "null"]
    session, client = compaction_session(backend, compaction_mode="previous_response_id")
    agent = Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("done")]] * 2))
    for stream in (stream_first, not stream_first):
        if stream:
            result = Runner.run_streamed(agent, "continue", session=session)
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, "continue", session=session)
        assert await backend.get_items() == [SUMMARY]
        assert [(row_id, data) for row_id, data in raw_rows(backend) if data == "null"] == retained
    assert client.responses.compact.await_count == 2
    assert all(
        "previous_response_id" in call.kwargs for call in client.responses.compact.call_args_list
    )


async def test_auto_compaction_maps_limited_history_to_physical_rows(
    backend: SQLiteSession,
) -> None:
    original: list[TResponseInputItem] = [
        {"role": "user", "content": f"history {index}"} for index in range(10)
    ]
    for item in original:
        append_raw(backend, [json.dumps(item), "null", "null"])
    before = raw_rows(backend)
    snapshot = await backend._get_compaction_snapshot(8)
    assert snapshot is not None
    assert snapshot.items == original[-2:]
    assert not snapshot.complete
    session, client = compaction_session(backend, compaction_mode="input")
    reply = get_text_message("done")
    await Runner.run(
        Agent(name="worker", model=ScriptedModel(steps=[[reply]])),
        "continue",
        session=session,
        run_config=RunConfig(session_settings={"limit": 5}),
    )
    client.responses.compact.assert_awaited_once()
    assert client.responses.compact.call_args.kwargs["input"] == original[-2:] + [
        {"role": "user", "content": "continue"},
        reply.model_dump(exclude_unset=True),
    ]
    assert await backend.get_items() == original[:-2] + [SUMMARY]
    retained = before[: 8 * 3] + [row for row in before[8 * 3 :] if row[1] == "null"]
    assert raw_rows(backend)[:-1] == retained


@pytest.mark.parametrize("change", ["append-null", "null-to-item", "null-payload", "row-id"])
async def test_auto_compaction_rejects_any_changed_captured_row(
    backend: SQLiteSession, change: str
) -> None:
    for index in range(6):
        append_raw(backend, [json.dumps({"role": "user", "content": str(index)}), "null"])
    session, client = compaction_session(backend, compaction_mode="input")
    expected: list[tuple[int, str]] = []

    def mutate() -> None:
        rows = raw_rows(backend)
        with sqlite3.connect(backend.db_path) as conn:
            if change == "append-null":
                conn.execute(
                    "INSERT INTO agent_messages (session_id, message_data) VALUES (?, 'null')",
                    (backend.session_id,),
                )
            elif change == "row-id":
                row_id, payload = rows[-3]
                conn.execute("DELETE FROM agent_messages WHERE id = ?", (row_id,))
                conn.execute(
                    "INSERT INTO agent_messages (session_id, message_data) VALUES (?, ?)",
                    (backend.session_id, payload),
                )
            else:
                row_id, _ = rows[-3]
                payload = (
                    " null "
                    if change == "null-payload"
                    else json.dumps({"role": "user", "content": "concurrent rewrite"})
                )
                conn.execute(
                    "UPDATE agent_messages SET message_data = ? WHERE id = ?", (payload, row_id)
                )

    async def compact(**kwargs: Any):
        # A separate connection changes storage while the compaction request is outstanding.
        await asyncio.to_thread(mutate)
        expected.extend(raw_rows(backend))
        return SimpleNamespace(output=[SUMMARY])

    client.responses.compact.side_effect = compact
    await Runner.run(
        Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("done")]])),
        "continue",
        session=session,
        run_config=RunConfig(session_settings={"limit": 1}),
    )
    client.responses.compact.assert_awaited_once()
    assert raw_rows(backend) == expected


async def test_explicit_compaction_retains_existing_whole_history_behavior(
    backend: SQLiteSession,
) -> None:
    append_raw(backend, ["null", json.dumps({"role": "user", "content": "visible"}), "null"])
    session, client = compaction_session(backend, compaction_mode="input")
    await session.run_compaction({"force": True})
    client.responses.compact.assert_awaited_once()
    assert client.responses.compact.call_args.kwargs["input"] == [
        {"role": "user", "content": "visible"}
    ]
    assert [json.loads(data) for _, data in raw_rows(backend)] == [SUMMARY]


async def test_ordinary_snapshot_allows_unrelated_prefix_rewrite(backend: SQLiteSession) -> None:
    original: list[TResponseInputItem] = [
        {"role": "user", "content": str(index)} for index in range(4)
    ]
    await backend.add_items(original)
    session, client = compaction_session(backend, compaction_mode="input")
    retained: list[tuple[int, str]] = []

    async def compact(**kwargs: Any):
        with sqlite3.connect(backend.db_path) as conn:
            row_id = raw_rows(backend)[2][0]
            conn.execute(
                "UPDATE agent_messages SET message_data = ? WHERE id = ?",
                (json.dumps({"role": "user", "content": "rewritten prefix"}), row_id),
            )
        retained.extend(raw_rows(backend)[:3])
        return SimpleNamespace(output=[SUMMARY])

    client.responses.compact.side_effect = compact
    await Runner.run(
        Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("done")]])),
        "continue",
        session=session,
        run_config=RunConfig(session_settings={"limit": 1}),
    )
    client.responses.compact.assert_awaited_once()
    assert raw_rows(backend)[:-1] == retained
    assert await backend.get_items() == original[:2] + [
        {"role": "user", "content": "rewritten prefix"},
        SUMMARY,
    ]


@pytest.mark.parametrize("append_during_compaction", [False, True])
async def test_null_window_does_not_reach_malformed_prefix_or_use_legacy_replacement(
    backend: SQLiteSession, append_during_compaction: bool
) -> None:
    append_raw(
        backend,
        ["malformed json"] + ["null"] * 6 + [json.dumps({"role": "user", "content": "old"})],
    )
    session, client = compaction_session(backend, compaction_mode="input")
    expected: list[tuple[int, str]] = []

    async def compact(**kwargs: Any):
        if append_during_compaction:
            await backend.add_items([{"role": "user", "content": "concurrent append"}])
        expected.extend(raw_rows(backend))
        return SimpleNamespace(output=[SUMMARY])

    client.responses.compact.side_effect = compact
    await Runner.run(
        Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("done")]])),
        "continue",
        session=session,
    )
    client.responses.compact.assert_awaited_once()
    after = raw_rows(backend)
    if append_during_compaction:
        assert after == expected
    else:
        assert after[:-1] == expected[:7]
        assert json.loads(after[-1][1]) == SUMMARY


async def test_null_only_snapshot_and_declined_auto_compaction_do_not_delete_rows(
    backend: SQLiteSession,
) -> None:
    append_raw(backend, ["null"] * 12)
    before = raw_rows(backend)
    snapshot = await backend._get_compaction_snapshot(3)
    assert snapshot is not None
    assert snapshot.items == []
    assert not snapshot.complete
    assert not await snapshot.replace_suffix(0, [SUMMARY])
    assert raw_rows(backend) == before
    session, client = compaction_session(backend)
    session.should_trigger_compaction = lambda _: False
    await Runner.run(
        Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("done")]])),
        "continue",
        session=session,
    )
    client.responses.compact.assert_not_awaited()
    assert raw_rows(backend)[: len(before)] == before


async def test_snapshot_preserves_falsey_items_and_malformed_json_fallback(
    backend: SQLiteSession,
) -> None:
    append_raw(backend, ["false", "0", "[]", '""', "null"])
    before = raw_rows(backend)
    snapshot = await backend._get_compaction_snapshot(10)
    assert snapshot is not None
    assert snapshot.items == [False, 0, [], ""]
    assert snapshot.complete
    assert not await snapshot.replace_suffix(len(snapshot.items), [])
    assert raw_rows(backend) == before
    append_raw(backend, ["malformed json"])
    assert await backend._get_compaction_snapshot(10) is None
    after = raw_rows(backend)
    assert after[:-1] == before
    assert after[-1][1] == "malformed json"


@pytest.mark.parametrize("outer", [False, True])
async def test_encrypted_compaction_preserves_nulls_and_wrong_key_barrier(
    backend: SQLiteSession, outer: bool
) -> None:
    from agents.extensions.memory.encrypt_session import EncryptedSession

    encrypted = EncryptedSession(backend.session_id, backend, encryption_key="synthetic-key")
    compaction, client = compaction_session(backend if outer else encrypted)
    session = (
        EncryptedSession(backend.session_id, compaction, encryption_key="synthetic-key")
        if outer
        else compaction
    )
    await session.add_items([{"role": "user", "content": "protected prefix"}])
    other = EncryptedSession(backend.session_id, backend, encryption_key="other-synthetic-key")
    await other.add_items([{"role": "user", "content": "wrong key"}])
    protected = raw_rows(backend)
    append_raw(backend, ["null"])
    await session.add_items([{"role": "user", "content": "visible suffix"}])
    append_raw(backend, ["null"])
    nulls = [(row_id, data) for row_id, data in raw_rows(backend) if data == "null"]
    reply = get_text_message("done")
    await Runner.run(
        Agent(name="worker", model=ScriptedModel(steps=[[reply]])),
        "continue",
        session=session,
    )
    client.responses.compact.assert_awaited_once()
    assert client.responses.compact.call_args.kwargs["input"] == [
        {"role": "user", "content": "visible suffix"},
        {"role": "user", "content": "continue"},
        reply.model_dump(exclude_unset=True),
    ]
    assert raw_rows(backend)[:-1] == protected + nulls
    assert await encrypted.get_items() == [{"role": "user", "content": "protected prefix"}, SUMMARY]


async def test_long_null_tail_stays_bounded_and_skips_full_history_compaction(
    backend: SQLiteSession,
) -> None:
    append_raw(backend, [json.dumps({"role": "user", "content": "older"})] + ["null"] * 100)
    before = raw_rows(backend)
    snapshot = await backend._get_compaction_snapshot(3)
    assert snapshot is not None
    assert snapshot.items == []
    assert not snapshot.complete
    session, client = compaction_session(backend, compaction_mode="previous_response_id")
    await Runner.run(
        Agent(name="worker", model=ScriptedModel(steps=[[get_text_message("done")]])),
        "continue",
        session=session,
    )
    client.responses.compact.assert_not_awaited()
    assert raw_rows(backend)[: len(before)] == before


async def test_filtered_model_history_maps_partial_start_after_null(backend: SQLiteSession) -> None:
    original: list[TResponseInputItem] = [{"role": "user", "content": "stored history"}]
    await backend.add_items(original)
    append_raw(backend, ["null"])
    before = raw_rows(backend)
    session, client = compaction_session(backend, compaction_mode="input")

    def rewrite(data: CallModelData[Any]) -> ModelInputData:
        items = list(data.model_data.input)
        items[0] = {"role": "user", "content": "model-only rewrite"}
        return ModelInputData(input=items, instructions=data.model_data.instructions)

    reply = get_text_message("done")
    await Runner.run(
        Agent(name="worker", model=ScriptedModel(steps=[[reply]])),
        "continue",
        session=session,
        run_config=RunConfig(call_model_input_filter=rewrite),
    )
    assert client.responses.compact.call_args.kwargs["input"] == [
        {"role": "user", "content": "continue"},
        reply.model_dump(exclude_unset=True),
    ]
    assert raw_rows(backend)[:-1] == before
    assert await backend.get_items() == original + [SUMMARY]
