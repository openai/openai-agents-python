"""Count actual generation requests across tool batches and agent transfers."""

import asyncio

import pytest

from openai_agents.codex import Agent, MaxTurnsExceeded, function_tool


@function_tool
def lookup() -> str:
    return "one result"


@pytest.mark.parametrize("limit", [0, 3, 10, None])
def test_max_turns_stops_before_another_request(mock_model, limit):
    agent = Agent(model="fixture", tools=[lookup])
    count = 10 if limit is None else limit
    for _ in range(count):
        mock_model.call("lookup", {})
    if limit is None:
        mock_model.reply("Answer")
        result = asyncio.run(agent.run("Question", max_turns=None))
        assert result.final_output == "Answer"
        assert len(mock_model.requests) == 11
        return
    kwargs = {} if limit == 10 else {"max_turns": limit}
    with pytest.raises(MaxTurnsExceeded) as error:
        asyncio.run(agent.run("Question", **kwargs))
    assert len(mock_model.requests) == len(error.value.usage.responses) == count
    assert error.value.code == "max_turns_exceeded"


def test_tool_batch_counts_once_and_cap_resets_each_turn(mock_model):
    agent = Agent(model="fixture", tools=[lookup])
    mock_model.respond(
        *[
            {"type": "function_call", "name": "lookup", "arguments": "{}", "call_id": f"id_{i}"}
            for i in range(5)
        ]
    )
    mock_model.reply("Five results.")
    mock_model.reply("A second turn.")

    async def run():
        async with agent.session() as session:
            first = await session.stream("Look up five", max_turns=2).get_final_result()
            assert first.final_output == "Five results."
            assert str(mock_model.requests[1]["input"]).count("one result") == 5
            assert (await session.run("Again", max_turns=1)).final_output == "A second turn."

    asyncio.run(run())


@pytest.mark.parametrize("calls", [3, 10])
def test_cyclic_handoffs_share_the_callers_limit(mock_model, calls):
    first = Agent(name="First", model="fixture")
    second = Agent(name="Second", model="fixture", handoffs=[first])
    first.handoffs = [second]
    for i in range(calls):
        name = "first" if i % 2 else "second"
        mock_model.call("transfer_to_" + name, {})
    kwargs = {} if calls == 10 else {"max_turns": calls}
    with pytest.raises(MaxTurnsExceeded) as error:
        asyncio.run(first.stream("Transfer", **kwargs).get_final_result())
    assert len(mock_model.requests) == calls
    assert error.value.usage.turn.total_tokens == calls * 2


@pytest.mark.parametrize("bad", [True, -1, 2.5, "3"])
def test_invalid_limit_fails_before_the_request(mock_model, bad):
    with pytest.raises(ValueError, match="max_turns"):
        asyncio.run(Agent(model="fixture").run("Question", max_turns=bad))
    assert not mock_model.requests


def test_model_steps_respect_the_cap_before_scheduling_another_request(mock_model):
    from openai_agents.codex import FunctionTool
    from openai_agents.experimental.model_steps import run_model_step, use_model_steps

    async def lookup_step(_arguments):
        return "Done"

    mock_model.call("lookup", {})
    tool = FunctionTool(
        name="lookup",
        description="",
        parameters={"type": "object", "properties": {}},
        handler=lookup_step,
    )
    agent = Agent(model="fixture", tools=[tool])
    with use_model_steps(run_model_step), pytest.raises(MaxTurnsExceeded) as error:
        asyncio.run(agent.run("Question", max_turns=1))
    assert len(mock_model.requests) == len(error.value.usage.responses) == 1
