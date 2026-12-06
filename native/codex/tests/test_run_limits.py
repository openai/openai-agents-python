"""Exercise the real embedded dispatch boundary with synthetic loopback responses."""

import asyncio
import json
from unittest.mock import patch

import pytest

from openai_agents.codex import (
    Agent,
    InMemorySessionStorage,
    RunError,
    RunLimits,
    RunResult,
    RunRetrying,
    function_tool,
    testing as harness,
)
from openai_agents.codex.testing import MockModel


def test_zero_steps_rejects_before_dispatch(mock_model: MockModel) -> None:
    async def run() -> None:
        with pytest.raises(RunError) as failure:
            await Agent(model="fixture", limits=RunLimits(max_steps=0)).run(
                "Do not sample.", environment=None
            )
        assert failure.value.code == "step_limit_exceeded"
        assert failure.value.usage.steps == 0
        assert failure.value.state is not None

    asyncio.run(asyncio.wait_for(run(), 20))
    assert mock_model.requests == []


def test_step_limit_preserves_completed_tool_before_resume(mock_model: MockModel) -> None:
    effects: list[str] = []

    @function_tool
    def publish() -> str:
        effects.append("published")
        return "Published receipt."

    mock_model.call("publish", {}, call_id="publish_once")

    async def run() -> None:
        agent = Agent(model="fixture", tools=[publish], limits=RunLimits(max_steps=1))
        async with agent.session(environment=None) as session:
            with pytest.raises(RunError) as failure:
                await session.run("Publish once.")
            assert failure.value.code == "step_limit_exceeded"
            assert failure.value.usage.steps == 1
            saved = failure.value.state
            assert saved is not None and session.snapshot() == saved
            assert "Published receipt." in saved.to_json()
        assert effects == ["published"]
        assert len(mock_model.requests) == 1
        mock_model.reply("Confirmed from the receipt.")
        result = await agent.run("Report the existing receipt.", state=saved, environment=None)
        assert result.final_output == "Confirmed from the receipt."
        assert result.usage.steps == 1
        assert effects == ["published"]

    asyncio.run(asyncio.wait_for(run(), 30))
    assert "Published receipt." in str(mock_model.requests[1]["input"])


def test_agent_tool_spends_the_parent_budget(mock_model: MockModel) -> None:
    mock_model.call("research", {"input": "Find the answer."}, call_id="research_once")
    mock_model.reply("Evidence found.")
    child = Agent(model="fixture")
    agent = Agent(
        model="fixture",
        tools=[child.as_tool("research", "Find evidence.")],
        limits=RunLimits(max_steps=2),
    )

    async def run() -> None:
        with pytest.raises(RunError) as failure:
            await agent.run("Research and report.", environment=None)
        assert failure.value.code == "step_limit_exceeded"
        assert failure.value.usage.steps == 2
        assert failure.value.state is not None
        assert "Evidence found." in failure.value.state.to_json()

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == 2


def _receipt_reply(model, response_id, items, input_tokens, output_tokens, cached=0, reasoning=0):
    # Script distinct provider receipts through the existing loopback SSE harness.
    model.events(
        {"type": "response.created", "response": {"id": response_id}},
        *[
            {
                "type": "response.output_item.done",
                "output_index": index,
                "item": {"id": f"{response_id}-item-{index}", **item},
            }
            for index, item in enumerate(items)
        ],
        {
            "type": "response.completed",
            "response": {
                "id": response_id,
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                    "input_tokens_details": {"cached_tokens": cached},
                    "output_tokens_details": {"reasoning_tokens": reasoning},
                },
            },
        },
    )


def _receipt_message(text):
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


@pytest.mark.parametrize("mode", ["uncapped", "finite", "default"])
def test_native_child_receipts_are_accounted_exactly_once(mock_model, mode):
    from openai_agents.codex import ResponseCompleted, TokenUsage

    child = mock_model.subagent()
    _receipt_reply(
        mock_model,
        "parent-spawn",
        [
            {
                "type": "function_call",
                "namespace": "collaboration",
                "name": "spawn_agent",
                "call_id": "spawn_receipt_child",
                "arguments": json.dumps(
                    {
                        "message": "Return the child receipt.",
                        "task_name": "receipt_child",
                        "fork_turns": "none",
                    }
                ),
            }
        ],
        11,
        3,
        2,
        1,
    )
    _receipt_reply(
        mock_model,
        "parent-wait",
        [
            {
                "type": "function_call",
                "namespace": "collaboration",
                "name": "wait_agent",
                "call_id": "wait_receipt_child",
                "arguments": "{}",
            }
        ],
        17,
        5,
        3,
        2,
    )
    _receipt_reply(mock_model, "parent-final", [_receipt_message("Parent complete.")], 23, 7, 4, 3)
    _receipt_reply(
        child, "child-final", [_receipt_message("Distinct child receipt.")], 41, 13, 7, 5
    )
    limits = None if mode == "default" else RunLimits(max_steps=None if mode == "uncapped" else 4)

    async def run():
        events = [
            event
            async for event in Agent(
                model="fixture",
                subagents=True,
                limits=limits,
            ).stream("Delegate and wait for the receipt.", environment=None)
        ]
        result = events[-1]
        assert isinstance(result, RunResult) and result.final_output == "Parent complete."
        receipts = [event.response for event in events if isinstance(event, ResponseCompleted)]
        assert result.usage.responses == receipts
        assert len(receipts) == 4
        by_id = {receipt.response_id: receipt.tokens for receipt in receipts}
        assert len(by_id) == 4
        for response_id, counts in {
            "parent-spawn": (11, 3, 2, 1),
            "parent-wait": (17, 5, 3, 2),
            "parent-final": (23, 7, 4, 3),
            "child-final": (41, 13, 7, 5),
        }.items():
            inputs, outputs, cached, reasoning = counts
            assert by_id[response_id] == TokenUsage(
                input_tokens=inputs,
                cached_input_tokens=cached,
                cache_write_input_tokens=0,
                output_tokens=outputs,
                reasoning_output_tokens=reasoning,
                total_tokens=inputs + outputs,
            )
        assert result.usage.turn == TokenUsage(
            input_tokens=92,
            cached_input_tokens=16,
            cache_write_input_tokens=0,
            output_tokens=28,
            reasoning_output_tokens=11,
            total_tokens=120,
        )
        assert result.usage.thread.total_tokens == 66
        assert result.usage.steps == (None if mode == "uncapped" else 4)
        assert len(result.state["children"]) == 1
        assert result.state["children"][0]["thread_id"] != result.state.thread_id

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == 4 and len(child.requests) == 1
    assert child.requests[0]["client_metadata"]["x-openai-subagent"]
    assert not mock_model.requests[0].get("client_metadata", {}).get("x-openai-subagent")


@pytest.mark.parametrize("maximum", [None, 1, 2], ids=["uncapped", "one-step", "two-steps"])
def test_pre_turn_compaction_keeps_its_receipt_and_admission(mock_model, maximum):
    _receipt_reply(mock_model, "previous-turn", [_receipt_message("Large history.")], 1_000_000, 1)
    _receipt_reply(
        mock_model,
        "pre-turn-compaction",
        [{"type": "compaction", "encrypted_content": "synthetic-receipt-summary"}],
        7,
        3,
    )
    if maximum != 1:
        _receipt_reply(mock_model, "next-turn", [_receipt_message("Continued.")], 11, 5)

    async def run():
        async with Agent(model="fixture", limits=RunLimits(max_steps=maximum)).session(
            environment=None
        ) as session:
            first = await session.run("Create a large history.")
            assert [r.response_id for r in first.usage.responses] == ["previous-turn"]
            if maximum == 1:
                with pytest.raises(RunError) as stopped:
                    await session.run("Compact before the next turn.")
                assert stopped.value.code == "step_limit_exceeded"
                usage = stopped.value.usage
                expected = ["pre-turn-compaction"]
            else:
                result = await session.run("Compact before the next turn.")
                assert result.final_output == "Continued."
                usage = result.usage
                expected = ["pre-turn-compaction", "next-turn"]
            assert [receipt.response_id for receipt in usage.responses] == expected
            assert usage.turn.total_tokens == (10 if maximum == 1 else 26)
            assert usage.steps == (None if maximum is None else maximum)

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == (2 if maximum == 1 else 3)
    assert any(item["type"] == "compaction_trigger" for item in mock_model.requests[1]["input"])


def test_native_child_cannot_exceed_the_parent_budget(mock_model: MockModel) -> None:
    child = mock_model.subagent()
    mock_model.respond(
        {
            "type": "function_call",
            "namespace": "collaboration",
            "name": "spawn_agent",
            "call_id": "spawn_once",
            "arguments": json.dumps(
                {"message": "Find evidence.", "task_name": "research", "fork_turns": "none"}
            ),
        }
    )

    async def run() -> None:
        with pytest.raises(RunError) as failure:
            await Agent(
                model="fixture",
                subagents=True,
                limits=RunLimits(max_steps=1),
            ).run("Delegate the research.", environment=None)
        assert failure.value.code == "step_limit_exceeded"
        assert failure.value.state is not None
        assert len(failure.value.state["children"]) == 1

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == 1
    assert child.requests == []


@pytest.mark.parametrize("maximum", [1, 3])
def test_incomplete_stream_retries_stop_at_admission(mock_model: MockModel, maximum: int) -> None:
    # Exercise stock stream recovery, including attempts without a completed receipt.
    for index in range(maximum):
        mock_model.events({"type": "response.created", "response": {"id": f"incomplete-{index}"}})

    async def run() -> None:
        retries = []
        agent = Agent(model="fixture", limits=RunLimits(max_steps=maximum))
        with pytest.raises(RunError) as failure:
            async for event in agent.stream("Recover within the allowance.", environment=None):
                if isinstance(event, RunRetrying):
                    retries.append(event)
        assert failure.value.code == "step_limit_exceeded"
        assert failure.value.usage.steps == maximum
        assert failure.value.usage.responses == []
        assert failure.value.state is not None
        assert retries
        assert len(mock_model.requests) == maximum

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == maximum


@pytest.mark.parametrize("maximum", [None, 3], ids=["default-ten", "explicit-three"])
def test_recoverable_stream_retry_uses_a_step_and_preserves_completed_tool(
    mock_model: MockModel, maximum: int | None
) -> None:
    effects = []

    @function_tool
    def record() -> str:
        effects.append("recorded")
        return "Recorded receipt."

    mock_model.call("record", {}, call_id="record_once")
    mock_model.events(
        {
            "type": "response.failed",
            "response": {
                "id": "overloaded",
                "error": {"code": "server_overloaded", "message": "Synthetic overload"},
            },
        }
    )
    mock_model.reply("Recovered from the receipt.")

    async def run() -> None:
        retries = []
        result = None
        agent = Agent(
            model="fixture",
            tools=[record],
            **({} if maximum is None else {"limits": RunLimits(max_steps=maximum)}),
        )
        async for event in agent.stream("Record once.", environment=None):
            if isinstance(event, RunRetrying):
                retries.append(event)
                assert event.code == "response_stream_disconnected"
                assert event.retryable is None
            elif isinstance(event, RunResult):
                result = event
        assert retries
        assert result is not None and result.final_output == "Recovered from the receipt."
        assert result.usage.steps == 3
        assert len(result.usage.responses) == 2
        assert result.usage.turn is not None and result.usage.turn.total_tokens == 4
        assert "Recorded receipt." in result.state.to_json()

    asyncio.run(asyncio.wait_for(run(), 30))
    assert effects == ["recorded"]
    assert len(mock_model.requests) == 3
    assert "Recorded receipt." in str(mock_model.requests[2]["input"])


def test_exhaustion_blocks_an_eligible_retry_and_preserves_its_tool_receipt(
    mock_model: MockModel,
) -> None:
    effects = []

    @function_tool
    def record() -> str:
        effects.append("recorded")
        return "Recorded receipt."

    mock_model.call("record", {}, call_id="record_once")
    mock_model.events(
        {
            "type": "response.failed",
            "response": {
                "id": "overloaded",
                "error": {"code": "server_overloaded", "message": "Synthetic overload"},
            },
        }
    )
    # This reply is available to an otherwise eligible retry, but needs a new run's grant.
    mock_model.reply("Recovered after explicit resume.")

    async def run() -> None:
        agent = Agent(model="fixture", tools=[record], limits=RunLimits(max_steps=2))
        retries = []
        async with agent.session(environment=None) as session:
            with pytest.raises(RunError) as failure:
                async for event in session.stream("Record once."):
                    if isinstance(event, RunRetrying):
                        retries.append(event)
            error = failure.value
            assert error.code == "step_limit_exceeded" and error.retryable is False
            assert error.usage.steps == 2 and len(error.usage.responses) == 1
            assert error.usage.turn is not None and error.usage.turn.total_tokens == 2
            saved = error.state
            assert saved is not None and saved == session.snapshot()
            assert "Recorded receipt." in saved.to_json()
            assert retries and effects == ["recorded"]
            assert len(mock_model.requests) == 2
        result = await agent.run("Report the existing receipt.", state=saved, environment=None)
        assert result.final_output == "Recovered after explicit resume."
        assert result.usage.steps == 1
        assert result.state.thread_id == saved.thread_id

    asyncio.run(asyncio.wait_for(run(), 30))
    assert effects == ["recorded"]
    assert len(mock_model.requests) == 3
    assert "Recorded receipt." in str(mock_model.requests[2]["input"])


def test_http_retries_below_admission_remain_disabled(tmp_path):
    # A raw HTTP failure exercises the retry layer below the stock stream loop.
    base_handler = harness._handler

    def handler(model):
        # The fixture supplies its HTTP handler class dynamically.
        class Handler(base_handler(model)):  # type: ignore[misc]
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                model.requests.append(json.loads(self.rfile.read(length)))
                self.respond(
                    503,
                    "application/json",
                    b'{"error":{"code":"server_error","message":"Synthetic HTTP failure"}}',
                )

        return Handler

    async def run(model):
        with pytest.raises(RunError) as failure:
            await Agent(model="fixture", limits=RunLimits(max_steps=1)).run(
                "Stay inside one admission.", environment=None
            )
        assert failure.value.usage.steps == 1
        assert len(model.requests) == 1

    with patch.object(harness, "_handler", handler), harness.mock_responses(tmp_path) as model:
        asyncio.run(asyncio.wait_for(run(model), 30))
        assert len(model.requests) == 1


@pytest.mark.parametrize("maximum", [None, 3], ids=["default-ten", "explicit-three"])
def test_no_request_after_the_allowance(mock_model, maximum):
    completed = []

    @function_tool
    def record(index: int) -> str:
        completed.append(index)
        return f"Receipt {index}"

    bound = 10 if maximum is None else maximum
    for index in range(bound):
        mock_model.call("record", {"index": index})
    agent = Agent(
        model="fixture",
        tools=[record],
        **({} if maximum is None else {"limits": RunLimits(max_steps=maximum)}),
    )
    with pytest.raises(RunError) as failure:
        asyncio.run(asyncio.wait_for(agent.run("Record", environment=None), 20))
    assert failure.value.code == "step_limit_exceeded"
    assert failure.value.retryable is False
    assert failure.value.usage.steps == bound
    assert failure.value.usage.turn.total_tokens == 2 * bound
    assert failure.value.state is not None
    assert completed == list(range(bound))
    assert len(mock_model.requests) == bound


def test_five_tools_use_one_step_and_need_no_extra_model_request(mock_model):
    completed = []

    @function_tool
    def record(index: int) -> str:
        completed.append(index)
        return f"Receipt {index}"

    mock_model.respond(
        *[
            {
                "type": "function_call",
                "name": "record",
                "call_id": f"record_{index}",
                "arguments": json.dumps({"index": index}),
            }
            for index in range(5)
        ]
    )
    agent = Agent(model="fixture", tools=[record], limits=RunLimits(max_steps=1))
    with pytest.raises(RunError) as failure:
        asyncio.run(agent.run("Record all", environment=None))
    # Independent callbacks may arrive out of model order. Check every effect
    # exactly once, and check result order at the history and model boundaries.
    assert sorted(completed) == list(range(5))
    assert failure.value.usage.steps == 1
    assert failure.value.usage.turn.total_tokens == 2
    saved = failure.value.state
    assert saved is not None
    expected = [(f"record_{index}", f"Receipt {index}") for index in range(5)]
    outputs = [
        row["payload"]
        for row in saved["items"]
        if row["type"] == "response_item" and row["payload"].get("type") == "function_call_output"
    ]
    assert [(item["call_id"], item["output"]) for item in outputs] == expected
    assert len(mock_model.requests) == 1

    # A new user turn can inspect the saved results without repeating effects.
    mock_model.reply("Receipts confirmed")
    result = asyncio.run(agent.run("Report the saved receipts", state=saved, environment=None))
    assert result.final_output == "Receipts confirmed"
    replay = [
        item for item in mock_model.requests[1]["input"] if item["type"] == "function_call_output"
    ]
    assert [(item["call_id"], item["output"]) for item in replay] == expected
    assert sorted(completed) == list(range(5))
    assert len(mock_model.requests) == 2


def test_uncapped_run_can_dispatch_request_eleven(mock_model):
    @function_tool
    def record() -> str:
        return "Recorded"

    for _ in range(10):
        mock_model.call("record", {})
    mock_model.reply("Done")
    result = asyncio.run(
        Agent(model="fixture", tools=[record], limits=RunLimits(max_steps=None)).run(
            "Record", environment=None
        )
    )
    assert result.final_output == "Done"
    assert result.usage.steps is None
    assert len(mock_model.requests) == 11


def test_success_on_last_step_and_repeated_streams_have_separate_run_budgets(mock_model):
    for _ in range(2):
        mock_model.reply("Done")

    async def run():
        async with Agent(model="fixture", limits=RunLimits(max_steps=1)).session(
            environment=None
        ) as session:
            for _ in range(2):
                async with session.stream("Next user turn") as events:
                    result = await events.get_final_result()
                assert result.final_output == "Done"
                assert result.usage.steps == 1
                assert len(result.usage.responses) == 1

    asyncio.run(run())
    assert len(mock_model.requests) == 2


def test_streamed_limit_and_refusal_commit_completed_work(mock_model):
    effects = []

    @function_tool
    def record() -> str:
        effects.append("receipt")
        return "Durable receipt"

    mock_model.call("record", {})
    mock_model.events(
        {"type": "response.created", "response": {"id": "refused"}},
        {
            "type": "response.failed",
            "response": {
                "id": "refused",
                "error": {"code": "cyber_policy", "message": "Synthetic refusal"},
            },
        },
    )
    mock_model.call("record", {})

    async def run():
        storage = InMemorySessionStorage()
        async with Agent(model="fixture", tools=[record], limits=RunLimits(max_steps=2)).session(
            environment=None, storage=storage
        ) as session:
            for code, steps in [("cyber_policy", 2), ("step_limit_exceeded", 2)]:
                # The second turn needs two tool responses to exhaust its two steps.
                if code == "step_limit_exceeded":
                    mock_model.call("record", {})
                with pytest.raises(RunError) as failure:
                    async with session.stream("Record") as events:
                        await events.get_final_result()
                assert failure.value.code == code
                assert failure.value.usage.steps == steps
                assert "Durable receipt" in failure.value.state.to_json()
                assert failure.value.state == session.snapshot()
                assert failure.value.usage.turn.total_tokens == (2 if code == "cyber_policy" else 4)
                async with storage.lock(session.id) as saved:
                    assert saved.state == failure.value.state

    asyncio.run(run())
    assert effects == ["receipt"] * 3
    assert len(mock_model.requests) == 4


def test_parallel_agent_tools_cannot_overspend_one_remaining_slot(mock_model):
    # Controlled Python concurrency is required here; a serial scripted model
    # cannot express two specialists racing for the last shared native slot.
    specialist = Agent(model="fixture")
    outcomes = []

    @function_tool
    async def race() -> str:
        results = await asyncio.gather(
            specialist.run("First", environment=None),
            specialist.run("Second", environment=None),
            return_exceptions=True,
        )
        outcomes.extend(results)
        return "Both specialists settled"

    mock_model.call("race", {})
    mock_model.reply("One specialist completed")
    with pytest.raises(RunError) as failure:
        asyncio.run(
            asyncio.wait_for(
                Agent(model="fixture", tools=[race], limits=RunLimits(max_steps=2)).run(
                    "Race", environment=None
                ),
                30,
            )
        )
    assert failure.value.code == "step_limit_exceeded"
    assert failure.value.usage.steps == 2
    assert failure.value.usage.turn.total_tokens == 4
    assert sum(isinstance(value, RunError) for value in outcomes) == 1
    assert "Both specialists settled" in failure.value.state.to_json()
    assert len(mock_model.requests) == 2


def test_saved_limit_cannot_be_silently_dropped(mock_model):
    mock_model.reply("Saved")

    async def run():
        first = await Agent(model="fixture", limits=RunLimits(max_steps=3)).run(
            "Save", environment=None
        )
        assert first.state["version"] == 4
        with pytest.raises(RunError, match="matching limits"):
            await Agent(model="fixture", limits=RunLimits(max_steps=None)).run(
                "Weaken", state=first.state, environment=None
            )

    asyncio.run(run())
    assert len(mock_model.requests) == 1


def test_specialist_limit_preserves_parent_and_child_checkpoints(mock_model):
    effects = []

    @function_tool
    def save() -> str:
        effects.append("saved")
        return "Specialist receipt"

    child = Agent(model="fixture", tools=[save])
    agent = Agent(
        model="fixture",
        tools=[child.as_tool("research", "Research")],
        limits=RunLimits(max_steps=2),
    )
    mock_model.call("research", {"input": "Save"})
    mock_model.call("save", {})
    with pytest.raises(RunError) as failure:
        asyncio.run(asyncio.wait_for(agent.run("Research", environment=None), 30))
    error = failure.value
    assert error.code == "step_limit_exceeded"
    assert error.usage.steps == 2
    assert error.usage.turn.total_tokens == 4
    assert error.state is not None
    assert isinstance(error.__cause__, RunError)
    assert "Specialist receipt" in error.__cause__.state.to_json()
    assert error.state.thread_id != error.__cause__.state.thread_id
    assert effects == ["saved"]
    assert len(mock_model.requests) == 2


def test_two_native_children_race_for_the_last_shared_step(mock_model):
    # Suspend both real child callbacks before either can request its next
    # response. The fifth slot then has exactly two child contenders.
    child = mock_model.subagent()
    entered = []

    async def run():
        release = asyncio.Event()

        @function_tool
        async def rendezvous() -> str:
            entered.append(True)
            if len(entered) == 2:
                release.set()
            await release.wait()
            return "Ready"

        mock_model.respond(
            *[
                {
                    "type": "function_call",
                    "namespace": "collaboration",
                    "name": "spawn_agent",
                    "call_id": f"spawn_{name}",
                    "arguments": json.dumps(
                        {
                            "message": "Call rendezvous, then finish",
                            "task_name": name,
                            "fork_turns": "none",
                        }
                    ),
                }
                for name in ("first", "second")
            ]
        )
        mock_model.respond(
            {
                "type": "function_call",
                "namespace": "collaboration",
                "name": "wait_agent",
                "call_id": "wait",
                "arguments": "{}",
            }
        )
        child.call("rendezvous", {}, call_id="first_gate")
        child.call("rendezvous", {}, call_id="second_gate")
        child.reply("Finished")
        try:
            with pytest.raises(RunError) as failure:
                await Agent(
                    model="fixture",
                    subagents=True,
                    tools=[rendezvous],
                    limits=RunLimits(max_steps=5),
                ).run("Delegate twice", environment=None)
            assert failure.value.code == "step_limit_exceeded"
            assert failure.value.usage.steps == 5
            assert failure.value.usage.turn.total_tokens == 10
            assert len(failure.value.state["children"]) == 2
        finally:
            release.set()

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(entered) == 2
    assert len(mock_model.requests) == 5
    assert len(child.requests) == 3


def test_four_parent_and_three_steps_for_each_specialist_exhaust_default_ten(mock_model):
    effects = []
    children = []

    @function_tool
    def record(receipt: str) -> str:
        effects.append(receipt)
        return receipt

    def collect(result):
        children.append(result)
        assert result.final_output is not None
        return result.final_output

    specialists = [
        Agent(model=f"fixture-child-{name}", tools=[record]).as_tool(
            name, f"Record {name} receipts", custom_output_extractor=collect
        )
        for name in ("a", "b")
    ]
    for name in ("a", "b"):
        mock_model.call(name, {"input": "Record both receipts"}, call_id=f"delegate_{name}")
        mock_model.call("record", {"receipt": f"{name}-1"})
        mock_model.call("record", {"receipt": f"{name}-2"})
        mock_model.reply(f"{name}-1; {name}-2")
    mock_model.call("record", {"receipt": "parent-1"})
    mock_model.call("record", {"receipt": "parent-2"})
    parent = Agent(model="fixture-parent", tools=[*specialists, record])

    with pytest.raises(RunError) as stopped:
        asyncio.run(asyncio.wait_for(parent.run("Collect all receipts", environment=None), 30))
    error = stopped.value
    assert error.code == "step_limit_exceeded"
    assert error.usage.steps == 10
    assert error.usage.turn.total_tokens == 20
    assert len(error.usage.responses) == 10
    assert [request["model"] for request in mock_model.requests] == [
        "fixture-parent",
        *["fixture-child-a"] * 3,
        "fixture-parent",
        *["fixture-child-b"] * 3,
        "fixture-parent",
        "fixture-parent",
    ]
    assert effects == ["a-1", "a-2", "b-1", "b-2", "parent-1", "parent-2"]
    assert [child.usage.steps for child in children] == [4, 8]
    assert [len(child.usage.responses) for child in children] == [3, 3]
    assert error.state is not None
    assert all(receipt in error.state.to_json() for receipt in effects)
    for name, child in zip(("a", "b"), children, strict=True):
        assert all(f"{name}-{index}" in child.state.to_json() for index in (1, 2))
    assert len({error.state.thread_id, *(child.state.thread_id for child in children)}) == 3
    assert len(mock_model.requests) == 10


def test_uncapped_parent_is_inherited_across_a_changed_specialist_model_and_session(mock_model):
    effects = []
    children = []

    @function_tool
    def record(index: int) -> str:
        effects.append(index)
        return f"Receipt {index}"

    def collect(result):
        children.append(result)
        assert result.final_output is not None
        return result.final_output

    child = Agent(model="fixture-specialist", tools=[record])
    parent = Agent(
        model="fixture-parent",
        tools=[child.as_tool("research", "Record ten receipts", custom_output_extractor=collect)],
        limits=RunLimits(max_steps=None),
    )
    mock_model.call("research", {"input": "Record ten"})
    for index in range(10):
        mock_model.call("record", {"index": index})
    mock_model.reply("Ten receipts recorded")
    mock_model.reply("All receipts confirmed")
    result = asyncio.run(asyncio.wait_for(parent.run("Research", environment=None), 30))
    assert result.final_output == "All receipts confirmed"
    assert result.usage.steps is None
    assert len(result.usage.responses) == 13
    assert children[0].usage.steps is None
    assert len(children[0].usage.responses) == 11
    assert children[0].state.thread_id != result.state.thread_id
    assert effects == list(range(10))
    assert len(mock_model.requests) == 13


def test_preopened_changed_model_session_uses_the_parent_allowance(mock_model):
    mock_model.call("consult", {})
    mock_model.reply("Specialist receipt")

    async def run():
        limits = RunLimits(max_steps=2)
        child = Agent(model="fixture-specialist", limits=limits)
        async with child.session(environment=None) as session:

            @function_tool
            async def consult() -> str:
                result = await session.run("Consult")
                assert result.usage.steps == 2
                assert result.final_output is not None
                return result.final_output

            with pytest.raises(RunError) as failure:
                await Agent(model="fixture-parent", tools=[consult], limits=limits).run(
                    "Consult", environment=None
                )
            assert failure.value.code == "step_limit_exceeded"
            assert failure.value.usage.steps == 2
            assert "Specialist receipt" in failure.value.state.to_json()

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == 2


def test_child_cancellation_does_not_refund_or_reset_the_shared_budget(mock_model):
    mock_model.call("consult", {})
    mock_model.call("wait", {})
    mock_model.reply("Replacement receipt")

    async def run():
        started = asyncio.Event()
        cleaned = asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.set()
            try:
                await asyncio.Future[None]()
            finally:
                cleaned.set()
            return "Unreachable"

        @function_tool
        async def consult() -> str:
            child = Agent(model="fixture-cancelled", tools=[wait])
            task = asyncio.create_task(child.run("Wait", environment=None))
            try:
                await asyncio.wait_for(started.wait(), 10)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert cleaned.is_set()
            # A different model and new session must spend the third shared slot.
            result = await Agent(model="fixture-replacement").run("Replace", environment=None)
            assert result.usage.steps == 3
            assert result.final_output is not None
            return result.final_output

        with pytest.raises(RunError) as failure:
            await Agent(model="fixture-parent", tools=[consult], limits=RunLimits(max_steps=3)).run(
                "Consult", environment=None
            )
        assert failure.value.code == "step_limit_exceeded"
        assert failure.value.usage.steps == 3
        assert "Replacement receipt" in failure.value.state.to_json()

    asyncio.run(asyncio.wait_for(run(), 30))
    assert [request["model"] for request in mock_model.requests] == [
        "fixture-parent",
        "fixture-cancelled",
        "fixture-replacement",
    ]


def test_parent_cancellation_retains_saved_bound_when_reopened_with_another_model(mock_model):
    mock_model.call("wait", {})
    mock_model.call("record", {})
    effects = []

    async def run():
        started = asyncio.Event()
        cleaned = asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.set()
            try:
                await asyncio.Future[None]()
            finally:
                cleaned.set()
            return "Unreachable"

        @function_tool
        def record() -> str:
            effects.append("Recorded receipt")
            return effects[-1]

        storage = InMemorySessionStorage()
        limits = RunLimits(max_steps=1)
        async with Agent(model="fixture-parent", tools=[wait, record], limits=limits).session(
            storage=storage, environment=None
        ) as session:
            task = asyncio.create_task(session.run("Wait"))
            try:
                await asyncio.wait_for(started.wait(), 10)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert cleaned.is_set()
            snapshot = session.snapshot()
            assert snapshot is not None
            assert snapshot["sdk_settings"]["agent"]["limits"] == {"max_steps": 1}
            changed = Agent(model="fixture-changed", tools=[wait, record], limits=limits)
            async with changed.session(
                storage=storage, session_id=session.id, environment=None
            ) as reopened:
                # This is a new user turn, with the saved finite bound, not a continuation.
                with pytest.raises(RunError) as failure:
                    await reopened.run("Record")
                assert failure.value.code == "step_limit_exceeded"
                assert failure.value.usage.steps == 1
                assert "Recorded receipt" in failure.value.state.to_json()
                assert failure.value.state == reopened.snapshot()

    asyncio.run(asyncio.wait_for(run(), 30))
    assert effects == ["Recorded receipt"]
    assert len(mock_model.requests) == 2


@pytest.mark.parametrize("maximum", [1, 3])
def test_automatic_compaction_uses_the_step_allowance_without_an_opt_out(mock_model, maximum):
    effects = []

    @function_tool
    def record() -> str:
        effects.append("Recorded receipt")
        return effects[-1]

    mock_model.events(
        {"type": "response.created", "response": {"id": "large"}},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "function_call",
                "id": "large_call",
                "call_id": "record_once",
                "name": "record",
                "arguments": "{}",
            },
        },
        {
            "type": "response.completed",
            "response": {
                "id": "large",
                "usage": {"input_tokens": 1_000_000, "output_tokens": 1, "total_tokens": 1_000_001},
            },
        },
    )
    if maximum == 3:
        mock_model.respond({"type": "compaction", "encrypted_content": "synthetic-summary"})
        mock_model.reply("Receipt confirmed")

    async def run():
        agent = Agent(model="fixture", tools=[record], limits=RunLimits(max_steps=maximum))
        if maximum == 1:
            with pytest.raises(RunError) as failure:
                await agent.run("Record", environment=None)
            assert failure.value.code == "step_limit_exceeded"
            assert failure.value.usage.steps == 1
            assert "Recorded receipt" in failure.value.state.to_json()
        else:
            result = await agent.run("Record", environment=None)
            assert result.final_output == "Receipt confirmed"
            assert result.usage.steps == 3
            assert any(
                item["type"] == "compaction_trigger" for item in mock_model.requests[1]["input"]
            )

    asyncio.run(asyncio.wait_for(run(), 30))
    assert effects == ["Recorded receipt"]
    assert len(mock_model.requests) == maximum


@pytest.mark.parametrize("route", ["ordinary", "preopened", "persisted"])
def test_guardian_review_is_separate_from_finite_actor_limit(mock_model, workspace, route):
    from openai_agents.codex import CommandExecutionItem, GuardianAssessment, LocalEnvironment

    mock_model.call(
        "exec_command",
        {
            "cmd": "echo 'approved write receipt' > reviewed; cat reviewed",
            "sandbox_permissions": "require_escalated",
            "justification": "Create the requested receipt",
        },
        call_id="reviewed",
    )
    mock_model.reply(
        json.dumps(
            {
                "risk_level": "low",
                "user_authorization": "high",
                "outcome": "allow",
                "rationale": "The user explicitly requested the receipt.",
            }
        )
    )
    # There is deliberately no reply for a second main-agent decision.
    events = []

    def unexpected(request):
        pytest.fail(f"Native Guardian must perform the requested review: {request.kind}")

    async def run():
        agent = Agent(
            model="gpt-5.4",
            guardian=True,
            approval_handler=unexpected,
            limits=RunLimits(max_steps=1),
        )
        environment = LocalEnvironment(workspace_directory=workspace)
        if route == "ordinary":
            with pytest.raises(RunError) as failure:
                async for event in agent.stream(
                    "Create the reviewed receipt", environment=environment
                ):
                    events.append(event)
        else:
            storage = InMemorySessionStorage() if route == "persisted" else None
            session_id = None
            if storage is not None:
                # Persist a prepared conversation without spending a decision.
                async with agent.session(storage=storage, environment=environment) as initial:
                    session_id = initial.id
                    snapshot = initial.snapshot()
                    assert snapshot is not None
                    assert snapshot["sdk_settings"]["agent"]["guardian"] is True
                    assert snapshot["sdk_settings"]["agent"]["limits"] == {"max_steps": 1}
            async with agent.session(
                storage=storage, session_id=session_id, environment=environment
            ) as session:
                with pytest.raises(RunError) as failure:
                    async for event in session.stream("Create the reviewed receipt"):
                        events.append(event)
                assert session.snapshot() == failure.value.state
        error = failure.value
        assert error.code == "step_limit_exceeded"
        assert error.usage.steps == 1
        assert len(error.usage.responses) == 1
        assert error.usage.turn.total_tokens == 2
        assert error.state is not None
        assert "approved write receipt" in error.state.to_json()
        assert any(
            isinstance(item, CommandExecutionItem)
            and item.exit_code == 0
            and "approved write receipt" in (item.output or "")
            for item in error.new_items
        )

    asyncio.run(asyncio.wait_for(run(), 30))
    assert any(
        isinstance(event, GuardianAssessment) and event.assessment["status"] == "approved"
        for event in events
    )
    assert (workspace / "reviewed").read_text().strip() == "approved write receipt"
    # One actor request plus one separately billable stock Guardian review.
    assert len(mock_model.requests) == 2


@pytest.mark.parametrize("configured,bound", [(None, 10), (RunLimits(max_steps=3), 3)])
def test_model_step_loop_bounds_real_worker_calls_and_keeps_pending_receipts(
    mock_model, configured, bound
):
    from openai_agents.codex import FunctionTool
    from openai_agents.experimental.model_steps import run_model_step, use_model_steps

    effects = []
    requests = []

    async def record(arguments):
        effects.append(arguments["index"])
        return f"Receipt {arguments['index']}"

    async def execute(request):
        requests.append(request)
        return await run_model_step(json.loads(json.dumps(request)))

    for index in range(bound):
        mock_model.call("record", {"index": index})
    tool = FunctionTool(
        name="record",
        description="Record",
        parameters={"type": "object", "properties": {"index": {"type": "integer"}}},
        handler=record,
    )

    async def run():
        with use_model_steps(execute), pytest.raises(RunError) as stopped:
            await Agent(model="fixture", tools=[tool], limits=configured).run("Record")
        error = stopped.value
        assert error.code == "step_limit_exceeded"
        assert error.usage.steps == bound
        assert error.usage.turn.total_tokens == 2 * bound
        assert len(error.usage.responses) == bound
        assert (
            error.details["model_step"]["input"]["outputs"][0]["output"] == f"Receipt {bound - 1}"
        )
        assert error.turn_id == requests[-1]["input"].get("turn_id", error.turn_id)

    asyncio.run(asyncio.wait_for(run(), 30))
    assert effects == list(range(bound))
    assert len(requests) == len(mock_model.requests) == bound


def test_uncapped_model_step_replay_preserves_existing_request_ids_beyond_ten(mock_model):
    from copy import deepcopy

    from openai_agents.codex import FunctionTool
    from openai_agents.experimental.model_steps import run_model_step, use_model_steps

    history = []
    effects = []
    replay = False
    position = 0

    async def record(arguments):
        if not replay:
            effects.append(arguments["index"])
        return f"Receipt {arguments['index']}"

    async def execute(request):
        nonlocal position
        if replay:
            expected, response = history[position]
            position += 1
            assert request == expected
            return deepcopy(response)
        response = await run_model_step(deepcopy(request))
        history.append((deepcopy(request), deepcopy(response)))
        return response

    for index in range(10):
        mock_model.call("record", {"index": index})
    mock_model.reply("All receipts confirmed")
    tool = FunctionTool(
        name="record",
        description="Record",
        parameters={"type": "object", "properties": {"index": {"type": "integer"}}},
        handler=record,
    )
    agent = Agent(model="fixture", tools=[tool], limits=RunLimits(max_steps=None))

    async def run():
        nonlocal replay
        with use_model_steps(execute):
            original = await agent.run("Record")
            replay = True
            restored = await agent.run("Record")
        assert restored == original
        assert restored.state.to_json() == original.state.to_json()
        assert restored.usage.steps is None

    asyncio.run(asyncio.wait_for(run(), 30))
    assert effects == list(range(10))
    assert position == len(history) == len(mock_model.requests) == 11


@pytest.mark.parametrize("outer", ["embedded", "model-steps"])
def test_model_step_and_embedded_sessions_share_one_counter_in_both_directions(mock_model, outer):
    from openai_agents.codex import FunctionTool
    from openai_agents.experimental.model_steps import run_model_step, use_model_steps

    mock_model.call("consult", {})
    mock_model.reply("Child receipt")

    async def child(_arguments):
        if outer == "embedded":
            with use_model_steps(run_model_step):
                result = await Agent(model="fixture-child").run("Consult")
        else:
            # Session methods intentionally bypass the model-step adapter.
            async with Agent(model="fixture-child").session(environment=None) as session:
                result = await session.run("Consult")
        assert result.usage.steps == 2
        assert result.final_output is not None
        return result.final_output

    async def run():
        if outer == "embedded":

            @function_tool
            async def consult() -> str:
                return await child({})

            tools = [consult]
        else:
            tools = [
                FunctionTool(name="consult", description="Consult", parameters={}, handler=child)
            ]
        agent = Agent(model="fixture-parent", tools=tools, limits=RunLimits(max_steps=2))
        with pytest.raises(RunError) as stopped:
            if outer == "embedded":
                await agent.run("Consult", environment=None)
            else:
                with use_model_steps(run_model_step):
                    await agent.run("Consult")
        assert stopped.value.code == "step_limit_exceeded"
        assert stopped.value.usage.steps == 2
        if outer == "embedded":
            assert "Child receipt" in stopped.value.state.to_json()
        else:
            assert stopped.value.details["model_step"]["input"]["outputs"] == [
                {"call_id": "call_1", "output": "Child receipt"}
            ]

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == 2


def test_admitted_local_model_step_worker_cannot_be_reused_for_an_extra_dispatch(mock_model):
    from openai_agents.experimental.model_steps import run_model_step, use_model_steps

    mock_model.reply("Receipt")

    async def execute(request):
        result = await run_model_step(json.loads(json.dumps(request)))
        with pytest.raises(RunError) as denied:
            await run_model_step(request)
        assert denied.value.code == "unsupported_step"
        return result

    async def run():
        with use_model_steps(execute):
            result = await Agent(model="fixture", limits=RunLimits(max_steps=1)).run("Answer")
        assert result.usage.steps == 1
        assert result.final_output == "Receipt"

    asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == 1


def test_policy_nested_limit_settles_parent_after_completed_effect(mock_model):
    from dataclasses import replace

    effects = []

    @function_tool
    def publish() -> str:
        effects.append("published")
        return "Published parent receipt"

    @function_tool
    async def research() -> str:
        result = await Agent(model="fixture-child").run("private-child-prompt", environment=None)
        assert result.final_output is not None
        return result.final_output

    protected = replace(research, policy_timeout=1)
    mock_model.call("publish", {}, call_id="publish_once")
    mock_model.call("research", {}, call_id="research_once")

    async def run():
        agent = Agent(
            model="fixture-parent", tools=[publish, protected], limits=RunLimits(max_steps=2)
        )
        async with agent.session(environment=None) as session:
            with pytest.raises(RunError) as failure:
                await session.run("Publish, then research")
            error = failure.value
            assert error.code == "step_limit_exceeded"
            assert error.usage.steps == 2
            assert len(error.usage.responses) == 2
            assert error.state == session.snapshot()
            assert error.state is not None
            assert "Published parent receipt" in error.state.to_json()
            assert "private-child-prompt" not in error.state.to_json()
            sanitized = error.__cause__
            assert isinstance(sanitized, RunError)
            assert sanitized.code == "step_limit_exceeded"
            assert sanitized.state is None and sanitized.details == {}
            assert sanitized.new_items == []
            assert sanitized.__cause__ is None and sanitized.__context__ is None
            assert effects == ["published"]
            assert len(mock_model.requests) == 2
            mock_model.reply("Confirmed existing receipt")
            result = await session.run("Report the existing receipt")
            assert result.final_output == "Confirmed existing receipt"
            assert result.usage.steps == 1

    asyncio.run(asyncio.wait_for(run(), 30))
    assert effects == ["published"]
    assert len(mock_model.requests) == 3


def test_policy_nested_limit_redacts_child_and_keeps_stop_status():
    from unittest import TestCase

    from openai_agents.codex import FunctionTool, ToolError
    from openai_agents.codex.approvals import ApprovalRequest
    from openai_agents.codex.engine import _Callbacks, _TurnControl
    from openai_agents.codex.limits import _active_budget, _Binding, _StepCounter
    from openai_agents.experimental.model_steps import use_model_steps

    # Control admission without a native model so the private pending request is observable.
    async def run():
        for outcome in ("limit", "ordinary"):
            budget = _StepCounter(1)
            assert budget.reserve()
            token = _active_budget.set(_Binding(RunLimits(max_steps=1), budget))
            effects = []

            async def execute(_request):
                raise AssertionError("An exhausted child must not dispatch")

            async def publish(_arguments):
                effects.append("published")
                return "Published parent receipt"

            async def research(_arguments):
                if outcome == "ordinary":
                    try:
                        raise ValueError("private-child-cause")
                    except ValueError as cause:
                        raise RuntimeError("private-child-payload") from cause
                await Agent(model="child").run("private-child-prompt")
                raise AssertionError("An exhausted child must stop")

            tools = {
                "publish": FunctionTool(
                    name="publish", description="Publish", parameters={}, handler=publish
                ),
                "research": FunctionTool(
                    name="research",
                    description="Research",
                    parameters={},
                    handler=research,
                    policy_timeout=1,
                ),
            }
            control = _TurnControl()
            callbacks = _Callbacks(functions=tools, approve=None)

            async def invoke(name):
                key = f"callback-{name}"
                task = asyncio.current_task()
                assert task is not None
                control._pending[key] = task
                request = ApprovalRequest(
                    kind="function_tool",
                    thread_id="parent",
                    turn_id="parent-turn",
                    call_id=name,
                    details={"tool": name, "arguments": {}},
                )
                try:
                    return await control._invoke(key, callbacks, request)
                finally:
                    control._pending.pop(key)

            try:
                with use_model_steps(execute):
                    published = await invoke("publish")
                    assert published["contentItems"][0]["text"] == "Published parent receipt"
                    with TestCase().assertRaises(RunError) as caught:
                        await invoke("research")
                error = caught.exception
                assert error.code == ("step_limit_exceeded" if outcome == "limit" else "tool_error")
                assert isinstance(error, ToolError) == (outcome == "ordinary")
                assert error.details == {} and error.state is None and error.new_items == []
                assert error.__cause__ is None and error.__context__ is None
                assert "private-child" not in str(error)
                assert effects == ["published"]
                assert budget.steps == 1
            finally:
                _active_budget.reset(token)

    asyncio.run(asyncio.wait_for(run(), 5))


def test_model_step_nested_limit_retains_completed_sibling_receipts():
    from copy import deepcopy
    from unittest import TestCase

    from openai_agents.codex import FunctionTool
    from openai_agents.codex.limits import _active_budget
    from openai_agents.experimental.model_steps import use_model_steps

    # Recorded worker replies and events control completion order without a native provider.
    async def run():
        published = asyncio.Event()
        unfinished_started = asyncio.Event()
        unfinished_closed = asyncio.Event()
        requests = []
        effects = []

        async def publish(_arguments):
            effects.append("published")
            published.set()
            return "Published sibling receipt"

        async def research(_arguments):
            await published.wait()
            await unfinished_started.wait()
            await Agent(model="child").run("Child pending request")
            raise AssertionError("An exhausted child must stop")

        async def unfinished(_arguments):
            unfinished_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                unfinished_closed.set()

        calls = [
            {"name": name, "call_id": f"call-{name}", "arguments": {}}
            for name in ("research", "publish", "unfinished")
        ]

        async def execute(request):
            requests.append(deepcopy(request))
            assert request["settings"]["model"] == "parent"
            return {
                "turn_id": "parent-turn",
                "events": [
                    {
                        "method": "response/completed",
                        "params": {"response_id": "parent-response", "token_usage": None},
                    },
                    *[
                        {
                            "method": "item/completed",
                            "params": {"item": {"type": "function_call", **call}},
                        }
                        for call in calls
                    ],
                ],
                "thread_usage": None,
                "model_context_window": None,
                "history": {"thread_id": "parent", "items": []},
                "calls": calls,
            }

        tools = [
            FunctionTool(name=name, description=name, parameters={}, handler=handler)
            for name, handler in (
                ("research", research),
                ("publish", publish),
                ("unfinished", unfinished),
            )
        ]
        with use_model_steps(execute), TestCase().assertRaises(RunError) as caught:
            await Agent(model="parent", tools=tools, limits=RunLimits(max_steps=1)).run(
                "Publish and research"
            )
        error = caught.exception
        assert error.code == "step_limit_exceeded"
        assert error.turn_id == "parent-turn"
        assert error.state is None
        assert error.usage.steps == 1
        assert [response.response_id for response in error.usage.responses] == ["parent-response"]
        assert [item.call_id for item in error.new_items] == [call["call_id"] for call in calls]
        parent_request = error.details["model_step"]
        assert set(parent_request) == {"settings", "history", "input"}
        assert parent_request["settings"]["model"] == "parent"
        assert parent_request["input"] == {
            "kind": "resume",
            "turn_id": "parent-turn",
            "outputs": [{"call_id": "call-publish", "output": "Published sibling receipt"}],
        }
        child = error.__cause__
        assert isinstance(child, RunError) and child.code == "step_limit_exceeded"
        assert child is not error and child.state is None
        assert child.details["model_step"]["settings"]["model"] == "child"
        assert child.details["model_step"]["input"] == {
            "kind": "start",
            "text": "Child pending request",
        }
        assert child.new_items == [] and child.turn_id is None
        assert effects == ["published"] and len(requests) == 1
        assert unfinished_closed.is_set()
        assert _active_budget.get() is None

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("outcome", ["success", "refusal"])
@pytest.mark.parametrize("completion", ["after-parent", "during-callback"])
def test_uncapped_terminal_usage_isolated_from_nested_child(mock_model, outcome, completion):
    from openai_agents.codex import ResponseCompleted

    async def run():
        release = asyncio.Event()
        paused = asyncio.Event()
        receipt_seen = asyncio.Event()
        children = []

        @function_tool
        async def pause_child() -> str:
            paused.set()
            await release.wait()
            return "Child released"

        async def child():
            async with Agent(model="fixture-child", tools=[pause_child]).stream(
                "Pause, then complete the child.", environment=None
            ) as events:
                async for event in events:
                    if (
                        isinstance(event, ResponseCompleted)
                        and event.response.response_id == "child-gate"
                    ):
                        receipt_seen.set()
                    if isinstance(event, RunResult):
                        return event
            raise AssertionError("The child must deliver a result")

        @function_tool
        async def launch() -> str:
            children.append(asyncio.create_task(child()))
            await paused.wait()
            await receipt_seen.wait()
            if completion == "during-callback":
                release.set()
                await children[0]
            return "Child launched"

        _receipt_reply(
            mock_model,
            "parent-launch",
            [
                {
                    "type": "function_call",
                    "name": "launch",
                    "call_id": "launch_child",
                    "arguments": "{}",
                }
            ],
            11,
            3,
        )
        _receipt_reply(
            mock_model,
            "child-gate",
            [
                {
                    "type": "function_call",
                    "name": "pause_child",
                    "call_id": "pause_child",
                    "arguments": "{}",
                }
            ],
            7,
            3,
        )

        def child_reply():
            _receipt_reply(mock_model, "child-final", [_receipt_message("Child complete.")], 41, 13)

        if completion == "during-callback":
            child_reply()
        if outcome == "success":
            _receipt_reply(
                mock_model, "parent-final", [_receipt_message("Parent complete.")], 17, 5
            )
        else:
            mock_model.events(
                {"type": "response.created", "response": {"id": "parent-refusal"}},
                {
                    "type": "response.failed",
                    "response": {
                        "id": "parent-refusal",
                        "error": {
                            "code": "cyber_policy",
                            "message": "Synthetic parent refusal",
                        },
                    },
                },
            )
        if completion == "after-parent":
            child_reply()

        try:
            parent = Agent(model="fixture", tools=[launch], limits=RunLimits(max_steps=None))
            if outcome == "success":
                delivered = await parent.run("Launch the child.", environment=None)
                assert delivered.final_output == "Parent complete."
            else:
                with pytest.raises(RunError) as failed:
                    await parent.run("Launch the child.", environment=None)
                delivered = failed.value
                assert delivered.code == "cyber_policy"
            usage = delivered.usage
            saved_receipts = list(usage.responses)
            saved_totals = usage.turn
            expected = {"parent-launch", "child-gate"}
            expected_total = 24
            if outcome == "success":
                expected.add("parent-final")
                expected_total += 22
            if completion == "during-callback":
                expected.add("child-final")
                expected_total += 54
            assert len(saved_receipts) == len(expected)
            assert {receipt.response_id for receipt in saved_receipts} == expected
            assert saved_totals.total_tokens == expected_total
            assert usage.steps is None
            assert len(mock_model.requests) == (3 if completion == "after-parent" else 4)
            if completion == "after-parent":
                assert not children[0].done()
                release.set()
            completed = await children[0]
            assert completed.final_output == "Child complete."
            assert completed.usage.steps is None
            assert [receipt.response_id for receipt in completed.usage.responses] == [
                "child-gate",
                "child-final",
            ]
            assert completed.usage.turn.total_tokens == 64
            assert len(mock_model.requests) == 4
            assert usage.responses == saved_receipts
            assert usage.turn == saved_totals
        finally:
            release.set()
            for task in children:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*children, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("child_route", ["embedded", "model-steps"])
def test_embedded_root_retires_inherited_allowance_before_return(mock_model, child_route):
    from openai_agents.experimental.model_steps import run_model_step, use_model_steps

    async def run():
        release = asyncio.Event()
        entered = asyncio.Event()
        children = []

        async def late_child():
            entered.set()
            await release.wait()
            if child_route == "model-steps":
                with use_model_steps(run_model_step):
                    return await Agent(model="fixture-child").run("Late child")
            return await Agent(model="fixture-child").run("Late child")

        @function_tool
        async def launch() -> str:
            children.append(asyncio.create_task(late_child()))
            await entered.wait()
            return "Child scheduled"

        mock_model.call("launch", {})
        mock_model.reply("Parent completed")
        result = await Agent(model="fixture", tools=[launch], limits=RunLimits(max_steps=3)).run(
            "Start"
        )
        try:
            assert result.final_output == "Parent completed"
            assert result.usage.steps == 2
            assert len(mock_model.requests) == 2
            release.set()
            with pytest.raises(RunError) as denied:
                await children[0]
            assert denied.value.code == "step_limit_exceeded"
            assert len(mock_model.requests) == 2
        finally:
            release.set()
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 20))
