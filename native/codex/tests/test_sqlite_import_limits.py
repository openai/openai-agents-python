"""Bound untrusted SQLite acquisition through the public reader and import API."""

import asyncio
import json
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock, patch

import pytest

from openai_agents import Agent
from openai_agents.classic import SQLiteSession
from openai_agents.codex import RunError, SQLiteSessionStorage
from openai_agents.codex.extensions import sqlite_import
from openai_agents.codex.extensions.sqlite_import import SQLiteHistory

from .test_sqlite_import import legacy_file


async def source_file(path, items, writer, encoding="UTF-8"):
    # The real SDK writes the released schema; the restricted variant omits its optional index.
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.execute("VACUUM")
    if writer == "sdk":
        session = SQLiteSession("invoice", path)
        try:
            await session.add_items(items)
        finally:
            session.close()
    else:
        legacy_file(path, items)
    return path


def payload_size(path):
    # Count independently from Python byte strings, including UTF-16, not SQL character length.
    with closing(sqlite3.connect(path)) as db:
        return sum(
            len(row[0])
            for row in db.execute(
                "SELECT CAST(message_data AS BLOB) FROM agent_messages WHERE session_id='invoice'"
            )
        )


@pytest.mark.parametrize("writer", ["sdk", "restricted"])
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
def test_byte_and_item_boundaries_preserve_the_whole_named_session(tmp_path, writer, encoding):
    items = [{"role": "user", "content": "é😀"}, {"role": "assistant", "content": "完整"}]

    async def run():
        path = await source_file(tmp_path / "source.sqlite", items, writer, encoding)
        with closing(sqlite3.connect(path)) as db, db:
            # Exercise actual multibyte storage instead of the writer's optional ASCII escaping.
            for number, item in enumerate(items):
                db.execute(
                    "UPDATE agent_messages SET message_data=? WHERE id=(SELECT id FROM "
                    "agent_messages WHERE session_id='invoice' ORDER BY id LIMIT 1 OFFSET ?)",
                    (json.dumps(item, ensure_ascii=False), number),
                )
        size = payload_size(path)
        original = path.read_bytes()
        history = await SQLiteHistory.read(
            path, session_id="invoice", source_version="0.26.2", max_bytes=size, max_items=2
        )
        (turn,) = json.loads(history.export())["turns"]
        assert [item["content"][0]["text"] for item in turn] == ["é😀", "完整"]
        for limits in (
            {"max_bytes": size - 1, "max_items": 2},
            {"max_bytes": size, "max_items": 1},
        ):
            with patch.object(sqlite_import, "_json", side_effect=AssertionError("parsed content")):
                with pytest.raises(RunError) as error:
                    await SQLiteHistory.read(
                        path, session_id="invoice", source_version="0.26.2", **limits
                    )
            assert error.value.code == "history_import_too_large"
            assert error.value.__context__ is None and error.value.__cause__ is None
        assert path.read_bytes() == original
        assert sorted(p.name for p in tmp_path.iterdir()) == [path.name]

    asyncio.run(run())


@pytest.mark.parametrize("writer", ["sdk", "restricted"])
@pytest.mark.parametrize("budget", ["bytes", "items"])
def test_default_limits_reject_before_decode_parse_approval_or_destination(
    tmp_path, writer, budget
):
    marker = "SYNTHETIC_PRIVATE_IMPORT"
    items = (
        [
            {"role": "user", "content": marker + "x" * (8 * 1024 * 1024)},
            {"role": "assistant", "content": "done"},
        ]
        if budget == "bytes"
        else [
            {"role": role, "content": marker} for _ in range(1025) for role in ("user", "assistant")
        ]
    )

    async def run():
        path = await source_file(tmp_path / "source.sqlite", items, writer)
        original = path.read_bytes()
        approve = AsyncMock(return_value=True)
        destination = tmp_path / "destination.sqlite"
        connect = sqlite3.connect

        def bounded_connection(*args, **kwargs):
            db = connect(*args, **kwargs)

            def decode_metadata(value):
                assert marker.encode() not in value, (
                    "SQLite decoded message content before rejection"
                )
                return value.decode()

            db.text_factory = decode_metadata
            return db

        with (
            patch.object(sqlite_import.sqlite3, "connect", side_effect=bounded_connection),
            patch.object(sqlite_import, "_json", side_effect=AssertionError("parsed content")),
            patch(
                "openai_agents.codex.engine.Engine.__aenter__",
                side_effect=AssertionError("engine opened"),
            ),
        ):
            with pytest.raises(RunError) as error:
                await Agent(model="offline").import_sqlite(
                    path,
                    session_id="invoice",
                    source_version="0.26.2",
                    storage=SQLiteSessionStorage(destination),
                    approve=approve,
                    environment=None,
                )
        assert error.value.code == "history_import_too_large"
        assert marker not in str(error.value)
        assert error.value.__cause__ is None and error.value.__context__ is None
        approve.assert_not_awaited()
        assert not destination.exists() and not list(tmp_path.glob("destination.sqlite*"))
        assert path.read_bytes() == original
        assert not list(tmp_path.glob("source.sqlite-*"))

    asyncio.run(run())


@pytest.mark.parametrize("writer", ["sdk", "restricted"])
def test_trusted_bounded_override_reads_every_message_without_a_window(tmp_path, writer):
    items = [
        {"role": role, "content": "kept"} for _ in range(1025) for role in ("user", "assistant")
    ]

    async def run():
        path = await source_file(tmp_path / "source.sqlite", items, writer)
        history = await SQLiteHistory.read(
            path,
            session_id="invoice",
            source_version="0.26.2",
            max_items=len(items),
            max_bytes=payload_size(path),
        )
        turns = json.loads(history.export())["turns"]
        assert len(turns) == 1025 and sum(map(len, turns)) == len(items)
        assert all(item["content"][0]["text"] == "kept" for turn in turns for item in turn)

    asyncio.run(run())


@pytest.mark.parametrize("writer", ["sdk", "restricted"])
def test_pre_read_override_uses_existing_public_agent_import(mock_model, tmp_path, writer):
    items = [{"role": "user", "content": "whole"}, {"role": "assistant", "content": "kept"}]

    async def run():
        path = await source_file(tmp_path / "source.sqlite", items, writer)
        history = await SQLiteHistory.read(
            path,
            session_id="invoice",
            source_version="0.26.2",
            max_items=2,
            max_bytes=payload_size(path),
        )
        approve = AsyncMock(return_value=True)
        state = await Agent(model="offline").import_sqlite(
            history,
            session_id="invoice",
            source_version="0.26.2",
            storage=SQLiteSessionStorage(tmp_path / "destination.sqlite"),
            approve=approve,
            environment=None,
        )
        assert (
            state.session_id == "invoice" and state["sdk_settings"]["sqlite_import"]["version"] == 1
        )
        (turn,) = approve.await_args.args
        assert [item["content"][0]["text"] for item in turn] == ["whole", "kept"]
        assert approve.await_count == 1 and not mock_model.requests

    asyncio.run(run())


@pytest.mark.parametrize("name, ceiling", [("max_bytes", 64 * 1024 * 1024), ("max_items", 100_000)])
@pytest.mark.parametrize(
    "value",
    [None, True, False, 0, -1, 1.5, float("inf"), float("nan"), "2", 2**10000],
    ids=[
        "none",
        "true",
        "false",
        "zero",
        "negative",
        "fraction",
        "infinite",
        "nan",
        "string",
        "huge",
    ],
)
def test_invalid_limits_fail_before_any_file_read(tmp_path, name, ceiling, value):
    async def run():
        with patch.object(
            sqlite_import.sqlite3, "connect", side_effect=AssertionError("opened DB")
        ):
            for invalid in (value, ceiling + 1):
                with pytest.raises(ValueError, match=name):
                    await SQLiteHistory.read(
                        tmp_path / "absent.sqlite",
                        session_id="invoice",
                        source_version="0.26.2",
                        **{name: invalid},
                    )
        assert not list(tmp_path.iterdir())

    asyncio.run(run())


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
@pytest.mark.parametrize("payload", ["nul", "invalid_utf8", "blob"])
def test_private_oversized_or_invalid_rows_fail_closed(tmp_path, encoding, payload):
    async def run():
        path = await source_file(tmp_path / "source.sqlite", [], "restricted", encoding)
        with closing(sqlite3.connect(path)) as db, db:
            if payload == "nul":
                db.execute(
                    "INSERT INTO agent_messages(session_id,message_data) VALUES ('invoice', ?)",
                    ('{"role":"user"}\x00' + "x" * 5000,),
                )
            elif payload == "invalid_utf8":
                db.execute(
                    "INSERT INTO agent_messages(session_id,message_data) "
                    "VALUES ('invoice', CAST(? AS TEXT))",
                    (bytes([0x80]) * 5000,),
                )
            else:
                db.execute(
                    "INSERT INTO agent_messages(session_id,message_data) VALUES ('invoice', ?)",
                    (bytes(5000),),
                )
        with patch.object(sqlite_import, "_json", side_effect=AssertionError("parsed content")):
            with pytest.raises(RunError) as error:
                await SQLiteHistory.read(
                    path, session_id="invoice", source_version="0.26.2", max_bytes=1000
                )
        assert error.value.code in {"history_import_too_large", "unsupported_history"}
        assert error.value.__cause__ is None and error.value.__context__ is None

    asyncio.run(run())


def test_bounded_fallback_and_single_read_only_transaction(tmp_path, monkeypatch):
    async def run():
        path = await source_file(
            tmp_path / "source.sqlite",
            [{"role": "user", "content": "whole"}, {"role": "assistant", "content": "kept"}],
            "sdk",
            "UTF-16le",
        )
        original = path.read_bytes()
        size = payload_size(path)
        connects, selections = [], []
        connect = sqlite3.connect

        class TrackedConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if "agent_messages WHERE" in sql:
                    selections.append(
                        (self.in_transaction, self.execute("PRAGMA query_only").fetchone()[0])
                    )
                return super().execute(sql, parameters)

        def tracked(*args, **kwargs):
            connects.append(args[0])
            return connect(*args, factory=TrackedConnection, **kwargs)

        monkeypatch.setattr(sqlite_import.sqlite3, "sqlite_version_info", (3, 42, 0))
        monkeypatch.setattr(sqlite_import.sqlite3, "connect", tracked)
        history = await SQLiteHistory.read(
            path, session_id="invoice", source_version="0.26.2", max_bytes=size, max_items=2
        )
        assert len(connects) == 1 and "mode=ro&immutable=1" in connects[0]
        assert selections == [(True, 1), (True, 1)]
        assert len(json.loads(history.export())["turns"][0]) == 2
        assert path.read_bytes() == original
        assert sorted(p.name for p in tmp_path.iterdir()) == [path.name]

    asyncio.run(run())


@pytest.mark.parametrize("writer", ["sdk", "restricted"])
def test_trusted_byte_override_preserves_a_large_whole_turn(tmp_path, writer):
    text = "x" * (8 * 1024 * 1024)

    async def run():
        path = await source_file(
            tmp_path / "source.sqlite",
            [{"role": "user", "content": text}, {"role": "assistant", "content": "done"}],
            writer,
        )
        size = payload_size(path)
        assert size > 8 * 1024 * 1024
        history = await SQLiteHistory.read(
            path, session_id="invoice", source_version="0.26.2", max_bytes=size, max_items=2
        )
        (turn,) = json.loads(history.export())["turns"]
        assert turn[0]["content"][0]["text"] == text
        assert turn[1]["content"][0]["text"] == "done"

    asyncio.run(run())


def test_sql_null_record_fails_before_parsing(tmp_path):
    async def run():
        path = await source_file(tmp_path / "source.sqlite", [], "restricted")
        # An untrusted file can lie about NOT NULL: insert under a weak schema, then restore DDL.
        with closing(sqlite3.connect(path)) as db, db:
            (schema,) = db.execute(
                "SELECT sql FROM sqlite_master WHERE name='agent_messages'"
            ).fetchone()
            db.execute("PRAGMA writable_schema=ON")
            db.execute(
                "UPDATE sqlite_master SET sql=? WHERE name='agent_messages'",
                (schema.replace("message_data TEXT NOT NULL", "message_data TEXT"),),
            )
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "INSERT INTO agent_messages(session_id,message_data) VALUES ('invoice', NULL)"
            )
            db.execute("PRAGMA writable_schema=ON")
            db.execute("UPDATE sqlite_master SET sql=? WHERE name='agent_messages'", (schema,))
        with patch.object(sqlite_import, "_json", side_effect=AssertionError("parsed content")):
            with pytest.raises(RunError) as error:
                await SQLiteHistory.read(path, session_id="invoice", source_version="0.26.2")
        assert error.value.code == "unsupported_history"
        assert error.value.__cause__ is None and error.value.__context__ is None

    asyncio.run(run())


def test_legacy_sqlite_without_a_bounded_backend_fails_closed(tmp_path, monkeypatch):
    async def run():
        path = await source_file(tmp_path / "source.sqlite", [], "restricted")
        connect = sqlite3.connect

        class NoLimitConnection(sqlite3.Connection):
            setlimit = None

        def without_limits(*args, **kwargs):
            return connect(*args, factory=NoLimitConnection, **kwargs)

        monkeypatch.setattr(sqlite_import.sqlite3, "sqlite_version_info", (3, 42, 0))
        monkeypatch.setattr(sqlite_import.sqlite3, "connect", without_limits)
        with patch.object(sqlite_import, "_json", side_effect=AssertionError("parsed content")):
            with pytest.raises(RunError) as error:
                await SQLiteHistory.read(path, session_id="invoice", source_version="0.26.2")
        assert error.value.code == "unsupported_history"

    asyncio.run(run())


def test_unselected_private_rows_do_not_consume_the_selected_budget(tmp_path):
    async def run():
        path = await source_file(
            tmp_path / "source.sqlite",
            [{"role": "user", "content": "whole"}, {"role": "assistant", "content": "kept"}],
            "restricted",
        )
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "UPDATE agent_messages SET message_data=? WHERE session_id='other'",
                ("SYNTHETIC_NOT_SELECTED" * 10000,),
            )
        history = await SQLiteHistory.read(
            path,
            session_id="invoice",
            source_version="0.26.2",
            max_bytes=payload_size(path),
            max_items=2,
        )
        assert "NOT_SELECTED" not in history.export()

    asyncio.run(run())


def export_data(text="kept", count=2):
    turns = [
        [
            {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}
            for role, kind in (("user", "input_text"), ("assistant", "output_text"))
        ]
        for _ in range(count // 2)
    ]
    return json.dumps(
        {"version": 1, "source_version": "0.26.2", "session_id": "invoice", "turns": turns}
    )


@pytest.mark.parametrize("budget", ["bytes", "items"])
def test_export_limits_precede_decode_and_copy(budget):
    data = export_data("private" * (2**20)) if budget == "bytes" else export_data(count=2050)
    with (
        patch.object(sqlite_import, "_json", side_effect=AssertionError("decoded")),
        patch.object(sqlite_import, "deepcopy", side_effect=AssertionError("copied")),
        pytest.raises(RunError) as error,
    ):
        SQLiteHistory.from_export(data)
    assert error.value.code == "history_import_too_large"
    assert error.value.__context__ is None and error.value.__cause__ is None


@pytest.mark.parametrize("ensure_ascii", [True, False])
def test_export_byte_boundary_and_real_message_accounting(ensure_ascii):
    # Quotes, escaped backslashes and JSON-looking names inside text are ordinary content.
    value = json.loads(export_data('é😀\\"turns": [[{}, {}]], "unknown": null'))
    value["turns"][0][0]["content"].append({"type": "input_text", "text": "second part"})
    value = dict(reversed(list(value.items())))
    data = json.dumps(value, ensure_ascii=ensure_ascii).replace('"turns":', '"t\\u0075rns":', 1)
    size = len(data.encode("utf-8"))
    history = SQLiteHistory.from_export(data, max_bytes=size, max_items=2)
    assert json.loads(history.export()) == value
    for limits in ({"max_bytes": size - 1, "max_items": 2}, {"max_bytes": size, "max_items": 1}):
        with patch.object(sqlite_import, "_json", side_effect=AssertionError("decoded")):
            with pytest.raises(RunError) as error:
                SQLiteHistory.from_export(data, **limits)
        assert error.value.code == "history_import_too_large"
        assert error.value.__context__ is None


@pytest.mark.parametrize("name, ceiling", [("max_bytes", 64 * 1024 * 1024), ("max_items", 100_000)])
@pytest.mark.parametrize("value", [None, True, 0, 1.5])
def test_export_invalid_limits_precede_decoding(name, ceiling, value):
    with patch.object(sqlite_import, "_json", side_effect=AssertionError("decoded")):
        with pytest.raises(ValueError, match=name):
            SQLiteHistory.from_export(export_data(), **{name: value})
        with pytest.raises(ValueError, match=name):
            SQLiteHistory.from_export(export_data(), **{name: ceiling + 1})


@pytest.mark.parametrize("shape", ["nested", "primitives", "empty_turns"])
def test_export_costly_structure_rejected_before_decoder(shape):
    if shape == "nested":
        data = '{"turns":[[{"content":' + "[" * 1000 + "0" + "]" * 1000 + "}]]}"
        code = "unsupported_history"
    else:
        entries = "null," * 2050 if shape == "primitives" else "[]," * 2050
        turns = "[[" + entries[:-1] + "]]" if shape == "primitives" else "[" + entries[:-1] + "]"
        data = (
            '{"version":1,"source_version":"0.26.2","session_id":"invoice","turns":' + turns + "}"
        )
        code = "history_import_too_large"
    with patch.object(sqlite_import, "_json", side_effect=AssertionError("decoded")):
        with pytest.raises(RunError) as error:
            SQLiteHistory.from_export(data)
    assert error.value.code == code
    assert error.value.__context__ is None


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data[:-1],
        lambda data: data.replace('"kept"', '"bad\\q"', 1),
        lambda data: data.replace('"version": 1', '"version": 1, "version": 1'),
        lambda data: data.replace('"version": 1', '"unknown": null, "version": 1'),
    ],
)
def test_export_preflight_keeps_json_and_object_validation(change):
    with pytest.raises(RunError) as error:
        SQLiteHistory.from_export(change(export_data()))
    assert error.value.code == "unsupported_history"
    assert error.value.__context__ is None and error.value.__cause__ is None


@pytest.mark.parametrize("version", ["0.26.0", "0.26.1", "0.26.2"])
def test_export_preserves_function_argument_values_and_order(version):
    value = json.loads(export_data("é😀"))
    value["source_version"] = version
    arguments = json.dumps({"unknown": [None, True, 1.25, {"turns": 'é\\"[]'}]})
    value["turns"][0][1:1] = [
        {"type": "function_call", "call_id": "old", "name": "visit", "arguments": arguments},
        {"type": "function_call_output", "call_id": "old", "output": '"turns": []'},
    ]
    history = SQLiteHistory.from_export(json.dumps(value, ensure_ascii=False), max_items=4)
    assert json.loads(history.export()) == value
    assert SQLiteHistory.from_export(history.export(), max_items=4).export() == history.export()


@pytest.mark.parametrize("budget", ["bytes", "items", "unicode", "read"])
def test_export_trusted_limits_survive_public_import_revalidation(mock_model, tmp_path, budget):
    if budget == "bytes":
        data = export_data("a" * (4 * 1024 * 1024))
        limits = {"max_bytes": len(data.encode("utf-8"))}
    elif budget in ("items", "read"):
        data = export_data(count=2050)
        limits = {"max_items": 2050}
    else:
        data = json.dumps(json.loads(export_data("é😀")), ensure_ascii=False, separators=(",", ":"))
        limits = {"max_bytes": len(data.encode("utf-8")), "max_items": 2}
    history = SQLiteHistory.from_export(data, **limits)
    expected = json.loads(data)["turns"]

    async def run():
        imported_history = history
        if budget == "read":
            path = legacy_file(
                tmp_path / "source.sqlite", [item for turn in expected for item in turn]
            )
            original = path.read_bytes()
            imported_history = await SQLiteHistory.read(
                path, session_id="invoice", source_version="0.26.2", max_items=2050
            )
        approve = AsyncMock(return_value=True)
        state = await Agent(model="offline").import_sqlite(
            imported_history,
            session_id="invoice",
            source_version="0.26.2",
            storage=SQLiteSessionStorage(tmp_path / "destination.sqlite"),
            approve=approve,
            environment=None,
        )
        assert state.session_id == "invoice"
        assert [call.args[0] for call in approve.await_args_list] == expected
        assert not mock_model.requests
        if budget == "read":
            assert path.read_bytes() == original

    asyncio.run(run())


def test_export_public_import_revalidation_rejects_before_review(tmp_path):
    # The public constructor can provide history directly; import still checks its default budget.
    value = json.loads(export_data(count=2050))
    history = SQLiteHistory("invoice", value["turns"], source_version="0.26.2")
    approve = AsyncMock(return_value=True)

    async def run():
        with patch.object(sqlite_import, "_json", side_effect=AssertionError("decoded")):
            with pytest.raises(RunError) as error:
                await Agent(model="offline").import_sqlite(
                    history,
                    session_id="invoice",
                    source_version="0.26.2",
                    storage=SQLiteSessionStorage(tmp_path / "destination.sqlite"),
                    approve=approve,
                    environment=None,
                )
        assert error.value.code == "history_import_too_large"
        assert not approve.await_count
        assert not list(tmp_path.iterdir())

    asyncio.run(run())
