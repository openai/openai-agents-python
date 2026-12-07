"""Graceful stops settle tools through the real generation gate and durable store."""

import asyncio
import json

import pytest

from openai_agents.codex import (
    Agent,
    MaxTurnsExceeded,
    RunError,
    RunHooks,
    SQLiteSessionStorage,
    function_tool,
)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("guarded", [False, True], ids=["plain", "guarded"])
def test_stop_settles_batch_and_sqlite_resume_uses_results_once(
    mock_model, tmp_path, stream, guarded
):
    mock_model.respond(
        *[
            {
                "type": "function_call",
                "name": "save",
                "arguments": json.dumps({"key": key}),
                "call_id": key,
            }
            for key in ("first", "second")
        ]
    )
    mock_model.reply("Corrected answer.")
    writes = []
    checked = []
    observed = []

    class Watch(RunHooks):
        async def on_final_output(self, _context, _agent, output):
            observed.append(output)

    def check(text):
        checked.append(text)
        return True

    async def exercise():
        started = {key: asyncio.Event() for key in ("first", "second")}
        release = {key: asyncio.Event() for key in started}
        finished = {key: asyncio.Event() for key in started}

        @function_tool
        async def save(key: str) -> str:
            started[key].set()
            await release[key].wait()
            writes.append(key)
            finished[key].set()
            return "receipt_" + key

        agent = Agent(
            model="fixture", tool_mode="direct", tools=[save], max_function_tool_concurrency=None
        )
        database = tmp_path / "sessions.sqlite"
        guardrail = check if guarded else None
        async with agent.session(
            storage=SQLiteSessionStorage(database), hooks=Watch(), output_guardrail=guardrail
        ) as session:
            await session.stop_after_step()
            operation = (
                session.stream("Save both.").get_final_result()
                if stream
                else session.run("Save both.")
            )
            task = asyncio.create_task(operation)
            try:
                await asyncio.gather(*(event.wait() for event in started.values()))
                await session.stop_after_step()
                await session.stop_after_step()
                assert not task.done() and not writes
                release["second"].set()
                await finished["second"].wait()
                assert not task.done()
                release["first"].set()
                result = await task
                assert result.stopped and result.final_output is None
                assert writes == ["second", "first"]
                assert not checked and not observed
                assert len(mock_model.requests) == 1
                assert result.state == session.snapshot()
                assert "receipt_first" in result.state.to_json()
                assert "receipt_second" in result.state.to_json()
            finally:
                for event in release.values():
                    event.set()
                if not task.done():
                    await session.interrupt()
                await asyncio.gather(task, return_exceptions=True)
        async with agent.session(
            storage=SQLiteSessionStorage(database),
            session_id=session.id,
            hooks=Watch(),
            output_guardrail=guardrail,
        ) as resumed:
            answer = await resumed.run("Use those receipts; do not save again.")
            assert answer.final_output == "Corrected answer." and not answer.stopped
            assert writes == ["second", "first"]
            assert checked == (["Corrected answer."] if guarded else [])
            assert observed == ["Corrected answer."]

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert len(mock_model.requests) == 2
    items = mock_model.requests[-1]["input"]
    for key in ("first", "second"):
        output = [
            item
            for item in items
            if item.get("type") == "function_call_output" and item.get("call_id") == key
        ]
        assert len(output) == 1 and "receipt_" + key in str(output[0]["output"])
    assert "Use those receipts" in str(items)


def test_stop_from_tool_does_not_wait_for_itself_and_resets_for_next_turn(mock_model):
    mock_model.call("save", {})
    mock_model.call("save", {})
    mock_model.reply("Complete.")
    calls = []

    async def exercise():
        @function_tool
        async def save() -> str:
            calls.append(True)
            if len(calls) == 1:
                await session.stop_after_step()
            return "saved"

        async with Agent(model="fixture", tools=[save]).session() as session:
            stopped = await session.run("Save")
            assert stopped.stopped
            result = await session.run("Continue")
            assert not result.stopped and result.final_output == "Complete."

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert len(calls) == 2 and len(mock_model.requests) == 3


def test_immediate_interrupt_overrides_graceful_request(mock_model):
    mock_model.call("wait", {})
    cancelled = []

    async def exercise():
        started = asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.append(True)
            return "unreachable"

        async with Agent(model="fixture", tools=[wait]).session() as session:
            task = asyncio.create_task(session.run("Wait"))
            await started.wait()
            await session.stop_after_step()
            await session.interrupt()
            with pytest.raises(RunError) as error:
                await task
            assert error.value.code == "turn_aborted"
            assert cancelled == [True]

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("accepted", [False, True], ids=["rejected", "accepted"])
def test_stop_at_final_answer_keeps_output_guardrail(mock_model, accepted):
    mock_model.reply("private rejected answer")
    checked = []
    observed = []

    class Watch(RunHooks):
        async def on_final_output(self, _context, _agent, output):
            observed.append(output)

    async def exercise():
        async def reject(text):
            await session.stop_after_step()
            checked.append(text)
            return accepted

        async with Agent(model="fixture").session(
            output_guardrail=reject, hooks=Watch()
        ) as session:
            if accepted:
                result = await session.run("Answer")
                assert result.final_output == "private rejected answer" and not result.stopped
                assert observed == ["private rejected answer"]
            else:
                with pytest.raises(RunError) as error:
                    await session.run("Answer")
                assert error.value.code == "output_rejected"
                state = session.snapshot()
                assert state is not None and "private rejected answer" not in state.to_json()
                assert not observed

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert checked == ["private rejected answer"]


def test_stop_does_not_disable_next_turn_budget(mock_model):
    mock_model.call("save", {})

    async def exercise():
        @function_tool
        async def save() -> str:
            await session.stop_after_step()
            return "saved"

        async with Agent(model="fixture", tools=[save]).session() as session:
            assert (await session.run("Save", max_turns=1)).stopped
            with pytest.raises(MaxTurnsExceeded):
                await session.run("No budget", max_turns=0)

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
    assert len(mock_model.requests) == 1
