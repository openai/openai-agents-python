"""Count actual generation requests across tool batches and agent transfers."""

import asyncio

import pytest

from openai_agents.codex import Agent, MaxTurnsExceeded, function_tool


@function_tool
def lookup() -> str:
    return "one result"


@pytest.mark.parametrize("options", [{}, {"max_turns": None}], ids=["default", "explicit-none"])
@pytest.mark.parametrize("stream", [False, True], ids=["run", "session-stream"])
def test_codex_can_finish_after_ten_model_calls(mock_model, options, stream):
    agent = Agent(model="fixture", tools=[lookup])
    for _ in range(10):
        mock_model.call("lookup", {})
    mock_model.reply("Answer")

    async def run():
        if stream:
            async with agent.session() as session:
                return await session.stream("Question", **options).get_final_result()
        return await agent.run("Question", **options)

    assert asyncio.run(run()).final_output == "Answer"
    assert len(mock_model.requests) == 11


def test_classic_still_defaults_to_ten_model_calls():
    from openai_agents import classic
    from openai_agents.classic.testing import ScriptedModel, function_call

    @classic.function_tool
    def next_step() -> str:
        return "Continue"

    model = ScriptedModel([[function_call("next_step", {}, call_id=str(i))] for i in range(10)])
    agent = classic.Agent(name="Classic", model=model, tools=[next_step])
    with pytest.raises(classic.MaxTurnsExceeded):
        asyncio.run(
            classic.Runner.run(
                agent, "Question", run_config=classic.RunConfig(tracing_disabled=True)
            )
        )
    model.assert_complete()


@pytest.mark.parametrize("limit", [0, 3, 10])
def test_max_turns_stops_before_another_request(mock_model, limit):
    agent = Agent(model="fixture", tools=[lookup])
    for _ in range(limit):
        mock_model.call("lookup", {})
    with pytest.raises(MaxTurnsExceeded) as error:
        asyncio.run(agent.run("Question", max_turns=limit))
    assert len(mock_model.requests) == len(error.value.usage.responses) == limit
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
    with pytest.raises(MaxTurnsExceeded) as error:
        asyncio.run(first.stream("Transfer", max_turns=calls).get_final_result())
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
