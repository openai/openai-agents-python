"""Public cancellation evidence with stock core and synthetic Responses messages.

Events suspend application decisions and tools; no native lifecycle is replaced.
"""

import asyncio

import pytest

from openai_agents.codex import (
    Agent,
    ContextCompactionItem,
    InMemorySessionStorage,
    MessageItem,
    RunError,
    ToolCallOutputItem,
    function_tool,
)


@pytest.mark.parametrize("cancellation", ["cancel", "timeout"])
@pytest.mark.parametrize("late_approval", [False, True])
def test_agent_cancelled_decision_preserves_committed_user_evidence(
    mock_model, cancellation, late_approval
):
    mock_model.call("charge", {}, call_id="charge-1")
    mock_model.reply("Charged once.")

    async def run():
        entered, cleaned = asyncio.Event(), asyncio.Event()
        cleaning, release_cleanup = asyncio.Event(), asyncio.Event()
        effects, snapshots = [], []

        @function_tool
        def charge() -> str:
            effects.append("charged")
            return "confirmed-receipt"

        async def decide(state):
            snapshots.append(state)
            if len(snapshots) > 1:
                return False
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if late_approval:
                    return True
                raise
            finally:
                cleaning.set()
                await release_cleanup.wait()
                cleaned.set()

        storage = InMemorySessionStorage()
        app = Agent(model="gpt-5.4", tools=[charge], should_trigger_compaction=decide)
        task = asyncio.create_task(app.run("Charge once.", storage=storage, environment=None))
        deadline = None
        try:
            await entered.wait()
            if cancellation == "cancel":
                task.cancel("caller-request")
            else:
                # The decision is already suspended, so a zero deadline is deterministic.
                deadline = asyncio.create_task(asyncio.wait_for(task, timeout=0))
            await cleaning.wait()
            assert not task.done()
            assert deadline is None or not deadline.done()
            assert len(mock_model.requests) == 2 and len(snapshots) == 1
            release_cleanup.set()
            if cancellation == "cancel":
                with pytest.raises(asyncio.CancelledError) as raised:
                    await task
                cancelled = raised.value
                assert cancelled.args == ("caller-request",)
            else:
                with pytest.raises(asyncio.TimeoutError) as raised:
                    await deadline
                cancelled = raised.value.__cause__
            assert isinstance(cancelled, asyncio.CancelledError) and task.cancelled()
            assert cleaned.is_set()
            evidence = cancelled.__cause__
            assert isinstance(evidence, RunError)
            assert evidence.code == "turn_aborted"
            assert evidence.state == snapshots[0]
            assert evidence.turn_id and evidence.turn_id in evidence.state.to_json()
            assert [r.response_id for r in evidence.usage.responses] == ["resp_1", "resp_2"]
            assert evidence.usage.turn.total_tokens == 4
            receipts = [item for item in evidence.new_items if isinstance(item, ToolCallOutputItem)]
            assert len(receipts) == 1
            assert receipts[0].call_id == "charge-1" and receipts[0].output == "confirmed-receipt"
            assert [
                item.text
                for item in evidence.new_items
                if isinstance(item, MessageItem) and item.role == "assistant"
            ] == ["Charged once."]
            assert not any(isinstance(item, ContextCompactionItem) for item in evidence.new_items)
            assert effects == ["charged"] and len(mock_model.requests) == 2
            async with storage.lock(evidence.state.session_id) as record:
                assert record.state == evidence.state
            mock_model.reply("Continued.")
            result = await app.run(
                "Continue.", storage=storage, session_id=evidence.state.session_id, environment=None
            )
            assert result.final_output == "Continued."
            assert result.turn_id != evidence.turn_id
            assert effects == ["charged"] and len(snapshots) == 2
            assert len(mock_model.requests) == 3
            assert all("compaction_trigger" not in str(r["input"]) for r in mock_model.requests)
        finally:
            release_cleanup.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if deadline is not None:
                await asyncio.gather(deadline, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("approve", [False, True])
def test_agent_successful_post_turn_result_stays_unchanged(mock_model, approve):
    mock_model.call("charge", {}, call_id="charge-1")
    mock_model.reply("Charged once.")
    if approve:
        mock_model.respond({"type": "compaction", "encrypted_content": "settled-summary"})

    async def run():
        effects, snapshots = [], []

        @function_tool
        def charge() -> str:
            effects.append("charged")
            return "confirmed-receipt"

        def decide(state):
            snapshots.append(state)
            return approve

        storage = InMemorySessionStorage()
        result = await Agent(model="gpt-5.4", tools=[charge], should_trigger_compaction=decide).run(
            "Charge once.", storage=storage, environment=None
        )
        assert result.final_output == "Charged once."
        assert result.turn_id and result.turn_id in snapshots[0].to_json()
        assert effects == ["charged"] and len(snapshots) == 1
        assert [item.output for item in result.items if isinstance(item, ToolCallOutputItem)] == [
            "confirmed-receipt"
        ]
        assert any(isinstance(item, ContextCompactionItem) for item in result.items) is approve
        assert len(result.usage.responses) == 2 + int(approve)
        assert result.usage.turn.total_tokens == 2 * (2 + int(approve))
        async with storage.lock(result.state.session_id) as record:
            assert record.state == result.state
        assert len(mock_model.requests) == 2 + int(approve)

    asyncio.run(asyncio.wait_for(run(), 20))


def test_agent_cancellation_before_primary_commit_keeps_existing_semantics(mock_model):
    mock_model.call("wait", {})

    async def run():
        entered, cleaned = asyncio.Event(), asyncio.Event()
        effects, snapshots = [], []

        @function_tool
        async def wait() -> str:
            effects.append("entered")
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()
            return "unreachable-receipt"

        def decide(state):
            snapshots.append(state)
            return False

        storage = InMemorySessionStorage()
        app = Agent(model="gpt-5.4", tools=[wait], should_trigger_compaction=decide)
        async with app.session(storage=storage, environment=None) as initial:
            key = initial.id
        task = asyncio.create_task(
            app.run("Wait.", storage=storage, session_id=key, environment=None)
        )
        try:
            await entered.wait()
            task.cancel("before-commit")
            with pytest.raises(asyncio.CancelledError) as raised:
                await task
            assert raised.value.args == ("before-commit",) and task.cancelled()
            assert raised.value.__cause__ is None
            assert cleaned.is_set() and snapshots == [] and effects == ["entered"]
            assert len(mock_model.requests) == 1
            async with storage.lock(key) as record:
                assert "unreachable-receipt" not in record.state.to_json()
            mock_model.reply("Continued.")
            result = await app.run("Continue.", storage=storage, session_id=key, environment=None)
            assert result.final_output == "Continued."
            assert len(snapshots) == 1 and effects == ["entered"]
            assert len(mock_model.requests) == 2
            assert all("compaction_trigger" not in str(r["input"]) for r in mock_model.requests)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 20))


def test_agent_cancellation_recovers_a_settled_post_turn_result(mock_model):
    mock_model.reply("Completed.")

    async def run():
        snapshots = []

        def decide(state):
            snapshots.append(state)
            # Cancel the consumer as this decision settles, before it reads the result.
            asyncio.get_running_loop().call_soon(task.cancel, "settled-result")
            return False

        task = asyncio.create_task(
            Agent(model="gpt-5.4", should_trigger_compaction=decide).run(
                "Finish.", environment=None
            )
        )
        with pytest.raises(asyncio.CancelledError) as raised:
            await task
        assert raised.value.args == ("settled-result",) and task.cancelled()
        evidence = raised.value.__cause__
        assert isinstance(evidence, RunError) and evidence.code == "turn_aborted"
        assert evidence.state == snapshots[0]
        assert evidence.turn_id == evidence.details["completed_turn_id"]
        assert [r.response_id for r in evidence.usage.responses] == ["resp_1"]
        assert evidence.usage.turn.total_tokens == 2
        assert [
            item.text
            for item in evidence.new_items
            if isinstance(item, MessageItem) and item.role == "assistant"
        ] == ["Completed."]
        assert len(mock_model.requests) == 1

    asyncio.run(asyncio.wait_for(run(), 20))
