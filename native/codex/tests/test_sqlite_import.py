"""Import the v0 SQLite file/name boundary through the current public Agent."""

import asyncio
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from openai_agents import Agent
from openai_agents.codex import (
    ApprovalRequest,
    Hook,
    LocalEnvironment,
    ModelProvider,
    RunError,
    SQLiteSessionStorage,
    function_tool,
)
from openai_agents.codex._settings import SessionSettings, settings_for
from openai_agents.codex.extensions.sqlite_import import SQLiteHistory

from .classic_sqlite_fixtures import approval_file, completed_history_file, historical_file

# Synthetic validation cases use the completed v0 text/function record shapes.
# Success cases use the readable copy of the released writer's SQLite rows.
CLASSIC = [
    {"content": "Which invoice did we visit?", "role": "user"},
    {
        "arguments": '{"number":35}',
        "call_id": "seed",
        "name": "visit",
        "type": "function_call",
        "id": "seed",
    },
    {"call_id": "seed", "output": "invoice-35", "type": "function_call_output"},
    {
        "id": "scripted-message",
        "content": [
            {
                "annotations": [],
                "text": "Recorded the invoice.",
                "type": "output_text",
                "logprobs": [],
            }
        ],
        "role": "assistant",
        "status": "completed",
        "type": "message",
    },
]


def legacy_file(path, items=None, session_id="invoice"):
    # Build selected test rows against the published default SQLite schema.
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE agent_sessions (session_id TEXT PRIMARY KEY, "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        db.execute(
            "CREATE TABLE agent_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "session_id TEXT NOT NULL, message_data TEXT NOT NULL, "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "FOREIGN KEY(session_id) REFERENCES agent_sessions(session_id) ON DELETE CASCADE)"
        )
        db.executemany(
            "INSERT INTO agent_sessions(session_id) VALUES (?)", [(session_id,), ("other",)]
        )
        db.execute(
            "INSERT INTO agent_messages(session_id,message_data) VALUES ('other', ?)",
            (json.dumps({"role": "user", "content": "Not selected"}),),
        )
        db.executemany(
            "INSERT INTO agent_messages(session_id,message_data) VALUES (?,?)",
            [(session_id, json.dumps(item)) for item in (CLASSIC if items is None else items)],
        )
    return path


async def allow(_turn):
    return True


def test_reader_exports_named_file_in_order_without_touching_source(tmp_path):
    source = historical_file(tmp_path / "v0.sqlite")
    original = source.read_bytes()

    async def run():
        history = await SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2")
        exported = json.loads(history.export())
        assert exported["version"] == 1 and exported["source_version"] == "0.26.2"
        assert exported["session_id"] == "invoice"
        turn, followup = exported["turns"]
        assert turn[0]["content"] == [{"type": "input_text", "text": CLASSIC[0]["content"]}]
        assert [item["call_id"] for item in turn[1:3]] == ["seed", "seed"]
        assert turn[1]["arguments"] == CLASSIC[1]["arguments"]
        assert turn[2]["output"] == "invoice-35"
        assert turn[-1]["id"] == "scripted-message"
        assert followup[0]["content"][0]["text"] == "Which number?"
        assert followup[-1]["content"][0]["text"] == "Invoice 35."
        assert "Not selected" not in history.export()
        turn.clear()
        assert len(json.loads(history.export())["turns"][0]) == 4
        assert "api_key" not in history.export() and str(source) not in history.export()

    asyncio.run(run())
    assert source.read_bytes() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["v0.sqlite"]


def test_runner_preamble_exports_and_continues_without_replaying_calls(mock_model, tmp_path):
    from openai_agents.classic import (
        Agent as ClassicAgent,
        RunConfig,
        Runner,
        SQLiteSession,
        function_tool as classic_tool,
    )
    from openai_agents.classic.testing import ScriptedModel, assistant_message, function_call
    from openai_agents.classic.tracing import set_trace_provider, setup as trace_setup
    from openai_agents.classic.tracing.provider import DefaultTraceProvider

    source = tmp_path / "v0.sqlite"
    destination = tmp_path / "native.sqlite"
    old_writes, new_writes, disclosed = [], [], []

    @classic_tool
    def visit(number: int) -> str:
        old_writes.append(number)
        return f"invoice-{number}"

    @function_tool(name_override="visit")
    def current_visit(number: int) -> str:
        new_writes.append(number)
        return "Unexpected replay"

    async def approve(turn):
        disclosed.append(turn)
        return True

    async def run():
        previous_provider = trace_setup.GLOBAL_TRACE_PROVIDER
        provider = DefaultTraceProvider()
        set_trace_provider(provider)
        session = SQLiteSession("invoice", source)
        try:
            model = ScriptedModel(
                [
                    [
                        assistant_message("Checking the invoice."),
                        function_call("visit", {"number": 35}, call_id="seed"),
                    ],
                    [assistant_message("Recorded the invoice.")],
                ]
            )
            result = await Runner.run(
                ClassicAgent(name="fixture", model=model, tools=[visit]),
                "Check the invoice.",
                session=session,
                run_config=RunConfig(tracing_disabled=True),
            )
            assert result.final_output == "Recorded the invoice."
            assert old_writes == [35] and not result.interruptions
            model.assert_complete()
            records = await session.get_items()
        finally:
            session.close()
            provider.shutdown()
            trace_setup.GLOBAL_TRACE_PROVIDER = previous_provider

        original = source.read_bytes()
        history = await SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2")
        exported = history.export()
        (turn,) = json.loads(exported)["turns"]
        expected = _history_tokens(records)
        assert [item["type"] for item in turn] == [
            "message",
            "message",
            "function_call",
            "function_call_output",
            "message",
        ]
        assert _history_tokens(turn) == expected
        restored = SQLiteHistory.from_export(exported)
        assert restored.export() == exported
        agent = Agent(model="offline", tools=[current_visit], subagents=False)
        checkpoint = await agent.import_sqlite(
            restored,
            session_id="invoice",
            source_version="0.26.2",
            storage=SQLiteSessionStorage(destination),
            approve=approve,
            environment=None,
        )
        assert not mock_model.requests and not new_writes
        assert len(disclosed) == 1 and _history_tokens(disclosed[0]) == expected
        mock_model.reply("The invoice was 35.")
        result = await agent.run(
            "Which invoice?",
            storage=SQLiteSessionStorage(destination),
            session_id="invoice",
            environment=None,
        )
        assert result.final_output == "The invoice was 35."
        assert result.state.thread_id == checkpoint.thread_id
        expected = expected + [("user", "Which invoice?")]
        actual = _history_tokens(mock_model.requests[0]["input"])
        assert [token for token in actual if token in expected] == expected
        assert old_writes == [35] and not new_writes
        assert source.read_bytes() == original
        assert not list(tmp_path.glob("v0.sqlite-*"))

    asyncio.run(asyncio.wait_for(run(), timeout=30))


@pytest.mark.parametrize(
    "items",
    [
        [CLASSIC[0], {"role": "assistant", "content": "Checking."}, CLASSIC[1]],
        [CLASSIC[0], {"role": "assistant", "content": "Checking."}, CLASSIC[1], CLASSIC[-1]],
        [
            CLASSIC[0],
            {"role": "assistant", "content": "Checking."},
            CLASSIC[1],
            CLASSIC[0],
            CLASSIC[2],
            CLASSIC[-1],
        ],
        CLASSIC
        + [
            CLASSIC[0],
            {"role": "assistant", "content": "Checking."},
            {**CLASSIC[1], "call_id": "new", "id": "new"},
            CLASSIC[2],
            CLASSIC[-1],
        ],
    ],
    ids=["pending", "pending-before-assistant", "pending-across-user", "stale-result"],
)
def test_preamble_cannot_complete_pending_or_mismatched_calls(tmp_path, items):
    source = legacy_file(tmp_path / "v0.sqlite", items)
    original = source.read_bytes()
    with pytest.raises(RunError) as error:
        asyncio.run(SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2"))
    assert error.value.code == "unsupported_history"
    assert source.read_bytes() == original


@pytest.mark.parametrize("version", ["0.26.0", "0.26.1", "0.26.2"])
def test_released_sqlite_versions_preserve_the_selected_session(mock_model, tmp_path, version):
    # All three released SQLiteSession writers produced these rows with add_items().
    # Their default schemas and JSON match. The database does not store the SDK version.
    rows = [
        {"role": "user", "content": "Do I need an umbrella?"},
        {
            "type": "function_call",
            "call_id": "fc1",
            "name": "get_weather",
            "arguments": '{"city":"Seattle"}',
        },
        {"type": "function_call_output", "call_id": "fc1", "output": "rain"},
        {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [
                {"type": "output_text", "text": "Yes, rain is expected.", "annotations": []}
            ],
        },
    ]
    source = legacy_file(tmp_path / "weather.db", rows, "seattle")
    original = source.read_bytes()
    dest = tmp_path / "imported.db"

    async def run():
        history = await SQLiteHistory.read(source, session_id="seattle", source_version=version)
        assert json.loads(history.export())["source_version"] == version
        saved = SQLiteHistory.from_export(history.export())
        state = await Agent(model="offline").import_sqlite(
            saved,
            session_id="seattle",
            source_version=version,
            storage=SQLiteSessionStorage(dest),
            approve=allow,
            environment=None,
        )
        assert not mock_model.requests
        imported = state["sdk_settings"]["sqlite_import"]
        assert imported["source_version"] == version
        assert imported["session_id"] == "seattle"
        mock_model.reply("Carry an umbrella.")
        result = await Agent(model="offline").run(
            "What should I bring?",
            storage=SQLiteSessionStorage(dest),
            session_id="seattle",
            environment=None,
        )
        assert result.state["sdk_settings"]["sqlite_import"] == imported
        assert result.final_output == "Carry an umbrella."
        assert len(mock_model.requests) == 1
        sent = json.dumps(mock_model.requests[0]["input"])
        assert "Yes, rain is expected." in sent and "fc1" in sent
        assert "Not selected" not in sent
        assert source.read_bytes() == original

    asyncio.run(run())


@pytest.mark.parametrize("version", ["0.25.0", "0.26.3", "0.27.0", "1", ""])
def test_reader_rejects_unverified_versions_without_opening_file(tmp_path, version):
    with pytest.raises(RunError) as error:
        asyncio.run(
            SQLiteHistory.read(tmp_path / "absent", session_id="invoice", source_version=version)
        )
    assert error.value.code == "unsupported_history_version"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "items",
    [
        CLASSIC[:2],
        [CLASSIC[0]],
        [CLASSIC[0], CLASSIC[1], CLASSIC[0]],
        [
            CLASSIC[0],
            CLASSIC[1],
            {**CLASSIC[1], "call_id": "unresolved", "id": "unresolved"},
            CLASSIC[2],
        ],
        [CLASSIC[0], CLASSIC[1], CLASSIC[-1]],
        [CLASSIC[0], CLASSIC[2], CLASSIC[-1]],
        CLASSIC * 2,
        [CLASSIC[0], {**CLASSIC[1], "approved": True}, CLASSIC[2], CLASSIC[-1]],
        [CLASSIC[0], {**CLASSIC[1], "namespace": "shell"}, CLASSIC[2], CLASSIC[-1]],
        [CLASSIC[0], {**CLASSIC[-1], "status": "in_progress"}],
        [{"role": "developer", "content": "private instruction"}, CLASSIC[-1]],
        [
            {"role": "user", "content": [{"type": "input_image", "image_url": "private"}]},
            CLASSIC[-1],
        ],
        [CLASSIC[0], {"type": "reasoning", "encrypted_content": "private"}, CLASSIC[-1]],
    ],
)
def test_reader_rejects_unsupported_history_and_preserves_source(tmp_path, items):
    source = legacy_file(tmp_path / "v0.sqlite", items)
    original = source.read_bytes()
    with pytest.raises(RunError) as error:
        asyncio.run(SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2"))
    assert error.value.code == "unsupported_history"
    assert error.value.__context__ is None
    assert "private" not in str(error.value)
    assert source.read_bytes() == original


def test_reader_missing_name_schema_and_corrupt_record_fail_without_source_edits(tmp_path):
    source = historical_file(tmp_path / "v0.sqlite")
    original = source.read_bytes()
    with pytest.raises(RunError) as error:
        asyncio.run(SQLiteHistory.read(source, session_id="absent", source_version="0.26.2"))
    assert error.value.code == "session_not_found"
    assert source.read_bytes() == original
    with closing(sqlite3.connect(source)) as db, db:
        db.execute(
            "UPDATE agent_messages SET message_data=? WHERE session_id='invoice'", ('{"private":',)
        )
    original = source.read_bytes()
    with pytest.raises(RunError) as error:
        asyncio.run(SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2"))
    assert error.value.code == "unsupported_history" and error.value.__context__ is None
    assert source.read_bytes() == original
    empty = tmp_path / "other-schema.sqlite"
    with sqlite3.connect(empty) as db:
        db.execute("CREATE TABLE other (private TEXT)")
    original = empty.read_bytes()
    with pytest.raises(RunError):
        asyncio.run(SQLiteHistory.read(empty, session_id="invoice", source_version="0.26.2"))
    assert empty.read_bytes() == original


def test_import_rejection_cancellation_and_same_file_do_not_open_engine(tmp_path):
    source = historical_file(tmp_path / "v0.sqlite")
    original = source.read_bytes()
    destination = tmp_path / "native.sqlite"
    agent = Agent(model="offline")

    async def reject(_):
        raise ValueError("private callback data")

    async def cancel(_):
        raise asyncio.CancelledError("private cancellation data")

    async def run():
        for callback, error_type in ((reject, RunError), (cancel, asyncio.CancelledError)):
            with pytest.raises(error_type) as error:
                await agent.import_sqlite(
                    source,
                    session_id="invoice",
                    source_version="0.26.2",
                    storage=SQLiteSessionStorage(destination),
                    approve=callback,
                    environment=None,
                )
            assert "private" not in str(error.value)
            assert error.value.__context__ is None
        with pytest.raises(ValueError, match="separate"):
            await agent.import_sqlite(
                source,
                session_id="invoice",
                source_version="0.26.2",
                storage=SQLiteSessionStorage(source),
                approve=allow,
                environment=None,
            )
        assert not destination.exists()

    asyncio.run(run())
    assert source.read_bytes() == original


def test_import_cancelled_by_caller_cannot_commit_after_callback_suppresses_cancel(
    tmp_path, monkeypatch
):
    import openai_agents.codex.engine as engine_module

    source = historical_file(tmp_path / "v0.sqlite")
    original = source.read_bytes()
    target = tmp_path / "native.sqlite"

    def forbidden_engine():
        pytest.fail("A cancelled import must not open the engine")

    monkeypatch.setattr(engine_module, "Engine", forbidden_engine)

    async def run():
        started = asyncio.Event()
        suppressed = asyncio.Event()
        finish = asyncio.Event()
        reviewed = []

        async def approve(turn):
            reviewed.append(turn)
            if started.is_set():
                return True
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                suppressed.set()
                await finish.wait()
                return True

        task = asyncio.create_task(
            Agent(model="offline").import_sqlite(
                source,
                session_id="invoice",
                source_version="0.26.2",
                storage=SQLiteSessionStorage(target),
                approve=approve,
                environment=None,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            await asyncio.wait_for(suppressed.wait(), 1)
            assert not task.done()
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            assert len(reviewed) == 1
            assert reviewed[0][0]["content"][0]["text"] == CLASSIC[0]["content"]
        finally:
            finish.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert not target.exists()
    assert source.read_bytes() == original


@pytest.mark.parametrize(
    "state_version,settings_version,provider_bound",
    [(5, 4, False), (5, 4, True), (4, 4, False), (4, 3, False), (5, 3, False)],
)
def test_imported_state_route_is_distinct_and_mismatches_fail_before_open(
    monkeypatch, state_version, settings_version, provider_bound
):
    from openai_agents.codex.engine import Engine
    from openai_agents.codex.result import ConversationState

    agent = Agent(model="offline")
    saved = settings_for(agent, None)
    saved["version"] = settings_version
    if settings_version == 4:
        saved["sqlite_import"] = {
            "version": 1,
            "source_version": "0.26.2",
            "session_id": "invoice",
            "provider_required": False,
            "call_ids": [hashlib.sha256(b"seed").hexdigest()],
        }
    state = ConversationState(
        version=state_version,
        sdk_settings=saved,
        thread_id="thread",
        session_id="invoice",
        items=[],
    )
    engine = Engine()
    opened = []

    async def request(method, params):
        assert method == "open"
        opened.append(params)
        return {"version": 1, "thread_id": "thread", "items": []}

    monkeypatch.setattr(engine, "_request", request)

    async def run():
        if (state_version, settings_version) != (5, 4):
            with pytest.raises(RunError) as error:
                await engine._open_session(agent, None, state, save_settings=True)
            assert error.value.code == "invalid_state"
            assert opened == []
            return
        provider = (
            ModelProvider(base_url="https://example.invalid/v1", api_key="fixture-key")
            if provider_bound
            else None
        )
        callbacks, checkpoint = await engine._open_session(
            agent, None, state, save_settings=True, provider=provider
        )
        assert callbacks.imported_calls == {hashlib.sha256(b"seed").hexdigest()}
        assert len(opened) == 1 and opened[0]["state"]["version"] == 1
        assert checkpoint is not None
        assert state["version"] == 5 and state["sdk_settings"] == saved
        engine._save_settings(checkpoint)
        assert checkpoint["version"] == 5
        expected = deepcopy(saved)
        expected["sqlite_import"]["provider_required"] = provider_bound
        assert checkpoint["sdk_settings"] == expected
        assert (
            "fixture-key" not in checkpoint.to_json()
            and "example.invalid" not in checkpoint.to_json()
        )

    asyncio.run(run())


@pytest.fixture
def checkpoint_bridge(monkeypatch):
    """Exercise real Python import/storage binding without a native process or model client."""
    from openai_agents.codex import Engine

    instances = []

    class Bridge:
        def __init__(self):
            self.messages = []
            self.replies = asyncio.Queue()
            self.state = {"version": 1, "thread_id": f"thread-{len(instances)}", "items": []}
            instances.append(self)

        def send(self, text):
            message = json.loads(text)
            self.messages.append(message)
            method, params = message["method"], message["params"]
            if method == "open":
                self.state = deepcopy(params.get("state") or self.state)
                result = {"thread_id": self.state["thread_id"]}
            elif method == "import_history":
                self.state["items"] = [item for turn in params["turns"] for item in turn]
                result = deepcopy(self.state)
            elif method == "prepare":
                result = deepcopy(self.state)
            elif method == "run":
                self.state["items"].append({"role": "user", "content": params["text"]})
                turn_id = str(len(self.state["items"]))
                self.replies.put_nowait({"method": "turn/started", "params": {"turn_id": turn_id}})
                result = {
                    "state": deepcopy(self.state),
                    "turn_id": turn_id,
                    "final_output": "continued",
                    "thread_usage": None,
                    "model_context_window": None,
                }
            elif method == "close":
                result = {}
            else:
                raise AssertionError(f"Unexpected native request: {method}")
            self.replies.put_nowait({"id": message["id"], "result": result})

        async def receive(self):
            return json.dumps(await self.replies.get())

        async def close(self):
            pass

    async def enter(engine):
        engine._native = Bridge()
        return engine

    monkeypatch.setattr(Engine, "__aenter__", enter)
    return instances


@pytest.mark.parametrize("continue_turn", [False, True], ids=["no-op", "turn"])
def test_checkpoint_storage_key_must_match_intact_import_identity(
    checkpoint_bridge, tmp_path, continue_turn
):
    from openai_agents.codex import ConversationState

    async def run():
        source = historical_file(tmp_path / "source.sqlite")
        storage = SQLiteSessionStorage(tmp_path / "destination.sqlite")
        agent = Agent(model="offline")
        state = await agent.import_sqlite(
            source,
            session_id="invoice",
            source_version="0.26.2",
            storage=storage,
            approve=allow,
            environment=None,
        )
        portable = state.to_json()
        async with storage.lock("other") as record:
            record.state = ConversationState.from_json(portable)
        before = sum(len(instance.messages) for instance in checkpoint_bridge)
        with pytest.raises(RunError) as caught:
            async with agent.session(
                storage=storage, session_id="other", environment=None
            ) as session:
                if continue_turn:
                    await session.run("continue")
        assert caught.value.code == "invalid_state"
        assert sum(len(instance.messages) for instance in checkpoint_bridge) == before
        for key in ("invoice", "other"):
            async with storage.lock(key) as record:
                assert record.state.to_json() == portable
        assert state.to_json() == portable
        async with agent.session(
            storage=storage, session_id="invoice", environment=None
        ) as session:
            assert session.snapshot().session_id == "invoice"

    asyncio.run(run())


@pytest.mark.parametrize("initial_search", [False, True], ids=["add-search", "remove-search"])
@pytest.mark.parametrize("continue_turn", [False, True], ids=["no-op", "turn"])
@pytest.mark.parametrize("environment_kind", ["none", "local", "sandbox"])
def test_checkpoint_web_search_grant_cannot_change_on_reopen(
    checkpoint_bridge, tmp_path, initial_search, continue_turn, environment_kind
):
    from dataclasses import replace

    from openai_agents.codex import FunctionTool, LocalEnvironment, Sandbox, WebSearchTool

    async def run():
        source = historical_file(tmp_path / "source.sqlite")
        storage = SQLiteSessionStorage(tmp_path / "destination.sqlite")
        tool = FunctionTool(name="visit", description="", parameters={}, handler=lambda _: "unused")
        agent = Agent(model="offline", tools=[tool, WebSearchTool()] if initial_search else [tool])
        environment = None
        if environment_kind == "local":
            environment = LocalEnvironment(workspace_directory=tmp_path)
        elif environment_kind == "sandbox":
            environment = Sandbox(
                id="executor",
                url="wss://example.invalid/ws",
                cwd="/workspace",
                token="synthetic-token",
            )
        saved = await agent.import_sqlite(
            source,
            session_id="invoice",
            source_version="0.26.2",
            storage=storage,
            approve=allow,
            environment=environment,
        )
        changed = replace(agent, tools=[tool] if initial_search else [tool, WebSearchTool()])
        before = sum(len(instance.messages) for instance in checkpoint_bridge)
        with pytest.raises(RunError) as caught:
            async with changed.session(
                storage=storage, session_id="invoice", environment=environment
            ) as session:
                if continue_turn:
                    await session.run("continue")
        assert caught.value.code == "session_bindings_required"
        assert sum(len(instance.messages) for instance in checkpoint_bridge) == before
        async with storage.lock("invoice") as record:
            assert record.state == saved
        async with agent.session(
            storage=storage, session_id="invoice", environment=environment
        ) as session:
            assert (
                session.snapshot()["sdk_settings"]["agent"]["tools"]
                == saved["sdk_settings"]["agent"]["tools"]
            )
            assert (await session.run("continue")).final_output == "continued"

    asyncio.run(run())


@pytest.mark.parametrize("grant", ["inherit_env", "isolation"])
@pytest.mark.parametrize("continue_turn", [False, True], ids=["no-op", "turn"])
def test_checkpoint_sandbox_grants_survive_noop_and_turn_resume(
    checkpoint_bridge, tmp_path, grant, continue_turn
):
    from dataclasses import replace

    from openai_agents.codex import Sandbox

    async def run():
        source = historical_file(tmp_path / "source.sqlite")
        storage = SQLiteSessionStorage(tmp_path / "destination.sqlite")
        sandbox = Sandbox(
            id="executor",
            url="wss://first.example.invalid/ws",
            cwd="/workspace",
            token="synthetic-first",
        )
        agent = Agent(model="offline")
        saved = await agent.import_sqlite(
            source,
            session_id="invoice",
            source_version="0.26.2",
            storage=storage,
            approve=allow,
            environment=sandbox,
        )
        original = deepcopy(saved)
        refreshed = replace(
            sandbox, url="wss://second.example.invalid/ws", token="synthetic-second"
        )
        async with agent.session(
            storage=storage, session_id="invoice", environment=refreshed
        ) as session:
            if continue_turn:
                await session.run("continue")
            copied = session.snapshot()
        assert copied["sdk_settings"] == saved["sdk_settings"]
        assert (
            "synthetic-first" not in copied.to_json() and "synthetic-second" not in copied.to_json()
        )
        assert (
            "first.example.invalid" not in copied.to_json()
            and "second.example.invalid" not in copied.to_json()
        )
        changed = replace(refreshed, **{grant: "all" if grant == "inherit_env" else "external"})
        before = sum(len(instance.messages) for instance in checkpoint_bridge)
        with pytest.raises(RunError) as caught:
            async with agent.session(
                storage=storage, session_id="invoice", environment=changed
            ) as session:
                if continue_turn:
                    await session.run("continue again")
        assert caught.value.code == "session_bindings_required"
        assert sum(len(instance.messages) for instance in checkpoint_bridge) == before
        async with storage.lock("invoice") as record:
            assert record.state == copied
        assert saved == original
        async with agent.session(
            storage=storage, session_id="invoice", environment=refreshed
        ) as session:
            assert (await session.run("allowed")).final_output == "continued"

    asyncio.run(run())


def test_checkpoint_sandbox_permissions_cannot_silently_default(checkpoint_bridge, tmp_path):
    from openai_agents.codex import Sandbox

    async def run():
        source = historical_file(tmp_path / "source.sqlite")
        storage = SQLiteSessionStorage(tmp_path / "destination.sqlite")
        sandbox = Sandbox(
            id="executor", url="wss://example.invalid/ws", cwd="/workspace", token="synthetic-token"
        )
        agent = Agent(model="offline")
        saved = await agent.import_sqlite(
            source,
            session_id="invoice",
            source_version="0.26.2",
            storage=storage,
            approve=allow,
            environment=sandbox,
        )
        old = deepcopy(saved)
        old["sdk_settings"].pop("sandbox_permissions")
        async with storage.lock("invoice") as record:
            record.state = old
        before = sum(len(instance.messages) for instance in checkpoint_bridge)
        with pytest.raises(RunError) as caught:
            async with agent.session(storage=storage, session_id="invoice", environment=sandbox):
                pytest.fail("Missing imported grants must not become default grants")
        assert caught.value.code == "invalid_state"
        assert sum(len(instance.messages) for instance in checkpoint_bridge) == before
        async with storage.lock("invoice") as record:
            assert record.state == old

    asyncio.run(run())


@pytest.mark.parametrize("version", [1, 2, 3])
def test_older_checkpoint_binding_keeps_existing_executor_and_tool_behavior(
    checkpoint_bridge, tmp_path, version
):
    from dataclasses import replace

    from openai_agents.codex import FunctionTool, Sandbox, WebSearchTool

    async def run():
        tool = FunctionTool(name="visit", description="", parameters={}, handler=lambda _: "unused")
        if version == 2:
            tool = replace(tool, input_transform=lambda arguments: arguments)
        agent = Agent(model="offline", tools=[tool])
        sandbox = Sandbox(
            id="executor", url="wss://example.invalid/ws", cwd="/workspace", token="synthetic-token"
        )
        storage = SQLiteSessionStorage(tmp_path / "destination.sqlite")
        provider = (
            ModelProvider(base_url="https://example.invalid/v1", api_key="synthetic-key")
            if version == 3
            else None
        )
        async with agent.session(
            storage=storage, environment=sandbox, provider=provider
        ) as session:
            saved = session.snapshot()
            session_id = session.id
        assert saved["sdk_settings"]["version"] == version
        assert "sqlite_import" not in saved["sdk_settings"]
        original = deepcopy(saved)
        changed = replace(agent, tools=[tool, WebSearchTool()])
        changed_sandbox = replace(sandbox, inherit_env="all", isolation="external")
        async with changed.session(
            storage=storage, session_id=session_id, environment=changed_sandbox, provider=provider
        ) as session:
            assert (await session.run("continue")).final_output == "continued"
            assert session.snapshot()["sdk_settings"]["version"] == version
        assert saved == original
        assert len(checkpoint_bridge) == 2

    asyncio.run(run())


def test_protected_import_settings_require_live_callbacks_tools_and_same_permissions():
    @function_tool(needs_approval=True)
    def visit(number: int) -> str:
        return str(number)

    agent = Agent(model="offline", tools=[visit], approval_handler=lambda _: False)
    value = settings_for(agent, None)
    assert "sqlite_import" not in value
    value.update(
        version=4,
        sqlite_import={
            "version": 1,
            "source_version": "0.26.2",
            "session_id": "invoice",
            "provider_required": True,
            "call_ids": [hashlib.sha256(b"seed").hexdigest()],
        },
    )
    settings = SessionSettings.read(value)
    assert settings.bind(agent) is agent
    for changed in (
        None,
        Agent(model="offline"),
        Agent(model="offline", tools=[visit]),
        Agent(
            model="offline",
            tools=[visit],
            approval_handler=lambda _: True,
            approval_policy="untrusted",
        ),
    ):
        with pytest.raises(RunError) as error:
            settings.bind(changed)
        assert error.value.code == "session_bindings_required"
    assert value["agent"]["approval_handler"] is None
    assert value["agent"]["tools"][0]["handler"] is None
    invalid = deepcopy(value)
    invalid["sqlite_import"]["version"] = 2
    with pytest.raises((RunError, ValueError)):
        SessionSettings.read(invalid)


@pytest.mark.parametrize("granted", [False, True], ids=["declined", "granted"])
@pytest.mark.parametrize("exported", [False, True], ids=["file", "export"])
def test_public_import_continues_native_history_without_replaying_saved_write(
    mock_model, tmp_path, granted, exported
):
    """A fresh runtime continues the imported history without repeating the recorded call."""
    source = historical_file(tmp_path / "v0.sqlite")
    original = source.read_bytes()
    destination = SQLiteSessionStorage(tmp_path / "native.sqlite")
    writes, reviews = [], []
    requested = asyncio.Event()
    verdict = asyncio.Event()

    @function_tool(needs_approval=True)
    def visit(number: int) -> str:
        writes.append(number)
        return "new write"

    async def review(request: ApprovalRequest):
        reviews.append(request.call_id)
        requested.set()
        await verdict.wait()
        return granted

    async def approve(turn):
        if len(turn) == 4:
            assert turn[1]["call_id"] == turn[2]["call_id"] == "seed"
        else:
            assert turn[0]["content"][0]["text"] == "Which number?"
        turn.clear()
        return True

    agent = Agent(model="offline", tools=[visit], approval_handler=review, subagents=False)
    mock_model.call("visit", {"number": 36}, call_id="new")
    mock_model.reply("Visited" if granted else "Denied")

    async def run():
        import_source = source
        if exported:
            history = await SQLiteHistory.read(
                source, session_id="invoice", source_version="0.26.2"
            )
            import_source = SQLiteHistory.from_export(history.export())
        checkpoint = await agent.import_sqlite(
            import_source,
            session_id="invoice",
            source_version="0.26.2",
            storage=destination,
            approve=approve,
            environment=None,
        )
        assert checkpoint.session_id == "invoice" and not mock_model.requests
        assert not writes and not reviews
        with pytest.raises(RunError) as exists:
            await agent.import_sqlite(
                source,
                session_id="invoice",
                source_version="0.26.2",
                storage=destination,
                approve=allow,
                environment=None,
            )
        assert exists.value.code == "session_exists"
        with pytest.raises(RunError) as missing:
            await Agent(model="offline").run(
                "must not dispatch", storage=destination, session_id="invoice", environment=None
            )
        assert missing.value.code == "session_bindings_required" and not mock_model.requests
        # A real current approval can remain pending after storage resume, then
        # settle normally. The historical-ID check must not reject this new action.
        resumed = asyncio.create_task(
            agent.run("Again", storage=destination, session_id="invoice", environment=None)
        )
        try:
            await asyncio.wait_for(requested.wait(), 5)
            assert reviews == ["new"] and writes == [] and not resumed.done()
            verdict.set()
            result = await asyncio.wait_for(resumed, 5)
        finally:
            verdict.set()
            if not resumed.done():
                resumed.cancel()
            await asyncio.gather(resumed, return_exceptions=True)
        expected_writes = [36] if granted else []
        assert result.final_output == ("Visited" if granted else "Denied")
        assert reviews == ["new"] and writes == expected_writes
        assert result.state["version"] == 5
        assert (
            result.state["sdk_settings"]["sqlite_import"]
            == checkpoint["sdk_settings"]["sqlite_import"]
        )
        payload = mock_model.requests[0]["input"]
        assert [item["type"] for item in payload if item.get("call_id") == "seed"] == [
            "function_call",
            "function_call_output",
        ]
        assert "invoice-35" in str(payload) and "Not selected" not in str(payload)
        mock_model.call("visit", {"number": 35}, call_id="seed")
        with pytest.raises(RunError) as replay:
            await agent.run(
                "Try old ID", storage=destination, session_id="invoice", environment=None
            )
        assert replay.value.code == "duplicate_tool_call"
        assert writes == expected_writes and reviews == ["new"]

    asyncio.run(run())
    assert source.read_bytes() == original


def test_public_import_commit_failure_rolls_back_and_keeps_source(mock_model, tmp_path):
    source = historical_file(tmp_path / "v0.sqlite")
    original = source.read_bytes()
    target = tmp_path / "native.sqlite"
    destination = SQLiteSessionStorage(target)

    async def run():
        async with destination.lock("invoice") as record:
            assert record.state is None
        with sqlite3.connect(target) as db:
            db.execute(
                "CREATE TRIGGER broken BEFORE INSERT ON agents_codex_conversations "
                "BEGIN SELECT RAISE(ABORT, 'save failed'); END"
            )
        with pytest.raises(sqlite3.IntegrityError):
            await Agent(model="offline").import_sqlite(
                source,
                session_id="invoice",
                source_version="0.26.2",
                storage=destination,
                approve=allow,
                environment=None,
            )
        async with destination.lock("invoice") as record:
            assert record.state is None
        assert not mock_model.requests

    asyncio.run(run())
    assert source.read_bytes() == original


@pytest.mark.parametrize("fail_commit", [False, True])
def test_import_preparation_removes_hooks_and_preserves_their_binding_requirement(
    tmp_path, monkeypatch, fail_commit
):
    # Isolate the Python preparation/commit boundary; native hook execution is tested below.
    from openai_agents.codex import ConversationState, engine as engine_module

    opened = []

    class PreparedEngine:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def _open_session(self, prepared, environment, state, *, provider):
            assert provider is None
            params, _ = engine_module._prepare_session(prepared, environment, state)
            opened.append((prepared, params))

        async def _request(self, method, params):
            assert method == "import_history"
            assert len(params["turns"]) == 2
            return ConversationState(version=1, thread_id="prepared-thread", items=[])

    monkeypatch.setattr(engine_module, "Engine", PreparedEngine)
    source = historical_file(tmp_path / "v0.sqlite")
    original = source.read_bytes()
    target = tmp_path / "native.sqlite"
    destination = SQLiteSessionStorage(target)
    hook = Hook(event="SessionEnd", command="echo ended")
    agent = Agent(model="offline", hooks=[hook])
    environment = LocalEnvironment(workspace_directory=tmp_path)

    async def run():
        if fail_commit:
            async with destination.lock("invoice"):
                pass
            with sqlite3.connect(target) as db:
                db.execute(
                    "CREATE TRIGGER broken BEFORE INSERT ON agents_codex_conversations "
                    "BEGIN SELECT RAISE(ABORT, 'save failed'); END"
                )
            with pytest.raises(sqlite3.IntegrityError):
                await agent.import_sqlite(
                    source,
                    session_id="invoice",
                    source_version="0.26.2",
                    storage=destination,
                    approve=allow,
                    environment=environment,
                )
            async with destination.lock("invoice") as record:
                assert record.state is None
            assert len(opened) == 1 and opened[0][1]["hooks"] == {}
            with sqlite3.connect(target) as db:
                db.execute("DROP TRIGGER broken")
        saved = await agent.import_sqlite(
            source,
            session_id="invoice",
            source_version="0.26.2",
            storage=destination,
            approve=allow,
            environment=environment,
        )
        assert saved["sdk_settings"]["needs_hooks"] is True
        bindings = SessionSettings.read(saved["sdk_settings"])
        with pytest.raises(RunError, match="hooks"):
            bindings.bind(Agent(model="offline"))
        assert bindings.bind(agent) is agent
        async with destination.lock("invoice") as record:
            assert record.state == saved

    asyncio.run(run())
    assert len(opened) == (2 if fail_commit else 1)
    assert all(prepared is not agent and not prepared.hooks for prepared, _ in opened)
    assert all(params["hooks"] == {} and params["model"] == agent.model for _, params in opened)
    assert agent.hooks == [hook] and source.read_bytes() == original


def test_import_hooks_still_require_an_environment(tmp_path, monkeypatch):
    import openai_agents.codex.engine as engine_module

    def forbidden_engine():
        pytest.fail("Invalid hook configuration must fail before native preparation")

    monkeypatch.setattr(engine_module, "Engine", forbidden_engine)
    source = historical_file(tmp_path / "v0.sqlite")
    agent = Agent(model="offline", hooks=[Hook(event="SessionEnd", command="echo ended")])

    async def run():
        with pytest.raises(RunError, match="command hooks require an environment") as failure:
            await agent.import_sqlite(
                source,
                session_id="invoice",
                source_version="0.26.2",
                storage=SQLiteSessionStorage(tmp_path / "native.sqlite"),
                approve=allow,
                environment=None,
            )
        assert failure.value.code == "invalid_input"

    asyncio.run(run())


@pytest.mark.skipif(os.name == "nt", reason="Uses a POSIX shell marker command.")
@pytest.mark.parametrize("fail_commit", [False, True])
def test_import_never_runs_session_end_hooks_but_a_real_resumed_session_does(
    mock_model, tmp_path, fail_commit
):
    source = historical_file(tmp_path / "v0.sqlite")
    original = source.read_bytes()
    target = tmp_path / "native.sqlite"
    destination = SQLiteSessionStorage(target)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    marker = workspace / "session-end.txt"
    environment = LocalEnvironment(workspace_directory=workspace)
    agent = Agent(
        model="offline",
        subagents=False,
        hooks=[Hook(event="SessionEnd", command="printf 'ended\\n' >> session-end.txt")],
    )

    async def run():
        if fail_commit:
            async with destination.lock("invoice"):
                pass
            with sqlite3.connect(target) as db:
                db.execute(
                    "CREATE TRIGGER broken BEFORE INSERT ON agents_codex_conversations "
                    "BEGIN SELECT RAISE(ABORT, 'save failed'); END"
                )
            with pytest.raises(sqlite3.IntegrityError):
                await agent.import_sqlite(
                    source,
                    session_id="invoice",
                    source_version="0.26.2",
                    storage=destination,
                    approve=allow,
                    environment=environment,
                )
            assert not marker.exists() and not mock_model.requests
            async with destination.lock("invoice") as record:
                assert record.state is None
            with sqlite3.connect(target) as db:
                db.execute("DROP TRIGGER broken")
        state = await agent.import_sqlite(
            source,
            session_id="invoice",
            source_version="0.26.2",
            storage=destination,
            approve=allow,
            environment=environment,
        )
        assert not marker.exists() and not mock_model.requests
        assert state["sdk_settings"]["needs_hooks"] is True
        mock_model.reply("Continued.")
        async with agent.session(
            storage=destination, session_id="invoice", environment=environment
        ) as resumed:
            assert (await resumed.run("Continue.")).final_output == "Continued."
        assert marker.read_text().splitlines() == ["ended"]

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == 1 and source.read_bytes() == original


@pytest.mark.parametrize("provider_at_import", [True, False])
def test_public_import_requires_fresh_provider_and_rebinds_callbacks(
    mock_model, tmp_path, provider_at_import
):
    source = historical_file(tmp_path / "v0.sqlite")
    destination = SQLiteSessionStorage(tmp_path / "native.sqlite")
    # A provider is bound without a request during import. No real endpoint is used.
    provider = ModelProvider(base_url="https://example.invalid/v1", api_key="fixture-key")
    agent = Agent(model="offline", subagents=False)

    async def run():
        state = await agent.import_sqlite(
            source,
            session_id="invoice",
            source_version="0.26.2",
            storage=destination,
            approve=allow,
            environment=None,
            provider=provider if provider_at_import else None,
        )
        if not provider_at_import:
            async with agent.session(
                storage=destination, session_id="invoice", environment=None, provider=provider
            ):
                pass
            async with destination.lock("invoice") as stored:
                assert stored.state is not None
                assert stored.state["sdk_settings"]["sqlite_import"]["provider_required"] is True
                state = stored.state
        assert "fixture-key" not in state.to_json() and "example.invalid" not in state.to_json()
        with pytest.raises(RunError) as error:
            await agent.run(
                "must not dispatch", storage=destination, session_id="invoice", environment=None
            )
        assert error.value.code == "session_bindings_required"
        assert not mock_model.requests

    asyncio.run(run())


def test_reader_preserves_an_empty_named_session(tmp_path):
    source = legacy_file(tmp_path / "v0.sqlite", [])
    original = source.read_bytes()
    history = asyncio.run(SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2"))
    assert json.loads(history.export())["turns"] == []
    assert source.read_bytes() == original


def test_reader_rejects_uncheckpointed_wal_without_silently_dropping_rows(tmp_path):
    source = historical_file(tmp_path / "v0.sqlite")
    with sqlite3.connect(source) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute(
            "INSERT INTO agent_messages(session_id,message_data) VALUES (?,?)",
            ("invoice", json.dumps({"role": "user", "content": "pending"})),
        )
        writer.commit()
        before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
        with pytest.raises(RunError) as error:
            asyncio.run(SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2"))
        assert error.value.code == "history_source_busy"
        assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize("fail_commit", [False, True])
@pytest.mark.parametrize("exported", [False, True])
def test_agent_import_storage_boundary_is_atomic_and_preserves_bindings(
    tmp_path, monkeypatch, fail_commit, exported
):
    # The double isolates the Python commit boundary because a rebuild of the
    # Agents-owned bridge is deliberately parent-owned. It does not prove native replay.
    from openai_agents.codex import ConversationState, engine as engine_module

    seen = []
    closed = []

    class PreparedEngine:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            closed.append(True)

        async def _open_session(self, agent, environment, state, *, provider):
            seen.append((agent, environment, state, provider))

        async def _request(self, method, params):
            assert method == "import_history"
            assert len(params["turns"]) == 2
            turn = params["turns"][0]
            assert turn[1]["call_id"] == turn[2]["call_id"] == "seed"
            assert turn[2]["output"] == "invoice-35"
            return ConversationState(version=1, thread_id="prepared-thread", items=[])

    monkeypatch.setattr(engine_module, "Engine", PreparedEngine)
    source = historical_file(tmp_path / "v0.sqlite")
    original = source.read_bytes()
    target = tmp_path / "native.sqlite"
    destination = SQLiteSessionStorage(target)
    provider = ModelProvider(base_url="https://example.invalid/v1", api_key="fixture-key")
    agent = Agent(model="offline")

    async def run():
        import_source = source
        if exported:
            history = await SQLiteHistory.read(
                source, session_id="invoice", source_version="0.26.2"
            )
            import_source = SQLiteHistory.from_export(history.export())
        if fail_commit:
            async with destination.lock("invoice") as record:
                assert record.state is None
            with sqlite3.connect(target) as db:
                db.execute(
                    "CREATE TRIGGER broken BEFORE INSERT ON agents_codex_conversations "
                    "BEGIN SELECT RAISE(ABORT, 'save failed'); END"
                )
        try:
            state = await agent.import_sqlite(
                import_source,
                session_id="invoice",
                source_version="0.26.2",
                storage=destination,
                approve=allow,
                environment=None,
                provider=provider,
            )
        except sqlite3.IntegrityError:
            assert fail_commit
        else:
            assert not fail_commit
            assert state.session_id == "invoice" and state["version"] == 5
            assert state["sdk_settings"]["version"] == 4
            assert "fixture-key" not in state.to_json() and "example.invalid" not in state.to_json()
            assert state["sdk_settings"]["sqlite_import"]["provider_required"] is True
            with pytest.raises(RunError) as exists:
                await agent.import_sqlite(
                    source,
                    session_id="invoice",
                    source_version="0.26.2",
                    storage=destination,
                    approve=allow,
                    environment=None,
                )
            assert exists.value.code == "session_exists"
        async with destination.lock("invoice") as stored:
            assert (stored.state is None) is fail_commit
            stored.state = None

        # Roll back by selecting the preserved v0 backend before any destination turn.
        # This is a history read, not a second active runner or a replay of its tools.
        from openai_agents.classic.memory.sqlite_session import SQLiteSession

        legacy = SQLiteSession("invoice", source)
        try:
            rows = await legacy.get_items()
            assert len(rows) == 6
            assert rows[1]["call_id"] == rows[2]["call_id"] == "seed"
            assert rows[2]["output"] == "invoice-35"
            assert rows[-1]["content"][0]["text"] == "Invoice 35."
        finally:
            legacy.close()

    asyncio.run(run())
    assert seen == [(agent, None, None, provider)] and closed == [True]
    assert source.read_bytes() == original


def test_imported_call_guard_precedes_approval_and_function_execution():
    # Exercise the callback boundary directly without an unavailable native build.
    # The public native continuation test above is the end-to-end regression.
    from openai_agents.codex.engine import _Callbacks, _TurnControl

    called = []

    @function_tool(needs_approval=True)
    def visit(number: int) -> str:
        called.append(number)
        return "written"

    callbacks = _Callbacks(
        {"visit": visit}, lambda _: called.append("review"), {hashlib.sha256(b"seed").hexdigest()}
    )
    request = ApprovalRequest(
        kind="function_tool",
        thread_id="thread",
        turn_id="turn",
        call_id="seed",
        details={"tool": "visit", "arguments": {"number": 35}},
    )
    with pytest.raises(RunError) as error:
        asyncio.run(_TurnControl()._invoke("request", callbacks, request))
    assert error.value.code == "duplicate_tool_call"
    assert called == []


def test_pending_v0_approval_sqlite_cannot_supply_missing_runstate(tmp_path):
    source = approval_file(tmp_path / "v0.sqlite", completed=False)
    original = source.read_bytes()

    async def run():
        with pytest.raises(RunError) as error:
            await Agent(model="offline").import_sqlite(
                source,
                session_id="invoice",
                source_version="0.26.2",
                storage=SQLiteSessionStorage(tmp_path / "native.sqlite"),
                approve=allow,
                environment=None,
            )
        assert error.value.code == "unsupported_history"
        assert "original v0 runtime" in str(error.value)
        assert not (tmp_path / "native.sqlite").exists()

    asyncio.run(run())
    assert source.read_bytes() == original


def test_protected_checkpoint_cannot_be_copied_to_an_implicit_new_session():
    from openai_agents.codex import ConversationState

    state = ConversationState(
        version=5, thread_id="thread", session_id="invoice", items=[], sdk_settings={"version": 4}
    )
    with pytest.raises(RunError) as error:
        Agent(model="offline").session(state=state)
    assert error.value.code == "session_bindings_required"


def test_public_import_executor_mismatch_pauses_before_dispatch(mock_model, tmp_path):
    from openai_agents.codex import LocalEnvironment

    source = historical_file(tmp_path / "v0.sqlite")
    destination = SQLiteSessionStorage(tmp_path / "native.sqlite")
    original = source.read_bytes()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    agent = Agent(model="offline", subagents=False)

    async def run():
        state = await agent.import_sqlite(
            source,
            session_id="invoice",
            source_version="0.26.2",
            storage=destination,
            approve=allow,
            environment=LocalEnvironment(workspace_directory=workspace),
        )
        with pytest.raises(RunError) as error:
            await agent.run(
                "must not dispatch", storage=destination, session_id="invoice", environment=None
            )
        assert error.value.code == "session_bindings_required"
        async with destination.lock("invoice") as record:
            assert record.state == state
            record.state = None
        assert not mock_model.requests

    asyncio.run(run())
    assert source.read_bytes() == original


@pytest.mark.parametrize("cancelled", [False, True])
def test_imported_call_guard_allows_a_pending_current_grant_to_complete(cancelled):
    # A wire double isolates callback dispatch while the parent owns the native
    # build. The public Agent regression also covers this with the real engine.
    from openai_agents.codex.engine import _Callbacks, _TurnControl

    async def run():
        requested, verdict, suppressed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        writes, reviews, sent = [], [], []

        @function_tool(needs_approval=True)
        async def visit(number: int) -> str:
            writes.append(number)
            return "new write"

        async def review(request):
            reviews.append(request.call_id)
            requested.set()
            try:
                await verdict.wait()
            except asyncio.CancelledError:
                suppressed.set()
                await verdict.wait()
            return True

        class Wire:
            def send(self, message):
                sent.append(json.loads(message))

        callbacks = _Callbacks({"visit": visit}, review, {hashlib.sha256(b"seed").hexdigest()})
        control = _TurnControl()
        control.bind(Wire(), 1)
        control.dispatch(
            callbacks,
            {
                "id": "live-request",
                "params": {
                    "kind": "function_tool",
                    "thread_id": "restored-thread",
                    "turn_id": "current-turn",
                    "call_id": "new",
                    "details": {"tool": "visit", "arguments": {"number": 36}},
                },
            },
        )
        try:
            await asyncio.wait_for(requested.wait(), 5)
            assert reviews == ["new"] and writes == [] and sent == []
            if cancelled:
                # Caller cancellation interrupts the turn before the callback settles.
                control.interrupt()
                await asyncio.wait_for(suppressed.wait(), 5)
            verdict.set()
            await asyncio.gather(*control._tasks)
            assert control.failure is None
            assert writes == ([] if cancelled else [36])
            expected = [
                {
                    "id": "live-request",
                    "result": {
                        "success": True,
                        "contentItems": [{"type": "inputText", "text": "new write"}],
                    },
                }
            ]
            if cancelled:
                expected = [{"method": "interrupt", "params": {"request_id": 1}}]
            assert sent == expected
        finally:
            verdict.set()
            control.interrupt()
            await asyncio.gather(*control._tasks, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 10))


def test_sqlite_export_roundtrip_of_genuinely_resumed_approval(tmp_path):
    source = approval_file(tmp_path / "resolved.sqlite", completed=True)
    original = source.read_bytes()
    history = asyncio.run(SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2"))
    exported = history.export()
    restored = SQLiteHistory.from_export(exported)
    assert restored.export() == exported
    (turn,) = json.loads(exported)["turns"]
    assert [item["type"] for item in turn] == [
        "message",
        "function_call",
        "function_call_output",
        "message",
    ]
    assert turn[1]["call_id"] == turn[2]["call_id"] == "seed"
    assert turn[2]["output"] == "invoice-35"
    assert turn[3]["content"][0]["text"] == "Recorded invoice 35."
    assert source.read_bytes() == original


@pytest.mark.parametrize(
    "changed",
    [
        {"version": 2},
        {"source_version": "0.26.3"},
        {"approved": True},
        {"turns": [[CLASSIC[0], CLASSIC[1]]]},
    ],
)
def test_sqlite_export_rejects_incompatible_or_authoritative_state(tmp_path, changed):
    source = historical_file(tmp_path / "v0.sqlite")
    original = source.read_bytes()
    history = asyncio.run(SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2"))
    value = json.loads(history.export())
    value.update(changed)
    with pytest.raises(RunError) as error:
        SQLiteHistory.from_export(json.dumps(value))
    assert error.value.code == "unsupported_history"
    assert error.value.__context__ is None
    assert source.read_bytes() == original


@pytest.mark.parametrize("session_id,version", [("renamed", "0.26.2"), ("invoice", "0.26.1")])
def test_sqlite_export_cannot_change_import_identity_or_version(tmp_path, session_id, version):
    source = historical_file(tmp_path / "v0.sqlite")
    original = source.read_bytes()
    history = asyncio.run(SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2"))
    exported = SQLiteHistory.from_export(history.export())
    target = tmp_path / "native.sqlite"
    with pytest.raises(RunError) as error:
        asyncio.run(
            Agent(model="offline").import_sqlite(
                exported,
                session_id=session_id,
                source_version=version,
                storage=SQLiteSessionStorage(target),
                approve=allow,
                environment=None,
            )
        )
    assert error.value.code == (
        "invalid_state" if session_id == "renamed" else "unsupported_history_version"
    )
    assert not target.exists() and source.read_bytes() == original


def test_public_import_resolved_approval_and_native_checkpoint_roundtrip(mock_model, tmp_path):
    from openai_agents.codex import ConversationState

    source = approval_file(tmp_path / "resolved.sqlite", completed=True)
    original = source.read_bytes()
    target = tmp_path / "native.sqlite"
    writes = []

    @function_tool(needs_approval=True)
    def visit(number: int) -> str:
        writes.append(number)
        return "Unexpected replay"

    agent = Agent(model="offline", tools=[visit], approval_handler=lambda _: False, subagents=False)
    mock_model.reply("The approved invoice was 35.")

    async def run():
        history = await SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2")
        restored_export = SQLiteHistory.from_export(history.export())
        checkpoint = await agent.import_sqlite(
            restored_export,
            session_id="invoice",
            source_version="0.26.2",
            storage=SQLiteSessionStorage(target),
            approve=allow,
            environment=None,
        )
        assert not mock_model.requests and not writes
        restored_checkpoint = ConversationState.from_json(checkpoint.to_json())
        assert restored_checkpoint == checkpoint
        assert restored_checkpoint.codex_revision
        reopened = SQLiteSessionStorage(target)
        async with reopened.lock("invoice") as record:
            assert record.state == restored_checkpoint
        result = await agent.run(
            "Which invoice?", storage=reopened, session_id="invoice", environment=None
        )
        assert result.final_output == "The approved invoice was 35."
        assert result.state.thread_id == checkpoint.thread_id
        assert result.state.session_id == "invoice"
        assert (
            result.state["sdk_settings"]["sqlite_import"]
            == checkpoint["sdk_settings"]["sqlite_import"]
        )
        payload = mock_model.requests[0]["input"]
        assert [item["type"] for item in payload if item.get("call_id") == "seed"] == [
            "function_call",
            "function_call_output",
        ]
        assert any(item.get("output") == "invoice-35" for item in payload)
        assert writes == []

    asyncio.run(run())
    assert source.read_bytes() == original


def test_sqlite_export_requires_fresh_review_before_any_destination_write(tmp_path, monkeypatch):
    import openai_agents.codex.engine as engine_module

    source = historical_file(tmp_path / "v0.sqlite")
    original = source.read_bytes()
    target = tmp_path / "native.sqlite"
    reviews = []

    def forbidden_engine():
        pytest.fail("Rejected exported history cannot open an engine")

    monkeypatch.setattr(engine_module, "Engine", forbidden_engine)

    async def run():
        history = await SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2")
        restored = SQLiteHistory.from_export(history.export())

        async def reject(turn):
            reviews.append(turn)
            return False

        with pytest.raises(RunError) as error:
            await Agent(model="offline").import_sqlite(
                restored,
                session_id="invoice",
                source_version="0.26.2",
                storage=SQLiteSessionStorage(target),
                approve=reject,
                environment=None,
            )
        assert error.value.code == "history_import_rejected"
        assert len(reviews) == 1 and reviews[0][1]["call_id"] == "seed"

    asyncio.run(run())
    assert not target.exists() and source.read_bytes() == original


def _history_tokens(items):
    """Compare ordered model-visible content against the public writer's records."""
    tokens = []
    for item in items:
        kind, role = item.get("type"), item.get("role")
        if kind == "function_call":
            tokens.append((kind, item["call_id"], item["name"], json.loads(item["arguments"])))
        elif kind == "function_call_output":
            tokens.append((kind, item["call_id"], item["output"]))
        elif role in ("user", "assistant"):
            content = item["content"]
            parts = [{"text": content}] if isinstance(content, str) else content
            tokens.extend((role, part["text"]) for part in parts)
    return tokens


@pytest.mark.parametrize("kind", ["tool_final", "multiple_users", "tool_then_users"])
def test_reader_retains_completed_sdk_histories_in_original_order(tmp_path, kind):
    source = tmp_path / "v0.sqlite"

    async def run():
        records = await completed_history_file(source, kind)
        original = source.read_bytes()
        history = await SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2")
        exported = history.export()
        value = json.loads(exported)
        assert (value["version"], value["source_version"], value["session_id"]) == (
            1,
            "0.26.2",
            "invoice",
        )
        assert len(value["turns"]) == (2 if kind == "tool_then_users" else 1)
        assert _history_tokens(
            [item for turn in value["turns"] for item in turn]
        ) == _history_tokens(records)
        assert SQLiteHistory.from_export(exported).export() == exported
        assert source.read_bytes() == original
        assert not list(tmp_path.glob("v0.sqlite-*"))

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["tool_final", "multiple_users", "tool_then_users"])
def test_public_import_completed_histories_restart_without_replay(mock_model, tmp_path, kind):
    source = tmp_path / "v0.sqlite"
    destination = tmp_path / "native.sqlite"
    writes = []

    def current_agent():
        @function_tool
        def visit(number: int) -> str:
            writes.append(number)
            return f"invoice-{number}"

        return Agent(model="offline", tools=[visit], subagents=False)

    mock_model.reply("The stored invoice was 35.")

    async def run():
        records = await completed_history_file(source, kind)
        original = source.read_bytes()
        checkpoint = await current_agent().import_sqlite(
            source,
            session_id="invoice",
            source_version="0.26.2",
            storage=SQLiteSessionStorage(destination),
            approve=allow,
            environment=None,
        )
        assert not writes and not mock_model.requests
        imported = checkpoint["sdk_settings"]["sqlite_import"]
        call_ids = [item["call_id"] for item in records if item.get("type") == "function_call"]
        assert imported["source_version"] == "0.26.2" and imported["session_id"] == "invoice"
        assert imported["call_ids"] == sorted(
            hashlib.sha256(key.encode()).hexdigest() for key in call_ids
        )
        # Only the native file survives into fresh Agent/storage/embedded-engine objects.
        result = await current_agent().run(
            "What invoice is stored?",
            storage=SQLiteSessionStorage(destination),
            session_id="invoice",
            environment=None,
        )
        assert result.final_output == "The stored invoice was 35."
        assert result.state.thread_id == checkpoint.thread_id and result.session_id == "invoice"
        expected = _history_tokens(records) + [("user", "What invoice is stored?")]
        actual = [
            token for token in _history_tokens(mock_model.requests[0]["input"]) if token in expected
        ]
        assert actual == expected
        assert result.state["sdk_settings"]["sqlite_import"] == imported
        assert writes == []
        if call_ids:
            mock_model.call("visit", {"number": 35}, call_id="seed")
            with pytest.raises(RunError) as error:
                await current_agent().run(
                    "Repeat the old call",
                    storage=SQLiteSessionStorage(destination),
                    session_id="invoice",
                    environment=None,
                )
            assert error.value.code == "duplicate_tool_call"
            assert writes == []
        assert source.read_bytes() == original
        assert not list(tmp_path.glob("v0.sqlite-*"))

    asyncio.run(run())


class TestSQLiteImportProtections(unittest.IsolatedAsyncioTestCase):
    """Read-only source selection and destination checks require no native engine."""

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def colliding_file(self, name, *, layout="default"):
        # Reuse the independent released DDL, never the importer's schema constants.
        from .classic_sqlite_fixtures import _SCHEMA

        schema = _SCHEMA
        if layout == "nocase":
            schema = schema.replace(
                "session_id TEXT NOT NULL", "session_id TEXT COLLATE NOCASE NOT NULL"
            )
        elif layout == "split_type":
            schema = schema.replace("session_id TEXT NOT NULL", "session_id TE XT NOT NULL")
        elif layout == "custom":
            schema = schema.replace("agent_sessions", "custom_sessions").replace(
                "agent_messages", "custom_messages"
            )
        elif layout == "text_id":
            schema = schema.replace("id INTEGER PRIMARY KEY AUTOINCREMENT", "id TEXT PRIMARY KEY")
        elif layout == "descending_id":
            schema = schema.replace(
                "id INTEGER PRIMARY KEY AUTOINCREMENT", "id INTEGER PRIMARY KEY DESC"
            )
        path = self.root / name
        sessions = "custom_sessions" if layout == "custom" else "agent_sessions"
        messages = "custom_messages" if layout == "custom" else "agent_messages"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(schema)
            for session_id in ("A", "a"):
                db.execute(f"INSERT INTO {sessions}(session_id) VALUES (?)", (session_id,))
                for role in ("user", "assistant"):
                    db.execute(
                        f"INSERT INTO {messages}(session_id,message_data) VALUES (?,?)",
                        (session_id, json.dumps({"role": role, "content": session_id + role})),
                    )
        return path

    async def read(self, path, *, session_id="A", source_version="0.26.2"):
        return await SQLiteHistory.read(path, session_id=session_id, source_version=source_version)

    async def test_exact_versions_binary_names_and_private_export(self):
        path = self.colliding_file("default.sqlite")
        original = path.read_bytes()
        for version in ("0.26.0", "0.26.1", "0.26.2"):
            for name in ("A", "a"):
                with self.subTest(version=version, name=name):
                    history = await self.read(path, session_id=name, source_version=version)
                    exported = json.loads(history.export())
                    self.assertEqual(
                        set(exported), {"version", "source_version", "session_id", "turns"}
                    )
                    self.assertEqual(exported["version"], 1)
                    self.assertEqual(exported["source_version"], version)
                    self.assertEqual(exported["session_id"], name)
                    self.assertEqual(len(exported["turns"]), 1)
                    self.assertEqual(
                        exported["turns"][0][0]["content"],
                        [{"type": "input_text", "text": name + "user"}],
                    )
                    self.assertEqual(
                        SQLiteHistory.from_export(history.export()).export(), history.export()
                    )
                    self.assertNotIn(str(path), history.export())
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [path.name])

    async def test_nondefault_schemas_fail_before_content_selection(self):
        from openai_agents.codex.extensions import sqlite_import

        for layout in (
            "nocase",
            "custom",
            "text_id",
            "descending_id",
            "split_type",
            "view",
            "advanced",
        ):
            with self.subTest(layout=layout):
                path = self.colliding_file(layout + ".sqlite", layout=layout)
                if layout in ("view", "advanced"):
                    with closing(sqlite3.connect(path)) as db, db:
                        if layout == "view":
                            db.execute("ALTER TABLE agent_messages RENAME TO hidden_messages")
                            db.execute(
                                "CREATE VIEW agent_messages AS SELECT * FROM hidden_messages"
                            )
                        else:
                            # Advanced branch membership is independent of the base message table.
                            db.execute(
                                "CREATE TABLE message_structure (session_id TEXT, "
                                "message_id INTEGER, branch_id TEXT, sequence_number INTEGER)"
                            )
                original = path.read_bytes()
                # A schema rejection must precede parsing even the first selected private row.
                with patch.object(
                    sqlite_import, "_json", side_effect=AssertionError("content read")
                ):
                    with self.assertRaises(RunError) as error:
                        await self.read(path)
                self.assertEqual(error.exception.code, "unsupported_history")
                self.assertIsNone(error.exception.__context__)
                self.assertIsNone(error.exception.__cause__)
                self.assertEqual(path.read_bytes(), original)

    async def test_custom_schema_and_release_attestation_are_separate(self):
        path = self.colliding_file("custom.sqlite", layout="custom")
        for version in ("0.26.0", "0.26.1", "0.26.2"):
            with self.subTest(version=version):
                with self.assertRaises(RunError) as error:
                    await self.read(path, source_version=version)
                self.assertEqual(error.exception.code, "unsupported_history")
        with self.assertRaises(RunError) as error:
            await self.read(self.root / "absent.sqlite", source_version="0.26.3")
        self.assertEqual(error.exception.code, "unsupported_history_version")
        self.assertFalse((self.root / "absent.sqlite").exists())

    async def test_lookup_index_is_optional(self):
        source = historical_file(self.root / "source.sqlite")
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("DROP INDEX idx_agent_messages_session_id")
        exported = json.loads((await self.read(source, session_id="invoice")).export())
        self.assertEqual(len(exported["turns"]), 2)

    async def test_source_journal_fails_without_recovery_or_changes(self):
        source = historical_file(self.root / "source.sqlite")
        journal = source.with_name(source.name + "-journal")
        journal.write_bytes(b"synthetic busy marker")
        original = source.read_bytes()
        with self.assertRaises(RunError) as error:
            await self.read(source, session_id="invoice")
        self.assertEqual(error.exception.code, "history_source_busy")
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(journal.read_bytes(), b"synthetic busy marker")
        self.assertEqual({p.name for p in self.root.iterdir()}, {source.name, journal.name})

    async def test_review_rejection_preserves_separate_destination(self):
        source = historical_file(self.root / "source.sqlite")
        history = await self.read(source, session_id="invoice")
        target = self.root / "destination.sqlite"
        original = source.read_bytes()

        async def reject(_turn):
            return False

        with self.assertRaises(RunError) as error:
            await Agent(model="offline").import_sqlite(
                history,
                session_id="invoice",
                source_version="0.26.2",
                storage=SQLiteSessionStorage(target),
                approve=reject,
                environment=None,
            )
        self.assertEqual(error.exception.code, "history_import_rejected")
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual({p.name for p in self.root.iterdir()}, {source.name})

    async def assert_destination_rejected(self, import_source, target, *, session_id="invoice"):
        from openai_agents.codex import engine

        reviewed = []
        original_files = {p.name: p.read_bytes() for p in self.root.iterdir() if p.is_file()}

        async def approve(turn):
            reviewed.append(turn)
            return True

        # A regression must stop before opening native code, even on the unfixed reader.
        with patch.object(engine, "Engine", side_effect=AssertionError("engine opened")):
            with self.assertRaisesRegex(ValueError, "separate"):
                await Agent(model="offline").import_sqlite(
                    import_source,
                    session_id=session_id,
                    source_version="0.26.2",
                    storage=SQLiteSessionStorage(target),
                    approve=approve,
                    environment=None,
                )
        self.assertEqual(reviewed, [])
        self.assertEqual({p.name for p in self.root.iterdir()}, set(original_files))
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, original_files)

    async def test_all_routes_protect_original_and_aliases_before_review(self):
        source = historical_file(self.root / "v0.sqlite")
        history = await self.read(source, session_id="invoice")
        for route in (source, history, SQLiteHistory.from_export(history.export())):
            for alias in ("original", "hardlink", "symlink"):
                with self.subTest(route=type(route).__name__, alias=alias):
                    target = source if alias == "original" else self.root / alias
                    if alias == "hardlink":
                        os.link(source, target)
                    elif alias == "symlink":
                        target.symlink_to(source)
                    try:
                        await self.assert_destination_rejected(route, target)
                    finally:
                        if target != source:
                            target.unlink()

    async def test_export_without_provenance_protects_other_legacy_and_custom_stores(self):
        source = historical_file(self.root / "source.sqlite")
        exported = SQLiteHistory.from_export(
            (await self.read(source, session_id="invoice")).export()
        )
        for layout in ("default", "custom", "nocase"):
            with self.subTest(layout=layout):
                target = self.colliding_file(layout + ".sqlite", layout=layout)
                await self.assert_destination_rejected(exported, target)

    async def test_review_cannot_replace_destination_with_legacy_file(self):
        source = historical_file(self.root / "source.sqlite")
        history = await self.read(source, session_id="invoice")
        original = source.read_bytes()
        target = self.root / "destination.sqlite"

        async def approve(_turn):
            if not target.exists():
                os.link(source, target)
            return True

        with self.assertRaisesRegex(ValueError, "separate"):
            await Agent(model="offline").import_sqlite(
                history,
                session_id="invoice",
                source_version="0.26.2",
                storage=SQLiteSessionStorage(target),
                approve=approve,
                environment=None,
            )
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual({p.name for p in self.root.iterdir()}, {source.name, target.name})

    async def test_destination_with_uncheckpointed_schema_fails_without_side_effects(self):
        source = historical_file(self.root / "source.sqlite")
        history = await self.read(source, session_id="invoice")
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                target = self.root / "destination.sqlite"
                with closing(sqlite3.connect(target)):
                    pass
                sidecar = target.with_name(target.name + suffix)
                sidecar.write_bytes(b"synthetic busy marker")
                try:
                    await self.assert_destination_rejected(history, target)
                finally:
                    sidecar.unlink()
                    target.unlink()

    async def test_existing_native_destination_and_commit_errors_are_preserved(self):
        from openai_agents.codex import ConversationState, engine

        class PreparedEngine:
            # Isolate the SDK storage boundary; native replay remains coordinator-owned.
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def _open_session(self, *_args, **_kwargs):
                pass

            async def _request(self, method, params):
                assert method == "import_history"
                assert len(params["turns"]) == 2
                return ConversationState(version=1, thread_id="prepared", items=[])

        source = historical_file(self.root / "source.sqlite")
        original = source.read_bytes()
        exported = SQLiteHistory.from_export(
            (await self.read(source, session_id="invoice")).export()
        )
        for fail_commit in (False, True):
            with self.subTest(fail_commit=fail_commit):
                target = self.root / ("failure.sqlite" if fail_commit else "success.sqlite")
                storage = SQLiteSessionStorage(target)
                async with storage.lock("invoice"):
                    pass
                if fail_commit:
                    with closing(sqlite3.connect(target)) as db, db:
                        db.execute(
                            "CREATE TRIGGER broken BEFORE INSERT ON agents_codex_conversations "
                            "BEGIN SELECT RAISE(ABORT, 'save failed'); END"
                        )
                with patch.object(engine, "Engine", PreparedEngine):
                    kwargs = {
                        "session_id": "invoice",
                        "source_version": "0.26.2",
                        "storage": storage,
                        "approve": allow,
                        "environment": None,
                    }
                    if fail_commit:
                        with self.assertRaisesRegex(sqlite3.IntegrityError, "save failed"):
                            await Agent(model="offline").import_sqlite(exported, **kwargs)
                    else:
                        state = await Agent(model="offline").import_sqlite(exported, **kwargs)
                        self.assertEqual(state["version"], 5)
                        self.assertEqual(state["sdk_settings"]["version"], 4)
                        with self.assertRaises(RunError) as error:
                            await Agent(model="offline").import_sqlite(exported, **kwargs)
                        self.assertEqual(error.exception.code, "session_exists")
                async with storage.lock("invoice") as record:
                    self.assertEqual(record.state is None, fail_commit)
        self.assertEqual(source.read_bytes(), original)


def test_advanced_public_writer_is_rejected_before_branch_contents(tmp_path):
    async def run():
        # This retained public writer independently demonstrates why base-table selection
        # cannot represent branch history. The historical default DDL is covered above.
        from openai_agents.classic.extensions.memory.advanced_sqlite_session import (
            AdvancedSQLiteSession,
        )

        source = tmp_path / "branched.sqlite"
        writer = AdvancedSQLiteSession(session_id="invoice", db_path=source, create_tables=True)
        try:
            await writer.add_items(
                [
                    {"role": "user", "content": "main question"},
                    {"role": "assistant", "content": "main answer"},
                ]
            )
            await writer.create_branch_from_turn(1, "alternative")
            await writer.add_items(
                [
                    {"role": "user", "content": "alternative question"},
                    {"role": "assistant", "content": "alternative answer"},
                ]
            )
            selected = await writer.get_items()
            with closing(sqlite3.connect(source)) as db:
                all_rows = db.execute(
                    "SELECT message_data FROM agent_messages WHERE session_id='invoice' ORDER BY id"
                ).fetchall()
            assert len(all_rows) > len(selected)
        finally:
            writer.close()
        original = source.read_bytes()
        with pytest.raises(RunError) as error:
            await SQLiteHistory.read(source, session_id="invoice", source_version="0.26.0")
        assert error.value.code == "unsupported_history"
        assert source.read_bytes() == original

    asyncio.run(run())


@pytest.mark.parametrize("preamble", [False, True])
def test_classic_writer_assistant_input_text_imports_as_output_text(mock_model, tmp_path, preamble):
    from openai_agents.classic import SQLiteSession
    from openai_agents.classic.models.chatcmpl_converter import Converter

    rows = [
        {"role": "user", "content": "Which invoice was recorded?"},
        {
            "role": "assistant",
            "content": [{"type": "input_text", "text": "Recorded invoice 35."}],
        },
    ]
    if preamble:
        rows[-1]["type"] = "message"
        rows[1:1] = [
            {
                "role": "assistant",
                "content": [{"type": "input_text", "text": "Checking invoice 35."}],
            },
            CLASSIC[1],
            CLASSIC[2],
        ]
    # The retained Classic replay converter accepts this supported assistant input shape.
    assert Converter.items_to_messages([rows[0], rows[-1]])[-1]["content"] == [
        {"type": "text", "text": "Recorded invoice 35."}
    ]

    async def run():
        source = tmp_path / "v0.sqlite"
        writer = SQLiteSession("invoice", source)
        try:
            await writer.add_items(rows)
            assert await writer.get_items() == rows
        finally:
            writer.close()
        original = source.read_bytes()
        history = await SQLiteHistory.read(source, session_id="invoice", source_version="0.26.2")
        exported = history.export()
        restored = SQLiteHistory.from_export(exported)
        assert restored.export() == exported
        (turn,) = json.loads(exported)["turns"]
        assistant = [item for item in turn if item.get("role") == "assistant"]
        expected_texts = (
            ["Checking invoice 35.", "Recorded invoice 35."]
            if preamble
            else ["Recorded invoice 35."]
        )
        assert [item["content"] for item in assistant] == [
            [{"type": "output_text", "text": text}] for text in expected_texts
        ]
        reviewed = []

        async def review(current):
            reviewed.append(current)
            return True

        destination = SQLiteSessionStorage(tmp_path / "alpha.sqlite")
        agent = Agent(model="offline")
        await agent.import_sqlite(
            restored if preamble else source,
            session_id="invoice",
            source_version="0.26.2",
            storage=destination,
            approve=review,
            environment=None,
        )
        assert reviewed == [turn] and not mock_model.requests
        mock_model.reply("Invoice 35.")
        result = await agent.run(
            "Which invoice was it?", storage=destination, session_id="invoice", environment=None
        )
        assert result.final_output == "Invoice 35."
        sent = [item for item in mock_model.requests[0]["input"] if item.get("role") == "assistant"]
        assert [item["content"] for item in sent] == [
            [{"type": "output_text", "text": text}] for text in expected_texts
        ]
        assert source.read_bytes() == original
        assert not list(tmp_path.glob("v0.sqlite-*"))

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad_message",
    [
        {"role": "assistant", "content": [None]},
        {"role": "assistant", "content": [{"type": "input_text"}]},
        {"role": "assistant", "content": [{"type": "input_text", "text": 35}]},
        {"role": "assistant", "content": [{"type": "input_image", "image_url": "private"}]},
        {"role": "assistant", "content": [{"type": "refusal", "refusal": "private"}]},
        {
            "role": "assistant",
            "content": [{"type": "input_text", "text": "private", "approved": True}],
        },
        {
            "role": "assistant",
            "content": [{"type": "input_text", "text": "private", "annotations": [{}]}],
        },
        {
            "role": "assistant",
            "content": [{"type": "input_text", "text": "private", "logprobs": [{}]}],
        },
        {
            "role": "assistant",
            "content": [{"type": "input_text", "text": "private"}],
            "approved": True,
        },
        {
            "role": "assistant",
            "content": [{"type": "input_text", "text": "private"}],
            "status": "in_progress",
        },
        {"role": "user", "content": [{"type": "output_text", "text": "private"}]},
        {"role": "developer", "content": [{"type": "input_text", "text": "private"}]},
    ],
)
def test_classic_writer_assistant_text_keeps_rejections(tmp_path, bad_message):
    from openai_agents.classic import SQLiteSession
    from openai_agents.codex import engine

    async def run():
        source = tmp_path / "v0.sqlite"
        writer = SQLiteSession("invoice", source)
        try:
            await writer.add_items(
                [
                    {"role": "user", "content": "Question"},
                    bad_message,
                    {"role": "assistant", "content": "Done."},
                ]
            )
        finally:
            writer.close()
        original = source.read_bytes()
        reviewed = []

        async def review(turn):
            reviewed.append(turn)
            return True

        with patch.object(engine, "Engine", side_effect=AssertionError("engine opened")):
            with pytest.raises(RunError) as error:
                await Agent(model="offline").import_sqlite(
                    source,
                    session_id="invoice",
                    source_version="0.26.2",
                    storage=SQLiteSessionStorage(tmp_path / "destination.sqlite"),
                    approve=review,
                    environment=None,
                )
        assert error.value.code == "unsupported_history" and error.value.__context__ is None
        assert not reviewed
        assert source.read_bytes() == original
        assert sorted(path.name for path in tmp_path.iterdir()) == [source.name]

    asyncio.run(run())
