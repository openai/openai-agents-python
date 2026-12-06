"""S01: public progress persistence with owned, disposable stock workers."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from openai_agents import Agent
from openai_agents.codex import (
    ModelProvider,
    RunError,
    Session,
    SQLiteSessionStorage,
    function_tool,
)
from openai_agents.codex.extensions.store_filter import FilteredConversationStore
from openai_agents.codex.testing import mock_responses

SECRET = "synthetic-private-marker-s01"
FIRST = "accepted-first-result"


async def redact(state):
    # The application owns redaction of all duplicated strings, including progress.
    def visit(value):
        if isinstance(value, str):
            return value.replace(SECRET, "[removed]")
        if isinstance(value, list):
            return [visit(item) for item in value]
        if isinstance(value, dict):
            return {key: visit(item) for key, item in value.items()}
        return value

    return type(state)(visit(state))


def worker(directory, enabled, flavour="plain"):
    """Wait in tool two; only the parent test may kill this owned process."""
    directory = Path(directory)

    @function_tool
    async def first() -> str:
        with (directory / "effects").open("a") as output:
            output.write("first\n")
        return f"{FIRST}: {SECRET}"

    @function_tool
    async def second() -> str:
        with (directory / "effects").open("a") as output:
            output.write("second\n")
        (directory / "second-started").touch()
        await asyncio.Event().wait()
        return "unreachable"

    async def run():
        selected_first = (
            replace(first, input_transform=lambda value: value) if flavour == "policy" else first
        )
        provider = (
            ModelProvider(base_url=os.environ["OPENAI_BASE_URL"], api_key="synthetic-provider")
            if flavour == "provider"
            else None
        )
        options = {"persist_progress": True} if enabled else {}
        storage = FilteredConversationStore(
            SQLiteSessionStorage(directory / "state.db", **options), transform=redact
        )
        async with Agent(model="test", tools=[selected_first, second]).session(
            storage=storage, environment=None, provider=provider
        ) as session:
            (directory / "session-id").write_text(session.id)
            await session.run(f"Run both tools {SECRET}")

    with mock_responses(directory / "provider") as model:
        model.call("first", {})
        model.call("second", {})
        asyncio.run(run())


def kill_during_second(directory, *, enabled, flavour="plain"):
    import openai_agents

    source = Path(openai_agents.__file__).resolve().parent.parent
    # The stock extension can live in a separate verified installation. Never copy it.
    import openai_agents.codex as codex

    paths = list(codex.__path__)
    bootstrap = (
        "import sys;sys.path.insert(0,sys.argv.pop(1));"
        "import openai_agents.codex as c;c.__path__[:]=sys.argv.pop(1).split('|');"
        "sys.path.insert(0,sys.argv.pop(1));"
        "from test_partial_progress import worker;"
        "worker(sys.argv[1],sys.argv[2]=='yes',sys.argv[3])"
    )
    with subprocess.Popen(
        [
            sys.executable,
            "-IB",
            "-c",
            bootstrap,
            str(source),
            "|".join(paths),
            str(Path(__file__).parent),
            str(directory),
            "yes" if enabled else "no",
            flavour,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            deadline = time.monotonic() + 20
            while not (directory / "second-started").exists():
                assert process.poll() is None, process.communicate()
                assert time.monotonic() < deadline, "Worker did not reach its second tool"
                time.sleep(0.01)
            session_id = (directory / "session-id").read_text()

            async def still_owned():
                with pytest.raises(RunError) as busy:
                    async with SQLiteSessionStorage(directory / "state.db").lock(session_id):
                        pytest.fail("A checkpoint must not release the live worker's lease")
                assert busy.value.code == "conversation_busy"

            asyncio.run(still_owned())
            # SIGKILL cannot run Python finally blocks or SDK snapshot cleanup.
            process.kill()
            _, error = process.communicate(timeout=10)
            assert process.returncode == -signal.SIGKILL, error
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)
    assert (directory / "effects").read_text() == "first\nsecond\n"
    return (directory / "session-id").read_text()


@pytest.mark.skipif(sys.platform == "win32", reason="The acceptance probe requires SIGKILL")
def test_default_worker_loss_has_no_partial_checkpoint(tmp_path):
    session_id = kill_during_second(tmp_path, enabled=False)

    async def inspect():
        storage = SQLiteSessionStorage(tmp_path / "state.db")
        # Try the public read-only resume before offering any live callback.
        with pytest.raises(RunError) as missing:
            async with Session.resume(session_id, storage=storage, environment=None):
                pytest.fail("The default snapshot still requires current tool bindings")
        assert missing.value.code == "session_bindings_required"
        async with storage.lock(session_id) as stored:
            serialized = stored.state.to_json()
            assert FIRST not in serialized
            assert "Run both tools" not in serialized
            assert "sdk_progress" not in stored.state

    asyncio.run(inspect())


@pytest.mark.skipif(sys.platform == "win32", reason="The acceptance probe requires SIGKILL")
def test_worker_loss_read_only_resume_retains_filtered_progress(tmp_path, monkeypatch):
    session_id = kill_during_second(tmp_path, enabled=True)
    effects = (tmp_path / "effects").read_text()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Read-only recovery must not open the native runtime")

    monkeypatch.setattr("openai_agents.codex.engine._native", forbidden)

    async def inspect():
        # Reading through the default backend also detects an abandoned progress record.
        storage = SQLiteSessionStorage(tmp_path / "state.db")
        async with Session.resume(session_id, storage=storage) as reopened:
            state = reopened.snapshot()
            progress = state["sdk_progress"]
            assert progress["status"] == "interrupted"
            assert progress["input"] == "Run both tools [removed]"
            assert progress["turn_id"]
            outputs = [i for i in progress["items"] if i["type"] == "tool_call_output"]
            calls = [i for i in progress["items"] if i["type"] == "tool_call"]
            assert [i["name"] for i in calls] == ["first", "second"]
            assert len(outputs) == 1
            assert outputs[0]["call_id"] == calls[0]["call_id"]
            assert FIRST in json.dumps(outputs[0])
            assert progress["responses"]
            assert state["version"] == 4
            assert state["sdk_native_state"]["version"] == 1
            settings = state["sdk_native_state"]["sdk_settings"]["agent"]
            for tool in settings["tools"]:
                assert tool.get("handler") is None
            with pytest.raises(RunError) as refused:
                await reopened.run("Continue")
            assert refused.value.code == "turn_interrupted"
        async with Session.resume(session_id, storage=storage) as again:
            assert again.snapshot() == state
        # Recovered progress is still stored as interrupted after closing the reader.
        async with storage.lock(session_id) as saved:
            assert saved.state == state

    asyncio.run(inspect())
    assert (tmp_path / "effects").read_text() == effects
    for path in tmp_path.glob("state.db*"):
        if path.is_file():
            data = path.read_bytes()
            assert SECRET.encode() not in data
            assert b"mock-api-key" not in data
    monkeypatch.undo()
    with mock_responses(tmp_path / "raw-reader") as model:

        async def raw():
            async with SQLiteSessionStorage(tmp_path / "state.db").lock(session_id) as saved:
                state = saved.state
            with pytest.raises(RunError) as refused:
                await Agent(model="test").run("Continue", state=state, environment=None)
            assert refused.value.code == "turn_interrupted"

        asyncio.run(raw())
        assert model.requests == []


@pytest.mark.parametrize("explicit_provider", [False, True])
def test_successful_turn_removes_progress_and_preserves_normal_resume(
    mock_model, tmp_path, explicit_provider
):
    mock_model.reply("Done")
    mock_model.reply("Continued")

    async def run():
        provider = (
            ModelProvider(base_url=os.environ["OPENAI_BASE_URL"], api_key="s01-synthetic-key")
            if explicit_provider
            else None
        )
        storage = SQLiteSessionStorage(tmp_path / "state.db", persist_progress=True)
        async with Agent(model="test").session(
            storage=storage, environment=None, provider=provider
        ) as session:
            result = await session.run("Hello")
            assert "sdk_progress" not in result.state
            session_id = session.id
        async with Session.resume(
            session_id, storage=storage, environment=None, provider=provider
        ) as session:
            result = await session.run("Continue")
            assert result.final_output == "Continued"
            assert "s01-synthetic-key" not in result.state.to_json()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["filter", "store", "strip-progress"])
def test_failed_input_checkpoint_starts_no_request_or_tool(mock_model, tmp_path, failure):
    effects = []

    @function_tool
    async def action() -> str:
        effects.append("effect")
        return "result"

    class FailingStore(SQLiteSessionStorage):
        def _save(self, key, state):
            if failure == "store" and "sdk_progress" in state:
                raise OSError("Synthetic commit failure")
            super()._save(key, state)

    async def transform(state):
        if failure == "filter" and "sdk_progress" in state:
            raise OSError("Synthetic filter failure")
        if failure == "strip-progress":
            state.pop("sdk_progress", None)
        return await redact(state)

    async def run():
        backend = FailingStore(tmp_path / "state.db", persist_progress=True)
        storage = FilteredConversationStore(backend, transform=transform)
        async with Agent(model="test", tools=[action]).session(
            storage=storage, environment=None
        ) as session:
            session_id = session.id
            with pytest.raises((OSError, ValueError)):
                await session.run(f"Input {SECRET}")
        async with backend.lock(session_id) as stored:
            assert "sdk_progress" not in stored.state
            assert SECRET not in stored.state.to_json()

    asyncio.run(run())
    assert effects == mock_model.requests == []


def test_checkpoint_retains_lease_and_survives_exception(tmp_path):
    from openai_agents.codex import ConversationState

    async def run():
        storage = SQLiteSessionStorage(tmp_path / "state.db", persist_progress=True)
        with pytest.raises(RuntimeError, match="later failure"):
            async with storage.lock("session") as stored:
                stored.state = ConversationState(version=1, thread_id="thread", items=[])
                await stored.checkpoint()
                with pytest.raises(RuntimeError, match="task owning"):
                    await asyncio.create_task(stored.checkpoint())
                with pytest.raises(RunError) as busy:
                    async with storage.lock("session"):
                        pass
                assert busy.value.code == "conversation_busy"
                stored.state["unsaved"] = True
                raise RuntimeError("later failure")
        with pytest.raises(RunError) as ended:
            await stored.checkpoint()
        assert ended.value.code == "unsupported_storage"
        async with storage.lock("session") as reopened:
            assert "unsaved" not in reopened.state

    asyncio.run(run())


def test_legacy_store_rejects_progress_option_before_request(mock_model, tmp_path):
    async def run():
        storage = SQLiteSessionStorage(tmp_path / "state.db", persist_progress=True)
        with pytest.raises(RunError) as refused:
            await Agent(model="test").run(
                "Hello", store=storage, conversation_id="session", environment=None
            )
        assert refused.value.code == "unsupported_storage"

    asyncio.run(run())
    assert mock_model.requests == []
