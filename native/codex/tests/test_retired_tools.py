import asyncio
from dataclasses import replace

import pytest

from openai_agents.codex import Agent, InMemorySessionStorage, RunError, Session, function_tool


@function_tool
def legacy_lookup(key: str) -> str:
    return f"Saved result for {key}"


@function_tool
def lookup(key: str) -> str:
    return f"Current result for {key}"


def test_reopen_with_an_updated_function_and_an_explicit_retirement(mock_model):
    storage = InMemorySessionStorage()
    original = Agent(
        model="test", tools=[legacy_lookup, lookup], tool_mode="direct", subagents=False
    )
    current = replace(original, tools=[replace(lookup, description="Current description.")])
    mock_model.call("legacy_lookup", {"key": "A"})
    mock_model.reply("First.")
    mock_model.call("lookup", {"key": "B"}, call_id="lookup_b")
    mock_model.reply("Continued.")
    mock_model.reply("Again.")

    async def run():
        first = await original.run("Start.", storage=storage)
        options = {"storage": storage, "session_id": first.session_id}
        with pytest.raises(RunError, match="legacy_lookup"):
            await current.run("No implicit removal.", **options)
        with pytest.raises(RunError, match="legacy_lookup"):
            async with Session.resume(first.session_id, storage=storage):
                pytest.fail("Missing bindings must still fail")
        updated = replace(current, retired_tools=["legacy_lookup"])
        result = await updated.run("Continue.", **options)
        assert "retired_tools" not in result.state["sdk_settings"]["agent"]
        assert result.output_text == "Continued."
        assert (await current.run("Again.", **options)).output_text == "Again."

    asyncio.run(run())
    assert len(mock_model.requests) == 5
    resumed = mock_model.requests[2]
    (tool,) = resumed["tools"]
    assert (tool["name"], tool["description"]) == ("lookup", "Current description.")
    assert "Saved result for A" in str(resumed["input"])
    assert "Current result for B" in str(mock_model.requests[3]["input"])


@pytest.mark.parametrize("protection", ["approval", "policy", "handler"])
def test_retirement_cannot_bypass_required_tool_bindings(mock_model, protection):
    storage = InMemorySessionStorage()
    tool = legacy_lookup
    if protection == "approval":
        tool = replace(tool, needs_approval=True)
    if protection == "policy":
        tool = replace(tool, policy_timeout=5)
    original = Agent(model="test", tools=[tool])
    mock_model.reply("First.")

    async def run():
        first = await original.run("Start.", storage=storage)
        current = replace(
            original,
            tools=[replace(tool, handler=None)] if protection == "handler" else [],
            retired_tools=["legacy_lookup"],
        )
        with pytest.raises(RunError, match="legacy_lookup"):
            await current.run("Continue.", storage=storage, session_id=first.session_id)

    asyncio.run(run())
    assert len(mock_model.requests) == 1
