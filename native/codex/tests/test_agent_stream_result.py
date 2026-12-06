"""Exercise the one-shot stream's terminal boundary without a native runtime.

A session double permits exhaustion and a suppressing storage context, which
cannot be produced by a normal model reply. Cleanup and storage remain observable.
"""

import asyncio
from contextlib import asynccontextmanager

import pytest

from openai_agents.codex import Agent, EngineError, InMemorySessionStorage, RunError
from openai_agents.codex.events import TurnStarted
from openai_agents.codex.result import ConversationState, RunResult
from openai_agents.codex.usage import Usage


@pytest.mark.parametrize("outcome", ["success", "missing", "suppressed", "refusal", "close"])
def test_one_shot_stream_terminal_boundary(monkeypatch, outcome):
    state = ConversationState(version=1, thread_id="thread", items=[])
    result = RunResult(
        turn_id="turn", final_output="done", new_items=[], usage=Usage(responses=[]), state=state
    )
    refusal = RunError("Synthetic refusal", code="cyber_policy")
    refusal.state = state
    cleanup = []

    class Storage(InMemorySessionStorage):
        @asynccontextmanager
        async def lock(self, conversation_id):
            try:
                async with super().lock(conversation_id) as saved:
                    yield saved
            except EngineError:
                if outcome != "suppressed":
                    raise

    class Session:
        def _input_checks(self):
            return ()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            cleanup.append("session")

        async def stream(self, text):
            assert text == "input"
            try:
                yield TurnStarted(turn_id="turn")
                if outcome in ("missing", "suppressed"):
                    return
                if outcome == "refusal":
                    raise refusal
                yield result
            finally:
                cleanup.append("stream")

    session = Session()
    monkeypatch.setattr(Agent, "session", lambda self, **kwargs: session)

    async def run():
        storage = Storage()
        events = Agent(model="fixture").stream("input", store=storage, conversation_id="saved")
        assert await anext(events) == TurnStarted(turn_id="turn")
        if outcome == "close":
            await events.aclose()
        elif outcome == "refusal":
            with pytest.raises(RunError) as caught:
                await anext(events)
            assert caught.value is refusal
        elif outcome in ("missing", "suppressed"):
            with pytest.raises(EngineError, match="Stream ended before the result"):
                await anext(events)
        else:
            assert await anext(events) is result
        assert [event async for event in events] == []
        assert cleanup == ["stream", "session"]
        assert session._initial_check is None
        async with storage.lock("saved") as saved:
            assert saved.state == (state if outcome in ("success", "refusal") else None)

    asyncio.run(run())
