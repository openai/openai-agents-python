"""Exercise Python observers across real Responses requests and a single native turn."""

import asyncio
import json

import pytest

from openai_agents.codex import (
    Agent,
    InMemorySessionStorage,
    RunError,
    RunHooks,
    RunResult,
    Session,
    TurnStarted,
    function_tool,
)


class Watch(RunHooks):
    async def on_agent_start(self, context, agent):
        context.append(("start", agent))

    async def on_handoff(self, context, from_agent, to_agent):
        context.append(("handoff", from_agent, to_agent))

    async def on_final_output(self, context, agent, output):
        context.append(("final", agent, output))
        return "Do not replace the answer."


def test_agent_activation_and_final_answer(mock_model):
    agent = Agent(model="fixture")
    seen = ["application-only"]
    mock_model.reply("Answer")
    result = asyncio.run(agent.run("Question", hooks=Watch(), context=seen))
    assert seen == ["application-only", ("start", agent), ("final", agent, "Answer")]
    assert result.final_output == "Answer"
    assert "application-only" not in str(mock_model.requests) + result.state.to_json()


def test_handoff_continues_the_same_turn_and_session(mock_model):
    @function_tool
    def forecast(city: str) -> str:
        return f"Rain in {city}"

    receiver = Agent(
        name="Forecast",
        model="specialist",
        instructions="Use the forecast.",
        tools=[forecast],
        subagents=False,
    )
    sender = Agent(model="fixture", instructions="Route questions.", handoffs=[receiver])
    seen = []
    mock_model.reply("I know your city.")
    mock_model.call("transfer_to_forecast", {})
    mock_model.call("forecast", {"city": "Portland"})
    mock_model.reply("Bring an umbrella.")
    mock_model.reply("Yes.")

    async def run():
        async with sender.session(hooks=Watch(), context=seen) as session:
            first = await session.run("I live in Portland.")
            events = [event async for event in session.stream("Do I need an umbrella?")]
            assert sum(isinstance(e, TurnStarted) for e in events) == 1
            result = events[-1]
            assert isinstance(result, RunResult)
            last = await session.run("Tomorrow too?")
            assert first.state.thread_id == result.state.thread_id == last.state.thread_id
            return result

    result = asyncio.run(asyncio.wait_for(run(), 20))
    assert seen == [
        ("start", sender),
        ("final", sender, "I know your city."),
        ("start", sender),
        ("handoff", sender, receiver),
        ("start", receiver),
        ("final", receiver, "Bring an umbrella."),
        ("start", receiver),
        ("final", receiver, "Yes."),
    ]
    assert result.final_output == "Bring an umbrella."
    assert result.usage.turn is not None and result.usage.thread is not None
    assert result.usage.turn.total_tokens == 6
    assert result.usage.thread.total_tokens == 8
    assert [r["model"] for r in mock_model.requests] == ["fixture"] * 2 + ["specialist"] * 3
    target = mock_model.requests[2]
    assert "Use the forecast." in str(target)
    assert "I live in Portland." in str(target["input"])
    assert "I know your city." in str(target["input"])
    assert "Do I need an umbrella?" in str(target["input"])
    assert "transfer_to_forecast" not in str(target["tools"])
    assert "turn_aborted" not in result.state.to_json()
    assert "Rain in Portland" in str(mock_model.requests[3]["input"])


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-5.4"])
def test_code_mode_transfer_replaces_the_senders_instructions_and_tool_catalog(mock_model, model):
    @function_tool
    def sender_only() -> str:
        return "Found your booking."

    target = Agent(name="Help Desk", model=model, instructions="Handle bookings.", subagents=False)
    agent = Agent(
        model="gpt-6.2-sol",
        instructions="Only route questions.",
        subagents=False,
        tools=[sender_only],
        handoffs=[target],
    )
    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "c",
            "input": "text(await tools.sender_only({})); await tools.transfer_to_help_desk({});",
        }
    )
    mock_model.reply("Done")
    result = asyncio.run(agent.run("Find my booking."))
    assert result.final_output == "Done"
    original, transferred = mock_model.requests
    assert "Only route questions." in str(original)
    assert "Handle bookings." in str(transferred)
    assert "Only route questions." not in str(transferred)
    assert "Found your booking." in str(transferred["input"])
    definitions = [i for i in transferred["input"] if i.get("role") == "developer"]
    assert "sender_only" not in str(definitions) + str(transferred.get("tools"))


def test_handoff_requires_a_named_target_and_an_unambiguous_tool_name(mock_model):
    target = Agent(model="fixture")
    agent = Agent(model="fixture", handoffs=[target])
    with pytest.raises(ValueError, match="name"):
        asyncio.run(agent.run("Question"))
    target.name = "Help Desk"
    agent.handoffs.append(Agent(model="fixture", name="help_desk"))
    with pytest.raises(ValueError, match="Duplicate"):
        asyncio.run(agent.run("Question"))
    assert mock_model.requests == []


def test_transfer_cannot_choose_a_target_via_arguments(mock_model):
    target = Agent(model="other", name="Agent")
    sender = Agent(model="fixture", handoffs=[target])
    mock_model.call("transfer_to_agent", {"agent": "somebody else"})
    mock_model.reply("Staying here.")
    seen = []
    asyncio.run(sender.run("Ask", hooks=Watch(), context=seen))
    assert seen == [("start", sender), ("final", sender, "Staying here.")]
    assert "no arguments" in str(mock_model.requests[-1]["input"])


def test_only_the_root_can_transfer(mock_model):
    child = mock_model.subagent()
    child.call("transfer_to_specialist", {})
    child.reply("Child done.")
    mock_model.respond(
        {
            "type": "function_call",
            "namespace": "collaboration",
            "name": "spawn_agent",
            "call_id": "spawn",
            "arguments": json.dumps(
                {"message": "Check", "task_name": "review", "fork_turns": "none"}
            ),
        }
    )
    mock_model.call("transfer_to_specialist", {})
    mock_model.reply("Parent done.")
    target = Agent(model="fixture", name="Specialist")
    parent = Agent(model="gpt-5.4", subagents=True, handoffs=[target])
    seen = []
    asyncio.run(parent.run("Ask", hooks=Watch(), context=seen))
    assert seen == [("start", parent), ("final", parent, "Parent done.")]
    assert "Only the main agent" in str(child.requests[-1]["input"])
    parent_requests = [r for r in mock_model.requests if r not in child.requests]
    assert "Close native subagents" in str(parent_requests[-1]["input"])


def test_saved_session_binds_the_current_agent_and_never_stores_target_configuration(mock_model):
    storage = InMemorySessionStorage()
    sender = Agent(model="fixture", name="Triage")
    target = Agent(model="fixture", name="Forecast", handoffs=[sender])
    sender.handoffs = [target]
    mock_model.call("transfer_to_forecast", {})
    mock_model.reply("Target answer")
    mock_model.call("transfer_to_triage", {})
    mock_model.reply("Back")

    async def run():
        result = await sender.run("Hi", storage=storage)
        settings = result.state["sdk_settings"]
        assert settings["agent"]["name"] == "Forecast"
        assert settings["agent"]["handoffs"] == []
        with pytest.raises(RunError, match="handoff to Triage"):
            async with Session.resume(result.session_id, storage=storage):
                pytest.fail("A stored name cannot authorize a transfer")
        again = await target.run("Follow up", storage=storage, session_id=result.session_id)
        assert again.final_output == "Back"
        assert again.session_id == result.session_id
        assert again.state["sdk_settings"]["agent"]["name"] == "Triage"

    asyncio.run(run())


def test_stopping_during_start_skips_the_request_and_keeps_the_session(mock_model):
    class StopOnce(RunHooks):
        async def on_agent_start(self, context, _agent):
            if context:
                context.clear()
                await session.interrupt()

    session = Agent(model="fixture").session(hooks=StopOnce(), context=[True])

    async def run():
        async with session:
            with pytest.raises(RunError, match="interrupted"):
                await session.run("Do not send")
            assert not mock_model.requests
            mock_model.reply("OK")
            assert (await session.run("Send")).final_output == "OK"

    asyncio.run(asyncio.wait_for(run(), 10))


def test_a_failed_handoff_observer_stops_before_the_target_samples(mock_model):
    class Failing(RunHooks):
        async def on_handoff(self, _context, _from_agent, _to_agent):
            raise RuntimeError("observer error")

    sender = Agent(model="fixture", handoffs=[Agent(model="fixture", name="Next")])
    mock_model.call("transfer_to_next", {})
    with pytest.raises(RuntimeError, match="observer error"):
        asyncio.run(sender.run("Hi", hooks=Failing()))
    assert len(mock_model.requests) == 1


def test_target_binds_its_own_approval_handler_even_for_the_same_tool(mock_model):
    seen = []

    @function_tool(needs_approval=True)
    def publish() -> str:
        seen.append("published")
        return "published"

    specialist = Agent(
        name="Specialist", model="fixture", tools=[publish], approval_handler=lambda _: False
    )
    manager = Agent(
        model="fixture", tools=[publish], approval_handler=lambda _: True, handoffs=[specialist]
    )
    mock_model.call("publish", {})
    mock_model.call("transfer_to_specialist", {})
    mock_model.call("publish", {})
    mock_model.reply("Done")
    asyncio.run(manager.run("Publish"))
    assert seen == ["published"]
    assert "Rejected by application" in str(mock_model.requests[-1]["input"])


@pytest.mark.parametrize("cancel", [True, False])
def test_stopping_during_handoff_preserves_the_last_checkpoint(mock_model, cancel):
    async def run():
        entered = asyncio.Event()
        exited = asyncio.Event()

        class Pause(RunHooks):
            async def on_handoff(self, _context, _from_agent, _to_agent):
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    exited.set()

        sender = Agent(model="fixture", handoffs=[Agent(name="Next", model="fixture")])
        mock_model.call("transfer_to_next", {})
        async with sender.session(hooks=Pause(), storage=InMemorySessionStorage()) as session:
            checkpoint = session.snapshot()
            task = asyncio.create_task(session.run("Question"))
            await entered.wait()
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await session.interrupt()
                with pytest.raises(RunError, match="Handoff interrupted") as caught:
                    await task
                assert caught.value.state is None
            assert exited.is_set()
            assert session.snapshot() == checkpoint
            assert len(mock_model.requests) == 1

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("history", ["all", "messages"])
def test_handoff_history_projection_keeps_messages_and_never_replays_removed_protocol(
    mock_model, history
):
    effects = []

    @function_tool
    def sender_lookup() -> str:
        effects.append("sender")
        return "sender tool result"

    @function_tool
    def receiver_lookup() -> str:
        effects.append("receiver")
        return "receiver tool result"

    sender = Agent(
        name="Sender",
        model="test",
        instructions="Route the request.",
        tool_mode="direct",
        subagents=False,
        tools=[sender_lookup],
    )
    receiver = Agent(
        name="Receiver",
        model="test",
        instructions="Resolve the request.",
        tool_mode="direct",
        subagents=False,
        tools=[receiver_lookup],
        handoffs=[sender],
        handoff_history=history,
    )
    sender.handoffs = [receiver]
    mock_model.respond(
        {"type": "reasoning", "summary": [], "encrypted_content": "sender_reasoning"},
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Routing the request."}],
        },
        {
            "type": "function_call",
            "name": "sender_lookup",
            "call_id": "lookup_sender",
            "arguments": "{}",
        },
        {
            "type": "function_call",
            "name": "transfer_to_receiver",
            "call_id": "transfer_receiver",
            "arguments": "{}",
        },
    )
    mock_model.respond(
        {"type": "reasoning", "summary": [], "encrypted_content": "receiver_reasoning"},
        {
            "type": "function_call",
            "name": "receiver_lookup",
            "call_id": "lookup_receiver",
            "arguments": "{}",
        },
    )
    mock_model.call("transfer_to_sender", {}, call_id="transfer_sender")
    mock_model.reply("Resolved.")
    result = asyncio.run(sender.run("Please resolve this request."))
    assert result.final_output == "Resolved."
    assert effects == ["sender", "receiver"]
    assert len(mock_model.requests) == 4
    _, received, continued, returned = mock_model.requests
    assert len({body["prompt_cache_key"] for body in mock_model.requests}) == 1
    assert "Resolve the request." in str(received)
    assert "Route the request." not in str(received)
    assert "Please resolve this request." in str(received["input"])
    assert "Routing the request." in str(received["input"])
    assert "sender_lookup" not in str(received["tools"])
    protocol = [item for item in received["input"] if item.get("type") != "message"]
    if history == "messages":
        assert protocol == []
        assert "sender_reasoning" not in str(returned["input"])
        assert "sender tool result" not in str(returned["input"])
    else:
        assert "sender_reasoning" in str(protocol)
        assert "sender tool result" in str(protocol)
        assert {item.get("call_id") for item in protocol if "call_id" in item} == {
            "lookup_sender",
            "transfer_receiver",
        }
    assert "receiver_reasoning" in str(continued["input"])
    assert "receiver tool result" in str(continued["input"])
    assert "receiver_reasoning" in str(returned["input"])
    assert "Route the request." in str(returned)
    # The checkpoint changes the replay view without redacting the original audit rows.
    assert "sender_reasoning" in result.state.to_json()
    assert "sender tool result" in result.state.to_json()


def test_handoff_history_rejects_unknown_modes_before_a_model_request(mock_model):
    agent = Agent(model="fixture", handoff_history="unknown")
    with pytest.raises(ValueError, match="handoff_history"):
        asyncio.run(agent.run("Question"))
    assert mock_model.requests == []


@pytest.mark.parametrize("guardian_on_sender", [False, True])
def test_messages_only_handoffs_reject_guardian_before_dispatch(mock_model, guardian_on_sender):
    receiver = Agent(
        name="Receiver",
        model="fixture",
        handoff_history="messages",
        guardian=not guardian_on_sender,
    )
    sender = Agent(model="fixture", guardian=guardian_on_sender, handoffs=[receiver])
    with pytest.raises(ValueError, match="Guardian"):
        asyncio.run(sender.run("Question"))
    assert mock_model.requests == []
