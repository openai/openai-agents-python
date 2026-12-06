"""Legacy storage admission and cancellation through the public Agent API."""

import asyncio
from dataclasses import replace

import pytest

from openai_agents.codex import Agent, InMemorySessionStorage, RunError, function_tool


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["error", "cancel"])
def test_legacy_store_rejects_post_turn_policy_before_work(mock_model, stream, failure):
    mock_model.call("charge", {})
    mock_model.reply("Charged once.")

    async def run():
        effects = []
        decisions = []

        @function_tool
        def charge() -> str:
            effects.append("charged")
            return "confirmed-receipt"

        async def decide(_state):
            decisions.append("called")
            if failure == "cancel":
                raise asyncio.CancelledError
            raise RuntimeError("Decision failed")

        store = InMemorySessionStorage()
        plain = Agent(model="test", tools=[charge])
        first = await plain.run("Charge once.", store=store, conversation_id="legacy")
        assert effects == ["charged"]
        assert "confirmed-receipt" in first.state.to_json()
        before_requests = len(mock_model.requests)
        app = replace(plain, should_trigger_compaction=decide)
        with pytest.raises(RunError, match="storage/session_id") as rejected:
            if stream:
                async for _ in app.stream("Do more work.", store=store, conversation_id="legacy"):
                    pytest.fail("Rejected storage route emitted an event")
            else:
                await app.run("Do more work.", store=store, conversation_id="legacy")
        assert rejected.value.code == "unsupported_compaction"
        assert rejected.value.state is None and rejected.value.new_items == []
        assert rejected.value.usage.responses == []
        assert decisions == [] and effects == ["charged"]
        assert len(mock_model.requests) == before_requests
        async with store.lock("legacy") as record:
            assert record.state == first.state
            assert "confirmed-receipt" in record.state.to_json()

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("stream", [False, True])
def test_legacy_cancellation_keeps_prior_committed_receipts_and_waits_for_cleanup(
    mock_model, stream
):
    mock_model.call("charge", {})
    mock_model.reply("Charged once.")
    mock_model.call("wait", {})

    async def run():
        entered, cleaned = asyncio.Event(), asyncio.Event()
        effects = []

        @function_tool
        def charge() -> str:
            effects.append("charged")
            return "confirmed-receipt"

        @function_tool
        async def wait() -> str:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.set()
            return "unreachable"

        store = InMemorySessionStorage()
        app = Agent(model="test", tools=[charge, wait])
        first = await app.run("Charge once.", store=store, conversation_id="legacy")

        async def consume():
            if stream:
                async for _ in app.stream("Wait.", store=store, conversation_id="legacy"):
                    pass
            else:
                await app.run("Wait.", store=store, conversation_id="legacy")

        task = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(entered.wait(), 10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert cleaned.is_set() and effects == ["charged"]
            async with store.lock("legacy") as record:
                assert record.state == first.state
                assert "confirmed-receipt" in record.state.to_json()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 20))
