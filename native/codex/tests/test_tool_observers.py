import asyncio

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    RunError,
    RunHooks,
    ToolGuardrailFunctionOutput as Decision,
    ToolInvocation,
    function_tool,
)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_observers_see_only_checked_calls_and_output(mock_model, stream):
    seen = []

    def check(args):
        seen.append(("check", args["values"][0]))
        if args["values"] == [1]:
            return Decision.reject_content("Try another value.")
        return Decision.allow()

    def approve(request):
        seen.append(("approve", request.details["arguments"]["values"][0]))
        return request.call_id != "denied"

    def check_output(text):
        seen.append(("check output", text))
        return Decision.reject_content("Withheld.")

    @function_tool(
        needs_approval=True,
        input_transform=lambda args: {"values": [args["values"][0] + 1]},
        input_guardrail=check,
        output_transform=str.upper,
        output_guardrail=check_output,
    )
    def record(values: list[int]) -> str:
        seen.append(("execute", values[0]))
        return "private_value"

    class Watch(RunHooks):
        async def on_tool_start(self, context, agent, call):
            assert context is seen and agent is owner
            context.append(("start", call.name, call.call_id, call.arguments["values"][0]))
            call.arguments["values"][0] = 100
            return False

        async def on_tool_end(self, context, agent, call, output):
            assert context is seen and agent is owner
            assert call.arguments == {"values": [2]}
            context.append(("end", call.name, call.call_id, output))
            return "ignore this"

    owner = Agent(model="test", tools=[record], approval_handler=approve)
    for call_id, value in [("denied", -1), ("rejected", 0), ("allowed", 1)]:
        mock_model.call("record", {"values": [value]}, call_id=call_id)
    mock_model.reply("Done.")

    async def run():
        if stream:
            async with owner.stream("Record.", hooks=Watch(), context=seen) as events:
                return await events.get_final_result()
        return await owner.run("Record.", hooks=Watch(), context=seen)

    result = asyncio.run(run())
    assert seen == [
        ("approve", 0),
        ("approve", 1),
        ("check", 1),
        ("approve", 2),
        ("check", 2),
        ("start", "record", "allowed", 2),
        ("execute", 2),
        ("check output", "PRIVATE_VALUE"),
        ("end", "record", "allowed", "Withheld."),
    ]
    assert "Withheld." in str(mock_model.requests[-1]["input"])
    assert "private_value" not in result.state.to_json().lower()
    assert "ignore this" not in result.state.to_json()


def test_handoff_and_resume_observe_only_new_valid_invocations(mock_model):
    seen = []

    @function_tool
    async def record(value: int) -> str:
        return str(value)

    class Watch(RunHooks):
        async def on_tool_start(self, context, agent, call):
            context.append((agent, call))

        async def on_tool_end(self, context, agent, call, output):
            context.append((agent, call, output))

    owner = Agent(model="test", name="Recorder", tools=[record])
    sender = Agent(model="test", handoffs=[owner])
    mock_model.call("transfer_to_recorder", {})
    mock_model.call("record", {"value": "bad"}, call_id="invalid")
    mock_model.call("record", {"value": 1}, call_id="first")
    mock_model.reply("Done.")
    mock_model.call("record", {"value": 2}, call_id="second")
    mock_model.reply("Done again.")

    async def run():
        first = await sender.run("Record.", hooks=Watch(), context=seen)
        saved = ConversationState.from_json(first.state.to_json())
        second = await owner.run("Again.", state=saved, hooks=Watch(), context=seen)
        return first, second

    first, second = asyncio.run(run())
    expected = []
    for result, call_id, value in [(first, "first", 1), (second, "second", 2)]:
        call = ToolInvocation(
            name="record",
            thread_id=result.state.thread_id,
            turn_id=result.turn_id,
            call_id=call_id,
            arguments={"value": value},
        )
        expected.extend([(owner, call), (owner, call, str(value))])
    assert seen == expected


@pytest.mark.parametrize("self_interrupt", [False, True])
def test_interrupt_during_tool_start_prevents_execution(mock_model, self_interrupt):
    async def run():
        started = asyncio.Event()
        seen = []

        class Stop(RunHooks):
            async def on_tool_start(self, _context, _agent, _call):
                started.set()
                if self_interrupt:
                    await session.interrupt()
                    return
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    pass

            async def on_tool_end(self, _context, _agent, _call, output):
                seen.append(output)

        @function_tool
        async def record() -> str:
            seen.append("ran")
            return "Done"

        mock_model.call("record", {})
        async with Agent(model="test", tools=[record]).session(hooks=Stop()) as session:
            task = asyncio.create_task(session.run("Record."))
            await started.wait()
            if not self_interrupt:
                await session.interrupt()
            with pytest.raises(RunError, match="interrupted"):
                await task
            assert not seen
            mock_model.reply("Ready.")
            assert (await session.run("Continue.")).final_output == "Ready."

    asyncio.run(asyncio.wait_for(run(), 15))


def test_observer_failure_stops_a_protected_tool_before_dispatch(mock_model):
    class Broken(RunHooks):
        async def on_tool_start(self, _context, _agent, _call):
            raise RuntimeError("Observer unavailable")

    @function_tool(output_guardrail=lambda _: Decision.allow())
    def record() -> str:
        pytest.fail("The handler must not run after the observer failed.")

    mock_model.call("record", {})
    with pytest.raises(RuntimeError, match="Observer unavailable"):
        asyncio.run(Agent(model="test", tools=[record]).run("Record.", hooks=Broken()))
    assert len(mock_model.requests) == 1
