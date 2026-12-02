import asyncio
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from openai_agents.codex import Agent, ConversationState, RunError, RunResult, StoredConversation
from openai_agents.codex.testing import mock_responses


def test_fresh_engine_resumes_serialized_conversation(tmp_path):
    with TemporaryDirectory() as root, mock_responses(Path(root)) as model:
        model.reply("Let's meet at Café Luna.")
        first = asyncio.run(Agent(model="gpt-5.4").run("Pick a café.", workspace=root))
        saved = first.state.to_json()

    state = ConversationState.from_json(saved)
    assert state == first.state
    assert state.codex_revision and re.fullmatch(r"[0-9a-f]{40}", state.codex_revision)

    with mock_responses(tmp_path) as model:
        future_state = ConversationState(state, version=state["version"] + 1)
        with pytest.raises(RunError) as error:
            asyncio.run(Agent(model="gpt-5.4").run("Which one?", state=future_state))
        assert error.value.code == "invalid_state"
        assert not model.requests

        model.reply("Café Luna.")
        second = asyncio.run(
            Agent(model="gpt-5.4").run("Which one?", workspace=tmp_path, state=state)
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
        async def lock(self, _conversation_id):
            conversation = StoredConversation(None)
            yield conversation
            assert conversation.state is not None
            raise OSError("Save failed")

    async def run():
        agent = Agent(model="gpt-5.4")
        async for event in agent.stream(
            "Pick a café.", workspace=workspace, store=FailingStore(), conversation_id="booking"
        ):
            assert not isinstance(event, RunResult)

    with pytest.raises(OSError, match="Save failed"):
        asyncio.run(run())


@pytest.mark.parametrize("session_id", [False, True])
@pytest.mark.parametrize("dictionary", [False, True])
def test_engine_resumes_snapshot_then_runs_another_turn(mock_model, dictionary, session_id):
    from openai_agents.codex import Engine

    mock_model.reply("Lisbon.")
    mock_model.reply("Alfama.")
    mock_model.reply("Take the tram.")

    async def run():
        agent = Agent(model="test")
        first = await agent.run("Pick a city.", environment=None)
        state = (
            json.loads(first.state.to_json())
            if dictionary
            else ConversationState.from_json(first.state.to_json())
        )
        if session_id:
            state["session_id"] = "saved-session"
        else:
            state.pop("session_id", None)
        expected_id = state.get("session_id", state["thread_id"])
        async with Engine() as engine:
            second = await engine.run(agent, "Pick a neighborhood.", environment=None, state=state)
            third = await engine.run(
                agent, "How do I get there?", environment=None, state=second.state
            )
        assert second.session_id == third.session_id == expected_id
        assert "Lisbon." in str(mock_model.requests[1]["input"])
        assert "Lisbon." in str(mock_model.requests[2]["input"])
        assert "Alfama." in str(mock_model.requests[2]["input"])
        assert third.final_output == "Take the tram."

    asyncio.run(run())
