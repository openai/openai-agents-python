"""Manual compaction against the stock engine and a loopback Responses provider."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from openai_agents.codex import (
    Agent,
    EngineError,
    InMemorySessionStorage,
    ModelInput,
    RunError,
    RunHooks,
    SQLiteSessionStorage,
    function_tool,
)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_compact_saves_sqlite_and_resumes_without_repeating_tools(mock_model, tmp_path, stream):
    executed = []

    @function_tool
    def reserve() -> str:
        executed.append("receipt")
        return "reservation receipt"

    mock_model.call("reserve", {}, call_id="reservation")
    mock_model.reply("Booked.")
    mock_model.respond({"type": "compaction", "encrypted_content": "booking-summary"})
    mock_model.reply("Continued.")
    mock_model.reply("Reopened.")
    storage = SQLiteSessionStorage(tmp_path / "sessions.db")
    agent = Agent(model="gpt-6-sol", tools=[reserve])

    async def chat():
        async with agent.session(environment=None, storage=storage) as session:
            booked = (
                await session.stream("Reserve once.", max_turns=2).get_final_result()
                if stream
                else await session.run("Reserve once.", max_turns=2)
            )
            prior = session.snapshot()
            if booked.usage.turn and booked.usage.turn.total_tokens > 2:
                await session.compact()
            compacted = session.snapshot()
            assert compacted is not None and prior is not None
            assert compacted != prior
            assert "booking-summary" in json.dumps(compacted)
            assert compacted["sdk_settings"] == prior["sdk_settings"]
            async with storage.lock(session.id) as record:
                assert record.state == compacted
            continued = (
                await session.stream("Continue.").get_final_result()
                if stream
                else await session.run("Continue.")
            )
            assert continued.output_text == "Continued."
            if continued.usage.turn and continued.usage.turn.total_tokens > 2:
                await session.compact()
            key = session.id
        # A separate storage instance reads the committed portable checkpoint.
        async with agent.session(
            environment=None,
            storage=SQLiteSessionStorage(tmp_path / "sessions.db"),
            session_id=key,
        ) as restored:
            assert (await restored.run("Continue after reopen.")).output_text == "Reopened."

    asyncio.run(chat())
    assert executed == ["receipt"]
    assert len(mock_model.requests) == 5
    compact, live, restored = mock_model.requests[2:]
    assert any(item["type"] == "compaction_trigger" for item in compact["input"])
    for request in (live, restored):
        assert any(item.get("encrypted_content") == "booking-summary" for item in request["input"])
        assert not any(item.get("type") == "function_call" for item in request["input"])


def test_failed_compaction_retains_committed_state_and_can_reopen(mock_model):
    mock_model.reply("Retained.")
    mock_model.events(
        {
            "type": "response.failed",
            "response": {
                "error": {"code": "context_length_exceeded", "message": "Cannot compact."}
            },
        }
    )
    mock_model.reply("Recovered.")
    storage = InMemorySessionStorage()
    agent = Agent(model="gpt-6-sol")

    async def chat():
        async with agent.session(environment=None, storage=storage) as session:
            await session.run("Remember.")
            prior = session.snapshot()
            with pytest.raises(RunError):
                await session.compact()
            assert session.snapshot() == prior
            async with storage.lock(session.id) as record:
                assert record.state == prior
            with pytest.raises(EngineError, match="closed"):
                await session.run("Unsafe continuation.")
            key = session.id
        async with agent.session(environment=None, storage=storage, session_id=key) as restored:
            assert (await restored.run("Recover.")).output_text == "Recovered."

    asyncio.run(chat())
    assert "Retained." in str(mock_model.requests[-1]["input"])


@pytest.mark.parametrize("stop", ["cancel", "interrupt", "close"])
def test_compaction_owns_session_until_interruption_cleanup(mock_model, stop):
    # Suspend the real compaction in the public input filter to control the race.
    # The scripted provider cannot hold an individual request for this interleaving.
    mock_model.reply("Retained.")
    storage = InMemorySessionStorage()

    async def chat():
        entered = asyncio.Event()
        cleaned = asyncio.Event()

        async def filter_input(data: ModelInput) -> ModelInput:
            if any(item.get("type") == "compaction_trigger" for item in data.input):
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    cleaned.set()
            return data

        agent = Agent(model="gpt-6-sol")
        async with agent.session(
            environment=None, storage=storage, model_input_filter=filter_input
        ) as session:
            await session.run("Remember.")
            prior = session.snapshot()
            compact = asyncio.create_task(session.compact())
            await asyncio.wait_for(entered.wait(), 10)
            try:
                with pytest.raises(EngineError, match="active turn"):
                    await session.compact()
                with pytest.raises(EngineError, match="active turn"):
                    await session.run("Overlap.")
                if stop == "cancel":
                    compact.cancel()
                elif stop == "close":
                    await session.close()
                else:
                    await session.interrupt()
                with pytest.raises((RunError, asyncio.CancelledError)):
                    await compact
                assert cleaned.is_set()
                assert session.snapshot() == prior
                async with storage.lock(session.id) as record:
                    assert record.state == prior
            finally:
                if not compact.done():
                    compact.cancel()
                    await asyncio.gather(compact, return_exceptions=True)

    asyncio.run(asyncio.wait_for(chat(), 20))
    assert len(mock_model.requests) == 1


def test_compaction_preserves_filter_and_does_not_publish_guarded_output(mock_model):
    mock_model.reply("Accepted.")
    mock_model.respond({"type": "compaction", "encrypted_content": "safe-summary"})
    mock_model.reply("Next accepted.")
    filtered = []
    checked = []
    observed = []
    requests = []
    responses = []

    async def filter_input(data):
        filtered.append(json.dumps(data.input))
        return data

    async def check_output(text):
        checked.append(text)
        return True

    class Watch(RunHooks):
        async def on_model_request(self, _context, _agent, request):
            requests.append(request)

        async def on_model_response(self, _context, _agent, response):
            responses.append(response)

        async def on_final_output(self, _context, _agent, output):
            observed.append(output)

    async def chat():
        async with Agent(model="gpt-6-sol").session(
            environment=None,
            storage=InMemorySessionStorage(),
            hooks=Watch(),
            model_input_filter=filter_input,
            output_guardrail=check_output,
        ) as session:
            await session.run("First.")
            prior = session.snapshot()
            await session.compact()
            compacted = session.snapshot()
            assert compacted is not None and prior is not None
            assert compacted["sdk_settings"] == prior["sdk_settings"]
            await session.run("Next.")

    asyncio.run(chat())
    assert len(filtered) == 3
    assert "compaction_trigger" in filtered[1]
    assert checked == observed == ["Accepted.", "Next accepted."]
    assert len(requests) == len(responses) == 2


def test_compaction_rejects_unopened_closed_and_stale_sessions(mock_model):
    mock_model.reply("Another worker advanced.")
    storage = InMemorySessionStorage()
    agent = Agent(model="gpt-6-sol")

    async def chat():
        unopened = agent.session(environment=None)
        with pytest.raises(EngineError, match="closed"):
            await unopened.compact()
        async with agent.session(environment=None, storage=storage) as session:
            prior = session.snapshot()
            await agent.run("Advance.", environment=None, storage=storage, session_id=session.id)
            async with storage.lock(session.id) as record:
                advanced = record.state
            with pytest.raises(RunError) as error:
                await session.compact()
            assert error.value.code == "session_changed"
            assert session.snapshot() == prior
            async with storage.lock(session.id) as record:
                assert record.state == advanced
        with pytest.raises(EngineError, match="closed"):
            await session.compact()

    asyncio.run(chat())
    assert len(mock_model.requests) == 1


def test_compaction_commit_failure_retains_previous_snapshot(mock_model):
    # Fail the storage boundary after a real native compaction has finished.
    class FailingStorage(InMemorySessionStorage):
        fail = False

        @asynccontextmanager
        async def lock(self, conversation_id):
            async with super().lock(conversation_id) as record:
                yield record
                if self.fail:
                    raise OSError("Synthetic commit failure")

    mock_model.reply("Retained.")
    mock_model.respond({"type": "compaction", "encrypted_content": "uncommitted-summary"})
    storage = FailingStorage()

    async def chat():
        async with Agent(model="gpt-6-sol").session(environment=None, storage=storage) as session:
            await session.run("Remember.")
            prior = session.snapshot()
            storage.fail = True
            with pytest.raises(OSError, match="Synthetic commit failure"):
                await session.compact()
            storage.fail = False
            assert session.snapshot() == prior
            async with storage.lock(session.id) as record:
                assert record.state == prior
            with pytest.raises(EngineError, match="closed"):
                await session.compact()

    asyncio.run(chat())


def test_compact_before_first_prompt_commits_prepared_history(mock_model):
    mock_model.respond({"type": "compaction", "encrypted_content": "empty-summary"})
    mock_model.reply("First answer.")

    async def chat():
        async with Agent(model="gpt-6-sol").session(environment=None) as session:
            assert session.snapshot() is None
            await session.compact()
            assert "empty-summary" in json.dumps(session.snapshot())
            assert (await session.run("First prompt.")).output_text == "First answer."

    asyncio.run(chat())


def test_cancellation_waits_for_an_already_started_storage_commit(mock_model):
    # Hold the storage commit after native completion to exercise the save boundary.
    class DelayedStorage(InMemorySessionStorage):
        delay = False

        @asynccontextmanager
        async def lock(self, conversation_id):
            async with super().lock(conversation_id) as record:
                yield record
                if self.delay:
                    saving.set()
                    await release.wait()

    mock_model.reply("Retained.")
    mock_model.respond({"type": "compaction", "encrypted_content": "committed-summary"})
    mock_model.reply("Continued.")
    storage = DelayedStorage()
    saving, release = asyncio.Event(), asyncio.Event()

    async def chat():
        async with Agent(model="gpt-6-sol").session(environment=None, storage=storage) as session:
            await session.run("Remember.")
            prior = session.snapshot()
            storage.delay = True
            compact = asyncio.create_task(session.compact())
            try:
                await asyncio.wait_for(saving.wait(), 10)
                compact.cancel()
                with pytest.raises(EngineError, match="active turn"):
                    await session.run("Overlap.")
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await compact
            assert session.snapshot() != prior
            storage.delay = False
            async with storage.lock(session.id) as record:
                assert record.state == session.snapshot()
                assert "committed-summary" in json.dumps(record.state)
            assert (await session.run("Continue.")).output_text == "Continued."

    asyncio.run(asyncio.wait_for(chat(), 20))
