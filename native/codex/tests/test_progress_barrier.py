"""Real callback, SQLite and prior-reader boundaries for durable progress."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from openai_agents import Agent
from openai_agents.codex import Engine, RunError, SQLiteSessionStorage, function_tool
from openai_agents.codex.extensions.store_filter import FilteredConversationStore
from openai_agents.codex.testing import mock_responses

from .test_partial_progress import SECRET, kill_during_second, redact


def has_receipt(state):
    return any(
        i["type"] == "tool_call_output" for i in state.get("sdk_progress", {}).get("items", [])
    )


def read_saved(path, session_id):
    with sqlite3.connect(path) as db:
        return json.loads(
            db.execute(
                "SELECT snapshot FROM agents_codex_conversations WHERE conversation_id = ?",
                (session_id,),
            ).fetchone()[0]
        )


@pytest.mark.parametrize("fail", [False, True], ids=["suspended", "failed"])
def test_same_response_receipt_settles_before_queued_handler(
    mock_model, tmp_path, monkeypatch, fail
):
    import openai_agents.codex.engine as engine

    async def run():
        second_queued = asyncio.Event()
        second_started = asyncio.Event()
        writing = asyncio.Event()
        release = threading.Event()
        committed = threading.Event()
        effects = []
        queued = set()
        original = engine._TurnControl.dispatch

        def observe(control, callbacks, reply):
            original(control, callbacks, reply)
            if reply["params"].get("details", {}).get("tool") == "work":
                queued.add(reply["id"])
            if len(queued) == 2:
                second_queued.set()

        # Observe actual registration without replacing dispatch or transport.
        monkeypatch.setattr(engine._TurnControl, "dispatch", observe)
        loop = asyncio.get_running_loop()

        class SuspendedStore(SQLiteSessionStorage):
            def _save(self, key, state):
                if has_receipt(state) and not committed.is_set():
                    loop.call_soon_threadsafe(writing.set)
                    assert release.wait(10), "Receipt write was never released"
                    if fail:
                        raise OSError("Synthetic receipt write failure")
                    super()._save(key, state)
                    committed.set()
                else:
                    super()._save(key, state)

        @function_tool
        async def work(n: int) -> str:
            if not effects:
                # Native may deliver siblings in either order. Hold whichever
                # acquired the invocation lock until both callbacks are queued.
                await second_queued.wait()
                effects.append(n)
                return SECRET
            second_started.set()
            assert committed.is_set(), "Second handler crossed an uncommitted receipt"
            effects.append(n)
            return "second result"

        mock_model.respond(
            {"type": "function_call", "name": "work", "call_id": "first", "arguments": '{"n":1}'},
            {"type": "function_call", "name": "work", "call_id": "second", "arguments": '{"n":2}'},
        )
        if not fail:
            mock_model.reply("Finished")
        path = tmp_path / "progress.db"
        storage = FilteredConversationStore(
            SuspendedStore(path, persist_progress=True), transform=redact
        )
        async with Agent(model="test", tools=[work]).session(
            storage=storage, environment=None
        ) as session:
            task = asyncio.create_task(session.run("Both calls"))
            try:
                await asyncio.wait_for(writing.wait(), 10)
                assert second_queued.is_set()
                assert len(effects) == 1
                assert not second_started.is_set()
                assert not has_receipt(read_saved(path, session.id))
                assert len(mock_model.requests) == 1
            finally:
                release.set()
            if fail:
                with pytest.raises(OSError, match="Synthetic receipt write failure"):
                    await asyncio.wait_for(task, 10)
                assert len(effects) == 1
                assert not second_started.is_set()
                assert len(mock_model.requests) == 1
            else:
                result = await asyncio.wait_for(task, 10)
                assert result.final_output == "Finished"
                assert sorted(effects) == [1, 2]
                assert "sdk_progress" not in result.state
                assert SECRET.encode() not in path.read_bytes()
                assert "[removed]" in path.read_text(errors="ignore")

    asyncio.run(run())


@pytest.mark.parametrize("interrupt", [False, True], ids=["continue", "interrupt"])
def test_native_continuation_waits_for_committed_receipt(
    mock_model, tmp_path, monkeypatch, interrupt
):
    import openai_agents.codex.engine as engine

    async def run():
        writing = asyncio.Event()
        release = threading.Event()
        committed = threading.Event()
        continuation = []
        authorizations = []
        loop = asyncio.get_running_loop()
        original_write = engine._write

        def observe_write(native, message):
            if isinstance(message.get("result"), dict) and "contentItems" in message["result"]:
                authorizations.append(committed.is_set())
            original_write(native, message)

        monkeypatch.setattr(engine, "_write", observe_write)

        class Requests(list):
            def append(self, request):
                if self:
                    continuation.append(committed.is_set())
                super().append(request)

        mock_model.requests = Requests()

        class Store(SQLiteSessionStorage):
            def _save(self, key, state):
                if has_receipt(state) and not committed.is_set():
                    loop.call_soon_threadsafe(writing.set)
                    assert release.wait(10)
                    super()._save(key, state)
                    committed.set()
                else:
                    super()._save(key, state)

        @function_tool
        async def action() -> str:
            return "result"

        mock_model.call("action", {})
        if not interrupt:
            mock_model.reply("Done")
        async with Agent(model="test", tools=[action]).session(
            storage=Store(tmp_path / "state.db", persist_progress=True), environment=None
        ) as session:
            task = asyncio.create_task(session.run("Run action"))
            try:
                await asyncio.wait_for(writing.wait(), 10)
                assert len(mock_model.requests) == 1
                assert not has_receipt(read_saved(tmp_path / "state.db", session.id))
                if interrupt:
                    stopping = asyncio.create_task(session.interrupt())
                    await asyncio.sleep(0)
            finally:
                release.set()
            if interrupt:
                await asyncio.wait_for(stopping, 10)
                with pytest.raises(RunError) as stopped:
                    await asyncio.wait_for(task, 10)
                assert stopped.value.code == "turn_aborted"
                assert stopped.value.state["version"] == 4
                assert has_receipt(stopped.value.state)
                assert stopped.value.state["sdk_progress"]["status"] == "interrupted"
                with pytest.raises(RunError) as refused:
                    await session.run("Do not restart")
                assert refused.value.code == "turn_interrupted"
            else:
                assert (await asyncio.wait_for(task, 10)).final_output == "Done"
        assert continuation == ([] if interrupt else [True])
        assert authorizations == ([] if interrupt else [True])

    asyncio.run(run())


@pytest.mark.parametrize("progress", [False, True])
def test_independent_sessions_keep_parallel_execution(mock_model, tmp_path, progress):
    async def run():
        both_started = asyncio.Event()
        started = []

        @function_tool
        async def work(n: int) -> str:
            started.append(n)
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), 10)
            return "result"

        mock_model.call("work", {"n": 1})
        mock_model.call("work", {"n": 2})
        mock_model.reply("Done")
        mock_model.reply("Done")
        storage = SQLiteSessionStorage(tmp_path / "state.db", persist_progress=progress)
        agent = Agent(model="test", tools=[work])
        result = await asyncio.wait_for(
            asyncio.gather(
                agent.run("First", storage=storage, environment=None),
                agent.run("Second", storage=storage, environment=None),
            ),
            15,
        )
        assert len(result) == 2
        assert sorted(started) == [1, 2]

    asyncio.run(run())


def test_callback_filter_cannot_erase_receipt(mock_model, tmp_path):
    effects = []

    @function_tool
    async def action() -> str:
        effects.append("action")
        return "private result"

    async def drop_receipt(state):
        if has_receipt(state):
            state["sdk_progress"]["items"] = [
                item
                for item in state["sdk_progress"]["items"]
                if item["type"] != "tool_call_output"
            ]
        return state

    mock_model.call("action", {})

    async def run():
        storage = FilteredConversationStore(
            SQLiteSessionStorage(tmp_path / "state.db", persist_progress=True),
            transform=drop_receipt,
        )
        with pytest.raises(ValueError, match="preserve conversation identities"):
            await Agent(model="test", tools=[action]).run(
                "Run action", storage=storage, environment=None
            )

    asyncio.run(run())
    assert effects == ["action"]
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("api", ["run", "stream"])
def test_exported_engine_rejects_progress_legacy_store(mock_model, tmp_path, api):
    async def run():
        async with Engine() as engine:
            with pytest.raises(RunError) as failure:
                if api == "run":
                    await engine.run(
                        Agent(model="test"),
                        "Input",
                        environment=None,
                        store=SQLiteSessionStorage(tmp_path / "db", persist_progress=True),
                        conversation_id="session",
                    )
                else:
                    async for _ in engine.stream(
                        Agent(model="test"),
                        "Input",
                        environment=None,
                        store=SQLiteSessionStorage(tmp_path / "db", persist_progress=True),
                        conversation_id="session",
                    ):
                        pytest.fail("Unsupported progress storage yielded work")
            assert failure.value.code == "unsupported_storage"

    asyncio.run(run())
    assert mock_model.requests == []


def prior_worker(directory, flavour, route, portable):
    """Executed in a fresh interpreter importing the actual prior SDK source."""
    directory = Path(directory)
    from openai_agents.codex import ConversationState, ModelProvider

    @function_tool
    async def first() -> str:
        raise AssertionError("Prior reader dispatched a tool")

    @function_tool
    async def second() -> str:
        raise AssertionError("Prior reader dispatched a tool")

    async def run(model):
        selected = (
            replace(first, input_transform=lambda value: value) if flavour == "policy" else first
        )
        provider = (
            ModelProvider(base_url=os.environ["OPENAI_BASE_URL"], api_key="synthetic-prior")
            if flavour == "provider"
            else None
        )
        agent = Agent(model="test", tools=[selected, second])
        state = ConversationState.from_json((directory / "prior-state.json").read_text())
        if portable:
            result = await agent.run("New turn", state=state, environment=None, provider=provider)
            assert result.final_output == "Portable"
        else:
            with pytest.raises(RunError):
                if route == "raw":
                    await agent.run("Must reject", state=state, environment=None, provider=provider)
                else:
                    async with agent.session(
                        storage=SQLiteSessionStorage(directory / "state.db"),
                        session_id=(directory / "session-id").read_text(),
                        environment=None,
                        provider=provider,
                    ) as session:
                        await session.run("Must reject")
            assert model.requests == []

    with mock_responses(
        directory / ("portable-provider" if portable else "prior-provider")
    ) as model:
        if portable:
            model.reply("Portable")
        asyncio.run(run(model))


@pytest.mark.skipif(sys.platform == "win32", reason="Uses an owned SIGKILL worker")
@pytest.mark.parametrize("flavour,version", [("plain", 1), ("policy", 2), ("provider", 3)])
@pytest.mark.parametrize("route", ["raw", "stored"])
def test_actual_prior_reader_rejects_envelope_but_accepts_portable(
    tmp_path, flavour, version, route
):
    source = os.environ.get("AGENTS_PROGRESS_PRIOR_SOURCE")
    if not source:
        pytest.skip("Supply the actual prior SDK source for compatibility qualification")
    import openai_agents.codex as codex

    stock = next(p for p in codex.__path__ if list(Path(p).glob("_native*.so")))
    session_id = kill_during_second(tmp_path, enabled=True, flavour=flavour)
    state = read_saved(tmp_path / "state.db", session_id)
    assert state["version"] == 4
    assert state["sdk_native_state"]["version"] == version
    assert "sdk_settings" not in state
    bootstrap = (
        "import sys;sys.path.insert(0,sys.argv[1]);import openai_agents.codex as c;"
        "c.__path__.append(sys.argv[2]);sys.path.insert(0,sys.argv[3]);"
        "from tests.test_progress_barrier import prior_worker;"
        "prior_worker(sys.argv[4],sys.argv[5],sys.argv[6],sys.argv[7]=='yes')"
    )
    for portable in [False, True]:
        (tmp_path / "prior-state.json").write_text(
            json.dumps(state["sdk_native_state"] if portable else state)
        )
        process = subprocess.run(
            [
                sys.executable,
                "-IB",
                "-c",
                bootstrap,
                source,
                stock,
                str(Path(__file__).parents[1]),
                str(tmp_path),
                flavour,
                route,
                "yes" if portable else "no",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert process.returncode == 0, process.stderr
