import asyncio

import pytest

from openai_agents.codex import Agent, RunError, Session, SQLiteSessionStorage
from openai_agents.experimental.model_steps import use_model_steps


def long_reply(model, tokens):
    model.events(
        {"type": "response.created", "response": {"id": "long"}},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Remember me."}],
            },
        },
        {
            "type": "response.completed",
            "response": {
                "id": "long",
                "usage": {"input_tokens": tokens - 1, "output_tokens": 1, "total_tokens": tokens},
            },
        },
    )


@pytest.mark.parametrize("streaming", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize(
    "limit,tokens,compacted",
    [
        (None, 48_000, False),
        (32_000, 48_000, True),
        (10_000_000, 2_000_000, True),
    ],
    ids=["default", "earlier", "model-limit"],
)
def test_auto_compaction_after_resume(mock_model, tmp_path, streaming, limit, tokens, compacted):
    long_reply(mock_model, tokens)
    if compacted:
        mock_model.respond({"type": "compaction", "encrypted_content": "saved-summary"})
    mock_model.reply("Continued.")

    async def turn(session, text):
        if streaming:
            return await session.stream(text).get_final_result()
        return await session.run(text)

    async def run():
        db = SQLiteSessionStorage(tmp_path / "turns.db")
        agent = Agent(model="test", auto_compact_token_limit=limit)
        async with agent.session(environment=None, storage=db) as session:
            first = await turn(session, "Start")
            assert first.usage.turn.total_tokens == tokens
        async with Session.resume(first.session_id, storage=db, environment=None) as resumed:
            second = await turn(resumed, "Continue")
            assert second.final_output == "Continued."

    asyncio.run(run())
    assert len(mock_model.requests) == (3 if compacted else 2)
    if compacted:
        assert any(item["type"] == "compaction_trigger" for item in mock_model.requests[1]["input"])
        assert "saved-summary" in str(mock_model.requests[-1]["input"])


@pytest.mark.parametrize("limit", [0, -1, True, 2**63])
def test_invalid_limit_fails_before_model_work(mock_model, limit):
    with pytest.raises(ValueError, match="auto_compact_token_limit"):
        asyncio.run(Agent(model="test", auto_compact_token_limit=limit).run("Start"))
    assert not mock_model.requests


@pytest.mark.parametrize("limit", [0, 32_000])
def test_model_steps_reject_compaction_override_before_dispatch(limit):
    async def dispatch(_request):
        pytest.fail("A model step must not discard the compaction limit")

    with use_model_steps(dispatch), pytest.raises(RunError, match="auto_compact_token_limit"):
        asyncio.run(Agent(model="test", auto_compact_token_limit=limit).run("Start"))
