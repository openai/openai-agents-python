import asyncio
import json
from contextlib import nullcontext
from dataclasses import replace
from typing import Any

import pytest

from openai_agents.codex import (
    Agent,
    ApprovalRequest,
    FunctionTool,
    RunError,
    RunHooks,
    function_tool,
)
from openai_agents.codex.testing import MockModel
from openai_agents.experimental.model_steps import run_model_step, use_model_steps

_CITIES = ["Seattle", "Portland", "Tacoma", "Olympia", "Spokane"]


def ask_for_five(model: MockModel) -> None:
    model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "forecast",
            "input": (
                f"const cities = {json.dumps(_CITIES)}; "
                "const calls = cities.map(city => tools.get_forecast({city}));"
                "text((await Promise.all(calls)).join(', '));"
            ),
        }
    )


@pytest.mark.parametrize(("limit", "expected"), [("default", 1), (2, 2), (None, 5)])
def test_five_code_mode_lookups_obey_the_thread_limit(
    mock_model: MockModel, limit: int | str | None, expected: int
) -> None:
    enough = asyncio.Event()
    active = peak = 0

    @function_tool
    async def get_forecast(city: str) -> str:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if peak >= expected:
            enough.set()
        try:
            await asyncio.wait_for(enough.wait(), 5)
            await asyncio.sleep(0)
            return city
        finally:
            active -= 1

    agent = Agent(model="gpt-6.2-sol", tools=[get_forecast])
    if not isinstance(limit, str):
        agent = replace(agent, max_function_tool_concurrency=limit)
    ask_for_five(mock_model)
    mock_model.reply("Done")
    asyncio.run(agent.run("Forecasts for five cities"))
    assert peak == expected and active == 0
    first, second = mock_model.requests
    assert first["parallel_tool_calls"] is False
    output = next(i["output"] for i in second["input"] if i["type"] == "custom_tool_call_output")
    assert ", ".join(_CITIES) in str(output)


@pytest.mark.parametrize("limit", [0, -1, True, 2.5, "2"])
def test_invalid_limit_fails_before_the_request(mock_model: MockModel, limit: object) -> None:
    agent = Agent(model="test", max_function_tool_concurrency=limit)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_function_tool_concurrency"):
        asyncio.run(agent.run("Hello"))
    assert not mock_model.requests


def test_interrupt_cancels_waiting_calls_and_releases_slots(mock_model: MockModel) -> None:
    ask_for_five(mock_model)
    ask_for_five(mock_model)
    mock_model.reply("Done")

    async def run() -> None:
        started = asyncio.Event()
        allow = asyncio.Event()
        requested = []
        calls = []

        async def approve(request: ApprovalRequest) -> bool:
            requested.append(request.call_id)
            if len(requested) == 2:
                started.set()
            await allow.wait()
            return True

        @function_tool(needs_approval=True)
        async def get_forecast(city: str) -> str:
            calls.append(city)
            return city

        agent = Agent(
            model="gpt-6.2-sol",
            tools=[get_forecast],
            approval_handler=approve,
            max_function_tool_concurrency=2,
        )
        async with agent.session() as session:
            first = asyncio.create_task(session.run("Start"))
            await started.wait()
            await session.interrupt()
            with pytest.raises(RunError):
                await first
            assert len(requested) == 2 and not calls
            allow.set()
            await session.run("Try again")
            assert sorted(calls) == sorted(_CITIES)

    asyncio.run(asyncio.wait_for(run(), 20))


def test_parent_and_child_have_separate_tool_slots(mock_model: MockModel) -> None:
    from .test_subagents import collaborate

    together = asyncio.Event()
    active = peak = 0
    started = set()
    ended = set()

    class Watch(RunHooks):
        async def on_tool_start(self, _context, _agent, call):
            assert call.name == "get_forecast"
            started.add((call.thread_id, call.turn_id, call.call_id))

        async def on_tool_end(self, _context, _agent, call, output):
            assert output == call.arguments["city"]
            ended.add((call.thread_id, call.turn_id, call.call_id))

    @function_tool
    async def get_forecast(city: str) -> str:
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        if active == 4:
            together.set()
        try:
            await asyncio.wait_for(together.wait(), 10)
            return city
        finally:
            active -= 1

    child = mock_model.subagent()
    collaborate(mock_model, "spawn_agent", {"task_name": "weather", "message": "Find forecasts."})
    ask_for_five(mock_model)
    ask_for_five(child)
    child.reply("Child done")
    collaborate(mock_model, "wait_agent", {})
    mock_model.reply("Done")
    agent = Agent(
        model="gpt-6.2-sol", tools=[get_forecast], subagents=True, max_function_tool_concurrency=2
    )
    result = asyncio.run(asyncio.wait_for(agent.run("Find forecasts.", hooks=Watch()), 30))
    assert peak == 4 and active == 0
    assert started == ended and len(ended) == 10
    assert {thread for thread, _, _ in ended} == {
        result.state.thread_id,
        result.state["children"][0]["thread_id"],
    }


def request_batch(mock_model: MockModel) -> None:
    mock_model.respond(
        *[
            {
                "type": "function_call",
                "name": "lookup",
                "call_id": city,
                "arguments": json.dumps({"city": city}),
            }
            for city in _CITIES
        ]
    )


@pytest.mark.parametrize("limit", [1, 2])
@pytest.mark.parametrize("steps", [True, False])
def test_direct_batch_respects_the_limit_and_returns_results_in_order(
    mock_model: MockModel, limit: int, steps: bool
) -> None:
    enough = asyncio.Event()
    active = peak = 0

    async def lookup(args: dict[str, Any]) -> str:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == limit:
            enough.set()
        await asyncio.wait_for(enough.wait(), 5)
        active -= 1
        return str(args["city"])

    tool = FunctionTool(
        name="lookup", description="Find a city.", parameters={"type": "object"}, handler=lookup
    )
    agent = Agent(model="gpt-5.4", tools=[tool], max_function_tool_concurrency=limit)
    request_batch(mock_model)
    mock_model.reply("Done")
    with use_model_steps(run_model_step) if steps else nullcontext():
        asyncio.run(agent.run("Forecasts"))
    assert peak == limit and active == 0
    assert [
        i["output"] for i in mock_model.requests[1]["input"] if i["type"] == "function_call_output"
    ] == _CITIES


def test_failed_model_step_does_not_dispatch_queued_calls(mock_model: MockModel) -> None:
    called = []

    async def lookup(args: dict[str, Any]) -> str:
        called.append(args["city"])
        raise ValueError("Lookup failed")

    tool = FunctionTool(
        name="lookup", description="City", parameters={"type": "object"}, handler=lookup
    )
    request_batch(mock_model)
    with use_model_steps(run_model_step), pytest.raises(RunError, match="invocation"):
        asyncio.run(Agent(model="test", tools=[tool], max_function_tool_concurrency=1).run("Find"))
    assert called == [_CITIES[0]]
