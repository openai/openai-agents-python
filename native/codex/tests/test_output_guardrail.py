import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    EngineError,
    InMemorySessionStorage,
    ItemCompleted,
    ItemStarted,
    MessageItem,
    ModelProvider,
    RunError,
    RunHooks,
    RunResult,
    Session,
    Skill,
    SQLiteSessionStorage,
    TextDelta,
    ToolCallOutputItem,
    function_tool,
)
from openai_agents.codex.testing import MockModel


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_resume_keeps_the_receipt_and_excludes_rejected_output(
    mock_model: MockModel, tmp_path: Path, stream: bool
) -> None:
    writes: list[str] = []
    observed: list[str] = []
    checked: list[str] = []
    candidate = "private answer"
    receipt = "reservation confirmed"

    @function_tool
    def reserve() -> str:
        writes.append(receipt)
        return receipt

    class Watch(RunHooks):
        async def on_final_output(self, context, agent, output):
            assert context is None and agent.tools == [reserve]
            observed.append(output)

    async def check(text: str) -> bool:
        checked.append(text)
        return text != candidate

    mock_model.call("reserve", {}, call_id="reservation")
    message = {"type": "message", "id": "answer", "role": "assistant", "content": []}
    mock_model.events(
        {"type": "response.created", "response": {"id": "resp_2"}},
        {"type": "response.output_item.added", "output_index": 0, "item": message},
        {"type": "response.output_text.delta", "item_id": "answer", "delta": candidate},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {**message, "content": [{"type": "output_text", "text": candidate}]},
        },
        {"type": "response.completed", "response": {"id": "resp_2"}},
    )
    mock_model.reply("Booked.")

    async def exercise() -> None:
        agent = Agent(model="test", tool_mode="direct", tools=[reserve])
        storage = SQLiteSessionStorage(tmp_path / "turns.sqlite")
        progress = []
        async with agent.session(storage=storage, hooks=Watch(), output_guardrail=check) as session:
            with pytest.raises(RunError) as rejected:
                if stream:
                    async for event in session.stream("Book once."):
                        progress.append(event)
                else:
                    await session.run("Book once.")
            error = rejected.value
            assert error.code == "output_rejected" and error.retryable is False
            assert error.turn_id and len(error.usage.responses) == 2
            assert candidate not in repr(vars(error))
            assert error.state == session.snapshot()
            assert not observed
            with pytest.raises(EngineError, match="closed"):
                await session.run("Use the old thread.")
            if stream:
                assert candidate not in repr(progress)
                assert any(
                    isinstance(e, ItemCompleted) and isinstance(e.item, ToolCallOutputItem)
                    for e in progress
                )
        async with storage.lock(session.id) as saved:
            assert saved.state is not None
            assert candidate not in saved.state.to_json()
            assert receipt in saved.state.to_json()
        with pytest.raises(RunError, match="output_guardrail"):
            await agent.run("Continue.", storage=storage, session_id=session.id)
        assert len(mock_model.requests) == 2
        result = await agent.run(
            "Summarize the booking.",
            storage=storage,
            session_id=session.id,
            hooks=Watch(),
            output_guardrail=check,
        )
        assert result.final_output == "Booked."
        assert checked == [candidate, "Booked."] and observed == ["Booked."]
        assert writes == [receipt]
        request = mock_model.requests[-1]["input"]
        assert candidate not in json.dumps(request)
        call, output = [row for row in request if row.get("call_id") == "reservation"]
        assert call["name"] == "reserve" and receipt in str(output["output"])
        assert candidate not in result.state.to_json()

    asyncio.run(exercise())


def test_rejection_preserves_an_identical_earlier_answer(mock_model: MockModel) -> None:
    mock_model.reply("Same text")
    mock_model.reply("Same text")
    mock_model.reply("Next")

    async def exercise() -> None:
        agent = Agent(model="test")
        first = await agent.run("First", output_guardrail=lambda _: True)
        with pytest.raises(RunError) as rejected:
            await agent.stream(
                "Same text", state=first.state, output_guardrail=lambda _: False
            ).get_final_result()
        assert rejected.value.state is not None
        snapshot = ConversationState.from_json(rejected.value.state.to_json())
        with pytest.raises(RunError, match="output_guardrail"):
            await agent.run("Continue", state=snapshot)
        events = [
            event
            async for event in agent.stream(
                "Continue", state=snapshot, output_guardrail=lambda text: text == "Next"
            )
        ]
        assert isinstance(events[-1], RunResult) and events[-1].final_output == "Next"
        assert not any(isinstance(e, TextDelta) for e in events)
        assert not any(
            isinstance(e, (ItemStarted, ItemCompleted))
            and isinstance(e.item, MessageItem)
            and e.item.role == "assistant"
            for e in events
        )
        repeated = [
            item["role"]
            for item in mock_model.requests[-1]["input"]
            if "Same text" in str(item.get("content"))
        ]
        assert repeated == ["assistant", "user"]

    asyncio.run(exercise())


def test_guardrail_follows_the_answering_agent_on_handoff(mock_model: MockModel) -> None:
    receiver = Agent(name="Help", model="specialist")
    agent = Agent(model="router", handoffs=[receiver], tool_mode="direct")
    mock_model.call("transfer_to_help", {})
    mock_model.reply("private answer")
    mock_model.reply("Accepted")
    storage = InMemorySessionStorage()

    async def exercise() -> None:
        with pytest.raises(RunError) as rejected:
            await agent.run("Help me.", storage=storage, output_guardrail=lambda _: False)
        state = rejected.value.state
        assert state is not None and "private answer" not in state.to_json()
        with pytest.raises(RunError, match="output_guardrail"):
            async with Session.resume(state.session_id, storage=storage):
                pass
        async with Session.resume(
            state.session_id, storage=storage, output_guardrail=lambda _: True
        ) as session:
            result = await session.run("Continue.")
        assert result.final_output == "Accepted"
        assert [r["model"] for r in mock_model.requests] == ["router", "specialist", "specialist"]
        assert "private answer" not in str(mock_model.requests[-1]["input"])

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["exception", "invalid", "commentary", "missing"])
def test_failed_checks_do_not_expose_the_candidate(mock_model: MockModel, failure: str) -> None:
    candidate = "private answer"
    if failure == "commentary":
        mock_model.respond(
            {
                "type": "message",
                "role": "assistant",
                "phase": "commentary",
                "content": [{"type": "output_text", "text": candidate}],
            }
        )
    elif failure == "missing":
        mock_model.respond()
    else:
        mock_model.reply(candidate)
    calls = []

    def check(text: str) -> bool:
        calls.append(text)
        if failure == "exception":
            raise ValueError(text)
        return cast(bool, 1)

    with pytest.raises(RunError) as rejected:
        asyncio.run(Agent(model="test").run("Answer.", output_guardrail=check))
    error = rejected.value
    if failure in ("commentary", "missing"):
        assert not calls and error.code == "output_rejected"
    else:
        assert calls == [candidate] and error.code == "output_guardrail_failed"
    assert error.retryable is False and error.state is not None
    assert error.__cause__ is error.__context__ is None
    assert candidate not in str(error) + repr(vars(error))


@pytest.mark.parametrize("stop", ["interrupt", "timeout"])
def test_stopping_during_the_check_keeps_completed_work(mock_model: MockModel, stop: str) -> None:
    writes: list[str] = []

    @function_tool
    def record() -> str:
        writes.append("written")
        return "receipt recorded"

    mock_model.call("record", {})
    mock_model.reply("private answer")
    mock_model.reply("Continued")

    async def exercise() -> None:
        started = asyncio.Event()
        agent = Agent(model="test", tool_mode="direct", tools=[record])
        storage = InMemorySessionStorage()

        async def late_accept(text: str) -> bool:
            assert text == "private answer"
            started.set()
            try:
                await asyncio.Future[None]()
            except asyncio.CancelledError:
                return True
            return True

        async with agent.session(storage=storage, output_guardrail=late_accept) as session:
            run = asyncio.create_task(session.run("Record once"))
            await asyncio.wait_for(started.wait(), 10)
            before = session.snapshot()
            assert before is not None and "private answer" not in before.to_json()
            if stop == "timeout":
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(run, timeout=0.01)
            else:
                await session.interrupt()
                with pytest.raises(RunError) as interrupted:
                    await run
                assert interrupted.value.code == "turn_aborted"
            snapshot = session.snapshot()
            assert snapshot is not None and "private answer" not in snapshot.to_json()
        await agent.run(
            "Continue", storage=storage, session_id=session.id, output_guardrail=lambda _: True
        )
        assert writes == ["written"]
        request = str(mock_model.requests[-1]["input"])
        assert "receipt recorded" in request and "private answer" not in request

    asyncio.run(asyncio.wait_for(exercise(), 20))


def test_prepared_state_keeps_all_required_bindings(mock_model: MockModel) -> None:
    @function_tool(input_transform=lambda args: args)
    def lookup() -> str:
        return "ok"

    provider = ModelProvider(base_url=os.environ["OPENAI_BASE_URL"], api_key="fixture-key")
    agent = Agent(
        model="test",
        tools=[lookup],
        skills=[Skill(name="map", description="Find a map", content="Map contents")],
    )

    def check(_text: str) -> bool:
        return True

    async def exercise() -> None:
        async with agent.session(
            storage=InMemorySessionStorage(), provider=provider, output_guardrail=check
        ) as session:
            state = session.snapshot()
        assert state is not None
        assert state["version"] == state["sdk_settings"]["version"] == 5
        assert "fixture-key" not in state.to_json()
        with pytest.raises(RunError, match="output_guardrail"):
            await agent.run("Resume", state=state, provider=provider)
        with pytest.raises(RunError, match="provider"):
            await agent.run("Resume", state=state, output_guardrail=check)
        with pytest.raises(RunError, match="lookup.input_transform.*skills"):
            await Agent(model="test", tools=[replace(lookup, input_transform=None)]).run(
                "Resume", state=state, provider=provider, output_guardrail=check
            )
        assert not mock_model.requests

    asyncio.run(exercise())
