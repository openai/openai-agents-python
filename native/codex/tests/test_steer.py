"""Targeted corrections through real native admission and settled checkpoints."""

import asyncio
import json

import pytest

from openai_agents.codex import (
    Agent,
    RunError,
    RunHooks,
    SQLiteSessionStorage,
    TurnStarted,
    function_tool,
)


def active_id(session) -> str:
    turn_id = session.active_turn_id
    assert turn_id is not None
    return turn_id


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_steer_accepts_before_checkpoint_and_sqlite_resume_records_once(
    mock_model, tmp_path, stream
):
    mock_model.call("wait", {}, call_id="waiting")
    mock_model.reply("Updated answer.")
    mock_model.reply("Resumed.")
    checked = []
    calls = []

    def check(text):
        checked.append(text)
        return True

    async def exercise():
        started = asyncio.Event()
        release = asyncio.Event()

        @function_tool
        async def wait() -> str:
            calls.append(True)
            started.set()
            await release.wait()
            return "tool receipt"

        agent = Agent(model="fixture", tools=[wait])
        database = tmp_path / "sessions.sqlite"
        async with agent.session(
            storage=SQLiteSessionStorage(database), input_guardrail=check
        ) as session:
            assert session.active_turn_id is None
            operation = (
                session.stream("Begin.").get_final_result() if stream else session.run("Begin.")
            )
            task = asyncio.create_task(operation)
            try:
                await started.wait()
                turn_id = session.active_turn_id
                assert turn_id
                assert await session.steer("Correction: use metric units.", turn_id=turn_id) is None
                assert not task.done()
                saved = session.snapshot()
                assert saved is not None and "Correction:" not in saved.to_json()
                release.set()
                result = await task
                assert result.final_output == "Updated answer."
                assert result.turn_id == turn_id
                assert "Correction: use metric units." in result.state.to_json()
                assert session.snapshot() == result.state
                assert session.active_turn_id is None
            finally:
                release.set()
                if not task.done():
                    await session.interrupt()
                await asyncio.gather(task, return_exceptions=True)
        async with agent.session(
            storage=SQLiteSessionStorage(database), session_id=session.id, input_guardrail=check
        ) as resumed:
            assert (await resumed.run("Continue.")).final_output == "Resumed."
        assert calls == [True]

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert checked == ["Begin.", "Correction: use metric units.", "Continue."]
    assert len(mock_model.requests) == 3
    for request in mock_model.requests[1:]:
        text = json.dumps(request["input"])
        assert text.count("Correction: use metric units.") == 1
        assert "tool receipt" in text


def test_steer_does_not_wait_for_a_paused_stream_reader(mock_model):
    mock_model.call("save", {})
    mock_model.reply("Updated.")

    @function_tool
    def save() -> str:
        return "saved"

    async def exercise():
        async with Agent(model="fixture", tools=[save]).session() as session:
            async with session.stream("Save.") as events:
                first = await anext(events)
                while not isinstance(first, TurnStarted):
                    first = await anext(events)
                assert session.active_turn_id == first.turn_id
                await session.steer(input="Include the receipt.", turn_id=first.turn_id)
                result = await events.get_final_result()
                assert result.final_output == "Updated."
                assert "Include the receipt." in result.state.to_json()

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert "Include the receipt." in str(mock_model.requests[-1]["input"])


def test_tool_callback_can_await_steer(mock_model):
    mock_model.call("save", {})
    mock_model.reply("Corrected.")

    async def exercise():
        @function_tool
        async def save() -> str:
            await session.steer("Use this correction.", turn_id=active_id(session))
            return "saved once"

        async with Agent(model="fixture", tools=[save]).session() as session:
            result = await session.run("Save")
            assert result.final_output == "Corrected."

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert "Use this correction." in str(mock_model.requests[-1]["input"])


def test_model_observer_can_await_steer_without_blocking_reader(mock_model):
    mock_model.call("save", {})
    mock_model.reply("Corrected.")

    @function_tool
    def save() -> str:
        return "saved once"

    async def exercise():
        class Watch(RunHooks):
            async def on_model_response(self, _context, _agent, response):
                if any(item.type == "tool_call" for item in response.output):
                    await session.steer("Use observed correction.", turn_id=active_id(session))

        async with Agent(model="fixture", tools=[save]).session(hooks=Watch()) as session:
            result = await session.run("Save")
            assert result.final_output == "Corrected."

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert "Use observed correction." in str(mock_model.requests[-1]["input"])


@pytest.mark.parametrize("decision", [False, None, "error"])
def test_correction_guardrail_rejection_never_reaches_model_or_history(mock_model, decision):
    mock_model.call("wait", {})
    mock_model.reply("Original answer.")
    checked = []

    async def exercise():
        started = asyncio.Event()
        release = asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.set()
            await release.wait()
            return "receipt"

        def check(text):
            checked.append(text)
            if text == "private correction":
                if decision == "error":
                    raise RuntimeError("private policy failure")
                return decision
            return True

        async with Agent(model="fixture", tools=[wait]).session(input_guardrail=check) as session:
            task = asyncio.create_task(session.run("Original"))
            try:
                await started.wait()
                with pytest.raises(RunError) as error:
                    await session.steer("private correction", turn_id=active_id(session))
                expected = "input_rejected" if decision is False else "input_guardrail_failed"
                assert error.value.code == expected
                assert error.value.state is None and not task.done()
                assert "private" not in repr(vars(error.value))
                release.set()
                result = await task
                assert "private correction" not in result.state.to_json()
            finally:
                release.set()
                if not task.done():
                    await session.interrupt()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert checked == ["Original", "private correction"]
    assert "private correction" not in str(mock_model.requests)


def test_cancelled_guardrail_does_not_submit_correction(mock_model):
    mock_model.call("wait", {})
    mock_model.reply("Original answer.")

    async def exercise():
        started = asyncio.Event()
        release = asyncio.Event()
        checking = asyncio.Event()
        cancelled = asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.set()
            await release.wait()
            return "receipt"

        async def check(text):
            if text == "cancelled correction":
                checking.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return True

        async with Agent(model="fixture", tools=[wait]).session(input_guardrail=check) as session:
            task = asyncio.create_task(session.run("Original"))
            try:
                await started.wait()
                correction = asyncio.create_task(
                    session.steer("cancelled correction", turn_id=active_id(session))
                )
                await checking.wait()
                correction.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await correction
                await cancelled.wait()
                release.set()
                result = await task
                assert "cancelled correction" not in result.state.to_json()
            finally:
                release.set()
                if not task.done():
                    await session.interrupt()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert "cancelled correction" not in str(mock_model.requests)


def test_checked_correction_cannot_move_to_a_successor_turn(mock_model):
    mock_model.call("wait", {})
    mock_model.call("wait", {})
    mock_model.reply("Second answer.")

    async def exercise():
        starts = asyncio.Queue()
        release = asyncio.Event()
        checking = asyncio.Event()
        approve = asyncio.Event()

        @function_tool
        async def wait() -> str:
            starts.put_nowait(True)
            await release.wait()
            return "receipt"

        async def check(text):
            if text == "old correction":
                checking.set()
                await approve.wait()
            return True

        async with Agent(model="fixture", tools=[wait]).session(input_guardrail=check) as session:
            first = asyncio.create_task(session.run("First"))
            await starts.get()
            old_id = active_id(session)
            correction = asyncio.create_task(session.steer("old correction", turn_id=old_id))
            await checking.wait()
            await session.interrupt()
            with pytest.raises(RunError):
                await first
            second = asyncio.create_task(session.run("Second"))
            try:
                await starts.get()
                assert session.active_turn_id != old_id
                approve.set()
                with pytest.raises(RunError) as error:
                    await correction
                assert error.value.code == "stale_turn"
                release.set()
                result = await second
                assert "old correction" not in result.state.to_json()
            finally:
                approve.set()
                release.set()
                if not second.done():
                    await session.interrupt()
                await asyncio.gather(correction, second, return_exceptions=True)

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert "old correction" not in str(mock_model.requests)


def test_stale_ids_are_rejected_by_python_and_native_admission(mock_model):
    mock_model.call("wait", {})
    mock_model.reply("Done.")
    checked = []

    async def exercise():
        started = asyncio.Event()
        release = asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.set()
            await release.wait()
            return "receipt"

        def check(text):
            checked.append(text)
            return True

        async with Agent(model="fixture", tools=[wait]).session(input_guardrail=check) as session:
            with pytest.raises(RunError) as idle:
                await session.steer("Idle", turn_id="old-turn")
            assert idle.value.code == "stale_turn"
            task = asyncio.create_task(session.run("Original"))
            try:
                await started.wait()
                with pytest.raises(RunError) as stale:
                    await session.steer("Stale", turn_id="wrong-turn")
                assert stale.value.code == "stale_turn"
                # Exercise stock native admission independently of Python's earlier check.
                native = session._engine._native
                assert native is not None
                assert await native.steer("Native stale", "wrong-turn") is False
                release.set()
                await task
                assert (
                    await native.steer("Native idle", session.active_turn_id or "old-turn") is False
                )
            finally:
                release.set()
                if not task.done():
                    await session.interrupt()
                await asyncio.gather(task, return_exceptions=True)
        assert checked == ["Original"]

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert "Native" not in str(mock_model.requests)


@pytest.mark.parametrize(
    ("text", "turn_id"), [("", "id"), ("   ", "id"), (None, "id"), ("Valid", ""), ("Valid", None)]
)
def test_invalid_corrections_fail_before_any_model_request(mock_model, text, turn_id):
    async def exercise():
        async with Agent(model="fixture").session() as session:
            with pytest.raises(RunError) as error:
                await session.steer(text, turn_id=turn_id)
            assert error.value.code == "invalid_input"

    asyncio.run(exercise())
    assert not mock_model.requests


def test_concurrent_corrections_stay_with_their_own_session(mock_model):
    mock_model.call("wait", {})
    mock_model.call("wait", {})
    mock_model.reply("Done.")
    mock_model.reply("Done.")

    async def exercise():
        started = asyncio.Queue()
        release = asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.put_nowait(True)
            await release.wait()
            return "receipt"

        agent = Agent(model="fixture", tools=[wait])
        async with agent.session() as left, agent.session() as right:
            first = asyncio.create_task(left.run("Left"))
            await started.get()
            second = asyncio.create_task(right.run("Right"))
            try:
                await started.get()
                left_id, right_id = left.active_turn_id, right.active_turn_id
                assert left_id and right_id and left_id != right_id
                with pytest.raises(RunError) as wrong_session:
                    await right.steer("Cross session correction", turn_id=left_id)
                assert wrong_session.value.code == "stale_turn"
                # A native handle can address only its own root, even with another valid turn ID.
                native = right._engine._native
                assert native is not None
                assert await native.steer("Cross session native", left_id) is False
                await asyncio.gather(
                    left.steer("Left correction one.", turn_id=left_id),
                    left.steer("Left correction two.", turn_id=left_id),
                    right.steer("Right correction.", turn_id=right_id),
                )
                release.set()
                one, two = await asyncio.gather(first, second)
                left_state, right_state = one.state.to_json(), two.state.to_json()
                assert "Left correction one." in left_state
                assert "Left correction two." in left_state
                assert "Right correction." not in left_state
                assert "Right correction." in right_state
                assert "Left correction" not in right_state
                assert "Cross session" not in left_state + right_state
            finally:
                release.set()
                if not first.done():
                    await left.interrupt()
                if not second.done():
                    await right.interrupt()
                await asyncio.gather(first, second, return_exceptions=True)

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert "Cross session" not in str(mock_model.requests)
