import asyncio

import pytest

from agents.models._codex_session.agent import Agent
from agents.models._codex_session.errors import EngineError, RunError
from agents.models._codex_session.events import ItemCompleted
from agents.models._codex_session.items import ToolCallItem
from agents.models._codex_session.result import ConversationState, RunResult
from agents.models._codex_session.store import InMemorySessionStorage
from agents.models._codex_session.tool import function_tool
from tests.fixtures.codex_session._model import DIRECT_MODEL


def test_run_then_stream_and_hand_off(mock_model, workspace):
    mock_model.reply("Café Luna.")
    mock_model.reply("Thursday.")
    mock_model.reply("Booked.")
    agent = Agent(model=DIRECT_MODEL)

    async def chat():
        async with agent.session(workspace=workspace) as session:
            assert session.snapshot() is None
            session_id = session.id
            first = await session.run(input="Pick a café.")
            assert first.session_id == session_id
            assert first.output_text == "Café Luna."
            assert first.items
            saved = session.snapshot()
            assert saved is not None and saved == first.state
            first.state["items"].clear()
            async for event in session.stream("Pick a date."):
                if isinstance(event, RunResult):
                    assert session.snapshot() == event.state
                    assert event.state.thread_id == saved.thread_id
                    assert event.turn_id != first.turn_id
                else:
                    assert session.snapshot() == saved

        await session.close()
        with pytest.raises(EngineError, match="closed"):
            await session.run("Too late.")
        checkpoint = session.snapshot()
        assert checkpoint is not None
        state = ConversationState.from_json(checkpoint.to_json())
        async with agent.session(workspace=workspace, state=state) as resumed:
            assert resumed.id == session_id
            assert resumed.snapshot() == state
            await resumed.run("Book it.")

    asyncio.run(chat())
    assert "Café Luna." in str(mock_model.requests[1]["input"])
    assert "Café Luna." in str(mock_model.requests[2]["input"])
    assert "Thursday." in str(mock_model.requests[2]["input"])


def test_interrupt_pending_tool_and_continue_here_or_elsewhere(mock_model, workspace):
    mock_model.call("wait", {})
    mock_model.reply("Live.")
    mock_model.reply("Restored.")

    async def chat():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
            return "Done"

        agent = Agent(model=DIRECT_MODEL, tools=[wait])
        storage = InMemorySessionStorage()
        async with agent.session(workspace=workspace, storage=storage) as session:
            run = asyncio.create_task(session.run("Wait for the courier."))
            await asyncio.wait_for(started.wait(), timeout=10)
            with pytest.raises(EngineError, match="active turn"):
                await session.run("Overlap")
            await asyncio.wait_for(session.cancel(), timeout=10)
            assert cancelled.is_set()
            with pytest.raises(RunError) as exc:
                await run
            assert exc.value.code == "turn_aborted"
            assert exc.value.turn_id
            assert any(isinstance(item, ToolCallItem) for item in exc.value.new_items)
            saved = session.snapshot()
            assert saved is not None
            async with agent.session(
                workspace=workspace, storage=storage, session_id=session.id
            ) as resumed:
                assert resumed.snapshot() == saved
            await session.interrupt()
            live = await session.run("Change of plans.")
        restored = await agent.run("Change of plans.", workspace=workspace, state=saved)
        assert live.state.thread_id == restored.state.thread_id == saved.thread_id

    asyncio.run(chat())
    live, resumed = [r["input"] for r in mock_model.requests[1:]]
    end = next(i for i, item in enumerate(live) if "<turn_aborted>" in str(item))
    assert "Wait for the courier." in str(live[:end])
    assert any(item["type"] == "function_call_output" for item in live[:end])
    assert resumed[: end + 1] == live[: end + 1]


def test_close_paused_stream_then_start_another_turn(mock_model, workspace):
    @function_tool
    def confirm() -> str:
        raise AssertionError("Called after stream was closed")

    mock_model.call("confirm", {})
    mock_model.reply("Cancelled.")

    async def chat():
        async with Agent(model=DIRECT_MODEL, tools=[confirm]).session(
            workspace=workspace
        ) as session:
            events = session.stream("Confirm the reservation.")
            async for event in events:
                if isinstance(event, ItemCompleted) and isinstance(event.item, ToolCallItem):
                    break
            await asyncio.wait_for(events.aclose(), timeout=10)
            return await session.run("Cancel instead.")

    assert asyncio.run(chat()).final_output == "Cancelled."


def test_collect_result_after_partial_or_complete_stream(mock_model):
    mock_model.reply("Alfama.")
    mock_model.reply("Hotel A.")
    agent = Agent(model=DIRECT_MODEL)
    storage = InMemorySessionStorage()

    async def run():
        async with agent.stream(input="Pick a neighborhood.", storage=storage) as stream:
            await anext(stream)
            result = await stream.get_final_result()
        assert result.output_text == "Alfama."
        async with agent.session(storage=storage, session_id=result.session_id) as session:
            async with session.stream("Pick a hotel.") as events:
                types = [event.api_type async for event in events]
            assert "agent.session.turn.item.done" in types
            assert types[-1] == "agent.session.turn.completed"
            assert (await events.get_final_result()).output_text == "Hotel A."

    asyncio.run(run())
