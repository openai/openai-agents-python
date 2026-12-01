import asyncio
import re
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from agents.models._codex_session.agent import Agent
from agents.models._codex_session.result import ConversationState, RunResult
from agents.models._codex_session.store import StoredConversation
from agents.models._codex_session.testing import mock_responses
from tests.fixtures.codex_session._model import DIRECT_MODEL


@pytest.mark.usefixtures("native_runtime")
def test_fresh_engine_resumes_serialized_conversation(tmp_path):
    with TemporaryDirectory() as root, mock_responses(Path(root)) as model:
        model.reply("Let's meet at Café Luna.")
        first = asyncio.run(Agent(model=DIRECT_MODEL).run("Pick a café.", workspace=root))
        saved = first.state.to_json()

    state = ConversationState.from_json(saved)
    assert state == first.state
    assert state.codex_revision and re.fullmatch(r"[0-9a-f]{40}", state.codex_revision)

    with mock_responses(tmp_path) as model:
        model.reply("Café Luna.")
        second = asyncio.run(
            Agent(model=DIRECT_MODEL).run("Which one?", workspace=tmp_path, state=state)
        )

    assert second.state.thread_id == first.state.thread_id
    assert second.turn_id != first.turn_id
    messages = [
        (item["role"], part["text"])
        for item in model.requests[0]["input"]
        if item.get("role") in ("user", "assistant")
        for part in item["content"]
    ]
    assert ("user", "Pick a café.") in messages
    assert ("assistant", "Let's meet at Café Luna.") in messages
    assert messages[-1] == ("user", "Which one?")


def test_stream_reports_a_store_failure_before_delivering_result(mock_model, workspace):
    mock_model.reply("Done.")

    class FailingStore:
        @asynccontextmanager
        async def lock(self, conversation_id):
            conversation = StoredConversation(None)
            yield conversation
            assert conversation.state is not None
            raise OSError("Save failed")

    async def run():
        agent = Agent(model=DIRECT_MODEL)
        async for event in agent.stream(
            "Pick a café.", workspace=workspace, store=FailingStore(), conversation_id="booking"
        ):
            assert not isinstance(event, RunResult)

    with pytest.raises(OSError, match="Save failed"):
        asyncio.run(run())


@pytest.mark.parametrize("stored", [False, True], ids=["portable", "caller-key"])
@pytest.mark.parametrize("replace", [False, True], ids=["remove", "replace"])
def test_resume_uses_current_function_catalog(mock_model, workspace, stored, replace):
    from agents.models._codex_session.store import InMemorySessionStorage
    from agents.models._codex_session.tool import function_tool

    effects = []

    @function_tool
    def old_lookup() -> str:
        effects.append("old")
        return "old receipt"

    @function_tool
    def new_lookup() -> str:
        effects.append("new")
        return "new receipt"

    async def run():
        old = Agent(model="test-model", tools=[old_lookup])
        current = Agent(model="test-model", tools=[new_lookup] if replace else [])
        store = InMemorySessionStorage()
        mock_model.call("old_lookup", {})
        mock_model.reply("First answer.")
        if stored:
            first = await old.run("Start.", workspace=workspace, store=store, conversation_id="key")
        else:
            first = await old.run("Start.", workspace=workspace)
        saved = ConversationState.from_json(first.state.to_json())
        # A model may still ask for a removed tool it saw in the conversation.
        mock_model.call("new_lookup" if replace else "old_lookup", {})
        mock_model.reply("Second answer.")
        if stored:
            second = await current.run(
                "Continue.", workspace=workspace, store=store, conversation_id="key"
            )
        else:
            second = await current.run("Continue.", workspace=workspace, state=saved)
        assert second.final_output == "Second answer."
        assert second.state.thread_id == saved.thread_id
        assert second.state["items"][: len(saved["items"])] == saved["items"]

    asyncio.run(run())
    assert effects == (["old", "new"] if replace else ["old"])
    assert len(mock_model.requests) == 4
    first, _, resumed, follow_up = mock_model.requests
    assert any(t.get("name") == "old_lookup" for t in first["tools"])
    names = {t.get("name") for t in resumed["tools"]}
    assert "old_lookup" not in names
    assert ("new_lookup" in names) == replace
    outputs = [i["output"] for i in follow_up["input"] if i.get("type") == "function_call_output"]
    assert outputs[0] == "old receipt"
    if replace:
        assert outputs[1] == "new receipt"
    else:
        assert "unsupported" in outputs[1].lower()


def test_resume_by_session_id_still_requires_saved_handler(mock_model, workspace):
    from agents.models._codex_session.errors import RunError
    from agents.models._codex_session.store import InMemorySessionStorage
    from agents.models._codex_session.tool import function_tool

    @function_tool
    def lookup() -> str:
        return "receipt"

    async def run():
        storage = InMemorySessionStorage()
        bound = Agent(model="test-model", tools=[lookup])
        mock_model.call("lookup", {})
        mock_model.reply("First answer.")
        first = await bound.run("Start.", workspace=workspace, storage=storage)
        with pytest.raises(RunError, match="lookup") as missing:
            await Agent(model="test-model").run(
                "Continue.", workspace=workspace, storage=storage, session_id=first.session_id
            )
        assert missing.value.code == "session_bindings_required"
        assert len(mock_model.requests) == 2
        mock_model.reply("Second answer.")
        resumed = await bound.run(
            "Continue.", workspace=workspace, storage=storage, session_id=first.session_id
        )
        assert resumed.final_output == "Second answer."

    asyncio.run(run())


def test_removed_tools_keep_prepared_snapshot_resumable(mock_model, workspace):
    from agents.models._codex_session.store import InMemorySessionStorage
    from agents.models._codex_session.tool import function_tool

    @function_tool
    def old_lookup() -> str:
        raise AssertionError("Removed tool ran")

    async def run():
        old = Agent(model="test-model", tools=[old_lookup])
        current = Agent(model="test-model")
        storage = InMemorySessionStorage()
        async with old.session(workspace=workspace, storage=storage) as session:
            state = session.snapshot()
        assert state is not None
        original = state["items"]
        assert len(original) == 1
        async with current.session(workspace=workspace, storage=storage, state=state) as session:
            rebound = session.snapshot()
            assert rebound is not None
            assert rebound["items"] == original
            key = session.id
        async with current.session(storage=storage, session_id=key) as session:
            snapshot = session.snapshot()
            assert snapshot is not None
            saved = ConversationState.from_json(snapshot.to_json())
            assert saved["items"] == original
        assert not mock_model.requests

        mock_model.reply("First answer.")
        first = await current.run("Start.", workspace=workspace, state=saved)
        assert first.state["items"][:1] == original
        mock_model.reply("Second answer.")
        second = await current.run("Again.", workspace=workspace, state=first.state)
        assert second.state["items"][: len(first.state["items"])] == first.state["items"]
        assert second.final_output == "Second answer."
        assert len(mock_model.requests) == 2
        for request in mock_model.requests:
            assert all(tool.get("name") != "old_lookup" for tool in request["tools"])

    asyncio.run(run())
