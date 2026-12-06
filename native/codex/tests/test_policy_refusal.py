import asyncio
import json

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    Engine,
    InMemorySessionStorage,
    ResponseCompleted,
    RunError,
    Runner,
    RunResult,
    TokenUsage,
    function_tool,
)
from openai_agents.codex.extensions.store_filter import FilteredConversationStore
from openai_agents.codex.testing import MockModel


def refuse(model: MockModel, *, created: bool = True) -> None:
    events = []
    if created:
        events.append({"type": "response.created", "response": {"id": "resp_refused"}})
    events.append(
        {
            "type": "response.failed",
            "response": {
                "id": "resp_refused",
                "error": {"code": "cyber_policy", "message": "Synthetic policy refusal"},
            },
        }
    )
    model.events(*events)


@pytest.mark.parametrize("route", ["runner", "engine", "session"])
def test_refusal_commits_completed_work_before_raising(mock_model: MockModel, route: str) -> None:
    calls = []

    @function_tool
    def record() -> str:
        calls.append("once")
        return "tool_receipt"

    mock_model.call("record", {})
    refuse(mock_model)
    mock_model.reply("Summary")

    async def run() -> None:
        store = InMemorySessionStorage()
        agent = Agent(model="offline-test", tools=[record])
        key = "owner"
        with pytest.raises(RunError, match="Synthetic policy refusal") as raised:
            if route == "session":
                async with agent.session(storage=store) as session:
                    key = session.id
                    await session.run("Record once")
            elif route == "engine":
                async with Engine() as engine:
                    await engine.run(agent, "Record once", store=store, conversation_id=key)
            else:
                await Runner.run(agent, "Record once", store=store, conversation_id=key)
        error = raised.value
        assert type(error) is RunError
        assert error.code == "cyber_policy"
        assert error.state is not None
        assert error.details["response_id"] == "resp_refused"
        assert error.turn_id and error.new_items
        assert [r.response_id for r in error.usage.responses] == ["resp_1"]
        assert error.usage.turn is not None and error.usage.turn.total_tokens == 2
        assert error.usage.thread is not None and error.usage.thread.total_tokens == 2
        assert len(mock_model.requests) == 2
        async with store.lock(key) as saved:
            assert saved.state == error.state
            assert error.state.session_id == key
            assert "tool_receipt" in error.state.to_json()

        result = await agent.run("Summarize", store=store, conversation_id=key, environment=None)
        assert result.final_output == "Summary"
        assert "tool_receipt" in json.dumps(mock_model.requests[-1]["input"])
        assert calls == ["once"]

    asyncio.run(run())


def test_refusal_never_reuses_a_previous_response_id(mock_model: MockModel) -> None:
    mock_model.reply("First")
    refuse(mock_model)
    refuse(mock_model, created=False)
    mock_model.reply("Continued")

    async def run() -> None:
        async with Agent(model="offline-test").session() as session:
            first = await session.run("Start")
            for response_id in ("resp_refused", None):
                with pytest.raises(RunError) as raised:
                    async for event in session.stream("Next"):
                        assert not isinstance(event, RunResult)
                error = raised.value
                assert error.code == "cyber_policy"
                assert error.details["response_id"] == response_id
                assert error.state is not None
                assert error.usage.turn is None and not error.usage.responses
                assert error.usage.thread == first.usage.thread
                assert session.snapshot() == error.state
            assert (await session.run("Continue")).final_output == "Continued"

    asyncio.run(run())


@pytest.mark.parametrize("streaming", [False, True])
def test_refusal_preserves_partial_usage_separately_from_prior_turns(
    mock_model: MockModel, streaming: bool
) -> None:
    @function_tool
    def record() -> str:
        return "Recorded"

    mock_model.reply("Earlier turn")
    mock_model.call("record", {})
    # Raw SSE preserves a gateway response that omits usage, unlike the default script.
    response = {"id": "resp_without_usage"}
    mock_model.events(
        {"type": "response.created", "response": response},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "id": "item_without_usage",
                "type": "function_call",
                "call_id": "call_without_usage",
                "name": "record",
                "arguments": "{}",
            },
        },
        {"type": "response.completed", "response": response},
    )
    mock_model.events(
        {"type": "response.created", "response": {"id": "resp_refused"}},
        {
            "type": "response.failed",
            "response": {
                "id": "resp_refused",
                "error": {"code": "cyber_policy", "message": "Synthetic policy refusal"},
                "usage": {"input_tokens": 7, "output_tokens": 4, "total_tokens": 11},
            },
        },
    )

    async def run() -> None:
        async with Agent(model="offline-test", tools=[record]).session() as session:
            first = await session.run("Start")
            with pytest.raises(RunError) as raised:
                if streaming:
                    async for _ in session.stream("Record twice"):
                        pass
                else:
                    await session.run("Record twice")
            error = raised.value
            assert error.code == "cyber_policy"
            assert error.details["response_id"] == "resp_refused"
            assert [r.response_id for r in error.usage.responses] == [
                "resp_2",
                "resp_without_usage",
            ]
            assert error.usage.responses[0].tokens == TokenUsage(
                input_tokens=1,
                cached_input_tokens=0,
                cache_write_input_tokens=0,
                output_tokens=1,
                reasoning_output_tokens=0,
                total_tokens=2,
            )
            assert error.usage.responses[1].tokens is None
            assert error.usage.turn is None
            assert first.usage.thread is not None and first.usage.thread.total_tokens == 2
            assert error.usage.thread is not None and error.usage.thread.total_tokens == 4

    asyncio.run(run())


def test_only_settled_policy_refusals_can_resume(mock_model: MockModel) -> None:
    refuse(mock_model)

    async def run() -> None:
        agent = Agent(model="offline-test")
        with pytest.raises(RunError) as raised:
            await agent.run("Start")
        assert raised.value.code == "cyber_policy"
        state = raised.value.state
        assert state is not None
        terminal = state["items"][-1]["payload"]
        assert terminal["type"] == "task_complete"
        terminal["error"]["codex_error_info"] = "invalid_prompt"
        for truncated in (False, True):
            if truncated:
                state["items"].pop()
            with pytest.raises(RunError) as invalid:
                await agent.run("Continue", state=state, environment=None)
            assert invalid.value.code == "invalid_state"
        assert len(mock_model.requests) == 1

    asyncio.run(run())


@pytest.mark.parametrize("route", ["runner", "engine", "session", "session_stream"])
def test_failed_refusal_commit_preserves_the_save_error_and_refusal(
    mock_model: MockModel, route: str
) -> None:
    refuse(mock_model)

    async def run() -> None:
        backend = InMemorySessionStorage()
        save_error = OSError("Synthetic save failure")

        async def fail_on_turn(state: ConversationState) -> ConversationState:
            if len(state["items"]) > 1:
                raise save_error
            return state

        filtered = FilteredConversationStore(backend, transform=fail_on_turn)
        agent = Agent(model="offline-test")
        key = "owner"
        before = None
        with pytest.raises(OSError, match="Synthetic save failure") as raised:
            if route in ("session", "session_stream"):
                async with agent.session(storage=filtered) as session:
                    key = session.id
                    before = session.snapshot()
                    if route == "session":
                        await session.run("Start")
                    else:
                        async for _event in session.stream("Start"):
                            pass
            elif route == "engine":
                async with Engine() as engine:
                    await engine.run(agent, "Start", store=filtered, conversation_id=key)
            else:
                await Runner.run(agent, "Start", store=filtered, conversation_id=key)
        assert raised.value is save_error
        refusal = raised.value.__cause__
        assert isinstance(refusal, RunError)
        assert refusal.code == "cyber_policy"
        assert refusal.details["response_id"] == "resp_refused"
        assert refusal.state is not None and refusal.state != before
        assert len(mock_model.requests) == 1
        if route in ("session", "session_stream"):
            assert session.snapshot() == before
        async with backend.lock(key) as record:
            assert record.state == before

    asyncio.run(run())


def test_consumer_exception_cannot_supply_a_checkpoint(mock_model: MockModel) -> None:
    refuse(mock_model)
    mock_model.reply("Unrelated")

    async def run() -> None:
        agent = Agent(model="offline-test")
        with pytest.raises(RunError) as previous:
            await agent.run("First conversation")
        assert previous.value.code == "cyber_policy" and previous.value.state is not None
        store = InMemorySessionStorage()
        async with agent.stream(
            "Second conversation", store=store, conversation_id="other"
        ) as stream:
            async for event in stream:
                if isinstance(event, ResponseCompleted):
                    break
            with pytest.raises(RunError) as thrown:
                await stream.athrow(previous.value)
            assert thrown.value is previous.value
        async with store.lock("other") as record:
            assert record.state is None

    asyncio.run(run())
