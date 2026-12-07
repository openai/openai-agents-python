"""The Responses wire is the boundary that can append or replay a remote item."""

import asyncio
import json
import os
from pathlib import Path

import pytest

from openai_agents.codex import Agent, InMemorySessionStorage, RunError, RunHooks, function_tool


async def turn(agent, stream, prompt, **options):
    if stream:
        async with agent.stream(prompt, **options) as events:
            return await events.get_final_result()
    return await agent.run(prompt, **options)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("conversation", [False, True], ids=["response", "conversation"])
def test_remote_history_only_appends_new_items(mock_model, stream, conversation):
    effects, seen = [], []

    @function_tool
    def book(slot: str) -> str:
        effects.append(slot)
        return "Booked."

    class Observe(RunHooks):
        async def on_model_request(self, _context, _agent, request):
            seen.append(request.input)

    agent = Agent(model="test", tools=[book], tool_mode="direct", subagents=False)
    mock_model.call("book", {"slot": "10"}, call_id="one")
    mock_model.call("book", {"slot": "11"}, call_id="two")
    mock_model.reply("Done.")
    mock_model.reply("Next.")

    async def run():
        options = (
            {"openai_conversation_id": "conv_stored"}
            if conversation
            else {"previous_response_id": "resp_stored"}
        )
        result = await turn(agent, stream, "Start.", hooks=Observe(), **options)
        if not conversation:
            options["previous_response_id"] = result.usage.responses[-1].response_id
        continued = await turn(agent, stream, "Next.", **options)
        return result, continued

    result, continued = asyncio.run(run())
    assert (result.final_output, continued.final_output) == ("Done.", "Next.")
    assert effects == ["10", "11"]
    first, second, third, last = mock_model.requests
    assert all(body["store"] is True for body in mock_model.requests)
    if conversation:
        assert all(body["conversation"] == "conv_stored" for body in mock_model.requests)
        assert all("previous_response_id" not in body for body in mock_model.requests)
    else:
        assert [body["previous_response_id"] for body in mock_model.requests] == [
            "resp_stored",
            "resp_1",
            "resp_2",
            "resp_3",
        ]
        assert all("conversation" not in body for body in mock_model.requests)
    assert "Start." in str(first["input"])
    for index, (body, call_id) in enumerate(((second, "one"), (third, "two")), start=1):
        (output,) = body["input"]
        assert output["type"] == "function_call_output"
        assert output["call_id"] == call_id
        assert output["output"] == "Booked."
        assert seen[index] == body["input"]
    assert "Start." not in str(last["input"])
    assert "Next." in str(last["input"])
    assert "_stored" not in result.state.to_json()


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_lost_response_cannot_replay_remote_conversation(mock_model, stream):
    mock_model.events({"type": "response.created", "response": {"id": "unconfirmed"}})
    with pytest.raises(RunError, match="Check stored items"):
        asyncio.run(turn(Agent(model="test"), stream, "Once.", openai_conversation_id="conv_once"))
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_remote_history_keeps_input_guardrail_before_provider(mock_model, stream):
    with pytest.raises(RunError) as exc:
        asyncio.run(
            turn(
                Agent(model="test"),
                stream,
                "Private.",
                previous_response_id="resp_start",
                input_guardrail=lambda _: False,
            )
        )
    assert exc.value.code == "input_rejected"
    assert mock_model.requests == []


@pytest.mark.parametrize(
    "options",
    [
        {"previous_response_id": "resp_both"},
        {"conversation_id": "local"},
        {"storage": InMemorySessionStorage()},
        {"output_guardrail": lambda _: False},
        {"output_type": dict},
        {"model_input_filter": lambda data: data},
    ],
)
def test_remote_history_rejects_other_history_owners_before_dispatch(mock_model, options):
    with pytest.raises(ValueError, match="OpenAI|previous_response_id"):
        asyncio.run(Agent(model="test").run("No.", openai_conversation_id="conv_no", **options))
    assert mock_model.requests == []


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_remote_history_matches_parallel_tool_results_by_call_id(mock_model, stream):
    calls = []

    @function_tool
    def reserve(name: str) -> str:
        calls.append(name)
        return name

    agent = Agent(model="test", tools=[reserve], tool_mode="direct", subagents=False)
    mock_model.respond(
        *(
            {
                "type": "function_call",
                "name": "reserve",
                "call_id": key,
                "arguments": '{"name":"same"}',
            }
            for key in ("first", "second")
        )
    )
    mock_model.reply("Complete.")
    result = asyncio.run(turn(agent, stream, "Reserve.", openai_conversation_id="conv_parallel"))
    assert result.final_output == "Complete."
    assert calls == ["same", "same"]
    assert sorted((item["type"], item["call_id"]) for item in mock_model.requests[1]["input"]) == [
        ("function_call_output", "first"),
        ("function_call_output", "second"),
    ]


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_config_cannot_enable_children_in_remote_history(mock_model, stream):
    (Path(os.environ["CODEX_HOME"]) / "config.toml").write_text("[agents]\nenabled=true\n")
    agent = Agent(model="test", load_config=True)
    with pytest.raises(ValueError, match="subagents=False"):
        asyncio.run(turn(agent, stream, "Stop.", previous_response_id="resp_init"))
    assert not mock_model.requests
    agent.subagents = False
    mock_model.reply("Done.")
    result = asyncio.run(turn(agent, stream, "Go.", previous_response_id="resp_init"))
    assert result.output_text == "Done."
    assert "spawn_agent" not in json.dumps(mock_model.requests[0]["tools"])


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_remote_history_rejects_reused_call_before_dispatch(mock_model, stream):
    effects = []

    @function_tool
    def book(slot: str) -> str:
        effects.append(slot)
        return "Booked."

    agent = Agent(model="test", tools=[book], tool_mode="direct", subagents=False)
    mock_model.call("book", {"slot": "10"}, call_id="reused")
    mock_model.call("book", {"slot": "11"}, call_id="reused")

    with pytest.raises(RunError) as exc:
        asyncio.run(turn(agent, stream, "Reserve.", openai_conversation_id="conv_duplicate"))
    assert exc.value.code == "duplicate_tool_call"
    assert effects == ["10"]
    assert len(mock_model.requests) == 2
    assert [item["call_id"] for item in mock_model.requests[1]["input"]] == ["reused"]


def test_paused_reader_can_continue_after_native_tool_error(mock_model):
    # Core handles an unknown tool without calling Python, even when the
    # application has not consumed the completion event for that response.
    mock_model.call("unknown", {}, call_id="missing")
    mock_model.reply("Recovered.")
    observed = []

    async def run():
        continued = asyncio.Event()

        class Observe(RunHooks):
            async def on_model_request(self, _context, _agent, request):
                if any(item["type"] == "function_call_output" for item in request.input):
                    continued.set()

            async def on_model_response(self, _context, _agent, response):
                observed.append(response.response_id)

        agent = Agent(model="test", tool_mode="direct", subagents=False)
        async with agent.stream(
            "Go.", previous_response_id="resp_start", hooks=Observe()
        ) as stream:
            await anext(stream)
            await continued.wait()
            return await stream.get_final_result()

    result = asyncio.run(asyncio.wait_for(run(), 30))
    assert result.final_output == "Recovered."
    first, second = mock_model.requests
    assert [body["previous_response_id"] for body in (first, second)] == ["resp_start", "resp_1"]
    assert observed == ["resp_1", "resp_2"]
    assert "agents_sdk_completion" not in second["client_metadata"]
    (output,) = second["input"]
    assert (output["type"], output["call_id"]) == ("function_call_output", "missing")


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_tool_result_without_completed_response_cannot_advance_history(mock_model, stream):
    mock_model.events(
        {"type": "response.created", "response": {"id": "resp_partial"}},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "function_call",
                "name": "unknown",
                "call_id": "missing",
                "arguments": "{}",
            },
        },
    )
    agent = Agent(model="test", tool_mode="direct", subagents=False)
    with pytest.raises(RunError, match="Check stored items"):
        asyncio.run(turn(agent, stream, "Go.", openai_conversation_id="conv_once"))
    assert len(mock_model.requests) == 1
