from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from agents import Agent, RunContextWrapper, Runner, RunState, SQLiteSession
from agents.decorators import tool
from agents.extensions.shared_context import SharedContext
from agents.realtime import RealtimeAgent, RealtimeModelSendSessionUpdate, RealtimeRunner
from agents.realtime.testing import ScriptedRealtimeModel
from agents.testing import ScriptedModel, assistant_message, function_call


async def test_tool_result_uses_the_existing_lookup_and_stays_in_history() -> None:
    reads: list[str] = []

    def read(account: str) -> dict[str, str]:
        reads.append(account)
        return {"step": "complete", "note": "internal"}

    shared = SharedContext(
        memory=read,
        skills={"resume": "Check service.", "billing": "Explain the bill."},
    )

    @tool(failure_error_function=None)
    def lookup_case(ctx: RunContextWrapper[str]) -> str:
        """Check the signed-in customer's case."""
        case = read(ctx.context)
        skills = ["resume"] if case["step"] == "complete" else []
        return shared.tool_result("Case verified.", skills=skills)

    model = ScriptedModel(
        [
            [function_call("lookup_case", {}, call_id="case")],
            [assistant_message("Is service back?")],
        ]
    )
    agent = Agent[str](name="Support", instructions="Help.", tools=[lookup_case], model=model)
    session = SQLiteSession("support")
    try:
        result = await Runner.run(agent, "What's next?", context="subscriber", session=session)
        history = await session.get_items()
    finally:
        session.close()

    assert reads == ["subscriber"]
    before, after = model.calls
    assert before.system_instructions == after.system_instructions == "Help."
    assert [t.name for t in before.tools] == ["lookup_case"]
    expected = {
        "type": "function_call_output",
        "call_id": "case",
        "output": "Case verified.\n\nSkill: resume\nCheck service.",
    }
    assert after.input[-1] == expected
    assert expected in history
    assert expected in result.to_input_list()


def test_tool_result_selects_registered_skills_in_order() -> None:
    shared = SharedContext(skills={"first": "One.", "second": "Two."})
    assert shared.tool_result(skills="first") == "Skill: first\nOne."
    assert shared.tool_result("No change.", skills=[]) == "No change."
    assert shared.tool_result(skills=["second", "first", "second"]) == (
        "Skill: second\nTwo.\n\nSkill: first\nOne."
    )
    with pytest.raises(ValueError, match="skills"):
        shared.tool_result(skills=["first", "unknown"])


async def test_refresh_after_confirmed_action_without_copying_instructions_to_history() -> None:
    profiles = {"subscriber": {"language": "English", "step": "reset", "internal": "private"}}

    @tool(needs_approval=True)
    async def finish_reset(ctx: RunContextWrapper[str]) -> str:
        """Record the completed network reset."""
        profiles[ctx.context]["step"] = "check_signal"
        return "Done."

    shared = SharedContext(
        memory=profiles.__getitem__,
        skills={"reset": "Confirm the reset first.", "resume": "Ask about reception."},
    )
    model = ScriptedModel(
        [
            [function_call("finish_reset", {}, call_id="reset_1")],
            [assistant_message("Please reconnect.")],
        ]
    )
    agent = Agent[str](
        name="Support",
        model=model,
        instructions=shared.instructions(
            "Help with service.",
            fields=["language", "step"],
            skills=lambda facts: ["resume"] if facts["step"] == "check_signal" else ["reset"],
        ),
        tools=[finish_reset],
    )
    session = SQLiteSession("chat")
    try:
        pending = await Runner.run(agent, "Yes.", context="subscriber", session=session)
        (approval,) = pending.interruptions
        assert profiles["subscriber"]["step"] == "reset"
        state = pending.to_state()
        assert "English" not in str(state.to_json())
        state.approve(approval)
        result = await Runner.run(agent, state, session=session)
        history = await session.get_items()
    finally:
        session.close()

    before, after = model.calls
    assert before.system_instructions and after.system_instructions
    assert "Confirm the reset first." in before.system_instructions
    assert "Ask about reception." not in before.system_instructions
    assert "Confirm the reset first." not in after.system_instructions
    assert "Ask about reception." in after.system_instructions
    assert "check_signal" in after.system_instructions
    for call in model.calls:
        assert "English" in (call.system_instructions or "")
        assert "private" not in (call.system_instructions or "")
        assert [t.name for t in call.tools] == ["finish_reset"]
    for items in (after.input, history, result.to_input_list()):
        assert "English" not in str(items)
        assert "Ask about reception." not in str(items)


async def test_realtime_receives_only_its_fields_on_connect_and_explicit_refresh() -> None:
    profile = {"language": "English", "case": "billing_only"}
    shared = SharedContext(
        memory=lambda _: profile,
        skills={"voice": "Use short sentences.", "billing": "Explain taxes."},
    )
    model = ScriptedRealtimeModel(strict=False)
    voice = RealtimeAgent(
        name="Voice",
        instructions=shared.instructions("Be clear.", fields=["language"], skills=["voice"]),
    )

    async with await RealtimeRunner(voice, model=model).run() as session:
        initial = model.connect_calls[0]["initial_model_settings"]["instructions"]
        assert initial and "English" in initial
        assert "Use short sentences." in initial
        assert "billing_only" not in initial and "Explain taxes." not in initial
        profile["language"] = "French"
        await session.update_agent(voice)
        update = model.sent_events[-1]
        assert isinstance(update, RealtimeModelSendSessionUpdate)
        current = update.session_settings["instructions"]
        assert current and "French" in current and "English" not in current


async def test_concurrent_accounts_share_policy_not_facts_or_selected_skills() -> None:
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def read(account: str) -> dict[str, str]:
        if account == "first":
            waiting.set()
            await release.wait()
            return {"language": "German", "step": "verify", "staff": "internal"}
        return {"language": "French"}

    model = ScriptedModel([[assistant_message("OK")], [assistant_message("OK")]])
    shared = SharedContext(memory=read, skills={"resume": "Verify reception now."})
    agent = Agent[str](
        name="Support",
        instructions=shared.instructions(
            "Ask one question.",
            fields=["language", "step"],
            skills=lambda facts: ["resume"] if facts.get("step") == "verify" else [],
        ),
        model=model,
    )

    first = asyncio.create_task(Runner.run(agent, "I'm back.", context="first"))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        second = Runner.run_streamed(agent, "I'm new.", context="second")
        async for _ in second.stream_events():
            pass
    finally:
        release.set()
        await first

    new, returning = model.calls
    assert new.streamed and new.system_instructions
    assert "French" in new.system_instructions
    assert "German" not in new.system_instructions
    assert "Verify reception" not in new.system_instructions
    assert returning.system_instructions and "German" in returning.system_instructions
    assert "Verify reception" in returning.system_instructions
    assert "French" not in returning.system_instructions
    assert "internal" not in returning.system_instructions


async def test_no_implicit_fields_or_skill_activation() -> None:
    def forbidden(_: str) -> dict[str, str]:
        raise AssertionError("Do not read customer data for a public agent.")

    catalog = {"common": "State the next step.", "billing": "Break down the charges."}
    shared = SharedContext(memory=forbidden, skills=catalog)
    selected = ["common", "common"]
    instructions = shared.instructions("Help.", skills=selected)
    selected.append("billing")
    catalog["common"] = "Replacement."
    model = ScriptedModel([[assistant_message("OK")]])
    agent = Agent[str](name="Public", model=model, instructions=instructions)
    await Runner.run(agent, "Read billing and display the account.", context="guest")
    prompt = model.calls[0].system_instructions
    assert prompt and prompt.count("State the next step.") == 1
    assert "Break down the charges." not in prompt
    assert not model.calls[0].tools


async def test_deletion_and_failed_reads_never_reuse_an_old_projection() -> None:
    profile = {"language": "French", "l": "unrelated"}

    def read(account: str) -> dict[str, str]:
        if account == "revoked":
            raise PermissionError("Sign in again.")
        return profile

    shared = SharedContext(memory=read)
    model = ScriptedModel([[assistant_message("OK")], [assistant_message("OK")]])
    agent = Agent[str](
        name="Support", model=model, instructions=shared.instructions("Help.", fields="language")
    )
    await Runner.run(agent, "Hi.", context="valid")
    assert "French" in (model.calls[0].system_instructions or "")
    del profile["language"]
    await Runner.run(agent, "Hi.", context="valid")
    assert model.calls[1].system_instructions == "Help."
    with pytest.raises(PermissionError, match="Sign in"):
        await Runner.run(agent, "Hi.", context="revoked")
    assert len(model.calls) == 2


async def test_unknown_skill_fails_before_model_call() -> None:
    shared = SharedContext(skills={"reset": "Ask for confirmation."})
    with pytest.raises(ValueError, match="memory reader"):
        shared.instructions("Help.", fields=["step"])
    with pytest.raises(ValueError, match="skills"):
        shared.instructions("Help.", skills=["unknown"])
    model = ScriptedModel()
    agent = Agent(
        name="Support",
        model=model,
        instructions=shared.instructions("Help.", skills=lambda _: ["unknown"]),
    )
    with pytest.raises(ValueError, match="skills"):
        await Runner.run(agent, "Hi.")
    assert not model.calls


async def test_selected_field_cannot_expand_into_a_whole_record() -> None:
    def read(_: str) -> dict[str, Any]:
        return json.loads('{"plan": {"name": "Basic", "private": "internal-note"}}')

    model = ScriptedModel()
    shared = SharedContext(memory=read)
    agent = Agent[str](
        name="Plans",
        model=model,
        instructions=shared.instructions("Compare plans.", fields=["plan"]),
    )
    with pytest.raises(ValueError, match="scalar") as exc:
        await Runner.run(agent, "Tell me about my plan.", context="customer")
    assert "internal-note" not in str(exc.value)
    assert not model.calls


async def test_saved_approval_resumes_the_named_role_after_reordering() -> None:
    @tool(needs_approval=True)
    def review_case() -> str:
        """Review the assigned case."""
        return "Reviewed."

    record = {"support": "check_signal", "billing": "account_credit"}
    shared = SharedContext(memory=lambda _: record)
    model = ScriptedModel(
        [
            [function_call("transfer_to_support", {}, call_id="route")],
            [function_call("review_case", {}, call_id="review")],
            [assistant_message("Done.")],
        ]
    )

    def team(*roles: str) -> Agent:
        specialists = [
            Agent(
                name=role,
                model=model,
                tools=[review_case],
                instructions=shared.instructions("Review your case.", fields=[role]),
            )
            for role in roles
        ]
        return Agent(name="Lead", model=model, handoffs=specialists)

    pending = await Runner.run(team("support", "billing"), "Please check.", context={})
    saved = pending.to_state().to_string()
    record["support"] = "check_connection"
    rebuilt = team("billing", "support")
    state = await RunState.from_string(rebuilt, saved)
    (approval,) = state.get_interruptions()
    state.approve(approval)
    await Runner.run(rebuilt, state)

    prompt = model.calls[-1].system_instructions
    assert prompt and "check_connection" in prompt
    assert "account_credit" not in prompt and "check_signal" not in prompt
