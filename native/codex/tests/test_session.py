import asyncio

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    EngineError,
    FunctionTool,
    InMemorySessionStorage,
    ItemCompleted,
    RunError,
    RunResult,
    ToolCallItem,
    function_tool,
)


def test_run_then_stream_and_hand_off(mock_model, workspace):
    mock_model.reply("Café Luna.")
    mock_model.reply("Thursday.")
    mock_model.reply("Booked.")
    agent = Agent(model="gpt-5.4")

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

        agent = Agent(model="gpt-5.4", tools=[wait])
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
        async with Agent(model="gpt-5.4", tools=[confirm]).session(workspace=workspace) as session:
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
    agent = Agent(model="gpt-5.4")
    storage = InMemorySessionStorage()

    async def run():
        async with agent.stream(
            input="Pick a neighborhood.", storage=storage, environment=None
        ) as stream:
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


def test_closing_one_embedded_session_preserves_another_pending_callback(mock_model, monkeypatch):
    def forbid_subprocess(*_args, **_kwargs):
        pytest.fail("A conversation-only session must not launch a harness process")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbid_subprocess)
    mock_model.call("lookup", {"key": "first"}, call_id="same")
    mock_model.call("lookup", {"key": "second"}, call_id="same")
    mock_model.reply("Second answer.")

    async def chat():
        started = {"first": asyncio.Event(), "second": asyncio.Event()}
        release = asyncio.Event()

        @function_tool
        async def lookup(key: str) -> str:
            started[key].set()
            await release.wait()
            return f"result for {key}"

        agent = Agent(model="gpt-5.4", tools=[lookup])
        async with (
            agent.session(environment=None) as left,
            agent.session(environment=None) as right,
        ):
            first = asyncio.create_task(left.run("Left question."))
            await started["first"].wait()
            second = asyncio.create_task(right.run("Right question."))
            try:
                await started["second"].wait()
                await left.close()
                with pytest.raises(RunError) as exc:
                    await first
                assert exc.value.code == "turn_aborted"
            finally:
                release.set()
            result = await second
            assert result.session_id == right.id != left.id
            assert result.output_text == "Second answer."
            assert "Left question." not in result.state.to_json()
            assert "result for second" in str(mock_model.requests[-1]["input"])

    asyncio.run(asyncio.wait_for(chat(), timeout=30))


@pytest.mark.parametrize("callback", ["decorated", "approval"])
def test_interrupt_waits_for_sync_callback_before_reusing_session(mock_model, callback):
    import threading

    approval = callback == "approval"
    mock_model.call("lookup", {})
    mock_model.reply("Next turn.")

    async def chat():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        finished = threading.Event()

        def hold():
            loop.call_soon_threadsafe(started.set)
            if not release.wait(timeout=5):
                raise TimeoutError("Callback was never released")
            finished.set()

        def approve(_request):
            hold()
            return True

        @function_tool(needs_approval=approval)
        def lookup() -> str:
            if approval:
                pytest.fail("A cancelled approval must not invoke the tool")
            hold()
            return "Late result"

        agent = Agent(
            model="gpt-5.4", tools=[lookup], approval_handler=approve if approval else None
        )
        async with agent.session(environment=None) as session:
            turn = asyncio.create_task(session.run("Look it up."))
            stop = None
            try:
                await asyncio.wait_for(started.wait(), timeout=10)
                stop = asyncio.create_task(session.interrupt())
                done, _ = await asyncio.wait({stop}, timeout=0.3)
                assert not done
                with pytest.raises(EngineError, match="active turn"):
                    await session.run("Too early.")
            finally:
                release.set()
                if stop is not None:
                    await asyncio.wait_for(stop, timeout=10)
                with pytest.raises(RunError) as exc:
                    await asyncio.wait_for(turn, timeout=10)
                assert exc.value.code == "turn_aborted"
            assert finished.is_set()
            assert (await session.run("Continue.")).output_text == "Next turn."
            assert "Late result" not in str(mock_model.requests[-1]["input"])

    asyncio.run(asyncio.wait_for(chat(), timeout=30))


def test_manual_sync_tool_can_return_an_awaitable(mock_model):
    completed = []

    def handler(arguments):
        async def output():
            completed.append(arguments["value"])
            return "Resolved result"

        return output()

    tool = FunctionTool(
        name="lookup",
        description="Look up a value.",
        parameters={
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": False,
        },
        handler=handler,
    )
    mock_model.call("lookup", {"value": "Lisbon"})
    mock_model.reply("Done.")
    result = asyncio.run(
        asyncio.wait_for(
            Agent(model="gpt-5.4", tools=[tool]).run("Look it up.", environment=None),
            timeout=20,
        )
    )
    assert result.output_text == "Done."
    assert completed == ["Lisbon"]
    assert "Resolved result" in str(mock_model.requests[-1]["input"])


def test_manual_sync_handler_uses_calling_loop(mock_model):
    calls = []
    mock_model.call("lookup", {})
    mock_model.reply("Done.")

    async def chat():
        loop = asyncio.get_running_loop()

        def handler(arguments):
            assert asyncio.get_running_loop() is loop
            calls.append(arguments)
            result = loop.create_future()
            loop.call_soon(result.set_result, "Loop result")
            return result

        tool = FunctionTool(
            name="lookup",
            description="Look up a value.",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            handler=handler,
        )
        result = await Agent(model="test", tools=[tool]).run("Look it up.", environment=None)
        assert result.output_text == "Done."

    asyncio.run(asyncio.wait_for(chat(), timeout=20))
    assert calls == [{}]
    assert "Loop result" in str(mock_model.requests[-1]["input"])


def test_interrupt_cancels_manual_handler_awaitable(mock_model):
    mock_model.call("lookup", {})
    mock_model.reply("Next turn.")

    async def chat():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        calls = []
        pending = loop.create_future()

        def handler(arguments):
            assert asyncio.get_running_loop() is loop
            calls.append(arguments)
            started.set()
            return pending

        tool = FunctionTool(
            name="lookup",
            description="Look up a value.",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            handler=handler,
        )
        async with Agent(model="test", tools=[tool]).session(environment=None) as session:
            turn = asyncio.create_task(session.run("Look it up."))
            await started.wait()
            with pytest.raises(EngineError, match="active turn"):
                await session.run("Too early.")
            await session.interrupt()
            with pytest.raises(RunError) as exc:
                await turn
            assert exc.value.code == "turn_aborted"
            assert pending.cancelled()
            assert calls == [{}]
            assert (await session.run("Continue.")).output_text == "Next turn."
            assert "Loop result" not in str(mock_model.requests[-1]["input"])

    asyncio.run(asyncio.wait_for(chat(), timeout=30))
