"""Stock-core regressions for the parent to run with this bridge's exact build.

The loopback fixture returns synthetic Responses items. It does not replace core
history, its model, token accounting or the native compaction operation.
"""

import asyncio

import pytest

from openai_agents.codex import (
    Agent,
    ContextCompactionItem,
    InMemorySessionStorage,
    MessageItem,
    Reasoning,
    ResponseCompleted,
    RunError,
    RunLimits,
    ToolCallOutputItem,
    TurnStarted,
    function_tool,
)

from .test_policy_refusal import refuse


def large_tool_call(model, *, tokens=18_501):
    model.events(
        {"type": "response.created", "response": {"id": "large"}},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "function_call",
                "name": "lookup",
                "arguments": "{}",
                "call_id": "lookup-1",
            },
        },
        {
            "type": "response.completed",
            "response": {
                "id": "large",
                "usage": {"input_tokens": tokens - 1, "output_tokens": 1, "total_tokens": tokens},
            },
        },
    )


@pytest.mark.parametrize("mode", ["catalog", "fixed", "off"])
def test_threshold_crossed_mid_turn_and_off_preserves_history(mock_model, mode):
    automatic = mode != "off"
    effects = []

    @function_tool
    def lookup() -> str:
        effects.append("lookup")
        return "Stock is 12."

    # Cross the automatic threshold without exhausting the usable window.
    large_tool_call(mock_model)
    if automatic:
        mock_model.respond({"type": "compaction", "encrypted_content": "opaque-summary"})
    mock_model.reply("12 items.")
    mock_model.reply("Continued.")
    limits = RunLimits(
        auto_compact=automatic,
        auto_compact_token_limit=4000 if mode == "fixed" else None,
        context_window=20000,
        post_turn_compact_threshold_percent=0,
    )

    async def run():
        async with Agent(model="gpt-5.4", tools=[lookup], limits=limits).session(
            environment=None
        ) as session:
            first = await session.run("Look up the stock.")
            assert first.final_output == "12 items."
            assert any(isinstance(item, ContextCompactionItem) for item in first.items) is automatic
            # The stock catalog reserves 5% of the configured 20,000-token window.
            assert first.usage.model_context_window == 19000
            assert first.usage.responses and first.usage.responses[0].tokens.total_tokens == 18_501
            saved = session.snapshot()
            assert ("opaque-summary" in saved.to_json()) is automatic
            # Check the completed first turn before allowing the next user request.
            assert effects == ["lookup"]
            assert len(mock_model.requests) == (3 if automatic else 2)
            if automatic:
                compact = mock_model.requests[1]
                assert any(item["type"] == "compaction_trigger" for item in compact["input"])
                assert "opaque-summary" in str(mock_model.requests[2]["input"])
            else:
                assert "Look up the stock." in saved.to_json()
                assert "Stock is 12." in saved.to_json()
                assert all(
                    "compaction_trigger" not in str(request["input"])
                    for request in mock_model.requests
                )
            continued = await session.run("Continue.")
            assert continued.final_output == "Continued."
            assert continued.state.thread_id == saved.thread_id
            assert continued.turn_id != first.turn_id

    asyncio.run(asyncio.wait_for(run(), 20))
    assert effects == ["lookup"]
    assert len(mock_model.requests) == (4 if automatic else 3)
    following = str(mock_model.requests[-1]["input"])
    assert ("opaque-summary" in following) is automatic
    if not automatic:
        assert "Stock is 12." in following
        assert all(
            "compaction_trigger" not in str(request["input"]) for request in mock_model.requests
        )


@pytest.mark.parametrize("force", [False, True], ids=["default", "bypass-predicate"])
def test_manual_native_compaction_waits_for_history_then_continues(mock_model, force):
    mock_model.reply("Initial answer.")
    mock_model.respond({"type": "compaction", "encrypted_content": "manual-summary"})
    mock_model.reply("Continued.")

    async def run():
        async with Agent(model="gpt-5.4", limits=RunLimits()).session(environment=None) as session:
            await session.run("Remember this.")
            before = session.snapshot()
            assert await session.compact(predicate=lambda _: False) is None
            result = (
                await session.compact(expected=before, predicate=lambda _: False, force=True)
                if force
                else await session.compact()
            )
            assert result and result.state == session.snapshot() != before
            assert any(isinstance(item, ContextCompactionItem) for item in result.items)
            assert "manual-summary" in result.state.to_json()
            assert (await session.run("Continue.")).final_output == "Continued."

    asyncio.run(asyncio.wait_for(run(), 20))
    assert len(mock_model.requests) == 3
    assert "compaction_trigger" in str(mock_model.requests[1]["input"])
    assert "manual-summary" in str(mock_model.requests[2]["input"])


def test_native_context_reminder_and_post_turn_settings(mock_model):
    mock_model.reply("Answer.")
    agent = Agent(
        model="gpt-5.4",
        limits=RunLimits(
            auto_compact=True,
            auto_compact_token_limit=100000,
            context_reminder_tokens=100000,
            post_turn_compact_threshold_percent=0,
            compact_prompt="Retain facts and open questions.",
        ),
    )
    result = asyncio.run(agent.run("Answer.", environment=None))
    assert result.final_output == "Answer." and len(mock_model.requests) == 1
    assert "<context_window>" in str(mock_model.requests[0]["input"])


def test_native_refusal_leaves_committed_history_unchanged(mock_model):
    mock_model.reply("Initial answer.")
    refuse(mock_model)

    async def run():
        storage = InMemorySessionStorage()
        async with Agent(model="gpt-5.4", limits=RunLimits()).session(
            environment=None, storage=storage
        ) as session:
            await session.run("Remember this.")
            before = session.snapshot()
            with pytest.raises(RunError):
                await session.compact()
            assert session.snapshot() == before
            async with storage.lock(session.id) as record:
                assert record.state == before

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("approve", [False, True])
def test_native_after_turn_decision_owns_compaction_even_above_catalog_threshold(
    mock_model, approve
):
    effects = []
    decisions = []

    @function_tool
    def lookup() -> str:
        effects.append("lookup")
        return "Stock is 12."

    large_tool_call(mock_model)
    mock_model.reply("12 items.")
    if approve:
        mock_model.respond({"type": "compaction", "encrypted_content": "after-turn-summary"})
    mock_model.reply("Continued.")

    def decide(state):
        decisions.append(state)
        return approve and len(decisions) == 1

    async def run():
        app = Agent(
            model="gpt-5.4",
            tools=[lookup],
            limits=RunLimits(context_window=20000),
            should_trigger_compaction=decide,
        )
        async with app.session(environment=None) as session:
            result = await session.run("Look up the stock.")
            assert result.final_output == "12 items."
            assert len(decisions) == 1 and effects == ["lookup"]
            assert any(isinstance(item, ContextCompactionItem) for item in result.items) is approve
            assert len(mock_model.requests) == (3 if approve else 2)
            assert "compaction_trigger" not in str(mock_model.requests[1]["input"])
            if approve:
                assert "compaction_trigger" in str(mock_model.requests[2]["input"])
                assert "after-turn-summary" in session.snapshot().to_json()
            else:
                assert "Stock is 12." in session.snapshot().to_json()
            assert (await session.run("Continue.")).final_output == "Continued."
            assert len(decisions) == 2

    asyncio.run(asyncio.wait_for(run(), 20))
    assert len(mock_model.requests) == (4 if approve else 3)


@pytest.mark.parametrize("post_turn", [False, True], ids=["manual", "app-owned"])
def test_compaction_keeps_the_bound_model_reasoning_and_instruction_role(mock_model, post_turn):
    mock_model.reply("Initial answer.")
    mock_model.respond({"type": "compaction", "encrypted_content": "role-summary"})
    mock_model.reply("Continued.")
    decisions = []

    def decide(state):
        decisions.append(state)
        return len(decisions) == 1

    async def run():
        app = Agent(
            model="gpt-5.4",
            instructions="Keep inventory records accurate.",
            reasoning=Reasoning(effort="high"),
            limits=RunLimits(),
            should_trigger_compaction=decide if post_turn else None,
        )
        async with app.session(environment=None) as session:
            first = await session.run("Remember stock is twelve.")
            assert first.final_output == "Initial answer."
            if not post_turn:
                await session.compact()
            following = await session.run("Continue.")
            assert following.final_output == "Continued."
            assert following.state.thread_id == first.state.thread_id

    asyncio.run(asyncio.wait_for(run(), 20))
    assert len(mock_model.requests) == 3
    for request in mock_model.requests:
        assert request["model"] == "gpt-5.4"
        assert request["reasoning"]["effort"] == "high"
        assert any(
            item.get("role") == "developer" and "Keep inventory records accurate." in str(item)
            for item in request["input"]
        )
    assert "compaction_trigger" in str(mock_model.requests[1]["input"])
    assert "role-summary" in str(mock_model.requests[2]["input"])


@pytest.mark.parametrize("route", ["run", "stream"])
def test_post_turn_refusal_keeps_committed_tool_receipts_and_usage(mock_model, route):
    effects = []
    snapshots = []

    @function_tool
    def lookup() -> str:
        effects.append("once")
        return "tool-receipt"

    mock_model.call("lookup", {}, call_id="lookup-1")
    mock_model.reply("Stock is twelve.")
    refuse(mock_model)

    def decide(state):
        snapshots.append(state)
        return True

    async def run():
        storage = InMemorySessionStorage()
        app = Agent(model="gpt-5.4", tools=[lookup], should_trigger_compaction=decide)
        async with app.session(environment=None, storage=storage) as session:
            observed = []
            with pytest.raises(RunError) as raised:
                if route == "run":
                    await session.run("Look up the stock.")
                else:
                    async for event in session.stream("Look up the stock."):
                        observed.append(event)
            error = raised.value
            assert error.code == "cyber_policy"
            assert error.details["response_id"] == "resp_refused"
            receipts = [item for item in error.new_items if isinstance(item, ToolCallOutputItem)]
            assert len(receipts) == 1
            assert receipts[0].call_id == "lookup-1" and receipts[0].output == "tool-receipt"
            assert [r.response_id for r in error.usage.responses] == ["resp_1", "resp_2"]
            assert error.usage.turn.total_tokens == 4
            assert error.turn_id and error.details["completed_turn_id"]
            assert error.turn_id != error.details["completed_turn_id"]
            if observed:
                starts = [event.turn_id for event in observed if isinstance(event, TurnStarted)]
                assert starts == [error.details["completed_turn_id"], error.turn_id]
                responses = [
                    event.response.response_id
                    for event in observed
                    if isinstance(event, ResponseCompleted)
                ]
                assert responses == [r.response_id for r in error.usage.responses]
            assert error.state == snapshots[0] == session.snapshot()
            async with storage.lock(session.id) as record:
                assert record.state == snapshots[0]

    asyncio.run(asyncio.wait_for(run(), 20))
    assert effects == ["once"] and len(mock_model.requests) == 3


@pytest.mark.parametrize("failure", ["transform", "exit"])
def test_agent_run_storage_failure_preserves_completed_operations(mock_model, failure):
    from contextlib import asynccontextmanager

    from openai_agents.codex.extensions.store_filter import FilteredConversationStore

    effects = []
    checkpoints = []
    original = OSError("Checkpoint save failed")

    @function_tool
    def lookup() -> str:
        effects.append("once")
        return "tool-receipt"

    mock_model.call("lookup", {}, call_id="lookup-1")
    mock_model.reply("Stock is twelve.")
    mock_model.respond({"type": "compaction", "encrypted_content": "uncommitted-summary"})

    class Store(InMemorySessionStorage):
        armed = False

        @asynccontextmanager
        async def lock(self, key):
            async with super().lock(key) as record:
                yield record
                if self.armed and failure == "exit":
                    raise original

    async def run():
        store = Store()

        def decide(state):
            checkpoints.append(state)
            store.armed = True
            return True

        async def transform(state):
            if store.armed and failure == "transform":
                raise original
            return state

        storage = FilteredConversationStore(store, transform=transform)
        app = Agent(model="gpt-5.4", tools=[lookup], should_trigger_compaction=decide)
        with pytest.raises(OSError) as raised:
            await app.run("Look up the stock.", storage=storage, environment=None)
        assert raised.value is original
        error = original.__cause__
        assert isinstance(error, RunError) and error.code == "compaction_failed"
        assert error.state == checkpoints[0]
        assert error.state.session_id
        assert "uncommitted-summary" not in error.state.to_json()
        assert "Stock is twelve." in error.state.to_json()
        assert error.turn_id and error.details["completed_turn_id"] != error.turn_id
        receipts = [item for item in error.new_items if isinstance(item, ToolCallOutputItem)]
        assert len(receipts) == 1
        assert receipts[0].call_id == "lookup-1" and receipts[0].output == "tool-receipt"
        assert [
            item.text
            for item in error.new_items
            if isinstance(item, MessageItem) and item.role == "assistant"
        ] == ["Stock is twelve."]
        assert sum(isinstance(item, ContextCompactionItem) for item in error.new_items) == 1
        assert [r.response_id for r in error.usage.responses] == ["resp_1", "resp_2", "resp_3"]
        assert error.usage.turn.total_tokens == 6
        store.armed = False
        async with storage.lock(error.state.session_id) as record:
            assert record.state == checkpoints[0]

    asyncio.run(asyncio.wait_for(run(), 20))
    assert effects == ["once"] and len(mock_model.requests) == 3


@pytest.mark.parametrize("mode", ["omitted", "off", "opt_in", "manual"])
def test_catalog_compaction_requires_consent(mock_model, mode):
    # This stock catalog model has a 500,000-token context and a 450,000-token trigger.
    # The observed usage crosses the trigger while remaining below the usable window.
    mock_model.events(
        {"type": "response.created", "response": {"id": "resp-large"}},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "id": "answer-large",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Original answer."}],
            },
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp-large",
                "usage": {"input_tokens": 460000, "output_tokens": 1, "total_tokens": 460001},
            },
        },
    )
    compact = mode in ("opt_in", "manual")
    if compact:
        mock_model.respond({"type": "compaction", "encrypted_content": "catalog-summary"})
    mock_model.reply("Continued.")
    options = {} if mode == "omitted" else {"limits": RunLimits(auto_compact=mode == "opt_in")}

    async def run():
        app = Agent(model="gpt-6.2-sol", **options)
        async with app.session(environment=None) as session:
            first = await session.run("Remember this.")
            assert first.usage.model_context_window == 475000
            assert first.usage.responses[0].tokens.total_tokens == 460001
            items = list(first.items)
            if mode == "manual":
                manual = await session.compact()
                assert manual is not None
                items.extend(manual.items)
            second = await session.run("Continue.")
            assert second.final_output == "Continued."
            items.extend(second.items)
            assert any(isinstance(item, ContextCompactionItem) for item in items) is compact
            assert ("catalog-summary" in second.state.to_json()) is compact
            if not compact:
                assert "Original answer." in second.state.to_json()
        assert len(mock_model.requests) == (3 if compact else 2)
        assert sum(
            "compaction_trigger" in str(request["input"]) for request in mock_model.requests
        ) == int(compact)

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("limits", [None, RunLimits()])
def test_inactive_compaction_propagates_provider_context_limit_without_retry(mock_model, limits):
    mock_model.reply("Original answer.")
    mock_model.events(
        {
            "type": "response.failed",
            "response": {
                "id": "resp-context-limit",
                "error": {"code": "context_length_exceeded", "message": "Context limit reached"},
            },
        }
    )

    async def run():
        async with Agent(model="gpt-6.2-sol", limits=limits).session(environment=None) as session:
            await session.run("Original")
            before = session.snapshot()
            with pytest.raises(RunError) as raised:
                await session.run("The provider rejects this request's context size.")
            assert raised.value.code == "context_window_exceeded"
            assert session.snapshot() == before
            assert len(mock_model.requests) == 2
            assert all(
                "compaction_trigger" not in str(request["input"]) for request in mock_model.requests
            )

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("route,total", [("run", 19_000), ("stream", 30_001)])
def test_full_window_pauses_before_followup_and_keeps_tool_receipts(mock_model, route, total):
    effects = []

    @function_tool
    def lookup() -> str:
        effects.append("lookup")
        return "Budgeted tool result."

    large_tool_call(mock_model, tokens=total)

    async def run():
        storage = InMemorySessionStorage()
        app = Agent(model="gpt-5.4", tools=[lookup], limits=RunLimits(context_window=20_000))
        async with app.session(environment=None, storage=storage) as session:
            with pytest.raises(RunError) as stopped:
                if route == "stream":
                    await session.stream("Look up stock.").get_final_result()
                else:
                    await session.run("Look up stock.")
            error = stopped.value
            assert error.code == "context_window_exceeded"
            assert error.turn_id and error.usage.model_context_window == 19_000
            assert [r.response_id for r in error.usage.responses] == ["large"]
            assert error.usage.turn.total_tokens == total
            assert [
                item.output for item in error.new_items if isinstance(item, ToolCallOutputItem)
            ] == ["Budgeted tool result."]
            assert error.state == session.snapshot()
            assert "Budgeted tool result." in error.state.to_json()
            assert len(mock_model.requests) == 1
            async with storage.lock(session.id) as record:
                assert record.state == error.state
            before = session.snapshot()
            with pytest.raises(RunError) as early:
                await session.run("Do not save me.")
            assert early.value.code == "context_window_exceeded"
            assert early.value.turn_id is None and early.value.usage.responses == []
            assert early.value.state == before == session.snapshot()
            assert "Do not save me." not in before.to_json()
            assert len(mock_model.requests) == 1

    asyncio.run(asyncio.wait_for(run(), 20))
    assert effects == ["lookup"] and len(mock_model.requests) == 1


def test_restored_full_window_allows_explicit_compaction_and_continuation(mock_model):
    mock_model.events(
        {"type": "response.created", "response": {"id": "large"}},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "id": "answer",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Ready."}],
            },
        },
        {
            "type": "response.completed",
            "response": {
                "id": "large",
                "usage": {"input_tokens": 30_000, "output_tokens": 1, "total_tokens": 30_001},
            },
        },
    )
    mock_model.respond({"type": "compaction", "encrypted_content": "approved-summary"})
    mock_model.reply("Continued.")

    async def run():
        app = Agent(model="gpt-5.4", limits=RunLimits(context_window=20_000))
        first = await app.run("Save this.", environment=None)
        assert first.final_output == "Ready."
        async with app.session(environment=None, state=first.state) as session:
            before = session.snapshot()
            with pytest.raises(RunError) as stopped:
                await session.run("Don't admit this prompt.")
            assert stopped.value.code == "context_window_exceeded"
            assert stopped.value.state == before == session.snapshot()
            assert len(mock_model.requests) == 1
            compacted = await session.compact()
            assert "approved-summary" in compacted.state.to_json()
            assert "compaction_trigger" in str(mock_model.requests[1]["input"])
            assert (await session.run("Continue.")).final_output == "Continued."
            assert "Don't admit this prompt." not in str(mock_model.requests)
            assert len(mock_model.requests) == 3

    asyncio.run(asyncio.wait_for(run(), 20))
