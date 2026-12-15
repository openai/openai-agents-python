import asyncio
import json
from contextlib import closing
from contextvars import ContextVar
from typing import Any

import pytest

from agents import (
    Agent,
    GuardrailFunctionOutput,
    OutputGuardrailTripwireTriggered,
    RunContextWrapper,
    Runner,
    SQLiteSession,
    UserError,
)
from agents.decorators import output_guardrail, tool
from agents.extensions import background
from agents.extensions.background import BackgroundAgents
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from examples.agent_patterns.background_agents import SpokenReplies, chat


async def invoke(background: BackgroundAgents, name: str, **arguments: str) -> Any:
    """Exercise a supervisor tool through the normal SDK planning and execution path."""
    supervisor = Agent(
        name="Assistant",
        tools=background.tools,
        model=ScriptedModel([[function_call(name, arguments, call_id="request")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    result = await Runner.run(supervisor, "A private conversation.", context="parent")
    return json.loads(result.final_output)


async def test_streamed_chat_announces_after_the_active_reply_without_another_user_turn(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with closing(SQLiteSession("demo")) as session:
        await asyncio.wait_for(chat(session), timeout=5)
        items = await session.get_items()

    assert capsys.readouterr().out.splitlines() == [
        "I'll check your bill.",
        "Yes, you can upgrade your phone.",
        "Your bill went from $80 to $92 because of a $12 roaming charge.",
    ]
    assert [item["content"] for item in items if item.get("role") == "user"] == [
        "Why is my bill higher than two years ago?",
        "Can I upgrade my phone?",
    ]
    outputs = [item for item in items if item.get("type") == "function_call_output"]
    assert [item["call_id"] for item in outputs] == ["start", "upgrade", "read"]
    receipt = json.loads(outputs[0]["output"])
    finding = json.loads(outputs[2]["output"])
    assert receipt["task_id"] == finding["task_id"]
    assert "output" not in receipt
    assert finding["output"].endswith("a $12 roaming charge.")


async def test_example_keeps_split_task_ids_out_of_spoken_replies() -> None:
    spoken = []

    async def speak(text: str) -> None:
        spoken.append(text)

    channel = SpokenReplies(speak)
    await channel.send_text("I'll check your bill. Task ID: 12345678abcdef01")
    await channel.send_text("23456789abcdef01")
    assert not spoken
    await channel.finish_reply()
    await channel.send_text("The bill rose by $12.")
    await channel.finish_reply()
    assert spoken == ["I'll check your bill.", "The bill rose by $12."]
    await channel.send_text("12345678-ABCD-EF01-2345-6789ABCDEF01")
    with pytest.raises(ValueError, match="no speakable text"):
        await channel.finish_reply()
    assert len(spoken) == 2


async def test_supervisor_tools_queue_follow_ups_and_keep_child_history_isolated() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    local = ContextVar("request", default="unset")

    async def first(call: ModelCall):
        started.set()
        await release.wait()
        assert local.get() == "unset"
        return [assistant_message("First finding", item_id="first")]

    def instructions(ctx: RunContextWrapper[str], agent: Agent[str]) -> str:
        return f"Account {ctx.context}"

    model = ScriptedModel(
        [
            ModelStep.respond(first),
            [assistant_message("Second finding", item_id="second")],
            [assistant_message("Final finding", item_id="last")],
        ]
    )
    agent = Agent[str](name="billing", model=model, instructions=instructions)
    async with BackgroundAgents(subagents=[agent], context="customer", max_runs=3) as jobs:
        token = local.set("supervisor")
        try:
            receipt = await asyncio.wait_for(
                invoke(jobs, "start_background_task", agent="billing", task="Compare"), timeout=5
            )
        finally:
            local.reset(token)
        task_id = receipt["task_id"]
        await asyncio.wait_for(started.wait(), timeout=5)
        handle = jobs.get(task_id)
        assert handle is not None and handle.status == "running"
        with pytest.raises(UserError):
            handle.result_tool()
        assert await invoke(jobs, "check_background_task", task_id=task_id) == receipt
        for message in ("Check roaming", "Summarize"):
            assert await invoke(
                jobs, "update_background_task", task_id=task_id, instructions=message
            ) == {"status": "queued"}
        assert "error" in await invoke(jobs, "start_background_task", agent="billing", task="More")
        release.set()
        assert await asyncio.wait_for(jobs.next_completed(), timeout=5) is handle
        assert handle.result().final_output == "Final finding"
        reader = Agent(
            name="Reader",
            tools=[handle.result_tool()],
            model=ScriptedModel([[function_call("read_background_result", {}, call_id="read")]]),
            tool_use_behavior="stop_on_first_tool",
        )
        result = await Runner.run(reader, [])
        assert json.loads(result.final_output)["output"] == "Final finding"
        report = await invoke(jobs, "check_background_task", task_id=task_id)
        assert report == {**receipt, "status": "completed", "output": "Final finding"}
        assert await invoke(jobs, "list_background_tasks") == [{**receipt, "status": "completed"}]
        assert not handle.cancel()
        with pytest.raises(UserError, match="running"):
            jobs.update(task_id, "Too late")

    assert all(call.system_instructions == "Account customer" for call in model.calls)
    assert all(call.tracing.is_disabled() for call in model.calls)
    assert [item["content"] for item in model.calls[-1].input if item.get("role") == "user"] == [
        "Compare",
        "Check roaming",
        "Summarize",
    ]
    assert "First finding" in json.dumps(model.calls[1].input)
    assert "Second finding" in json.dumps(model.calls[2].input)
    assert await jobs.next_completed() is None


async def test_update_during_successful_tool_cleanup_runs_before_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleaning = asyncio.Event()
    release = asyncio.Event()
    drain = background._drain

    async def hold_cleanup(tasks):
        # A cancelled nested tool can outlive a successful run. Hold that boundary
        # open deterministically so the update arrives after Runner.run returns.
        cleaning.set()
        await release.wait()
        await drain(tasks)

    monkeypatch.setattr(background, "_drain", hold_cleanup)
    model = ScriptedModel([[assistant_message("First.")], [assistant_message("Revised.")]])
    async with BackgroundAgents([Agent(name="billing", model=model)], max_runs=2) as jobs:
        handle = jobs.start("billing", "Check my bill.")
        try:
            await asyncio.wait_for(cleaning.wait(), timeout=5)
            jobs.update(handle.id, "Explain the increase.")
        finally:
            release.set()
        assert await asyncio.wait_for(jobs.next_completed(), timeout=5) is handle
        assert handle.result().final_output == "Revised."
        assert model.calls[-1].input[-1]["content"] == "Explain the increase."


async def test_task_ids_and_cancellation_are_scoped_to_one_conversation() -> None:
    started = asyncio.Event()
    cleaning_up = asyncio.Event()
    finish_cleanup = asyncio.Event()

    @tool
    async def slow() -> str:
        """Hold the account resource until cancellation cleanup finishes."""
        started.set()
        try:
            await asyncio.Event().wait()
            return "unreachable"
        finally:
            cleaning_up.set()
            await finish_cleanup.wait()

    billing = Agent(
        name="billing",
        tools=[slow],
        model=ScriptedModel([[function_call("slow", {}, call_id="lookup")]]),
    )
    travel = Agent(name="travel", model=ScriptedModel([[assistant_message("On time")]]))
    async with BackgroundAgents([billing, travel]) as jobs, BackgroundAgents([billing]) as other:
        task = jobs.start("billing", "Compare bills")
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert other.get(task.id) is None
            for name in ("check_background_task", "cancel_background_task"):
                assert await invoke(other, name, task_id=task.id) == {"status": "not_found"}
            assert "error" in await invoke(
                other, "update_background_task", task_id=task.id, instructions="Change"
            )
            assert await invoke(other, "list_background_tasks") == []
            assert task.status == "running"

            jobs.update(task.id, "Don't run this after cancellation")
            report = await invoke(jobs, "cancel_background_task", task_id=task.id)
            assert report["status"] == "cancelling"
            await asyncio.wait_for(cleaning_up.wait(), timeout=5)
            assert not task.cancel()
            survivor = jobs.start("travel", "Check flight")
            assert await asyncio.wait_for(jobs.next_completed(), timeout=5) is survivor
            assert task.status == "cancelling"
        finally:
            finish_cleanup.set()
        assert await asyncio.wait_for(jobs.next_completed(), timeout=5) is task
        assert task.status == "cancelled"
        assert survivor.result().final_output == "On time"
    assert await jobs.next_completed() is None


async def test_scope_drains_children_and_wakes_waiters_even_if_the_first_waiter_left() -> None:
    entered = asyncio.Event()
    stopped = asyncio.Event()
    waiting = asyncio.Event()

    async def working(call: ModelCall):
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    model = ScriptedModel([ModelStep.respond(working)])
    async with BackgroundAgents([Agent(name="research", model=model)]) as jobs:

        async def wait_for_result():
            waiting.set()
            return await jobs.next_completed()

        waiter = asyncio.create_task(wait_for_result())
        await waiting.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        early = jobs.start("research", "Never began")
        assert early.cancel()
        assert await asyncio.wait_for(jobs.next_completed(), timeout=5) is early
        assert early.status == "cancelled"
        active = jobs.start("research", "In progress")
        await asyncio.wait_for(entered.wait(), timeout=5)
        remaining = asyncio.create_task(jobs.next_completed())

    assert stopped.is_set()
    assert await asyncio.wait_for(remaining, timeout=5) is active
    assert active.status == "cancelled"
    assert await jobs.next_completed() is None
    assert len(model.calls) == 1
    with pytest.raises(UserError, match="active"):
        jobs.start("research", "After close")


async def test_interrupted_child_keeps_approval_with_the_application() -> None:
    invoked = False

    @tool(needs_approval=True)
    async def book() -> str:
        nonlocal invoked
        invoked = True
        return "Booked"

    model = ScriptedModel([[function_call("book", {}, call_id="approval")]])
    agent = Agent(name="travel", tools=[book], model=model)
    async with BackgroundAgents([agent]) as jobs:
        task = jobs.start("travel", "Reserve a seat")
        jobs.update(task.id, "Continue")
        assert await asyncio.wait_for(jobs.next_completed(), timeout=5) is task
        assert task.status == "interrupted"
        assert task.result().interruptions
        report = await invoke(jobs, "check_background_task", task_id=task.id)
        assert report == {"task_id": task.id, "agent": "travel", "status": "interrupted"}
    assert not invoked and len(model.calls) == 1


async def test_queued_update_continues_with_the_specialist_that_received_a_handoff() -> None:
    roaming = Agent(
        name="roaming",
        model=ScriptedModel([[assistant_message("First pass")], [assistant_message("Revised")]]),
    )
    billing = Agent(
        name="billing",
        handoffs=[roaming],
        model=ScriptedModel([[function_call("transfer_to_roaming", {}, call_id="transfer")]]),
    )
    async with BackgroundAgents([billing]) as jobs:
        task = jobs.start("billing", "Investigate roaming")
        jobs.update(task.id, "Use the previous statement too")
        assert await asyncio.wait_for(jobs.next_completed(), timeout=5) is task
        assert task.result().last_agent is roaming
        assert task.result().final_output == "Revised"


@pytest.mark.parametrize("in_tool", [False, True], ids=["model", "function-tool"])
async def test_owner_cancelled_during_exit_still_drains_the_child_and_closes_the_queue(
    in_tool: bool,
) -> None:
    started = asyncio.Event()
    cleaning_up = asyncio.Event()
    finish_cleanup = asyncio.Event()
    cleaned = asyncio.Event()

    async def work() -> str:
        """Release a resource asynchronously on cancellation."""
        started.set()
        try:
            await asyncio.Event().wait()
            return "unreachable"
        finally:
            cleaning_up.set()
            await finish_cleanup.wait()
            cleaned.set()

    async def respond(call: ModelCall):
        return [assistant_message(await work())]

    if in_tool:
        model = ScriptedModel([[function_call("work", {}, call_id="read")]])
    else:
        model = ScriptedModel([ModelStep.respond(respond)])
    jobs = BackgroundAgents([Agent(name="billing", tools=[tool(work)], model=model)])

    async def own_conversation() -> None:
        async with jobs:
            jobs.start("billing", "Read")
            await started.wait()

    owner = asyncio.create_task(own_conversation())
    try:
        await asyncio.wait_for(cleaning_up.wait(), timeout=5)
        assert not owner.done()
        owner.cancel()
        finish_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await owner
    finally:
        finish_cleanup.set()
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
    assert cleaned.is_set()
    task = await asyncio.wait_for(jobs.next_completed(), timeout=5)
    assert task is not None and task.status == "cancelled"
    assert await asyncio.wait_for(jobs.next_completed(), timeout=5) is None


async def test_close_publishes_the_last_completion_before_the_end_of_the_queue() -> None:
    agent = Agent(name="billing", model=ScriptedModel([]))
    async with BackgroundAgents([agent]) as jobs:
        task = jobs.start("billing", "Cancelled before the first model call")
        task.cancel()
        # Yield one loop turn to finish the worker while its done callback is still queued.
        await asyncio.sleep(0)
        assert task.status == "cancelled"
    assert await jobs.next_completed() is task
    assert await jobs.next_completed() is None


async def test_guardrail_failure_never_exposes_child_data_to_the_supervisor() -> None:
    @output_guardrail
    def block(
        ctx: RunContextWrapper[Any], agent: Agent[Any], output: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info="sensitive details", tripwire_triggered=True)

    model = ScriptedModel([[assistant_message("Sensitive finding")]])
    agent = Agent(name="billing", model=model, output_guardrails=[block])
    async with BackgroundAgents([agent]) as jobs:
        task = jobs.start("billing", "Check")
        assert await asyncio.wait_for(jobs.next_completed(), timeout=5) is task
        with pytest.raises(OutputGuardrailTripwireTriggered):
            task.result()
        report = await invoke(jobs, "check_background_task", task_id=task.id)
        assert report == {"task_id": task.id, "agent": "billing", "status": "failed"}


@pytest.mark.parametrize("budget", [0, True, 1.5])
def test_registry_rejects_invalid_run_budgets_before_dispatch(budget: Any) -> None:
    with pytest.raises(UserError, match="max_runs"):
        BackgroundAgents([Agent(name="billing")], max_runs=budget)


async def test_registry_rejects_ambiguous_and_unknown_agents_before_dispatch() -> None:
    agent = Agent(name="billing", model=ScriptedModel([]))
    with pytest.raises(UserError, match="distinct"):
        BackgroundAgents([agent, agent])
    async with BackgroundAgents([agent], max_runs=1) as jobs:
        assert "error" in await invoke(jobs, "start_background_task", agent="unknown", task="Read")
        assert await invoke(jobs, "list_background_tasks") == []


async def test_cancelling_the_supervisor_stream_leaves_accepted_work_available() -> None:
    release = asyncio.Event()

    async def work(call: ModelCall):
        await release.wait()
        return [assistant_message("Finished independently")]

    agent = Agent(name="research", model=ScriptedModel([ModelStep.respond(work)]))
    async with BackgroundAgents([agent]) as jobs:
        supervisor = Agent(
            name="Assistant",
            tools=jobs.tools,
            model=ScriptedModel(
                [
                    [
                        function_call(
                            "start_background_task",
                            {"agent": "research", "task": "Read"},
                            call_id="launch",
                        )
                    ],
                ]
            ),
        )
        stream = Runner.run_streamed(supervisor, "Research this")
        task_id = None
        async for event in stream.stream_events():
            if event.type == "run_item_stream_event" and event.item.type == "tool_call_output_item":
                task_id = json.loads(event.item.output)["task_id"]
                # Cancel at the receipt before the stream can start its next model turn.
                stream.cancel()
        assert task_id is not None
        assert stream.final_output is None
        handle = jobs.get(task_id)
        assert handle is not None and handle.status == "running"
        release.set()
        assert await asyncio.wait_for(jobs.next_completed(), timeout=5) is handle
        assert handle.result().final_output == "Finished independently"
