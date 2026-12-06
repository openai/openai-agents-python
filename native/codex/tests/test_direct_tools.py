import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from openai_agents.codex import (
    Agent,
    InMemorySessionStorage,
    LocalEnvironment,
    Session,
    function_tool,
)
from openai_agents.codex.testing import MockModel


def tool_names(request: dict[str, Any]) -> set[str]:
    tools = list(request.get("tools", []))
    for item in request["input"]:
        if item["type"] == "additional_tools":
            tools.extend(item["tools"])
    return {
        spec.get("name", spec["type"])
        for entry in tools
        for spec in (entry["tools"] if entry["type"] == "namespace" else [entry])
    }


@function_tool
def get_forecast(city: str) -> dict[str, int | str]:
    """Look up today's forecast for a city."""
    return {"city": city, "rain_mm": 4}


def test_sol_can_call_only_the_registered_function(mock_model: MockModel) -> None:
    agent = Agent(model="gpt-6.2-sol", tools=[get_forecast], tool_mode="direct", subagents=False)
    mock_model.respond(
        {
            "type": "function_call",
            "namespace": "functions",
            "name": "get_forecast",
            "arguments": '{"city":"Seattle"}',
            "call_id": "forecast",
        }
    )
    mock_model.reply("Seattle will get 4 mm of rain.")
    result = asyncio.run(agent.run("How much rain in Seattle?"))
    assert result.output_text == "Seattle will get 4 mm of rain."
    first, second = mock_model.requests
    assert tool_names(first) == tool_names(second) == {"get_forecast"}
    output = next(item for item in second["input"] if item.get("type") == "function_call_output")
    assert json.loads(output["output"]) == {"city": "Seattle", "rain_mm": 4}


def test_direct_tool_mode_is_local_to_the_agent(mock_model: MockModel, workspace: Path) -> None:
    normal = Agent(model="gpt-6.2-sol", tools=[get_forecast])
    direct = replace(normal, tool_mode="direct")
    mock_model.reply("First")
    mock_model.reply("Second")

    async def run() -> None:
        env = LocalEnvironment(workspace_directory=workspace)
        async with direct.session(environment=env) as one, normal.session() as two:
            await one.run("Hi")
            await two.run("Hi")

    asyncio.run(run())
    first, second = map(tool_names, mock_model.requests)
    assert {"get_forecast", "spawn_agent", "exec_command"} <= first
    assert not {"exec", "wait"} & first
    assert {"exec", "wait", "spawn_agent"} <= second
    assert "get_forecast" not in second


def test_direct_mode_can_find_a_deferred_tool_without_an_executor(mock_model: MockModel) -> None:
    agent = Agent(
        model="gpt-6.2-sol",
        tools=[replace(get_forecast, defer_loading=True)],
        tool_mode="direct",
        subagents=False,
    )
    mock_model.respond(
        {
            "type": "tool_search_call",
            "execution": "client",
            "call_id": "find",
            "arguments": {"query": "get_forecast"},
        }
    )
    mock_model.call("get_forecast", {"city": "Seattle"})
    mock_model.reply("Rain")
    asyncio.run(agent.run("Forecast?"))
    first, second, third = mock_model.requests
    assert tool_names(first) == {"tool_search"}
    found = next(item for item in second["input"] if item["type"] == "tool_search_output")
    assert "get_forecast" in json.dumps(found["tools"])
    assert any("rain_mm" in str(item.get("output")) for item in third["input"])


def test_switching_to_direct_mode_cannot_execute_an_old_script(mock_model: MockModel) -> None:
    calls = []

    @function_tool
    def save() -> str:
        calls.append(True)
        return "Saved"

    agent = Agent(model="gpt-6.2-sol", tools=[save], subagents=False)
    mock_model.reply("Ready")
    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "script",
            "input": "text(await tools.save({}))",
        }
    )
    mock_model.reply("Done")

    async def run() -> None:
        first = await agent.run("Start")
        await replace(agent, tool_mode="direct").run("Continue", state=first.state)

    asyncio.run(run())
    assert not calls
    assert "unsupported custom tool call" in json.dumps(mock_model.requests[-1]["input"])


def test_stored_session_keeps_direct_mode(mock_model: MockModel) -> None:
    storage = InMemorySessionStorage()
    agent = Agent(model="gpt-6.2-sol", tool_mode="direct", subagents=False)
    mock_model.reply("First")
    mock_model.reply("Second")

    async def run() -> None:
        first = await agent.run("Hello", storage=storage)
        async with Session.resume(first.session_id, storage=storage) as resumed:
            await resumed.run("Hello again")

    asyncio.run(run())
    assert all(not tool_names(request) for request in mock_model.requests)


def test_unknown_tool_mode_fails_before_a_model_request(mock_model: MockModel) -> None:
    with pytest.raises(ValueError, match="tool_mode"):
        asyncio.run(Agent(model="gpt-6.2-sol", tool_mode="script").run("Hi"))  # type: ignore[arg-type]
    assert not mock_model.requests
